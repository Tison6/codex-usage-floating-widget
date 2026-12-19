"""Shared formatting and health colors for compact quota indicators."""

from math import isfinite


QUOTA_UNKNOWN_COLOR = "#94A3B8"
QUOTA_GREEN = "#10B981"
QUOTA_AMBER = "#F59E0B"
QUOTA_RED = "#EF4444"


def _remaining_percent(value):
    try:
        percent = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(percent) or not 0 <= percent <= 100:
        return None
    return percent


def quota_health_color(value):
    """Match the existing quota thresholds: green >50, amber 20–50, red <20."""
    percent = _remaining_percent(value)
    if percent is None:
        return QUOTA_UNKNOWN_COLOR
    if percent > 50:
        return QUOTA_GREEN
    if percent >= 20:
        return QUOTA_AMBER
    return QUOTA_RED


def format_quota_value(value):
    """Format a remaining quota as a rounded integer without a percent sign."""
    percent = _remaining_percent(value)
    return f"{percent:.0f}" if percent is not None else "—"


def quota_value_markup(value):
    """Return a compact rich-text value with health color and bold weight."""
    text = format_quota_value(value)
    color = quota_health_color(value)
    return f'<span style="color:{color}; font-weight:700">{text}</span>'
