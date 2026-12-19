"""Inspect registered history stores, prune samples and manually compact files."""

from contextlib import closing
from datetime import datetime
import errno
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time

from core.iq_assets import remove_unused_assets
from core.gpu_history_archive import archive_gpu_samples
from core.iq_result_summary import initialize_result_summaries, result_summary


IQ_ELIGIBLE = (
    "SELECT id FROM tests WHERE started<? AND finished<? AND status!='running' AND pinned=0 "
    "AND payload_archived_at IS NULL AND (prompt IS NOT NULL OR answer IS NOT NULL)"
)
IQ_SOURCES = frozenset(("iq", "iq_auto", "iq_manual"))


def iq_eligible(key):
    source_filter = {"iq_auto": " AND manual=0", "iq_manual": " AND manual=1"}.get(key, "")
    return IQ_ELIGIBLE + source_filter


class StorageError(Exception):
    pass


class HistoryStorage:
    def __init__(self, metrics_path, gpu_path, iq_path):
        self.sources = {
            "metrics": (Path(metrics_path), "AIHub 指标", "metrics_history", "timestamp", True),
            "queries": (Path(metrics_path), "AIHub 查询记录", "query_observations", "timestamp", True),
            "gpu": (Path(gpu_path), "服务器占用", "gpu_history", "timestamp", False),
            "gpu_summary": (Path(gpu_path), "服务器小时汇总", "gpu_history_hourly", "last_timestamp", False),
            "iq": (Path(iq_path), "IQ 检测与图片", "tests", "started", True),
            "iq_auto": (Path(iq_path), "自动 IQ 检测与图片", "tests", "started", True),
            "iq_manual": (Path(iq_path), "手动 IQ 检测与图片", "tests", "started", True),
        }

    def _connect(self, path, write=False):
        mode = "rw" if write else "ro"
        return sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=3)

    def _file_bytes(self, path):
        size = path.stat().st_size
        for suffix in ("-wal", "-shm"):
            try:
                size += Path(str(path) + suffix).stat().st_size
            except FileNotFoundError:
                # Another connection may finish a checkpoint during inventory.
                pass
        return size

    def export_iq(self, destination, cancelled):
        from core.history_export import export_iq_history, validate_export_destination

        validate_export_destination(destination, [item[0] for item in self.sources.values()])
        return export_iq_history(self.sources["iq"][0], destination, cancelled)

    def compact(self, key, cancelled):
        """VACUUM one registered physical database, preserving all current tables."""
        if key not in self.sources:
            raise StorageError("此来源未注册，无法压缩数据库")
        if cancelled.is_set():
            raise StorageError("压缩已取消，原有记录已保留")
        path, label, *_ = self.sources[key]
        if not path.is_file():
            raise StorageError("数据库尚未创建，无法压缩")
        warning = ""
        try:
            path = path.resolve()
            shared = [source for source, item in self.sources.items() if item[0].resolve() == path]
            before = self._file_bytes(path)
            with closing(self._connect(path, write=True)) as connection:
                # Bound lock waits independently of the SQL progress callback.
                connection.execute("PRAGMA busy_timeout=200")
                connection.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
                try:
                    size = (connection.execute("PRAGMA page_count").fetchone()[0]
                            * connection.execute("PRAGMA page_size").fetchone()[0])
                    # SQLite may need two database sizes for its copy and journal.
                    required = 2 * max(size, path.stat().st_size)
                    if shutil.disk_usage(path.parent).free < required:
                        raise StorageError(f"磁盘空间不足，压缩需约 {required / 1048576:.2f} MB 可用空间；原有记录已保留")
                    if shutil.disk_usage(tempfile.gettempdir()).free < size:
                        raise StorageError("临时目录磁盘空间不足，无法压缩；原有记录已保留")
                    if cancelled.is_set():
                        raise StorageError("压缩已取消，原有记录已保留")
                    # SQLite owns the atomic rewrite and rollback. Never replace or
                    # unlink the original file, even when VACUUM is interrupted.
                    connection.execute("VACUUM")
                finally:
                    connection.set_progress_handler(None, 0)
                    if connection.in_transaction:
                        connection.rollback()
                # VACUUM has committed. A late cancellation must not report rollback.
                # WAL readers can defer returning disk space after a successful rewrite.
                try:
                    checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if checkpoint[0]:
                        warning = "压缩已完成，数据库日志仍被占用，部分空间待读写结束后释放。"
                except sqlite3.Error:
                    warning = "压缩已完成，数据库日志暂时无法收缩，请稍后刷新占用。"
        except (sqlite3.Error, OSError) as error:
            if cancelled.is_set():
                raise StorageError("压缩已取消，原有记录已保留") from None
            code = (getattr(error, "sqlite_errorcode", 0) or 0) & 0xff
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise StorageError("数据库正忙或已锁定，请等待当前读写结束后重试压缩；原有记录已保留") from None
            if (code == sqlite3.SQLITE_FULL or getattr(error, "errno", None) == errno.ENOSPC
                    or getattr(error, "winerror", None) == 112):
                raise StorageError("磁盘空间不足，压缩已停止；原有记录已保留") from None
            if code == sqlite3.SQLITE_INTERRUPT:
                raise StorageError("压缩已中断，原有记录已保留") from None
            raise StorageError("压缩失败，请检查数据库读写权限和可用空间后重试；原有记录已保留") from None
        try:
            after = self._file_bytes(path)
        except OSError:
            after = None
            warning = "压缩已完成，暂时无法读取文件大小，请稍后刷新占用。"
        released = max(0, before - after) if after is not None else None
        return {"key": key, "label": label, "path": str(path), "sources": shared,
                "before_bytes": before, "after_bytes": after, "released_bytes": released,
                "released": bool(released), "warning": warning}

    def _iq_summary(self, connection, cutoff, key="iq"):
        digest = hashlib.sha256()
        count, first, last, payload_bytes = 0, None, None, 0
        for row in connection.execute(
                "SELECT id,started,finished,status,prompt,answer FROM tests "
                "WHERE id IN (" + iq_eligible(key) + ") ORDER BY id", (cutoff, cutoff)):
            count += 1
            first = row[1] if first is None else min(first, row[1])
            last = row[1] if last is None else max(last, row[1])
            payload_bytes += sum(len((value or "").encode("utf-8")) for value in row[4:])
            digest.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        has_assets = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='iq_asset_refs'").fetchone()
        if has_assets:
            # Shared drawings count only when every referencing record will be archived.
            rows = connection.execute(
                "WITH eligible AS (" + iq_eligible(key) + ") "
                "SELECT r.test_id,r.path,r.digest,length(CAST(a.content AS BLOB)),"
                "NOT EXISTS (SELECT 1 FROM iq_asset_refs kept WHERE kept.digest=r.digest "
                "AND kept.test_id NOT IN (SELECT id FROM eligible)) "
                "FROM iq_asset_refs r JOIN iq_assets a ON a.digest=r.digest "
                "WHERE r.test_id IN (SELECT id FROM eligible) ORDER BY r.test_id,r.path",
                (cutoff, cutoff))
            counted = set()
            for row in rows:
                digest.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                if row[4] and row[2] not in counted:
                    payload_bytes += row[3]
                    counted.add(row[2])
        return count, first, last, digest.hexdigest(), payload_bytes

    def inspect(self):
        result = []
        for key, (path, label, table, column, numeric) in self.sources.items():
            item = {"key": key, "label": label, "path": str(path), "exists": path.is_file()}
            if not item["exists"]:
                result.append(item)
                continue
            try:
                item["bytes"] = self._file_bytes(path)
                with closing(self._connect(path)) as connection:
                    if key == "gpu_summary" and not connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_history_hourly'").fetchone():
                        item.update(count=0, first=None, last=None, numeric=False, reusable_bytes=0)
                        result.append(item)
                        continue
                    source_filter = {"iq_auto": " WHERE manual=0", "iq_manual": " WHERE manual=1"}.get(key, "")
                    if key in IQ_SOURCES and any(row[1] == "status" for row in connection.execute("PRAGMA table_info(tests)")):
                        source_filter += (" AND " if source_filter else " WHERE ") + "status!='cleared'"
                    row = connection.execute(
                        f"SELECT count(*), min({column}), max({column}) FROM {table}" + source_filter).fetchone()
                    item.update(count=row[0], first=row[1], last=row[2], numeric=numeric)
                    item["reusable_bytes"] = (connection.execute("PRAGMA freelist_count").fetchone()[0]
                                              * connection.execute("PRAGMA page_size").fetchone()[0])
                    audit = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_cleanup_audit'").fetchone()
                    if audit:
                        item["last_cleanup"] = connection.execute(
                            "SELECT max(completed_at) FROM history_cleanup_audit WHERE source=?", (key,)).fetchone()[0]
            except (sqlite3.Error, OSError):
                item["error"] = "无法读取，请稍后重试"
            result.append(item)
        return result

    def preview(self, key, days, now=None, cancelled=None):
        if key not in self.sources:
            raise StorageError("此类记录暂不支持清理")
        if not isinstance(days, int) or days < 1:
            raise StorageError("至少保留一天历史")
        path, label, table, column, numeric = self.sources[key]
        cutoff = (time.time() if now is None else now) - days * 86400
        if not numeric:
            cutoff = datetime.fromtimestamp(cutoff).replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")
        try:
            with closing(self._connect(path)) as connection:
                if cancelled is not None:
                    connection.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
                if key == "gpu_summary" and not connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpu_history_hourly'").fetchone():
                    return {"key": key, "label": label, "cutoff": cutoff, "count": 0,
                            "first": None, "last": None, "numeric": False, "days": days}
                if key in IQ_SOURCES:
                    count, first, last, fingerprint, payload_bytes = self._iq_summary(connection, cutoff, key)
                    return {"key": key, "label": label, "cutoff": cutoff, "count": count,
                            "first": first, "last": last, "numeric": True, "days": days,
                            "fingerprint": fingerprint, "payload_bytes": payload_bytes}
                count, first, last = connection.execute(
                    f"SELECT count(*), min({column}), max({column}) FROM {table} WHERE {column} < ?",
                    (cutoff,)).fetchone()
                fingerprint = self._gpu_fingerprint(connection, cutoff) if key == "gpu" else None
        except sqlite3.Error:
            if cancelled is not None and cancelled.is_set():
                raise StorageError("预览已取消") from None
            raise StorageError("预览失败，历史库可能正在使用，请稍后重试") from None
        return {"key": key, "label": label, "cutoff": cutoff, "count": count,
                "first": first, "last": last, "numeric": numeric, "days": days,
                "fingerprint": fingerprint}

    def _gpu_fingerprint(self, connection, cutoff):
        digest = hashlib.sha256()
        for row in connection.execute(
                "SELECT * FROM gpu_history WHERE timestamp<? ORDER BY rowid", (cutoff,)):
            digest.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        return digest.hexdigest()

    def clean(self, preview, cancelled):
        # Reuse the preview cutoff with registered table and column names only.
        key = preview.get("key")
        if key not in self.sources:
            raise StorageError("此类记录暂不支持清理")
        required = {"cutoff", "count", "first", "last", "days"}
        if key in IQ_SOURCES:
            required.update(("fingerprint", "payload_bytes"))
        if key == "gpu":
            required.add("fingerprint")
        if not required.issubset(preview):
            raise StorageError("请先预览需要清理的记录")
        path, label, table, column, numeric = self.sources[key]
        if cancelled.is_set():
            raise StorageError("清理已取消")
        try:
            with closing(self._connect(path, write=True)) as connection:
                connection.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    if key in IQ_SOURCES:
                        current = self._iq_summary(connection, preview["cutoff"], key)
                        expected = (preview["count"], preview["first"], preview["last"],
                                    preview["fingerprint"], preview["payload_bytes"])
                        if current != expected:
                            raise StorageError("历史数据已变化，请重新预览后清理")
                        initialize_result_summaries(connection)
                        for test_id, answer in connection.execute(
                                "SELECT id,answer FROM tests WHERE id IN (" + iq_eligible(key) + ")",
                                (preview["cutoff"], preview["cutoff"])):
                            connection.execute(
                                "INSERT OR REPLACE INTO iq_result_summaries VALUES (?,1,?)",
                                (test_id, json.dumps(result_summary(answer), ensure_ascii=False)))
                        has_assets = connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='iq_asset_refs'").fetchone()
                        if has_assets:
                            connection.execute(
                                "DELETE FROM iq_asset_refs WHERE test_id IN (" + iq_eligible(key) + ")",
                                (preview["cutoff"], preview["cutoff"]))
                            remove_unused_assets(connection)
                        connection.execute(
                            "UPDATE tests SET prompt=NULL,answer=NULL,payload_archived_at=? "
                            "WHERE id IN (" + iq_eligible(key) + ")",
                            (time.time(), preview["cutoff"], preview["cutoff"]))
                        count, first, last = current[:3]
                    else:
                        count, first, last = connection.execute(
                            f"SELECT count(*), min({column}), max({column}) FROM {table} WHERE {column} < ?",
                            (preview["cutoff"],)).fetchone()
                        if (count, first, last) != (preview["count"], preview["first"], preview["last"]):
                            raise StorageError("历史数据已变化，请重新预览后清理")
                        if key == "gpu":
                            if self._gpu_fingerprint(connection, preview["cutoff"]) != preview["fingerprint"]:
                                raise StorageError("历史数据已变化，请重新预览后清理")
                            if archive_gpu_samples(connection, preview["cutoff"]) != count:
                                raise StorageError("服务器汇总数量核对失败")
                        connection.execute(f"DELETE FROM {table} WHERE {column} < ?", (preview["cutoff"],))
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS history_cleanup_audit ("
                        "id INTEGER PRIMARY KEY, completed_at REAL NOT NULL, source TEXT NOT NULL, "
                        "cutoff TEXT NOT NULL, retained_days INTEGER NOT NULL, deleted_count INTEGER NOT NULL, "
                        "first_timestamp TEXT, last_timestamp TEXT)")
                    connection.execute(
                        "INSERT INTO history_cleanup_audit "
                        "(completed_at, source, cutoff, retained_days, deleted_count, first_timestamp, last_timestamp) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (time.time(), key, str(preview["cutoff"]), preview["days"], count,
                         None if first is None else str(first), None if last is None else str(last)))
                    if cancelled.is_set():
                        raise StorageError("清理已取消")
                    connection.commit()
                    return {"deleted": count, "label": label, "payload_only": key in IQ_SOURCES,
                            "summarized": key == "gpu"}
                finally:
                    # A cancelled progress handler must not interrupt rollback itself.
                    connection.set_progress_handler(None, 0)
                    if connection.in_transaction:
                        connection.rollback()
        except (sqlite3.Error, ValueError, TypeError):
            if cancelled.is_set():
                raise StorageError("清理已取消，事务已撤回") from None
            raise StorageError("清理失败，事务已撤回，请稍后重试") from None
