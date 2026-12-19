"""Execute one scheduled probe and resume reviews of its saved images."""

import json
import time

from core.aihub_automation import AutomationError, FINGERPRINT_PLAN, quality_expected
from core.aihub_fingerprint import fingerprint_match
from core.aihub_quality import TASKS


_TASK_NAMES = {"map": TASKS[0][0], "skeleton": TASKS[1][0]}


def _expected(settings, items):
    expected = dict(FINGERPRINT_PLAN) if items == ["fingerprint"] else quality_expected(settings)
    image_names = [_TASK_NAMES[item] for item in items if item in _TASK_NAMES]
    selected = next((name for name, _, _ in TASKS if name in image_names), None)
    if selected and len(image_names) == 1:
        expected["single_task"] = selected
    return expected


def _has_image(results):
    return any(isinstance(results.get(name), dict) and results[name].get("svg")
               for name, _, _ in TASKS)


def _has_unreviewed_image(results):
    return any(isinstance(results.get(name), dict) and results[name].get("svg")
               and results[name].get("score") is None
               and results[name].get("status") not in ("passed", "failed", "partial")
               for name, _, _ in TASKS)


def _tag_source(results, task, source_key_id):
    results.setdefault("_review", {}).update(
        source_group_id=task["group_id"], source_key_id=source_key_id)


def _merge_results(saved, update):
    merged = {**(saved or {}), **(update or {})}
    merged["_review"] = {**(saved or {}).get("_review", {}),
                         **(update or {}).get("_review", {})}
    return merged


def _saved_results(engine, scope, test_id):
    record = engine.store.record(scope, test_id) or {}
    try:
        answer = json.loads(record.get("answer") or "{}")
    except (TypeError, ValueError):
        answer = {}
    return answer if isinstance(answer, dict) else {}


def _finish_interrupted(engine, scope, test_id, task, fallback, key_id, model):
    """Close a reserved record conservatively while retaining all known evidence."""
    results = _merge_results(_saved_results(engine, scope, test_id), fallback)
    _tag_source(results, task, key_id)
    mismatch = (results.get("_review", {}).get("fingerprint_mismatch_confirmed")
                or fingerprint_match(results.get("_fingerprint") or {}) is False)
    if mismatch:
        results["_review"]["fingerprint_mismatch_confirmed"] = True
    outcome = "failed" if mismatch else "inconclusive"
    detail = "模型指纹不匹配" if mismatch else "巡检异常中断，已保留结果及费用预留"
    record = engine.store.record(scope, test_id)
    if record and record.get("status") == "running":
        engine.store.finish(test_id, outcome, json.dumps(results, ensure_ascii=False), detail,
                            time.time(), drawing_model=results.get("_review", {}).get("drawing_model") or model)
    return results


def _latest_summary(engine, scope, task, settings, expected, model, test_id):
    summary = engine.store.latest(scope, task["group_id"], model, settings["effort"],
                                  expected, summary=True)
    if summary is not None:
        return summary
    record = engine.store.record(scope, test_id)
    if record is None:
        return None
    fields = ("id", "group_id", "model", "effort", "expected", "manual", "started",
              "finished", "status", "detail", "run_id")
    return {name: record.get(name) for name in fields}


def execute_probe(engine, settings, key, task, scope, run_id, cancelled, allowed, manual,
                  publish, on_mismatch):
    """Run one scheduled task through the engine's normal benchmark implementation."""
    items = list(task.get("items") or [])
    only_fingerprint = items == ["fingerprint"]
    image_names = [_TASK_NAMES[item] for item in items if item in _TASK_NAMES]
    selected = tuple(item for item in TASKS if item[0] in image_names)
    if not items or any(item not in ("fingerprint", "map", "skeleton") for item in items):
        raise ValueError("巡检任务包含未知或空的检测项目")
    if cancelled() or not allowed():
        return {}

    probe_settings = {**settings, "model": task.get("model") or settings["model"],
                      "probe_items": items, "fingerprint_only": only_fingerprint}
    if only_fingerprint:
        probe_settings["model"] = settings.get("fingerprint_model") or settings["model"]
    expected = _expected(settings, items)
    if len(selected) == 1:
        probe_settings["single_task"] = selected[0][0]
    prompt = json.dumps({name: text for name, _, text in selected}, ensure_ascii=False)
    started = time.time()
    request_count = (len(selected) + int(bool(selected))
                     + (3 if "fingerprint" in items else 0))
    test_id = engine.store.reserve(
        scope, task["group_id"], probe_settings, prompt, expected, started,
        request_count=request_count, manual=manual, run_id=run_id)

    def reserve_extra(count):
        engine.store.reserve(scope, task["group_id"], probe_settings, prompt, expected,
                             time.time(), request_count=count, manual=manual,
                             run_id=run_id, extend_id=test_id)
        return True

    probe_settings["_reserve_extra"] = reserve_extra
    probe_settings["_on_mismatch"] = on_mismatch
    try:
        results, outcome, detail = engine._run_benchmark(
            probe_settings, key, cancelled,
            save_partial=lambda partial: engine.store.save_partial(test_id, partial),
            test_allowed=allowed, review_started=lambda: publish("正在复核图片"))
    except Exception:
        _finish_interrupted(engine, scope, test_id, task, {}, key["id"], probe_settings["model"])
        raise
    if not isinstance(results, dict):
        results = {"_review": {"status": "inconclusive"}}
    _tag_source(results, task, key["id"])
    mismatch = fingerprint_match(results.get("_fingerprint") or {}) is False
    if mismatch:
        results["_review"]["fingerprint_mismatch_confirmed"] = True
    if results["_review"].get("binding_unconfirmed"):
        outcome, detail = "inconclusive", "无法确认检测归属"
    elif mismatch:
        outcome, detail = "failed", "模型指纹不匹配"

    if _has_unreviewed_image(results) and cancelled():
        engine.store.save_partial(test_id, results)
        engine._pending_reviews[(scope, test_id)] = (dict(task), results)
        return _latest_summary(engine, scope, task, settings, expected,
                               probe_settings["model"], test_id)

    actual_model = results.get("_review", {}).get("drawing_model", probe_settings["model"])
    engine.store.finish(test_id, outcome, json.dumps(results, ensure_ascii=False), detail,
                        time.time(), drawing_model=actual_model)
    return _latest_summary(engine, scope, task, settings, expected, actual_model, test_id)


def finish_pending(engine, scope, settings, test_key, cancelled, publish):
    """Score retained images with the supplied test key against their original record."""
    completed = []
    pending = getattr(engine, "_pending_reviews", {})
    for (pending_scope, test_id), (task, saved_results) in list(pending.items()):
        if pending_scope != scope:
            continue
        if cancelled():
            break
        if not _has_image(saved_results):
            pending.pop((pending_scope, test_id), None)
            continue

        image_results = {name: saved_results[name] for name, _, _ in TASKS
                         if isinstance(saved_results.get(name), dict)
                         and saved_results[name].get("svg")}
        original_items = list(task.get("items") or [])
        record = engine.store.record(scope, test_id) or {}
        try:
            expected = json.loads(record.get("expected") or "{}")
        except (TypeError, ValueError):
            expected = _expected(settings, original_items)
        if not isinstance(expected, dict) or not expected:
            expected = _expected(settings, original_items)
        model = record.get("model") or task.get("model") or settings["model"]
        review_settings = dict(settings)
        if "score_threshold" in expected:
            review_settings["score_threshold"] = expected["score_threshold"]
        if "map_score_threshold" in expected:
            review_settings["map_score_threshold"] = expected["map_score_threshold"]
        reserve_settings = {**review_settings, "model": model,
                            "effort": record.get("effort") or settings["effort"], "probe_items": [],
                            "review_only": image_results, "fingerprint_only": False}
        review_prompt = json.dumps(
            {name: "review saved image" for name in image_results}, ensure_ascii=False)
        def reserve_extra(count):
            engine.store.reserve(scope, task["group_id"], reserve_settings, review_prompt,
                                 expected, time.time(), request_count=count, extend_id=test_id)
            return True

        reserve_settings["_reserve_extra"] = reserve_extra

        try:
            results, outcome, detail = engine._run_benchmark(
                reserve_settings, test_key, cancelled,
                save_partial=lambda partial: engine.store.save_partial(
                    test_id, _merge_results(saved_results, partial)),
                test_allowed=lambda: not cancelled(),
                review_started=lambda: publish("正在复核已保存图片"),
            )
        except Exception:
            original_source_key = saved_results.get("_review", {}).get("source_key_id")
            _finish_interrupted(engine, scope, test_id, task, saved_results,
                                original_source_key, model)
            pending.pop((pending_scope, test_id), None)
            raise

        if not isinstance(results, dict):
            results = {}
        merged = _merge_results(saved_results, results)
        original_source_key = saved_results.get("_review", {}).get("source_key_id")
        _tag_source(merged, task, original_source_key)
        merged["_review"].update(review_key_id=test_key["id"], review_group_id=test_key["group_id"])
        if cancelled() and _has_unreviewed_image(merged) and not merged["_review"].get("binding_unconfirmed"):
            pending[(scope, test_id)] = (task, merged)
            engine.store.save_partial(test_id, merged)
            continue

        if merged["_review"].get("binding_unconfirmed"):
            outcome, detail = "inconclusive", "无法确认原检测归属"
        elif merged["_review"].get("fingerprint_mismatch_confirmed"):
            outcome, detail = "failed", "模型指纹不匹配"
        actual_model = merged.get("_review", {}).get("drawing_model") or model
        engine.store.finish(test_id, outcome, json.dumps(merged, ensure_ascii=False), detail,
                            time.time(), drawing_model=actual_model)
        pending.pop((pending_scope, test_id), None)
        summary = engine.store.latest(scope, task["group_id"], actual_model,
                                      reserve_settings["effort"], expected, summary=True)
        completed.append(summary or _latest_summary(
            engine, scope, task, reserve_settings, expected, actual_model, test_id))
    return completed
