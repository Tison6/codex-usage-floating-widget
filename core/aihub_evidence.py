"""Read reusable, binding-owned AIHub quality evidence from history."""

import json
import math

from core.aihub_fingerprint import fingerprint_match
from core.aihub_quality import TASK_NAMES, single_task_name
from core.aihub_visual_review import (
    INITIAL_SCORE_THRESHOLD, MAP_SCORE_THRESHOLD, score_assessment,
)
from core.iq_history_review import reviewed_record


DEFAULT_TTLS = {
    "high": (15 * 60, 30 * 60, 60 * 60),
    "normal": (30 * 60, 60 * 60, 120 * 60),
    "low": (60 * 60, 120 * 60, 240 * 60),
}
DRAWING_TASKS = {"map": "世界地图", "skeleton": "人体骨架"}
HISTORY_WINDOW_SECONDS = 6 * 60 * 60


def _seconds(settings, field, fallback):
    try:
        value = float(settings.get(field, fallback))
    except (TypeError, ValueError, OverflowError):
        value = fallback
    return max(0.0, value * 60 if field.endswith("_ttl") else value)


def _decoded(value):
    try:
        result = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def _binding_matches(connection, row, answer, scope, group_id):
    """Require a run's tested key to have read back the tested group."""
    review = answer.get("_review")
    if isinstance(review, dict) and review.get("source_group_id") is not None:
        return (not review.get("binding_unconfirmed")
                and str(review["source_group_id"]) == str(group_id))
    run_id = row.get("run_id")
    if run_id is None:
        # Pre-routing history has no key ownership metadata.
        return True
    run = connection.execute(
        "SELECT payload FROM routing_runs WHERE id=? AND scope=?", (run_id, scope)
    ).fetchone()
    if not run:
        return False
    roles = _decoded(run["payload"]).get("roles")
    if not isinstance(roles, dict):
        return False
    matching_roles = [role for role in roles.values() if isinstance(role, dict)
                      and str(role.get("after_group_id")) == str(group_id)]
    if matching_roles:
        return True
    role_ids = [str(role.get("key_id")) for role in roles.values() if isinstance(role, dict)]
    if not role_ids:
        return False
    placeholders = ",".join("?" for _ in role_ids)
    switch = connection.execute(
        f"SELECT 1 FROM switches WHERE scope=? AND run_id=? AND status='confirmed' "
        f"AND CAST(new_group AS TEXT)=? AND CAST(key_id AS TEXT) IN ({placeholders}) "
        "AND at<=? LIMIT 1",
        (scope, run_id, str(group_id), *role_ids, row.get("started", 0)),
    ).fetchone()
    return switch is not None


def _empty_item():
    return {"at": 0, "status": "unknown", "latest_status": "unknown", "model": "",
            "valid": False, "expires": 0, "id": None, "score": None, "confidence": 0.0,
            "last_attempt_at": 0, "latest_id": None}


def _timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        finite = math.isfinite(value)
    except OverflowError:
        return None
    if not finite or value <= 0:
        return None
    return float(value)


def _latest_attempt(item, at, identifier, status):
    if at > item["last_attempt_at"] or (
            at == item["last_attempt_at"] and (item["latest_id"] is None or identifier > item["latest_id"])):
        item["last_attempt_at"] = at
        item["latest_status"] = status
        item["latest_id"] = identifier
        return True
    return False


def _set_evidence(item, *, at, status, model, identifier, score, confidence, ttl):
    # An unknown attempt is visible through latest_status without discarding an
    # unexpired pass or leaving an explicit failure unresolved.
    if status == "unknown" and item["at"]:
        return
    if at < item["at"]:
        return
    item.update(at=at, status=status, model=model or "", id=identifier,
                score=score, confidence=confidence, expires=at + ttl)
    item["valid"] = bool(status == "passed" and at > 0 and ttl > 0)


def _fingerprint_outcome(sample):
    match = fingerprint_match(sample)
    if match is True:
        return "passed", sample.get("confidence", 0.0)
    if match is False:
        return "failed", 1.0
    return "unknown", sample.get("confidence", 0.0)


def _valid_confidence(value):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and 0 <= value <= 1)


def _record_tasks(record, settings):
    expected = _decoded(record.get("expected"))
    single = single_task_name(expected)
    results = record.get("score_evidence") or {}
    if not isinstance(results, dict):
        return {}
    review_done = record.get("score_review_completed", False)
    assessment = score_assessment(
        results, settings.get("score_threshold", INITIAL_SCORE_THRESHOLD),
        review_done, legacy=False,
        map_threshold=settings.get("map_score_threshold", MAP_SCORE_THRESHOLD),
    )
    if single and single not in TASK_NAMES:
        return {}
    allowed = (single,) if single else TASK_NAMES
    return {name: assessment["tasks"].get(name, {"status": "inconclusive"})
            for name in allowed}


def evidence_by_group(store, scope, settings, band, now):
    """Return current evidence and the latest attempt state for each group.

    TTL settings are expressed in minutes. History access is read-only.
    """
    if band not in DEFAULT_TTLS:
        raise ValueError("band must be 'high', 'normal', or 'low'")
    fp_default, recent_default, image_default = DEFAULT_TTLS[band]
    fp_ttl = _seconds(settings, f"{band}_fp_ttl", fp_default / 60)
    recent_ttl = _seconds(settings, f"{band}_recent_ttl", recent_default / 60)
    image_ttl = _seconds(settings, f"{band}_image_ttl", image_default / 60)
    high_probe_model = settings.get("high_probe_model")
    drawing_model = settings.get("model", "")
    fingerprint_model = settings.get("fingerprint_model") or settings.get("model", "")
    score_settings = {
        "score_threshold": settings.get("score_threshold", INITIAL_SCORE_THRESHOLD),
        "map_score_threshold": settings.get("map_score_threshold", MAP_SCORE_THRESHOLD),
    }

    with store.connect() as connection:
        recent_cutoff = now - HISTORY_WINDOW_SECONDS
        rows = connection.execute(
            "SELECT t.*,coalesce(t.answer,s.payload) AS evidence_payload "
            "FROM tests t LEFT JOIN iq_result_summaries s ON s.test_id=t.id "
            "WHERE t.scope=? AND t.status NOT IN ('cleared','running') "
            "AND t.finished IS NOT NULL AND t.finished>=? AND t.finished<=? AND t.finished>=t.started "
            "ORDER BY t.group_id DESC,t.finished DESC,t.id DESC", (scope, recent_cutoff, now)
        ).fetchall()
        by_group = {}
        decisive = {}
        fingerprint_attempts = {}
        for raw in rows:
            row = dict(raw)
            started = _timestamp(row.get("started"))
            finished = _timestamp(row.get("finished"))
            if started is None or finished is None or finished < started or finished > now:
                continue
            group_id = str(row["group_id"])
            group = by_group.setdefault(group_id, {
                "fingerprint": _empty_item(), "map": _empty_item(),
                "skeleton": _empty_item(), "_recent_at": 0,
            })
            group_decisive = decisive.setdefault(group_id, set())
            answer = _decoded(row.get("evidence_payload"))
            sample = answer.get("_fingerprint")
            if isinstance(sample, dict):
                requested = sample.get("requested_model") or row.get("model")
                sample_at = (finished if "sampled_at" not in sample
                             else _timestamp(sample.get("sampled_at")))
                if (row.get("status") != "cancelled" and requested == fingerprint_model
                        and not sample.get("reused")
                        and sample.get("status") != "cancelled"
                        and sample_at is not None
                        and started <= sample_at <= finished
                        and not answer.get("_review", {}).get("binding_unconfirmed")
                        and _binding_matches(connection, row, answer, scope, row["group_id"])):
                    fingerprint_attempts.setdefault(group_id, []).append(
                        (sample_at, row["id"], requested, sample))

            if row.get("expected") == json.dumps({"fingerprint_only": True}):
                continue
            actual_model = row.get("model") or ""
            allowed_models = {drawing_model, fingerprint_model, high_probe_model} - {None, ""}
            if actual_model not in allowed_models:
                continue
            if row.get("effort") != settings.get("effort", row.get("effort")):
                continue
            if not _binding_matches(connection, row, answer, scope, row["group_id"]):
                continue
            expected = _decoded(row.get("expected"))
            planned_task = single_task_name(expected)
            possible_tasks = (planned_task,) if planned_task in TASK_NAMES else TASK_NAMES
            unresolved_tasks = [task for key, task in DRAWING_TASKS.items()
                                if task in possible_tasks and key not in group_decisive]
            if not unresolved_tasks:
                continue
            record = reviewed_record(connection, row)
            if (record.get("payload_archived_at") or record.get("status") == "cancelled"
                    or record.get("status") == "fingerprint"):
                continue
            tasks = _record_tasks(record, score_settings)
            finished = record.get("finished") or 0
            for output_key, task_name in DRAWING_TASKS.items():
                if task_name not in unresolved_tasks:
                    continue
                if task_name not in tasks:
                    continue
                verdict = tasks[task_name]
                outcome = verdict.get("status", "inconclusive")
                if outcome not in ("passed", "failed"):
                    outcome = "unknown"
                item = group[output_key]
                _latest_attempt(item, finished, record["id"], outcome)
                if outcome in ("passed", "failed"):
                    group_decisive.add(output_key)
                    _set_evidence(item, at=finished, status=outcome, model=actual_model,
                                  identifier=record["id"], score=(record.get("score_evidence") or {}).get(
                                      task_name, {}).get("score"),
                                  confidence=1.0, ttl=image_ttl)
                score_item = (record.get("score_evidence") or {}).get(task_name) or {}
                score = score_item.get("score")
                if (outcome == "passed" and score_item.get("image_available")
                        and 0 <= now - finished < recent_ttl):
                    group["_recent_at"] = max(group["_recent_at"], finished)

        for group_id, attempts in fingerprint_attempts.items():
            item = by_group[group_id]["fingerprint"]
            decisive_found = False
            for sample_at, identifier, requested, sample in sorted(
                    attempts, key=lambda attempt: (attempt[0], attempt[1]), reverse=True):
                outcome, confidence = _fingerprint_outcome(sample)
                if not _valid_confidence(confidence):
                    confidence = 0.0
                _latest_attempt(item, sample_at, identifier, outcome)
                if outcome in ("passed", "failed") and not decisive_found:
                    _set_evidence(item, at=sample_at, status=outcome, model=requested,
                                  identifier=identifier, score=None, confidence=confidence,
                                  ttl=fp_ttl)
                    decisive_found = True

    result = {}
    for group_id, group in by_group.items():
        fingerprint = group["fingerprint"]
        fingerprint["valid"] = bool(
            fingerprint["status"] == "passed" and fingerprint["latest_status"] == "passed"
            and fingerprint["at"] > 0
            and now < fingerprint["expires"] and now >= fingerprint["at"]
        )
        if not fingerprint["valid"] and fingerprint["status"] == "passed":
            fingerprint["status"] = "unknown"
        for name in ("map", "skeleton"):
            item = group[name]
            item["valid"] = bool(
                item["status"] == "passed" and item["at"] > 0
                and now < item["expires"] and now >= item["at"]
            )
            if not item["valid"] and item["status"] == "passed":
                item["status"] = "unknown"
        items = (fingerprint, group["map"], group["skeleton"])
        failed = any(item["status"] == "failed" for item in items)
        recent = bool(group["_recent_at"] and now - group["_recent_at"] < recent_ttl)
        complete = (fingerprint["valid"] and group["map"]["valid"]
                    and group["skeleton"]["valid"] and recent)
        fresh_image_pass = any(
            group[name]["status"] == "passed" and group[name]["at"] > 0
            and now - group[name]["at"] < image_ttl
            for name in ("map", "skeleton")
        )
        eligible = bool(complete and not failed)
        group.update(eligible=eligible,
                     temporary=bool(fingerprint["valid"] and recent and fresh_image_pass
                                    and not failed and not eligible),
                     failed=failed, recent=recent)
        group.pop("_recent_at", None)
        result[group_id] = group
    return result
