"""AIHub account routing and demand-driven quality checks.

Account secrets stay in Credential Manager. CC Switch is read-only. All network
work is performed by the UI controller's background worker.
"""

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
import base64
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import re
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlparse

from core.site_endpoints import PreferredSiteSession
import requests

from core.aihub_client import DEFAULT_FEATURED_PROVIDERS, corrected_input_price, corrected_multiplier, site_input_price
from core.aihub_fingerprint import SAMPLE_COUNT, fingerprint_match, run_fingerprint
from core.aihub_quality import (
    EXPECTED, HISTORY_TASK_NAMES, LEGACY_EXPECTED, TASKS, PROMPT_VERSION, IMAGE_OUTPUT_LIMIT,
    benchmark_image, parse_drawing, png_size,
)
from core.iq_python_runner import RenderError
from core.aihub_visual_review import (
    INITIAL_SCORE_THRESHOLD, MAP_SCORE_THRESHOLD, REVIEW_VERSION, SCORE_POLICY_VERSION, aggregate_results,
    apply_review_verdict, parse_review, review_input, score_assessment, score_threshold,
)
from core.iq_history_review import initialize_reviews, reviewed_record, review_spent
from core.credential_store import read_password
from core.iq_assets import initialize_assets, load_answer, remove_unused_assets, store_answer
from core.aihub_usage import cc_switch_health, failure_streak, usage_events


LOG = logging.getLogger("widget." + __name__)
COVERAGE_HOURS = 6


DEFAULTS = {
    "mode": "disabled", "enabled": False, "auto_switch": False, "quality_enabled": False,
    "base_url": "https://aihub.dog", "key_id": "", "key_name": "",
    "main_key_id": "", "main_key_name": "",
    "cc_provider_id": "", "cc_app_type": "codex", "model": "", "fingerprint_model": "",
    "effort": "low", "protocol": "responses", "cooldown_minutes": 10,
    "high_frequency_count": 20, "low_interval_minutes": 30,
    "normal_interval_minutes": 10, "high_interval_minutes": 5, "high_probe_model": "",
    "daily_test_limit": 48, "daily_budget_usd": 1.0,
    "test_reserve_usd": 0.05, "min_improvement_percent": 15,
    "quality_ttl_minutes": 60, "patrol_result_ttl_minutes": 30,
    "map_score_threshold": MAP_SCORE_THRESHOLD, "score_threshold": INITIAL_SCORE_THRESHOLD,
    "switch_strategy": "ranked", "reference_model": "gpt-6.3-astra",
    "rollback_enabled": True, "rollback_failures": 3, "rollback_window_minutes": 10,
    "rollback_error_types": ["network", "server"], "unstable_minutes": 30,
}
from core.aihub_schedule import SCHEDULE_DEFAULTS

DEFAULTS.update(SCHEDULE_DEFAULTS)
STRATEGY_VERSION = "ranked-reviewed-v5"
FINGERPRINT_PLAN = {"fingerprint_only": True}
MAIN_IQ_ATTEMPTS = 3
CANDIDATE_IQ_ATTEMPTS = 2


class AutomationError(Exception):
    pass


class ProbeError(AutomationError):
    def __init__(self, message, rejected=False, code=""):
        super().__init__(message)
        self.rejected = rejected
        self.code = code


def estimate_accounted(reserved, answer):
    """Keep uncertain network outcomes reserved, release explicit rejections."""
    try:
        results = json.loads(answer)
    except (ValueError, TypeError):
        return reserved
    if not isinstance(results, dict) or not results or any(
            not isinstance(result, dict) for result in results.values()):
        return reserved
    fingerprint = results.pop("_fingerprint", None)
    if fingerprint and set(results) == {"_review"} and results["_review"].get("billing") == "rejected":
        # Fingerprint-only runs have no review request in the reservation.
        results.pop("_review")
    if fingerprint and not fingerprint.get("reused"):
        charges = fingerprint.get("billings")
        if not isinstance(charges, list) or len(charges) < SAMPLE_COUNT:
            return reserved
        for index, charge in enumerate(charges[:SAMPLE_COUNT]):
            results[f"_sample_{index}"] = {"billing": charge}
        for index, charge in enumerate(fingerprint.get("extra_billings") or (), SAMPLE_COUNT):
            results[f"_sample_{index}"] = {"billing": charge}
    for index, result in enumerate(tuple(results.values())):
        if result.get("correction_billing"):
            results[f"_correction_{index}"] = {"billing": result["correction_billing"]}
        for retry_index, charge in enumerate(result.get("extra_billings") or ()):
            results[f"_extra_{index}_{retry_index}"] = {"billing": charge}
    rejected = sum(bool(result.get("billing") == "rejected" or (
        "billing" not in result and re.search(r"HTTP (400|401|403|404|422|429)\b", result.get("error", ""))))
        for result in results.values())
    return round(reserved * (len(results) - rejected) / len(results), 9)



def options(config):
    stored = config.get("aihub_automation") or {}
    settings = {**DEFAULTS, **stored}
    for name, default in SCHEDULE_DEFAULTS.items():
        try:
            settings[name] = max(1, min(1440, int(settings[name])))
        except (TypeError, ValueError, OverflowError):
            settings[name] = default
    if not settings.get("reference_model") and not stored.get("reference_model_explicit"):
        settings["reference_model"] = DEFAULTS["reference_model"]
    settings["score_threshold"] = score_threshold(settings["score_threshold"])
    settings["map_score_threshold"] = score_threshold(settings["map_score_threshold"])
    for name, default, maximum in (("patrol_result_ttl_minutes", 30, 1440), ("rollback_failures", 3, 100),
                                   ("rollback_window_minutes", 10, 1440), ("unstable_minutes", 30, 10080)):
        try:
            settings[name] = max(1, min(maximum, int(settings[name])))
        except (ValueError, TypeError, OverflowError):
            settings[name] = default
    kinds = settings.get("rollback_error_types")
    settings["rollback_error_types"] = [kind for kind in ("network", "server", "rate_limit", "rejected")
                                         if isinstance(kinds, (list, tuple)) and kind in kinds]
    mode = stored.get("mode")
    if mode in ("disabled", "patrol", "observe", "automatic"):
        if not (settings["enabled"] and settings["quality_enabled"]):
            mode = "disabled"
    elif stored:
        scans_were_enabled = settings["enabled"] and settings["quality_enabled"]
        if not scans_were_enabled:
            mode = "disabled"
        elif mode == "automatic":
            mode = "automatic"
        elif mode == "observe":
            mode = "observe"
        elif mode == "off":
            # Legacy "off" disabled switching but kept candidate polling enabled.
            mode = "patrol"
        else:
            mode = "automatic" if settings["auto_switch"] else "patrol"
    else:
        mode = "disabled"
    settings.update(mode=mode, enabled=mode != "disabled",
                    auto_switch=mode == "automatic", quality_enabled=mode != "disabled")
    pool = config.get("aihub_candidate_pool", settings.get("candidate_pool", "featured"))
    featured = config.get("aihub_featured_providers", settings.get("featured_providers", DEFAULT_FEATURED_PROVIDERS))
    if not isinstance(featured, (list, tuple, set)):
        featured = DEFAULT_FEATURED_PROVIDERS
    valid_pools = {"displayed", "featured", "top10_featured"}
    settings.update(candidate_pool=pool if pool in valid_pools else "featured",
                    featured_providers=sorted({code.strip() for code in featured
                                               if isinstance(code, str) and code.strip()}))
    return settings


def quality_expected(settings):
    map_threshold = score_threshold(settings.get("map_score_threshold", MAP_SCORE_THRESHOLD))
    # SQLite compares the serialized plan, including the original integer 75.
    if map_threshold == MAP_SCORE_THRESHOLD:
        map_threshold = MAP_SCORE_THRESHOLD
    return {**EXPECTED, "prompt_version": PROMPT_VERSION,
            "score_policy": SCORE_POLICY_VERSION, "review_version": REVIEW_VERSION,
            "map_score_threshold": map_threshold,
            "score_threshold": score_threshold(settings["score_threshold"])}


def detection_interval(settings, calls_10m):
    if calls_10m >= settings["high_frequency_count"]:
        return settings["high_interval_minutes"]
    if calls_10m >= 5:
        return settings["normal_interval_minutes"]
    return settings["low_interval_minutes"]


def configured_key_status(config):
    """Configured settings available before key bindings are read."""
    settings = options(config)
    main_id = settings["main_key_id"] or settings["key_id"]
    return {
        "mode": settings["mode"],
        "candidate_pool": settings["candidate_pool"],
        "score_threshold": settings["score_threshold"],
        "map_score_threshold": settings["map_score_threshold"],
        "shared_key": bool(main_id and settings["key_id"] and str(main_id) == str(settings["key_id"])),
        "main_key_name": (settings["main_key_name"] or str(main_id)) if settings["main_key_id"] else
                         (settings["key_name"] or str(main_id)) if main_id else "未选择",
        "test_key_name": (settings["key_name"] or str(settings["key_id"])) if settings["key_id"] else "未选择",
        "main_group": "待读取" if main_id else "—",
        "test_group": "待读取" if settings["key_id"] else "—",
    }


def valid_base_url(value):
    url = urlparse(value.rstrip("/"))
    if url.scheme != "https" or url.hostname not in ("aihub.dog", "aihub.top"):
        raise AutomationError("请选择 AIHub 的 HTTPS 官方站点")
    if url.username or url.password or url.port or url.path or url.query or url.fragment:
        raise AutomationError("网站地址只填写域名")
    return value.rstrip("/")


def _supported_detection_model(model):
    """Return whether a model is in the supported automatic-detection families."""
    return (isinstance(model, str)
            and (model == "gpt-6.2-sol" or model.startswith("gpt-6.3-")))


def unpack(payload):
    if isinstance(payload, dict) and payload.get("code", 0) not in (0, 200):
        raise AutomationError("AIHub 接口拒绝了请求")
    return payload.get("data", payload) if isinstance(payload, dict) else payload


class AccountAPI:
    def __init__(self, base_url, email, password):
        self.base_url = valid_base_url(base_url)
        self.email = email
        self.password = password
        self.session = PreferredSiteSession("aihub")
        self.token_until = 0

    def close(self):
        self.session.close()

    def login(self):
        if time.time() < self.token_until:
            return
        if not self.email or not self.password:
            raise AutomationError("请先在 AIHub 自动切组设置中登录")
        data = self.request("POST", "/auth/login", login=False,
                            json={"email": self.email, "password": self.password})
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise AutomationError("登录未返回有效凭据")
        self.session.headers["Authorization"] = "Bearer " + token
        self.token_until = time.time() + max(1, float(data.get("expires_in", 3600)) - 120)

    def request(self, method, path, login=True, **kwargs):
        if login:
            self.login()
        response = None
        try:
            response = self.session.request(
                method, self.base_url + "/api/v1" + path,
                headers={"X-User-UI-Request": "1"}, timeout=(5, 15),
                allow_redirects=False, **kwargs)
            if response.status_code == 401:
                self.token_until = 0
                self.session.headers.pop("Authorization", None)
                if login and method.upper() in ("GET", "HEAD"):
                    response.close()
                    response = None
                    self.login()
                    return self.request(method, path, login=False, **kwargs)
                raise AutomationError("AIHub 登录已失效，稍后自动重新登录")
            if response.status_code == 429:
                raise AutomationError("AIHub 请求限流，稍后重试")
            if response.status_code >= 400 or 300 <= response.status_code < 400:
                raise AutomationError(f"AIHub 接口返回 HTTP {response.status_code}")
            return unpack(response.json())
        except (requests.RequestException, ValueError):
            raise AutomationError("AIHub 网络请求失败或返回格式异常") from None
        finally:
            if response is not None:
                response.close()

    def keys(self):
        result = []
        page = 1
        while True:
            data = self.request("GET", f"/keys?page={page}&page_size=100")
            if isinstance(data, list):
                return data
            result.extend(data.get("items") or [])
            pages = int(data.get("pages") or 1)
            if page >= pages:
                return result
            if page >= 100:
                raise AutomationError("密钥列表页数异常")
            page += 1

    def groups(self):
        data = self.request("GET", "/groups/available")
        return data if isinstance(data, list) else data.get("items", [])

    def switch(self, key_id, group_id):
        return self.request("PUT", f"/keys/{int(key_id)}", json={"group_id": int(group_id)})

    def usage_outputs(self, key_id, group_id, model, since, cancelled=lambda: False):
        """Return only attributed output evidence, without retaining account payloads."""
        page = 1
        while True:
            if cancelled():
                raise AutomationError("设置已变化，已停止调用记录核对")
            data = self.request("GET", "/usage", params={
                "page": page, "page_size": 100, "api_key_id": int(key_id)})
            if cancelled():
                raise AutomationError("设置已变化，已停止调用记录核对")
            evidence = self._usage_page_outputs(data, key_id, group_id, model, since)
            if evidence:
                return evidence
            try:
                pages = int(data.get("pages") or 1) if isinstance(data, dict) else 1
            except (ValueError, TypeError, OverflowError):
                raise AutomationError("AIHub 调用记录页数异常") from None
            if pages < 1:
                raise AutomationError("AIHub 调用记录页数异常")
            if page >= pages:
                return []
            # Keep a malformed upstream response from holding the worker indefinitely.
            if page >= 100:
                raise AutomationError("AIHub 调用记录尚未查完，暂不能确认切组后调用")
            page += 1

    def usage_events(self, key_id, group_id, model, since, cancelled=lambda: False):
        """Read complete pages before counting consecutive attributed failures."""
        evidence = []
        expected_pages = None
        page = 1
        while True:
            if cancelled():
                raise AutomationError("设置已变化，已停止调用记录核对")
            data = self.request("GET", "/usage", params={
                "page": page, "page_size": 100, "api_key_id": int(key_id)})
            rows = data.get("items") if isinstance(data, dict) else data
            try:
                pages = int(data.get("pages") or 1) if isinstance(data, dict) else 1
            except (ValueError, TypeError, OverflowError):
                raise AutomationError("AIHub 调用记录页数异常") from None
            if (not isinstance(rows, list) or pages < 1 or pages > 100
                    or (expected_pages is not None and pages != expected_pages)):
                raise AutomationError("AIHub 调用记录尚未完整读取，稍后重新核对")
            if cancelled():
                raise AutomationError("设置已变化，已停止调用记录核对")
            expected_pages = pages
            try:
                evidence.extend(usage_events(rows, key_id, group_id, model, since, time.time()))
            except ValueError:
                raise AutomationError("匹配的调用记录时间无法核对，暂停失败计数") from None
            if page >= pages:
                return evidence
            page += 1

    @staticmethod
    def _usage_page_outputs(data, key_id, group_id, model, since):
        rows = data.get("items") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise AutomationError("AIHub 调用记录格式异常")
        evidence = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if (str(row.get("api_key_id")) != str(key_id)
                    or str(row.get("group_id")) != str(group_id)
                    or row.get("model") != model):
                continue
            if (row.get("success") is False or row.get("is_error") is True or row.get("error")
                    or str(row.get("status", "")).lower() in (
                        "failed", "error", "cancelled", "canceled", "incomplete",
                        "rejected", "timeout", "timed_out", "aborted")):
                continue
            try:
                http_status = int(row.get("status_code") or row.get("http_status") or row.get("status") or 0)
            except (ValueError, TypeError, OverflowError):
                http_status = 0
            if http_status >= 400:
                continue
            try:
                timestamp = datetime.fromisoformat(str(row.get("created_at", "")).replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    continue
                at = timestamp.timestamp()
                has_output = int(row.get("output_tokens") or 0) > 0 or int(row.get("image_count") or 0) > 0
            except (ValueError, TypeError, OverflowError):
                continue
            if since <= at <= time.time() and has_output:
                evidence.append({"at": at})
        return evidence


class CCUsageSource:
    def __init__(self, path=None):
        self.path = Path(path or Path.home() / ".cc-switch" / "cc-switch.db")

    def connect(self):
        if not self.path.is_file():
            raise AutomationError("找不到 CC Switch 调用数据库")
        connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        return connection

    def providers(self):
        with closing(self.connect()) as connection:
            return [dict(row) for row in connection.execute(
                "SELECT id, app_type, name FROM providers "
                "ORDER BY CASE WHEN lower(name) LIKE '%aihub%' OR lower(website_url) LIKE '%aihub%' "
                "THEN 0 ELSE 1 END, app_type,name")]

    def models(self, provider_id, app_type):
        with closing(self.connect()) as connection:
            return [row[0] for row in connection.execute(
                "SELECT model FROM proxy_request_logs WHERE provider_id=? AND app_type=? "
                "AND data_source='proxy' GROUP BY model ORDER BY max(created_at) DESC LIMIT 20",
                (provider_id, app_type)) if row[0]]

    def health(self, provider_id, app_type, since, now):
        with closing(self.connect()) as connection:
            return cc_switch_health(connection, provider_id, app_type, since, now)

    def activity(self, provider_id, app_type, now):
        with closing(self.connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM providers WHERE id=? AND app_type=?",
                (provider_id, app_type)).fetchone()
            if not row:
                raise AutomationError("找不到所选的 CC Switch 调用来源")
            logs = connection.execute(
                "SELECT request_id,created_at,status_code,model FROM proxy_request_logs "
                "WHERE app_type=? AND created_at>=? AND provider_id=? AND data_source='proxy' "
                "ORDER BY created_at DESC LIMIT 10000", (app_type, int(now - 1800), provider_id)).fetchall()
            return {
                "last_call": max((row["created_at"] for row in logs), default=0),
                "count_10m": sum(now - 600 <= row["created_at"] <= now + 60 for row in logs),
                "count_30m": sum(row["created_at"] <= now + 60 for row in logs),
            }


class AutomationStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS state (scope TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tests (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, group_id INTEGER NOT NULL,
                    model TEXT NOT NULL, effort TEXT NOT NULL, started REAL NOT NULL,
                    finished REAL, status TEXT NOT NULL, reserved REAL NOT NULL,
                    prompt TEXT, answer TEXT, expected TEXT, detail TEXT);
                CREATE INDEX IF NOT EXISTS tests_scope_time ON tests(scope,started DESC);
                CREATE TABLE IF NOT EXISTS group_names (
                    scope TEXT NOT NULL, group_id TEXT NOT NULL, name TEXT NOT NULL,
                    PRIMARY KEY(scope, group_id));
                CREATE TABLE IF NOT EXISTS switches (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, at REAL NOT NULL,
                    old_group INTEGER, new_group INTEGER, status TEXT, reason TEXT);
                CREATE TABLE IF NOT EXISTS decisions (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, at REAL NOT NULL,
                    payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cost_observations (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, at REAL NOT NULL,
                    payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS decisions_scope_time ON decisions(scope,at DESC);
                CREATE TABLE IF NOT EXISTS account_scopes (scope TEXT PRIMARY KEY, account TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS account_scope_lookup ON account_scopes(account);
                CREATE TABLE IF NOT EXISTS observation_sessions (
                    scope TEXT NOT NULL, started REAL NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(scope, started));
                CREATE TABLE IF NOT EXISTS switch_observations (
                    switch_id INTEGER PRIMARY KEY, scope TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS routing_quarantine (
                    scope TEXT NOT NULL, group_id TEXT NOT NULL, until REAL NOT NULL,
                    PRIMARY KEY(scope, group_id));
                CREATE TABLE IF NOT EXISTS routing_runs (
                    id INTEGER PRIMARY KEY, scope TEXT NOT NULL, started REAL NOT NULL,
                    finished REAL, updated REAL NOT NULL, payload TEXT NOT NULL);
            """)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(tests)")}
            switch_columns = {row[1] for row in connection.execute("PRAGMA table_info(switches)")}
            for column, declaration in (("key_id", "TEXT"), ("resolved_at", "REAL"), ("rollback_of", "INTEGER"),
                                        ("run_id", "INTEGER"), ("test_id", "INTEGER"),
                                        ("key_role", "TEXT"), ("key_name", "TEXT")):
                if column not in switch_columns:
                    connection.execute(f"ALTER TABLE switches ADD COLUMN {column} {declaration}")
            connection.execute("CREATE INDEX IF NOT EXISTS switches_key_state ON switches(scope,key_id,status,id)")
            connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS switches_rollback_once "
                               "ON switches(scope,rollback_of) WHERE rollback_of IS NOT NULL")
            if "manual" not in columns:
                connection.execute("ALTER TABLE tests ADD COLUMN manual INTEGER NOT NULL DEFAULT 0")
            if "run_id" not in columns:
                connection.execute("ALTER TABLE tests ADD COLUMN run_id INTEGER")
            connection.execute("CREATE INDEX IF NOT EXISTS switches_run ON switches(scope,run_id,id)")
            if "pinned" not in columns:
                connection.execute("ALTER TABLE tests ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            if "payload_archived_at" not in columns:
                connection.execute("ALTER TABLE tests ADD COLUMN payload_archived_at REAL")
            connection.execute("CREATE INDEX IF NOT EXISTS tests_manual_group ON tests(scope,group_id,manual,started DESC)")
            if "accounted" not in columns:
                connection.execute("ALTER TABLE tests ADD COLUMN accounted REAL")
                for row in connection.execute("SELECT id,reserved,answer FROM tests WHERE finished IS NOT NULL"):
                    connection.execute("UPDATE tests SET accounted=? WHERE id=?",
                                       (estimate_accounted(row["reserved"], row["answer"]), row["id"]))
            initialize_assets(connection)
            initialize_reviews(connection)
            if "payload_storage_version" not in columns:
                connection.execute("ALTER TABLE tests ADD COLUMN payload_storage_version INTEGER NOT NULL DEFAULT 0")
            # Bound startup work. Legacy inline records remain readable until migrated.
            rows = connection.execute(
                "SELECT id,answer FROM tests WHERE payload_storage_version=0 "
                "AND status!='running' ORDER BY id LIMIT 25").fetchall()
            for row in rows:
                answer = store_answer(connection, row["id"], row["answer"])
                connection.execute("UPDATE tests SET answer=?,payload_storage_version=1 WHERE id=?",
                                   (answer, row["id"]))

    def _full_record(self, connection, row):
        if row is None:
            return None
        record = dict(row)
        record["answer"] = load_answer(connection, record["answer"])
        run = connection.execute("SELECT * FROM routing_runs WHERE scope=? AND id=?",
                                 (record["scope"], record.get("run_id"))).fetchone()
        if run:
            record["routing_run"] = {**json.loads(run["payload"]), "id": run["id"],
                                     "started": run["started"], "finished": run["finished"],
                                     "updated": run["updated"], "group_names": dict(connection.execute(
                                         "SELECT group_id,name FROM group_names WHERE scope=?", (record["scope"],))),
                                     "switches": [dict(item) for item in connection.execute(
                                         "SELECT * FROM switches WHERE scope=? AND run_id=? ORDER BY id",
                                         (record["scope"], run["id"]))]}
        return reviewed_record(connection, record, full=True)

    def start_run(self, scope, main, test, now, manual=False, main_health_identity=None):
        roles = {role: {"key_id": str(key["id"]), "name": key.get("name") or str(key["id"]),
                        "before_group_id": key.get("group_id")}
                 for role, key in (("main", main), ("test", test)) if key.get("id") is not None}
        payload = {"roles": roles, "manual": bool(manual)}
        if main_health_identity is not None:
            payload["main_health_identity"] = main_health_identity
        with self.connect() as connection:
            cursor = connection.execute(
                "INSERT INTO routing_runs(scope,started,updated,payload) VALUES(?,?,?,?)",
                (scope, now, now, json.dumps(payload, ensure_ascii=False)))
            return cursor.lastrowid

    def finish_run(self, scope, run_id, keys, detail, now):
        with self.connect() as connection:
            row = connection.execute("SELECT payload FROM routing_runs WHERE scope=? AND id=?", (scope, run_id)).fetchone()
            if not row:
                return
            payload = json.loads(row[0])
            bindings = {str(key["id"]): key.get("group_id") for key in keys}
            for role in payload["roles"].values():
                role["after_group_id"] = bindings.get(role["key_id"])
            payload.update(detail=detail)
            connection.execute("UPDATE routing_runs SET finished=?,updated=?,payload=? WHERE scope=? AND id=?",
                               (now, now, json.dumps(payload, ensure_ascii=False), scope, run_id))

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=3)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def state(self, scope):
        with self.connect() as connection:
            row = connection.execute("SELECT payload FROM state WHERE scope=?", (scope,)).fetchone()
            return json.loads(row[0]) if row else {}

    def record_decision(self, scope, payload):
        with self.connect() as connection:
            cursor = connection.execute("INSERT INTO decisions(scope,at,payload) VALUES(?,?,?)",
                                        (scope, payload["at"], json.dumps(payload, ensure_ascii=False)))
            return cursor.lastrowid

    def observation_stats(self, scope, session):
        if not session:
            return {}
        with self.connect() as connection:
            row = connection.execute(
                "SELECT count(*) AS completed, "
                "coalesce(sum(status='passed' AND manual=0),0) AS passed, "
                "coalesce(sum(manual=1),0) AS manual_count, "
                "coalesce(sum(status IN ('passed','failed','partial')),0) AS conclusions, "
                "coalesce(sum(coalesce(accounted,reserved)),0) AS estimated_cost FROM tests "
                "WHERE scope=? AND started>=? AND started<? AND finished IS NOT NULL",
                (scope, session["started"], session.get("ended", time.time()))).fetchone()
        return {**session, "completed_tests": row["completed"] - row["manual_count"],
                "passed_tests": row["passed"], "manual_tests": row["manual_count"],
                "conclusions": row["conclusions"], "estimated_cost": row["estimated_cost"],
                "duration_minutes": max(0, (session.get("ended", time.time()) - session["started"]) / 60)}

    def archive_observation(self, scope, session, reason, now):
        if not session:
            return
        payload = self.observation_stats(scope, {**session, "ended": now, "end_reason": reason})
        with self.connect() as connection:
            connection.execute("INSERT OR REPLACE INTO observation_sessions VALUES(?,?,?)",
                               (scope, session["started"], json.dumps(payload, ensure_ascii=False)))

    def observation_sessions(self, scope, limit=100):
        with self.connect() as connection:
            return [json.loads(row[0]) for row in connection.execute(
                "SELECT payload FROM observation_sessions WHERE scope=? ORDER BY started DESC LIMIT ?",
                (scope, limit))]

    def touch_decision(self, decision):
        payload = {key: value for key, value in decision.items() if key != "id"}
        with self.connect() as connection:
            connection.execute("UPDATE decisions SET payload=? WHERE id=?",
                               (json.dumps(payload, ensure_ascii=False), decision["id"]))

    def decisions(self, scope, limit=100):
        with self.connect() as connection:
            return [{**json.loads(row["payload"]), "id": row["id"]} for row in connection.execute(
                "SELECT id,payload FROM decisions WHERE scope=? ORDER BY id DESC LIMIT ?", (scope, limit))]

    def register_scopes(self, settings, email, key_ids):
        account = hashlib.sha256((settings["base_url"] + "\n" + email.lower()).encode()).hexdigest()
        with self.connect() as connection:
            connection.executemany("INSERT OR REPLACE INTO account_scopes VALUES(?,?)", [
                (scope_for({**settings, "key_id": str(key_id)}, email), account) for key_id in key_ids])

    def invalidate_decisions(self, scope, reason, now, state="invalidated"):
        with self.connect() as connection:
            rows = connection.execute("SELECT id,payload FROM decisions WHERE scope=? ORDER BY id DESC LIMIT 100", (scope,)).fetchall()
            for row in rows:
                payload = json.loads(row["payload"])
                if payload.get("state", "active") != "active":
                    continue
                payload.update(state=state, ended=now, end_reason=reason)
                connection.execute("UPDATE decisions SET payload=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), row["id"]))

    def save_state(self, scope, state):
        with self.connect() as connection:
            connection.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (scope, json.dumps(state)))

    def latest(self, scope, group_id, model, effort, expected=None, summary=False):
        columns = ("id, group_id, model, effort, expected, manual, started, finished, status, detail, payload_archived_at, run_id, "
                   "(SELECT updated FROM routing_runs WHERE id=tests.run_id AND scope=tests.scope) AS routing_updated") if summary else "*"
        arguments = (scope, group_id, model, effort)
        query = (f"SELECT {columns} FROM tests WHERE status NOT IN ('cleared','fingerprint') "
                 "AND scope=? AND group_id=? AND model=? AND effort=? AND expected IS NOT ? ")
        arguments += (json.dumps(FINGERPRINT_PLAN),)
        if expected is not None:
            query += "AND expected=? "
            arguments += (json.dumps(expected),)
        with self.connect() as connection:
            row = connection.execute(query + "ORDER BY started DESC,id DESC LIMIT 1", arguments).fetchone()
            return reviewed_record(connection, row) if summary else self._full_record(connection, row)

    def latest_main_inconclusive(self, scope, main, test, model, effort, expected,
                                 identity, binding_since, cached_id, now):
        with self.connect() as connection:
            row = connection.execute(
                """SELECT t.id, t.group_id, t.model, t.effort, t.expected, t.finished, t.status, t.detail
                   FROM tests t JOIN routing_runs r ON r.id=t.run_id AND r.scope=t.scope
                   WHERE t.scope=? AND t.group_id=? AND t.model=? AND t.effort=? AND t.expected=?
                     AND t.manual=0 AND t.status='inconclusive' AND t.finished BETWEEN t.started AND ?
                     AND t.started>=? AND t.id>?
                     AND json_extract(r.payload, '$.roles.main.key_id')=?
                     AND CAST(json_extract(r.payload, '$.roles.main.before_group_id') AS TEXT)=?
                     AND json_extract(r.payload, '$.roles.test.key_id')=?
                     AND (json_extract(r.payload, '$.main_health_identity')=?
                          OR (? AND json_extract(r.payload, '$.main_health_identity') IS NULL))
                   ORDER BY t.id DESC LIMIT 1""",
                (scope, main["group_id"], model, effort, json.dumps(expected), now, binding_since,
                 cached_id or 0, str(main["id"]), str(main["group_id"]), str(test["id"]),
                 identity, cached_id is not None)).fetchone()
        return dict(row) if row else None

    def reserve(self, scope, group_id, settings, prompt, expected, now, request_count=1, manual=False,
                run_id=None, extend_id=None):
        day_start = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        reserve = max(0.001, float(settings["test_reserve_usd"])) * request_count
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            count, spent = connection.execute(
                "SELECT count(*),coalesce(sum(coalesce(accounted,reserved)),0) FROM tests "
                "WHERE (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
                "(SELECT account FROM account_scopes WHERE scope=?))) AND started>=?",
                (scope, scope, day_start)).fetchone()
            spent += review_spent(connection, scope, day_start)
            if extend_id is None and int(settings["daily_test_limit"]) > 0 and count >= int(settings["daily_test_limit"]):
                raise AutomationError("今日检测次数已达上限")
            if float(settings["daily_budget_usd"]) > 0 and spent + reserve > float(settings["daily_budget_usd"]) + 1e-9:
                raise AutomationError(f"今日估算已用 {spent:.2f} / {settings['daily_budget_usd']:.2f} 美元，本轮需 {reserve:.2f} 美元")
            if extend_id is not None:
                # A scheduled fingerprint check can escalate to a drawing in the same round.
                changed = connection.execute(
                    "UPDATE tests SET model=?,prompt=?,expected=?,reserved=reserved+? "
                    "WHERE scope=? AND group_id=? AND id=? AND status='running'",
                    (settings["model"], prompt, json.dumps(expected), reserve, scope, group_id, extend_id))
                if changed.rowcount != 1:
                    raise AutomationError("指纹采样记录已结束，无法追加绘图")
                return extend_id
            cursor = connection.execute(
                "INSERT INTO tests(scope,group_id,model,effort,started,status,reserved,prompt,expected,manual,run_id) "
                "VALUES(?,?,?,?,?,'running',?,?,?,?,?)",
                (scope, group_id, settings["model"], settings["effort"], now, reserve, prompt,
                 json.dumps(expected), int(manual), run_id))
            return cursor.lastrowid

    def manual_history(self, scope, group_id, limit=100):
        with self.connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT id,started,finished,status,model FROM tests "
                "WHERE status!='cleared' AND scope=? AND group_id=? AND manual=1 AND finished IS NOT NULL "
                "ORDER BY started DESC,id DESC LIMIT ?",
                (scope, group_id, limit))]

    def provider_history(self, scope, group_id, limit=100):
        with self.connect() as connection:
            return [reviewed_record(connection, row) for row in connection.execute(
                "SELECT id,scope,started,finished,status,model,manual,pinned,payload_archived_at,run_id, "
                "(SELECT updated FROM routing_runs WHERE id=tests.run_id AND scope=tests.scope) AS routing_updated FROM tests "
                "WHERE status NOT IN ('cleared','running','fingerprint') AND expected IS NOT ? AND (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
                "(SELECT account FROM account_scopes WHERE scope=?))) AND group_id=? AND finished>=started "
                "ORDER BY finished DESC,id DESC LIMIT ?", (json.dumps(FINGERPRINT_PLAN), scope, scope, group_id, limit))]

    def latest_automatic_tests(self, scope, settings, now):
        expected = quality_expected(settings)
        plans = [json.dumps(expected)] + [json.dumps({**expected, "single_task": name}) for name, _, _ in TASKS]
        with self.connect() as connection:
            rows = connection.execute(
                """WITH ranked AS (
                    SELECT t.id, t.group_id, t.model, t.effort, t.started, t.finished, t.expected,
                           t.run_id, t.status, t.detail, t.manual, t.payload_archived_at,
                           json_extract(r.payload, '$.main_health_identity') AS identity,
                           ROW_NUMBER() OVER (PARTITION BY t.group_id ORDER BY t.finished DESC, t.id DESC) AS pos
                    FROM tests t LEFT JOIN routing_runs r ON r.id=t.run_id AND r.scope=t.scope
                    WHERE t.scope=? AND (t.model=? OR (
                        t.model=? AND json_valid(t.answer)
                        AND json_extract(t.answer, '$._fingerprint.rechecked')=1))
                      AND t.effort=? AND t.manual=0
                      AND t.finished BETWEEN t.started AND ? AND t.status!='cleared'
                      AND t.expected IN (?,?,?)
                ) SELECT ranked.*, EXISTS (
                    SELECT 1 FROM tests newer WHERE newer.scope=? AND newer.group_id=ranked.group_id
                      AND newer.model=ranked.model AND newer.effort=ranked.effort AND newer.id>ranked.id
                      AND newer.status NOT IN ('cleared','fingerprint')
                ) AS superseded FROM ranked WHERE pos=1""",
                (scope, settings["model"], settings.get("fingerprint_model") or settings["model"],
                 settings["effort"], now, *plans, scope))
            return {str(row["group_id"]): reviewed_record(connection, row) for row in rows}

    def latest_provider_tests(self, scope, fingerprint_model=""):
        with self.connect() as connection:
            rows = connection.execute(
                """WITH ranked AS (
                    SELECT id, scope, group_id, model, started, finished, status, payload_archived_at,
                           ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY finished DESC, id DESC) AS position
                    FROM tests
                    WHERE (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account=
                        (SELECT account FROM account_scopes WHERE scope=?)))
                      AND finished>=started AND status NOT IN ('cleared','running','fingerprint') AND expected IS NOT ?
                )
                SELECT id, scope, group_id, model, started, finished, status, payload_archived_at
                FROM ranked WHERE position=1""", (scope, scope, json.dumps(FINGERPRINT_PLAN)))
            records = {str(row["group_id"]): reviewed_record(connection, row) for row in rows}
            # The fourth status square belongs to the latest drawing. A different
            # fingerprint model may have been sampled in an earlier round.
            if fingerprint_model:
                samples = connection.execute("""
                    WITH evidence AS (
                        SELECT t.id, t.group_id, t.model, t.started, t.finished,
                               coalesce(t.answer, s.payload) AS payload
                        FROM tests t LEFT JOIN iq_result_summaries s ON s.test_id=t.id
                        WHERE (t.scope=? OR t.scope IN (SELECT scope FROM account_scopes WHERE account=
                              (SELECT account FROM account_scopes WHERE scope=?)))
                          AND t.finished IS NOT NULL AND t.status!='cleared'
                    ), ranked AS (
                        SELECT id, group_id, model, started, finished,
                               json_extract(payload, '$._fingerprint') AS fingerprint,
                               row_number() OVER (PARTITION BY group_id ORDER BY
                                   coalesce(json_extract(payload, '$._fingerprint.sampled_at'), finished) DESC, id DESC) AS pos
                        FROM evidence WHERE json_valid(payload)
                          AND json_type(payload, '$._fingerprint')='object'
                          AND coalesce(json_extract(payload, '$._fingerprint.requested_model'), model)=?
                    ) SELECT * FROM ranked WHERE pos=1""", (scope, scope, fingerprint_model))
                for sample in samples:
                    record = records.setdefault(str(sample["group_id"]), {"group_id": sample["group_id"]})
                    if sample["id"] != record.get("id"):
                        record["fingerprint_record"] = {**dict(sample), "fingerprint": json.loads(sample["fingerprint"])}
            return records

    def record(self, scope, test_id):
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM tests WHERE status!='cleared' AND scope=? AND id=?", (scope, test_id)).fetchone()
            return self._full_record(connection, row)

    def record_cost_observation(self, scope, report):
        with self.connect() as connection:
            connection.execute("INSERT INTO cost_observations(scope,at,payload) VALUES(?,?,?)",
                               (scope, report["at"], json.dumps(report, ensure_ascii=False, allow_nan=False)))

    def clear_quality_history(self, backup_path, now=None):
        """Reset IQ evidence while keeping billed amounts and stable record IDs."""
        now = time.time() if now is None else now
        backup_path = Path(backup_path)
        if backup_path.exists() or backup_path.resolve() == self.path.resolve():
            raise AutomationError("请选择新的备份文件")
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            with closing(sqlite3.connect(backup_path)) as backup:
                connection.backup(backup)
            connection.execute("BEGIN IMMEDIATE")
            if (connection.execute("SELECT 1 FROM tests WHERE status='running' LIMIT 1").fetchone()
                    or connection.execute("SELECT 1 FROM iq_reviews WHERE state='running' LIMIT 1").fetchone()
                    or connection.execute("SELECT 1 FROM routing_runs WHERE finished IS NULL LIMIT 1").fetchone()):
                raise AutomationError("检测或巡检仍在运行，请结束后再清空")
            count = connection.execute("SELECT count(*) FROM tests WHERE status!='cleared'").fetchone()[0]
            connection.execute("DELETE FROM iq_asset_refs")
            connection.execute("DELETE FROM iq_result_summaries")
            connection.execute(
                "UPDATE tests SET status='cleared',prompt=NULL,answer=NULL,expected=NULL,detail=NULL,"
                "pinned=0,payload_archived_at=?,payload_storage_version=1 WHERE status!='cleared'", (now,))
            connection.execute("UPDATE iq_reviews SET state='cleared',verdicts=NULL,outcome=NULL,detail=NULL")
            remove_unused_assets(connection)
            quality_fields = ("main_health", "routing_cycle", "routing_candidate", "candidate",
                              "candidate_count", "candidate_snapshot", "last_attempt", "last_scan",
                              "observation", "use_observation")
            for row in connection.execute("SELECT scope,payload FROM state").fetchall():
                state = json.loads(row["payload"])
                for field in quality_fields:
                    state.pop(field, None)
                connection.execute("UPDATE state SET payload=? WHERE scope=?",
                                   (json.dumps(state), row["scope"]))
            connection.execute("DELETE FROM routing_quarantine")
            for row in connection.execute("SELECT id,payload FROM decisions").fetchall():
                payload = json.loads(row["payload"])
                if payload.get("state", "active") == "active":
                    payload.update(state="invalidated", ended=now, end_reason="IQ 测试记录已清空")
                    connection.execute("UPDATE decisions SET payload=? WHERE id=?",
                                       (json.dumps(payload, ensure_ascii=False), row["id"]))
        return {"cleared": count, "backup": str(backup_path)}

    def pin_record(self, scope, test_id, pinned):
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE tests SET pinned=? WHERE scope=? AND id=? AND finished IS NOT NULL "
                "AND payload_archived_at IS NULL AND status!='cleared'", (int(bool(pinned)), scope, test_id))
            if not cursor.rowcount:
                raise AutomationError("此记录的图片已清理或尚未完成，请刷新后重试")

    def finish(self, test_id, status, answer, detail, now, drawing_model=None):
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT reserved FROM tests WHERE id=?", (test_id,)).fetchone()
            if row is None:
                raise AutomationError("检测记录不存在")
            answer = load_answer(connection, answer)
            accounted = estimate_accounted(row["reserved"], answer)
            answer = store_answer(connection, test_id, answer)
            connection.execute("UPDATE tests SET finished=?,status=?,answer=?,detail=?,accounted=?,"
                               "model=coalesce(?,model),payload_storage_version=1 WHERE id=?",
                               (now, status, answer, detail, accounted, drawing_model, test_id))
            remove_unused_assets(connection)

    def recover_interrupted(self):
        # Called once after the application has acquired its single-instance lock.
        with self.connect() as connection:
            for run in connection.execute("SELECT id,payload FROM routing_runs WHERE finished IS NULL").fetchall():
                payload = json.loads(run["payload"])
                payload["detail"] = "上次巡检随程序退出中断，最终绑定未读取，请查看已记录操作的确认状态"
                connection.execute("UPDATE routing_runs SET finished=?,updated=?,payload=? WHERE id=?",
                                   (time.time(), time.time(), json.dumps(payload, ensure_ascii=False), run["id"]))
            connection.execute("UPDATE iq_reviews SET state='cancelled',finished=?,detail=? WHERE state='running'",
                               (time.time(), "上次历史重评中断，可继续重评尚未完成的记录"))
            connection.execute(
                "UPDATE tests SET status='fingerprint',finished=?,detail=?,accounted=reserved "
                "WHERE status='running' AND expected=?",
                (time.time(), "上次指纹采样中断，保留未确认费用预留", json.dumps(FINGERPRINT_PLAN)))
            rows = connection.execute("SELECT id,reserved,answer FROM tests WHERE status='running'").fetchall()
            for row in rows:
                connection.execute(
                    "UPDATE tests SET status='inconclusive',finished=?,detail=?,accounted=? WHERE id=?",
                    (time.time(), "上次检测随程序退出中断，已保留返回内容和未确认费用预留",
                     row["reserved"], row["id"]))

    def save_partial(self, test_id, results):
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT status FROM tests WHERE id=?", (test_id,)).fetchone()
            if row is None or row["status"] != "running":
                return
            answer = store_answer(connection, test_id, json.dumps(results, ensure_ascii=False))
            connection.execute("UPDATE tests SET answer=?,payload_storage_version=1 WHERE id=?", (answer, test_id))
            remove_unused_assets(connection)

    def repair_visual_results(self):
        repaired = 0
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT id,answer FROM tests WHERE status='inconclusive' AND expected=?",
                (json.dumps(LEGACY_EXPECTED),)).fetchall()
            for row in rows:
                try:
                    original_answer = load_answer(connection, row["answer"])
                    results = json.loads(original_answer or "{}")
                    for name in HISTORY_TASK_NAMES:
                        effort = "medium" if name == "综合题" else "low"
                        result = results[name]
                        source = result.get("raw_output")
                        if source:
                            number, svg = parse_drawing(source, name == "综合题")
                            results[name] = {"number": number, "svg": svg, "effort": effort,
                                             "billing": result.get("billing", "received")}
                        else:
                            parse_drawing(result["svg"], False)
                            if result.get("error"):
                                raise ValueError("检测仍有未完成的题目")
                    number = results["综合题"]["number"]
                    if number is None:
                        continue
                except (ValueError, KeyError, TypeError):
                    continue
                status = "inconclusive" if number == LEGACY_EXPECTED["综合题"] else "failed"
                detail = "原始返回已恢复预览 · " + (
                    "尚未独立看图复核" if status == "inconclusive"
                    else f"综合题答 {number}，正确答案为 21")
                if all(not result.get("raw_output") for result in results.values()):
                    original = json.loads(original_answer or "{}")
                    if original == results:
                        continue
                answer = store_answer(connection, row["id"], json.dumps(results, ensure_ascii=False))
                connection.execute("UPDATE tests SET status=?,answer=?,detail=?,payload_storage_version=1 WHERE id=?",
                                   (status, answer, detail, row["id"]))
                repaired += 1
            remove_unused_assets(connection)
        return repaired

    def budget(self, scope, settings, now):
        day_start = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self.connect() as connection:
            row = connection.execute(
                "SELECT count(*),coalesce(sum(coalesce(accounted,reserved)),0) "
                "FROM tests WHERE (scope=? OR scope IN (SELECT scope FROM account_scopes WHERE account="
                "(SELECT account FROM account_scopes WHERE scope=?))) AND started>=?",
                (scope, scope, day_start)).fetchone()
            review_estimated = review_spent(connection, scope, day_start)
        return {"rounds": row[0], "estimated": row[1] + review_estimated, "review_estimated": review_estimated,
                "limit": settings["daily_budget_usd"],
                "per_round": settings["test_reserve_usd"] * (len(TASKS) + 1 + SAMPLE_COUNT)}

    def log_switch(self, scope, old_group, new_group, status, reason, now, key_id=None, observation=None,
                   run_id=None, test_id=None, key_role=None, key_name=None):
        with self.connect() as connection:
            cursor = connection.execute(
                "INSERT INTO switches(scope,at,old_group,new_group,status,reason,key_id,resolved_at,run_id,test_id,key_role,key_name) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope, now, old_group, new_group, status, reason,
                 str(key_id) if key_id is not None else None, now if status == "confirmed" else None,
                 run_id, test_id, key_role, key_name))
            connection.execute("UPDATE routing_runs SET updated=? WHERE scope=? AND id=?", (now, scope, run_id))
            identifier = cursor.lastrowid
            if observation is not None:
                payload = {**observation, "switch_id": identifier, "key_id": str(key_id),
                           "group_id": new_group, "started": now, "state": "awaiting_usage"}
                connection.execute("INSERT INTO switch_observations VALUES(?,?,?)",
                                   (identifier, scope, json.dumps(payload, ensure_ascii=False)))
            return identifier

    def usage_observation(self, scope, key_id):
        with self.connect() as connection:
            row = connection.execute(
                "SELECT o.payload,s.status FROM switch_observations o JOIN switches s ON s.id=o.switch_id "
                "WHERE o.scope=? AND s.key_id=? ORDER BY s.id DESC LIMIT 1", (scope, str(key_id))).fetchone()
            if not row:
                return None
            result = json.loads(row["payload"])
            latest = connection.execute("SELECT id,status,rollback_of FROM switches WHERE scope=? AND key_id=? "
                                        "ORDER BY id DESC LIMIT 1", (scope, str(key_id))).fetchone()
            result["switch_status"] = row["status"]
            result["superseded"] = latest["id"] != result["switch_id"] and latest["rollback_of"] != result["switch_id"]
            rollback = connection.execute("SELECT id,status,new_group FROM switches WHERE scope=? AND rollback_of=?",
                                          (scope, result["switch_id"])).fetchone()
            if rollback:
                result["rollback"] = dict(rollback)
            return result

    def save_usage_observation(self, scope, observation):
        payload = {key: value for key, value in observation.items()
                   if key not in ("switch_status", "superseded", "rollback")}
        with self.connect() as connection:
            connection.execute("UPDATE switch_observations SET payload=? WHERE scope=? AND switch_id=?",
                               (json.dumps(payload, ensure_ascii=False), scope, observation["switch_id"]))

    def claim_rollback(self, scope, observation, target, reason, now):
        """Persist the sole attempt before sending, including uncertain submissions."""
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            original = connection.execute("SELECT * FROM switches WHERE scope=? AND id=?",
                                          (scope, observation["switch_id"])).fetchone()
            if not original or original["status"] != "confirmed":
                return None
            newer = connection.execute("SELECT 1 FROM switches WHERE scope=? AND key_id=? AND id>? LIMIT 1",
                                       (scope, original["key_id"], original["id"])).fetchone()
            if newer:
                return None
            cursor = connection.execute(
                "INSERT INTO switches(scope,at,old_group,new_group,status,reason,key_id,rollback_of,run_id,test_id,key_role,key_name) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (scope, now, original["new_group"], target, "pending", reason,
                                           original["key_id"], original["id"], original["run_id"], original["test_id"],
                                           original["key_role"], original["key_name"]))
            connection.execute("UPDATE routing_runs SET updated=? WHERE scope=? AND id=?", (now, scope, original["run_id"]))
            return cursor.lastrowid

    def quarantine(self, scope, group_id, until=None):
        with self.connect() as connection:
            if until is not None:
                connection.execute("INSERT INTO routing_quarantine VALUES(?,?,?) "
                                   "ON CONFLICT(scope,group_id) DO UPDATE SET until=max(until,excluded.until)",
                                   (scope, str(group_id), until))
            row = connection.execute("SELECT until FROM routing_quarantine WHERE scope=? AND group_id=?",
                                     (scope, str(group_id))).fetchone()
            return row[0] if row else 0

    def confirm_switch(self, scope, switch_id, now):
        with self.connect() as connection:
            connection.execute(
                "UPDATE switches SET status='confirmed',resolved_at=? "
                "WHERE scope=? AND id=? AND status='pending'", (now, scope, switch_id))
            connection.execute("UPDATE routing_runs SET updated=? WHERE scope=? AND id="
                               "(SELECT run_id FROM switches WHERE scope=? AND id=?)", (now, scope, scope, switch_id))

    def cancel_unsent_switch(self, scope, switch_id, now):
        with self.connect() as connection:
            connection.execute("UPDATE switches SET status='cancelled',resolved_at=? "
                               "WHERE scope=? AND id=? AND status='pending'", (now, scope, switch_id))
            connection.execute("UPDATE routing_runs SET updated=? WHERE scope=? AND id="
                               "(SELECT run_id FROM switches WHERE scope=? AND id=?)", (now, scope, scope, switch_id))

    def reconcile_switches(self, scope, keys, now):
        """Reconcile persisted attempts from a fresh account snapshot without sending writes."""
        bindings = {str(key["id"]): key.get("group_id") for key in keys}
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                "SELECT * FROM switches WHERE scope=? AND status='pending' AND key_id IS NOT NULL",
                (scope,)).fetchall()
            for row in rows:
                newer = connection.execute(
                    "SELECT 1 FROM switches WHERE scope=? AND key_id=? AND id>? LIMIT 1",
                    (scope, row["key_id"], row["id"])).fetchone()
                if newer:
                    outcome = "superseded"
                elif (row["key_id"] in bindings and bindings[row["key_id"]] is not None
                      and str(bindings[row["key_id"]]) == str(row["new_group"])):
                    outcome = "confirmed"
                else:
                    continue
                connection.execute("UPDATE switches SET status=?,resolved_at=? WHERE id=?",
                                   (outcome, now, row["id"]))
                connection.execute("UPDATE routing_runs SET updated=? WHERE scope=? AND id=?", (now, scope, row["run_id"]))

    def group_names(self, scope, updates=None):
        with self.connect() as connection:
            if updates:
                connection.executemany("INSERT OR REPLACE INTO group_names VALUES(?,?,?)",
                                       [(scope, str(group_id), name) for group_id, name in updates.items()])
            return dict(connection.execute("SELECT group_id,name FROM group_names WHERE scope=?", (scope,)))

    def history(self, scope, test_limit=100, switch_limit=50, summary=False, since=None):
        columns = ("id, group_id, model, started, finished, status, detail, expected, manual, payload_archived_at, run_id, "
                   "(SELECT updated FROM routing_runs WHERE id=tests.run_id AND scope=tests.scope) AS routing_updated") if summary else "*"
        date_filter = " AND started>=?" if since is not None else ""
        arguments = (scope, json.dumps(FINGERPRINT_PLAN))
        arguments += (since, test_limit) if since is not None else (test_limit,)
        with self.connect() as connection:
            tests = [(reviewed_record(connection, row) if summary else self._full_record(connection, row)) for row in connection.execute(
                f"SELECT {columns} FROM tests WHERE status NOT IN ('cleared','fingerprint') "
                f"AND scope=? AND expected IS NOT ?{date_filter} ORDER BY started DESC,id DESC LIMIT ?",
                arguments)]
            switches = [dict(row) for row in connection.execute(
                "SELECT * FROM switches WHERE scope=? ORDER BY at DESC,id DESC LIMIT ?", (scope, switch_limit))]
            return tests, switches


def available_models(base_url, secret, session=None):
    owned_session = session is None
    session = session if session is not None else PreferredSiteSession("aihub")
    response = None
    try:
        response = session.get(valid_base_url(base_url) + "/v1/models",
                               headers={"Authorization": "Bearer " + secret},
                               timeout=(5, 10), allow_redirects=False)
        if response.status_code != 200:
            return set()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError("模型目录格式异常")
        return {item["id"] for item in payload["data"]
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]}
    finally:
        if response is not None:
            response.close()
        if owned_session:
            session.close()


def response_failure(data, finish_reason=None):
    """Keep known failure codes without copying untrusted server messages."""
    response = data.get("response") or data
    if not isinstance(response, dict):
        return ProbeError("检测接口返回格式异常", code="invalid_response")
    error = response.get("error") or data.get("error") or data
    error = error if isinstance(error, dict) else {}
    incomplete = response.get("incomplete_details") or {}
    incomplete = incomplete if isinstance(incomplete, dict) else {}
    labels = {
        "upstream_error": "上游请求失败",
        "server_error": "上游服务错误",
        "internal_server_error": "上游内部错误",
        "max_output_tokens": "达到输出长度限制",
        "max_tokens": "达到输出长度限制",
        "length": "达到输出长度限制",
        "content_filter": "内容被上游过滤",
        "refusal": "上游拒绝生成",
        "rate_limit_exceeded": "上游限流",
        "invalid_api_key": "API 密钥失效",
        "authentication_error": "API 鉴权失败",
        "permission_denied": "API 密钥无权访问",
        "invalid_request_error": "上游拒绝请求或参数不兼容",
        "model_not_found": "分组未提供所选模型",
        "tool_calls": "上游返回工具调用，未返回绘图结果",
    }
    for code in (finish_reason, incomplete.get("reason"), error.get("code"), error.get("type")):
        if isinstance(code, str) and code in labels:
            return ProbeError(f"{labels[code]}（{code}），本题未完成", code=code)
    if response.get("status") == "incomplete" or data.get("type") == "response.incomplete":
        return ProbeError("上游输出未完成，未提供具体原因", code="response_incomplete")
    return ProbeError("上游请求失败，未提供具体错误类型", code="response_failed")


def response_content(content):
    """Retain text and supported inline images from multimodal response parts."""
    if isinstance(content, str):
        return content
    pieces = []
    for part in content or []:
        kind = part.get("type")
        if kind == "refusal":
            raise ProbeError("上游拒绝生成（refusal），本题未完成", code="refusal")
        if kind in ("text", "output_text"):
            pieces.append(part.get("text") or "")
        elif kind in ("image", "output_image", "image_url"):
            source = part.get("image_url") or part.get("url")
            if isinstance(source, dict):
                source = source.get("url")
            if not source and part.get("b64_json"):
                source = "data:image/png;base64," + part["b64_json"]
            if not isinstance(source, str) or not source.startswith("data:image/png;base64,"):
                raise ProbeError("上游未返回内嵌 PNG 图片", code="unsupported_image")
            png_size(source)
            pieces.append(source)
    return "".join(pieces)


def response_text(data, protocol):
    if not isinstance(data, dict):
        raise ProbeError("检测接口返回格式异常", code="invalid_response")
    if data.get("error"):
        raise response_failure(data)
    if protocol == "responses":
        if data.get("status") not in (None, "completed"):
            raise response_failure(data)
        pieces = []
        for item in data.get("output", []):
            if item.get("type") == "message":
                pieces.append(response_content(item.get("content")))
            elif item.get("type") == "image_generation_call" and item.get("result"):
                pieces.append(response_content([{"type": "output_image", "b64_json": item["result"]}]))
        return "".join(pieces)
    choices = data.get("choices") or []
    if not choices or choices[0].get("finish_reason") != "stop":
        raise response_failure(data, choices[0].get("finish_reason") if choices else None)
    if choices[0].get("message", {}).get("refusal"):
        raise ProbeError("上游拒绝生成（refusal），本题未完成", code="refusal")
    message = choices[0].get("message", {})
    return response_content(message.get("content")) + response_content(message.get("images"))


def _body_text_chars(content):
    if isinstance(content, str):
        return len(content)
    return sum(len(part["text"]) for part in content or ()
               if isinstance(part, dict) and part.get("type") in ("text", "output_text")
               and isinstance(part.get("text"), str))


def _completed_text_chars(data, protocol):
    if protocol == "responses":
        return sum(_body_text_chars(item.get("content")) for item in data.get("output", [])
                   if item.get("type") == "message")
    return _body_text_chars(data["choices"][0]["message"].get("content"))


def _probe_timeout(settings, stage):
    low, high, default, tokens = {
        "fingerprint": (30, 120, 90, 1500),
        "map": (60, 480, 240, 4500),
        "skeleton": (90, 720, 360, 7500),
        "review": (30, 120, 90, 1500),
        "correction": (30, 180, 120, 2500),
    }[stage]
    metrics = settings.get("probe_metrics")
    if not isinstance(metrics, dict):
        return default
    ttft, tps = metrics.get("ttft"), metrics.get("tps")
    if (type(ttft) not in (int, float) or not 0 <= ttft <= high
            or type(tps) not in (int, float) or not 0 < tps < math.inf):
        return default
    estimates = metrics.get("tokens")
    estimate = estimates.get(stage) if isinstance(estimates, dict) else None
    if type(estimate) in (int, float) and 0 < estimate < math.inf:
        tokens = estimate
    return min(high, max(low, (ttft + tokens / tps) * 1.5 + 5))


def _check_probe_wait(cancelled, deadline):
    if cancelled():
        raise ProbeError("检测已取消，已发送请求的费用待确认", code="cancelled")
    if callable(deadline):
        deadline = deadline()
    if time.monotonic() >= deadline:
        raise ProbeError("超过本阶段等待上限，已停止接收", code="request_timeout")


def stream_text(response, protocol, cancelled=lambda: False, deadline=None, *, on_text=None):
    event_bytes, output_chars, event_lines, pieces = 0, 0, [], []
    deadline = time.monotonic() + 480 if deadline is None else deadline
    finished = False
    for line in response.iter_lines(chunk_size=4096):
        _check_probe_wait(cancelled, deadline)
        if line:
            if line.startswith(b"data:"):
                event_bytes += len(line)
                if event_bytes > 2_000_000:
                    raise ProbeError("检测单条响应过大，已停止接收", code="response_limit")
                event_lines.append(line[5:].strip())
            continue
        if not event_lines:
            continue
        payload = b"\n".join(event_lines)
        event_lines.clear()
        event_bytes = 0
        if payload == b"[DONE]":
            break
        try:
            event = json.loads(payload)
        except (ValueError, UnicodeError):
            raise ProbeError("流式响应格式异常", code="invalid_response") from None
        if not isinstance(event, dict):
            raise ProbeError("流式响应格式异常", code="invalid_response")
        kind = event.get("type")
        if kind == "response.output_text.delta":
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                output_chars += len(delta)
                if on_text:
                    on_text(len(delta))
                if output_chars > IMAGE_OUTPUT_LIMIT:
                    raise ProbeError("绘图输出过长，已停止接收", code="response_limit")
            continue
        if kind == "response.completed":
            final = event.get("response") or {}
            text = response_text(final, "responses")
            # Some gateways only deliver the final message. Never count repeated deltas twice.
            if on_text and not output_chars:
                count = _completed_text_chars(final, "responses")
                if count:
                    on_text(count)
            return text
        if kind in ("error", "response.failed", "response.incomplete") or event.get("error"):
            raise response_failure(event)
        for choice in event.get("choices") or []:
            message = choice.get("delta", {})
            content = message.get("content")
            delta = response_content(content) + response_content(message.get("images"))
            if on_text and content:
                count = _body_text_chars(content)
                if count:
                    on_text(count)
            output_chars += len(delta)
            if output_chars > IMAGE_OUTPUT_LIMIT:
                raise ProbeError("绘图输出过长，已停止接收", code="response_limit")
            if delta:
                pieces.append(delta)
            if choice.get("finish_reason"):
                if choice["finish_reason"] != "stop":
                    raise response_failure(event, choice["finish_reason"])
                finished = True
    _check_probe_wait(cancelled, deadline)
    if protocol != "responses" and finished:
        output = "".join(pieces)
        if len(output) > 80_000 and "data:image/png;base64," not in output:
            raise ProbeError("绘图输出过长，已停止接收", code="response_limit")
        return output
    raise ProbeError("流式连接中断，未收到完整结果", code="stream_incomplete")


def run_probe(base_url, secret, settings, prompt, session=None, cancelled=lambda: False, *, stage="检测请求",
              stream_progress=None, fingerprint_timeout=None, timeout_seconds=None, correction=None):
    if cancelled():
        raise ProbeError("检测已取消，请求尚未发送", rejected=True, code="cancelled")
    owned_session = session is None
    session = session if session is not None else PreferredSiteSession("aihub")
    started = time.monotonic()
    limit = fingerprint_timeout or timeout_seconds or 480
    deadline = started + limit
    drawing_limit = 0
    if timeout_seconds and not fingerprint_timeout and not correction:
        if stage.startswith("世界地图"):
            drawing_limit = 480
        elif stage.startswith("人体骨架"):
            drawing_limit = 720
    read_timeout = min(120 if timeout_seconds else 30 if fingerprint_timeout else 90, limit)
    model, protocol = settings["model"], settings["protocol"]
    if protocol == "responses":
        endpoint = "/responses"
        content = prompt if isinstance(prompt, list) else [{"type": "input_text", "text": prompt}]
        body = {"model": model, "input": [{"role": "user", "content": content}],
                "max_output_tokens": 16384, "reasoning": {"effort": settings["effort"]},
                "store": False, "stream": True}
        if correction:
            previous, feedback = correction
            body["input"].extend([{"role": "assistant", "content": previous},
                                  {"role": "user", "content": feedback}])
    else:
        endpoint = "/chat/completions"
        content = prompt
        if isinstance(prompt, list):
            content = [{"type": "image_url", "image_url": {"url": part["image_url"]}}
                       if part["type"] == "input_image" else {"type": "text", "text": part["text"]}
                       for part in prompt]
        body = {"model": model, "messages": [{"role": "user", "content": content}],
                "max_completion_tokens": 16384, "reasoning_effort": settings["effort"], "stream": True}
        if correction:
            previous, feedback = correction
            body["messages"].extend([{"role": "assistant", "content": previous},
                                     {"role": "user", "content": feedback}])
    if fingerprint_timeout:
        body["max_output_tokens" if protocol == "responses" else "max_completion_tokens"] = 4096
    response = None
    failure = None
    stats = stream_progress if stream_progress is not None else {}
    last_report = started
    stop_watch = threading.Event()
    watch = None

    def watch_response(shutdown):
        # urllib3 shuts down the receive side without closing a file another thread is reading.
        while not stop_watch.wait(0.1):
            if cancelled() or time.monotonic() >= deadline:
                try:
                    shutdown()
                except (OSError, ValueError, RuntimeError):
                    pass
                return

    def received(count):
        nonlocal last_report, deadline
        at = time.monotonic()
        # Only body deltas can extend a live drawing, never pings or reasoning.
        if drawing_limit and at < deadline:
            deadline = max(deadline, min(started + drawing_limit, at + 60))
        first = stats["first_text_ms"] is None
        if first:
            stats["first_text_ms"] = round((at - started) * 1000)
        stats["output_chars"] += count
        stats["last_output_at"] = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="milliseconds")
        if first or at - last_report >= 30:
            last_report = at
            LOG.info("IQ stream progress stage=%s model=%s first_text_ms=%s output_chars=%d last_output_at=%s",
                     stage, model, stats["first_text_ms"], stats["output_chars"], stats["last_output_at"])

    LOG.debug("IQ request started stage=%s model=%s protocol=%s", stage, model, protocol)
    try:
        response = session.post(valid_base_url(base_url) + "/v1" + endpoint,
                                headers={"Authorization": "Bearer " + secret}, json=body,
                                timeout=(min(8, read_timeout), read_timeout), allow_redirects=False, stream=True)
        code = response.status_code
        if code != 200:
            labels = {400: "上游拒绝请求或参数不兼容", 401: "API 密钥失效",
                      403: "API 密钥无权访问", 404: "分组未提供所选模型或接口",
                      429: "上游限流", 502: "上游服务暂不可用", 503: "上游服务繁忙",
                      504: "上游响应超时"}
            raise ProbeError(f"HTTP {code} · {labels.get(code, '检测接口拒绝请求')}",
                             rejected=code in (400, 401, 403, 404, 422, 429), code=f"http_{code}")
        _check_probe_wait(cancelled, deadline)
        shutdown = getattr(getattr(response, "raw", None), "shutdown", None)
        if callable(shutdown):
            watch = threading.Thread(target=watch_response, args=(shutdown,), daemon=True)
            watch.start()
        stats.update(first_text_ms=None, output_chars=0, last_output_at=None)
        content_type = response.headers.get("Content-Type", "").lower()
        if "text/event-stream" in content_type:
            return stream_text(response, protocol, cancelled, lambda: deadline, on_text=received)
        payload = bytearray()
        for chunk in response.iter_content(chunk_size=8192):
            _check_probe_wait(cancelled, deadline)
            payload.extend(chunk)
            if len(payload) > 2_000_000:
                raise ProbeError("检测响应过大，已停止接收", code="response_limit")
        _check_probe_wait(cancelled, deadline)
        if content_type.split(";", 1)[0].strip() == "image/png":
            source = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
            png_size(source)
            return source
        data = json.loads(payload)
        output = response_text(data, protocol)
        count = _completed_text_chars(data, protocol)
        if count:
            received(count)
        return output
    except ProbeError as error:
        if fingerprint_timeout and error.code == "request_timeout":
            error.args = ("指纹采样超时",)
        failure = error
        raise
    except requests.RequestException as error:
        if cancelled():
            failure = ProbeError("检测已取消，已发送请求的费用待确认", code="cancelled")
        elif time.monotonic() >= deadline:
            failure = ProbeError("超过本阶段等待上限，已停止接收", code="request_timeout")
        elif isinstance(error, requests.Timeout):
            failure = ProbeError("网络等待超时，费用待确认", code="network_timeout")
        elif isinstance(error, requests.ConnectionError):
            failure = ProbeError("检测连接中断，费用待确认", code="connection_error")
        else:
            failure = ProbeError("检测网络请求失败，费用待确认", code="network_error")
        raise failure from None
    except (ValueError, TypeError, KeyError, AttributeError):
        failure = ProbeError("检测接口返回格式异常", code="invalid_response")
        raise failure from None
    finally:
        stop_watch.set()
        if watch is not None:
            watch.join()
        if stats:
            if failure is None:
                LOG.info("IQ stream complete stage=%s model=%s first_text_ms=%s output_chars=%d last_output_at=%s",
                         stage, model, stats["first_text_ms"], stats["output_chars"], stats["last_output_at"])
            else:
                delay = stats["first_text_ms"]
                summary = (f"TTFT {delay / 1000:.2f} 秒 · 正文 {stats['output_chars']} 字符 · 最后输出 {stats['last_output_at']}"
                           if delay is not None else "未收到正文 · 0 字符")
                failure.args = (f"{failure} · {summary}",)
        if failure is not None and failure.code != "cancelled" and LOG.isEnabledFor(logging.WARNING):
            headers = response.headers if response is not None else {}
            request_id = headers.get("X-Request-ID") or headers.get("Request-ID")
            if (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id)
                    or (secret and secret in request_id)):
                request_id = "-"
            LOG.warning("IQ request failed stage=%s model=%s protocol=%s http_status=%s "
                        "code=%s elapsed_ms=%d request_id=%s first_text_ms=%s output_chars=%s last_output_at=%s",
                        stage, model, protocol, response.status_code if response is not None else "-",
                        failure.code, (time.monotonic() - started) * 1000, request_id,
                        stats.get("first_text_ms"), stats.get("output_chars"), stats.get("last_output_at"))
        if response is not None:
            response.close()
        if owned_session:
            session.close()


def scope_for(settings, email):
    identity = (settings["base_url"], email.lower(), str(settings["key_id"]))
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]


BLOCKING_PROBE_ERRORS = frozenset({
    "invalid_api_key", "authentication_error", "permission_denied", "rate_limit_exceeded",
    "http_401", "http_403", "http_429",
})


class AutomationEngine:
    def __init__(self, store, usage=None, password_reader=read_password, api_factory=AccountAPI,
                 probe=run_probe, reviewer=None):
        self.store = store
        self.usage = usage or CCUsageSource()
        self.password_reader = password_reader
        self.api_factory = api_factory
        self.probe = probe
        self.uses_real_backend = probe is run_probe
        self.fingerprint = run_fingerprint if probe is run_probe else None
        self.reviewer = reviewer
        self.api = None
        self.identity = None
        self.model_catalog = (None, 0, set())
        self.group_catalog_at = {}
        self._binding_lock = threading.RLock()
        self._key_locks = {}
        self._route_lock = threading.RLock()
        self._main_cancel = threading.Event()
        self._pending_reviews = {}

    def emergency_check(self, config, snapshot, cancelled):
        from core.aihub_scheduler import emergency_check
        return emergency_check(self, config, snapshot, cancelled)

    def _probe_lock(self, key_id):
        with self._binding_lock:
            return self._key_locks.setdefault(str(key_id), threading.RLock())

    def close(self):
        if self.api:
            self.api.close()

    def _account(self, config, settings):
        email = config.get("aihub_email", "")
        password = self.password_reader(settings["base_url"], email) or config.get("aihub_password", "")
        identity = (settings["base_url"], email, password)
        if self.identity != identity:
            self.close()
            self.api = self.api_factory(*identity)
            self.identity = identity
        return self.api

    @staticmethod
    def _public_key(key, names=None):
        group = key.get("group") or {}
        return {"id": str(key["id"]), "name": key.get("name") or str(key["id"]),
                "group_id": key.get("group_id"),
                "group": (names or {}).get(str(key.get("group_id"))) or group.get("public_code")
                         or group.get("name") or str(key.get("group_id") or "未分组")}

    def key_choices(self, config):
        settings = options(config)
        api = self._account(config, settings)
        account_keys = api.keys()
        self.store.reconcile_switches(scope_for(settings, config.get("aihub_email", "")), account_keys, time.time())
        groups = [{"id": int(group["id"]), "name": group.get("public_code") or group.get("name") or str(group["id"])}
                  for group in api.groups()]
        names = {str(group["id"]): group["name"] for group in groups}
        keys = [self._public_key(key, names) for key in account_keys]
        self.store.group_names(scope_for(settings, config.get("aihub_email", "")), names)
        return {"keys": keys, "groups": groups}

    def _switch_and_readback(self, key_id, target, protect_inflight=True):
        """Read the actual binding even when a write acknowledgement is lost."""
        lock = self._probe_lock(key_id) if protect_inflight else self._route_lock
        waited = not lock.acquire(blocking=False)
        if waited:
            lock.acquire()
        try:
            if waited and protect_inflight:
                current = next((row for row in self.api.keys() if str(row["id"]) == str(key_id)), {})
                if not current or int(current.get("current_concurrency") or 0):
                    raise AutomationError("这把 key 的请求尚未结束，等待服务器确认后切组")
            return self._write_and_readback(key_id, target)
        finally:
            lock.release()

    def _write_and_readback(self, key_id, target):
        request_error = None
        try:
            self.api.switch(key_id, target)
        except AutomationError as error:
            request_error = error
        try:
            verified = next((row for row in self.api.keys() if str(row["id"]) == str(key_id)), {})
        except AutomationError:
            raise AutomationError("切组结果尚未确认，等待网络恢复后刷新核对") from None
        if str(verified.get("group_id")) != str(target):
            if request_error:
                raise request_error
            raise AutomationError("切组尚未确认，请刷新核对")
        return verified

    def _recorded_switch(self, scope, key_id, old_group, target, reason, now, observation=None,
                         run_id=None, test_id=None, key_role=None, key_name=None):
        switch_id = self.store.log_switch(scope, old_group, target, "pending", reason, now,
                                          key_id=key_id, observation=observation, run_id=run_id,
                                          test_id=test_id, key_role=key_role, key_name=key_name)
        verified = self._switch_and_readback(
            key_id, target, protect_inflight=key_role in ("test", "shared"))
        self.store.confirm_switch(scope, switch_id, time.time())
        return verified

    def manual_switch(self, config, role, group_id, cancelled=lambda: False):
        with self._route_lock:
            if cancelled():
                raise AutomationError("设置已变化，已取消切组")
            return self._manual_switch_locked(config, role, group_id, cancelled)

    def _manual_switch_locked(self, config, role, group_id, cancelled):
        settings = options(config)
        if role not in ("main", "test"):
            raise AutomationError("请选择主 key 或测试 key")
        main_id = settings["main_key_id"] or settings["key_id"]
        key_id = main_id if role == "main" else settings["key_id"]
        if not key_id:
            raise AutomationError("请先选择这把 key 并保存")
        api = self._account(config, settings)
        key = next((row for row in api.keys() if str(row["id"]) == str(key_id)), None)
        if not key:
            raise AutomationError("所选密钥不存在")
        if key.get("status") not in (None, "active", "enabled", 1):
            raise AutomationError("所选密钥已停用")
        groups = {int(row["id"]): row for row in api.groups()}
        target = int(group_id)
        if target not in groups:
            raise AutomationError("目标分组不可用，请刷新列表")
        if cancelled():
            raise AutomationError("设置已变化，已取消切组")
        if role == "test" and int(key.get("current_concurrency") or 0):
            raise AutomationError("这把 key 仍有请求处理中，请完成后重试")
        scope = scope_for(settings, config.get("aihub_email", ""))
        state = self.store.state(scope)
        at = time.time()
        old = key.get("group_id")
        role_name = "主 key" if role == "main" else "测试 key"
        reason = f"手动切换{role_name} · {key.get('name') or key_id}"
        # Persist a cooldown before sending, including uncertain network outcomes.
        if str(key_id) == str(main_id):
            state.update(main_key_id=str(key_id), main_last_switch=at,
                         main_manual_until=at + settings["cooldown_minutes"] * 60)
            if str(key_id) == str(settings["key_id"]):
                state.update(last_switch=at, manual_until=state["main_manual_until"])
        self.store.save_state(scope, state)
        verified = self._recorded_switch(scope, key_id, old, target, reason, at,
                                         key_role=role, key_name=key.get("name") or str(key_id))
        if role == "main" and str(old) != str(target):
            self._main_cancel.set()
            self._main_cancel = threading.Event()
            for field in ("main_health", "routing_cycle", "routing_candidate"):
                state.pop(field, None)
        names = {str(group_id): row.get("public_code") or row.get("name") or str(group_id)
                 for group_id, row in groups.items()}
        self.store.group_names(scope, names)
        state["main_group_id" if role == "main" else "group_id"] = target
        self.store.save_state(scope, state)
        return self.key_choices(config)

    def tick(self, config, snapshot, cancelled=lambda: False, manual=False, now=None,
             progress=None, snapshot_reader=None, manual_group_id=None, config_reader=None,
             manual_current=False, *, superseded=lambda: False, manual_waiting=lambda: False,
             probe_items=None, probe_model=None):
        # A new configuration retires this scheduler, never the in-flight probe.
        run = {"probe_cancelled": cancelled, "manual_waiting": manual_waiting,
               "probe_items": probe_items, "probe_model": probe_model}

        def stop_scheduling():
            return cancelled() or superseded()

        try:
            return self._tick_persisted(config, snapshot, stop_scheduling, manual, now,
                                        progress, snapshot_reader, manual_group_id,
                                        config_reader or (lambda: config), run, manual_current)
        except (sqlite3.Error, OSError):
            return {**configured_key_status(config), "iq": "unknown",
                    "message": "检测记录读写失败，请检查磁盘空间或数据库占用",
                    "routing": "本轮自动操作已暂停",
                    "main_message": "请刷新核对实际分组，已发送的操作以服务器回读为准"}
        finally:
            if run.get("id"):
                status = run["status"]
                try:
                    keys = self.api.keys() if self.api else []
                except (AutomationError, requests.RequestException):
                    keys = []
                detail = {"main": status.get("main_message") or status.get("routing") or "本次巡检未切换主 key",
                          "test": status.get("message") or "本次巡检结束"}
                if stop_scheduling():
                    detail = {role: "配置变化或任务取消，" + reason for role, reason in detail.items()}
                try:
                    self.store.finish_run(run["scope"], run["id"], keys, detail, time.time())
                except (sqlite3.Error, OSError):
                    status["history_error"] = "本次巡检的最终绑定记录保存失败，请刷新核对"

    def _tick_persisted(self, config, snapshot, cancelled=lambda: False, manual=False, now=None,
                        progress=None, snapshot_reader=None, manual_group_id=None, config_reader=None, run=None,
                        manual_current=False):
        settings = options(config)
        started = time.time() if now is None else now
        scope = scope_for(settings, config.get("aihub_email", ""))
        state = self.store.state(scope)
        if (state.get("score_threshold") != settings["score_threshold"]
                or state.get("map_score_threshold", MAP_SCORE_THRESHOLD) != settings["map_score_threshold"]
                or state.get("score_policy") != SCORE_POLICY_VERSION):
            for field in ("routing_cycle", "routing_candidate", "main_health", "candidate", "candidate_count",
                          "candidate_snapshot"):
                state.pop(field, None)
            self.store.invalidate_decisions(scope, "IQ 通过门槛已变化", started)
            state["score_threshold"] = settings["score_threshold"]
            state["map_score_threshold"] = settings["map_score_threshold"]
            state["score_policy"] = SCORE_POLICY_VERSION
            self.store.save_state(scope, state)
        manual_only = manual_current or manual_group_id is not None
        if not manual_only and state.get("observation_mode") != settings["mode"]:
            self.store.invalidate_decisions(scope, "运行模式已变化", started)
            self.store.archive_observation(scope, state.get("observation"), "运行模式已变化", started)
            state["observation_mode"] = settings["mode"]
            state.pop("observation", None)
            self.store.save_state(scope, state)
        session = state.get("observation") or {}
        if not manual_only and session and session.get("configuration") != self._observation_configuration(settings):
            self.store.invalidate_decisions(scope, "观察配置已变化", started)
            self.store.archive_observation(scope, session, "观察配置已变化", started)
            state.pop("observation", None)
            self.store.save_state(scope, state)
        result = self._tick_test(config, snapshot, cancelled, manual, now, progress, snapshot_reader,
                                 manual_group_id, config_reader, run, manual_current)
        result["mode"] = settings["mode"]
        if result.get("scheduled") or manual_group_id is not None or manual_current:
            return result
        if not settings["enabled"] or cancelled() or not self.api or result.get("yielded"):
            return result
        try:
            if not result.pop("usage_action_handled", False):
                self._sync_main_key(config, settings, snapshot_reader() if snapshot_reader else snapshot,
                                    result, cancelled, time.time() if now is None else now,
                                    observation_started=started, progress=progress,
                                    snapshot_reader=snapshot_reader, config_reader=config_reader)
                if (result.get("post_switch") and not cancelled() and not run["manual_waiting"]()
                        and options(config_reader()) == settings):
                    keys = {str(item["id"]): item for item in self.api.keys()}
                    main = keys.get(str(settings["main_key_id"]), {})
                    test = keys.get(str(settings["key_id"]))
                    if test and str(main.get("group_id")) == str(result["main_group_id"]):
                        if run.get("id"):
                            self.store.finish_run(scope, run["id"], keys.values(),
                                                  {"main": result["main_message"], "test": result["message"]}, time.time())
                            run.pop("id")
                        live = snapshot_reader() if snapshot_reader else snapshot
                        self._ranked_quality(settings, live, result, self.store.state(scope), test, scope,
                                             time.time(), cancelled, False, progress, snapshot_reader,
                                             config_reader=config_reader, run=run)
        except (AutomationError, ValueError, TypeError, KeyError) as error:
            result["main_message"] = str(error) if isinstance(error, AutomationError) else "主 key 状态读取失败"
        scope = result.get("scope")
        if scope:
            try:
                decisions = self.store.decisions(scope, 1)
                result["decision"] = decisions[0] if decisions else None
                if settings["mode"] == "observe":
                    result["observation"] = self.store.observation_stats(
                        scope, self.store.state(scope).get("observation"))
            except (sqlite3.Error, OSError):
                result["history_error"] = "记录统计读取失败，请刷新重试"
        return result

    def _decision(self, scope, settings, status, current, target, reason, now, earliest=None, blockers=None,
                  action="switch", rollback_context=None, price_evidence=None):
        decision = {"at": now, "strategy": STRATEGY_VERSION, "mode": settings["mode"],
                    "main_group_id": current, "target_group_id": target,
                    "target": status.get("group_names", {}).get(str(target)) or str(target),
                    "model": status.get("probe_model", settings["model"]),
                    "reason": reason, "action": action, "earliest": earliest, "blockers": blockers or [],
                    "test_id": (status.get("last_test") or {}).get("id"),
                    "state": "active", "rank": status.get("recommended_rank"),
                    "selection_version": status.get("selection_version"),
                    "map_score_threshold": settings["map_score_threshold"],
                    "score_threshold": settings["score_threshold"], "score_policy": SCORE_POLICY_VERSION,
                    "expires": ((status.get("last_test") or {}).get("finished") or 0) + detection_interval(settings, status.get("calls_10m", 0)) * 60
                    if (status.get("last_test") or {}).get("finished") else None}
        if price_evidence is not None:
            decision["price_evidence"] = price_evidence
        if action == "switch" and status.get("standby_expires"):
            decision["expires"] = status["standby_expires"]
        decision.update(rollback_context or {})
        previous = self.store.decisions(scope, 1)
        def signature(row):
            fields = {key: value for key, value in row.items() if key not in (
                "at", "earliest", "id", "last_seen", "repeats", "simulation")}
            if isinstance(fields.get("price_evidence"), dict):
                # A refreshed timestamp alone does not change the recommendation.
                fields["price_evidence"] = {
                    key: value for key, value in fields["price_evidence"].items()
                    if key != "observed_at"
                }
            return fields

        if not previous or signature(previous[0]) != signature(decision):
            self.store.invalidate_decisions(scope, "新的决策已生成", now, "superseded")
            decision["id"] = self.store.record_decision(scope, decision)
        else:
            previous[0].update(last_seen=now, earliest=earliest,
                               repeats=previous[0].get("repeats", 1) + 1)
            self.store.touch_decision(previous[0])
            decision = previous[0]
        status["decision"] = decision
        return decision

    @staticmethod
    def _observation_configuration(settings):
        return {"strategy_version": STRATEGY_VERSION, **{field: settings.get(field) for field in (
            "main_key_id", "key_id", "model", "fingerprint_model", "effort", "protocol", "switch_strategy", "reference_model",
            "min_improvement_percent", "score_threshold", "map_score_threshold",
            "candidate_pool", "featured_providers",
            "cooldown_minutes", "low_interval_minutes", "normal_interval_minutes",
            "high_interval_minutes", "high_frequency_count", "rollback_enabled", "rollback_failures",
            "rollback_window_minutes", "rollback_error_types", "unstable_minutes")}}

    def _observation_session(self, state, settings, current, now, started=None):
        """Rebaseline simulated routing when real identity, binding or mode changes."""
        session = state.get("observation") or {}
        identity = str(settings["main_key_id"] or settings["key_id"])
        configuration = self._observation_configuration(settings)
        if settings["mode"] != "observe":
            state["observation_mode"] = settings["mode"]
            return None
        if (state.get("observation_mode") != "observe"
                or session.get("main_key_id") != identity
                or session.get("configuration") != configuration
                or str(session.get("actual_group_id")) != str(current)):
            session = {"started": now if started is None else started, "main_key_id": identity, "actual_group_id": current,
                       "configuration": configuration,
                       "group_id": current, "last_switch": state.get("main_last_switch", 0),
                       "switches": 0, "reversals": 0, "recommendation_changes": 0}
            state["observation"] = session
        state["observation_mode"] = "observe"
        return session

    def _simulate_switch(self, scope, state, session, decision, target, now):
        previous_target = session.get("recommended_group_id")
        if previous_target is not None and str(previous_target) != str(target):
            session["recommendation_changes"] += 1
        session["recommended_group_id"] = target
        if (not decision["blockers"] and (decision.get("expires") or 0) > now
                and str(session["group_id"]) != str(target)):
            previous = session["group_id"]
            if str(session.get("previous_group_id")) == str(target):
                session["reversals"] += 1
            session.update(group_id=target, previous_group_id=previous, last_switch=now,
                           switches=session["switches"] + 1)
            decision["simulation"] = {"at": now, "old_group_id": previous, "new_group_id": target}
            self.store.touch_decision(decision)
        self.store.save_state(scope, state)

    @staticmethod
    def _routing_identity(settings, main, test):
        identity = {field: settings.get(field) for field in (
            "model", "fingerprint_model", "effort", "protocol", "reference_model", "switch_strategy",
            "candidate_pool", "featured_providers", "score_threshold")}
        identity.update(strategy=STRATEGY_VERSION, review=REVIEW_VERSION, expected=quality_expected(settings),
                        main_id=str(main.get("id")), test_id=str(test.get("id")),
                        main_group=str(main.get("group_id")))
        for role, key in (("main", main), ("test", test)):
            identity[role + "_credential"] = hashlib.sha256(key.get("key", "").encode()).hexdigest()
        return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()

    def _main_baseline(self, scope, state, settings, main, now):
        main_id = str(main.get("id"))
        if state.get("main_key_id") != main_id:
            for field in ("main_group_id", "main_last_switch", "main_manual_until", "use_observation",
                          "routing_cycle", "routing_candidate", "main_health"):
                state.pop(field, None)
            state["main_key_id"] = main_id
        previous = state.get("main_group_id")
        if previous is not None and str(previous) != str(main.get("group_id")):
            for field in ("use_observation", "routing_cycle", "routing_candidate", "main_health"):
                state.pop(field, None)
            state.update(main_last_switch=now, main_manual_until=now + settings["cooldown_minutes"] * 60)
            self.store.invalidate_decisions(scope, "实际主分组已变化", now)
        state["main_group_id"] = main.get("group_id")

    @staticmethod
    def _snapshot_issue(snapshot, now, patrol=False):
        if not snapshot.get("success"):
            return "供应商列表读取失败"
        try:
            age = now - float(snapshot.get("fetched_at", 0))
        except (TypeError, ValueError, OverflowError):
            return "供应商指标时间无效"
        if not math.isfinite(age) or age < 0:
            return "供应商指标时间无效"
        if snapshot.get("stale") or age > 180:
            return "供应商指标已过期"
        ranges = (snapshot.get("provenance") or {}).get("ranges")
        missing = snapshot.get("missing_ranges") or (
            [item for item in ("1h", "6h", "24h", "7d") if item not in ranges]
            if ranges is not None else [])
        pending_codes = set(snapshot.get("pending_metric_codes") or [])
        pending_rows = [row for row in snapshot.get("monitored_providers", [])
                        if row.get("code") in pending_codes and row.get("metrics_pending")]
        has_attributed_pending = (
            ranges is not None
            and snapshot.get("warning") == "部分指标暂缺，等待刷新"
            and bool(pending_rows)
        )
        if (patrol and missing and set(missing) <= {"24h", "7d"}
                and {"1h", "6h"}.issubset(ranges or ())):
            return ""
        if missing and not has_attributed_pending:
            return f"供应商 {' / '.join(missing)} 指标暂缺"
        warning = snapshot.get("warning")
        if warning and not (warning == "部分指标暂缺，等待刷新" and has_attributed_pending):
            return "供应商指标待更新"
        return ""

    @staticmethod
    def _candidate_rows(snapshot, settings):
        monitored = [row for row in snapshot.get("monitored_providers", [])
                     if row.get("published_models") is None or settings["model"] in row["published_models"]]
        visible = {str(row.get("group_id")) for row in monitored}
        rows = snapshot.get("candidate_providers", snapshot.get("monitored_providers", []))
        featured = set(settings["featured_providers"])
        if settings["candidate_pool"] == "displayed":
            selected_codes = None
        elif settings["candidate_pool"] == "top10_featured":
            top_codes = {row.get("code") for row in monitored[:10]}
            selected_codes = featured | top_codes
        else:
            selected_codes = featured
        return [row for row in rows if str(row.get("group_id")) in visible
                and (selected_codes is None or row.get("code") in selected_codes)]

    def _coverage_candidate(self, snapshot, settings, scope, identity, now, main_group_id=None):
        pool_settings = {**settings, "candidate_pool": "top10_featured"}
        pool_snapshot = {**snapshot, "candidate_providers": snapshot.get("monitored_providers", [])}
        groups = {str(group["id"]): group for group in self.api.groups()}
        candidates = [row for row in self._candidate_rows(pool_snapshot, pool_settings)
                      if str(row.get("group_id")) in groups
                      and not self._group_excluded(snapshot, row.get("group_id"), row.get("code", ""))
                      and row.get("is_online") and not row.get("metrics_pending")
                      and not groups[str(row["group_id"])].get("claude_code_only")
                      and not groups[str(row["group_id"])].get("require_oauth_only")]
        latest_by_group = self.store.latest_automatic_tests(scope, settings, now)
        due = []
        standby_multiplier = None
        standby_evidence = None
        standby_code = None
        for rank, row in enumerate(candidates):
            evidence = latest_by_group.get(str(row["group_id"])) or {}
            try:
                finished = float(evidence.get("finished") or 0)
            except (TypeError, ValueError, OverflowError):
                finished = 0
            fresh = (evidence.get("identity") == identity and finished
                     and math.isfinite(finished) and 0 <= now - finished < COVERAGE_HOURS * 3600)
            if not fresh:
                due.append((finished if evidence.get("identity") == identity else 0, rank, row))
            if (standby_multiplier is None
                    and str(row.get("group_id")) != str(main_group_id)
                    and self._usable_standby(evidence, identity, settings, now)):
                multiplier = corrected_multiplier(row)
                multiplier = multiplier if multiplier is not None else math.nan
                if math.isfinite(multiplier) and multiplier > 0:
                    standby_multiplier = multiplier
                    standby_evidence = evidence
                    standby_code = row.get("code")
        if not due:
            return None, len(candidates), 0, (standby_code, standby_evidence) if standby_evidence else None
        due.sort(key=lambda item: (item[0] or 0, item[1]))
        if standby_multiplier is not None:
            cheaper_due = []
            for item in due:
                multiplier = corrected_multiplier(item[2])
                if multiplier is None:
                    continue
                if math.isfinite(multiplier) and 0 < multiplier < standby_multiplier:
                    cheaper_due.append((multiplier, item[0], item[1], item[2]))
            if cheaper_due:
                return (min(cheaper_due, key=lambda item: (item[0], item[1] or 0, item[2]))[3],
                        len(candidates), len(due),
                        (standby_code, standby_evidence) if standby_evidence else None)
        return due[0][2], len(candidates), len(due), (standby_code, standby_evidence) if standby_evidence else None

    @staticmethod
    def _price_comparison(snapshot, main_group, candidate, settings):
        main = next((row for row in snapshot.get("all_providers", [])
                     if str(row.get("group_id")) == str(main_group)), {})
        try:
            threshold = float(settings["min_improvement_percent"])
        except (ValueError, TypeError, OverflowError):
            threshold = None
        original = corrected_input_price(main)
        target = corrected_input_price(candidate)
        valid = (main.get("reference_model") == candidate.get("reference_model")
                 and original is not None and target is not None
                 and original > 0 and target > 0)
        improvement = (100 * (original - target) / original) if valid else None
        ranges = (snapshot.get("provenance") or {}).get("ranges")
        original_raw_ranges = main.get("effective_multiplier_by_range") or {}
        target_raw_ranges = candidate.get("effective_multiplier_by_range") or {}
        evidence = {
            "basis": "effective_input_price_per_million",
            "window": "1h",
            "observed_at": snapshot.get("fetched_at"),
            "available_windows": list(ranges) if isinstance(ranges, (list, tuple)) else [],
            "current": {
                "group_id": main.get("group_id"),
                "raw_multiplier": original_raw_ranges.get("1h", main.get("effective_multiplier")),
                "corrected_multiplier": corrected_multiplier(main),
                "reference_model": main.get("reference_model"),
                "raw_input_price_per_million": site_input_price(main),
                "input_price_per_million": original,
            },
            "target": {
                "group_id": candidate.get("group_id"),
                "raw_multiplier": target_raw_ranges.get("1h", candidate.get("effective_multiplier")),
                "corrected_multiplier": corrected_multiplier(candidate),
                "reference_model": candidate.get("reference_model"),
                "raw_input_price_per_million": site_input_price(candidate),
                "input_price_per_million": target,
            },
            "improvement_percent": improvement,
            "threshold_percent": threshold,
        }
        evidence["eligible"] = (valid and threshold is not None and math.isfinite(threshold)
                                 and improvement + 1e-9 >= threshold)
        return evidence

    @staticmethod
    def _cost_eligible(snapshot, main_group, candidate, settings):
        return AutomationEngine._price_comparison(snapshot, main_group, candidate, settings)["eligible"]

    @staticmethod
    def _fresh_evidence(evidence, settings, calls, now):
        minutes = detection_interval(settings, calls)
        checked = evidence.get("fingerprint_checked_at")
        if checked and calls >= settings["high_frequency_count"]:
            return (0 <= now - checked < minutes * 60
                    and AutomationEngine._valid_for(evidence, settings, minutes * 2, now))
        return AutomationEngine._valid_for(evidence, settings, minutes, now)

    @staticmethod
    def _fresh_standby(evidence, settings, now):
        return AutomationEngine._valid_for(evidence, settings, settings["patrol_result_ttl_minutes"], now)

    @staticmethod
    def _valid_for(evidence, settings, minutes, now):
        finished = evidence.get("finished") or 0
        try:
            expected = json.loads(evidence.get("expected") or "{}")
        except (ValueError, TypeError):
            return False
        if isinstance(expected, dict) and expected.get("single_task") in {name for name, _, _ in TASKS}:
            expected.pop("single_task")
        return bool(expected == quality_expected(settings) and finished
                    and 0 <= now - finished < minutes * 60)

    def _usable_standby(self, evidence, identity, settings, now):
        if self.fingerprint:
            sample = evidence.get("fingerprint") or {}
            requested = settings.get("fingerprint_model") or evidence.get("model")
            if sample.get("requested_model") != requested or (
                    fingerprint_match(sample) is not True and sample.get("in_reference") is not False):
                return False
        return (evidence.get("identity") == identity and evidence.get("status") == "passed"
                and evidence.get("score_review_current") and evidence.get("score_review_completed")
                and evidence.get("review_status", "passed") == "passed"
                and not evidence.get("superseded") and not evidence.get("payload_archived_at")
                and self._fresh_standby(evidence, settings, now))

    def _fresh_candidate(self, winner, settings, calls, now):
        evidence = winner.get("evidence") or {}
        if winner.get("standby"):
            return self._fresh_standby(evidence, settings, now)
        return self._fresh_evidence(evidence, settings, calls, now)

    def _candidate_still_passed(self, scope, evidence):
        # A manual recheck or a review can supersede the pass before promotion.
        current = self.store.latest(scope, evidence["group_id"], evidence["model"],
                                    evidence["effort"], summary=True)
        return bool(current and current["id"] == evidence["id"] and not current.get("payload_archived_at")
                    and current["status"] == "passed" and current.get("review_status", "passed") == "passed"
                    and current.get("score_review_current") and current.get("score_review_completed"))

    def _hydrate_routing(self, scope, state, settings, main, test, status, now):
        identity = self._routing_identity(settings, main, test)
        cycle = state.get("routing_cycle") or {}
        if cycle and cycle.get("identity") != identity:
            for field in ("routing_cycle", "routing_candidate", "main_health"):
                state.pop(field, None)
        health = state.get("main_health") or {}
        if health.get("identity") != identity or str(health.get("group_id")) != str(main.get("group_id")):
            health = {}
        calls = status.get("calls_10m", 0)
        if settings["quality_enabled"] and main.get("group_id") is not None:
            binding_model = state.get("probe_models", {}).get(str(main["group_id"])) or {}
            model = (binding_model.get("actual") if binding_model.get("requested") == settings["model"] else None)
            newer = self.store.latest_main_inconclusive(
                scope, main, test, model or settings["model"], settings["effort"],
                quality_expected(settings), identity, state.get("main_last_switch", 0), health.get("id"), now)
            if newer:
                health = {**newer, "retry_exhausted": False}
                state.pop("routing_candidate", None)
            if self._fresh_evidence(health, settings, calls, now):
                status.update(main_health=health, main_health_group_id=health["group_id"],
                              main_health_test_id=health["id"])
        winner = state.get("routing_candidate") or {}
        evidence = winner.get("evidence") or {}
        if (settings["quality_enabled"] and winner.get("identity") == identity
                and self._fresh_candidate(winner, settings, calls, now)):
            status.update(last_test=evidence, iq="passed", probe_model=evidence["model"],
                          recommended_rank=winner.get("rank"))
        return identity

    def _promote_main_health(self, state, status, evidence, settings, main, test):
        health = {**evidence, "identity": self._routing_identity(settings, main, test)}
        state["main_health"] = health
        state["routing_cycle"] = {"identity": health["identity"], "finished": evidence["finished"],
                                  "expected": json.dumps(quality_expected(settings))}
        status.update(main_health=health, main_health_group_id=main["group_id"],
                      main_health_test_id=health["id"],
                      next_test=evidence["finished"] + detection_interval(
                          settings, status.get("calls_10m", 0)) * 60)

    def _observe_usage(self, config, settings, snapshot, status, state, main, test,
                       scope, now, cancelled, snapshot_reader=None, config_reader=None):
        """Observe terminal requests and perform at most one verified fallback write."""
        if not callable(getattr(self.api, "usage_events", None)):
            return None
        observation = self.store.usage_observation(scope, main.get("id"))
        if not observation:
            return None
        rollback = observation.get("rollback")
        if observation.get("superseded") or observation.get("invalidated"):
            state.pop("use_observation", None)
            status.pop("use_observation", None)
            self.store.save_state(scope, state)
            return False
        if rollback:
            if str(main.get("group_id")) not in (str(observation["group_id"]), str(rollback["new_group"])):
                observation["invalidated"] = True
                self.store.save_usage_observation(scope, observation)
                state.pop("use_observation", None)
                status.pop("use_observation", None)
                self.store.save_state(scope, state)
                return False
            confirmed = rollback["status"] == "confirmed"
            unsent = rollback["status"] == "cancelled"
            fallback = observation.get("fallback") or {}
            if (confirmed and not state.get("main_health")
                    and str(main.get("group_id")) == str(fallback.get("group_id"))
                    and observation.get("identity") == self._routing_identity(
                        settings, {**main, "group_id": observation["group_id"]}, test)):
                evidence = self.store.latest(scope, main["group_id"], fallback.get("model", ""),
                                             fallback.get("effort", ""), quality_expected(settings), summary=True)
                if (evidence and evidence.get("status") == "passed"
                        and self._fresh_evidence(evidence, settings, status.get("calls_10m", 0), now)):
                    self._promote_main_health(state, status, evidence, settings, main, test)
            observation.update(state="rollback_confirmed" if confirmed else "rollback_cancelled" if unsent else "rollback_pending",
                               message="已回退并回读确认" if confirmed else "回退在发送前取消" if unsent else
                               "回退已提交，等待回读确认，不重复发送")
            state["use_observation"] = observation
            status["use_observation"] = dict(observation)
            self.store.save_state(scope, state)
            # An unconfirmed submission must not be overtaken by another automatic write.
            return not confirmed and not unsent
        identity = self._routing_identity(settings, main, test)
        if (observation.get("identity") != identity
                or str(observation["group_id"]) != str(main.get("group_id"))):
            observation["invalidated"] = True
            self.store.save_usage_observation(scope, observation)
            state.pop("use_observation", None)
            status.pop("use_observation", None)
            self.store.save_state(scope, state)
            return False
        if observation["switch_status"] != "confirmed":
            status["main_message"] = "自动切组尚未确认，等待回读"
            return True
        expired = now >= observation["started"] + settings["rollback_window_minutes"] * 60
        failure_policy = {field: settings[field] for field in (
            "rollback_error_types", "rollback_failures", "rollback_window_minutes")}
        if not expired and (now - observation.get("last_checked", 0) >= 60
                            or observation.get("failure_policy") != failure_policy):
            observation["last_checked"] = now
            try:
                events = self.api.usage_events(str(main["id"]), main["group_id"], observation["model"],
                                               observation["started"], cancelled=cancelled)
                if cancelled():
                    return True
                observation.pop("error", None)
                observation["failure_count"] = failure_streak(events, settings["rollback_error_types"])
                observation["failure_policy"] = failure_policy
                outputs = [event["at"] for event in events if event["outcome"] == "success"]
                if outputs:
                    observation.update(state="output_observed", observed_at=max(outputs))
                observation["message"] = (f"连续可归属失败 {observation['failure_count']}/{settings['rollback_failures']}"
                                          if any(event["outcome"] == "failed" for event in events) else
                                          "未读到明确失败状态，继续等待可归属证据")
            except AutomationError as error:
                observation["error"] = str(error)
            self.store.save_usage_observation(scope, observation)
        state["use_observation"] = observation
        status["use_observation"] = dict(observation)
        self.store.save_state(scope, state)
        if expired:
            observation.update(state="observation_finished", message="切后使用观察窗口已结束")
            self.store.save_usage_observation(scope, observation)
            status["use_observation"] = dict(observation)
            self.store.save_state(scope, state)
            return False
        if observation.get("error") or observation.get("failure_count", 0) < settings["rollback_failures"]:
            return False
        if not observation.get("quarantined_until"):
            observation["quarantined_until"] = now + settings["unstable_minutes"] * 60
            self.store.quarantine(scope, main["group_id"], observation["quarantined_until"])
        fallback = observation.get("fallback") or {}
        target = fallback.get("group_id")
        blockers = []
        fallback_blockers = []
        if not settings["rollback_enabled"]:
            blockers.append("失败回退已关闭")
        if settings["mode"] != "automatic":
            blockers.append("当前模式仅记录回退建议")
        if not settings["quality_enabled"]:
            blockers.append("质量检测已关闭")
        live = snapshot_reader() if snapshot_reader else snapshot
        current_settings = options(config_reader() if config_reader else config)
        row = next((row for row in self._candidate_rows(live, current_settings)
                    if str(row.get("group_id")) == str(target)), {})
        valid_list = not self._snapshot_issue(live, max(now, time.time()))
        if (not target or not valid_list or not row.get("is_online") or row.get("metrics_pending")
                or self._group_excluded(live, target, row.get("code", ""))
                or self.store.quarantine(scope, target) > now):
            fallback_blockers.append("备用分组缺失、已过期或不在当前允许池")
        evidence = self.store.latest(scope, target, fallback.get("model", ""), fallback.get("effort", ""),
                                     quality_expected(current_settings), summary=True) if target else None
        if (not evidence or evidence.get("status") != "passed"
                or not self._fresh_evidence(evidence, current_settings, status.get("calls_10m", 0), now)):
            fallback_blockers.append("备用分组缺少有效通过结果")
        keys = self.api.keys()
        current = next((key for key in keys if str(key["id"]) == str(main["id"])), {})
        current_test = next((key for key in keys if str(key["id"]) == str(settings["key_id"])), {})
        groups = {str(group["id"]): group for group in self.api.groups()}
        group = groups.get(str(target))
        if not group or group.get("claude_code_only") or group.get("require_oauth_only"):
            fallback_blockers.append("备用分组当前不可用")
        restrictions = current.get("model_restrictions") or []
        if restrictions and fallback.get("model") not in restrictions:
            fallback_blockers.append("主 key 无权使用备用模型")
        current_settings = options(config_reader() if config_reader else config)
        final_snapshot = snapshot_reader() if snapshot_reader else snapshot
        final_row = next((item for item in self._candidate_rows(final_snapshot, current_settings)
                          if str(item.get("group_id")) == str(target)), {})
        if (self._snapshot_issue(final_snapshot, max(now, time.time()))
                or not final_row.get("is_online") or final_row.get("metrics_pending")
                or self._group_excluded(final_snapshot, target, final_row.get("code", ""))
                or self.store.quarantine(scope, target) > time.time()):
            fallback_blockers.append("备用分组最新展示或资格已变化")
        if evidence and not self._fresh_evidence(evidence, current_settings, status.get("calls_10m", 0), time.time()):
            fallback_blockers.append("备用分组质量结果刚刚过期")
        if (current.get("status") not in (None, "active", "enabled", 1)
                or self._routing_identity(current_settings, current, current_test) != identity
                or current_settings["mode"] != "automatic"
                or not current_settings["enabled"] or not current_settings["quality_enabled"]
                or current_settings["rollback_enabled"] != settings["rollback_enabled"]
                or current_settings["rollback_error_types"] != settings["rollback_error_types"]
                or current_settings["rollback_failures"] != settings["rollback_failures"]
                or current_settings["rollback_window_minutes"] != settings["rollback_window_minutes"]):
            blockers.append("账号、分组、模式或规则已变化")
        blockers.extend(fallback_blockers)
        observation.update(state="rollback_recommended", blockers=blockers)
        self.store.save_usage_observation(scope, observation)
        status["use_observation"] = dict(observation)
        status["main_message"] = "切后失败回退 · " + (" · ".join(blockers) if blockers else "备用分组已核对")
        expires = observation["started"] + settings["rollback_window_minutes"] * 60
        if evidence:
            expires = min(expires, (evidence.get("finished") or 0) + detection_interval(
                settings, status.get("calls_10m", 0)) * 60)
        decision = self._decision(scope, current_settings, status, main["group_id"], target,
                                  "切后连续真实调用失败", now, now, blockers, action="rollback",
                                  rollback_context={"switch_id": observation["switch_id"],
                                      "test_id": (evidence or {}).get("id"),
                                      "expires": expires})
        if blockers or cancelled():
            # An unavailable fallback must not suppress the ordinary quality schedule.
            return not fallback_blockers or cancelled()
        reason = f"主 key · {current.get('name') or current['id']} · 切后连续失败一次回退"
        switch_id = self.store.claim_rollback(scope, observation, target, reason, now)
        if switch_id is None:
            status["main_message"] = "本轮回退已认领或有更新的切组操作，等待回读"
            return True
        # Keep the current verdict until the replacement binding has been confirmed.
        state.update(main_last_switch=now)
        for field in ("routing_candidate", "routing_cycle"):
            state.pop(field, None)
        self.store.save_state(scope, state)
        if cancelled():
            self.store.cancel_unsent_switch(scope, switch_id, time.time())
            status["main_message"] = "设置已变化，回退在发送前取消"
            return True
        try:
            verified = self._switch_and_readback(main["id"], target, protect_inflight=False)
            self.store.confirm_switch(scope, switch_id, time.time())
            self.store.invalidate_decisions(scope, "失败回退已回读确认", time.time(), "executed")
            state["main_group_id"] = target
            state.pop("main_health", None)
            if self._fresh_evidence(evidence, current_settings, status.get("calls_10m", 0), time.time()):
                self._promote_main_health(state, status, evidence, current_settings, verified, current_test)
            else:
                for field in ("main_health", "main_health_group_id", "main_health_test_id", "next_test"):
                    status.pop(field, None)
            info = self._public_key(verified)
            status.update(main_group=info["group"], main_group_id=target, main_message="失败回退已确认",
                          recent_switch={"at": now, "old_group": main["group_id"], "new_group": target,
                                         "status": "confirmed", "reason": reason, "key_id": str(main["id"]),
                                         "key_role": "main"})
            status["keys"] = [self._public_key(verified if str(key["id"]) == str(main["id"]) else key)
                              for key in keys]
        except AutomationError as error:
            status["main_message"] = str(error)
        state["use_observation"] = self.store.usage_observation(scope, main["id"])
        rollback = state["use_observation"].get("rollback") or {}
        state["use_observation"].update(
            state="rollback_confirmed" if rollback.get("status") == "confirmed" else "rollback_pending",
            message="已回退并回读确认" if rollback.get("status") == "confirmed" else "回退已提交，等待回读确认，不重复发送")
        status["use_observation"] = dict(state["use_observation"])
        self.store.save_state(scope, state)
        return True

    def _sync_main_key(self, config, settings, snapshot, status, cancelled, now,
                       observation_started=None, progress=None, snapshot_reader=None, config_reader=None):
        settings = options({**config, "aihub_automation": settings})
        keys = self.api.keys()
        public = [self._public_key(key) for key in keys]
        status["keys"] = public
        test = next((key for key in public if key["id"] == str(settings["key_id"])), None)
        main_id = str(settings["main_key_id"] or settings["key_id"])
        main = next((key for key in keys if str(key["id"]) == main_id), None)
        if test:
            status.update(test_key_name=test["name"], test_group=test["group"], test_group_id=test["group_id"])
        if not main:
            raise AutomationError("主 key 不存在，请重新选择")
        if main.get("status") not in (None, "active", "enabled", 1):
            raise AutomationError("主 key 已停用")
        info = self._public_key(main)
        status.update(main_key_id=main_id, main_key_name=info["name"],
                      main_group=info["group"], main_group_id=info["group_id"])
        scope = scope_for(settings, config.get("aihub_email", ""))
        state = self.store.state(scope)
        self._main_baseline(scope, state, settings, main, now)
        old_session = state.get("observation") or {}
        if old_session and (old_session.get("main_key_id") != main_id
                            or str(old_session.get("actual_group_id")) != str(main.get("group_id"))):
            self.store.archive_observation(scope, old_session, "实际主 key 或分组已变化", now)
            state.pop("observation", None)
        session = self._observation_session(state, settings, main.get("group_id"), now,
                                            observation_started)
        self.store.save_state(scope, state)
        raw_test = next((key for key in keys if str(key["id"]) == str(settings["key_id"])), {})
        managed_usage = self._observe_usage(config, settings, snapshot, status, state, main, raw_test,
                                            scope, now, cancelled, snapshot_reader, config_reader)
        if managed_usage:
            return
        usage_observation = state.get("use_observation")
        if managed_usage is None and usage_observation and str(usage_observation.get("group_id")) == str(main.get("group_id")):
            if (usage_observation.get("state") == "awaiting_usage"
                    and usage_observation.get("model")
                    and now - usage_observation.get("last_checked", 0) >= 60):
                usage_observation["last_checked"] = now
                try:
                    outputs = self.api.usage_outputs(main_id, main.get("group_id"),
                                                     usage_observation["model"], usage_observation["started"],
                                                     cancelled=cancelled)
                    usage_observation.pop("error", None)
                    if outputs:
                        usage_observation.update(state="output_observed", observed_at=max(row["at"] for row in outputs))
                except AutomationError as error:
                    usage_observation["error"] = str(error)
                self.store.save_state(scope, state)
            status["use_observation"] = dict(usage_observation)
        if main_id == str(settings["key_id"]):
            status["main_message"] = "主 key 与测试 key 共用，建议分别选择"
            return
        current_settings = options(config_reader() if config_reader else config)
        identity = self._routing_identity(current_settings, main, raw_test)
        winner = state.get("routing_candidate") or {}
        latest = winner.get("evidence") or {}
        health = status.get("main_health") or {}
        if settings["mode"] == "patrol":
            status["main_message"] = "巡查模式 · 仅检测候选分组"
            self._decision(scope, settings, status, main.get("group_id"), main.get("group_id"),
                           status["main_message"], now, action="wait")
            return
        if not winner:
            if (status.get("use_observation") or {}).get("state") == "rollback_recommended":
                return
            until = max(state.get("main_last_switch", 0) + settings["cooldown_minutes"] * 60,
                        state.get("main_manual_until", 0))
            blockers = ["冷却中"] if now < until else []
            known = self._fresh_evidence(health, settings, status.get("calls_10m", 0), now)
            verified = known and health.get("identity") == identity
            healthy = verified and health.get("status") in ("passed", "partial")
            status["main_message"] = (
                "当前主分组三次无法判断，等待通过检测的候选" if verified and health.get("retry_exhausted") else
                "当前主分组未通过，等待通过检测的候选" if verified and health.get("status") == "failed" else
                "当前主分组最近一次检测无法判断，等待有效结果" if known and health.get("status") == "inconclusive" else
                "主 key 冷却中" if blockers else
                "当前主分组已剔除，请选择池内分组" if status.get("main_scope") == "excluded" else
                "当前主分组在所选池外，等待池内合格候选" if status.get("main_scope") == "outside_pool" else
                "当前主分组质量正常，等待下次巡检" if healthy else
                "等待测试 key 获得有效通过结果")
            self._decision(scope, settings, status, main.get("group_id"), main.get("group_id"),
                           status["main_message"], now, max(now, until), blockers, action="keep" if healthy else "wait")
            return
        target = winner.get("target_group_id")
        candidate = next((row for row in self._candidate_rows(snapshot, current_settings)
                          if str(row.get("group_id")) == str(target)), {})
        eligible = (candidate.get("is_online") and not candidate.get("metrics_pending")
                    and self.store.quarantine(scope, target) <= now
                    and not self._group_excluded(snapshot, target, candidate.get("code", "")))
        if not eligible or self._snapshot_issue(snapshot, max(now, time.time())):
            status["main_message"] = "等待当前展示列表中的有效候选"
            self.store.invalidate_decisions(scope, "候选已移除或指标失效", now)
            return
        price_evidence = self._price_comparison(snapshot, main.get("group_id"), candidate, settings)
        if (not winner.get("manual") and not winner.get("emergency")
                and not price_evidence["eligible"]):
            status["main_message"] = "候选价格改善未达到门槛，保持当前分组"
            self._decision(scope, settings, status, main.get("group_id"), target,
                           status["main_message"], now,
                           blockers=["价格改善未达到门槛"], action="wait",
                           price_evidence=price_evidence)
            return
        if (not settings["quality_enabled"] or winner.get("identity") != identity
                or target is None or latest.get("status") != "passed"
                or str(latest.get("group_id")) != str(target) or not latest.get("finished")
                or latest.get("effort") != settings["effort"]
                or not self._fresh_candidate(winner, settings, status.get("calls_10m", 0), now)
                or (winner.get("emergency") and not self._candidate_still_passed(scope, latest))):
            status["main_message"] = "等待测试 key 获得有效通过结果"
            self.store.invalidate_decisions(scope, "质量结果过期或身份、模型、规则已变化", now)
            return
        status.update(last_test=latest, probe_model=latest["model"], recommended_rank=winner.get("rank"))
        if winner.get("standby"):
            status["standby_expires"] = latest["finished"] + settings["patrol_result_ttl_minutes"] * 60
        restrictions = main.get("model_restrictions") or []
        if restrictions and latest["model"] not in restrictions:
            status["main_message"] = "主 key 无权使用通过检测的模型"
            self.store.invalidate_decisions(scope, "主 key 模型权限不足", now)
            return
        if str(main.get("group_id")) == str(target) and (
                not session or str(session["group_id"]) == str(target)):
            status["main_message"] = "主 key 已在通过分组"
            decision = self._decision(scope, settings, status, target, target,
                                      "当前主分组通过，建议保持", now, now, action="keep")
            if session and not cancelled():
                self._simulate_switch(scope, state, session, decision, target, now)
            return
        last_switch = session["last_switch"] if session else state.get("main_last_switch", 0)
        until = max(last_switch + settings["cooldown_minutes"] * 60,
                    state.get("main_manual_until", 0))
        if winner.get("emergency"):
            until = 0
        if session and str(session["group_id"]) == str(target):
            until = 0
        blockers = (["冷却中"] if now < until else [])
        patrol_blockers = (["巡查模式仅检测候选，不切换主分组"]
                           if settings["mode"] == "patrol" else [])
        decision = self._decision(scope, settings, status, main.get("group_id"), target,
                                  "CC Switch 双窗成功率过低，主组不稳定" if winner.get("unstable") else
                                  "主分组确认降智，候选通过复核" if winner.get("emergency") else "候选通过质量复核",
                                  now, max(now, until), blockers + patrol_blockers,
                                  action="wait" if settings["mode"] == "patrol" else "switch",
                                  price_evidence=price_evidence)
        if progress:
            progress(dict(status))
        if settings["mode"] == "off":
            status["main_message"] = "自动切组已关闭 · 建议切换到 " + str(decision["target"])
            return
        if settings["mode"] == "patrol":
            status["main_message"] = "巡查模式 · 候选检测完成，主分组保持不变"
            return
        if settings.get("mode") == "observe":
            if not cancelled():
                self._simulate_switch(scope, state, session, decision, target, now)
            status["main_message"] = "观察模式 · 建议切换到 " + str(decision["target"])
            return
        if now < until:
            status.update(main_message="主 key 冷却中", main_unlock_at=until)
            return
        if cancelled():
            return
        live = snapshot_reader() if snapshot_reader else snapshot
        current_settings = options(config_reader() if config_reader else config)
        candidate = next((row for row in self._candidate_rows(live, current_settings)
                          if str(row.get("group_id")) == str(target)), {})
        live_price_evidence = self._price_comparison(live, main.get("group_id"), candidate, current_settings)
        if (not winner.get("manual") and not winner.get("emergency")
                and not live_price_evidence["eligible"]):
            status["main_message"] = "候选最新价格改善未达到门槛，保持当前分组"
            self._decision(scope, current_settings, status, main.get("group_id"), target,
                           status["main_message"], time.time(), blockers=["最新价格改善未达到门槛"],
                           action="wait", price_evidence=live_price_evidence)
            return
        if (self._snapshot_issue(live, max(now, time.time()))
                or not candidate.get("is_online") or candidate.get("metrics_pending")
                or self.store.quarantine(scope, target) > time.time()
                or self._group_excluded(live, target, candidate.get("code", ""))
                ):
            status["main_message"] = "候选展示或指标已变化，稍后重新核对"
            self.store.invalidate_decisions(scope, "候选展示或指标已变化", now)
            return
        final_keys = self.api.keys()
        current = next((key for key in final_keys if str(key["id"]) == main_id), {})
        final_test = next((key for key in final_keys if str(key["id"]) == str(settings["key_id"])), {})
        current_settings = options(config_reader() if config_reader else config)
        if (str(current.get("group_id")) != str(main.get("group_id"))
                or self._routing_identity(current_settings, current, final_test) != identity or cancelled()
                or current.get("status") not in (None, "active", "enabled", 1)
                or current_settings["mode"] != "automatic" or not current_settings["quality_enabled"]):
            status["main_message"] = "主 key 状态已变化，稍后重新核对"
            return
        if not self._fresh_candidate(winner, current_settings, status.get("calls_10m", 0), max(now, time.time())):
            status["main_message"] = "候选结果已过期，等待复测"
            self.store.invalidate_decisions(scope, status["main_message"], now)
            return
        restrictions = current.get("model_restrictions") or []
        if restrictions and latest["model"] not in restrictions:
            status["main_message"] = "主 key 无权使用通过检测的模型"
            self.store.invalidate_decisions(scope, "主 key 模型权限不足", now)
            return
        self._decision(scope, current_settings, status, main.get("group_id"), target,
                       "候选通过质量复核，即将切换", time.time(),
                       action="switch", price_evidence=live_price_evidence)
        action = "CC Switch 不稳定切组" if winner.get("unstable") else "测试通过后自动切组"
        reason = f"主 key · {info['name']} · {action}"
        fallback = (dict(health) if health.get("status") == "passed"
                    and str(health.get("group_id")) == str(main.get("group_id"))
                    and health.get("identity") == identity
                    and self._fresh_evidence(health, settings, status.get("calls_10m", 0), now) else None)
        observation = {"model": latest["model"], "fallback": fallback,
                       "decision_id": (status.get("decision") or {}).get("id"),
                       "price_evidence": live_price_evidence,
                       "identity": self._routing_identity(settings, {**current, "group_id": target}, final_test)}
        state["main_last_switch"] = now
        self.store.save_state(scope, state)
        verified = self._recorded_switch(scope, main_id, main.get("group_id"), target, reason, now,
                                         observation=observation, run_id=latest.get("run_id"), test_id=latest.get("id"),
                                         key_role="main", key_name=info["name"])
        state["main_group_id"] = target
        state.pop("routing_candidate", None)
        if status.get("high_monitor"):
            state.pop("main_health", None)
            state.pop("routing_cycle", None)
            for field in ("main_health", "main_health_group_id", "main_health_test_id", "standby_group", "unstable"):
                status.pop(field, None)
            status["post_switch"] = True
        else:
            self._promote_main_health(state, status, latest, settings, verified, raw_test)
        if winner.get("emergency"):
            self.store.quarantine(scope, main["group_id"], now + settings["unstable_minutes"] * 60)
        state["use_observation"] = self.store.usage_observation(scope, main_id)
        status["use_observation"] = dict(state["use_observation"])
        self.store.invalidate_decisions(scope, "主 key 已切换并回读确认", time.time(), "executed")
        self.store.save_state(scope, state)
        info = self._public_key(verified)
        status.update(main_group=info["group"], main_group_id=target, main_message="主 key 切组已确认",
                      recent_switch={"at": time.time(), "old_group": main.get("group_id"),
                                     "new_group": target, "status": "confirmed", "reason": reason,
                                     "key_id": str(main_id), "key_role": "main"})
        status["keys"] = [self._public_key(key) for key in self.api.keys()]

    def _tick_test(self, config, snapshot, cancelled=lambda: False, manual=False, now=None,
             progress=None, snapshot_reader=None, manual_group_id=None, config_reader=None, run=None,
             manual_current=False):
        now = time.time() if now is None else now
        settings = options(config)
        separate = bool(settings["main_key_id"] and str(settings["main_key_id"]) != str(settings["key_id"]))
        status = {**configured_key_status(config), "iq": "unknown",
                  "message": "自动管理未开启", "routing": "已关闭"}
        if cancelled():
            return status
        email = config.get("aihub_email", "")
        scope = scope_for(settings, email)
        status["scope"] = scope
        try:
            if settings["key_id"]:
                tests, switches = self.store.history(scope, 1, 1, summary=True)
                status["recent_test"] = tests[0] if tests else None
                status["recent_switch"] = switches[0] if switches else None
                status["recent_tests"], _ = self.store.history(scope, 100, 0, summary=True, since=now - 1800)
                status["group_names"] = self.store.group_names(scope)
                status["budget"] = self.store.budget(scope, settings, now)
        except (sqlite3.Error, OSError):
            status["message"] = "本地检测历史暂时不可读取"
            if settings["enabled"] and settings["auto_switch"]:
                status["routing"] = "暂不可用"
            return status
        if not settings["enabled"]:
            return status
        if settings["auto_switch"]:
            status["routing"] = "等待状态"
        if not settings["key_id"] or not settings["cc_provider_id"] or not settings["model"]:
            status["message"] = "请先选择密钥、CC Switch 配置和模型"
            return status
        try:
            password = self.password_reader(settings["base_url"], email) or config.get("aihub_password", "")
            identity = (settings["base_url"], email, password)
            if self.identity != identity:
                self.close()
                self.api = self.api_factory(*identity)
                self.identity = identity
            account_keys = self.api.keys()
            self.store.reconcile_switches(scope, account_keys, now)
            self.store.register_scopes(settings, email, [item["id"] for item in account_keys])
            status["keys"] = [self._public_key(item) for item in account_keys]
            main_id = str(settings["main_key_id"] or settings["key_id"])
            main_info = next((item for item in status["keys"] if item["id"] == main_id), None)
            if main_info:
                status.update(main_key_id=main_id, main_key_name=main_info["name"], main_group=main_info["group"],
                              main_group_id=main_info["group_id"])
            key = next((k for k in account_keys if str(k["id"]) == str(settings["key_id"])), None)
            if not key or key.get("status") not in (None, "active", "enabled", 1):
                raise AutomationError("目标 API 密钥不存在或已停用")
            group_id = key.get("group_id")
            if group_id is None:
                raise AutomationError("目标 API 密钥尚未绑定分组")
            secret = key.get("key", "")
            if not secret:
                raise AutomationError("所选 AIHub 密钥缺少可用的 API 凭据")
            restrictions = key.get("model_restrictions") or []
            if not self.fingerprint and restrictions and settings["model"] not in restrictions:
                raise AutomationError("目标模型不在这把密钥允许的模型范围内")
            activity = self.usage.activity(settings["cc_provider_id"], settings["cc_app_type"], now)
            state = self.store.state(scope)
            group_id = int(group_id)
            if state.get("group_id") != group_id:
                if state.get("group_id") is not None:
                    if not separate:
                        state["last_switch"] = now
                        state["manual_until"] = now + settings["cooldown_minutes"] * 60
                    state.pop("candidate", None)
                state["group_id"] = group_id
            high = activity["count_10m"] >= settings["high_frequency_count"]
            high_pause = False
            cooldown_until = max(state.get("last_switch", 0) + settings["cooldown_minutes"] * 60,
                                 state.get("manual_until", 0))
            frequency = "高频" if high else "普通" if activity["count_10m"] >= 5 else "低频"
            interval = detection_interval(settings, activity["count_10m"])
            main_key = next((item for item in account_keys if str(item["id"]) == main_id), {})
            active = activity["count_30m"] > 0 or int(main_key.get("current_concurrency") or 0) > 0
            group = key.get("group") or {}
            status.update({"current_group": group.get("public_code") or group.get("name") or str(group_id),
                           "test_key_name": key.get("name") or str(key["id"]),
                           "test_group": group.get("public_code") or group.get("name") or str(group_id),
                           "test_group_id": group_id,
                           "model": settings["model"], "effort": settings["effort"],
                           "activity": frequency if active else "空闲", "calls_10m": activity["count_10m"],
                           "high_pause": high_pause, "group_id": group_id})
            status["interval_minutes"] = interval
            status["selection_version"] = hashlib.sha256(json.dumps({
                "groups": [row.get("group_id") for row in self._candidate_rows(snapshot, settings)],
                "excluded": sorted(snapshot.get("excluded_codes") or []), "model": settings["model"],
                "pool": settings["candidate_pool"], "featured": settings["featured_providers"],
                "main_key": main_id, "test_key": str(settings["key_id"]),
                "map_score_threshold": settings["map_score_threshold"],
                "score_threshold": settings["score_threshold"], "score_policy": SCORE_POLICY_VERSION,
                "strategy": settings["switch_strategy"]}, sort_keys=True).encode()).hexdigest()[:16]
            names = {str(row["group_id"]): row["code"] for row in snapshot.get("all_providers", [])
                     if row.get("group_id") is not None and row.get("code")}
            names = {**status.get("group_names", {}), **names}
            for item in account_keys:
                nested = item.get("group") or {}
                label = nested.get("public_code") or nested.get("name")
                if label:
                    names[str(item.get("group_id"))] = label
            if now - self.group_catalog_at.get(scope, 0) >= 600:
                self.group_catalog_at[scope] = now
                try:
                    names.update({str(row["id"]): row.get("public_code") or row["name"]
                                  for row in self.api.groups() if row.get("id") is not None
                                  and (row.get("public_code") or row.get("name"))})
                except AutomationError:
                    pass
            changed_names = {key: name for key, name in names.items()
                             if status.get("group_names", {}).get(key) != name}
            if changed_names:
                status["group_names"] = self.store.group_names(scope, changed_names)
            status["keys"] = [self._public_key(item, names) for item in account_keys]
            for role, identity in (("main", main_id), ("test", str(settings["key_id"]))):
                binding = next((item for item in status["keys"] if item["id"] == identity), None)
                if binding:
                    status.update({role + "_key_name": binding["name"],
                                   role + "_group": binding["group"],
                                   role + "_group_id": binding["group_id"]})
            status["current_group"] = status["test_group"]
            if self.fingerprint and settings["quality_enabled"]:
                status["scheduled"] = True
                from core.aihub_scheduler import schedule
                schedule(self, config, settings, snapshot, status, state, main_key, key, scope, now,
                         cancelled, manual, progress, snapshot_reader, config_reader, run,
                         manual_group_id, manual_current, active)
                return status
            if manual_group_id is None and not manual_current:
                self._main_baseline(scope, state, settings, main_key, now)
                self._hydrate_routing(scope, state, settings, main_key, key, status, now)
                if not manual and settings["mode"] in ("observe", "automatic"):
                    read_health = getattr(self.usage, "health", None)
                    if callable(read_health):
                        health = read_health(settings["cc_provider_id"], settings["cc_app_type"],
                                             state.get("main_last_switch", 0), now)
                        if isinstance(health, dict):
                            status["usage_health"] = health
                            status["unstable"] = health.get("unstable") is True
                    status["high_monitor"] = high
                self.store.save_state(scope, state)
                if self._observe_usage(config, settings, snapshot, status, state, main_key, key,
                                       scope, now, cancelled, snapshot_reader, config_reader):
                    status["usage_action_handled"] = True
                    return status
            routing_cycle = state.get("routing_cycle") or {}
            main_health = status.get("main_health") or {}
            routing_identity = self._routing_identity(settings, main_key, key)
            cycle_fresh = (routing_cycle.get("identity") == routing_identity
                           and self._fresh_evidence(routing_cycle, settings, activity["count_10m"], now))
            health_fresh = (main_health.get("status") == "passed"
                            and self._fresh_evidence(main_health, settings, activity["count_10m"], now))
            # Revalidate an unfinished emergency decision before starting a new scan.
            pending = state.get("routing_candidate") or {}
            if (not manual and settings["mode"] == "automatic" and settings["quality_enabled"]
                    and pending.get("emergency") and pending.get("identity") == routing_identity
                    and self._fresh_candidate(pending, settings, activity["count_10m"], now)):
                target = pending["target_group_id"]
                row = next((item for item in self._candidate_rows(snapshot, settings)
                            if str(item.get("group_id")) == str(target)), None)
                if (row and row.get("is_online") and not row.get("metrics_pending")
                        and not self._group_excluded(snapshot, main_key.get("group_id"), status.get("main_group", ""))
                        and not self._group_excluded(snapshot, target, row.get("code", ""))
                        and self.store.quarantine(scope, target) <= now
                        and self._candidate_still_passed(scope, pending["evidence"])):
                    queued_health = state.get("main_health") or {}
                    if (queued_health.get("identity") == routing_identity
                            and (queued_health.get("status") == "failed" or queued_health.get("retry_exhausted"))):
                        status.update(main_health=queued_health, main_health_group_id=main_key["group_id"],
                                      main_health_test_id=queued_health["id"])
                    status.update(standby_group=row["code"], routing="核对备用组",
                                  message="优先处理待切换的备用组")
                    return status
                state.pop("routing_candidate", None)
                self.store.save_state(scope, state)
            if cycle_fresh:
                status.setdefault("next_test", routing_cycle["finished"] + detection_interval(
                    settings, activity["count_10m"]) * 60)
            coverage_ready = (
                settings["quality_enabled"] and separate and active and not manual
                and manual_group_id is None and not manual_current
                and settings["mode"] in ("automatic", "observe")
                and not status.get("unstable") and not status.get("post_switch")
                and not state.get("routing_candidate") and cycle_fresh and health_fresh
                and now >= (state.get("main_last_switch") or 0) + settings["normal_interval_minutes"] * 60
                and not int(key.get("current_concurrency") or 0)
            )
            if coverage_ready and not cancelled():
                coverage_row, coverage_total, coverage_pending, coverage_standby = self._coverage_candidate(
                    snapshot, settings, scope, routing_identity, now, main_key.get("group_id"))
                status.update(coverage_total=coverage_total, coverage_pending=coverage_pending,
                              coverage_ttl_hours=COVERAGE_HOURS)
                last_coverage_attempt = float(state.get("coverage_last_attempt") or 0)
                coverage_interval = min(30 * 60, COVERAGE_HOURS * 3600 / max(coverage_total, 1))
                coverage_due = last_coverage_attempt + coverage_interval
                main_due = routing_cycle.get("finished", now) + detection_interval(
                    settings, activity["count_10m"]) * 60
                if high and coverage_row and not coverage_standby:
                    status.update(message="高频备用组尚未建立，优先检测备用组",
                                  routing="优先建立备用组")
                    coverage_row = None
                if high and coverage_row and coverage_standby:
                    standby_code, standby_evidence = coverage_standby
                    standby_due = self._standby_due(state, standby_evidence, settings)
                    status.update(standby_group=standby_code, standby_last_test=standby_evidence)
                    if standby_due - now <= 60:
                        status.update(message="备用组检测即将到期，优先复测备用组",
                                      routing="等待备用组复测", next_test=standby_due)
                        coverage_row = None
                if coverage_row and now < coverage_due:
                    status.update(message="候选覆盖结果仍有效，等待下一覆盖时段",
                                  routing="等待覆盖检测", next_test=min(coverage_due, main_due))
                    coverage_row = None
                if coverage_row and main_due - now <= 60:
                    status.update(message="主分组检测即将到期，优先检测主分组",
                                  routing="等待主分组检测", next_test=main_due)
                    coverage_row = None
                if coverage_row:
                    self._ranked_quality(
                        settings, snapshot, status, state, key, scope, now, cancelled, manual,
                        progress, snapshot_reader, config_reader=config_reader, run=run,
                        coverage_scan=True, coverage_group_id=coverage_row["group_id"])
                    self.store.save_state(scope, state)
                    return status
            if (settings["quality_enabled"] and (active or manual or status.get("unstable"))
                    and (status.get("high_monitor") or status.get("unstable") or not int(key.get("current_concurrency") or 0))
                    and not cancelled()):
                self._ranked_quality(settings, snapshot, status, state, key, scope, now,
                                     cancelled, manual, progress, snapshot_reader, manual_group_id,
                                     config_reader=config_reader, run=run, manual_current=manual_current)
                self.store.save_state(scope, state)
                return status
            def test_allowed():
                live = snapshot_reader() if snapshot_reader else snapshot
                current_settings = options(config_reader()) if config_reader else settings
                return (current_settings["score_threshold"] == settings["score_threshold"]
                        and current_settings["map_score_threshold"] == settings["map_score_threshold"]
                        and not self._group_excluded(live, group_id, status["current_group"]))

            if not test_allowed():
                status.update(iq="unknown", last_test=None, next_test=None,
                              message="当前绑定分组已剔除，停止质量检测",
                              routing="当前分组已剔除")
                self.store.save_state(scope, state)
                return status
            probe_settings = self._probe_settings(settings, key, now, manual) if (
                settings["quality_enabled"] and (active or manual) and not cancelled()) else settings
            probe_model = probe_settings["model"]
            state.setdefault("probe_models", {})[str(group_id)] = {
                "requested": settings["model"], "actual": probe_model}
            status.update(probe_model=probe_model, test_probe_model=probe_model)
            latest = self.store.latest(scope, group_id, probe_model, settings["effort"], quality_expected(settings), summary=True)
            failure_delay = interval * 60
            latest_at = (latest.get("finished") or latest["started"]) if latest else 0
            due = (not latest or now - latest_at >= failure_delay)
            due = due and now - state.get("last_attempt", 0) >= min(interval * 60, 300)
            budget_message = ""
            if (settings["quality_enabled"] and (manual or (active and due))
                    and not int(key.get("current_concurrency") or 0)
                    and not cancelled() and test_allowed()):
                prompts = {name: prompt for name, _, prompt in TASKS}
                try:
                    run_id = self.store.start_run(scope, main_key, key, time.time(), manual)
                    status["run_id"] = run_id
                    if run is not None:
                        run.update(id=run_id, scope=scope, status=status)
                    test_id = self.store.reserve(scope, group_id, probe_settings, json.dumps(prompts, ensure_ascii=False),
                                                 quality_expected(settings), now, request_count=self._request_count(TASKS),
                                                 manual=manual, run_id=run_id)
                except AutomationError as error:
                    test_id = None
                    budget_message = str(error)
            else:
                test_id = None
            if test_id is not None:
                state["last_attempt"] = now
                self.store.save_state(scope, state)
                requested_items = probe_settings.get("probe_items")
                testing_items = ([name for name in ("fingerprint", "map", "skeleton")
                                  if name in requested_items] if isinstance(requested_items, list)
                                 else ["fingerprint", "map", "skeleton"])
                status.update(message="正在检测当前分组 · 指纹、地图和骨骼", testing_group=status["current_group"],
                              testing_group_id=group_id, testing_items=testing_items)
                if progress:
                    progress(dict(status))
                def save_partial(results):
                    self.store.save_partial(test_id, results)
                    returned = sum(name in results for name, _, _ in TASKS)
                    item_names = {"世界地图": "map", "人体骨架": "skeleton"}
                    status["testing_items"] = [item_names[name] for name, _, _ in TASKS
                                                if name not in results]
                    if (self.fingerprint and "_fingerprint" not in results
                            and "fingerprint" in testing_items):
                        status["testing_items"].insert(0, "fingerprint")
                    status["recent_tests"], _ = self.store.history(scope, 100, 0, summary=True, since=time.time() - 1800)
                    status["message"] = f"正在检测当前分组 · 已返回 {returned}/{len(TASKS)} 题"
                    if progress:
                        progress(dict(status))

                results, outcome, detail = self._run_benchmark(
                    probe_settings, key, (run or {}).get("probe_cancelled", cancelled), save_partial, test_allowed)
                self.store.finish(test_id, outcome, json.dumps(results, ensure_ascii=False), detail, time.time(),
                                  drawing_model=results.get("_review", {}).get("drawing_model"))
                status["budget"] = self.store.budget(scope, settings, now)
                probe_model = results.get("_review", {}).get("drawing_model", probe_model)
                latest = self.store.latest(scope, group_id, probe_model, settings["effort"], quality_expected(settings), summary=True)
                status["recent_tests"], _ = self.store.history(scope, 100, 0, summary=True, since=now - 1800)
                status["recent_test"] = status["recent_tests"][0] if status["recent_tests"] else latest
                latest_at = latest.get("finished") or latest["started"]
                status.pop("testing_group", None)
                status.pop("testing_group_id", None)
                status.pop("testing_items", None)
            fresh = latest and self._fresh_evidence(latest, settings, activity["count_10m"], time.time())
            iq = latest["status"] if fresh and settings["quality_enabled"] else "unknown"
            status["iq"] = iq if iq in ("passed", "failed", "partial") else "unknown"
            status["last_test"] = latest
            if fresh and not separate and settings["quality_enabled"]:
                status["direct_main_result"] = latest
            status["next_test"] = max(
                now, latest_at + failure_delay,
                state.get("last_attempt", 0) + min(interval * 60, 300),
            ) if active and latest else None
            status["message"] = "空闲，检测暂停" if not active else "监测中"
            if budget_message:
                status["message"] = budget_message
            if latest and latest["status"] == "inconclusive":
                status["detail"] = latest["detail"]
            if not test_allowed():
                status.update(iq="unknown", next_test=None, routing="当前分组已剔除",
                              message="当前绑定分组已剔除，停止质量检测")
                self.store.save_state(scope, state)
                return status
            if settings["mode"] == "observe":
                if int(key.get("current_concurrency") or 0) > 0:
                    status["routing"] = "有请求在处理"
                elif now < cooldown_until:
                    status.update(routing="冷却中", unlock_at=cooldown_until)
                elif not active:
                    status["routing"] = "空闲暂停"
                elif not manual and not cancelled():
                    self._observe_public_candidate(settings, snapshot, status, state, key, scope, now, cancelled)
            elif settings["auto_switch"]:
                if int(key.get("current_concurrency") or 0) > 0:
                    status["routing"] = "有请求在处理"
                elif now < cooldown_until:
                    status.update(routing="冷却中", unlock_at=cooldown_until)
                elif not active:
                    status["routing"] = "空闲暂停"
                elif not settings["quality_enabled"]:
                    status.update(routing="质量检测已关闭", message="等待有效质量检测结果后切组")
                else:
                    status["routing"] = "已解锁"
            if budget_message:
                status["message"] = budget_message
            self.store.save_state(scope, state)
        except (AutomationError, sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
            status["message"] = str(error) if isinstance(error, AutomationError) else "配置或调用记录暂时不可读取"
            if settings["auto_switch"]:
                status["routing"] = "暂不可用"
        return status

    def _probe_settings(self, settings, key, now, manual):
        if not self.uses_real_backend:
            return settings
        requested = settings.get("model")
        if not _supported_detection_model(requested):
            raise AutomationError("自动检测仅支持 gpt-6.2-sol 和 gpt-6.3 系列模型，请更新检测模型设置")
        identity = (settings["base_url"], key["id"], key["group_id"], key["key"])
        cached_identity, cached_at, models = self.model_catalog
        if manual or identity != cached_identity or now - cached_at >= 600:
            try:
                models = available_models(settings["base_url"], key["key"], self.api.session)
            except (requests.RequestException, ValueError, TypeError, KeyError):
                models = set()
            self.model_catalog = (identity, now, models)
        restrictions = key.get("model_restrictions") or []
        if models and requested not in models:
            raise AutomationError(f"检测模型 {requested} 当前不可用，请刷新模型列表并更新设置")
        if restrictions and requested not in restrictions:
            raise AutomationError("测试 key 无权使用当前检测模型")
        return settings

    @staticmethod
    def _group_excluded(snapshot, group_id, code=""):
        excluded = set(snapshot.get("excluded_codes") or [])
        if code in excluded:
            return True
        rows = snapshot.get("all_providers", []) + snapshot.get("monitored_providers", [])
        return any(str(row.get("group_id")) == str(group_id)
                   and (row.get("code") in excluded or row.get("is_excluded")) for row in rows)

    def _request_count(self, tasks):
        return len(tasks) + 1 + (SAMPLE_COUNT if self.fingerprint else 0)

    @staticmethod
    def _standby_due(state, evidence, settings):
        interval = settings["high_interval_minutes"] * 60
        checked = state.get("standby_fingerprint") or {}
        finished = evidence["finished"]
        sampled = checked["at"] if checked.get("test_id") == evidence["id"] else finished
        return min(sampled + interval, finished + 2 * interval,
                   finished + settings["patrol_result_ttl_minutes"] * 60)

    def _sample_high(self, scope, settings, key, run_id, cancelled, test_allowed, publish):
        """Reserve only the samples first. A drawing can extend the final sample round."""
        model = settings.get("fingerprint_model") or settings["model"]
        plan = {**settings, "model": model, "fingerprint_only": True}
        for attempt in (1, 2):
            publish("模型指纹" if attempt == 1 else "指纹不匹配，立即复测")
            test_id = self.store.reserve(scope, key["group_id"], plan, "{}", FINGERPRINT_PLAN,
                                         time.time(), request_count=SAMPLE_COUNT, run_id=run_id)
            results = {}
            try:
                results, _, detail = self._run_benchmark(plan, key, cancelled, test_allowed=test_allowed)
                sample = results["_fingerprint"]
                mismatch = fingerprint_match(sample) is False
                if (results["_review"].get("binding_unconfirmed") or sample.get("status") == "cancelled"
                        or sample.get("error_code") in BLOCKING_PROBE_ERRORS or cancelled()):
                    raise AutomationError(detail or "指纹采样已停止")
                if attempt == 2:
                    sample["rechecked"] = True
                if not mismatch or attempt == 2:
                    return test_id, sample
            except Exception:
                self._finish_sample(test_id, results.get("_fingerprint"), "指纹采样中止")
                raise
            self._finish_sample(test_id, sample, "指纹首次不匹配")

    def _finish_sample(self, test_id, sample, detail):
        answer = {"_fingerprint": sample} if sample else {}
        self.store.finish(test_id, "fingerprint", json.dumps(answer), detail, time.time())

    def _run_benchmark(self, settings, key, cancelled, save_partial=None, test_allowed=lambda: True,
                       review_started=None):
        # Locks are scoped to the selected API key, so independent groups can progress.
        with self._probe_lock(key["id"]):
            callback_refs = {id(value): value for value in settings.values() if callable(value)}
            run_settings = copy.deepcopy(settings, callback_refs)
            return self._run_locked_benchmark(run_settings, dict(key), cancelled,
                                              save_partial, test_allowed, review_started)

    def _run_locked_benchmark(self, settings, key, cancelled, save_partial, test_allowed, review_started):
        selected_task = settings.get("single_task")
        probe_items = settings.get("probe_items")
        selected_tasks = tuple(task for task in TASKS if task[0] == selected_task)
        if not selected_tasks:
            selected_tasks = TASKS
            selected_task = None
        if isinstance(probe_items, list):
            selected_names = {name for name in probe_items if name in ("map", "skeleton")}
            selected_tasks = tuple(task for task in TASKS
                                   if ("map" if task[0] == "世界地图" else "skeleton") in selected_names)
            selected_task = selected_tasks[0][0] if len(selected_tasks) == 1 else None
        review_only = settings.get("review_only")
        if isinstance(review_only, dict):
            review_names = {name for name, _, _ in TASKS if name in review_only}
            selected_tasks = tuple(task for task in TASKS if task[0] in review_names)
            selected_task = selected_tasks[0][0] if len(selected_tasks) == 1 else None
        results = {"_review": {"billing": "rejected", "status": "inconclusive"}}
        if selected_task:
            results["_review"]["single_task"] = selected_task
        group_id = key["group_id"]
        fingerprint_model = settings.get("fingerprint_model") or settings["model"]
        drawing_model = settings["model"]
        if self.uses_real_backend:
            for model in {drawing_model, fingerprint_model}:
                if not _supported_detection_model(model):
                    raise AutomationError("自动检测仅支持 gpt-6.2-sol 和 gpt-6.3 系列模型，请更新检测模型设置")
        if self.fingerprint and (not isinstance(probe_items, list) or "fingerprint" in probe_items):
            results["_fingerprint"] = {"status": "cancelled", "requested_model": fingerprint_model,
                                       "billings": ["rejected"] * SAMPLE_COUNT}

        def check_binding():
            if cancelled():
                raise AutomationError("检测已取消，保留已确认的检测结果")
            try:
                if not test_allowed():
                    raise AutomationError("本轮供应商已剔除，已返回图片保留，停止后续复核和切组")
                current = next((item for item in self.api.keys() if str(item["id"]) == str(key["id"])), {})
                if str(current.get("group_id")) != str(group_id) or current.get("key") != key["key"]:
                    raise AutomationError("分组或设置已变化，本轮结果不计入判断")
            except (AutomationError, requests.RequestException):
                # Cancellation after a confirmed mismatch does not invalidate the
                # key/group evidence. Only a failed binding read or changed identity
                # makes attribution uncertain.
                fingerprint = results.get("_fingerprint") or {}
                if cancelled() and (fingerprint.get("mismatch_notified")
                                    or fingerprint_match(fingerprint) is False):
                    raise
                results["_review"]["binding_unconfirmed"] = True
                raise

        def notify_mismatch():
            try:
                check_binding()
            except (AutomationError, requests.RequestException):
                return False
            settings.get("_on_mismatch", lambda: None)()
            return True

        def request_sample(prompt, index, remaining):
            # Loading a cold reference bank can outlast the initial binding check.
            before = time.monotonic()
            try:
                check_binding()
            except (AutomationError, requests.RequestException):
                raise ProbeError("采样前无法确认分组", rejected=True, code="cancelled") from None
            remaining -= time.monotonic() - before
            if remaining < 1:
                raise ProbeError("指纹采样超时", rejected=True, code="request_timeout")
            sample_settings = {**settings, "model": fingerprint_model, "effort": "low"}
            return self.probe(settings["base_url"], key["key"], sample_settings, prompt,
                              cancelled=cancelled, session=self.api.session, stage=f"指纹 {index}/{SAMPLE_COUNT}",
                              fingerprint_timeout=min(remaining, _probe_timeout(settings, "fingerprint")))

        def reserve_extra(count):
            reserve = settings.get("_reserve_extra")
            if reserve is None:
                raise AutomationError("未预留额外检测预算")
            reserve(count)
            return True

        def sample_fingerprint():
            if self.fingerprint is run_fingerprint:
                evidence = self.fingerprint(
                    request_sample, cancelled, model=fingerprint_model, parallel=True,
                    reserve_extra=reserve_extra, blocking_errors=BLOCKING_PROBE_ERRORS,
                    on_mismatch=notify_mismatch)
            else:
                evidence = self.fingerprint(request_sample, cancelled, model=fingerprint_model)
            return evidence, time.time()

        def draw(name, effort, prompt):
            output = ""
            stats = {}
            request_settings = {**settings, "model": drawing_model, "effort": effort}

            def request_drawing(stage, progress):
                if self.probe is run_probe:
                    with PreferredSiteSession("aihub") as session:
                        host = getattr(self.api.session, "active_host", None)
                        if host in session.site_hosts:
                            session.active_host = host
                        return self.probe(
                            settings["base_url"], key["key"], request_settings, prompt,
                            cancelled=cancelled, session=session, stage=stage,
                            stream_progress=progress,
                            timeout_seconds=_probe_timeout(
                                settings, "map" if name == "世界地图" else "skeleton"))
                return self.probe(settings["base_url"], key["key"], request_settings, prompt)

            try:
                output = request_drawing(name, stats)
                drawing = benchmark_image(output, name, cancelled=cancelled)
                result = {"svg": drawing, "effort": effort, "billing": "received"}
            except (ValueError, AutomationError, requests.RequestException) as error:
                transient_codes = {
                    "network_timeout", "request_timeout", "connection_error", "network_error",
                    "http_408", "http_429", "http_500", "http_502", "http_503", "http_504",
                    "rate_limit_exceeded", "upstream_error", "server_error",
                    "internal_server_error", "response_incomplete",
                }
                transient_transport_error = (
                    isinstance(error, ProbeError) and error.code in transient_codes
                    or isinstance(error, (requests.Timeout, requests.ConnectionError))
                )
                if (transient_transport_error and not cancelled()
                        and callable(settings.get("_reserve_extra"))):
                    first_billing = "rejected" if isinstance(error, ProbeError) and error.rejected else "unknown"
                    try:
                        reserve_extra(1)
                    except AutomationError:
                        pass
                    else:
                        retry_stats = {}
                        retry_output_received = False
                        try:
                            retry_output = request_drawing(name + "重试", retry_stats)
                            retry_output_received = True
                            retry_drawing = benchmark_image(retry_output, name, cancelled=cancelled)
                            result = {"retry_error": str(error), "retry_error_code": getattr(error, "code", ""),
                                      "effort": effort, "billing": first_billing,
                                      "svg": retry_drawing, "extra_billings": ["received"]}
                            if retry_stats:
                                result["retry_stream_progress"] = retry_stats
                            if stats:
                                result["stream_progress"] = stats
                            return result
                        except (ValueError, AutomationError, requests.RequestException) as retry_error:
                            retry_billing = ("received" if retry_output_received else
                                             "rejected" if isinstance(retry_error, ProbeError)
                                             and retry_error.rejected else "unknown")
                            result = {"error": str(retry_error), "effort": effort, "billing": first_billing,
                                      "error_code": getattr(retry_error, "code", ""),
                                      "extra_billings": [retry_billing]}
                            if stats:
                                result["stream_progress"] = stats
                            if retry_stats:
                                result["retry_stream_progress"] = retry_stats
                            return result
                message = "检测网络请求失败" if isinstance(error, requests.RequestException) else str(error)
                rejected = isinstance(error, ProbeError) and error.rejected
                result = {"error": message, "effort": effort,
                          "billing": "rejected" if rejected else "unknown"}
                if isinstance(error, ProbeError) and error.code:
                    result["error_code"] = error.code
                if isinstance(error, ValueError) and output:
                    result.update(billing="received", error_code=(error.code if isinstance(error, RenderError)
                                                                  else "drawing_format"))
                    LOG.warning("IQ drawing failed stage=%s model=%s code=%s",
                                name, settings["model"], result["error_code"])
                    correction_reserved = False
                    if not cancelled() and callable(settings.get("_reserve_extra")):
                        try:
                            reserve_extra(1)
                            correction_reserved = True
                        except AutomationError:
                            pass
                    if correction_reserved:
                        feedback = ("本机绘图执行失败，请检查输出代码并修复，严格输出完整且可渲染的"
                                    "指定尺寸PNG或有效SVG。执行错误为：" + str(error))
                        correction_stats = {}
                        correction_billing = "unknown"
                        try:
                            corrected = self.probe(
                                settings["base_url"], key["key"], request_settings, prompt,
                                cancelled=cancelled, session=self.api.session, stage=name + "纠错",
                                stream_progress=correction_stats,
                                timeout_seconds=_probe_timeout(settings, "correction"),
                                correction=(output, feedback)) if self.probe is run_probe else self.probe(
                                    settings["base_url"], key["key"], request_settings,
                                    prompt + "\n\n" + feedback + "\n" + str(error))
                            correction_billing = "received"
                            drawing = benchmark_image(corrected, name, cancelled=cancelled)
                            result = {"svg": drawing, "effort": effort, "billing": "received",
                                      "correction_billing": correction_billing}
                        except (ValueError, AutomationError, requests.RequestException) as correction_error:
                            correction_billing = (
                                "rejected" if isinstance(correction_error, ProbeError)
                                and correction_error.rejected else
                                "received" if isinstance(correction_error, ValueError) else "unknown")
                            result = {
                                "error": str(correction_error), "effort": effort, "billing": "received",
                                "correction_billing": correction_billing,
                                "error_code": getattr(correction_error, "code", ""),
                            }
                        if correction_stats:
                            result["correction_stream_progress"] = correction_stats
            if stats:
                result["stream_progress"] = stats
            return result

        try:
            check_binding()
            requested_fingerprint = isinstance(probe_items, list) and "fingerprint" in probe_items
            supplied_fingerprint = settings.get("sampled_fingerprint")
            if supplied_fingerprint:
                results["_fingerprint"] = supplied_fingerprint
            elif self.fingerprint and (not isinstance(probe_items, list) or requested_fingerprint):
                restrictions = key.get("model_restrictions") or []
                if restrictions and fingerprint_model not in restrictions:
                    fingerprint = {"status": "restricted", "billings": ["rejected"] * SAMPLE_COUNT}
                else:
                    fingerprint_future = ThreadPoolExecutor(max_workers=1, thread_name_prefix="iq-fingerprint")
                    fingerprint_job = fingerprint_future.submit(sample_fingerprint)
                    fingerprint = None
                if fingerprint is not None:
                    results["_fingerprint"] = fingerprint
            if isinstance(review_only, dict):
                for name, image in review_only.items():
                    if name in ("世界地图", "人体骨架") and isinstance(image, dict) and image.get("svg"):
                        results[name] = copy.deepcopy(image)
            elif selected_tasks:
                with ThreadPoolExecutor(max_workers=max(1, len(selected_tasks)),
                                        thread_name_prefix="iq-drawing") as executor:
                    futures = {executor.submit(draw, name, effort, prompt): name
                               for name, effort, prompt in selected_tasks}
                    for future in as_completed(futures):
                        name = futures[future]
                        results[name] = future.result()
                        if save_partial:
                            save_partial(results)
            if "fingerprint_future" in locals():
                fingerprint, sampled_at = fingerprint_job.result()
                fingerprint_future.shutdown(wait=True)
                fingerprint.update(requested_model=fingerprint_model, sampled_at=sampled_at)
                results["_fingerprint"] = fingerprint
                if results["_review"].get("binding_unconfirmed"):
                    raise AutomationError("指纹采样期间分组归属变化，停止检测")
                check_binding()
                if fingerprint["status"] == "cancelled":
                    raise AutomationError("指纹采样已取消，停止检测")
                if fingerprint.get("error_code") in BLOCKING_PROBE_ERRORS:
                    raise AutomationError("指纹请求被拒绝或已取消，停止本轮 · " + fingerprint["error_code"])
                LOG.info("IQ fingerprint model=%s status=%s valid=%s", fingerprint_model,
                         fingerprint["status"], fingerprint.get("used_outputs", 0))
                if settings.get("fingerprint_only"):
                    return results, "fingerprint", "指纹采样完成"
                if isinstance(probe_items, list) and requested_fingerprint and not selected_tasks:
                    return results, "fingerprint", "指纹采样完成"
                if (fingerprint_match(fingerprint) is False
                        and not fingerprint.get("mismatch_notified")):
                    if not notify_mismatch():
                        raise AutomationError("指纹确认不匹配前绑定校验失败")
                    results["_review"]["drawing_model"] = drawing_model
                if save_partial:
                    save_partial(results)
            check_binding()
        except (AutomationError, requests.RequestException) as error:
            if results.get("_fingerprint") and results["_review"].get("binding_unconfirmed"):
                results["_fingerprint"] = {"status": "unconfirmed", "requested_model": fingerprint_model,
                                           "billings": results["_fingerprint"]["billings"]}
            for pending, pending_effort, _ in selected_tasks:
                if pending not in results:
                    results[pending] = {"error": "发送前检查失败 · " + str(error),
                                        "effort": pending_effort, "billing": "rejected"}
            detail = str(error) if isinstance(error, AutomationError) else "分组或设置已变化，或无法复核归属"
            return results, "inconclusive", detail
        finally:
            if "fingerprint_future" in locals():
                fingerprint_future.shutdown(wait=True)
        readable = [name for name, _, _ in selected_tasks if results[name].get("svg")]
        if not readable:
            detail = " · ".join(f"{name} · {results[name]['error']}"
                                for name, _, _ in selected_tasks if "error" in results[name])
            return results, "inconclusive", "本轮未生成可复核图片 · " + detail
        try:
            check_binding()
            if review_started:
                review_started()
            results["_review"]["billing"] = "unknown"
            if self.reviewer is not None:
                review_model = "injected-reviewer"
                review_settings = None
            else:
                review_settings = self._probe_settings(
                    {**settings, "model": "gpt-6.2-sol", "effort": "low"}, key, time.time(), False)
                review_model = review_settings["model"]
                restrictions = key.get("model_restrictions") or []
                if restrictions and review_model not in restrictions:
                    raise ProbeError("测试 key 无权访问复核模型", rejected=True)
            review_attempt = 0
            while True:
                review_request_received = False
                try:
                    if self.reviewer is not None:
                        raw_verdicts = self.reviewer(settings, key, results)
                        review_request_received = True
                        verdicts = parse_review(json.dumps(raw_verdicts, ensure_ascii=False),
                                                readable, require_scores=True)
                    else:
                        probe_context = ({"cancelled": cancelled, "session": self.api.session,
                                          "stage": "独立看图复核",
                                          "stream_progress": results["_review"].setdefault("stream_progress", {}),
                                          "timeout_seconds": _probe_timeout(settings, "review")}
                                         if self.probe is run_probe else {})
                        output = self.probe(settings["base_url"], key["key"], review_settings,
                                            review_input(results, readable), **probe_context)
                        review_request_received = True
                        results["_review"]["billing"] = "received"
                        verdicts = parse_review(output, readable, require_scores=True)
                    attempt_billing = "received"
                    if review_attempt:
                        results["_review"].setdefault("extra_billings", []).append(attempt_billing)
                    break
                except (ValueError, TypeError, AutomationError, requests.RequestException) as review_error:
                    attempt_billing = ("rejected" if isinstance(review_error, ProbeError)
                                       and review_error.rejected else
                                       "received" if review_request_received else "unknown")
                    if review_attempt:
                        results["_review"].setdefault("extra_billings", []).append(attempt_billing)
                    else:
                        results["_review"]["billing"] = attempt_billing
                    if (review_attempt >= 2 or cancelled()
                            or not callable(settings.get("_reserve_extra"))):
                        raise
                    try:
                        reserve_extra(1)
                    except AutomationError:
                        raise review_error
                    review_attempt += 1
                    results["_review"]["stream_progress"] = {}
                    LOG.info("IQ review retry attempt=%d reason=%s", review_attempt,
                             type(review_error).__name__)
            check_binding()
            results["_review"].update(billing="received", model=review_model, effort="low", status="completed",
                                      version=REVIEW_VERSION, score_policy=SCORE_POLICY_VERSION,
                                      map_score_threshold=settings["map_score_threshold"],
                                      score_threshold=settings["score_threshold"], tasks=readable)
            if selected_task:
                results["_review"]["single_task"] = selected_task
            for name, verdict in verdicts.items():
                apply_review_verdict(results[name], verdict)
            assessment = score_assessment(results, settings["score_threshold"], review_completed=True,
                                          map_threshold=settings["map_score_threshold"])
            results["_review"]["text_outcome"] = aggregate_results(results)
            outcome = assessment["status"]
            detail = " · ".join(f"{name} {results[name].get('error') or results[name].get('reason', '暂无评分')}"
                                for name, _, _ in selected_tasks)
            return results, outcome, detail
        except (ValueError, TypeError, AutomationError, requests.RequestException) as error:
            if (isinstance(error, ProbeError) and error.rejected
                    and "review_attempt" not in locals()):
                results["_review"]["billing"] = "rejected"
            if results.get("_fingerprint") and results["_review"].get("binding_unconfirmed"):
                results["_fingerprint"] = {"status": "unconfirmed", "requested_model": fingerprint_model,
                                           "billings": results["_fingerprint"]["billings"]}
            results["_review"]["error"] = str(error) if not isinstance(error, requests.RequestException) else "复核网络请求失败"
            if isinstance(error, ProbeError) and error.code:
                results["_review"]["error_code"] = error.code
            assessment = score_assessment(results, settings["score_threshold"],
                                          map_threshold=settings["map_score_threshold"])
            return results, assessment["status"], "独立看图复核未完成 · " + results["_review"]["error"]

    def _ranked_quality(self, settings, snapshot, status, state, key, scope, now,
                        cancelled, manual, progress, snapshot_reader, manual_group_id=None, config_reader=None,
                        run=None, manual_current=False, coverage_scan=False, coverage_group_id=None):
        """Inspect the main binding or perform one isolated coverage check."""
        explicit = manual_group_id is not None
        original = dict(key)
        account_keys = self.api.keys()
        main_key_id = str(settings["main_key_id"] or settings["key_id"])
        main_key = next((item for item in account_keys if str(item["id"]) == main_key_id), {})
        main_id = main_key.get("group_id")
        if explicit and main_key_id != str(key["id"]):
            status["main_message"] = "手动检测指定分组，本轮仅操作测试 key"
        identity = self._routing_identity(settings, main_key, key)
        shared_read_only = main_key_id == str(key["id"]) and (
            settings.get("mode") in ("patrol", "observe")
            or (settings.get("mode") == "off" and not manual and not explicit))
        if shared_read_only:
            status["observation_notice"] = "共用 key，仅检测当前分组，其他候选等待独立测试 key"
        interval = detection_interval(settings, status.get("calls_10m", 0))
        cycle = state.get("routing_cycle") or {}
        patrol = settings["mode"] == "patrol" and not explicit and not manual_current
        high = bool(status.get("high_monitor"))
        unstable = bool(status.get("unstable"))
        health = status.get("main_health") or state.get("main_health") or {}
        health_fresh = bool(status.get("main_health")) and self._fresh_evidence(
            status["main_health"], settings, status.get("calls_10m", 0), now)
        emergency = unstable or (high and health_fresh
                                 and (health.get("status") == "failed" or health.get("retry_exhausted")))
        if (not coverage_scan and not manual and not patrol and not high and not unstable
                and cycle.get("identity") == identity
                and self._fresh_evidence(cycle, settings, status.get("calls_10m", 0), now)):
            status.update(message="监测中", routing="等待下次巡检", next_test=cycle["finished"] + interval * 60)
            return
        if not explicit and not manual_current:
            state.pop("routing_candidate", None)
            self.store.invalidate_decisions(scope, "开始新的巡检", now)
        groups = {str(group["id"]): group for group in self.api.groups()}
        candidate_snapshot = snapshot
        if coverage_scan:
            candidate_snapshot = {**snapshot, "candidate_providers": snapshot.get("monitored_providers", [])}
            settings_for_pool = {**settings, "candidate_pool": "top10_featured"}
        else:
            settings_for_pool = settings
        candidates = [row for row in self._candidate_rows(candidate_snapshot, settings_for_pool)
                      if str(row.get("group_id")) in groups
                      and not self._group_excluded(snapshot, row.get("group_id"), row.get("code", ""))
                      and row.get("is_online") and not row.get("metrics_pending")
                      and not groups[str(row["group_id"])].get("claude_code_only")
                      and not groups[str(row["group_id"])].get("require_oauth_only")]
        if explicit:
            candidates = [row for row in snapshot.get("all_providers", [])
                          if str(row.get("group_id")) == str(manual_group_id)
                          and str(manual_group_id) in groups
                          and not self._group_excluded(snapshot, manual_group_id, row.get("code", ""))]
        elif manual_current:
            current_group_id = str(key.get("group_id"))
            current_row = next((row for row in snapshot.get("all_providers", [])
                                if str(row.get("group_id")) == current_group_id), None)
            if current_row is None:
                group = key.get("group") or {}
                current_row = {"group_id": key.get("group_id"),
                               "code": group.get("public_code") or group.get("name") or current_group_id,
                               "is_online": True}
            candidates = [current_row] if current_group_id in groups else []
        elif not coverage_scan and not manual and not (patrol and not shared_read_only):
            name = status.get("group_names", {}).get(str(main_id), str(main_id))
            if self._group_excluded(snapshot, main_id, name):
                status.update(main_scope="excluded", iq="unknown", last_test=None,
                              message="当前主分组已剔除，停止自动检测", routing="当前主分组已剔除")
                return
            main_row = next((row for row in candidates if str(row["group_id"]) == str(main_id)), None)
            if main_row:
                candidates = [{**main_row, "main_inspection": True}] + [
                    row for row in candidates if str(row["group_id"]) != str(main_id)]
            else:
                status["main_scope"] = "outside_pool"
        if shared_read_only:
            candidates = [row for row in candidates if str(row["group_id"]) == str(key["group_id"])]
        if patrol:
            if not shared_read_only:
                candidates = [row for row in candidates if str(row["group_id"]) != str(main_id)]
            latest_by_group = self.store.latest_automatic_tests(scope, settings, now)
            ttl_seconds = settings["patrol_result_ttl_minutes"] * 60
            expiry = {str(row["group_id"]): (latest_by_group.get(str(row["group_id"])) or {}).get("finished", 0) + ttl_seconds
                      for row in candidates}
            candidates.sort(key=lambda row: expiry[str(row["group_id"])])
            if not manual:
                candidates = [row for row in candidates if expiry[str(row["group_id"])] <= now]
            status.update(patrol_total=len(expiry), patrol_pending=len(candidates))
            if not candidates:
                issue = self._snapshot_issue(snapshot, now, patrol=True)
                if issue or not expiry:
                    status.update(message=issue or "巡查池暂无可检测的分组", routing="等待有效候选")
                else:
                    status.update(message="巡查候选结果仍在有效期内，等待下次巡查",
                                  routing="等待候选结果过期", next_test=min(expiry.values()))
                return
        if coverage_scan:
            candidates = [row for row in candidates
                          if str(row.get("group_id")) == str(coverage_group_id)]
            if not candidates:
                status.update(message="6 小时覆盖候选已变化，等待下轮刷新", routing="等待覆盖候选")
                return
        standby = None
        if (high or unstable) and not coverage_scan:
            latest_by_group = self.store.latest_automatic_tests(scope, settings, now)
            for rank, row in enumerate(candidates, 1):
                target = row["group_id"]
                if str(target) == str(main_id) or self.store.quarantine(scope, target) > now:
                    continue
                evidence = latest_by_group.get(str(target), {})
                if self._usable_standby(evidence, identity, settings, now):
                    standby = {"identity": identity, "source_group_id": main_id, "target_group_id": target,
                               "evidence": evidence, "rank": rank, "emergency": True, "unstable": unstable,
                               "standby": True}
                    status["standby_group"] = row["code"]
                    break
            if high and standby and self.fingerprint and not emergency:
                # Ranking can change while the main and standby checks are both due.
                standby_id = str(standby["target_group_id"])
                candidates.sort(key=lambda row: (not row.get("main_inspection"),
                                                 str(row["group_id"]) != standby_id))
            if high and standby and not emergency and health_fresh and not status.get("post_switch"):
                main_due = min((health.get("fingerprint_checked_at") or health["finished"]) + interval * 60,
                               health["finished"] + 2 * interval * 60)
                standby_due = self._standby_due(state, standby["evidence"], settings)
                if now < min(main_due, standby_due):
                    status.update(message="高频监测中 · 备用组通过",
                                  routing="备用组有效", standby_group=next(
                                      (row["code"] for row in candidates
                                       if str(row.get("group_id")) == str(standby["target_group_id"])),
                                      status.get("standby_group")),
                                  standby_last_test=standby["evidence"], next_test=min(main_due, standby_due))
                    return
            if emergency and standby:
                state["routing_candidate"] = standby
                status.update(message="主分组不稳定，启用备用组" if unstable else "主分组降质，启用备用组",
                              routing="核对备用组", last_test=standby["evidence"])
                return
            if emergency or (health_fresh and health.get("status") in ("passed", "partial")
                             and not status.get("post_switch")):
                candidates = [row for row in candidates if not row.get("main_inspection")]
                if standby and not emergency:
                    if high:
                        standby_id = str(standby["target_group_id"])
                        candidates = [row for row in candidates
                                      if str(row.get("group_id")) == standby_id]
                    else:
                        status.update(message="监测中", routing="备用组有效", next_test=min(
                            health["finished"], standby["evidence"]["finished"]) + interval * 60)
                        return
            if not candidates:
                status.update(message="等待有效候选", routing="暂无可用备用组")
                return
        run_id = self.store.start_run(scope, main_key, key, time.time(), manual,
                                      main_health_identity=identity if not manual and not explicit else None)
        status["run_id"] = run_id
        if run is not None:
            run.update(id=run_id, scope=scope, status=status)
        selected = False
        attempted = False

        def publish(message):
            status["message"] = message
            status["budget"] = self.store.budget(scope, settings, time.time())
            status["recent_tests"], _ = self.store.history(scope, 100, 0, summary=True, since=time.time() - 1800)
            if status["recent_tests"]:
                status["recent_test"] = status["recent_tests"][0]
            if progress:
                progress(dict(status))

        def switch_to(target, name, restoring=False):
            nonlocal key
            if shared_read_only and str(target) != str(key["group_id"]):
                raise AutomationError("共用 key 仅检测当前分组，候选等待独立测试 key")
            if not restoring and cancelled():
                raise AutomationError("设置已变化，已停止顺序检测")
            activity = self.usage.activity(settings["cc_provider_id"], settings["cc_app_type"], time.time())
            account_keys = self.api.keys()
            current = next((item for item in account_keys if str(item["id"]) == str(key["id"])), {})
            main_key_id = str(settings["main_key_id"] or settings["key_id"])
            main_key = next((item for item in account_keys if str(item["id"]) == main_key_id), {})
            expected_main = {**main_key, "group_id": main_id} if main_key_id == str(key["id"]) else main_key
            current_settings = options(config_reader()) if config_reader else settings
            if not restoring and not explicit and self._routing_identity(current_settings, expected_main, current) != identity:
                raise AutomationError("主分组或密钥身份已变化，已停止顺序检测")
            active = activity["count_30m"] > 0 or int(main_key.get("current_concurrency") or 0) > 0
            frequency = "高频" if activity["count_10m"] >= settings["high_frequency_count"] else "普通" if activity["count_10m"] >= 5 else "低频"
            status.update(activity=frequency if active else "空闲", calls_10m=activity["count_10m"],
                          interval_minutes=detection_interval(settings, activity["count_10m"]))
            if not active and not manual and not restoring:
                raise AutomationError("近 30 分钟无调用，暂停后续检测")
            if (str(current.get("group_id")) != str(key["group_id"])
                    or current.get("key") != original["key"]):
                if restoring:
                    raise AutomationError("分组或密钥已被外部修改，暂停恢复")
                raise AutomationError("分组被外部修改，已停止顺序检测")
            separate = settings["main_key_id"] and str(settings["main_key_id"]) != str(settings["key_id"])
            if int(current.get("current_concurrency") or 0):
                raise AutomationError("请求处理中，等待完成后切组")
            if int(current["group_id"]) != int(target):
                at = time.time()
                until = max(state.get("last_switch", 0) + settings["cooldown_minutes"] * 60,
                            state.get("manual_until", 0), state.get("main_manual_until", 0))
                # Undo a confirmed temporary binding even during its cooldown.
                if not restoring and not separate and at < until:
                    raise AutomationError("主 key 冷却中，等待冷却结束后检测下一分组")
                if snapshot_reader and not restoring:
                    live = snapshot_reader()
                    current_settings = options(config_reader()) if config_reader else settings
                    if not explicit and self._routing_identity(current_settings, expected_main, current) != identity:
                        raise AutomationError("主分组或密钥身份已变化，已停止顺序检测")
                    if explicit:
                        rows = live.get("all_providers", [])
                    elif coverage_scan:
                        coverage_live = {**live, "candidate_providers": live.get("monitored_providers", [])}
                        rows = self._candidate_rows(
                            coverage_live, {**current_settings, "candidate_pool": "top10_featured"})
                    else:
                        rows = self._candidate_rows(live, current_settings)
                    visible = next((row for row in rows if str(row.get("group_id")) == str(target)
                                    and row.get("code") not in set(live.get("excluded_codes", []))), None)
                    if (self._snapshot_issue(live, max(now, time.time()), patrol=patrol)
                            or not visible or (not explicit and (
                                not visible.get("is_online") or visible.get("metrics_pending")))):
                        raise AutomationError("展示列表或指标已变化，暂停切组")
                at = time.time()
                action = "恢复扫描前绑定" if restoring else "按展示排名检测候选"
                role = "测试 key" if separate else "主／测试共用 key"
                reason = f"{role} · {key.get('name') or key['id']} · {action}"
                verified = self._recorded_switch(scope, key["id"], key["group_id"], target, reason, at,
                                                 run_id=run_id, key_role="test" if separate else "shared",
                                                 key_name=key.get("name") or str(key["id"]))
                status["recent_switch"] = {"at": at, "old_group": key["group_id"],
                                           "new_group": target, "status": "confirmed", "reason": reason,
                                           "key_role": "test" if separate else "shared",
                                           "key_id": str(key["id"])}
                key = verified
                state["group_id"] = int(target)
                if not separate:
                    state.update(last_switch=at, main_last_switch=at,
                                 main_manual_until=at + settings["cooldown_minutes"] * 60)
                    status.update(main_group=name, main_group_id=int(target))
                self.store.save_state(scope, state)
            status.update(current_group=name, group_id=int(target), iq="unknown", last_test=None,
                          test_group=name, test_group_id=int(target),
                          probe_model=settings["model"])

        try:
            if main_id is None and not explicit:
                raise AutomationError("主 key 当前分组待读取，暂停巡检")
            if not manual and not emergency and not high and status.get("main_scope") == "outside_pool":
                publish("当前主分组在所选池外，按池内排名检测候选")
                until = max(state.get("main_last_switch", 0) + settings["cooldown_minutes"] * 60,
                            state.get("main_manual_until", 0))
                if time.time() < until:
                    status.update(routing="主 key 冷却中", main_unlock_at=until,
                                  main_message="主分组在所选池外，冷却结束后检测池内候选")
                    return
            for index, row in enumerate(candidates, 1):
                if not manual and run and run["manual_waiting"]():
                    status.update(yielded=True, routing="手动检测优先")
                    publish("等待手动检测完成后继续巡检")
                    return
                if (not explicit and str(row.get("group_id")) != str(main_id)
                        and self.store.quarantine(scope, row.get("group_id")) > time.time()):
                    continue
                if cancelled():
                    raise AutomationError("设置已变化，已停止顺序检测")
                target = int(row["group_id"])
                inspecting_main = bool(row.get("main_inspection"))
                live = snapshot_reader() if snapshot_reader else snapshot
                if self._group_excluded(live, target, row["code"]):
                    if inspecting_main:
                        status.update(routing="当前主分组已剔除", main_message="主分组已剔除，无法判断质量")
                        break
                    continue
                issue = "" if manual_current else self._snapshot_issue(live, max(now, time.time()), patrol=patrol)
                if issue:
                    raise AutomationError(issue + "，等待刷新后继续扫描")
                current_settings = options(config_reader()) if config_reader else settings
                if explicit or manual_current:
                    live_rows = live.get("all_providers", [])
                elif coverage_scan:
                    coverage_live = {**live, "candidate_providers": live.get("monitored_providers", [])}
                    live_rows = self._candidate_rows(
                        coverage_live, {**current_settings, "candidate_pool": "top10_featured"})
                else:
                    live_rows = self._candidate_rows(live, current_settings)
                live_row = next((item for item in live_rows
                                 if str(item.get("group_id")) == str(target)), {})
                if manual_current and not live_row:
                    live_row = row
                if not live_row or (not explicit and not manual_current
                                    and (not live_row.get("is_online") or live_row.get("metrics_pending"))):
                    continue
                if not inspecting_main:
                    if (not manual and not high and not coverage_scan
                            and settings.get("mode") != "patrol" and not emergency
                            and not self._cost_eligible(live, main_id, live_row, settings)):
                        continue
                def test_allowed():
                    latest_snapshot = snapshot_reader() if snapshot_reader else snapshot
                    # Re-evaluate ranking and live metrics before the next candidate.
                    # A refresh cannot cancel this already attributed set of drawings.
                    return not self._group_excluded(latest_snapshot, target, row["code"])

                direct = high and inspecting_main
                if direct:
                    if (not main_key.get("key") or main_key.get("status") not in (None, "active", "enabled", 1)
                            or (main_key.get("model_restrictions") and settings["model"] not in main_key["model_restrictions"])):
                        raise AutomationError("主 key 不可用于当前模型检测")
                else:
                    switch_to(target, row["code"])
                probe_key = main_key if direct else key
                probe_settings = self._probe_settings(settings, probe_key, time.time(), manual)
                monitor = high and not coverage_scan and bool(self.fingerprint)
                existing = None
                if monitor and direct and not status.get("post_switch") and health.get("identity") == identity:
                    existing = health
                elif monitor and not direct and standby and str(standby["target_group_id"]) == str(target):
                    existing = standby["evidence"]
                    if not emergency and time.time() < self._standby_due(state, existing, settings):
                        selected = True
                        status.update(standby_group=row["code"], standby_last_test=existing,
                                      next_test=self._standby_due(state, existing, settings))
                        break
                single = high and (not self.fingerprint or (monitor and (direct or existing is not None)))
                sample_id = sample = None
                mismatch_confirmed = False
                sample_match = None
                if monitor:
                    status.update(testing_group=row["code"], testing_group_id=target, testing_main=inspecting_main,
                                  testing_items=["fingerprint"])
                    sample_id, sample = self._sample_high(
                        scope, probe_settings, probe_key, run_id, (run or {}).get("probe_cancelled", cancelled),
                        test_allowed, lambda label: publish(f"{row['code']} · {label}"))
                    attempted = True
                    sample_match = fingerprint_match(sample)
                    rechecked = sample.get("rechecked")
                    mismatch_confirmed = rechecked and sample_match is False
                    if cancelled() or not test_allowed():
                        self._finish_sample(sample_id, sample, "指纹完成，设置或分组已变化")
                        raise AutomationError("设置或分组已变化，停止本轮")
                    if rechecked:
                        probe_settings = {**probe_settings, "model": sample["requested_model"]}
                    if (sample_match is True and not rechecked and existing and existing.get("status") == "passed"
                            and self._valid_for(existing, settings, 2 * interval, time.time())
                            and (direct or self._fresh_standby(existing, settings, time.time()))):
                        self._finish_sample(sample_id, sample, "指纹通过")
                        checked = sample["sampled_at"]
                        if direct:
                            health = {**existing, "fingerprint_checked_at": checked}
                            state["main_health"] = health
                            status.update(main_health=health, main_health_group_id=target,
                                          main_health_test_id=health["id"])
                        else:
                            state["standby_fingerprint"] = {"test_id": existing["id"], "at": checked}
                            status.update(standby_group=row["code"], standby_last_test=existing)
                            selected = True
                        self.store.save_state(scope, state)
                        status.update(last_test=existing, iq="passed", routing="指纹通过")
                        publish(f"{row['code']} · 指纹通过 · 本轮仅采样")
                        if direct:
                            continue
                        break
                    if mismatch_confirmed and direct and standby:
                        self._finish_sample(sample_id, sample, "指纹连续两次不匹配")
                        health = {"identity": identity, "group_id": target, "status": "failed", "id": sample_id,
                                  "model": sample["requested_model"], "finished": sample["sampled_at"],
                                  "expected": json.dumps(quality_expected(settings)), "detail": "指纹连续两次不匹配"}
                        state.update(main_health=health, routing_candidate=standby)
                        status.update(main_health=health, main_health_group_id=target, main_health_test_id=sample_id,
                                      message=health["detail"], routing="指纹异常，启用备用组")
                        selected = True
                        break
                standby_cursors = state.setdefault("standby_task_indices", {})
                cursor = "main_task_index" if direct else str(target)
                start_task_index = (
                    state.get(cursor, 0) if direct else standby_cursors.get(cursor, state.get("standby_task_index", 0))
                ) % len(TASKS) if high else 0
                state.setdefault("probe_models", {})[str(target)] = {
                    "requested": settings["model"], "actual": probe_settings["model"]}
                status.update(probe_model=probe_settings["model"], test_probe_model=probe_settings["model"])
                attempts = MAIN_IQ_ATTEMPTS if inspecting_main else (1 if explicit else CANDIDATE_IQ_ATTEMPTS)
                retry_task = None
                unknown_count = 0
                # One failed drawing can add one confirmation attempt. Only unknowns exhaust the retry limit.
                max_attempts = attempts + int(sample_match is True)
                for attempt in range(1, max_attempts + 1):
                    if sample_id is None and (cancelled() or not test_allowed()):
                        raise AutomationError("设置或排除名单已变化，已停止检测")
                    if attempt > 1 and not direct:
                        switch_to(target, row["code"])
                    expected = quality_expected(settings)
                    tasks = TASKS
                    attempt_settings = probe_settings
                    if single:
                        task_index = retry_task if retry_task is not None else (start_task_index + attempt - 1) % len(TASKS)
                        tasks = (TASKS[task_index],)
                        expected["single_task"] = tasks[0][0]
                        attempt_settings = {**probe_settings, "single_task": tasks[0][0]}
                    started = time.time()
                    requests_needed = self._request_count(tasks)
                    if sample:
                        attempt_settings = {**attempt_settings, "sampled_fingerprint": sample}
                        requests_needed = len(tasks) + 1
                    try:
                        test_id = self.store.reserve(
                            scope, target, attempt_settings,
                            json.dumps({name: prompt for name, _, prompt in tasks}, ensure_ascii=False),
                            expected, started, request_count=requests_needed, manual=manual, run_id=run_id,
                            extend_id=sample_id)
                    except AutomationError:
                        if sample_id is not None:
                            self._finish_sample(sample_id, sample, "指纹完成，绘图预算不足")
                        raise
                    sample_id = None
                    if not coverage_scan:
                        state["last_attempt"] = started
                    else:
                        state["coverage_last_attempt"] = started
                    if single:
                        next_task_index = (task_index + 1) % len(TASKS)
                        if direct:
                            state[cursor] = next_task_index
                        else:
                            standby_cursors[cursor] = next_task_index
                            state["standby_task_index"] = next_task_index
                    self.store.save_state(scope, state)
                    item_names = {"世界地图": "map", "人体骨架": "skeleton"}
                    status.update(routing="检测当前主分组" if inspecting_main else "按排名检测",
                                  testing_rank=index, testing_main=inspecting_main,
                                  testing_group=row["code"], testing_group_id=int(target),
                                  testing_items=[item_names[task[0]] for task in tasks])
                    label = ("模型指纹" if self.fingerprint and not sample else
                             tasks[0][0] if single else "地图和骨架并行")
                    publish(f"{label} {row['code']} · 分组锁定 · 第 {attempt} 次")

                    def partial(results):
                        self.store.save_partial(test_id, results)
                        returned = sum(name in results for name, _, _ in tasks)
                        status["testing_items"] = [item_names[task[0]] for task in tasks
                                                    if task[0] not in results]
                        publish(f"正在检测 {row['code']} · 分组锁定 · 第 {attempt} 次 · 已返回 {returned}/{len(tasks)} 题")

                    results, outcome, detail = self._run_benchmark(
                        attempt_settings, probe_key, (run or {}).get("probe_cancelled", cancelled), partial, test_allowed,
                        review_started=lambda: publish(f"正在复核 {row['code']} · 分组锁定"))
                    actual_model = results.get("_review", {}).get("drawing_model", attempt_settings["model"])
                    self.store.finish(test_id, outcome, json.dumps(results, ensure_ascii=False), detail, time.time(),
                                      drawing_model=actual_model)
                    attempted = True
                    latest = self.store.latest(scope, target, actual_model, settings["effort"], expected, summary=True)
                    status.update(last_test=latest, iq=outcome)
                    for field in ("testing_group", "testing_group_id", "testing_main"):
                        status.pop(field, None)
                    status.pop("testing_items", None)
                    publish(f"{row['code']} · 第 {attempt} 次完成 · {detail}")
                    current_settings = options(config_reader()) if config_reader else settings
                    if not explicit and self._routing_identity(current_settings, main_key, key) != identity:
                        status["iq"] = "unknown"
                        raise AutomationError("选池或检测设置已变化，已返回结果保留，停止本轮选组")
                    if (results.get("_review") or {}).get("binding_unconfirmed"):
                        raise AutomationError("无法确认检测归属，暂停后续检测")
                    if monitor:
                        sample = {**sample, "reused": True}
                        if mismatch_confirmed:
                            outcome = "failed"
                            detail = "指纹连续两次不匹配"
                            break
                        if (outcome == "failed" and sample_match is True
                                and retry_task is None and attempt < max_attempts):
                            retry_task = task_index if single else 0
                            publish(f"{row['code']} · 指纹通过，立即复测未通过的大题")
                            continue
                    if outcome != "inconclusive":
                        break
                    if any(value.get("error_code") == "renderer_unavailable"
                           for value in results.values() if isinstance(value, dict)):
                        raise AutomationError("本机隔离绘图环境不可用，暂停后续付费检测")
                    errors = " ".join(str(value.get("error", "")) for value in results.values() if isinstance(value, dict))
                    blocked = any(value.get("error_code") in BLOCKING_PROBE_ERRORS
                        for value in results.values() if isinstance(value, dict))
                    if cancelled() or blocked or re.search(r"HTTP (401|403|429)\b|设置.*变化|分组.*变化|已剔除", errors):
                        raise AutomationError("凭据、限流或任务归属变化，暂停后续检测")
                    unknown_count += 1
                    if unknown_count >= attempts:
                        break
                if patrol:
                    expiry[str(target)] = latest["finished"] + ttl_seconds
                    status["patrol_pending"] = sum(at <= time.time() for at in expiry.values())
                if coverage_scan:
                    status.update(coverage_last_result=latest, coverage_group=row["code"],
                                  routing="覆盖检测完成")
                    publish(f"6 小时覆盖检测完成 · {row['code']} · {detail}")
                    break
                if manual_current:
                    selected = outcome == "passed"
                    status["routing"] = "当前分组检测通过" if selected else "当前分组检测完成"
                    publish(f"{row['code']} · {detail}")
                    break
                if inspecting_main:
                    confirmed_keys = {str(item["id"]): item for item in self.api.keys()}
                    confirmed_main = confirmed_keys.get(main_key_id, {})
                    confirmed_test = confirmed_keys.get(str(key["id"]), {})
                    confirmed = self._public_key(confirmed_main) if confirmed_main else {}
                    status.update(main_group=confirmed.get("group"), main_group_id=confirmed.get("group_id"))
                    current_settings = options(config_reader()) if config_reader else settings
                    if (cancelled() or not test_allowed()
                            or self._routing_identity(current_settings, confirmed_main, confirmed_test) != identity
                            or (not direct and str(confirmed_test.get("group_id")) != str(target))):
                        raise AutomationError("主分组、检测归属或设置已变化，已保存检测结果并停止巡检")
                    exhausted = outcome == "inconclusive" and unknown_count >= attempts
                    health = {**latest, "identity": identity, "retry_exhausted": exhausted,
                              "status": outcome, "detail": detail}
                    emergency = outcome == "failed" or exhausted or unstable
                    state["main_health"] = health
                    status.update(main_health=health, main_health_group_id=target, main_health_test_id=health["id"],
                                  main_message=("CC Switch 双窗成功率过低" if unstable else
                                                "当前主分组三次无法判断" if exhausted else
                                                "当前主分组未通过" if outcome == "failed" else "当前主分组质量正常"))
                    self.store.save_state(scope, state)
                    publish(f"主分组 {row['code']} 巡检完成 · {health['detail']}")
                    until = max(state.get("main_last_switch", 0) + settings["cooldown_minutes"] * 60,
                                state.get("main_manual_until", 0))
                    if emergency and standby and self._fresh_standby(standby["evidence"], settings, time.time()):
                        state["routing_candidate"] = standby
                        status["routing"] = "主分组异常，核对有效备用组"
                        selected = True
                        break
                    status.pop("standby_group", None)
                    if not high and not emergency and time.time() < until:
                        status.update(routing="主 key 冷却中", main_unlock_at=until)
                        break
                    continue
                if outcome == "passed" and settings.get("mode") == "patrol":
                    publish(f"巡查完成 {row['code']} · {detail}")
                    continue
                if (monitor and sample_match is not True and sample.get("in_reference") is not False):
                    publish(f"{row['code']} · 指纹未通过，暂不作为备用组")
                    continue
                if outcome == "passed" and test_allowed():
                    selected = True
                    if high and not emergency:
                        status.update(standby_group=row["code"], routing="备用组已通过")
                        publish(f"备用组 {row['code']} · {detail}")
                        break
                    status.update(recommended_rank=index, routing="已选择通过分组")
                    if not explicit:
                        state["routing_candidate"] = {
                            "identity": identity, "source_group_id": main_id, "target_group_id": target,
                            "evidence": latest, "emergency": emergency, "unstable": unstable, "manual": manual,
                            "standby": emergency and (high or unstable), "rank": index}
                        self.store.save_state(scope, state)
                    publish(f"已选择展示排名中首个通过的分组 · {row['code']}")
                    break
            if (not coverage_scan and not selected and not explicit and not manual_current
                    and settings.get("mode") != "patrol"):
                publish("当前展示候选均未获得通过结果，稍后重试")
        except AutomationError as error:
            publish(str(error))
            status["routing"] = "顺序检测暂停"
        finally:
            if (coverage_scan or not selected) and int(key["group_id"]) != int(original["group_id"]):
                try:
                    switch_to(original["group_id"], status.get("group_names", {}).get(str(original["group_id"]),
                              (original.get("group") or {}).get("public_code") or str(original["group_id"])), restoring=True)
                except AutomationError as error:
                    status["message"] += " · " + str(error)
            for field in ("testing_group", "testing_group_id", "testing_rank", "testing_main", "testing_items"):
                status.pop(field, None)
            try:
                actual_keys = self.api.keys()
                actual = next((item for item in actual_keys if str(item["id"]) == str(key["id"])), {})
                actual_id = actual.get("group_id")
                if actual_id is not None:
                    name = status.get("group_names", {}).get(str(actual_id)) or (actual.get("group") or {}).get("public_code") or str(actual_id)
                    state["group_id"] = int(actual_id)
                    binding_model = state.get("probe_models", {}).get(str(actual_id)) or {}
                    actual_model = (binding_model.get("actual")
                                    if binding_model.get("requested") == settings["model"] else None)
                    status.update(group_id=int(actual_id), current_group=name, test_group=name,
                                  test_group_id=int(actual_id), test_probe_model=actual_model or settings["model"])
                actual_main = next((item for item in actual_keys if str(item["id"]) == main_key_id), {})
                if actual_main.get("group_id") is not None:
                    info = self._public_key(actual_main)
                    status.update(main_group=info["group"], main_group_id=info["group_id"])
            except AutomationError:
                status.update(current_group="等待确认", group_id=None, test_group="等待确认",
                              test_group_id=None, main_group="等待确认", main_group_id=None)
            if patrol and expiry:
                status["next_test"] = max(time.time(), min(expiry.values()))
            elif coverage_scan and attempted:
                status["next_test"] = time.time() + min(
                    30 * 60, COVERAGE_HOURS * 3600 / max(int(status.get("coverage_total") or 1), 1))
            elif (not coverage_scan and not explicit and not manual_current
                  and attempted and not status.get("yielded") and not cancelled()):
                state["routing_cycle"] = {"identity": identity, "finished": time.time(),
                                          "expected": json.dumps(quality_expected(settings))}
                status["next_test"] = time.time() + detection_interval(settings, status.get("calls_10m", 0)) * 60
            if attempted and not coverage_scan:
                state["last_scan"] = time.time()
            self.store.save_state(scope, state)
            status["budget"] = self.store.budget(scope, settings, time.time())

    def _observe_public_candidate(self, settings, snapshot, status, state, key, scope, now, cancelled):
        fetched_at = snapshot.get("fetched_at", 0)
        issue = self._snapshot_issue(snapshot, max(now, time.time()))
        if issue:
            status.update(routing="等待供应商指标", message=issue + "，等待刷新后继续")
            return
        groups = {str(g["id"]): g for g in self.api.groups() if g.get("id") is not None}
        excluded = set(snapshot.get("excluded_codes") or [])
        candidates = []
        for row in self._candidate_rows(snapshot, settings):
            group_id = row.get("group_id")
            group = groups.get(str(group_id))
            if (not group or row.get("code") in excluded or not row.get("is_online")
                    or row.get("metrics_pending") or row.get("detection_status") != "passed"
                    or row.get("candy_status") == "wrong" or corrected_multiplier(row) is None
                    or (row.get("success_rate") or 0) < 80 or (row.get("cache_hit_val") or 0) < 80):
                continue
            if row.get("models") and settings["model"] not in row["models"]:
                continue
            if group.get("claude_code_only") or group.get("require_oauth_only"):
                continue
            local = self.store.latest(scope, group_id, settings["model"], settings["effort"], quality_expected(settings), summary=True)
            if local and local["status"] == "failed" and now - local["started"] < 3600:
                continue
            candidates.append(row)
        if not candidates:
            status.update(routing="等待候选", message="暂无合格候选分组")
            return
        winner = candidates[0]
        target = int(winner["group_id"])
        status["recommended_group"] = winner["code"]
        if str(target) == str(key.get("group_id")):
            state.pop("candidate", None)
            state["candidate_count"] = 0
            return
        current = next((r for r in snapshot.get("all_providers", [])
                        if str(r.get("group_id")) == str(key.get("group_id"))), None)
        if (current and current.get("is_online")
                and current.get("detection_status") == "passed" and current.get("candy_status") != "wrong"):
            comparison = self._price_comparison(snapshot, key.get("group_id"), winner, settings)
            if not comparison["eligible"] and status["iq"] != "failed":
                status["message"] = "候选收益不足，保持当前分组"
                self._decision(scope, settings, status, key.get("group_id"), target,
                               status["message"], now, blockers=["价格改善未达到门槛"],
                               action="keep", price_evidence=comparison)
                return
        if state.get("candidate") == target:
            if snapshot["fetched_at"] > state.get("candidate_snapshot", 0):
                state["candidate_count"] = state.get("candidate_count", 0) + 1
        else:
            state["candidate"] = target
            state["candidate_count"] = 1
        state["candidate_snapshot"] = snapshot["fetched_at"]
        if state["candidate_count"] < 2:
            status.update(routing="确认候选中", message="候选确认中（1/2）")
            return
        # Fail closed if user activity changed while requests were in flight.
        activity = self.usage.activity(settings["cc_provider_id"], settings["cc_app_type"], time.time())
        current_key = next((k for k in self.api.keys() if str(k["id"]) == str(key["id"])), {})
        if (cancelled() or time.time() - fetched_at > 180
                or int(current_key.get("current_concurrency") or 0) > 0
                or current_key.get("key") != key.get("key")
                or str(current_key.get("group_id")) != str(key.get("group_id"))):
            status.update(routing="暂缓切组", message="调用或分组状态已变化，延后切组")
            return
        self._decision(scope, settings, status, key["group_id"], target,
                       "候选连续两轮符合展示筛选条件，等待质量检测通过", now,
                       blockers=["候选质量尚未通过检测"], action="wait",
                       price_evidence=self._price_comparison(snapshot, key.get("group_id"), winner, settings))
        status.update(routing="观察模式", message="观察模式 · 候选待质量检测 · " + winner["code"])
