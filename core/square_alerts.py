"""Persist verified Square group ratios and their changes."""

import hashlib
import re
from decimal import Decimal, InvalidOperation


DEFAULT_ALERT_COLORS = ("#E6FF00", "#00C8FF")
FLASH_INTERVAL_MS = 750


def alert_colors(saved=None):
    if not isinstance(saved, (tuple, list)) or len(saved) != 2:
        return DEFAULT_ALERT_COLORS
    return tuple(
        value.upper() if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) else default
        for value, default in zip(saved, DEFAULT_ALERT_COLORS)
    )


def account_scope(endpoint, api_key):
    identity = endpoint + "\n" + (api_key or "")
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def observed_ratios(groups):
    observed = {}
    for name, group in groups.items():
        if not isinstance(group, dict) or not name:
            continue
        ratio = valid_ratio(group.get("ratio"))
        if ratio is None:
            continue
        identity = group.get("id")
        identity = f"id:{identity}" if identity is not None else f"name:{name}"
        observed[identity] = {"name": name, "ratio": str(ratio)}
    return observed


def valid_ratio(value):
    try:
        ratio = Decimal(str(value))
    except InvalidOperation:
        return None
    return ratio if ratio.is_finite() and 0 <= ratio <= Decimal("1e308") else None


def track_ratio_changes(state, observations, followed, observed_at):
    baseline = state.get("baseline", {})
    followed = set(followed)
    updated = {identity: entry for identity, entry in baseline.items()
               if entry.get("followed_as", entry["name"]) in followed}
    events = list(state.get("events", []))
    next_id = state.get("next_id", 1)
    for identity, entry in observations.items():
        previous = updated.get(identity)
        followed_as = entry["name"] if entry["name"] in followed else (previous or {}).get("followed_as")
        if not followed_as:
            continue
        if previous and Decimal(previous["ratio"]) != Decimal(entry["ratio"]):
            events.append({"id": next_id,
                           "name": entry["name"], "before": previous["ratio"], "after": entry["ratio"],
                           "at": observed_at, "confirmed": False})
            next_id += 1
        updated[identity] = {**entry, "followed_as": followed_as}
    return {"baseline": updated, "events": events, "next_id": next_id}


def confirm_changes(state, event_ids):
    events = [{**event, "confirmed": True} if event["id"] in event_ids else event
              for event in state.get("events", [])]
    confirmed_events = [event for event in events if event["confirmed"]]
    confirmed_ids = {event["id"] for event in confirmed_events[-100:]}
    return {**state, "events": [event for event in events
                                if not event["confirmed"] or event["id"] in confirmed_ids]}
