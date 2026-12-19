"""Keep small, versioned IQ evidence after drawing payloads are retired."""

import json

from core.aihub_quality import HISTORY_TASK_NAMES


TASK_FIELDS = ("number", "score", "status", "reason", "error", "original_status",
               "original_reason", "original_score", "effort", "billing", "error_code")
REVIEW_FIELDS = ("status", "version", "model", "effort", "text_outcome", "error",
                 "score_threshold", "map_score_threshold", "billing", "single_task")


def result_summary(answer):
    try:
        results = json.loads(answer or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(results, dict):
        return {}
    summary = {}
    for name in HISTORY_TASK_NAMES:
        item = results.get(name)
        if isinstance(item, dict):
            summary[name] = {field: item[field] for field in TASK_FIELDS if field in item}
    fingerprint = results.get("_fingerprint")
    if isinstance(fingerprint, dict):
        fields = ("status", "prediction", "confidence", "used_outputs", "model_version", "reference_built_at",
                  "in_reference", "error_code", "requested_model", "sampled_at")
        summary["_fingerprint"] = {key: fingerprint[key] for key in fields if key in fingerprint}
    review = results.get("_review")
    if isinstance(review, dict):
        summary["_review"] = {field: review[field] for field in REVIEW_FIELDS if field in review}
    return summary


def initialize_result_summaries(connection):
    connection.execute(
        "CREATE TABLE IF NOT EXISTS iq_result_summaries ("
        "test_id INTEGER PRIMARY KEY, version INTEGER NOT NULL, payload TEXT NOT NULL)")


def saved_result_summary(connection, test_id, answer):
    if answer is not None:
        return result_summary(answer)
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='iq_result_summaries'").fetchone()
    if exists:
        row = connection.execute(
            "SELECT payload FROM iq_result_summaries WHERE test_id=?", (test_id,)).fetchone()
        if row:
            return result_summary(row[0])
    return {}
