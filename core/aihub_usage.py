"""Sanitized, identity-bound terminal evidence for post-switch observation."""

from datetime import datetime
import hashlib


def cc_switch_health(connection, provider_id, app_type, since, now):
    """Judge recent upstream health from this provider's proxy request logs."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(proxy_request_logs)")}
    error_columns = [name for name in ("error_message", "error", "message") if name in columns]
    selected = ["rowid", "created_at", "status_code"]
    selected.extend(error_columns)
    rows = connection.execute(
        f"SELECT {', '.join(selected)} FROM proxy_request_logs "
        "WHERE provider_id=? AND app_type=? AND data_source='proxy' "
        "AND created_at>=? AND created_at>? AND created_at<=? "
        "ORDER BY created_at ASC, rowid ASC",
        (provider_id, app_type, now - 60, since, now),
    ).fetchall()

    events = []
    for row in rows:
        try:
            at = float(row["created_at"] if hasattr(row, "keys") else row[1])
            status = int(row["status_code"] if hasattr(row, "keys") else row[2])
        except (TypeError, ValueError, OverflowError, IndexError, KeyError):
            continue
        if not now - 60 <= at <= now:
            continue
        message = " ".join(str(row[3 + index] or "")
                            for index in range(len(error_columns))).lower()
        if 200 <= status < 300:
            outcome, error_type = "success", ""
        elif status == 408:
            outcome, error_type = "failed", "network"
        elif 500 <= status < 600:
            outcome, error_type = "failed", "server"
        elif status == 0 and any(term in message for term in (
                "connection", "connect", "dns", "resolve", "timeout", "timed out",
                "network", "socket", "tls", "reset", "unreachable", "refused")):
            outcome, error_type = "failed", "network"
        else:
            continue
        events.append({"at": at, "status": status, "outcome": outcome,
                       "error_type": error_type})

    counts = {"count_60s": len(events), "count_10s": 0}
    successes = {"success_60s": sum(event["outcome"] == "success" for event in events),
                 "success_10s": 0}
    recent = [event for event in events if event["at"] >= now - 10]
    counts["count_10s"] = len(recent)
    successes["success_10s"] = sum(event["outcome"] == "success" for event in recent)

    failed_events = [event for event in events if event["outcome"] == "failed"]
    failed_streak = 0
    for event in reversed(events):
        if event["outcome"] != "failed":
            break
        failed_streak += 1
    latest_failure = failed_events[-1] if failed_events else None
    latest_six_failures = events[-6:] if failed_streak >= 6 else []
    streak_spans = (latest_six_failures[-1]["at"] - latest_six_failures[0]["at"]
                    if latest_six_failures else 0)
    failure_span = (failed_events[-1]["at"] - failed_events[0]["at"]
                    if len(failed_events) > 1 else 0)
    success_60s = successes["success_60s"] / counts["count_60s"] if events else None
    success_10s = successes["success_10s"] / counts["count_10s"] if recent else None
    latest_is_recent_failure = bool(latest_failure and latest_failure is events[-1]
                                    and latest_failure["at"] >= now - 10)
    a_trigger = bool(success_60s is not None and success_10s is not None
                      and success_60s < 0.8 and success_10s < 0.9
                      and len(failed_events) >= 6 and len(recent) > 0
                      and sum(event["outcome"] == "failed" for event in recent) >= 2
                      and failure_span >= 15 and latest_is_recent_failure)
    b_trigger = bool(failed_streak >= 6 and streak_spans >= 10
                     and latest_is_recent_failure)

    return {
        "success_60s": success_60s,
        "success_10s": success_10s,
        **counts,
        "unstable": a_trigger or b_trigger,
        "failed_streak": failed_streak,
        "error_type": latest_failure["error_type"] if latest_failure else "",
    }


def monitor_interval(health, active, last_error_at, now):
    """Return the health monitor cadence in seconds."""
    health = health or {}
    failed_streak = health.get("failed_streak", 0)
    try:
        failed_streak = max(0, int(failed_streak))
    except (TypeError, ValueError, OverflowError):
        failed_streak = 0
    recovering = False
    if last_error_at is not None:
        try:
            recovering = 0 <= now - float(last_error_at) <= 30
        except (TypeError, ValueError, OverflowError):
            pass
    if recovering:
        return 2
    if health.get("unstable") or failed_streak:
        return 5 if active else 30
    return 5 if active else 30


def usage_events(rows, key_id, group_id, model, since, now):
    events = []
    for row in rows:
        if not isinstance(row, dict) or (
                str(row.get("api_key_id")) != str(key_id)
                or str(row.get("group_id")) != str(group_id) or row.get("model") != model):
            continue
        try:
            timestamp = datetime.fromisoformat(str(row.get("created_at", "")).replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                raise ValueError("调用记录缺少明确时区")
            at = timestamp.timestamp()
            if not since <= at <= now:
                continue
        except (TypeError, ValueError, OverflowError):
            raise ValueError("匹配的调用记录时间无法核对") from None
        try:
            code = int(row.get("status_code") or row.get("http_status") or 0)
            output = int(row.get("output_tokens") or 0) > 0 or int(row.get("image_count") or 0) > 0
        except (TypeError, ValueError, OverflowError):
            events.append({"id": hashlib.sha256(f"malformed:{at}".encode()).hexdigest(),
                           "at": at, "outcome": "unknown", "error_type": ""})
            continue
        status = str(row.get("status", "")).lower()
        if not code and status.isdigit():
            code = int(status)
        failed = (code >= 400 or row.get("success") is False or row.get("is_error") is True
                  or bool(row.get("error")) or status in (
                      "failed", "error", "rejected", "timeout", "timed_out"))
        category = ("network" if code == 408 or status in ("timeout", "timed_out") else
                    "server" if 500 <= code < 600 else "rate_limit" if code == 429 else
                    "rejected" if 400 <= code < 500 else "other")
        identifier = row.get("request_id") or row.get("id")
        # Unknown/cancelled rows interrupt a streak. Missing output never proves failure.
        outcome = ("unknown" if status in ("cancelled", "canceled", "incomplete", "aborted", "running", "pending")
                   else "failed" if failed and identifier is not None else
                   "success" if output and not failed else "unknown")
        identity = str(identifier) if identifier is not None else f"unknown:{at}"
        events.append({"id": hashlib.sha256(identity.encode()).hexdigest(), "at": at,
                       "outcome": outcome, "error_type": category if outcome == "failed" else ""})
    return events


def failure_streak(events, allowed_types):
    """Deduplicate retries/pages, and require an unambiguous chronological suffix."""
    unique = {}
    for event in events:
        previous = unique.get(event["id"])
        if previous and previous != event:
            event = {**event, "at": max(previous["at"], event["at"]), "outcome": "unknown"}
        unique[event["id"]] = event
    count = 0
    # Conflicting outcomes at the same timestamp have no reliable ordering.
    grouped = {}
    for event in unique.values():
        grouped.setdefault(event["at"], []).append(event)
    for at in sorted(grouped):
        batch = grouped[at]
        if all(event["outcome"] == "failed" and event["error_type"] in allowed_types for event in batch):
            count += len(batch)
        else:
            count = 0
    return count
