"""Bounded, atomic last-good public market snapshots; never stores auth state."""

from copy import deepcopy
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import threading
from urllib.parse import urlsplit, urlunsplit

from core.site_endpoints import SITE_HOSTS


RANGES = ("1h", "6h", "24h", "7d")
SCHEMA_VERSION = 1
MAX_SNAPSHOTS = 32
MAX_FILE_BYTES = 8 * 1024 * 1024

# Only the client's public projection is persisted. In particular, do not dump
# its __dict__, config, session, auth responses, or arbitrary upstream objects.
PROVIDER_FIELDS = frozenset("""
code reference_model group_id popularity stars rate_multiplier multiplier_str
effective_multiplier effective_multiplier_str effective_multiplier_ready
effective_multiplier_reason effective_multiplier_multi_str effective_input_price
effective_input_price_str cache_hit_rate cache_hit_val cache_hit_multi_str
reference_cache_hit_rate reference_cache_val has_cache_rate ttft_str ttft_ms
tps_str tps_by_range tps_multi_str average_duration_ms_by_range
average_duration_multi_str average_sample_percent_by_range success_rate
success_rate_str success_rate_multi_str has_success_rate available
availability_status availability_source visible_in_hall error_category is_online
has_image image_url image_verification_status image_verification_label
image_verification_color image_verification_dot image_verification_tip featured
published_models
image_verified_at detections_enabled detection_status detection_label
detection_color detection_dot detection_tip detection_model detection_raw_status
candy_status candy_label candy_color candy_dot candy_tip candy_answer
has_codex_review review_dot review_color review_tip models public_detail
is_excluded metrics_pending cache_hit_rate_by_range success_rate_by_range
group_probe_success_rate_6h success_rate_6h_uses_group_probe rate_multiplier_by_range
effective_multiplier_by_range effective_input_price_by_range sample_count_by_range
ttft_ms_by_range report_ratio_by_range metric_semantics
report_warning_ratio report_warning_window report_warning_threshold
""".split())
RESULT_FIELDS = frozenset("""
reference_model market_platform available_reference_models auto_mode featured_codes candidate_pool
excluded_codes missing_ranges pending_metric_codes unknown_availability_codes
availability_warning filter_summary warning updated_at fetched_at
""".split())
PROVIDER_LISTS = ("all_providers", "monitored_providers", "top_groups", "candidate_providers")


def service_identity(url):
    """Known mirrors share one service; custom hosts/ports/paths stay separate."""
    parts = urlsplit(str(url))
    host = (parts.hostname or "").lower()
    if host in SITE_HOSTS["aihub"] and parts.port in (None, 443):
        return "aihub"
    return urlunsplit((parts.scheme.lower(), host + (f":{parts.port}" if parts.port else ""),
                       parts.path.rstrip("/"), "", ""))


def scope_key(service, account):
    # Neither filenames nor envelopes disclose the account or credentials.
    raw = json.dumps([service, account], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _public_value(value, depth=0):
    if depth > 8:
        raise ValueError("snapshot nesting limit")
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [_public_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        # Range maps and metadata have fixed public keys; unknown nested data
        # is never copied, even when injected into an otherwise public field.
        return {key: _public_value(item, depth + 1) for key, item in value.items()
                if key in RANGES or key in {
                    "total", "online", "missing_metrics", "matched", "ttft_ms_by_range",
                    "average_duration_ms_by_range", "effective_input_price_by_range",
                    "report_ratio_by_range", "source", "unit", "currency", "note"}}
    raise ValueError("unsupported snapshot value")


def public_snapshot(result):
    """Copy allowlisted market data; drop session/account/credential additions."""
    snapshot = {key: _public_value(value) for key, value in result.items() if key in RESULT_FIELDS}
    for name in PROVIDER_LISTS:
        snapshot[name] = []
        for row in result.get(name, []):
            if not isinstance(row, dict) or not isinstance(row.get("code"), str):
                raise ValueError("invalid provider row")
            public = {key: _public_value(value) for key, value in row.items() if key in PROVIDER_FIELDS}
            if public.get("image_url"):
                parts = urlsplit(public["image_url"])
                # Signed URLs, userinfo, and URL credentials are not exported.
                public["image_url"] = (urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
                                       if not parts.username and parts.scheme in ("http", "https") else "")
            snapshot[name].append(public)
    provenance = result.get("provenance") or {}
    snapshot["provenance"] = {key: _public_value(provenance[key])
                              for key in ("reference_model", "selection", "ranges") if key in provenance}
    snapshot.update(success=True, stale=False)
    return snapshot


def _validate(snapshot):
    if not isinstance(snapshot, dict) or snapshot.get("success") is not True or snapshot.get("stale"):
        raise ValueError("snapshot is not last-good")
    if snapshot.get("missing_ranges") or snapshot.get("provenance", {}).get("ranges") != list(RANGES):
        raise ValueError("incomplete snapshot ranges")
    stamp = snapshot.get("fetched_at")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or stamp <= 0:
        raise ValueError("invalid sampling time")
    model = snapshot.get("reference_model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("invalid reference model")
    if snapshot.get("provenance", {}).get("reference_model") != model:
        raise ValueError("snapshot model mismatch")
    for name in PROVIDER_LISTS:
        rows = snapshot.get(name)
        if not isinstance(rows, list) or any(not isinstance(row, dict)
                or not isinstance(row.get("code"), str) or not row["code"].strip()
                or row.get("reference_model") != model for row in rows):
            raise ValueError("invalid provider structure")


class AIHubSnapshotCache:
    """One bounded collection per opaque service/account scope."""

    def __init__(self, directory, max_bytes=MAX_FILE_BYTES):
        self.directory = Path(directory)
        self.max_bytes = max_bytes
        self.last_error = ""
        self._lock = threading.RLock()

    def path_for(self, scope):
        if not isinstance(scope, str) or len(scope) != 64 or any(c not in "0123456789abcdef" for c in scope):
            raise ValueError("invalid snapshot scope")
        return self.directory / (scope + ".json")

    def _read(self, scope):
        path = self.path_for(scope)
        try:
            with path.open("rb") as stream:
                raw = stream.read(self.max_bytes + 1)
        except FileNotFoundError:
            return []
        if len(raw) > self.max_bytes:
            raise ValueError("snapshot size limit")
        envelope = json.loads(raw)
        if not isinstance(envelope, dict) or envelope.get("schema_version") != SCHEMA_VERSION or envelope.get("scope") != scope:
            raise ValueError("snapshot schema or scope mismatch")
        snapshots = envelope.get("snapshots")
        if not isinstance(snapshots, list) or len(snapshots) > MAX_SNAPSHOTS:
            raise ValueError("invalid snapshot collection")
        models = set()
        for snapshot in snapshots:
            _validate(snapshot)
            model = snapshot.get("reference_model")
            if model in models:
                raise ValueError("duplicate snapshot model")
            models.add(model)
        # Reapply the allowlist when loading a locally modified file as well.
        return [public_snapshot(snapshot) for snapshot in snapshots]

    def list(self, scope):
        with self._lock:
            try:
                snapshots = self._read(scope)
                self.last_error = ""
                return deepcopy(snapshots)
            except (OSError, ValueError, TypeError, AttributeError, RecursionError) as error:
                self.last_error = f"本地行情快照读取失败 ({type(error).__name__})"
                return []

    def get(self, scope, model):
        return next((snapshot for snapshot in self.list(scope)
                     if snapshot.get("reference_model") == model), None)

    def save(self, scope, result):
        with self._lock:
            temporary = None
            try:
                _validate(result)
                snapshot = public_snapshot(result)
                # Bad/unknown envelopes are observable; a fresh complete
                # response can still repair them without blocking refresh.
                previous = self.list(scope)
                read_warning = self.last_error
                snapshots = [item for item in previous
                             if item.get("reference_model") != snapshot.get("reference_model")]
                snapshots.append(snapshot)
                snapshots.sort(key=lambda item: item["fetched_at"], reverse=True)
                snapshots = snapshots[:MAX_SNAPSHOTS]
                raw = json.dumps({"schema_version": SCHEMA_VERSION, "scope": scope,
                                  "snapshots": snapshots}, ensure_ascii=False,
                                 allow_nan=False, separators=(",", ":")).encode("utf-8")
                if len(raw) > self.max_bytes:
                    raise ValueError("snapshot size limit")
                self.directory.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=self.directory, suffix=".tmp", delete=False) as stream:
                    temporary = stream.name
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path_for(scope))
                self.last_error = read_warning
                return True
            except (OSError, ValueError, TypeError, AttributeError, RecursionError) as error:
                self.last_error = f"本地行情快照保存失败 ({type(error).__name__})"
                return False
            finally:
                if temporary and os.path.exists(temporary):
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
