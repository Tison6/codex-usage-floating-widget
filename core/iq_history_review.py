"""Versioned reviews of saved drawings. Original tests and assets stay intact."""

import json
import time

import requests

from core.aihub_quality import HISTORY_TASK_NAMES, TASK_NAMES, parse_drawing, single_task_name
from core.aihub_visual_review import (
    MAP_SCORE_THRESHOLD, REVIEW_VERSION, apply_review_verdict, parse_review, review_input,
    review_output_contract, score_assessment,
)
from core.iq_result_summary import initialize_result_summaries, saved_result_summary


def initialize_reviews(connection):
    initialize_result_summaries(connection)
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS iq_reviews (
            id INTEGER PRIMARY KEY, test_id INTEGER NOT NULL, scope TEXT NOT NULL,
            version TEXT NOT NULL, started REAL NOT NULL, finished REAL,
            state TEXT NOT NULL, verdicts TEXT, outcome TEXT, detail TEXT,
            model TEXT, reserved REAL NOT NULL, accounted REAL);
        CREATE INDEX IF NOT EXISTS iq_reviews_record ON iq_reviews(test_id,version,id DESC);
        CREATE INDEX IF NOT EXISTS iq_reviews_budget ON iq_reviews(scope,started);
        CREATE UNIQUE INDEX IF NOT EXISTS iq_reviews_running ON iq_reviews(test_id,version)
            WHERE state='running';
    """)


def review_spent(connection, scope, day_start):
    return connection.execute(
        "SELECT coalesce(sum(coalesce(accounted,reserved)),0) FROM iq_reviews "
        "WHERE (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
        "(SELECT account FROM account_scopes WHERE scope=?))) AND started>=?",
        (scope, scope, day_start)).fetchone()[0]


def _asset_refs(connection, test_id):
    return connection.execute(
        "SELECT refs.path,refs.digest FROM iq_asset_refs refs JOIN iq_assets assets ON assets.digest=refs.digest "
        "WHERE refs.test_id=?", (test_id,)).fetchall()


def _archived_results(connection, test_id, refs):
    results = saved_result_summary(connection, test_id, None)
    for ref in refs:
        try:
            path = json.loads(ref["path"])
        except (ValueError, TypeError):
            continue
        if (isinstance(path, list) and len(path) == 2 and path[0] in HISTORY_TASK_NAMES
                and path[1] in ("svg", "raw_output")):
            results.setdefault(path[0], {})[path[1]] = {"$iq_asset": ref["digest"]}
    return results


def _asset_content(connection, source):
    if not isinstance(source, dict):
        return source
    digest = source.get("$iq_asset")
    if not isinstance(digest, str):
        return None
    row = connection.execute("SELECT content FROM iq_assets WHERE digest=?", (digest,)).fetchone()
    return row[0] if row else None


def reviewed_record(connection, record, full=False):
    if record is None:
        return None
    record = dict(record)
    metadata = connection.execute("SELECT answer,expected FROM tests WHERE id=?", (record["id"],)).fetchone()
    try:
        original = json.loads((metadata[0] if metadata else None) or "{}")
    except (ValueError, TypeError):
        original = {}
    if not isinstance(original, dict):
        original = {}
    refs = _asset_refs(connection, record["id"])
    if metadata and metadata[0] is None:
        original = _archived_results(connection, record["id"], refs)
    if isinstance(original.get("_fingerprint"), dict):
        record["fingerprint"] = original["_fingerprint"]
    review_state = original.get("_review")
    expected = record.get("expected", metadata[1] if metadata else None)
    planned_task = single_task_name(expected)
    if planned_task:
        record.setdefault("expected", expected)
    single_task = planned_task or single_task_name(review_state)
    history_names = (single_task,) if single_task else HISTORY_TASK_NAMES
    review = connection.execute(
        "SELECT * FROM iq_reviews WHERE test_id=? AND state='completed' "
        "ORDER BY CASE WHEN model='manual' THEN 0 WHEN version=? THEN 1 ELSE 2 END,id DESC LIMIT 1",
        (record["id"], REVIEW_VERSION)).fetchone()
    verdicts = None
    if review:
        try:
            saved_verdicts = json.loads(review["verdicts"])
            verdicts = parse_review(review["verdicts"], tuple(saved_verdicts))
            if single_task:
                verdicts = {name: item for name, item in verdicts.items() if name == single_task}
            for verdict in verdicts.values():
                verdict.setdefault("score", None)
        except (ValueError, TypeError, AttributeError):
            pass
    if verdicts:
        record.update(review_version=review["version"], reviewed_at=review["finished"],
                      review_status=review["outcome"], review_detail=review["detail"],
                      review_model=review["model"], review_estimated=review["accounted"],
                      scores={name: item.get("score") for name, item in verdicts.items()})
        if full:
            try:
                results = json.loads(record.get("answer") or "{}")
            except (ValueError, TypeError):
                results = {}
            if isinstance(results, dict):
                for name, verdict in verdicts.items():
                    item = results.setdefault(name, {})
                    if isinstance(item, dict):
                        item["original_status"] = item.get("status")
                        item["original_reason"] = item.get("reason")
                        item["original_score"] = item.get("score")
                        apply_review_verdict(item, verdict)
                record["answer"] = json.dumps(results, ensure_ascii=False)
    else:
        record["scores"] = {name: item.get("score") if isinstance(item, dict) else None
                            for name, item in ((name, original.get(name)) for name in history_names if name in original or name in TASK_NAMES)}
    # Check shared SVG existence without loading full drawings into history lists.
    assets = {ref["digest"] for ref in refs}
    evidence = {}
    for name in history_names:
        if name not in original and name not in TASK_NAMES:
            continue
        item = original.get(name)
        item = dict(item) if isinstance(item, dict) else {}
        source = item.get("svg") or item.get("raw_output")
        digest = source.get("$iq_asset") if isinstance(source, dict) else None
        has_asset = isinstance(digest, str) and digest in assets
        image_available = bool(item.get("svg")) and has_asset
        if has_asset and not item.get("svg") and not item.get("error"):
            # Very old records may contain an actual drawing in raw_output.
            source = _asset_content(connection, source)
        if isinstance(source, str) and source:
            try:
                number, _ = parse_drawing(source, not item.get("svg") and name == "综合题")
                image_available = True
                if item.get("number") is None and number is not None:
                    item["number"] = number
            except (ValueError, TypeError):
                pass
        evidence[name] = {key: item[key] for key in ("number", "score", "status", "reason", "error", "error_code")
                          if key in item}
        evidence[name]["image_available"] = image_available
        if verdicts and name in verdicts:
            apply_review_verdict(evidence[name], verdicts[name])
    if single_task:
        evidence["_review"] = {"single_task": single_task}
    if isinstance(review_state, dict) and review_state.get("error"):
        record["score_review_error"] = review_state["error"]
    record["score_review_version"] = review["version"] if verdicts else (
        review_state.get("version") if isinstance(review_state, dict) else None)
    record["score_review_current"] = record["score_review_version"] == REVIEW_VERSION
    if isinstance(review_state, dict) and review_state.get("text_outcome"):
        record["text_status"] = review_state["text_outcome"]
    record["score_review_completed"] = bool(verdicts or (
        isinstance(review_state, dict) and review_state.get("status") == "completed"))
    record["score_evidence"] = evidence
    return record


def preview_record(record, threshold, map_threshold=MAP_SCORE_THRESHOLD):
    """Return a current-policy comparison while preserving all recorded conclusions."""
    if record is None:
        return None
    assessment = score_assessment(record.get("score_evidence") or {}, threshold,
                                  record.get("score_review_completed", False), legacy=False,
                                  map_threshold=map_threshold)
    return {**record, "score_threshold": assessment["threshold"], "map_score_threshold": map_threshold,
            "threshold_status": assessment["status"], "threshold_detail": assessment["detail"],
            "threshold_tasks": assessment["tasks"]}


def reserve_review(store, record, settings, names):
    from core.aihub_automation import AutomationError
    from datetime import datetime, timedelta, timezone

    now = time.time()
    day_start = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()
    reserve = max(0.001, float(settings["test_reserve_usd"]))
    with store.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = connection.execute(
            "SELECT id FROM iq_reviews WHERE test_id=? AND version=? AND state='running'",
            (record["id"], REVIEW_VERSION)).fetchone()
        completed = connection.execute(
            "SELECT verdicts FROM iq_reviews WHERE test_id=? AND version=? AND state='completed' "
            "AND model IS NOT 'manual' ORDER BY id DESC LIMIT 1", (record["id"], REVIEW_VERSION)).fetchone()
        if existing:
            return None
        prior = {}
        if completed:
            try:
                previous = parse_review(completed["verdicts"], names, require_scores=True)
            except (TypeError, ValueError):
                return None
            prior = {name: item for name, item in previous.items() if item["score"] is not None}
            if len(prior) == len(names):
                return None
        scope = record["scope"]
        spent = connection.execute(
            "SELECT coalesce(sum(coalesce(accounted,reserved)),0) FROM tests "
            "WHERE (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
            "(SELECT account FROM account_scopes WHERE scope=?))) AND started>=?",
            (scope, scope, day_start)).fetchone()[0]
        spent += review_spent(connection, scope, day_start)
        limit = float(settings["daily_budget_usd"])
        if limit > 0 and spent + reserve > limit + 1e-9:
            raise AutomationError("历史重评的今日估算费用已达到预算")
        cursor = connection.execute(
            "INSERT INTO iq_reviews(test_id,scope,version,started,state,reserved) VALUES(?,?,?,?,'running',?)",
            (record["id"], record["scope"], REVIEW_VERSION, now, reserve))
        return cursor.lastrowid, prior


def saved_drawings(connection, record):
    if not record:
        return {}, []
    if record["payload_archived_at"] is not None and not record["answer"]:
        results = _archived_results(connection, record["id"], _asset_refs(connection, record["id"]))
    else:
        try:
            results = json.loads(record["answer"] or "{}")
        except (ValueError, TypeError):
            return {}, []
        if not isinstance(results, dict):
            return {}, []
    original_review = results.get("_review")
    single_task = single_task_name(record.get("expected")) or single_task_name(original_review)
    if single_task:
        review_state = dict(original_review) if isinstance(original_review, dict) else {}
        review_state["single_task"] = single_task
        results["_review"] = review_state
    readable = []
    for name in (single_task,) if single_task else TASK_NAMES:
        item = results.get(name)
        if not isinstance(item, dict):
            continue
        for field in ("svg", "raw_output"):
            source = _asset_content(connection, item.get(field))
            if not isinstance(source, str) or not source:
                continue
            try:
                item["svg"] = parse_drawing(source, False)[1]
            except (ValueError, TypeError):
                continue
            readable.append(name)
            break
    return results, readable


def review_history(engine, config, cancelled=lambda: False, progress=lambda result: None, test_ids=None,
                   *, pause_requested=lambda: False):
    from core.aihub_automation import AutomationError, ProbeError, options, run_probe, scope_for

    settings = options(config)
    api = engine._account(config, settings)
    keys = api.keys()
    scope = scope_for(settings, config.get("aihub_email", ""))
    engine.store.register_scopes(settings, config.get("aihub_email", ""), [key["id"] for key in keys])
    key = next((key for key in keys if str(key["id"]) == str(settings["key_id"])), None)
    if not key or not key.get("key"):
        raise AutomationError("请先在设置选择有效的测试 key")
    if key.get("status") not in (None, "active", "enabled", 1):
        raise AutomationError("测试 key 已停用")
    with engine.store.connect() as connection:
        rows = connection.execute(
            "SELECT id,scope FROM tests WHERE finished IS NOT NULL "
            "AND (payload_archived_at IS NULL OR answer IS NOT NULL OR EXISTS ("
            "SELECT 1 FROM iq_asset_refs refs JOIN iq_assets assets ON assets.digest=refs.digest "
            "WHERE refs.test_id=tests.id)) "
            "AND (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
            "(SELECT account FROM account_scopes WHERE scope=?))) ORDER BY id", (scope, scope)).fetchall()
    if test_ids is not None:
        rows = [row for row in rows if row["id"] in test_ids]
    summary = dict(total=len(rows), completed=0, skipped=0, failed=0, cancelled=False)
    consecutive_failures = 0
    for index, row in enumerate(rows):
        if cancelled():
            summary["cancelled"] = True
            break
        if pause_requested():
            summary["remaining_ids"] = {item["id"] for item in rows[index:]}
            summary["stop_reason"] = "已完成当前复核，等待手动检测"
            break
        # Re-review the saved inputs before any display verdicts are applied.
        with engine.store.connect() as connection:
            saved = connection.execute(
                "SELECT id,scope,expected,answer,payload_archived_at FROM tests WHERE id=? AND scope=?",
                (row["id"], row["scope"])).fetchone()
            record = dict(saved) if saved else None
            results, names = saved_drawings(connection, record)
        original_review = results.get("_review")
        single_task = single_task_name(original_review)
        planned_names = (single_task,) if single_task else TASK_NAMES
        already_scored = False
        if (isinstance(original_review, dict) and original_review.get("version") == REVIEW_VERSION
                and original_review.get("status") == "completed"):
            try:
                original_scores = parse_review(json.dumps({name: results.get(name) for name in names}),
                                               names, require_scores=True)
                already_scored = all(item["score"] is not None for item in original_scores.values())
            except (ValueError, TypeError):
                pass
        if not names or already_scored:
            summary["skipped"] += 1
            continue
        reservation = reserve_review(engine.store, record, settings, names)
        if reservation is None:
            summary["skipped"] += 1
            continue
        review_id, prior = reservation
        sent, rejected = False, False
        state, detail, verdicts, outcome = "failed", "复核未完成", {}, "inconclusive"
        review_settings = {**settings, "model": "gpt-6.2-sol", "effort": "low"}
        try:
            if cancelled():
                raise AutomationError("已取消历史重评")
            progress({**summary, "record_id": record["id"], "reviewing": True})
            content = review_input(results, ())
            readable = []
            for name in names:
                if name in prior:
                    continue
                try:
                    content.extend(review_input(results, (name,))[1:-1])
                    readable.append(name)
                except (ValueError, TypeError):
                    continue
            if not readable:
                raise ValueError("原检测没有可渲染的图片")
            content.append(review_output_contract(readable))
            restrictions = key.get("model_restrictions") or []
            if restrictions and review_settings["model"] not in restrictions:
                raise ProbeError("测试 key 无权访问复核模型", rejected=True)
            sent = True
            probe_context = ({"cancelled": cancelled, "session": engine.api.session, "stage": "历史看图复核"}
                             if engine.probe is run_probe else {})
            output = engine.probe(settings["base_url"], key["key"], review_settings, content, **probe_context)
            verdicts = parse_review(output, readable, require_scores=True)
            verdicts.update(prior)
            for name in planned_names:
                if not isinstance(results.get(name), dict):
                    results[name] = {}
                if name not in verdicts:
                    verdicts[name] = {"status": "inconclusive", "score": None, "reason": "原检测未保存可读取的图片"}
                apply_review_verdict(results[name], verdicts[name])
            outcome = score_assessment(results, settings["score_threshold"], review_completed=True,
                                       map_threshold=settings["map_score_threshold"])["status"]
            detail = " · ".join(f"{name} {item['reason']}" for name, item in verdicts.items())
            state = "completed"
            summary["completed"] += 1
            consecutive_failures = 0
        except (ValueError, TypeError, AutomationError, requests.RequestException) as error:
            rejected = isinstance(error, ProbeError) and error.rejected
            state = "cancelled" if cancelled() else "failed"
            detail = str(error) if isinstance(error, (AutomationError, ValueError)) else "历史复核请求失败"
            summary["failed"] += int(state == "failed")
            # Local unreadable images must not prevent later valid records from being reviewed.
            consecutive_failures += int(state == "failed" and sent)
            if isinstance(error, ProbeError) and rejected:
                summary["stop_reason"] = detail
            elif consecutive_failures >= 3:
                summary["stop_reason"] = "连续三次复核失败，暂停请求，可稍后继续"
        finally:
            with engine.store.connect() as connection:
                connection.execute(
                    "UPDATE iq_reviews SET finished=?,state=?,verdicts=?,outcome=?,detail=?,model=?,"
                    "accounted=CASE WHEN ? THEN reserved ELSE 0 END WHERE id=?",
                    (time.time(), state, json.dumps(verdicts, ensure_ascii=False), outcome, detail,
                     review_settings["model"], int(sent and not rejected), review_id))
        progress({**summary, "record_id": record["id"], "reviewing": False})
        if summary.get("stop_reason"):
            break
    summary["cancelled"] = cancelled()
    return summary
