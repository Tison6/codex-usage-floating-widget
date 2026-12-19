"""
AIHub Relay Client (https://aihub.top).
Monitors low-multiplier provider groups, live latency, cache rates, success rates, and pelican test images.
Supports user-defined provider selection with real-time parameter filtering.
"""

import os
from urllib.parse import urljoin
import re
import json
import logging
from logging.handlers import RotatingFileHandler
import sqlite3
import zlib
import time
import bisect
import threading
import concurrent.futures
from math import isfinite, floor, fsum, log10
from contextlib import closing
from collections import OrderedDict
from typing import Dict, Any, Optional, List
from datetime import datetime, timedelta
from core.site_endpoints import PreferredSiteSession
import requests

from core.http_adapter import CABundleAdapter
from core.aihub_snapshot_cache import (AIHubSnapshotCache, RANGES, public_snapshot, scope_key,
                                       service_identity)


def _market_number(raw):
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) and value >= 0 else None



def report_ratio_mean(row):
    comparisons = row.get("report_ratio_by_range") or {}
    ratios = [_market_number(comparisons.get(window)) for window in RANGES]
    available = [ratio for ratio in ratios if ratio is not None]
    count = len(available)
    return (fsum(ratio / count for ratio in available) if count else None), count


def _apply_report_ratio(raw, ratio):
    if raw is None or ratio is None or ratio == 1:
        return None
    adjusted = raw * ratio
    return adjusted if isfinite(adjusted) else None


def corrected_multiplier(row):
    """Return the unrounded 1h multiplier used for ranking and cost decisions."""
    raw_windows = row.get("effective_multiplier_by_range") or {}
    raw = _market_number(raw_windows.get("1h", row.get("effective_multiplier")))
    ratio, _ = report_ratio_mean(row)
    adjusted = _apply_report_ratio(raw, ratio)
    return raw if adjusted is None else adjusted


def effective_multiplier_rank_key(row):
    value = corrected_multiplier(row)
    nominal = _market_number(row.get("rate_multiplier"))
    return value is None, value, nominal is None, nominal


def effective_multiplier_display(row):
    """Return the four values corrected with a single report ratio mean."""
    raw_windows = row.get("effective_multiplier_by_range") or {}
    ratio, _ = report_ratio_mean(row)
    legacy = (row.get("effective_multiplier_multi_str") or "").split("/")
    values, adjustments = [], {}
    for index, window in enumerate(RANGES):
        fallback = row.get("effective_multiplier") if window == "1h" else None
        raw = _market_number(raw_windows.get(window, fallback))
        adjusted = _apply_report_ratio(raw, ratio)
        if adjusted is not None:
            values.append(f"{adjusted:.2f}")
            adjustments[window] = f"{window}：{raw:.4g} × {ratio:.4g} = {adjusted:.4g}（按上报比均值校正）"
        elif raw is not None:
            values.append(f"{raw:.2f}")
        elif index < len(legacy) and legacy[index]:
            values.append(legacy[index])
        elif index == 0 and row.get("effective_multiplier_str"):
            values.append(row["effective_multiplier_str"].removesuffix("x"))
        else:
            values.append("--")
    return values, adjustments


def _input_comparison_ratio(comparison):
    return _market_number(comparison.get("multiplier")) if isinstance(comparison, dict) else None


def report_comparison_display(row):
    """Return the official warning badge, mean and separate window comparisons."""
    warning_ratio = _market_number(row.get("report_warning_ratio"))
    threshold = _market_number(row.get("report_warning_threshold"))
    window = row.get("report_warning_window")
    badge = ""
    if window in RANGES and warning_ratio is not None and threshold is not None and warning_ratio >= threshold:
        badge = f"{window} 上报偏高 {(warning_ratio - 1) * 100:+.1f}%"
    ratios = row.get("report_ratio_by_range") or {}
    details = []
    for window in RANGES:
        ratio = _market_number(ratios.get(window))
        value = f"{ratio:.2f}×（{(ratio - 1) * 100:+.1f}%）" if ratio is not None else "暂无可比数据"
        details.append(f"{window} {value}")
    scope = row.get("reference_model") or "全模型汇总"
    mean, count = report_ratio_mean(row)
    mean_note = f"上报比均值 {mean:.3f}×（{count}/4 窗）" if count else "上报比均值暂无数据"
    return badge, f"上报量／本地参考量（{scope}） " + " · ".join([mean_note, *details])


def site_input_price(provider, window="1h"):
    """Return the unrounded site price per million input tokens for this window."""
    if window != "1h" and not provider.get("reference_model"):
        return None
    prices = provider.get("effective_input_price_by_range")
    if isinstance(prices, dict) and window in prices:
        return _market_number(prices[window])
    return _market_number(provider.get("effective_input_price")) if window == "1h" else None


def corrected_input_price(provider, window="1h"):
    """Return the unrounded site input price adjusted by the group's report ratio."""
    raw = site_input_price(provider, window)
    ratio, _ = report_ratio_mean(provider)
    adjusted = _apply_report_ratio(raw, ratio)
    return raw if adjusted is None else adjusted


def input_price_display(provider):
    values = []
    for window in RANGES:
        value = corrected_input_price(provider, window)
        values.append("--" if value is None else format(value, ".3f" if window == "1h" else ".2f"))
    return "/".join(values)


def select_input_price(provider):
    """Return (value, range, basis) from this provider's market snapshot."""
    model = provider.get("reference_model")
    prices = provider.get("effective_input_price_by_range")
    if not isinstance(prices, dict):
        prices = {"1h": provider.get("effective_input_price")}
    # Only explicit model summaries establish window-specific prices.
    price_ranges = tuple(reversed(RANGES)) if model else ("1h",)
    for range_key in price_ranges:
        value = _market_number(prices.get(range_key))
        if value is not None:
            return value, range_key, "site"

    if not model or model.lower() not in {"gpt-6.2-sol", "openai/gpt-6.2-sol"}:
        return None
    cache_rates = provider.get("cache_hit_rate_by_range") or {}
    multipliers = provider.get("rate_multiplier_by_range") or {}
    for range_key in price_ranges:
        cache_percent = _market_number(cache_rates.get(range_key))
        multiplier = _market_number(multipliers.get(range_key))
        if cache_percent is None or cache_percent > 100 or not multiplier:
            continue
        # The supplied pricing worksheet uses USD per billion input tokens.
        price = multiplier * ((2034.264 - 1891.8623 * cache_percent / 100) / 1000)
        if isfinite(price):
            return price, range_key, "worksheet"
    return None


RANKING_KEY = "aihub_ranking"
# Keys match the original single-window preferences. The last two numbers
# are the raw values at zero and full credit respectively.
RANK_METRICS = {
    "multiplier": ("倍率", "rate_multiplier_by_range", 0.30, 0.05),
    "effective_price": ("真实价格", "effective_input_price_by_range", 0.30, 0.05),
    "ttft": ("TTFT", "ttft_ms_by_range", 50000, 2000),
    "cache_hit_rate": ("缓存命中率", "cache_hit_rate_by_range", 65, 92),
    "success_rate": ("成功率", "success_rate_by_range", 50, 100),
    "tps": ("TPS", "tps_by_range", 0, 40),
}
DEFAULT_WEIGHTS = {
    "multiplier": 19, "effective_price": 12, "ttft": 39,
    "cache_hit_rate": 0, "success_rate": 3, "tps": 38,
}
DEFAULT_RANKING = {"mode": "weighted", "weights": {
    key: dict.fromkeys(RANGES, value) for key, value in DEFAULT_WEIGHTS.items()
}}


def ranking_settings(config):
    saved = config.get(RANKING_KEY) if config is not None else None
    if not isinstance(saved, dict):
        saved = {}
    mode = "multiplier" if saved.get("mode") == "multiplier" else "weighted"
    raw = saved.get("weights", saved)
    if not isinstance(raw, dict):
        raw = {}
    weights = {}
    legacy_speed = raw.get("user_speed")
    legacy_ttft = raw.get("ttft")
    merged_ttft = {}
    if legacy_speed is not None:
        for window in RANGES:
            speed = legacy_speed.get(window, 0) if isinstance(legacy_speed, dict) else legacy_speed
            ttft = legacy_ttft.get(window, 0) if isinstance(legacy_ttft, dict) else legacy_ttft or 0
            if type(speed) is int and 0 <= speed <= 100 and type(ttft) is int and 0 <= ttft <= 100:
                merged_ttft[window] = speed + ttft
            else:
                merged_ttft[window] = DEFAULT_WEIGHTS["ttft"]
    for key, default in DEFAULT_WEIGHTS.items():
        row = (merged_ttft if key == "ttft" and legacy_speed is not None else raw.get(key, default))
        # Migrate legacy per-metric weights equally across all four windows.
        weights[key] = {}
        for window in RANGES:
            value = row.get(window, default) if isinstance(row, dict) else row
            limit = 200 if key == "ttft" else 100
            weights[key][window] = value if type(value) is int and 0 <= value <= limit else default
    if not any(sum(row.values()) for row in weights.values()):
        weights = {key: row.copy() for key, row in DEFAULT_RANKING["weights"].items()}
    return {"mode": mode, "weights": weights}


def _ranking_values(row, key, field):
    if key == "effective_price":
        return {window: corrected_input_price(row, window) for window in RANGES}
    series = row.get(field)
    if key == "ttft" and isinstance(row.get("average_duration_ms_by_range"), dict):
        # Aggregate feeds often have a populated trimmed mean and four null probe values.
        trimmed = row["average_duration_ms_by_range"]
        ordinary = series if isinstance(series, dict) else {}
        primary, fallback = (ordinary, trimmed) if row.get("reference_model") else (trimmed, ordinary)
        series = {window: primary.get(window) if _market_number(primary.get(window)) is not None
                  else fallback.get(window) for window in RANGES}
    if not isinstance(series, dict) or not series:
        # Pre-window snapshots may contain only a one-hour value.
        legacy = {"multiplier": "rate_multiplier",
                  "cache_hit_rate": "cache_hit_val", "success_rate": "success_rate",
                  "ttft": "ttft_ms"}
        value = row.get(legacy.get(key))
        if (key == "cache_hit_rate" and row.get("has_cache_rate") is False
                or key == "ttft" and value == 99999):
            value = None
        series = {"1h": value}
    values = {window: _market_number(series.get(window)) for window in RANGES}
    if key in ("cache_hit_rate", "success_rate"):
        for window, value in values.items():
            if value is not None and value > 100:
                values[window] = None
    if key == "success_rate" and row.get("success_rate_6h_uses_group_probe"):
        values["6h"] = None
    return values


def ranking_score(row, settings, notes=None):
    """Normalize all enabled cells together. Fill gaps before clipping raw values to scores."""
    reference = row.get("reference_model")
    models = [reference] if reference else row.get("published_models") or row.get("models") or []
    image_only = models and all("image" in str(model).lower() for model in models)
    total = 0
    weighted = 0.0
    for key, (label, field, start, end) in RANK_METRICS.items():
        weights = settings["weights"][key]
        if not any(weights.values()) or (key == "tps" and image_only):
            continue
        values = _ranking_values(row, key, field)
        available = [value for value in values.values() if value is not None]
        mean = fsum(value / len(available) for value in available) if available else None
        gaps = [w for w in RANGES if weights[w] and values[w] is None]
        if gaps and notes is not None:
            windows = "/".join("1d" if w == "24h" else w for w in gaps)
            if available:
                notes.append(f"{label} {windows} 用 {len(available)} 窗均值")
        if not available and key == "effective_price":
            estimate = select_input_price(row)
            if estimate:
                mean, window, _ = estimate
                if notes is not None:
                    notes.append(f"真实价格按 {window} 速查表估算 {mean:.6g} / 百万输入 Token")
        if mean is None and notes is not None:
            notes.append(f"{label} 四窗缺失，计 0 分")
        for window, weight in weights.items():
            value = values[window] if values[window] is not None else mean
            total += weight
            if value is not None and weight:
                points = max(0, min(100, (value - start) * 100 / (end - start)))
                weighted += points * weight
    return weighted / total if total else 0.0


def provider_rank_key(row, settings):
    score = ranking_score(row, settings) if settings["mode"] == "weighted" else 0
    return -score, effective_multiplier_rank_key(row)


def ranked_snapshot(data, settings):
    """Rebuild the visible and candidate orders together, including cached results."""
    rows = data.get("monitored_providers", data.get("top_groups")) or []
    ordered = sorted(rows, key=lambda row: provider_rank_key(row, settings))
    pool = data.get("candidate_pool", "featured")
    candidates = [row for index, row in enumerate(ordered)
                  if pool == "displayed" or row.get("featured")
                  or (pool == "top10_featured" and index < 10)]
    if (data.get("monitored_providers") == ordered and data.get("top_groups") == ordered
            and data.get("candidate_providers") == candidates):
        return data
    return {**data, "monitored_providers": ordered, "top_groups": ordered,
            "candidate_providers": candidates}


def format_duration_seconds(milliseconds):
    """Use two significant digits without scientific notation or losing 9.0."""
    if isinstance(milliseconds, bool):
        return "--"
    try:
        seconds = float(milliseconds) / 1000
    except (TypeError, ValueError, OverflowError):
        return "--"
    if not isfinite(seconds) or seconds <= 0:
        return "--"
    rounded = float(f"{seconds:.2g}")
    decimals = max(0, 1 - floor(log10(rounded)))
    return f"{rounded:.{decimals}f}"


def parse_iso_timestamp(iso_str: Optional[str]) -> Optional[int]:
    """Safely parse ISO 8601 timestamp string into epoch unix seconds."""
    if not iso_str:
        return None
    try:
        s = str(iso_str).strip()
        # Normalize fractional seconds to 6 digits (e.g. .06814 -> .068140)
        m = re.search(r'\.(\d+)([+-Z])', s)
        if m:
            frac = m.group(1).ljust(6, '0')[:6]
            s = s[:m.start()] + '.' + frac + s[m.end() - 1:]
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        pass
    try:
        # Fallback without microseconds
        clean_str = str(iso_str).split(".")[0]
        if "+" in str(iso_str):
            clean_str += str(iso_str)[str(iso_str).rfind("+"):]
        dt = datetime.fromisoformat(clean_str.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return None


def format_iso_timestamp(iso_str: Optional[str]) -> str:
    """Format ISO 8601 timestamp to readable local string."""
    ts = parse_iso_timestamp(iso_str)
    if ts is not None:
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")
    try:
        return str(iso_str)[5:19].replace("T", " ")
    except Exception:
        return str(iso_str or "--")


# Default recommended providers matching user selection
DEFAULT_SELECTED_PROVIDERS = [
    "A031-Pro",
    "S045-Pro",
    "S084-Pro",
]
DEFAULT_FEATURED_PROVIDERS = ["S108-Mix", "S100-Plus-2", "S064-Plus-3", "S045-Pro"]

# Default filter thresholds for automatic mode (按默认值: 仅限 0.2x 以下)
DEFAULT_FILTER_MIN_SR = 80.0
DEFAULT_FILTER_MIN_CACHE = 80.0
DEFAULT_FILTER_MAX_EFF = 0.20
DEFAULT_FILTER_MAX_NOM = 0.20


def is_banned_provider(code: str, item: Optional[Dict[str, Any]] = None) -> bool:
    """
    Check if a provider should be strictly filtered out and never appear anywhere.
    Banned rules per user instruction:
    - 已下架: visible_in_hall=False, or '已下架'/'下架' in text/code
    - kimi: 'kimi', 'moonshot' in code, public_detail, or platform
    - gemini: 'gemini', 'google' in code, public_detail, or platform
    - DS: DeepSeek line (DS as standalone token or 'deepseek')
    - GLM: GLM line (GLM, ChatGLM, Zhipu)
    - Grok: Grok line (Grok, xAI)
    - 带bug: 'bug' in code or public_detail
    """
    if not code:
        return True

    it = item if isinstance(item, dict) else {}

    # 1. 已下架 (Unlisted / Offline / Off-shelf)
    visible = it.get("visible_in_hall")
    if visible is False or visible == 0:
        return True

    detail = str(it.get("public_detail") or "").strip()
    if "已下架" in detail or "下架" in detail:
        return True
    if "已下架" in code or "下架" in code:
        return True

    platform = str(it.get("platform") or "").strip().lower()
    combined = f"{code} {detail} {platform}".lower()

    # 2. kimi
    if "kimi" in combined or "moonshot" in combined:
        return True

    # 3. gemini
    if "gemini" in combined or "google" in combined:
        return True

    # 4. DS / DeepSeek
    u = code.upper()
    if re.search(r'(^|[^A-Z0-9])(DS|DEEPSEEK)($|[^A-Z0-9])', u) or "deepseek" in combined:
        return True

    # 5. GLM
    if re.search(r'(^|[^A-Z0-9])(GLM|CHATGLM|ZHIPU)($|[^A-Z0-9])', u) or "glm" in combined or "chatglm" in combined or "zhipu" in combined:
        return True

    # 6. Grok
    if re.search(r'(^|[^A-Z0-9])(GROK|XAI)($|[^A-Z0-9])', u) or "grok" in combined or "xai" in combined:
        return True

    # 7. 带bug
    if "bug" in combined:
        return True

    return False


is_default_excluded_provider = is_banned_provider
is_ds_or_glm_provider = is_banned_provider


class AIHubClient:
    """Client for querying AIHub provider metrics, cache rate, success rate, and pelican test images."""

    BASE_URL = "https://aihub.dog"
    PROVIDERS_URL = "https://aihub.dog/api/v2/public/providers"
    USAGE_STATS_URL = "https://aihub.dog/api/v1/public/groups/usage-stats"
    MAX_PROVIDER_RESPONSE_BYTES = 12 * 1024 * 1024
    _shared_auth_token: Optional[str] = None

    def __init__(self, config=None, cache_dir: Optional[str] = None, email: Optional[str] = None, password: Optional[str] = None, *, openai_market_only=False, **kwargs):
        self.config = config
        self.email = email
        self.password = password
        self.openai_market_only = openai_market_only
        self.access_token: Optional[str] = None
        self.token_expiry: float = 0
        self.refresh_token: Optional[str] = None
        self._auth_lock = threading.Lock()
        self._auth_retry_after = 0.0
        self._failed_auth_identity = None
        self.cache_dir = cache_dir or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "pelican_cache"
        )
        os.makedirs(self.cache_dir, exist_ok=True)

        self.cached_data: Optional[Dict[str, Any]] = None
        self.last_fetch_time: float = 0
        self.last_error: str = ""
        self._model_data_cache = OrderedDict()
        self._model_data_cache_max = 32
        self._fetch_lock = threading.RLock()
        self._history_lock = threading.RLock()
        self._history_save_lock = threading.Lock()
        self._history_metadata_lock = threading.Lock()

        self.session = PreferredSiteSession("aihub")
        adapter = CABundleAdapter(pool_connections=16, pool_maxsize=16, max_retries=1)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
        self.history_metadata_cache: "OrderedDict[tuple, Any]" = OrderedDict()
        self._history_metadata_cache_max = 128
        self._auto_mode_override: Optional[bool] = None

        # SQLite is the primary history store. The JSON files remain available
        # as a one-time migration source and recovery fallback.
        self.metrics_history_file = os.path.join(
            os.path.dirname(self.cache_dir), "aihub_history.json"
        )
        self.metrics_history_bak = self.metrics_history_file + ".bak"
        self.metrics_history_db = os.path.join(
            os.path.dirname(self.cache_dir), "aihub_history.sqlite3"
        )
        self._history_db_enabled = True
        self._history_db_enabled = self._init_history_db()
        self._metrics_history: Optional[Dict[str, List[Dict[str, Any]]]] = None
        self._query_observations = {}
        self._observation_lock = threading.RLock()
        self._pending_observations = {}
        self._observation_save_error = ""
        self._observation_dropped = False
        self._last_observation_prune = 0
        self._pending_history = {}
        self.history_save_error = ""
        self._snapshot_cache = AIHubSnapshotCache(os.path.join(self.cache_dir, "market_snapshots"))
        self._last_good_snapshots = OrderedDict()
        self._cache_scope = self.snapshot_scope_id()
        self._cache_account = self.email or (self.config.get("aihub_email") if self.config else "")
        self.snapshot_warning = ""

    def snapshot_scope_id(self) -> str:
        """Opaque current service/account identity, safe for local HTML names."""
        email = self.email or (self.config.get("aihub_email") if self.config else "") or ""
        account = str(email).strip().casefold()
        if not account:
            # Token-only callers must not share anonymous snapshots. Tokens
            # are hashed as part of the identity and are never persisted.
            account = "token:" + self.access_token if self.access_token else "anonymous"
        service = [service_identity(self.BASE_URL), service_identity(self.PROVIDERS_URL)]
        if self.openai_market_only:
            service.append("openai-market")
        return scope_key(service, account)

    def _sync_snapshot_scope(self):
        scope = self.snapshot_scope_id()
        if scope != self._cache_scope:
            self._model_data_cache.clear()
            self._last_good_snapshots.clear()
            self.cached_data = None
            self.last_fetch_time = 0
            # A still-valid token from the old account is not evidence of the
            # new account's login. Let the ordinary auth path authenticate it.
            email = self.email or (self.config.get("aihub_email") if self.config else "")
            if email or self._cache_account:
                old_token = self.access_token
                self.access_token = self.refresh_token = None
                self.token_expiry = 0
                self.session.headers.pop("Authorization", None)
                if AIHubClient._shared_auth_token == old_token:
                    AIHubClient._shared_auth_token = None
            self._cache_scope = self.snapshot_scope_id()
            self._cache_account = email
        return self._cache_scope

    def _local_snapshot_view(self, snapshot):
        if snapshot is None:
            return None
        result = public_snapshot(snapshot)
        result.update(success=False, stale=True, snapshot_source="local_last_good",
                      error="本地最近成功行情，仅供显示与研究，等待在线刷新")
        return ranked_snapshot(result, ranking_settings(self.config))

    def get_local_snapshot(self, model=None) -> Optional[Dict[str, Any]]:
        """Read a detached last-good copy without auth/network or history writes.

        None selects aggregate metrics, just like fetch_data. The original
        fetched_at/updated_at are retained; success=False/stale=True always.
        """
        model = (model or "").strip() or None
        if self.openai_market_only and model is not None and not self._openai_model(model):
            return {"success": False, "stale": False, "reference_model": model, "market_platform": "OpenAI",
                    "all_providers": [], "monitored_providers": [], "top_groups": [], "candidate_providers": [],
                    "error": "悬浮窗行情请选用 OpenAI 参考模型"}
        with self._fetch_lock:
            scope = self.snapshot_scope_id()
            snapshot = (self._last_good_snapshots.get(model)
                        if scope == self._cache_scope else None)
            if snapshot is None:
                snapshot = self._snapshot_cache.get(scope, model)
                self.snapshot_warning = self._snapshot_cache.last_error
            if self.snapshot_scope_id() != scope:
                return None
            return self._local_snapshot_view(snapshot)

    def list_local_snapshots(self) -> List[Dict[str, Any]]:
        """Read at most 32 current-scope last-good models, without networking."""
        with self._fetch_lock:
            scope = self.snapshot_scope_id()
            snapshots = {item.get("reference_model"): item for item in self._snapshot_cache.list(scope)}
            self.snapshot_warning = self._snapshot_cache.last_error
            if scope == self._cache_scope:
                snapshots.update(self._last_good_snapshots)
            if self.snapshot_scope_id() != scope:
                return []
            ordered = sorted(snapshots.values(), key=lambda item: item["fetched_at"], reverse=True)[:32]
            return [self._local_snapshot_view(item) for item in ordered]

    def _load_legacy_metrics_history(self) -> Dict[str, List[Dict[str, Any]]]:
        """Safely load local metrics history from file with backup fallback."""
        if os.path.exists(self.metrics_history_file) and os.path.getsize(self.metrics_history_file) > 2:
            try:
                with open(self.metrics_history_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass

        if os.path.exists(self.metrics_history_bak) and os.path.getsize(self.metrics_history_bak) > 2:
            try:
                with open(self.metrics_history_bak, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass
        return {}

    @staticmethod
    def _encode_history_payload(record):
        text = record if isinstance(record, str) else json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        raw = text.encode("utf-8")
        compressed = b"Z1" + zlib.compress(raw, level=1)
        return compressed if len(compressed) < len(raw) else text

    @staticmethod
    def _decode_history_payload(payload):
        if isinstance(payload, bytes) and payload.startswith(b"Z1"):
            payload = zlib.decompress(payload[2:])
        return json.loads(payload)

    def _compact_history_schema(self, conn):
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'metrics_history'").fetchone()[0]
        if "WITHOUT ROWID" in schema.upper():
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("CREATE TABLE metrics_history_compact (code TEXT NOT NULL, timestamp INTEGER NOT NULL, payload BLOB NOT NULL, PRIMARY KEY(code,timestamp)) WITHOUT ROWID")
            cursor = conn.execute("SELECT code, timestamp, payload FROM metrics_history")
            while True:
                rows = cursor.fetchmany(1000)
                if not rows:
                    break
                conn.executemany("INSERT INTO metrics_history_compact VALUES(?,?,?)",
                                 [(code, stamp, self._encode_history_payload(payload) if isinstance(payload, str) else payload)
                                  for code, stamp, payload in rows])
            old_count = conn.execute("SELECT count(*) FROM metrics_history").fetchone()[0]
            new_count = conn.execute("SELECT count(*) FROM metrics_history_compact").fetchone()[0]
            if old_count != new_count:
                raise sqlite3.IntegrityError("History migration count mismatch")
            conn.execute("DROP TABLE metrics_history")
            conn.execute("ALTER TABLE metrics_history_compact RENAME TO metrics_history")
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _init_history_db(self) -> bool:
        """Create the incremental history store and migrate legacy JSON once."""
        try:
            with closing(sqlite3.connect(self.metrics_history_db, timeout=5)) as conn:
                return self._initialize_history_connection(conn)
        except Exception:
            return False

    def _initialize_history_connection(self, conn):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metrics_history (
                code TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                payload BLOB NOT NULL,
                PRIMARY KEY (code, timestamp)
            ) WITHOUT ROWID
            """
        )
        try:
            self._compact_history_schema(conn)
        except sqlite3.Error:
            # The legacy table remains readable after a rolled-back migration.
            pass
        conn.execute("DROP INDEX IF EXISTS idx_metrics_history_code_time")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS query_observations (
                code TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                PRIMARY KEY(code, timestamp)
            ) WITHOUT ROWID
        """)
        conn.execute("CREATE TABLE IF NOT EXISTS history_metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        migrated = conn.execute(
            "SELECT 1 FROM history_metadata WHERE name='legacy_json_imported'").fetchone()
        if not migrated:
            if not conn.execute("SELECT 1 FROM metrics_history LIMIT 1").fetchone():
                legacy = self._load_legacy_metrics_history()
                rows = [(code, int(item["t"]), self._encode_history_payload(item))
                        for code, history in legacy.items() for item in history[-1500:]
                        if isinstance(item, dict) and item.get("t") is not None]
                conn.executemany(
                    "INSERT OR REPLACE INTO metrics_history VALUES(?,?,?)", rows)
            conn.execute("INSERT INTO history_metadata VALUES('legacy_json_imported','1')")
        conn.commit()
        return bool(self._history_db_enabled)

    def _record_query_observations(self, codes, timestamp):
        bucket = int(timestamp) // 300 * 300
        cutoff = int(timestamp) - 8 * 86400
        with self._observation_lock:
            if not self._history_db_enabled:
                for code in codes:
                    observed = self._query_observations.setdefault(code, set())
                    observed.add(bucket)
                    observed.intersection_update(t for t in tuple(observed) if t >= cutoff)
                return
            for code in codes:
                self._pending_observations[(code, bucket)] = None
            # Bound memory even during a prolonged disk or database failure.
            if len(self._pending_observations) > 5000:
                self._pending_observations = dict(list(self._pending_observations.items())[-5000:])
                self._observation_dropped = True
            prune_due = timestamp - self._last_observation_prune >= 3600
            try:
                with closing(sqlite3.connect(self.metrics_history_db, timeout=1)) as conn, conn:
                    conn.executemany(
                        "INSERT OR IGNORE INTO query_observations VALUES (?, ?)",
                        list(self._pending_observations),
                    )
                    if prune_due:
                        conn.execute("DELETE FROM query_observations WHERE timestamp < ?", (cutoff,))
                self._pending_observations.clear()
                self._observation_save_error = ""
                if prune_due:
                    self._last_observation_prune = timestamp
            except (sqlite3.Error, OSError):
                self._observation_save_error = "查询记录暂未保存，下次刷新重试"

    @property
    def history_warning(self):
        with self._observation_lock:
            messages = [self.history_save_error, self._observation_save_error]
            if self._pending_observations:
                messages.append(f"待保存查询记录 {len(self._pending_observations)} 条")
            if self._observation_dropped:
                messages.append("查询待写队列曾满，部分旧查询记录未保存")
        return "；".join(message for message in messages if message)

    def _load_query_observations(self, code, since, *, errors=None):
        with self._observation_lock:
            if not self._history_db_enabled:
                return sorted(t for t in self._query_observations.get(code, ()) if t >= since)
            pending = {stamp for provider, stamp in self._pending_observations
                       if provider == code and stamp >= since}
        try:
            with closing(sqlite3.connect(self.metrics_history_db, timeout=1)) as conn:
                rows = conn.execute(
                    "SELECT timestamp FROM query_observations "
                    "WHERE code = ? AND timestamp >= ? ORDER BY timestamp",
                    (code, since),
                )
                return sorted(pending.union(row[0] for row in rows))
        except (sqlite3.Error, OSError):
            if errors is not None:
                errors.append("查询历史读取失败，请稍后重新打开")
            return sorted(pending)

    def _history_load(self, code: str, *, errors=None) -> List[Dict[str, Any]]:
        """Read local records and include samples waiting for persistence."""
        if not self._history_db_enabled:
            with self._history_lock:
                if self._metrics_history is None:
                    self._metrics_history = self._load_legacy_metrics_history()
                return [dict(item) for item in self._metrics_history.get(code, [])]

        result = []
        try:
            with closing(sqlite3.connect(self.metrics_history_db, timeout=1)) as conn:
                rows = conn.execute(
                    "SELECT payload FROM metrics_history WHERE code = ? ORDER BY timestamp ASC",
                    (code,),
                ).fetchall()
            for (payload,) in rows:
                try:
                    item = self._decode_history_payload(payload)
                    if isinstance(item, dict):
                        result.append(item)
                except Exception:
                    if errors is not None and "部分历史记录无法解析" not in errors:
                        errors.append("部分历史记录无法解析")
        except (sqlite3.Error, OSError):
            if errors is not None:
                errors.append("检测历史读取失败，请稍后重新打开")
        with self._history_lock:
            pending = [dict(record) for (provider, _), record in self._pending_history.items()
                       if provider == code]
        by_time = {int(item.get("t", 0)): item for item in result}
        for item in pending:
            timestamp = int(item.get("t", 0))
            by_time[timestamp] = {**by_time.get(timestamp, {}), **item}
        return [by_time[timestamp] for timestamp in sorted(by_time)]

    def _history_upsert(self, code: str, record: Dict[str, Any]):
        """Merge a fresh sample without racing background image backfill."""
        with self._history_lock:
            if self._history_db_enabled:
                identity = (code, int(record.get("t", 0)))
                self._pending_history[identity] = {**self._pending_history.get(identity, {}), **record}
                return
            if self._metrics_history is None:
                self._metrics_history = self._load_legacy_metrics_history()
            history = self._metrics_history.setdefault(code, [])
            timestamp = record.get("t", 0)
            match = next((item for item in reversed(history[-6:]) if item.get("t", 0) == timestamp), None)
            if match is not None:
                match.update(record)
            else:
                history.append(dict(record))
                self._metrics_history[code] = history[-1500:]

    def _replace_history(self, code: str, history: List[Dict[str, Any]]):
        """Replace one provider's records, used by the image backfill path."""
        history = sorted(history, key=lambda item: item.get("t", 0))[-1500:]
        if not self._history_db_enabled:
            if self._metrics_history is None:
                self._metrics_history = self._load_legacy_metrics_history()
            self._metrics_history[code] = history
            return
        try:
            conn = sqlite3.connect(self.metrics_history_db, timeout=5)
            conn.execute("DELETE FROM metrics_history WHERE code = ?", (code,))
            conn.executemany(
                "INSERT OR REPLACE INTO metrics_history(code, timestamp, payload) VALUES (?, ?, ?)",
                [
                    (code, int(item.get("t", 0)), self._encode_history_payload(item))
                    for item in history
                ],
            )
            conn.commit()
            conn.close()
            self._metrics_history = None
        except Exception:
            self._history_db_enabled = False

    def _replace_all_history(self, history_map: Dict[str, List[Dict[str, Any]]]):
        """Bulk-import legacy JSON history into SQLite."""
        try:
            conn = sqlite3.connect(self.metrics_history_db, timeout=10)
            rows = []
            for code, history in history_map.items():
                for item in history[-1500:]:
                    if isinstance(item, dict) and item.get("t") is not None:
                        rows.append((
                            code,
                            int(item.get("t", 0)),
                            self._encode_history_payload(item),
                        ))
            conn.executemany(
                "INSERT OR REPLACE INTO metrics_history(code, timestamp, payload) VALUES (?, ?, ?)",
                rows,
            )
            conn.commit()
            conn.close()
        except Exception:
            self._history_db_enabled = False

    def _save_metrics_history(self, force: bool = False):
        """Serialize writers while allowing local reads during remote backfill."""
        with self._history_save_lock:
            self._persist_metrics_history(force)

    def _persist_metrics_history(self, force=False):
        if self._history_db_enabled:
            with self._history_lock:
                pending = dict(self._pending_history)
            if pending:
                try:
                    with closing(sqlite3.connect(self.metrics_history_db, timeout=5)) as conn, conn:
                        for (code, timestamp), record in pending.items():
                            previous = conn.execute("SELECT payload FROM metrics_history WHERE code=? AND timestamp=?",
                                                    (code, timestamp)).fetchone()
                            merged = {**(self._decode_history_payload(previous[0]) if previous else {}), **record}
                            conn.execute("INSERT OR REPLACE INTO metrics_history(code,timestamp,payload) VALUES(?,?,?)",
                                         (code, timestamp, self._encode_history_payload(merged)))
                        for code in {key[0] for key in pending}:
                            conn.execute("DELETE FROM metrics_history WHERE code=? AND timestamp NOT IN "
                                         "(SELECT timestamp FROM metrics_history WHERE code=? ORDER BY timestamp DESC LIMIT 1500)",
                                         (code, code))
                    with self._history_lock:
                        for identity, record in pending.items():
                            # Upserts replace the dict, so a newer sample stays queued.
                            if self._pending_history.get(identity) is record:
                                self._pending_history.pop(identity)
                    self.history_save_error = ""
                except (sqlite3.Error, OSError):
                    self.history_save_error = "历史暂未保存，等待重试"
                    with self._history_lock:
                        if len(self._pending_history) > 5000:
                            self._pending_history = dict(list(self._pending_history.items())[-5000:])
                            self.history_save_error = "历史待写队列已满，部分旧记录未保存"
            if self._metrics_history is not None:
                self._replace_all_history(self._metrics_history)
            return
        if not getattr(self, "_metrics_history", None):
            return
        now = time.time()
        if not force and hasattr(self, "_last_history_save_time") and (now - self._last_history_save_time < 180):
            return
        self._last_history_save_time = now
        try:
            tmp_path = self.metrics_history_file + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self._metrics_history, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())

            # Create backup before replacing
            if os.path.exists(self.metrics_history_file) and os.path.getsize(self.metrics_history_file) > 10:
                try:
                    import shutil
                    shutil.copy2(self.metrics_history_file, self.metrics_history_bak)
                except Exception:
                    pass

            os.replace(tmp_path, self.metrics_history_file)
        except Exception:
            pass

    def get_auto_mode(self) -> bool:
        """Compatibility for old callers. Display filtering is always enabled."""
        return True

    def set_auto_mode(self, auto: bool):
        """Compatibility for saved configurations predating candidate pools."""
        return

    def get_featured_providers(self) -> List[str]:
        saved = self.config.get("aihub_featured_providers") if self.config else None
        codes = saved if isinstance(saved, list) else DEFAULT_FEATURED_PROVIDERS
        return list(dict.fromkeys(code for code in codes
                                 if isinstance(code, str) and not is_banned_provider(code)))

    def set_featured_providers(self, providers: List[str]):
        if self.config:
            cleaned = list(dict.fromkeys(code for code in providers
                                        if isinstance(code, str) and not is_banned_provider(code)))
            saved = self.config.set("aihub_featured_providers", cleaned)
            if saved is not False:
                self._model_data_cache.clear()
                self.last_fetch_time = 0
            return saved

    def get_candidate_pool(self) -> str:
        pool = self.config.get("aihub_candidate_pool") if self.config else None
        return pool if pool in ("displayed", "top10_featured") else "featured"

    def get_selected_providers(self) -> List[str]:
        """Get list of user-selected provider codes."""
        if self.config:
            sel = self.config.get("aihub_selected_providers")
            if sel and isinstance(sel, list):
                cleaned = [c for c in sel if not is_banned_provider(c)]
                if len(cleaned) != len(sel):
                    self.set_selected_providers(cleaned)
                return cleaned or list(DEFAULT_SELECTED_PROVIDERS)
        return list(DEFAULT_SELECTED_PROVIDERS)

    def set_selected_providers(self, providers: List[str]):
        """Save user-selected provider codes."""
        if self.config:
            cleaned = [c for c in providers if not is_banned_provider(c)]
            self.config.set("aihub_selected_providers", cleaned)

    def get_excluded_providers(self) -> List[str]:
        """Get list of user-excluded (blacklisted) provider codes."""
        if self.config:
            exc = self.config.get("aihub_excluded_providers")
            if exc and isinstance(exc, list):
                cleaned = [c for c in exc if not is_banned_provider(c)]
                if len(cleaned) != len(exc):
                    self.set_excluded_providers(cleaned)
                return cleaned
        return []

    def set_excluded_providers(self, providers: List[str]):
        """Save user-excluded provider codes."""
        if self.config:
            cleaned = [c for c in providers if not is_banned_provider(c)]
            self.config.set("aihub_excluded_providers", cleaned)

    @classmethod
    def get_auth_headers(cls) -> Dict[str, str]:
        """Return Authorization header with current token if available."""
        if cls._shared_auth_token:
            return {"Authorization": f"Bearer {cls._shared_auth_token}"}
        return {}

    def ensure_authenticated(self, force: bool = False, rejected_token: Optional[str] = None) -> bool:
        """
        Ensure session has a valid Bearer token for AIHub endpoints.
        Authenticates via POST /api/v1/auth/login using configured credentials.
        """
        now = time.time()
        if not force and self.access_token and (now < self.token_expiry - 120):
            return True

        with self._auth_lock:
            # Another range request may already have replaced the rejected token.
            if (force and rejected_token is not None
                    and self.access_token != rejected_token
                    and self.access_token and time.time() < self.token_expiry - 120):
                return True
            if not force and self.access_token and (time.time() < self.token_expiry - 120):
                return True

            if force:
                self.access_token = None
                self.token_expiry = 0
                self.session.headers.pop("Authorization", None)
                AIHubClient._shared_auth_token = None

            email = self.email or (self.config.get("aihub_email") if self.config else "")
            password = self.password or (self.config.get("aihub_password") if self.config else "")
            if self.config:
                from core.credential_store import read_password
                vault_base = (self.config.get("aihub_automation") or {}).get("base_url", self.BASE_URL)
                try:
                    password = read_password(vault_base, email) or password
                except OSError:
                    pass

            if not email or not password:
                self.last_error = "未配置 AIHub 邮箱或密码"
                return False

            identity = (self.BASE_URL, email, password)
            if (identity == self._failed_auth_identity
                    and time.monotonic() < self._auth_retry_after):
                return False

            login_urls = [
                f"{self.BASE_URL}/api/v1/auth/login",
                "https://aihub.top/api/v1/auth/login" if "dog" in self.BASE_URL else "https://aihub.dog/api/v1/auth/login",
            ]

            payload = {"email": email, "password": password}
            success = False

            for login_url in login_urls:
                resp = None
                try:
                    resp = self.session.post(login_url, json=payload, timeout=8)
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("code") == 0 and "data" in data and "access_token" in data["data"]:
                            self.access_token = data["data"]["access_token"]
                            self.refresh_token = data["data"].get("refresh_token")
                            expires_in = data["data"].get("expires_in", 86400)
                            self.token_expiry = time.time() + expires_in
                            self.session.headers["Authorization"] = f"Bearer {self.access_token}"
                            AIHubClient._shared_auth_token = self.access_token
                            success = True
                            break
                        else:
                            self.last_error = "AIHub 登录未返回有效凭据"
                    else:
                        self.last_error = f"AIHub 登录返回 HTTP {resp.status_code}"
                except Exception as e:
                    self.last_error = f"AIHub 登录异常 ({type(e).__name__})"
                finally:
                    if resp is not None:
                        resp.close()

            if success:
                self._failed_auth_identity = None
                self._auth_retry_after = 0.0
                self.last_error = ""
            else:
                self._failed_auth_identity = identity
                self._auth_retry_after = time.monotonic() + 15
            return success

    @staticmethod
    def _select_reference_model(item: Dict[str, Any], model: str,
                                range_key: str) -> Optional[Dict[str, Any]]:
        """Mirror ProviderHall's Hf projection of summary_models[model].

        Verified against /assets/ProviderHall-CFsloWKd.js on 2026-12-01.
        The public site's Lr requests are range-scoped. Its model selector
        filters summary_models keys and projects each selected summary locally.
        """
        summaries = item.get("summary_models") or {}
        if model not in summaries:
            return None
        summary = summaries.get(model) or {}
        cache = summary.get("range_cache") or {}
        cache_hit_rate = None
        if cache.get("ready") and not cache.get("stale"):
            cache_hit_rate = cache.get("cache_hit_rate")
        return {
            **item,
            "input_comparison": summary.get("input_comparison"),
            "input_warning_comparison": summary.get("input_warning_comparison"),
            "cache_hit_rate": cache_hit_rate,
            "success_rates": {range_key: summary.get("success_rate")},
            "probe_success_rate_6h": None,
            "effective_multiplier": summary.get("effective_multiplier"),
            "effective_multiplier_ready": summary.get("effective_multiplier_ready", False),
            "effective_multiplier_reason": summary.get("effective_multiplier_reason") or "runtime_window_not_ready",
            "avg_ttft_ms": summary.get("user_latency_ms"),
            "runtime_trimmed_avg_ttft_ms": summary.get("user_latency_ms"),
            "runtime_trimmed_avg_sample_count": summary.get("sample_count", 0),
            "runtime_trimmed_avg_has_data": summary.get("user_latency_ms") is not None,
            "user_avg_ttft_ms": None,
            "summary_tps": summary.get("tps"),
            "output_tps": None,
            "effective_input_price_per_million_1h": summary.get("effective_input_price_per_million"),
            "runtime_cache_1h": cache,
        }

    def fetch_data(self, force: bool = False, timeout: int = 8,
                   model: Optional[str] = None) -> Dict[str, Any]:
        """Fetch a supplier snapshot for an optional AIHub reference model.

        None or a blank model preserves aggregate metrics. Explicit models
        select summary_models[model] in each of the four provider ranges,
        independently of IQ configuration. Missing model metrics stay missing.
        Results include reference_model, available_reference_models, and
        provenance. Fresh and failure fallback snapshots are scoped by model.
        cached_data and last_fetch_time describe the latest requested scope.
        """
        model = (model or "").strip() or None
        # History writes and the compatibility snapshot share mutable state.
        with self._fetch_lock:
            return self._fetch_data(force, timeout, model)

    @classmethod
    def _provider_payload(cls, response):
        content = getattr(response, "content", None)
        if isinstance(content, bytes) and len(content) > cls.MAX_PROVIDER_RESPONSE_BYTES:
            raise ValueError("返回数据超过读取上限")
        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("返回格式无法识别") from error
        data = payload.get("data") if isinstance(payload, dict) and payload.get("code", 0) == 0 else None
        if not isinstance(data, dict):
            raise ValueError("返回格式无法识别")
        if data.get("stale") or data.get("metrics_unavailable"):
            raise ValueError("站点行情暂未就绪")
        items = data.get("items")
        if not isinstance(items, list) or not items and data.get("total", 0) != 0 or data.get("has_more") is True:
            raise ValueError("返回格式无法识别")
        if "catalogue_version" in data:
            values = data.get("catalogue_values")
            if data["catalogue_version"] != 1 or not isinstance(values, list):
                raise ValueError("返回格式无法识别")

            def references(refs):
                if not isinstance(refs, dict) or any(type(index) is not int or not 0 <= index < len(values)
                                                     for index in refs.values()):
                    raise ValueError("返回格式无法识别")
                return {key: values[index] for key, index in refs.items()}

            decoded = []
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("返回格式无法识别")
                row = {**item, **references(item.get("catalogue_refs", {}))}
                if "catalogue_models" in item:
                    row["summary_models"] = references(item["catalogue_models"])
                decoded.append(row)
            items = decoded
        if not all(isinstance(item, dict) and isinstance(item.get("code"), str) and item["code"].strip()
                   and (item.get("summary_models") is None or isinstance(item["summary_models"], dict))
                   for item in items):
            raise ValueError("返回格式无法识别")
        return {**data, "items": items}

    @staticmethod
    def _openai_model(model):
        return bool(re.match(r"^(?:openai/)?(?:gpt-|codex(?:-|$)|o[1-9](?:-|$)|chatgpt-)", model, re.I))

    @classmethod
    def _openai_provider(cls, row, model):
        platform = str(row.get("platform") or "").strip().casefold()
        if platform:
            return platform == "openai"
        models = row.get("summary_models") or {}
        return model in models if model else bool(models) and all(cls._openai_model(name) for name in models)

    @staticmethod
    def _merge_model_health(item, update):
        """Refresh same-target model health without borrowing time-window metrics."""
        disabled = ("disabled", "inactive", "unavailable")
        if (item.get("platform") != update.get("platform")
                or item.get("detections_enabled") != update.get("detections_enabled")
                or any(row.get("probe_state") in disabled
                       or row.get("probe_state") is None and row.get("probe_skipped") is True
                       for row in (item, update))):
            return item
        newer_cards = {card.get("model"): card for card in update.get("model_cards") or []
                       if isinstance(card, dict)}
        merged_cards = []
        for card in item.get("model_cards") or []:
            if not isinstance(card, dict):
                continue
            newer = newer_cards.get(card.get("model"))
            if (not newer or card.get("image") or newer.get("image")
                    or not card.get("health_target")
                    or card.get("health_target") != newer.get("health_target")
                    or any(row.get("probe_state") not in (None, "enabled") for row in (card, newer))):
                merged_cards.append(card)
                continue
            try:
                newer_read = int(newer.get("health_read_us") or 0)
                current_read = int(card.get("health_read_us") or 0)
            except (TypeError, ValueError):
                merged_cards.append(card)
                continue
            if current_read > 0 and newer_read > current_read:
                fields = ("health", "health_read_us", "health_evaluated_at",
                          "health_expires_at", "health_timeline")
                merged_cards.append({**card, **{key: newer.get(key) for key in fields}})
            else:
                merged_cards.append(card)
        return {**item, "model_cards": merged_cards} if merged_cards else item

    @staticmethod
    def _provider_availability(item, now):
        """Use ProviderHall's model-card health, including expiry and probe state.

        The legacy aggregate probe can expire while individual model cards stay
        healthy. Unknown health must never be promoted to an available supplier.
        """
        cards = item.get("model_cards")
        uses_cards = (isinstance(item.get("hall_metrics"), dict)
                      or isinstance(cards, list) and any(
                          isinstance(card, dict) and "health" in card for card in cards))
        if not uses_cards:
            expiry = parse_iso_timestamp(item.get("probe_expires_at"))
            if (item.get("availability_unknown") or item.get("available") not in (True, False)
                    or expiry is not None and expiry <= now):
                return "unknown", "legacy_probe"
            return ("healthy" if item.get("available") is True else "failed"), "legacy_probe"

        probe_state = item.get("probe_state")
        detections_enabled = item.get("detections_enabled")
        if (detections_enabled is False
                or probe_state is None and item.get("probe_skipped") is True
                or detections_enabled is None and probe_state in ("disabled", "inactive", "unavailable")):
            return "unknown", "model_cards"
        health_states = []
        for card in cards or []:
            if not isinstance(card, dict):
                continue
            state = card.get("probe_state")
            if detections_enabled is None and probe_state in ("disabled", "inactive", "unavailable"):
                state = probe_state
            if state is not None and state != "enabled":
                continue
            health = card.get("health")
            expires_at = parse_iso_timestamp(card.get("health_expires_at"))
            if expires_at is None or expires_at <= now:
                future_transition = False
                for transition in card.get("health_timeline") or []:
                    if not isinstance(transition, dict):
                        continue
                    at = parse_iso_timestamp(transition.get("at"))
                    if at is None:
                        continue
                    if at > now:
                        future_transition = True
                        break
                    health = transition.get("health")
                if not future_transition:
                    health = "insufficient"
            health_states.append(health)
        if "healthy" in health_states:
            return "healthy", "model_cards"
        if "failed" in health_states:
            return "failed", "model_cards"
        return "unknown", "model_cards"

    def _record_refresh_diagnostic(self, report):
        """Keep bounded allowlisted refresh evidence without account credentials."""
        handler = None
        try:
            path = os.path.join(os.path.dirname(self.cache_dir), "aihub_refresh.log")
            handler = RotatingFileHandler(path, maxBytes=256 * 1024, backupCount=2, encoding="utf-8")
            record = logging.LogRecord("aihub-refresh", logging.INFO, "", 0,
                                       json.dumps(report, ensure_ascii=False), (), None)
            handler.emit(record)
        except OSError:
            pass
        finally:
            if handler is not None:
                handler.close()

    def _fetch_verification_media(self, items, timeout):
        """Read official image review results, independently of generation success."""
        group_ids = [str(item["group_id"]) for item in items
                     if item.get("group_id") is not None and item.get("detections_enabled") is True
                     and not is_banned_provider(item.get("code", ""), item)]
        media = {}
        failures = []
        # The Hall requests visible groups in batches. Bound each request here too.
        for offset in range(0, len(group_ids), 50):
            response = None
            try:
                requested_token = self.access_token
                params = {"group_ids": ",".join(group_ids[offset:offset + 50])}
                response = self.session.get(self.PROVIDERS_URL + "/media", params=params, timeout=timeout)
                if response.status_code == 401:
                    response.close()
                    response = None
                    if self.ensure_authenticated(force=True, rejected_token=requested_token):
                        response = self.session.get(self.PROVIDERS_URL + "/media", params=params, timeout=timeout)
                if response is None or response.status_code != 200:
                    failures.append("图片验证暂时不可读取")
                    continue
                data = response.json().get("data") or {}
                for entry in data.get("items", []):
                    value = entry.get("media")
                    if isinstance(value, dict):
                        media[str(entry.get("group_id"))] = value
            except (requests.RequestException, ValueError, TypeError, AttributeError):
                failures.append("图片验证暂时不可读取")
            finally:
                if response is not None:
                    response.close()
        return media, " · ".join(sorted(set(failures)))

    def _fetch_data(self, force: bool, timeout: int, model: Optional[str]) -> Dict[str, Any]:
        """
        Fetch public providers and live usage stats from AIHub across official time dimensions:
        1h, 6h, 24h, 7d for cache hit rate, success rate, and effective multiplier.
        """
        now = time.time()
        request_scope = self._sync_snapshot_scope()
        cached_entry = self._model_data_cache.get(model)
        if cached_entry is None and self.cached_data and self.cached_data.get("reference_model") == model:
            cached_entry = (self.last_fetch_time, self.cached_data)
        cached_time, cached_data = cached_entry or (0, None)
        if cached_data is None:
            cached_data = self.get_local_snapshot(model)
            cached_time = cached_data.get("fetched_at", 0) if cached_data else 0
        ranking = ranking_settings(self.config)
        if cached_data:
            cached_data = ranked_snapshot(cached_data, ranking)
        self.cached_data = cached_data
        self.last_fetch_time = cached_time
        if not force and cached_data and cached_data.get("success") and (now - cached_time < 30):
            if model in self._model_data_cache:
                self._model_data_cache.move_to_end(model)
            return cached_data

        self.last_error = ""
        self.ensure_authenticated()

        ranges = ["1h", "6h", "24h", "7d"]
        range_results: Dict[str, List[Dict[str, Any]]] = {}
        range_diagnostics = {}
        provenance = {
            "reference_model": model,
            "selection": "summary_models" if model is not None else "aggregate",
            "providers_url": self.PROVIDERS_URL,
            "usage_stats_url": self.USAGE_STATS_URL if model is None else None,
            "ranges": [],
        }

        def failed_result():
            if self.snapshot_scope_id() != request_scope:
                self._sync_snapshot_scope()
                return {"success": False, "stale": False, "reference_model": model,
                        "all_providers": [], "monitored_providers": [], "top_groups": [],
                        "candidate_providers": [], "error": "AIHub 身份已变化，丢弃迟到响应"}
            result = {
                "reference_model": model,
                "market_platform": "OpenAI" if self.openai_market_only else None,
                "available_reference_models": [],
                "provenance": provenance,
                "all_providers": [],
                "monitored_providers": [],
                "top_groups": [],
                **(cached_data or {}),
                "success": False,
                "stale": bool(cached_data),
                "error": self.last_error,
                "snapshot_warning": self.snapshot_warning,
            }
            self.cached_data = result
            self._model_data_cache[model] = (cached_time, result)
            self._model_data_cache.move_to_end(model)
            while len(self._model_data_cache) > self._model_data_cache_max:
                self._model_data_cache.popitem(last=False)
            self._record_refresh_diagnostic({"at": now, "success": False, "model": model,
                                             "error": self.last_error, "ranges": range_diagnostics})
            return result

        def _fetch_range(r: str):
            resp = None
            parsed_response = parsed_data = None
            payload_error = None

            def validate(response):
                nonlocal parsed_response, parsed_data, payload_error
                try:
                    parsed_data = self._provider_payload(response)
                except ValueError as error:
                    payload_error = str(error)
                    return False
                parsed_response = response
                return True

            try:
                url = f"{self.PROVIDERS_URL}?range={r}"
                if self.openai_market_only:
                    url += "&include_media=false&view=catalogue"
                requested_token = self.access_token
                resp = self.session.get(url, timeout=timeout, response_validator=validate)
                if resp.status_code == 401:
                    resp.close()
                    resp = None
                    if self.ensure_authenticated(force=True, rejected_token=requested_token):
                        payload_error = None
                        resp = self.session.get(url, timeout=timeout, response_validator=validate)
                if resp is not None and resp.status_code == 200:
                    try:
                        data = parsed_data if resp is parsed_response else self._provider_payload(resp)
                    except ValueError as error:
                        range_diagnostics[r] = {"error": str(error)}
                        return r, None
                    items = data["items"]
                    if self.openai_market_only:
                        items = [item for item in items if self._openai_provider(item, model)]
                    range_diagnostics[r] = {"items": len(items), "generated_at": data.get("generated_at"),
                                            "legacy_available": sum(it.get("available") is True for it in items)}
                    sample_percent = data.get("summary_sample_percent")
                    warning_window = data.get("input_warning_window") or "7d"
                    thresholds = data.get("input_warning_thresholds")
                    global_threshold = _market_number(data.get("input_warning_threshold"))
                    projected = []
                    for item in items:
                        platform_threshold = (_market_number(thresholds.get(item.get("platform")))
                                              if isinstance(thresholds, dict) and isinstance(item.get("platform"), str)
                                              else None)
                        threshold = next(value for value in (platform_threshold, global_threshold, 1.3)
                                         if value is not None)
                        projected.append({**item, "summary_sample_percent": sample_percent,
                                          "report_warning_window": warning_window if warning_window in RANGES else None,
                                          "report_warning_threshold": threshold})
                    return r, projected
                range_diagnostics[r] = {"error": f"HTTP {resp.status_code}" if resp is not None else "登录刷新失败"}
            except requests.RequestException as error:
                range_diagnostics[r] = {"error": payload_error if type(error) is requests.RequestException
                                        and payload_error else type(error).__name__}
            except Exception as error:
                range_diagnostics[r] = {"error": type(error).__name__}
            finally:
                if resp is not None:
                    resp.close()
            return r, None

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                for r, items in executor.map(_fetch_range, ranges):
                    if items is not None:
                        range_results[r] = items
        except Exception as e:
            self.last_error = f"获取 AIHub 列表失败 ({type(e).__name__})"

        if self.snapshot_scope_id() != request_scope:
            return failed_result()
        provenance["ranges"] = [r for r in ranges if r in range_results]
        failed_windows = " · ".join(f"{r} {range_diagnostics[r]['error']}" for r in ranges
                                    if "error" in range_diagnostics.get(r, {}))

        range_data: Dict[str, Dict[str, Dict[str, Any]]] = {
            r: {it.get("code"): it for it in items if it.get("code")}
            for r, items in range_results.items()
        }

        providers_by_code = {}
        for r in ranges:
            for code, item in range_data.get(r, {}).items():
                providers_by_code.setdefault(code, item)
        if not providers_by_code:
            self.last_error = self.last_error or failed_windows or ("AIHub 暂无 OpenAI 分组" if self.openai_market_only else "AIHub 数据为空或请求超时")
            return failed_result()
        missing_ranges = [r for r in ranges if r not in range_results]
        metrics_pending_upstream = missing_ranges and all(
            range_diagnostics.get(window, {}).get("error") == "站点行情暂未就绪" for window in missing_ranges
        )
        if missing_ranges and cached_data and not metrics_pending_upstream:
            self.last_error = f"AIHub {failed_windows or ', '.join(missing_ranges)}，保留上次结果"
            return failed_result()

        available_models = sorted({
            name for items in range_data.values() for item in items.values()
            if not is_banned_provider(item["code"], item)
            for name in (item.get("summary_models") or {})
            if not self.openai_market_only or self._openai_model(name)
        })
        published_models = {}
        for items in range_data.values():
            for code, item in items.items():
                if isinstance(item.get("summary_models"), dict):
                    published_models.setdefault(code, set()).update(item["summary_models"])
        featured_codes = set(self.get_featured_providers())
        group_items_6h = range_data.get("6h", {})
        if model is not None:
            for r, items in range_data.items():
                selected_items = {}
                for code, item in items.items():
                    selected = self._select_reference_model(item, model, r)
                    if selected is not None:
                        selected_items[code] = selected
                range_data[r] = selected_items
            providers_by_code = {}
            for r in ranges:
                for code, item in range_data.get(r, {}).items():
                    providers_by_code.setdefault(code, item)

        stats_by_code = {}
        s_resp = None
        try:
            requested_token = self.access_token
            if model is None:
                s_resp = self.session.get(self.USAGE_STATS_URL, timeout=timeout)
            if s_resp is not None and s_resp.status_code == 401:
                s_resp.close()
                s_resp = None
                if self.ensure_authenticated(force=True, rejected_token=requested_token):
                    s_resp = self.session.get(self.USAGE_STATS_URL, timeout=timeout)
            if s_resp is not None and s_resp.status_code == 200:
                stats_items = s_resp.json().get("data", {}).get("items", [])
                stats_by_code = {it.get("code"): it for it in stats_items if it.get("code")}
        except Exception:
            pass
        finally:
            if s_resp is not None:
                s_resp.close()

        if self.snapshot_scope_id() != request_scope:
            return failed_result()
        excluded_codes = set(self.get_excluded_providers() or [])
        verification_media, verification_warning = self._fetch_verification_media(providers_by_code.values(), timeout)

        all_parsed_providers = []

        # Helper to parse percentage from official cache hit rate
        def _parse_cache(p_item: Dict[str, Any]):
            raw = p_item.get("cache_hit_rate")
            if raw is None or raw == "-" or raw == "":
                return None, "-"
            if isinstance(raw, (float, int)):
                val = float(raw) * 100.0 if float(raw) <= 1.0 else float(raw)
                return val, f"{round(val)}%"
            if isinstance(raw, str) and "%" in raw:
                try:
                    val = float(raw.replace("%", "").strip())
                    return val, f"{round(val)}%"
                except Exception:
                    pass
            return None, "-"

        def _parse_sr(raw):
            explicit_percent = isinstance(raw, str) and raw.strip().endswith("%")
            value = _market_number(raw.strip()[:-1] if explicit_percent else raw)
            if value is None or value > 100:
                return None, "--"
            percent = value * 100 if not explicit_percent and value <= 1 else value
            return percent, f"{round(percent)}%"

        def _window_sr(item, range_key):
            rates = item.get("success_rates")
            return _parse_sr(rates.get(range_key) if isinstance(rates, dict) else None)

        # Helper to parse official effective multiplier
        def _parse_eff(p_item: Dict[str, Any]):
            eff = p_item.get("effective_multiplier")
            ready = bool(p_item.get("effective_multiplier_ready", False))
            if eff is not None and isinstance(eff, (int, float)) and ready:
                return float(eff), f"{float(eff):.2f}"
            return None, "--"

        def _parse_tps(p_item: Dict[str, Any]):
            raw = p_item.get("summary_tps")
            if raw is None and model is None:
                raw = p_item.get("output_tps")
            if isinstance(raw, bool):
                return None
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                return None
            return value if isfinite(value) and value >= 0 else None

        def _parse_average_duration(p_item):
            if not p_item.get("runtime_trimmed_avg_has_data"):
                return None
            try:
                samples = float(p_item.get("runtime_trimmed_avg_sample_count", 0))
                raw = p_item.get("runtime_trimmed_avg_ttft_ms")
                if isinstance(raw, bool):
                    return None
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                return None
            return value if samples >= 1 and isfinite(value) and value > 0 else None

        def _site_scale_value(code, field, maximum):
            for range_key in ranges:
                source = range_data.get(range_key, {}).get(code)
                reputation = source.get("reputation") if isinstance(source, dict) else None
                if field == "popularity" and range_key != "1h" and isinstance(reputation, dict):
                    continue
                site_field = "popularity_share" if field == "popularity" else "stars"
                value = (_market_number(reputation.get(site_field)) if isinstance(reputation, dict)
                         else _market_number(source.get(field)) if isinstance(source, dict) else None)
                if (field == "popularity" and isinstance(reputation, dict)
                        and reputation.get("popularity_range") not in (None, range_key)):
                    continue
                expiry_field = "popularity_expires_at" if field == "popularity" else "review_expires_at"
                expires_at = reputation.get(expiry_field) if isinstance(reputation, dict) else None
                if expires_at:
                    try:
                        expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                        if expiry.tzinfo is None:
                            expiry = expiry.astimezone()
                        if expiry.timestamp() <= time.time():
                            continue
                    except (TypeError, ValueError, OverflowError):
                        continue
                if field == "popularity" and isinstance(reputation, dict) and value is not None:
                    if value > 1:
                        continue
                    value *= 100
                if value is not None and value <= maximum:
                    return value
            return None

        for code, it in providers_by_code.items():
            if self.snapshot_scope_id() != request_scope:
                return failed_result()

            for range_key in ranges:
                update = range_data.get(range_key, {}).get(code)
                if update is not None:
                    it = self._merge_model_health(it, update)

            # Keep listed providers searchable during temporary probe errors.
            if is_banned_provider(code, it):
                continue

            item_1h = range_data.get("1h", {}).get(code, {})
            item_6h = range_data.get("6h", {}).get(code, {})
            item_24h = range_data.get("24h", {}).get(code, {})
            item_7d = range_data.get("7d", {}).get(code, {})
            popularity = _site_scale_value(code, "popularity", 100)
            stars = _site_scale_value(code, "stars", 5)

            mult = it.get("rate_multiplier")
            if mult is None:
                mult = 1.0

            availability_status, availability_source = self._provider_availability(it, time.time())
            is_avail = availability_status == "healthy"
            visible_in_hall = it.get("visible_in_hall", it.get("available")) is True
            error_cat = it.get("error_category") or ""

            # 1h / 6h / 24h / 7d Cache hit rates
            c1_v, c1_s = _parse_cache(item_1h)
            c6_v, c6_s = _parse_cache(item_6h)
            c24_v, c24_s = _parse_cache(item_24h)
            c7_v, c7_s = _parse_cache(item_7d)

            cache_hit_val = c1_v if c1_v is not None else 0.0
            cache_hit_str = f"{c1_v:.1f}%" if c1_v is not None else "-"
            has_cache = (c1_v is not None)
            cache_multi_str = f"{c1_s}/{c6_s}/{c24_s}/{c7_s}"

            # 1h / 6h / 24h / 7d Success rates
            s1_v, s1_s = _window_sr(item_1h, "1h")
            s6_v, s6_s = _window_sr(item_6h, "6h")
            s24_v, s24_s = _window_sr(item_24h, "24h")
            s7_v, s7_s = _window_sr(item_7d, "7d")
            probe_rate, probe_text = _parse_sr(group_items_6h.get(code, {}).get("probe_success_rate_6h"))
            # Preserve the aggregate view's legacy fallback and identify it in the UI.
            uses_group_probe = model is None and s6_v is None and probe_rate is not None
            if uses_group_probe:
                s6_v, s6_s = probe_rate, probe_text

            if s1_v is not None:
                sr_percent = round(s1_v, 1)
                sr_str = f"{sr_percent:.1f}%"
                has_sr = True
            elif s6_v is not None:
                sr_percent = round(s6_v, 1)
                sr_str = f"{sr_percent:.1f}%"
                has_sr = True
            else:
                sr_percent = None
                sr_str = "--"
                has_sr = False
            sr_multi_str = f"{s1_s}/{s6_s}/{s24_s}/{s7_s}"

            # 1h / 6h / 24h / 7d Effective multipliers
            e1_v, e1_s = _parse_eff(item_1h)
            e6_v, e6_s = _parse_eff(item_6h)
            e24_v, e24_s = _parse_eff(item_24h)
            e7_v, e7_s = _parse_eff(item_7d)

            eff_mult_val = e1_v
            eff_mult_str = f"{e1_v:.2f}x" if e1_v is not None else "--"
            eff_ready = bool(item_1h.get("effective_multiplier_ready", False))
            eff_reason_raw = item_1h.get("effective_multiplier_reason")
            reason_map = {
                "not_configured": "未配置",
                "insufficient_samples": "样本不足",
                "no_samples": "暂无样本",
                "no_input_spend": "暂无输入消费",
                "pricing_reference_unavailable": "参考不可用",
                "openrouter_reference_unavailable": "参考不可用",
                "runtime_window_not_ready": "尚未就绪",
                "runtime_metrics_stale": "数据过期",
                "openrouter_reference_stale": "参考已过期",
            }
            eff_reason_str = reason_map.get(eff_reason_raw, eff_reason_raw or "")
            eff_multi_str = f"{e1_s}/{e6_s}/{e24_s}/{e7_s}"

            # TTFT & TPS
            stat = stats_by_code.get(code, {})
            if model is None:
                ttft_ms = next((value for value in (
                    it.get("avg_ttft_ms"), it.get("user_avg_ttft_ms"), stat.get("avg_ttft_ms")
                ) if value is not None), None)
            else:
                ttft_ms = item_1h.get("avg_ttft_ms")
            ttft_str = f"{ttft_ms/1000:.1f}s" if ttft_ms is not None else "--"

            tps_by_range = {
                range_key: _parse_tps(range_data.get(range_key, {}).get(code, {}))
                for range_key in ranges
            }
            tps_val = tps_by_range["1h"]
            tps_str = f"{tps_val:.1f} t/s" if tps_val is not None else "--"
            tps_multi_str = "/".join(
                f"{value:.0f}" if value is not None else "--"
                for value in tps_by_range.values()
            )
            average_duration_ms_by_range = {
                range_key: _parse_average_duration(range_data.get(range_key, {}).get(code, {}))
                for range_key in ranges
            }
            average_duration_multi_str = "/".join(
                format_duration_seconds(value) for value in average_duration_ms_by_range.values()
            )
            average_sample_percent_by_range = {
                range_key: range_data.get(range_key, {}).get(code, {}).get("summary_sample_percent")
                for range_key in ranges
            }

            # Retain unrounded percentages (the parsers above already convert
            # ratios to percent). Missing windows stay None, including counts.
            cache_hit_rate_by_range = dict(zip(ranges, (c1_v, c6_v, c24_v, c7_v)))
            success_rate_by_range = dict(zip(ranges, (s1_v, s6_v, s24_v, s7_v)))
            effective_multiplier_by_range = dict(zip(ranges, (e1_v, e6_v, e24_v, e7_v)))
            effective_input_price_by_range = {}
            rate_multiplier_by_range = {}
            sample_count_by_range = {}
            ttft_ms_by_range = {}
            report_ratio_by_range = {}
            warning_ratio = warning_window = warning_threshold = None
            for range_key in ranges:
                entry = range_data.get(range_key, {}).get(code, {})
                report_ratio_by_range[range_key] = _input_comparison_ratio(entry.get("input_comparison"))
                if warning_ratio is None and entry.get("report_warning_window"):
                    ratio = _input_comparison_ratio(entry.get("input_warning_comparison"))
                    if ratio is not None:
                        warning_ratio = ratio
                        warning_window = entry["report_warning_window"]
                        warning_threshold = entry["report_warning_threshold"]
                effective_input_price_by_range[range_key] = _market_number(
                    entry.get("effective_input_price_per_million_1h"))
                rate_multiplier_by_range[range_key] = _market_number(entry.get("rate_multiplier"))
                sample_count_by_range[range_key] = _market_number(
                    ((entry.get("summary_models") or {}).get(model) or {}).get("sample_count")
                    if model is not None else entry.get("runtime_trimmed_avg_sample_count"))
                model_latency = ((entry.get("summary_models") or {}).get(model) or {}).get("user_latency_ms")
                latency = (model_latency if model is not None and model_latency is not None else
                           entry.get("runtime_trimmed_avg_ttft_ms") if model is None else
                           entry.get("avg_ttft_ms"))
                if latency is None and model is None:
                    latency = next((value for value in (entry.get("avg_ttft_ms"),
                                                        entry.get("user_avg_ttft_ms"))
                                    if value is not None), None)
                ttft_ms_by_range[range_key] = _market_number(latency)
                average_duration_ms_by_range[range_key] = _market_number(latency)
            metric_semantics = {
                "ttft_ms_by_range": {
                    "source": "summary_models[model].user_latency_ms" if model is not None
                              else "avg_ttft_ms / user_avg_ttft_ms",
                    "unit": "ms", "note": "模型模式与平均响应同源，不能推断为总延迟"},
                "average_duration_ms_by_range": {
                    "source": "summary_models[model].user_latency_ms" if model is not None
                              else "runtime_trimmed_avg_ttft_ms / avg_ttft_ms",
                    "unit": "ms", "note": "TTFT，不代表已证实的总延迟"},
                "effective_input_price_by_range": {
                    "source": "summary_models[model].effective_input_price_per_million" if model is not None
                              else "effective_input_price_per_million_1h (each response range)",
                    "unit": "per_million_input_tokens", "currency": None,
                    "note": "保留上游原值；币种未证实，不换算汇率"},
                "report_ratio_by_range": {
                    "source": "summary_models[model].input_comparison.multiplier" if model is not None
                              else "input_comparison.multiplier",
                    "unit": "ratio", "note": "同分组、同模型、同统计窗的上报量／本地参考量"},
            }

            # 1M tokens effective input price
            price_1m = effective_input_price_by_range["1h"]
            price_1m_str = f"¥{price_1m:.2f}/M" if price_1m is not None else "--"

            # Reference cache hit rate
            rc_1h_obj = item_1h.get("runtime_cache_1h") or {}
            cref_raw = rc_1h_obj.get("reference_cache_hit_rate")
            if cref_raw is not None:
                cref_val = float(cref_raw) * 100.0 if float(cref_raw) <= 1.0 else float(cref_raw)
                ref_cache_str = f"{round(cref_val)}%"
                ref_cache_val = cref_val
            else:
                ref_cache_str = "--"
                ref_cache_val = None

            # Detection media / image
            snapshots = [index[code] for index in range_data.values() if code in index]
            detections = [entry.get("model_detection") or {} for entry in snapshots]
            md = max(detections, key=lambda entry: (
                parse_iso_timestamp(entry.get("detected_at")) or 0,
                bool(entry.get("status")),
                bool((entry.get("presentation") or {}).get("text")),
            ))
            dm = verification_media.get(str(it.get("group_id"))) or next(
                (entry["detection_media"] for entry in snapshots if entry.get("detection_media")), {})
            pres = dm.get("presentation") or {}
            img = pres.get("image") or {}
            img_url = img.get("url")
            full_img_url = urljoin(self.BASE_URL, img_url) if img_url else ""
            image_status = dm.get("verification")
            if image_status not in ("passed", "degraded", "unverified"):
                image_status = "unverified"
            image_ts = parse_iso_timestamp(dm.get("published_at"))
            image_label = {"passed": "通过", "degraded": "降质", "unverified": "未验证"}[image_status]
            image_color = {"passed": "#10B981", "degraded": "#EF4444", "unverified": "#64748B"}[image_status]
            image_dot = {"passed": "🟢", "degraded": "🔴", "unverified": "⚪"}[image_status]
            image_tip = f"官方图片验证 {image_label}"
            if image_ts:
                image_tip += "\n图片时间 " + format_iso_timestamp(dm.get("published_at"))
            if verification_warning:
                image_tip += "\n" + verification_warning
            group_id = it.get("group_id")
            if not full_img_url and group_id:
                full_img_url = f"{self.BASE_URL}/api/v2/public/providers/{group_id}/images"

            # Model verification / detection (是否通过 / 疑似 / 其他)
            md_status = md.get("status")
            md_model = md.get("model", "")
            md_reason = md.get("user_reason", "")
            detected_at_raw = md.get("detected_at")
            probe_ts = parse_iso_timestamp(detected_at_raw)
            md_time = format_iso_timestamp(detected_at_raw) if probe_ts else ""

            # Candy question test (糖果题: 21 为正确，其他为错误)
            model_presentation = md.get("presentation") or {}
            candy_text = model_presentation.get("text") or pres.get("text") or {}
            candy_ts = probe_ts if model_presentation.get("text") else parse_iso_timestamp(dm.get("published_at"))
            candy_ans = str(candy_text.get("answer") or "").strip()
            candy_res = candy_text.get("result")

            if candy_ans or isinstance(candy_res, bool):
                if candy_res is True or (candy_res is None and candy_ans == "21"):
                    candy_status = "correct"
                    candy_label = "21"
                    candy_color = "#10B981"
                    candy_dot = "🟢"
                    candy_tip = f"糖果题: 🟢 通过 (回答: {candy_ans})\n题目: 三种口味糖果问题\n正确答案: 21"
                else:
                    candy_status = "wrong"
                    candy_label = candy_ans
                    candy_color = "#EF4444"
                    candy_dot = "🔴"
                    candy_tip = f"糖果题: 🔴 不通过 (回答: {candy_ans})\n题目: 三种口味糖果问题\n正确答案: 21"
            else:
                candy_status = "none"
                candy_label = "--"
                candy_color = "#64748B"
                candy_dot = "⚪"
                candy_tip = "糖果题: ⚪ 暂无实测数据"

            if md_status == "passed":
                det_status = "passed"
                det_label = "通过"
                det_color = "#10B981"
                det_dot = "🟢"
                det_tip = f"模型检测: 🟢 通过\n测试目标: {md_model or '默认'}\n说明: {md_reason or '官方验证通过'}"
                if md_time:
                    det_tip += f"\n检测时间: {md_time}"
            elif md_status == "suspected":
                det_status = "suspected"
                det_label = "疑似"
                det_color = "#F59E0B"
                det_dot = "🟠"
                det_tip = f"模型检测: 🟠 疑似 (存疑)\n测试目标: {md_model or '默认'}\n说明: {md_reason or '验证无法定论'}"
                if md_time:
                    det_tip += f"\n检测时间: {md_time}"
            elif md_status == "insufficient_evidence":
                det_status = "inconclusive"
                det_label = "待定"
                det_color = "#64748B"
                det_dot = "⚪"
                det_tip = f"模型检测: ⚪ 证据不足 (无法定论)\n测试目标: {md_model or '默认'}\n说明: {md_reason or '暂无定论'}"
                if md_time:
                    det_tip += f"\n检测时间: {md_time}"
            elif md_status == "detection_failed":
                det_status = "failed"
                det_label = "失败"
                det_color = "#64748B"
                det_dot = "⚪"
                det_tip = f"模型检测: ⚪ 检测失败\n说明: {md_reason or '检测暂时不可用'}"
            else:
                det_status = "other"
                det_label = "未检"
                det_color = "#475569"
                det_dot = "⚪"
                det_tip = "模型检测: ⚪ 未配置 / 暂无检测数据"

            # Persist reading to metrics history
            if probe_ts and (det_status != "other" or (candy_status != "none" and candy_ts == probe_ts)):
                rec = {"t": probe_ts}
                # Legacy history metrics have no reference-model dimension.
                if model is None and eff_mult_val is not None:
                    rec["eff"] = round(eff_mult_val, 4)
                if model is None and has_cache:
                    rec["cache"] = round(cache_hit_val, 1)
                if model is None and has_sr and sr_percent is not None:
                    rec["sr"] = round(sr_percent, 1)
                if det_status and det_status != "other":
                    rec["det"] = det_status
                    rec["det_lbl"] = det_label
                    if md_model:
                        rec["det_m"] = md_model
                    if md_reason:
                        rec["det_r"] = md_reason
                    if md_time:
                        rec["det_t"] = md_time
                if candy_status != "none" and candy_ts == probe_ts:
                    rec["candy"] = candy_status
                    rec["candy_ans"] = candy_ans

                self._history_upsert(code, rec)
            if candy_ts and candy_ts != probe_ts and candy_status != "none":
                self._history_upsert(code, {"t": candy_ts, "candy": candy_status, "candy_ans": candy_ans})
            if image_ts:
                self._history_upsert(code, {"t": image_ts, "image_verification": image_status,
                                            "image_result_id": dm.get("id")})

            if not is_avail or not visible_in_hall:
                off_reason = ("模型状态待更新" if availability_status == "unknown" else
                              f"探针异常: {error_cat}" if error_cat else "暂不可用")
                det_tip += f"\n⚠️ [官网状态]: {off_reason}"

            # Check codex-auto-review model support (审阅)
            group_models = it.get("group_models", []) or []
            m_cards = it.get("model_cards", []) or []
            all_m_names = [m.get("model", "") for m in group_models if isinstance(m, dict)] + [m.get("model", "") for m in m_cards if isinstance(m, dict)]
            has_codex_review = any("codex-auto-review" in m.lower() for m in all_m_names)
            review_dot = "🟢" if has_codex_review else "🔴"
            review_color = "#10B981" if has_codex_review else "#EF4444"
            review_tip = (
                f"审阅 (codex-auto-review): 🟢 支持\n供应商: {code}\n可直接用于 Codex 自动代码审查"
                if has_codex_review else
                f"审阅 (codex-auto-review): 🔴 不支持\n供应商: {code}"
            )

            all_parsed_providers.append({
                "code": code,
                "reference_model": model,
                "group_id": group_id,
                "popularity": popularity,
                "stars": stars,
                "rate_multiplier": mult,
                "multiplier_str": f"{mult:.2f}x",
                "effective_multiplier": eff_mult_val,
                "effective_multiplier_str": eff_mult_str,
                "effective_multiplier_ready": eff_ready,
                "effective_multiplier_reason": eff_reason_str,
                "effective_multiplier_multi_str": eff_multi_str,
                "effective_input_price": price_1m,
                "effective_input_price_str": price_1m_str,
                "cache_hit_rate": cache_hit_str,
                "cache_hit_val": cache_hit_val,
                "cache_hit_multi_str": cache_multi_str,
                "reference_cache_hit_rate": ref_cache_str,
                "reference_cache_val": ref_cache_val,
                "has_cache_rate": has_cache,
                "ttft_str": ttft_str,
                "ttft_ms": ttft_ms if ttft_ms is not None else 99999,
                "tps_str": tps_str,
                "tps_by_range": tps_by_range,
                "cache_hit_rate_by_range": cache_hit_rate_by_range,
                "success_rate_by_range": success_rate_by_range,
                "group_probe_success_rate_6h": probe_rate,
                "success_rate_6h_uses_group_probe": uses_group_probe,
                "effective_multiplier_by_range": effective_multiplier_by_range,
                "rate_multiplier_by_range": rate_multiplier_by_range,
                "effective_input_price_by_range": effective_input_price_by_range,
                "sample_count_by_range": sample_count_by_range,
                "ttft_ms_by_range": ttft_ms_by_range,
                "report_ratio_by_range": report_ratio_by_range,
                "report_warning_ratio": warning_ratio,
                "report_warning_window": warning_window,
                "report_warning_threshold": warning_threshold,
                "metric_semantics": metric_semantics,
                "tps_multi_str": tps_multi_str,
                "average_duration_ms_by_range": average_duration_ms_by_range,
                "average_duration_multi_str": average_duration_multi_str,
                "average_sample_percent_by_range": average_sample_percent_by_range,
                "success_rate": sr_percent,
                "success_rate_str": sr_str,
                "success_rate_multi_str": sr_multi_str,
                "has_success_rate": has_sr,
                "available": is_avail,
                "availability_status": availability_status,
                "availability_source": availability_source,
                "visible_in_hall": visible_in_hall,
                "error_category": error_cat,
                "is_online": is_avail and visible_in_hall,
                "has_image": bool(full_img_url),
                "image_url": full_img_url,
                "image_verification_status": image_status,
                "image_verification_label": image_label,
                "image_verification_color": image_color,
                "image_verification_dot": image_dot,
                "image_verification_tip": image_tip,
                "featured": code in featured_codes,
                "published_models": sorted(published_models[code]) if code in published_models else None,
                "image_verified_at": image_ts,
                "detections_enabled": it.get("detections_enabled"),
                "detection_status": det_status,
                "detection_label": det_label,
                "detection_color": det_color,
                "detection_dot": det_dot,
                "detection_tip": det_tip,
                "detection_model": md_model,
                "detection_raw_status": md_status,
                "candy_status": candy_status,
                "candy_label": candy_label,
                "candy_color": candy_color,
                "candy_dot": candy_dot,
                "candy_tip": candy_tip,
                "candy_answer": candy_ans,
                "has_codex_review": has_codex_review,
                "review_dot": review_dot,
                "review_color": review_color,
                "review_tip": review_tip,
                "models": all_m_names,
                "public_detail": (it.get("public_detail") or "").strip(),
                "is_excluded": code in excluded_codes,
            })

        # SQLite writes are incremental. The fallback path still uses the
        # existing atomic JSON writer.
        self._save_metrics_history()

        # Sort all providers alphabetically by name for selection dialogs
        all_parsed_providers.sort(key=lambda x: x["code"].lower())

        # Automatic matches and featured groups share the displayed ranking.
        is_auto = True
        # Automatic mode: dynamically filter matching default thresholds (updated every minute)
        # 严格筛选：必须当前在架并可用 (available=True 且 visible_in_hall=True)，具备实测有效缓存率与成功率（>= 80%）
        matched_providers = [
            p for p in all_parsed_providers
            if p["code"] not in excluded_codes
            and p["available"]
            and p.get("visible_in_hall", True)
            and p["has_success_rate"]
            and p["success_rate"] is not None
            and p["success_rate"] >= DEFAULT_FILTER_MIN_SR
            and p["has_cache_rate"]
            and p["cache_hit_val"] >= DEFAULT_FILTER_MIN_CACHE
            and p["effective_multiplier"] is not None
            and p["effective_multiplier"] <= DEFAULT_FILTER_MAX_EFF
            and p["rate_multiplier"] <= DEFAULT_FILTER_MAX_NOM
        ]
        if matched_providers:
            monitored_rows = matched_providers
        else:
            # Fallback: strictly require valid cache, success rate, online status, and <= 0.2x multiplier
            monitored_rows = [
                p for p in all_parsed_providers
                if p["code"] not in excluded_codes
                and p["available"]
                and p.get("visible_in_hall", True)
                and p["has_success_rate"]
                and p["success_rate"] is not None
                and p["success_rate"] >= DEFAULT_FILTER_MIN_SR
                and p["has_cache_rate"]
                and p["cache_hit_val"] >= DEFAULT_FILTER_MIN_CACHE
                and (p["rate_multiplier"] <= DEFAULT_FILTER_MAX_NOM or (p["effective_multiplier"] is not None and p["effective_multiplier"] <= DEFAULT_FILTER_MAX_EFF))
            ]
            monitored_rows.sort(key=lambda row: provider_rank_key(row, ranking))
            monitored_rows = monitored_rows[:5]

        # Keep previously matched rows visible only while their metrics are missing.
        # Current values below the thresholds still remove a row immediately.
        pending_codes = set()
        if is_auto:
            previous_codes = {
                p["code"] for p in (cached_data or {}).get("monitored_providers", [])
            }
            monitored_codes = {p["code"] for p in monitored_rows}
            for provider in all_parsed_providers:
                status_unknown = provider["availability_status"] == "unknown"
                if ((provider["code"] not in previous_codes and not status_unknown)
                        or provider["code"] in monitored_codes
                        or provider["code"] in excluded_codes
                        or not provider["visible_in_hall"]
                        or not provider["is_online"] and not status_unknown):
                    continue
                metrics_missing = (
                    not provider["has_success_rate"]
                    or not provider["has_cache_rate"]
                    or provider["effective_multiplier"] is None
                )
                below_threshold = (
                    (provider["has_success_rate"] and provider["success_rate"] < DEFAULT_FILTER_MIN_SR)
                    or (provider["has_cache_rate"] and provider["cache_hit_val"] < DEFAULT_FILTER_MIN_CACHE)
                    or provider["rate_multiplier"] > DEFAULT_FILTER_MAX_NOM
                    or (provider["effective_multiplier"] is not None
                        and provider["effective_multiplier"] > DEFAULT_FILTER_MAX_EFF)
                )
                if (metrics_missing or status_unknown) and not below_threshold:
                    provider["metrics_pending"] = True
                    pending_codes.add(provider["code"])
                    monitored_rows.append(provider)

        # Featured groups bypass metric thresholds only when the selected model
        # is published in at least one of the four source windows.
        monitored_codes = {provider["code"] for provider in monitored_rows}
        for provider in all_parsed_providers:
            if (not provider["featured"] or provider["code"] in excluded_codes
                    or provider["code"] in monitored_codes):
                continue
            if model is not None and model not in published_models.get(provider["code"], set()):
                continue
            if (not provider["has_success_rate"] or not provider["has_cache_rate"]
                    or provider["effective_multiplier"] is None
                    or provider["availability_status"] == "unknown"):
                provider["metrics_pending"] = True
                pending_codes.add(provider["code"])
            monitored_rows.append(provider)

        online_rows = [p for p in all_parsed_providers
                       if p["code"] not in excluded_codes and p["is_online"]]
        missing_metrics = sum(
            (not p["has_success_rate"] or not p["has_cache_rate"] or p["effective_multiplier"] is None)
            and p["rate_multiplier"] <= DEFAULT_FILTER_MAX_NOM
            and (not p["has_success_rate"] or p["success_rate"] >= DEFAULT_FILTER_MIN_SR)
            and (not p["has_cache_rate"] or p["cache_hit_val"] >= DEFAULT_FILTER_MIN_CACHE)
            and (p["effective_multiplier"] is None or p["effective_multiplier"] <= DEFAULT_FILTER_MAX_EFF)
            for p in online_rows
        )
        pool = self.get_candidate_pool()
        result = {
            "success": True,
            "reference_model": model,
            "market_platform": "OpenAI" if self.openai_market_only else None,
            "available_reference_models": available_models,
            "provenance": provenance,
            "verification_warning": verification_warning,
            "auto_mode": is_auto,
            "all_providers": all_parsed_providers,
            "monitored_providers": monitored_rows,
            "featured_codes": sorted(featured_codes),
            "candidate_pool": pool,
            "excluded_codes": list(excluded_codes),
            "missing_ranges": missing_ranges,
            "pending_metric_codes": sorted(pending_codes),
            "unknown_availability_codes": [p["code"] for p in all_parsed_providers
                                           if p["visible_in_hall"] and p["availability_status"] == "unknown"
                                           and p["code"] not in excluded_codes],
            "availability_warning": "部分模型状态待更新，已跳过相关候选" if any(
                p["availability_status"] == "unknown" and p["code"] in pending_codes
                for p in monitored_rows) else "",
            "filter_summary": {
                "total": len(all_parsed_providers),
                "online": len(online_rows),
                "missing_metrics": missing_metrics,
                "matched": len(monitored_rows) - len(pending_codes),
            },
            "warning": failed_windows or ("部分指标暂缺，等待刷新" if pending_codes or missing_ranges else ""),
            "updated_at": time.strftime("%H:%M:%S", time.localtime(now)),
            "fetched_at": now,
        }

        if self.snapshot_scope_id() != request_scope:
            return failed_result()
        result = ranked_snapshot(result, ranking_settings(self.config))
        # Only complete responses enter last-good. A failed disk write is visible
        # but does not turn a good online read into an automatic retry loop.
        if not missing_ranges:
            last_good = public_snapshot(result)
            self._last_good_snapshots[model] = last_good
            self._last_good_snapshots.move_to_end(model)
            while len(self._last_good_snapshots) > self._model_data_cache_max:
                self._last_good_snapshots.popitem(last=False)
            self._snapshot_cache.save(request_scope, result)
            self.snapshot_warning = self._snapshot_cache.last_error
        if self.snapshot_scope_id() != request_scope:
            return failed_result()
        result["snapshot_warning"] = self.snapshot_warning
        self._record_query_observations([p["code"] for p in all_parsed_providers], time.time())
        result["history_warning"] = self.history_warning
        if self.snapshot_scope_id() != request_scope:
            return failed_result()
        self.cached_data = result
        self._record_refresh_diagnostic({"at": now, "success": True, "model": model,
                                         "ranges": range_diagnostics, "summary": result["filter_summary"],
                                         "unknown_availability": len(result["unknown_availability_codes"])})
        self.last_fetch_time = now
        self._model_data_cache[model] = (now, result)
        self._model_data_cache.move_to_end(model)
        while len(self._model_data_cache) > self._model_data_cache_max:
            self._model_data_cache.popitem(last=False)
        return result

    def get_provider_history_images(self, group_id: int, max_items: int = 60, ttl: int = 60) -> List[Dict[str, Any]]:
        """
        Online fetch of all historical pelican images for the provider from /api/v2/public/providers/{group_id}/images.
        Returns image items without downloading them to disk.
        Cached in-memory for `ttl` seconds to eliminate network lag on repeated clicks.
        """
        with self._history_metadata_lock:
            return self._get_provider_history_images(group_id, max_items, ttl)

    def _get_provider_history_images(self, group_id, max_items, ttl):
        now = time.time()
        cache_key = (group_id, max_items)
        if cache_key in self.history_metadata_cache:
            ts, cached_items = self.history_metadata_cache[cache_key]
            if now - ts < ttl:
                self.history_metadata_cache.move_to_end(cache_key)
                return cached_items

        url = f"{self.BASE_URL}/api/v2/public/providers/{group_id}/images"
        all_items = []
        cursor = None
        seen_cursors = set()
        seen_images = set()
        try:
            while len(all_items) < max_items:
                params = {"cursor": cursor} if cursor else {}
                resp = None
                try:
                    requested_token = self.access_token
                    resp = self.session.get(url, params=params, timeout=6)
                    if resp.status_code == 401:
                        resp.close()
                        resp = None
                        if self.ensure_authenticated(force=True, rejected_token=requested_token):
                            resp = self.session.get(url, params=params, timeout=6)
                    if resp is None or resp.status_code != 200:
                        return all_items
                    data = resp.json().get("data") or {}
                finally:
                    if resp is not None:
                        resp.close()
                items = data.get("items", [])
                if not items:
                    break
                for it in items:
                    identity = (it.get("id"), it.get("published_at"))
                    if identity in seen_images:
                        continue
                    seen_images.add(identity)
                    dm = it.get("presentation", {}).get("image", {})
                    img_u = dm.get("url")
                    if img_u:
                        all_items.append({
                            "id": str(it.get("id")),
                            "published_at": it.get("published_at"),
                            "published_at_str": format_iso_timestamp(it.get("published_at")),
                            "url": urljoin(self.BASE_URL, img_u),
                            "verification": it.get("verification", "unverified"),
                            "title": dm.get("title", {}).get("zh", "鹈鹕"),
                        })
                        if len(all_items) >= max_items:
                            break
                cursor = data.get("next_cursor")
                if not cursor or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
            self.history_metadata_cache[cache_key] = (now, all_items)
            self.history_metadata_cache.move_to_end(cache_key)
            while len(self.history_metadata_cache) > self._history_metadata_cache_max:
                self.history_metadata_cache.popitem(last=False)
        except Exception as e:
            print("Error fetching provider history images:", e)
        return all_items

    def _load_image_verification_history(self, provider):
        if not provider or provider.get("detections_enabled") is not True:
            return
        code = provider.get("code")
        for image in self.get_provider_history_images(provider["group_id"]):
            at = parse_iso_timestamp(image.get("published_at"))
            state = image.get("verification")
            if at and state in ("passed", "degraded", "unverified"):
                self._history_upsert(code, {"t": at, "image_verification": state,
                                            "image_result_id": image.get("id")})
        self._save_metrics_history()

    def refresh_provider_image_history(self, code):
        """Backfill remote image verdicts separately from the local timeline read."""
        snapshot = self.cached_data or {}
        provider = next((item for item in snapshot.get("all_providers", [])
                         if item.get("code") == code), None)
        self._load_image_verification_history(provider)

    def get_metrics_history(self) -> Dict[str, List[Dict[str, Any]]]:
        """Return a complete history snapshot for compatibility callers."""
        if self._metrics_history is not None:
            return self._metrics_history
        if not self._history_db_enabled:
            self._metrics_history = self._load_legacy_metrics_history()
            return self._metrics_history
        try:
            conn = sqlite3.connect(self.metrics_history_db, timeout=5)
            rows = conn.execute(
                "SELECT code, payload FROM metrics_history ORDER BY code, timestamp"
            ).fetchall()
            conn.close()
            history_map: Dict[str, List[Dict[str, Any]]] = {}
            for code, payload in rows:
                try:
                    item = self._decode_history_payload(payload)
                except Exception:
                    continue
                if isinstance(item, dict):
                    history_map.setdefault(code, []).append(item)
            self._metrics_history = history_map
            return history_map
        except Exception:
            self._metrics_history = self._load_legacy_metrics_history()
            self._history_db_enabled = False
            return self._metrics_history

    def get_provider_timeline_data(self, code: str, days: int = 7, granularity_mins: int = 30) -> Dict[str, Any]:
        """
        Organize historical probe, model detection, and candy question test records into
        a 24-hour daily timeline grid:
        - Exactly 1 row per day, latest date at the top (today -> yesterday -> ...).
        - 24 hours horizontally subdivided into slots by `granularity_mins` (e.g. 30 min -> 48 slots/day).
        - Each slot reports real detection status ('passed', 'suspected', 'other', 'none', 'future')
          and candy status ('correct', 'wrong', 'none', 'future').
        """
        now = time.time()
        now_dt = datetime.fromtimestamp(now)
        today_start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_ts = today_start_dt.timestamp()

        # Current live provider data
        live_provider = None
        if self.cached_data:
            for p in self.cached_data.get("all_providers", []):
                if p.get("code") == code:
                    live_provider = p
                    break

        # Local history is available immediately, independently of remote image pagination.
        # Load metrics history and prepare sorted timestamps for O(log N) binary search
        read_errors = []
        history_list = sorted(
            (record for record in self._history_load(code, errors=read_errors)
             if not str(record.get("det_r", "")).startswith("鹈鹕测图:")),
            key=lambda record: record.get("t", 0),
        )
        timestamps = [r.get("t", 0) for r in history_list]
        observations = self._load_query_observations(
            code, today_start_ts - (days - 1) * 86400, errors=read_errors)

        slots_per_day = max(1, int(round(1440 / granularity_mins)))
        slot_duration = granularity_mins * 60

        daily_rows = []
        weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

        for day_offset in range(days):
            day_dt = today_start_dt - timedelta(days=day_offset)
            day_start_ts = day_dt.timestamp()
            date_str = day_dt.strftime("%Y-%m-%d")
            display_date = day_dt.strftime("%m-%d")
            w_cn = weekday_names[day_dt.weekday()]
            if day_offset == 0:
                display_label = f"{display_date} 今天"
            elif day_offset == 1:
                display_label = f"{display_date} 昨天"
            else:
                display_label = f"{display_date} {w_cn}"

            slots = []
            det_passed_slots = 0
            det_tested_slots = 0
            candy_correct_slots = 0
            candy_tested_slots = 0
            image_passed_slots = 0
            image_tested_slots = 0

            # Scan all slots for this day
            for s in range(slots_per_day):
                s_start_ts = day_start_ts + s * slot_duration
                s_end_ts = s_start_ts + slot_duration
                s_h = (s * granularity_mins) // 60
                s_m = (s * granularity_mins) % 60
                e_h = ((s + 1) * granularity_mins) // 60
                e_m = ((s + 1) * granularity_mins) % 60
                range_str = f"{s_h:02d}:{s_m:02d}~{e_h:02d}:{e_m:02d}"

                if s_start_ts > now:
                    slots.append({
                        "slot_index": s,
                        "time_range": range_str,
                        "is_future": True,
                        "det_status": "future",
                        "candy_status": "future",
                        "image_status": "future",
                        "det_label": "未到时间",
                        "candy_label": "未到时间",
                        "image_label": "未到时间",
                        "details": None,
                    })
                    continue

                # O(log N) Binary search for samples in this slot [s_start_ts, s_end_ts)
                i_start = bisect.bisect_left(timestamps, s_start_ts)
                i_end = bisect.bisect_left(timestamps, s_end_ts)

                records = history_list[i_start:i_end]
                model_results = ("passed", "suspected", "wrong", "failed", "inconclusive")
                model_record = next((r for r in reversed(records) if r.get("det") in model_results), {})
                candy_record = next((r for r in reversed(records) if r.get("candy") in ("correct", "wrong")), {})
                image_record = next((r for r in reversed(records)
                                     if r.get("image_verification") in ("passed", "degraded", "unverified")), {})
                record = model_record or candy_record or image_record or (records[-1] if records else {})
                observation_idx = bisect.bisect_left(observations, s_start_ts)
                observed = observation_idx < len(observations) and observations[observation_idx] < s_end_ts
                missing_status = "no_data" if observed or records else "unobserved"
                if read_errors:
                    missing_status = "unavailable"
                s_det = model_record.get("det", missing_status)
                s_candy = candy_record.get("candy", missing_status)
                s_image = image_record.get("image_verification", missing_status)
                s_candy_ans = candy_record.get("candy_ans", "")
                s_model = model_record.get("det_m", "")
                s_reason = model_record.get("det_r", "")
                sample_time_str = record.get("det_t") or (datetime.fromtimestamp(record["t"]).strftime("%m-%d %H:%M:%S") if record else "")
                eff_val = record.get("eff")
                cache_val = record.get("cache")
                sr_val = record.get("sr")

                # Tally statistics
                if s_det == "passed":
                    det_passed_slots += 1
                    det_tested_slots += 1
                elif s_det in ("suspected", "wrong", "failed"):
                    det_tested_slots += 1

                if s_candy == "correct":
                    candy_correct_slots += 1
                    candy_tested_slots += 1
                elif s_candy == "wrong":
                    candy_tested_slots += 1
                if s_image in ("passed", "degraded"):
                    image_tested_slots += 1
                    image_passed_slots += int(s_image == "passed")

                missing_label = "本时段无新检测结果" if missing_status == "no_data" else "未采样 / 无历史记录"
                if missing_status == "unavailable":
                    missing_label = "历史读取异常，暂无法确定"
                det_lbl = {
                    "passed": "通过", "suspected": "疑似", "wrong": "未通过",
                    "failed": "检测失败", "inconclusive": "证据不足",
                }.get(s_det, missing_label)
                candy_lbl = {"correct": "通过", "wrong": "未通过"}.get(s_candy, missing_label)
                image_lbl = {"passed": "通过", "degraded": "降质", "unverified": "未验证"}.get(s_image, missing_label)

                slots.append({
                    "slot_index": s,
                    "time_range": range_str,
                    "is_future": False,
                    "det_status": s_det,
                    "candy_status": s_candy,
                    "image_status": s_image,
                    "det_label": det_lbl,
                    "candy_label": candy_lbl,
                    "image_label": image_lbl,
                    "image_sample_time": datetime.fromtimestamp(image_record["t"]).strftime("%m-%d %H:%M:%S") if image_record else "",
                    "image_result_id": image_record.get("image_result_id"),
                    "candy_ans": s_candy_ans,
                    "model": s_model,
                    "reason": s_reason,
                    "sample_time": sample_time_str,
                    "eff": eff_val,
                    "cache": cache_val,
                    "sr": sr_val,
                    "has_sample": bool(model_record or candy_record or image_record),
                    "was_queried": observed or bool(records),
                    "history_read_error": bool(read_errors),
                })

            det_rate_str = f"{(det_passed_slots / det_tested_slots * 100):.1f}%" if det_tested_slots > 0 else "--"
            candy_rate_str = f"{(candy_correct_slots / candy_tested_slots * 100):.1f}%" if candy_tested_slots > 0 else "--"

            daily_rows.append({
                "date_str": date_str,
                "display_label": display_label,
                "is_today": day_offset == 0,
                "slots": slots,
                "det_passed": det_passed_slots,
                "det_total": det_tested_slots,
                "det_rate_str": det_rate_str,
                "candy_correct": candy_correct_slots,
                "candy_total": candy_tested_slots,
                "candy_rate_str": candy_rate_str,
                "image_passed": image_passed_slots,
                "image_total": image_tested_slots,
                "image_rate_str": f"{image_passed_slots / image_tested_slots * 100:.1f}%" if image_tested_slots else "--",
            })

        return {
            "code": code,
            "provider": live_provider,
            "granularity_mins": granularity_mins,
            "slots_per_day": slots_per_day,
            "daily_rows": daily_rows,
            "generated_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "history_warning": "；".join(read_errors + ([self.history_warning] if self.history_warning else [])),
        }
