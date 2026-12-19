"""Persistent AIHub notices keyed by account, main key and source evidence."""

import hashlib
import json

from core.square_alerts import DEFAULT_ALERT_COLORS, alert_colors


ALERT_KINDS = ("degradation", "recommendation")


def alert_scope(settings, email):
    identity = [str(settings.get("base_url", "https://aihub.dog")).rstrip("/").casefold(),
                str(email or "").strip().casefold(),
                str(settings.get("main_key_id") or settings.get("key_id") or "")]
    return _identity(identity)


def _identity(values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def colors_for(settings, kind):
    return alert_colors(settings.get(kind + "_alert_colors"))


def current_main_health(status):
    """Use a main-health verdict only for the matching group binding."""
    health_group = status.get("main_health_group_id")
    current = status.get("main_group_id")
    if current is None or health_group is None or str(current) != str(health_group):
        return "unknown"
    health = status.get("main_health")
    if isinstance(health, dict):
        health = health.get("status")
    return health if health in ("passed", "failed", "partial", "inconclusive") else "unknown"


def iq_role_states(status):
    """Resolve display states for each actual key binding."""
    main = current_main_health(status)
    main_group = status.get("main_group_id")
    test_group = status.get("test_group_id")
    testing_group = status.get("testing_group_id")
    test_running = (test_group is not None and testing_group is not None
                    and str(test_group) == str(testing_group))
    same_key = status.get("shared_key") is True
    main_running = (main_group is not None and testing_group is not None
                    and str(main_group) == str(testing_group)
                    and (same_key or status.get("testing_main")))
    if main_running:
        main = "running"
    if same_key:
        direct = status.get("direct_main_result") or {}
        if (main == "unknown" and main_group is not None
                and str(direct.get("group_id")) == str(main_group)
                and direct.get("model") == (status.get("probe_model") or status.get("model"))
                and direct.get("status") in ("passed", "partial", "failed", "inconclusive")):
            main = direct["status"]
        return main, main
    if test_running:
        return main, "running"
    if test_group is None:
        return main, "unknown"

    model = status.get("test_probe_model") or status.get("probe_model") or status.get("model")
    recent = status.get("recent_tests") or []
    current = status.get("last_test")
    for record in ([current] if current else []) + list(recent):
        result = record.get("status")
        if (str(record.get("group_id")) == str(test_group) and record.get("model") == model
                and result in ("passed", "partial", "failed", "inconclusive")):
            return main, result
    return main, "unknown"


def iq_role_colors(status):
    main, test = iq_role_states(status)
    muted = "#94A3B8"
    main_color = {
        "passed": "#10B981", "partial": "#10B981", "failed": "#EF4444", "inconclusive": "#F59E0B",
        "running": "#67D6FF",
    }.get(main, muted)
    test_color = {
        "passed": "#60A5FA", "partial": "#F59E0B", "failed": "#EF4444",
        "inconclusive": "#F59E0B", "running": "#C4B5FD",
    }.get(test, muted)
    return main_color, main_color if status.get("shared_key") is True else test_color


def track_alerts(state, status, observed_at):
    """Append each evidence identity once, preserving acknowledged notices."""
    events = list(state.get("events", []))
    seen = {event["id"] for event in events}
    candidates = []
    current = status.get("main_group_id")
    health_group = status.get("main_health_group_id")
    health = current_main_health(status)
    active = state.get("active_degradation")
    if active and current is not None and str(current) != str(active["group_id"]):
        active = None
    verdict = status.get("main_health")
    exhausted = (health == "inconclusive" and isinstance(verdict, dict) and verdict.get("retry_exhausted"))
    test_id = status.get("main_health_test_id")
    if health in ("passed", "partial") or (health == "inconclusive" and test_id is not None and not exhausted):
        active = None
    if test_id is not None and (health == "failed" or exhausted):
        identity = _identity(["degradation", str(health_group), str(test_id)])
        active = {"id": identity, "group_id": health_group}
        candidates.append({"id": identity, "kind": "degradation", "group_id": health_group, "test_id": test_id,
                           "health": health, "message": ("主分组三次无法判断" if exhausted else "主分组检测未通过")})
    decision = status.get("decision") or {}
    source, target = decision.get("main_group_id"), decision.get("target_group_id")
    if (source is not None and target is not None and str(source) != str(target)
            and (current is None or str(current) == str(source))
            and decision.get("action", "switch") in ("switch", "rollback")
            and decision.get("state", "active") == "active"
            and (decision.get("expires") is None or decision["expires"] > observed_at)):
        test_id = decision.get("test_id")
        evidence = ["test", str(test_id)] if test_id is not None else ["decision", str(decision.get("id"))]
        if decision.get("action") == "rollback":
            evidence = ["rollback", str(decision.get("switch_id")), str(test_id)]
        if test_id is None and decision.get("id") is None:
            evidence = ["decision", decision.get("reason"), decision.get("model")]
        candidates.append({"id": _identity(["recommendation", str(source), str(target), evidence]),
                           "kind": "recommendation", "group_id": source, "target_group_id": target,
                           "test_id": test_id, "decision_id": decision.get("id"),
                           "message": decision.get("reason") or "发现推荐分组"})
    for event in candidates:
        if event["id"] not in seen:
            events.append({**event, "at": observed_at, "confirmed": False})
            seen.add(event["id"])
    updated = dict(state)
    if events != state.get("events", []):
        updated["events"] = events
    if active is None:
        updated.pop("active_degradation", None)
    else:
        updated["active_degradation"] = active
    return updated


def pending_alerts(state):
    return [event for event in state.get("events", []) if not event.get("confirmed")]


def acknowledge_alerts(state, identities):
    return {**state, "events": [
        {**event, "confirmed": True} if event["id"] in identities else event
        for event in state.get("events", [])]}


def border_alert(state, square_pending=False):
    active_id = (state.get("active_degradation") or {}).get("id")
    if active_id and any(event["id"] == active_id for event in pending_alerts(state)):
        return "degradation"
    return "square" if square_pending else ""
