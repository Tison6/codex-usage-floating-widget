"""Stream a consistent, credential-free local archive of IQ and routing history."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import zipfile

from core.diagnostics import redact
from core.history_storage import StorageError
from core.aihub_quality import TASKS
from core.iq_result_summary import saved_result_summary


TABLE_FIELDS = {
    "tests": ("id", "scope", "group_id", "model", "effort", "started", "finished", "status",
              "reserved", "accounted", "detail", "manual", "pinned", "payload_archived_at", "run_id"),
    "iq_reviews": ("id", "test_id", "scope", "version", "started", "finished", "state",
                   "outcome", "detail", "model", "reserved", "accounted"),
    "switches": ("id", "scope", "at", "old_group", "new_group", "status", "reason",
                 "resolved_at", "rollback_of", "run_id", "test_id", "key_role", "key_name"),
    "routing_runs": ("id", "scope", "started", "finished", "updated"),
    "decisions": ("id", "scope", "at"),
    "observation_sessions": ("scope", "started"),
    "cost_observations": ("id", "scope", "at"),
}
DECISION_FIELDS = (
    "strategy", "mode", "main_group_id", "target_group_id", "target", "model", "reason",
    "action", "earliest", "blockers", "test_id", "state", "rank", "score_threshold", "map_score_threshold",
    "score_policy", "expires", "ended", "end_reason", "last_seen", "repeats",
    "rollback_of", "failure_count", "failure_types",
)
SESSION_FIELDS = (
    "started", "ended", "end_reason", "completed_tests", "passed_tests", "manual_tests",
    "conclusions", "estimated_cost", "duration_minutes",
)
VERDICT_FIELDS = ("status", "score", "reason", "evidence", "number")
COST_OBSERVATION_FIELDS = (
    "version", "source", "group_id", "group", "model", "candidate", "candidate_group_id",
    "sample_count", "excluded_count", "sample_start", "sample_end", "observed_average",
    "average_input_tokens", "average_output_tokens", "observed_cache_percent", "target_cache_percent",
    "old_steady_cost", "new_steady_cost", "saving_per_round", "rates_per_million", "scenarios",
    "missing", "assumptions", "main_key_ref", "reference_fetched_at", "reference_stale",
)


def clean_value(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: clean_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean_value(item) for item in value]
    return value


def json_object(value):
    try:
        result = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return result if isinstance(result, dict) else {}


def check_cancelled(cancelled):
    if cancelled.is_set():
        raise StorageError("历史导出已取消")


def same_file(left, right):
    if left.resolve() == right.resolve():
        return True
    return left.exists() and right.exists() and os.path.samefile(left, right)


def validate_export_destination(destination, database_paths):
    destination = Path(destination)
    for database in database_paths:
        for suffix in ("", "-wal", "-shm", "-journal"):
            if same_file(destination, Path(str(database) + suffix)):
                raise StorageError("请选择单独的归档文件，目标位置与历史数据库冲突")


def group_name(connection, tables, scope, group_id):
    if "group_names" not in tables or group_id is None:
        return None
    row = connection.execute(
        "SELECT name FROM group_names WHERE scope=? AND group_id=?", (scope, str(group_id))).fetchone()
    return row[0] if row else None


def history_rows(connection, tables, table, cancelled):
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    fields = [field for field in TABLE_FIELDS[table] if field in columns]
    extras = {"tests": ("answer",), "iq_reviews": ("verdicts",), "switches": ("key_id",),
              "decisions": ("payload",), "observation_sessions": ("payload",),
              "routing_runs": ("payload",), "cost_observations": ("payload",)}[table]
    fields.extend(field for field in extras if field in columns)
    order = "id" if "id" in columns else "scope,started"
    for row in connection.execute(f"SELECT {','.join(fields)} FROM {table} ORDER BY {order}"):
        check_cancelled(cancelled)
        record = dict(row)
        if table == "tests" and record.get("status") == "cleared":
            continue
        if table == "iq_reviews" and record.get("state") == "cleared":
            continue
        scope = record.get("scope")
        if table == "tests":
            record["results"] = saved_result_summary(connection, record["id"], record.pop("answer", None))
            record["group_name"] = group_name(connection, tables, scope, record.get("group_id"))
            record["summary_available"] = bool(record["results"])
        elif table == "iq_reviews":
            verdicts = json_object(record.pop("verdicts", None))
            record["verdicts"] = {
                name: {field: verdicts[name][field] for field in VERDICT_FIELDS if field in verdicts[name]}
                for name, _, _ in TASKS if isinstance(verdicts.get(name), dict)}
        elif table == "switches":
            key_id = record.pop("key_id", None)
            record["key_ref"] = hashlib.sha256(f"{scope}\n{key_id}".encode()).hexdigest() if key_id else None
            record["old_group_name"] = group_name(connection, tables, scope, record.get("old_group"))
            record["new_group_name"] = group_name(connection, tables, scope, record.get("new_group"))
        elif table == "routing_runs":
            payload = json_object(record.pop("payload", None))
            record.update({field: payload[field] for field in ("manual", "detail") if field in payload})
            record["roles"] = {}
            for role, identity in payload.get("roles", {}).items():
                key_id = identity.get("key_id")
                record["roles"][role] = {
                    "key_ref": hashlib.sha256(f"{scope}\n{key_id}".encode()).hexdigest() if key_id else None,
                    **{field: identity[field] for field in ("name", "before_group_id", "after_group_id") if field in identity}}
        else:
            payload = json_object(record.pop("payload", None))
            allowed = (COST_OBSERVATION_FIELDS if table == "cost_observations" else
                       DECISION_FIELDS if table == "decisions" else SESSION_FIELDS)
            record.update({field: payload[field] for field in allowed if field in payload})
        yield clean_value(record)


def export_iq_history(database_path, destination, cancelled):
    """Read one SQLite snapshot, writing only an atomically promoted ZIP archive."""
    check_cancelled(cancelled)
    database_path, destination = Path(database_path), Path(destination)
    if not database_path.is_file():
        raise StorageError("IQ 历史数据库尚未创建")
    temporary = None
    try:
        validate_export_destination(destination, [database_path])
        manifest = {
            "format": "desktop-widget-iq-history-v1", "schema_version": 1,
            "exported_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "time_unit": "unix_seconds", "entries": {}, "missing_tables": [],
            "contents": "IQ conclusions, scores, review versions, switches and observation decisions",
        }
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".widget-history-",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
        with closing(sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as connection:
            connection.row_factory = sqlite3.Row
            connection.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
            connection.execute("BEGIN")
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "tests" not in tables:
                raise StorageError("此数据库缺少 IQ 历史记录表")
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for table in TABLE_FIELDS:
                    check_cancelled(cancelled)
                    if table not in tables:
                        manifest["missing_tables"].append(table)
                        continue
                    filename = table + ".jsonl"
                    digest, count = hashlib.sha256(), 0
                    with archive.open(filename, "w", force_zip64=True) as output:
                        for record in history_rows(connection, tables, table, cancelled):
                            line = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
                            output.write(line)
                            digest.update(line)
                            count += 1
                    manifest["entries"][filename] = {"count": count, "sha256": digest.hexdigest()}
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        check_cancelled(cancelled)
        with temporary.open("r+b") as stream:
            os.fsync(stream.fileno())
        size = temporary.stat().st_size
        check_cancelled(cancelled)
        os.replace(temporary, destination)
        return {"path": str(destination), "bytes": size, "entries": manifest["entries"],
                "missing_tables": manifest["missing_tables"]}
    except (sqlite3.Error, OSError, ValueError, TypeError, zipfile.BadZipFile):
        check_cancelled(cancelled)
        raise StorageError("历史导出失败，请检查目标目录、可用空间和历史数据库后重试") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
