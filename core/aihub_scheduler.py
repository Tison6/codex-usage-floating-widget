"""Dispatch independent main and test probes. Only confirmed bindings may be promoted."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading
import time

from core.aihub_automation import AutomationError, options, scope_for
from core.aihub_evidence import evidence_by_group
from core.aihub_probe_runner import execute_probe, finish_pending
from core.aihub_schedule import IMAGES, best_standby, drawing_model, frequency, job, plan


def _health(data):
    parts = [data.get(name, {}) for name in ("fingerprint", *IMAGES)]
    errors = [item for item in parts if item.get("status") == "failed"]
    latest = max(errors or parts, key=lambda item: item.get("at", 0))
    images = [item for item in parts[1:] if item.get("valid")]
    if errors:
        result = "failed"
    elif images:
        result = "passed" if len(images) == 2 else "partial"
    elif any(item.get("last_attempt_at") and item.get("latest_status") == "unknown" for item in parts):
        result = "inconclusive"
    else:
        result = "unknown"
    return result, latest.get("id")


def _metrics(row):
    ms = (row.get("ttft_ms_by_range") or {}).get("1h")
    tps = (row.get("tps_by_range") or {}).get("1h")
    return {"ttft": ms / 1000 if isinstance(ms, (float, int)) else None, "tps": tps}


def _binding(api, settings):
    keys = {str(row["id"]): row for row in api.keys()}
    test = keys.get(str(settings["key_id"]))
    main = keys.get(str(settings["main_key_id"] or settings["key_id"]))
    if not main or not test or main.get("group_id") is None:
        raise AutomationError("请核对主 key 和测试 key 的绑定")
    return main, test


class Routing:
    def __init__(self, engine, config, settings, snapshot, scope, status, cancelled, reader):
        self.engine = engine
        self.store = engine.store
        self.config = config
        self.settings = settings
        self.scope = scope
        self.status = status
        self.cancelled = cancelled
        self.reader = reader or (lambda: snapshot)
        self.groups = {str(row["id"]): row for row in engine.api.groups()}
        self.band = "low"

    def rows(self, snapshot, main):
        settings = self.settings
        issue = self.engine._snapshot_issue(snapshot, time.time(), patrol=True)
        self.status["market_issue"] = issue
        main_id = str(main["group_id"])
        rows = []
        seen = set()
        if not issue:
            for row in self.engine._candidate_rows(snapshot, settings):
                gid = str(row.get("group_id"))
                group = self.groups.get(gid)
                models = row.get("published_models")
                if (not group or gid in seen or gid == main_id
                        or group.get("claude_code_only") or group.get("require_oauth_only")
                        or self.engine._group_excluded(snapshot, gid, row.get("code"))
                        or not row.get("is_online") or row.get("metrics_pending")
                        or (models is not None and (settings["fingerprint_model"] or settings["model"]) not in models)
                        or self.store.quarantine(self.scope, gid) > time.time()):
                    continue
                seen.add(gid)
                rows.append(row)
        current = next((row for row in snapshot.get("all_providers", [])
                        if str(row.get("group_id")) == main_id), None)
        rows.append(current or {"group_id": main["group_id"], "code": self.engine._public_key(main)["group"]})
        return rows

    def refresh(self, main, test):
        now = time.time()
        data = evidence_by_group(self.store, self.scope, self.settings, self.band, now)
        for entry in data.values():
            if entry["eligible"] or entry["temporary"]:
                images = [entry[name] for name in IMAGES if entry[name]["valid"]]
                entry["expires"] = min(entry["fingerprint"]["expires"],
                                       min(image["expires"] for image in images),
                                       max(image["at"] for image in images)
                                       + self.settings[self.band + "_recent_ttl"] * 60)
        gid = str(main["group_id"])
        health, identifier = _health(data.get(gid, {}))
        self.status.update(group_evidence=data, main_health=health, main_health_test_id=identifier,
                           main_health_group_id=main["group_id"], main_group_id=main["group_id"],
                           main_group=self.engine._public_key(main)["group"],
                           test_group_id=test["group_id"], test_group=self.engine._public_key(test)["group"],
                           current_group=self.engine._public_key(test)["group"], group_id=test["group_id"])
        return data

    def route(self, main, test, reason="", *, optimize=False):
        """Re-read account, pool and evidence under the same switch lock as the monitor."""
        engine, settings, status = self.engine, self.settings, self.status
        if settings["mode"] not in ("automatic", "observe") or self.cancelled():
            return False
        with engine._route_lock:
            current, actual_test = _binding(engine.api, settings)
            if (engine._routing_identity(settings, current, actual_test) != engine._routing_identity(settings, main, test)
                    or current.get("status") not in (None, "active", "enabled", 1)):
                self.refresh(current, actual_test)
                return False
            snapshot = self.reader()
            rows = self.rows(snapshot, current)[:-1]
            data = self.refresh(current, actual_test)
            old = current["group_id"]
            state = self.store.state(self.scope)
            now = time.time()
            if reason == "CC Switch 不稳定":
                health = engine.usage.health(settings["cc_provider_id"], settings["cc_app_type"],
                                             state.get("main_last_switch", 0), now)
                if not isinstance(health, dict) or not health.get("unstable"):
                    return False
            if reason == "主分组降智" and status["main_health"] != "failed":
                return False
            if reason == "主分组无法判断且缺少有效图片" and status["main_health"] != "inconclusive":
                return False
            if not reason:
                if status["main_health"] == "failed":
                    reason = "主分组降智"
                elif not optimize or status["main_health"] not in ("passed", "partial"):
                    return False
            winner = best_standby(rows, data)
            if reason and not winner:
                winner = best_standby(rows, data, "temporary")
            if not winner:
                if reason:
                    status.update(main_message=reason + "，等待可切入分组", routing="紧急补测")
                return False
            target = winner["group_id"]
            proof = data[str(target)]
            if not reason:
                until = max(state.get("main_last_switch", 0) + settings["cooldown_minutes"] * 60,
                            state.get("main_manual_until", 0))
                ranking = [str(row.get("group_id")) for row in snapshot.get("monitored_providers", [])]
                if (until > now or not engine._cost_eligible(snapshot, old, winner, settings)
                        or (str(old) in ranking and ranking.index(str(old)) < ranking.index(str(target)))):
                    return False
            restrictions = current.get("model_restrictions") or []
            if restrictions and (settings["fingerprint_model"] or settings["model"]) not in restrictions:
                return False
            status["standby_expires"] = proof["expires"]
            message = reason or "候选通过，达到费用改善门槛"
            decision = engine._decision(self.scope, settings, status, old, target, message, now)
            if settings["mode"] == "observe":
                session = engine._observation_session(state, settings, old, now)
                engine._simulate_switch(self.scope, state, session, decision, target, now)
                status.update(main_message=f"{message}，建议切至 {winner['code']}", routing="观察建议")
                return False
            if self.cancelled() or time.time() >= status["standby_expires"]:
                return False
            prior = data.get(str(old), {})
            fallback = None
            if prior.get("eligible") and not reason:
                fallback = {"group_id": old, "model": prior["map"]["model"], "effort": settings["effort"]}
            observation = {"model": settings["fingerprint_model"] or settings["model"], "fallback": fallback,
                           "identity": engine._routing_identity(settings, {**current, "group_id": target}, actual_test)}
            verified = engine._recorded_switch(
                self.scope, current["id"], old, target, message, now, observation=observation,
                run_id=status.get("run_id"), test_id=proof["fingerprint"]["id"],
                key_role="main", key_name=current.get("name"))
            engine._main_cancel.set()
            engine._main_cancel = threading.Event()
            if reason == "CC Switch 不稳定":
                self.store.quarantine(self.scope, old, now + settings["unstable_minutes"] * 60)
            state.update(main_group_id=target, main_last_switch=time.time())
            for field in ("main_health", "routing_cycle", "routing_candidate"):
                state.pop(field, None)
            self.store.save_state(self.scope, state)
            self.store.invalidate_decisions(self.scope, "主分组切换已确认", time.time(), "executed")
            status.pop("decision", None)
            status.update(main_message=f"{message}，已切至 {winner['code']}", routing="切换已确认",
                          main_last_switch=state["main_last_switch"],
                          recent_switch={"at": now, "old_group": old, "new_group": target,
                                         "status": "confirmed", "reason": message},
                          standby_group=None, continue_queue=True)
            self.refresh(verified, verified if str(actual_test["id"]) == str(current["id"]) else actual_test)
            status["keys"] = [engine._public_key(key) for key in engine.api.keys()]
            return True


def emergency_check(engine, config, snapshot, cancelled):
    settings = options(config)
    if cancelled() or settings["mode"] not in ("automatic", "observe"):
        return {}
    scope = scope_for(settings, config.get("aihub_email", ""))
    with engine._route_lock:
        if not engine.api or engine.identity[:2] != (settings["base_url"], config.get("aihub_email", "")):
            return {}
        main, test = _binding(engine.api, settings)
        state = engine.store.state(scope)
        if str(state.get("main_group_id")) != str(main["group_id"]):
            return {}
        activity = engine.usage.activity(settings["cc_provider_id"], settings["cc_app_type"], time.time())
        status = {"calls_10m": activity["count_10m"]}
        route = Routing(engine, config, settings, snapshot, scope, status, cancelled, None)
        route.band = frequency(state, settings, activity["count_10m"], time.time())
        with engine._route_lock:
            route.route(main, test, "CC Switch 不稳定")
            status["main_last_switch"] = engine.store.state(scope).get("main_last_switch", 0)
        return status


def schedule(engine, config, settings, snapshot, status, state, main, test, scope, now,
             cancelled, manual, progress, snapshot_reader, config_reader, run,
             manual_group_id, manual_current, active):
    status.update(scheduled=True, probe_queue=[], routing="监测中")
    if not main or main.get("group_id") is None:
        raise AutomationError("主 key 尚未配置可用分组")
    routing = Routing(engine, config, settings, snapshot, scope, status, cancelled, snapshot_reader)
    shared = str(main["id"]) == str(test["id"])
    main_id = main["group_id"]
    patrol = settings["mode"] == "patrol"
    with engine._route_lock:
        state = engine.store.state(scope)
        engine._main_baseline(scope, state, settings, main, now)
        band = frequency(state, settings, status["calls_10m"], now)
        routing.band = band
        engine.store.save_state(scope, state)
        cancel_main = engine._main_cancel
        if not manual and not patrol and engine._observe_usage(
                config, settings, snapshot, status, state, main, test, scope, now, cancelled,
                snapshot_reader, config_reader):
            return
    data = routing.refresh(main, test)
    rows = routing.rows(snapshot, main)
    health = None
    if not manual and not patrol and callable(getattr(engine.usage, "health", None)):
        health = engine.usage.health(settings["cc_provider_id"], settings["cc_app_type"],
                                     state.get("main_last_switch", 0), now)
    unstable = isinstance(health, dict) and health.get("unstable") is True
    emergency = unstable or status["main_health"] in ("failed", "inconclusive")
    reason = ("CC Switch 不稳定" if unstable else
              "主分组降智" if status["main_health"] == "failed" else "主分组无法判断且缺少有效图片")
    if emergency and not manual and not patrol:
        if routing.route(main, test, reason):
            return
    if shared:
        rows = rows[-1:]
    if manual:
        gid = test["group_id"] if manual_group_id is None else manual_group_id
        if shared and str(gid) != str(main_id):
            raise AutomationError("共用 key 仅可检测当前主分组")
        group = routing.groups.get(str(gid))
        if not group or group.get("claude_code_only") or group.get("require_oauth_only"):
            raise AutomationError("手动目标不在可用分组中")
        row = next((row for row in snapshot.get("all_providers", []) if str(row["group_id"]) == str(gid)),
                   {"group_id": gid, "code": group.get("public_code") or str(gid)})
        items = run.get("probe_items")
        if items is None:
            items = ["fingerprint", *IMAGES]
        if not items or set(items) - {"fingerprint", *IMAGES}:
            raise AutomationError("请选择至少一个有效检测项目")
        on_main = str(gid) == str(main_id)
        model = run.get("probe_model") or drawing_model(settings, band, on_main)
        if items == ["fingerprint"]:
            model = settings["fingerprint_model"] or settings["model"]
        queue = [job(row, items, model, "手动检测", main=on_main)]
        rows = [row]
        standby = None
    else:
        standby, queue = plan(rows, data, main_id, settings, band, now, emergency and not patrol)
        if shared and patrol:
            _, queue = plan(rows, data, None, settings, band, now)
            for task in queue:
                task["main"] = True
        if not active and not patrol and not emergency:
            if not engine._pending_reviews:
                status.update(message="近 30 分钟无调用", routing="空闲暂停")
                return
            queue = []
        if active and standby and not patrol and not emergency and routing.route(main, test, optimize=True):
            return
    if standby:
        status["standby_group"] = standby["code"]
    status.update(probe_queue=queue, patrol_pending=len(queue), coverage_pending=len(queue),
                  probe_band=band, high_monitor=band == "high", probe_model=settings["model"])
    if not queue and not engine._pending_reviews:
        status.update(message=status.get("main_message") or status.get("market_issue") or "等待下一项检测到期")
        return
    if cancelled() or (not manual and run["manual_waiting"]()):
        return
    run_id = engine.store.start_run(scope, main, test, now, manual,
                                    main_health_identity=engine._routing_identity(settings, main, test))
    status["run_id"] = run_id
    run.update(id=run_id, scope=scope, status=status)
    lock = threading.RLock()

    def publish(message):
        with lock:
            status["message"] = message
            if progress:
                progress(dict(status))

    def execute(task):
        target = task["group_id"]
        code = task["group"]
        direct = task["main"]
        row = next(row for row in rows if str(row["group_id"]) == str(target))
        key = main if direct else test
        def stopped():
            return run["probe_cancelled"]() or (direct and cancel_main.is_set())

        def allowed():
            return not engine._group_excluded(routing.reader(), target, code)

        if cancelled() or stopped() or not allowed():
            return
        with engine._probe_lock(key["id"]):
            actual_main, actual_test = _binding(engine.api, settings)
            bound = actual_main if direct else actual_test
            if (str(bound["group_id"]) != str(key["group_id"]) or bound.get("key") != key.get("key")
                    or not bound.get("key") or bound.get("status") not in (None, "active", "enabled", 1)):
                raise AutomationError("检测前绑定已变化，等待重新调度")
            required = set()
            if "fingerprint" in task["items"]:
                required.add(settings["fingerprint_model"] or settings["model"])
            if set(task["items"]).intersection(IMAGES):
                required.add(task["model"])
            if bound.get("model_restrictions") and required.difference(bound["model_restrictions"]):
                raise AutomationError("所选密钥无权检测目标模型")
            moved = str(bound["group_id"]) != str(target)
            if moved:
                if direct or shared or int(bound.get("current_concurrency") or 0):
                    raise AutomationError("测试 key 正忙，等待可用后检测")
                if not manual and not any(str(item["group_id"]) == str(target)
                                          for item in routing.rows(routing.reader(), actual_main)[:-1]):
                    raise AutomationError("分组已移出可用候选池")
                if cancelled() or not allowed():
                    return
                bound = engine._recorded_switch(scope, key["id"], key["group_id"], target, "测试分组绑定",
                                                time.time(), key_role="test", run_id=run_id,
                                                key_name=key.get("name"))
                status.update(test_group_id=target, test_group=code)
            try:
                task["state"] = "检测中"
                if direct or not status.get("testing_main"):
                    status.update(testing_group_id=target, testing_group=code,
                                  testing_main=direct, probe_model=task["model"])
                publish(f"{code} · {task['reason']}")
                def mismatch():
                    if direct and not manual and not patrol and not stopped() and not cancelled():
                        routing.route(main, test, "主分组指纹不匹配，判定降智")

                actual = {**settings, "probe_metrics": _metrics(row)}
                result = execute_probe(engine, actual, bound, task, scope, run_id, stopped, allowed, manual,
                                       lambda text: publish(f"{code} · {text}"), mismatch)
                task["state"] = "已完成"
                if not result:
                    return
                with lock:
                    if direct or not status.get("last_test"):
                        status.update(last_test=result, iq=result.get("status", "unknown"))
                if not manual and not patrol and not cancelled() and not cancel_main.is_set():
                    fresh = evidence_by_group(engine.store, scope, settings, band, time.time())
                    health_now = _health(fresh.get(str(main_id), {}))[0]
                    if health_now == "failed":
                        routing.route(main, test, "主分组降智")
                    elif unstable:
                        routing.route(main, test, "CC Switch 不稳定")
                    elif health_now == "inconclusive":
                        routing.route(main, test, "主分组无法判断且缺少有效图片")
            finally:
                if moved:
                    _, after = _binding(engine.api, settings)
                    if str(after["group_id"]) == str(target) and after.get("key") == key.get("key"):
                        engine._recorded_switch(scope, key["id"], target, key["group_id"], "恢复检测前绑定",
                                                time.time(), key_role="test", run_id=run_id,
                                                key_name=key.get("name"))

    chosen = []
    for direct in (True, False):
        task = next((item for item in queue if item["main"] == direct), None)
        if task:
            chosen.append(task)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="aihub-queue") as pool:
        completed = [pool.submit(execute, task) for task in chosen]
        for future in as_completed(completed):
            future.result()
    if engine._pending_reviews and not shared and not cancelled():
        finish_pending(engine, scope, settings, test, cancelled, publish)
    for field in ("testing_group_id", "testing_group", "testing_main"):
        status.pop(field, None)
    actual_main, actual_test = _binding(engine.api, settings)
    data = routing.refresh(actual_main, actual_test)
    status["recent_tests"], _ = engine.store.history(scope, 100, 0, summary=True, since=time.time() - 1800)
    if status["recent_tests"]:
        status["recent_test"] = status["recent_tests"][0]
    status["budget"] = engine.store.budget(scope, settings, time.time())
    if manual:
        status.update(message="手动检测完成", probe_queue=[])
        return
    remaining = routing.rows(routing.reader(), actual_main)
    if shared:
        remaining = remaining[-1:]
    standby, queue = plan(remaining, data, actual_main["group_id"], settings, band, time.time(),
                          not patrol and status["main_health"] == "failed")
    status.update(standby_group=standby["code"] if standby else None, probe_queue=queue,
                  patrol_pending=len(queue), coverage_pending=len(queue),
                  message=status.get("main_message") or "本轮检测完成")
    if not cancelled() and any(item["group_id"] not in [task["group_id"] for task in chosen] for item in queue):
        status["continue_queue"] = True
