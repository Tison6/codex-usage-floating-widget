"""Export a credential-free, self-contained ranking experiment from local data."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import tempfile
import time

RANGES = ("1h", "6h", "24h", "7d")
ROOT = Path(__file__).resolve().parents[1]


def _number(value, *, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or (maximum is not None and value > maximum):
        return None
    return value


def _window_values(row, field, legacy_field=None, maximum=None):
    values = row.get(field)
    if isinstance(values, dict):
        return {key: _number(values.get(key), maximum=maximum) for key in RANGES}
    # Compatibility with cached snapshots predating the numeric range fields.
    # Display strings lose precision; mark their provenance in the export.
    parts = str(row.get(legacy_field) or "").replace("%", "").replace("x", "").split("/")
    result = {}
    for index, key in enumerate(RANGES):
        try:
            value = float(parts[index])
        except (IndexError, ValueError, TypeError):
            value = None
        result[key] = _number(value, maximum=maximum)
    return result


def project_snapshot(snapshot):
    """Whitelist metrics only: never copy auth, identities, URLs or raw responses."""
    if not isinstance(snapshot, dict):
        raise ValueError("行情快照格式无效")
    model = snapshot.get("reference_model")
    if model is not None and not isinstance(model, str):
        raise ValueError("参考模型格式无效")
    rows = []
    providers = snapshot.get("all_providers") or []
    if not isinstance(providers, list) or len(providers) > 5000:
        raise ValueError("行情分组数量无效")
    for row in providers:
        if not isinstance(row, dict) or not isinstance(row.get("code"), str):
            continue
        cache = _window_values(row, "cache_hit_rate_by_range", "cache_hit_multi_str", 100)
        success = _window_values(row, "success_rate_by_range", "success_rate_multi_str", 100)
        cost = _window_values(row, "effective_multiplier_by_range", "effective_multiplier_multi_str")
        price = _window_values(row, "effective_input_price_by_range")
        # A legacy 1h price is never repeated into the other three windows.
        if not isinstance(row.get("effective_input_price_by_range"), dict):
            price["1h"] = _number(row.get("effective_input_price"))
        tps = _window_values(row, "tps_by_range")
        latency = _window_values(row, "average_duration_ms_by_range")
        samples = _window_values(row, "sample_count_by_range")
        ratio = _window_values(row, "report_ratio_by_range")
        windows = {key: {
            "cost": cost[key], "price": price[key], "cache": cache[key],
            "success": success[key], "tps": tps[key],
            "latency": latency[key] / 1000 if latency[key] is not None else None,
            "samples": samples[key], "report_ratio": ratio[key],
        } for key in RANGES}
        status = row.get("availability_status")
        available = True if status == "healthy" else False if status == "failed" else None
        if status is None and isinstance(row.get("is_online"), bool):
            available = row["is_online"]
        rows.append({"id": row["code"][:200], "name": row["code"][:200],
                     "nominal": _number(row.get("rate_multiplier")),
                     "available": available, "excluded": bool(row.get("is_excluded")),
                     "windows": windows})
    return {"id": model or "", "label": model or "聚合（未指定模型）",
            "fetched_at": _number(snapshot.get("fetched_at")),
            "stale": bool(snapshot.get("stale") or not snapshot.get("success")),
            "source": "本地行情快照", "price_unit": "上游币种/百万输入 Token",
            "latency_label": "TTFT 首字延迟（秒）", "rows": rows}


def build_payload(snapshots, legacy=None):
    models = [project_snapshot(snapshot) for snapshot in snapshots[:32]]
    return {"version": 1, "exported_at": time.time(), "models": models,
            "legacy": legacy or {"version": 1, "snapshots": []}}


def export_page(snapshots, destination, *, legacy_path=None, asset_dir=None):
    assets = Path(asset_dir or ROOT / "assets")
    legacy = None
    if legacy_path:
        source = Path(legacy_path)
        if source.is_file() and source.stat().st_size < 2_000_000:
            legacy = json.loads(source.read_text(encoding="utf-8"))
    payload = build_payload(snapshots, legacy)
    # Prevent closing the inert JSON script element, including malicious codes.
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c").replace(
        ">", "\\u003e").replace("&", "\\u0026").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    template = (assets / "ranking-lab.html").read_text(encoding="utf-8")
    script = (assets / "ranking-lab.js").read_text(encoding="utf-8")
    if "</script" in script.lower():
        raise ValueError("研究页脚本包含不安全的结束标记")
    html = template.replace("__RANKING_SCRIPT__", script).replace("__RANKING_DATA__", encoded)
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         prefix=".ranking-", suffix=".tmp", delete=False) as stream:
            temp_path = stream.name
            stream.write(html)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, target)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
    return target


def export_client_page(client):
    """Called by a background worker; all reads are strictly local."""
    scope = client.snapshot_scope_id()
    snapshots = client.list_local_snapshots()
    if client.snapshot_scope_id() != scope:
        raise ValueError("数据身份已变化，请重新打开研究页")
    # Only an opaque account/service digest is used in the output path.
    if not isinstance(scope, str) or not scope or any(c not in "0123456789abcdef" for c in scope):
        raise ValueError("本地数据身份无效")
    destination = Path(client.cache_dir).parent / "research_pages" / scope / "ranking-lab.html"
    return export_page(snapshots, destination, legacy_path=ROOT.parent / "ranking-lab" / "snapshots.json")
