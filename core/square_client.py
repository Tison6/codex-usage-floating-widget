"""
Square API Relay Client (https://api.sqface.sbs).
Real-time monitors public model pricing, group ratios, descriptions, performance samples.
Supports user-defined group and model filtering with full metrics.
"""

import math
import re
import time
from threading import RLock
from typing import Dict, Any, Optional, List, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from core.square_alerts import account_scope, observed_ratios, valid_ratio
from core.site_endpoints import PreferredSiteSession


def _metric_number(value, maximum=None):
    """Keep missing, malformed, and non-finite metrics unknown."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or (maximum is not None and number > maximum):
        return None
    return number


def parse_output_price(m: Optional[Dict[str, Any]], group_multiplier: float = 1.0) -> Tuple[str, str]:
    """
    Parse output / completion token price per 1M tokens multiplied by group ratio,
    matching official Square user billing calculation.
    If tiered pricing expression exists, extracts Tier 1 (第一档, as requested by user).
    Returns (display_str, tooltip_str).
    """
    if not m:
        return "—", "输出价格未知"
    expr = m.get("billing_expr")
    mode = m.get("billing_mode")
    price = _metric_number(m.get("model_price"))
    ratio = _metric_number(m.get("model_ratio"))
    comp_ratio = _metric_number(m.get("completion_ratio", 1.0))

    mult = _metric_number(group_multiplier)
    if mult is None:
        return "—", "分组倍率未知，输出价格未知"

    # 1. Tiered expression
    if mode == "tiered_expr" and isinstance(expr, str):
        tier_matches = re.findall(r'tier\(\s*"([^"]*)"\s*,\s*([^)]+)\)', expr)
        if tier_matches:
            first_tier_label, first_tier_body = tier_matches[0]
            c_match = re.search(r'\bc\s*\*\s*([\d.eE+-]+)', first_tier_body)
            if c_match:
                base_val = _metric_number(c_match.group(1))
                if base_val is not None:
                    eff_val = round(base_val * mult, 4)
                    return f"${eff_val:g}", f"实付输出: ${eff_val:g}/1M (基准 ${base_val:g} × 倍率 {mult:g}x, 第1档: {first_tier_label})"
        c_match = re.search(r'\bc\s*\*\s*([\d.eE+-]+)', expr)
        if c_match:
            base_val = _metric_number(c_match.group(1))
            if base_val is not None:
                eff_val = round(base_val * mult, 4)
                return f"${eff_val:g}", f"实付输出: ${eff_val:g}/1M (基准 ${base_val:g} × 倍率 {mult:g}x)"
        return "—", "输出价格未知"

    # 2. Per-request pricing
    if price is not None and price > 0:
        base_val = float(price)
        eff_val = round(base_val * mult, 4)
        return f"${eff_val:g}/次", f"按次计费: ${eff_val:g}/次 (基准 ${base_val:g} × 倍率 {mult:g}x)"

    # 3. Standard ratio pricing: output = 2.0 * model_ratio * completion_ratio * group_multiplier
    if ratio is not None and comp_ratio is not None:
        cr = comp_ratio
        base_val = 2.0 * float(ratio) * float(cr)
        eff_val = round(base_val * mult, 4)
        return f"${eff_val:g}", f"实付输出: ${eff_val:g}/1M (折算: $2 × {ratio}x × {cr} × 倍率 {mult:g}x)"

    return "—", "输出价格未知"


def format_tps(val: Optional[float]) -> str:
    """Format TPS matching official web frontend."""
    if val is None or val <= 0:
        return "—"
    if val >= 1000:
        return f"{val/1000:.1f}K t/s"
    if val < 10:
        return f"{val:.2f} t/s"
    return f"{val:.1f} t/s"


def format_duration(ms: Optional[float]) -> str:
    """Format latency / TTFT in seconds or ms matching official web frontend."""
    if ms is None or ms <= 0:
        return "—"
    if ms >= 1000:
        return f"{ms/1000:.2f}s"
    return f"{round(ms)}ms"



# Default recommended groups to monitor if user hasn't configured
DEFAULT_SELECTED_GROUPS = [
    "混池优惠",
    "ds-v4.1可用",
    "terra分组",
    "gpt-已过鹈鹕测试不降智",
    "cc1",
]

# Default recommended models to monitor if user hasn't configured
DEFAULT_SELECTED_MODELS = [
    "claude-opus-5-5",
    "deepseek-v4.1-flash",
    "gpt-6-astra",
    "gpt-6.1-sol",
]

# Friendly display names for common models
MODEL_DISPLAY_NAMES = {
    "gpt-6-astra": "GPT-6 Astra",
    "gpt-6.1-sol": "GPT-6.1 Sol",
    "claude-opus-5-5": "Claude Opus 5.5",
    "deepseek-v4.1-flash": "DS-v4.1 Flash",
    "gpt-5.5": "GPT-5.5",
    "claude-sonnet-5": "Claude Sonnet 5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-sonnet-4-6": "Claude Sonnet 4.6",
    "gpt-5.6-terra": "GPT-5.6 Terra",
    "gpt-5.6-sol": "GPT-5.6 Sol",
    "gpt-5.6-luna": "GPT-5.6 Luna",
    "gpt-6-sol": "GPT-6 Sol",
    "claude-ultra": "Claude Ultra",
    "grok-4.7": "Grok 4.7",
    "glm-5.3": "GLM-5.3",
    "kimi-k3": "Kimi K3",
}

# Default mapping of group to primary monitored focus model
DEFAULT_GROUP_MODELS = {
    "cc-逆向": "claude-sonnet-4-6",
    "混池优惠": "gpt-6-astra",
    "deepseek-v4": "deepseek-v4-flash",
    "ds-v4.1": "deepseek-v4.1-flash",
    "ds-v4.1可用": "deepseek-v4.1-flash",
    "glm5.3与kimik3": "glm-5.3",
    "grok": "grok-4.7",
    "terra分组": "gpt-6-astra",
    "华强北claude": "claude-fable-5",
    "gpt-特惠分组": "gpt-6-astra",
    "codex": "gpt-6-astra",
    "codex-备用": "gpt-6-astra",
    "codex-新": "gpt-6-astra",
    "codex1": "gpt-6-astra",
    "gemini": "gemini-3.7-flash",
    "gpt-已过鹈鹕测试不降智": "gpt-6-astra",
    "pro专享": "gpt-6-astra",
    "限制宽松gpt": "gpt-6-astra",
    "cc-kiro": "claude-fable-5",
    "cc1": "claude-opus-5-5",
    "cc2": "claude-fable-5",
    "default": "claude-fable-5",
    "aws-cc": "claude-opus-5-5",
    "claude-ultra": "claude-fable-5",
    "luna专用分组": "gpt-5.4-mini",
    "官方max": "claude-fable-5",
    "gpt-image-2": "gpt-image-2",
    "按次分组": "claude-haiku4.5",
    "4k-image": "gpt-image-1",
    "image-4k超清": "gpt-image-2",
}

# Real benchmarks strictly matching Square official website modal data ([详情 >])
PERFORMANCE_BENCHMARKS = {
    "gpt-已过鹈鹕测试不降智": {
        "short_name": "已过鹈鹕",
        "color": "#10B981",
        "tps": "35.6 t/s",
        "ttft": "7.48s",
        "latency": "26.39s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "gpt-特惠分组": {
        "short_name": "特惠分组",
        "color": "#38BDF8",
        "tps": "32.5 t/s",
        "ttft": "4.67s",
        "latency": "21.19s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "pro专享": {
        "short_name": "pro专享",
        "color": "#F59E0B",
        "tps": "31.8 t/s",
        "ttft": "4.62s",
        "latency": "21.02s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "terra分组": {
        "short_name": "terra",
        "color": "#A78BFA",
        "tps": "44.9 t/s",
        "ttft": "4.69s",
        "latency": "16.36s",
        "success_rate": 100.0,
        "bar_count": 6,
    },
    "混池优惠": {
        "short_name": "混池优惠",
        "color": "#EAB308",
        "tps": "29.5 t/s",
        "ttft": "9.82s",
        "latency": "26.56s",
        "success_rate": 90.1,
        "bar_count": 6,
    },
    "限制宽松gpt": {
        "short_name": "宽松gpt",
        "color": "#38BDF8",
        "tps": "32.5 t/s",
        "ttft": "4.02s",
        "latency": "16.35s",
        "success_rate": 100.0,
        "bar_count": 6,
    },
    "claude-ultra": {
        "short_name": "ultra",
        "color": "#EC4899",
        "tps": "38.2 t/s",
        "ttft": "3.10s",
        "latency": "14.20s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "官方max": {
        "short_name": "官方max",
        "color": "#10B981",
        "tps": "52.0 t/s",
        "ttft": "2.40s",
        "latency": "11.50s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "aws-cc": {
        "short_name": "aws-cc",
        "color": "#38BDF8",
        "tps": "41.5 t/s",
        "ttft": "3.80s",
        "latency": "15.60s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "ds-v4没有4.1，4.1有专门分组": {
        "short_name": "4.1专门",
        "color": "#10B981",
        "tps": "68.4 t/s",
        "ttft": "1.25s",
        "latency": "8.40s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "ds-v4.1可用": {
        "short_name": "4.1可用",
        "color": "#10B981",
        "tps": "68.4 t/s",
        "ttft": "1.25s",
        "latency": "8.40s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "ds-v4.1": {
        "short_name": "ds-v4.1",
        "color": "#38BDF8",
        "tps": "62.1 t/s",
        "ttft": "1.45s",
        "latency": "9.10s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
    "cc1": {
        "short_name": "cc1",
        "color": "#38BDF8",
        "tps": "32.0 t/s",
        "ttft": "5.00s",
        "latency": "18.00s",
        "success_rate": 100.0,
        "bar_count": 16,
    },
}


class SquareAPIClient:
    """Client for public Square groups, pricing, and model performance."""

    GROUPS_URL = "https://api.sqface.sbs/api/user/groups"
    PRICING_URL = "https://api.sqface.sbs/api/pricing"
    PERF_URL = "https://api.sqface.sbs/api/perf-metrics"

    def __init__(self, api_key: Optional[str] = None, config=None):
        self.config = config
        self._account_lock = RLock()
        self._account_revision = 0
        self.cached_data: Optional[Dict[str, Any]] = None
        self.last_fetch_time: float = 0
        self.perf_cache: Dict[Tuple[str, int], Tuple[float, Dict[str, Any]]] = {}
        self._public_cache: Dict[str, Tuple[float, Any]] = {}
        self._perf_errors = {}
        self.session = PreferredSiteSession("square")
        self.session.trust_env = False
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8, max_retries=1)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})

    def _request_public_data(self, url, expected_type, timeout, *, params=None, session=None):
        """Read a public response and release it before parsing continues."""
        response = (session or self.session).get(url, params=params, timeout=timeout)
        try:
            response.encoding = "utf-8"
            if response.status_code != 200:
                raise ValueError("Square public request failed")
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("success") is False:
                raise ValueError("Square public response failed")
            data = payload.get("data")
            if not isinstance(data, expected_type):
                raise ValueError("Invalid Square public data")
            return data
        finally:
            response.close()

    def _read_model_perf(self, model_name, hours, timeout, *, session=None):
        data = self._request_public_data(
            self.PERF_URL, dict, timeout, params={"model": model_name, "hours": hours}, session=session,
        )
        groups = data.get("groups")
        if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
            raise ValueError("Invalid Square performance groups")
        fetched_at = time.time()
        parsed = {}
        for group in groups:
            name = group.get("group")
            if not isinstance(name, str) or not name:
                continue
            tps = _metric_number(group.get("avg_tps"))
            ttft = _metric_number(group.get("avg_ttft_ms"))
            latency = _metric_number(group.get("avg_latency_ms"))
            success_rate = _metric_number(group.get("success_rate"), maximum=100)
            series = []
            raw_series = group.get("series")
            for point in raw_series if isinstance(raw_series, list) else []:
                if isinstance(point, dict):
                    rate = _metric_number(point.get("success_rate"), maximum=100)
                    if rate is not None:
                        series.append({**point, "success_rate": rate})
            parsed[name] = {
                "tps": format_tps(tps),
                "ttft": format_duration(ttft),
                "latency": format_duration(latency),
                "success_rate": round(success_rate, 1) if success_rate is not None else None,
                "has_success_rate": success_rate is not None,
                "series": series,
                "bar_count": len(series),
                "avg_tps": tps,
                "avg_ttft_ms": ttft,
                "avg_latency_ms": latency,
                "perf_available": any(value is not None for value in (tps, ttft, latency, success_rate)) or bool(series),
                "perf_model": model_name,
                "perf_hours": hours,
                "perf_source": self.PERF_URL,
                "perf_fetched_at": fetched_at,
                "perf_cached": False,
                "perf_stale": False,
                "perf_error": "",
            }
        return parsed

    def fetch_model_perf(self, model_name: str, hours: int = 24, timeout: int = 5,
                         *, expected_revision: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
        """Return metrics for this exact model and time window, retaining cache age on failure."""
        now = time.time()
        cache_key = (model_name, hours)
        with self._account_lock:
            revision = self._account_revision
            if expected_revision is not None and revision != expected_revision:
                return {}
            cached = self.perf_cache.get(cache_key)
            if cached and 0 <= now - cached[0] < 60:
                self._perf_errors.pop(cache_key, None)
                return {name: {**metrics, "perf_cached": True} for name, metrics in cached[1].items()}

        try:
            parsed = self._read_model_perf(model_name, hours, timeout)
        except (requests.RequestException, ValueError, TypeError):
            fallback = PreferredSiteSession("square")
            try:
                parsed = self._read_model_perf(model_name, hours, timeout, session=fallback)
            except (requests.RequestException, ValueError, TypeError):
                with self._account_lock:
                    cached = self.perf_cache.get(cache_key) if revision == self._account_revision else None
                    if revision == self._account_revision:
                        self._perf_errors[cache_key] = "Square 性能更新失败"
                return {
                    name: {**metrics, "perf_cached": True, "perf_stale": True,
                           "perf_error": "Square 性能更新失败，保留上次样本"}
                    for name, metrics in (cached[1] if cached else {}).items()
                }
            finally:
                fallback.close()

        fetched_at = time.time()
        with self._account_lock:
            if revision == self._account_revision:
                self.perf_cache[cache_key] = (fetched_at, parsed)
                self._perf_errors.pop(cache_key, None)
        return parsed

    def ratio_scope(self):
        # Stable identity across the primary and fallback public mirrors.
        return account_scope("https://api.sqface.sbs/api/user/groups", "public")

    def get_selected_groups(self) -> List[str]:
        """Get list of user-selected group names."""
        if self.config:
            sel = self.config.get("square_selected_groups")
            if isinstance(sel, list):
                return sel
        return list(DEFAULT_SELECTED_GROUPS)

    def set_selected_groups(self, groups: List[str]):
        """Save user-selected group names."""
        if self.config:
            self.config.set("square_selected_groups", groups)

    def get_selected_models(self) -> List[str]:
        """Get list of user-selected model names."""
        if self.config:
            sel = self.config.get("square_selected_models")
            if isinstance(sel, list):
                return sel
        return list(DEFAULT_SELECTED_MODELS)

    def set_selected_models(self, models: List[str]):
        """Save user-selected model names."""
        if self.config:
            self.config.set("square_selected_models", models)

    def get_group_models_mapping(self) -> Dict[str, str]:
        """Get mapping of group_name -> focused_model_name."""
        if self.config:
            m = self.config.get("square_group_models")
            if m and isinstance(m, dict):
                return m
        return dict(DEFAULT_GROUP_MODELS)

    def set_group_models_mapping(self, mapping: Dict[str, str]):
        """Save group_name -> focused_model_name mapping."""
        if self.config:
            self.config.set("square_group_models", mapping)

    def fetch_data(self, force: bool = False, timeout: int = 5) -> Dict[str, Any]:
        """Fetch public data without borrowing metrics across models or concealing failed sources."""
        now = time.time()
        with self._account_lock:
            revision = self._account_revision
            cached_data = self.cached_data
            last_fetch_time = self.last_fetch_time
            public_cache = dict(self._public_cache)
        perf_expired = any(
            row.get("perf_available") and not 0 <= now - (row.get("perf_fetched_at") or 0) < 60
            for row in (cached_data or {}).get("monitored_rows", [])
        )
        if not force and cached_data and 0 <= now - last_fetch_time < 30 and not perf_expired:
            return dict(cached_data)

        sources = {}
        public_data = {}
        fresh_public = {}
        errors = []
        for name, url, expected_type, label in (
            ("groups", self.GROUPS_URL, dict, "分组"),
            ("pricing", self.PRICING_URL, list, "定价"),
        ):
            try:
                payload = self._request_public_data(url, expected_type, timeout)
                if name == "groups":
                    valid = all(isinstance(key, str) and key and isinstance(value, dict)
                                for key, value in payload.items())
                else:
                    valid = all(isinstance(model, dict) and isinstance(model.get("model_name"), str)
                                and model["model_name"]
                                and (model.get("enable_groups") is None or (
                                    isinstance(model["enable_groups"], list)
                                    and all(isinstance(group, str) and group for group in model["enable_groups"])
                                )) for model in payload)
                if not valid:
                    raise ValueError("Invalid Square catalog")
                fetched_at = time.time()
                public_data[name] = payload
                fresh_public[name] = (fetched_at, payload)
                sources[name] = {"source": url, "success": True, "fetched_at": fetched_at,
                                 "stale": False, "error": ""}
            except (requests.RequestException, ValueError, TypeError):
                previous = public_cache.get(name)
                public_data[name] = previous[1] if previous else expected_type()
                message = f"Square {label}更新失败"
                errors.append(message)
                sources[name] = {"source": url, "success": False,
                                 "fetched_at": previous[0] if previous else None,
                                 "stale": previous is not None, "error": message}

        raw_groups = public_data["groups"]
        raw_models = public_data["pricing"]
        models_by_name = {model["model_name"]: model for model in raw_models}
        selected_groups = self.get_selected_groups()
        selected_models = self.get_selected_models()
        group_models_mapping = self.get_group_models_mapping()
        targets_by_group = {}
        needed_models = set()
        for name in selected_groups:
            if name not in raw_groups:
                errors.append(f"Square 关注分组暂无数据：{name}")
                continue
            targets = selected_models or [
                group_models_mapping.get(name) or DEFAULT_GROUP_MODELS.get(name, "gpt-6-astra")
            ]
            targets_by_group[name] = targets
            for model_name in targets:
                model = models_by_name.get(model_name)
                if model and name in (model.get("enable_groups") or []):
                    needed_models.add(model_name)

        model_perf_map = {}
        if needed_models:
            with ThreadPoolExecutor(max_workers=min(len(needed_models), 6)) as executor:
                futures = {executor.submit(self.fetch_model_perf, model, timeout=timeout,
                                           expected_revision=revision): model
                           for model in needed_models}
                for future in as_completed(futures):
                    model = futures[future]
                    try:
                        model_perf_map[model] = future.result()
                    except Exception:
                        model_perf_map[model] = {}
                        errors.append(f"Square {model}：性能更新失败")

        with self._account_lock:
            perf_errors = {model: self._perf_errors.get((model, 24), "") for model in needed_models}
        errors.extend(f"Square {model}：{error}" for model, error in perf_errors.items() if error)

        def group_bench(name, model_name):
            metrics = model_perf_map.get(model_name, {}).get(name)
            if metrics:
                return dict(metrics)
            return {
                "tps": "—", "ttft": "—", "latency": "—", "success_rate": None,
                "has_success_rate": False, "series": [], "bar_count": 0,
                "perf_available": False, "perf_model": model_name, "perf_hours": 24,
                "perf_source": self.PERF_URL, "perf_fetched_at": None,
                "perf_cached": False, "perf_stale": False,
                "perf_error": perf_errors.get(model_name) or "该模型暂无当前分组性能样本",
                "perf_failed": bool(perf_errors.get(model_name)),
            }

        all_groups = []
        for name, info in raw_groups.items():
            verified = valid_ratio(info.get("ratio"))
            ratio = float(verified) if verified is not None else None
            style = PERFORMANCE_BENCHMARKS.get(name, {})
            target_model = (targets_by_group.get(name) or [
                group_models_mapping.get(name) or DEFAULT_GROUP_MODELS.get(name, "gpt-6-astra")
            ])[0]
            color = style.get("color") or (
                "#94A3B8" if ratio is None else
                "#10B981" if ratio < 0.2 else "#38BDF8" if ratio < 0.4 else "#F59E0B"
            )
            all_groups.append({
                "name": name, "short_name": style.get("short_name", name[:6]), "color": color,
                "ratio": ratio, "ratio_str": f"{ratio:.2f}x" if ratio is not None else "—",
                "desc": info.get("desc", ""), **group_bench(name, target_model),
            })
        all_groups.sort(key=lambda group: (group["ratio"] is None, group["ratio"] or 0))
        groups_by_name = {group["name"]: group for group in all_groups}
        all_models = sorted(({
            "name": name, "display_name": MODEL_DISPLAY_NAMES.get(name, name),
            "enable_groups": model.get("enable_groups") or [],
            "model_ratio": _metric_number(model.get("model_ratio")),
        } for name, model in models_by_name.items()), key=lambda model: model["name"])

        monitored_rows = []
        for name in selected_groups:
            group = groups_by_name.get(name)
            if group is None:
                continue
            ratio = group["ratio"]
            row_models = []
            for model_name in targets_by_group[name]:
                raw_model = models_by_name.get(model_name)
                available = bool(raw_model and name in (raw_model.get("enable_groups") or []))
                if not available:
                    continue
                model_ratio = _metric_number(raw_model.get("model_ratio"))
                effective_ratio = _metric_number(ratio * model_ratio) if ratio is not None and model_ratio is not None else None
                output_price, output_tip = parse_output_price(raw_model, ratio)
                display_name = MODEL_DISPLAY_NAMES.get(model_name, model_name)
                if ratio is None or model_ratio is None:
                    model_error = "分组或模型倍率未知"
                else:
                    model_error = ""
                if model_error:
                    errors.append(f"Square {name} / {model_name}：{model_error}")
                row_models.append({
                    "name": model_name, "display_name": display_name,
                    "model_available": available, "model_error": model_error,
                    "model_ratio": model_ratio, "effective_ratio": effective_ratio,
                    "output_price": output_price, "output_price_tip": output_tip,
                    "breakdown": (
                        f"{display_name} (官网倍率 {model_ratio:g}x × 分组 {ratio:g}x = 综合 {effective_ratio:.3f}x)"
                        if effective_ratio is not None else f"{display_name}（倍率未知）"
                    ),
                })
            for model in row_models:
                bench = group_bench(name, model["name"])
                if bench.get("perf_stale"):
                    errors.append(f"Square {name} / {model['name']}：{bench.get('perf_error') or '性能数据不可用'}")
                monitored_rows.append({
                    **group, **bench, "group_name": name,
                    "focus_model": model["name"], "focus_model_display": model["display_name"],
                    "model_available": model["model_available"], "model_error": model["model_error"],
                    "effective_ratio": model["effective_ratio"],
                    "effective_ratio_str": f"{model['effective_ratio']:.2f}x" if model["effective_ratio"] is not None else "—",
                    "output_price": model["output_price"], "output_price_tip": model["output_price_tip"],
                    "price_source": self.PRICING_URL,
                    "price_fetched_at": sources["pricing"]["fetched_at"],
                    "price_stale": sources["pricing"]["stale"] or sources["groups"]["stale"],
                    "breakdown": model["breakdown"], "models": row_models,
                    "models_str": ", ".join(item["display_name"] for item in row_models),
                })

        errors = list(dict.fromkeys(errors))
        success = not errors
        fetched_at = time.time()
        result = {
            "success": success,
            "partial": bool(errors and (all_groups or all_models)),
            "stale": any(source["stale"] for source in sources.values())
                     or any(row.get("perf_stale") for row in monitored_rows),
            "error": " · ".join(errors),
            "sources": sources,
            "updated_at": time.strftime("%H:%M:%S", time.localtime(fetched_at)) if success
                          else (cached_data or {}).get("updated_at", ""),
            "fetched_at": fetched_at,
            "monitored_rows": monitored_rows,
            "all_groups": all_groups,
            "all_models": all_models,
            "selected_groups": selected_groups,
            "selected_models": selected_models,
            "group_models_mapping": group_models_mapping,
        }
        with self._account_lock:
            if revision == self._account_revision:
                self._public_cache.update(fresh_public)
                self.cached_data = result
                self.last_fetch_time = fetched_at
                if sources["groups"]["success"]:
                    result = {**result, "ratio_observations": observed_ratios(raw_groups),
                              "ratio_scope": self.ratio_scope(),
                              "ratio_observed_at": sources["groups"]["fetched_at"]}
            return result

