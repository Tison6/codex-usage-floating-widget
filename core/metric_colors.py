"""Editable color endpoints for AIHub table metrics."""

from math import isfinite


METRIC_LABELS = {
    "multiplier": "真实倍率",
    "price": "真实价格",
    "cache": "缓存率",
    "success": "成功率",
    "average": "TTFT",
    "tps": "TPS",
}
METRIC_LIMITS = {
    "multiplier": 1000.0, "price": 100000.0, "cache": 100.0, "success": 100.0,
    "average": 86400.0, "tps": 100000.0,
}
DEFAULT_METRIC_COLOR_RANGES = {
    "multiplier": {"red": 0.20, "green": 0.10},
    "price": {"red": 0.30, "green": 0.05},
    "cache": {"red": 85.0, "green": 100.0},
    "success": {"red": 90.0, "green": 100.0},
    "average": {"red": 15.0, "green": 5.0},
    "tps": {"red": 30.0, "green": 60.0},
}


def metric_color_ranges(value=None):
    """Use existing defaults for missing or invalid ranges in older configurations."""
    supplied = value if isinstance(value, dict) else {}
    result = {}
    for key, default in DEFAULT_METRIC_COLOR_RANGES.items():
        candidate = supplied.get(key)
        try:
            red, green = float(candidate["red"]), float(candidate["green"])
            valid = (isfinite(red) and isfinite(green)
                     and 0 <= red <= METRIC_LIMITS[key] and 0 <= green <= METRIC_LIMITS[key]
                     and (green < red if key in ("multiplier", "price", "average") else red < green))
        except (TypeError, ValueError, KeyError, OverflowError):
            valid = False
        result[key] = {"red": red, "green": green} if valid else dict(default)
    return result


def metric_color_hint(key, endpoints):
    """Describe the effective endpoints for both header and cell tooltips."""
    unit = " 秒" if key == "average" else "%" if key in ("cache", "success") else ""
    red, green = endpoints["red"], endpoints["green"]
    if key in ("multiplier", "price", "average"):
        return f"≤{green:g}{unit} 为绿色，≥{red:g}{unit} 为红色，中间渐变"
    return f"≤{red:g}{unit} 为红色，≥{green:g}{unit} 为绿色，中间渐变"
