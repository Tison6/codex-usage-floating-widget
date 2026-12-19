"""Validated border colors shared by settings and both window modes."""

import re


DEFAULT_ACTIVITY_COLORS = {
    "idle": "#16A34A",
    "codex": "#E6FF00",
    "claude": "#D97757",
    "both": "#EF4444",
}
ACTIVITY_LABELS = {
    "idle": "空闲",
    "codex": "GPT 运行",
    "claude": "Claude 运行",
    "both": "同时运行",
}


def activity_colors(saved=None):
    saved = saved if isinstance(saved, dict) else {}
    colors = dict(DEFAULT_ACTIVITY_COLORS)
    for state in colors:
        value = saved.get(state)
        if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            colors[state] = value.upper()
    return colors
