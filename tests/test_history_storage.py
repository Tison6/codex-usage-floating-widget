"""Previewed sample cleanup preserves recent and protected history."""

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from core.history_storage import HistoryStorage, StorageError
from core.aihub_automation import AutomationStore, AutomationError, options


class HistoryStorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.metrics, self.gpu, self.iq = (root / name for name in ("metrics.db", "gpu.db", "iq.db"))
        self.storage = HistoryStorage(self.metrics, self.gpu, self.iq)
        self.now = 1800000000
        self.old = self.now - 40 * 86400
        self.recent = self.now - 86400
        with closing(sqlite3.connect(self.metrics)) as connection, connection:
            connection.execute("CREATE TABLE metrics_history(timestamp REAL)")
            connection.execute("CREATE TABLE query_observations(timestamp REAL)")
            for table in ("metrics_history", "query_observations"):
                connection.executemany(f"INSERT INTO {table} VALUES (?)", [(self.old,), (self.recent,)])
        with closing(sqlite3.connect(self.gpu)) as connection, connection:
            connection.execute("CREATE TABLE gpu_history(timestamp TEXT,ip TEXT,gpu_index TEXT,gpu_name TEXT,"
                               "memory_used INTEGER,memory_total INTEGER,utilization INTEGER,"
                               "power_draw TEXT,power_limit TEXT,top_user TEXT)")
            connection.executemany("INSERT INTO gpu_history VALUES (?,?,?,?,?,?,?,?,?,?)", [
                (datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M:%S"),
                 "server", "0", "GPU", 1, 10, 20, "3", "5", "Idle")
                for value in (self.old, self.recent)])
        with closing(sqlite3.connect(self.iq)) as connection, connection:
            connection.execute("CREATE TABLE tests(started REAL)")
            connection.execute("INSERT INTO tests VALUES (?)", (self.old,))

    def count(self, path, table):
        with closing(sqlite3.connect(path)) as connection:
            return connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def test_cleanup_supports_numeric_and_local_text_dates(self):
        for key, path, table in (("metrics", self.metrics, "metrics_history"),
                                 ("queries", self.metrics, "query_observations"),
                                 ("gpu", self.gpu, "gpu_history")):
            with self.subTest(key=key):
                preview = self.storage.preview(key, 30, self.now)
                self.assertEqual(preview["count"], 1)
                self.assertEqual(self.storage.clean(preview, threading.Event())["deleted"], 1)
                self.assertEqual(self.count(path, table), 1)
        self.assertEqual(self.count(self.iq, "tests"), 1)

    def test_changed_preview_requires_new_preview(self):
        preview = self.storage.preview("metrics", 30, self.now)
        with closing(sqlite3.connect(self.metrics)) as connection, connection:
            connection.execute("INSERT INTO metrics_history VALUES (?)", (self.old - 1,))
        with self.assertRaisesRegex(StorageError, "已变化"):
            self.storage.clean(preview, threading.Event())
        self.assertEqual(self.count(self.metrics, "metrics_history"), 3)

    def test_cleanup_audit_commits_with_deletion(self):
        preview = self.storage.preview("metrics", 30, self.now)
        self.storage.clean(preview, threading.Event())
        with closing(sqlite3.connect(self.metrics)) as connection:
            audit = connection.execute(
                "SELECT source, cutoff, retained_days, deleted_count, first_timestamp, last_timestamp "
                "FROM history_cleanup_audit").fetchone()
        self.assertEqual(audit, ("metrics", str(preview["cutoff"]), 30, 1,
                                 str(preview["first"]), str(preview["last"])))

    def test_cancelled_delete_rolls_back(self):
        preview = self.storage.preview("metrics", 30, self.now)
        cancelled = threading.Event()
        with closing(sqlite3.connect(self.metrics)) as connection, connection:
            connection.execute("CREATE TRIGGER cancel_cleanup AFTER DELETE ON metrics_history "
                               "BEGIN SELECT cancel_cleanup(); END")
        connect = self.storage._connect

        def with_cancellation(path, write=False):
            connection = connect(path, write)
            connection.create_function("cancel_cleanup", 0, lambda: cancelled.set())
            return connection

        self.storage._connect = with_cancellation
        with self.assertRaisesRegex(StorageError, "取消"):
            self.storage.clean(preview, cancelled)
        self.assertEqual(self.count(self.metrics, "metrics_history"), 2)

    def test_delete_error_rolls_back(self):
        preview = self.storage.preview("metrics", 30, self.now)
        with closing(sqlite3.connect(self.metrics)) as connection, connection:
            connection.execute("CREATE TRIGGER deny_cleanup AFTER DELETE ON metrics_history "
                               "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
        with self.assertRaisesRegex(StorageError, "事务已撤回"):
            self.storage.clean(preview, threading.Event())
        self.assertEqual(self.count(self.metrics, "metrics_history"), 2)

    def test_missing_database_is_not_created(self):
        absent = self.metrics.parent / "absent.db"
        storage = HistoryStorage(absent, absent, absent)
        self.assertTrue(all(not item["exists"] for item in storage.inspect()))
        with self.assertRaises(StorageError):
            storage.preview("metrics", 30, self.now)
        self.assertFalse(absent.exists())

    def test_iq_and_invalid_retention_are_protected(self):
        for key, days in (("iq", 30), ("metrics", 0), ("gpu", -1)):
            with self.assertRaises(StorageError):
                self.storage.preview(key, days, self.now)
        with self.assertRaises(StorageError):
            self.storage.clean({"key": "iq"}, threading.Event())

    def test_inventory_reports_ranges_and_shared_file_size(self):
        rows = {row["key"]: row for row in self.storage.inspect()}
        self.assertEqual(rows["metrics"]["count"], 2)
        self.assertEqual(rows["metrics"]["first"], self.old)
        self.assertEqual(rows["metrics"]["last"], self.recent)
        self.assertEqual(rows["metrics"]["bytes"], rows["queries"]["bytes"])
        self.assertEqual(rows["iq"]["count"], 1)


class IQRetentionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.path = root / "iq.db"
        self.store = AutomationStore(self.path)
        self.storage = HistoryStorage(root / "metrics.db", root / "gpu.db", self.path)
        self.now = 1800000000
        self.old = self.now - 40 * 86400
        self.settings = options({"aihub_automation": {"daily_test_limit": 0, "daily_budget_usd": 0}})

    def record(self, started=None, finished=True):
        started = self.old if started is None else started
        test_id = self.store.reserve("scope", 1, self.settings, "question", {}, started)
        if finished:
            self.store.finish(test_id, "passed", '{"svg":"drawing"}', "verdict", started + 1)
        return test_id

    def test_cleanup_preserves_verdict_cost_stats_and_protected_payloads(self):
        old = self.record()
        pinned = self.record()
        self.store.pin_record("scope", pinned, True)
        recent = self.record(self.now - 86400)
        running = self.record(finished=False)
        before = self.store.record("scope", old)
        session = {"started": self.old - 1, "ended": self.now}
        stats = self.store.observation_stats("scope", session)
        preview = self.storage.preview("iq", 30, self.now)
        self.assertEqual(preview["count"], 1)
        self.assertGreater(preview["payload_bytes"], 0)
        self.assertTrue(self.storage.clean(preview, threading.Event())["payload_only"])
        after = self.store.record("scope", old)
        self.assertIsNone(after["answer"])
        self.assertIsNone(after["prompt"])
        self.assertIsNotNone(after["payload_archived_at"])
        for field in ("status", "started", "finished", "accounted", "reserved", "expected", "detail"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(self.store.observation_stats("scope", session), stats)
        for test_id in (pinned, recent, running):
            self.assertIsNotNone(self.store.record("scope", test_id)["prompt"])
        with self.assertRaises(AutomationError):
            self.store.pin_record("scope", old, True)

    def test_changed_pin_or_payload_invalidates_preview(self):
        test_id = self.record()
        preview = self.storage.preview("iq", 30, self.now)
        self.store.pin_record("scope", test_id, True)
        with self.assertRaisesRegex(StorageError, "已变化"):
            self.storage.clean(preview, threading.Event())
        self.store.pin_record("scope", test_id, False)
        preview = self.storage.preview("iq", 30, self.now)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE tests SET answer='changed' WHERE id=?", (test_id,))
        with self.assertRaisesRegex(StorageError, "已变化"):
            self.storage.clean(preview, threading.Event())

    def test_cancelled_archive_rolls_back_payload_and_audit(self):
        test_id = self.record()
        preview = self.storage.preview("iq", 30, self.now)
        cancelled = threading.Event()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TRIGGER cancel_archive AFTER UPDATE OF answer ON tests "
                               "BEGIN SELECT cancel_archive(); END")
        connect = self.storage._connect

        def with_cancellation(path, write=False):
            connection = connect(path, write)
            connection.create_function("cancel_archive", 0, cancelled.set)
            return connection

        self.storage._connect = with_cancellation
        with self.assertRaisesRegex(StorageError, "取消"):
            self.storage.clean(preview, cancelled)
        self.assertIsNotNone(self.store.record("scope", test_id)["answer"])
        self.assertIsNone(self.store.record("scope", test_id)["payload_archived_at"])

    def test_pin_requires_correct_scope_and_completed_record(self):
        test_id = self.record(finished=False)
        for scope in ("scope", "other"):
            with self.assertRaises(AutomationError):
                self.store.pin_record(scope, test_id, True)


class HistoryCompressionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.metrics, self.gpu, self.iq = (self.root / name for name in ("metrics.db", "gpu.db", "iq.db"))
        self.storage = HistoryStorage(self.metrics, self.gpu, self.iq)
        self.cancelled = threading.Event()
        with closing(sqlite3.connect(self.metrics)) as connection, connection:
            connection.executescript("""
                CREATE TABLE metrics_history(timestamp REAL, payload BLOB);
                CREATE TABLE query_observations(timestamp REAL, payload TEXT);
                CREATE TABLE history_metadata(name TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
                CREATE INDEX metrics_time ON metrics_history(timestamp);
                CREATE VIEW recent_metrics AS SELECT * FROM metrics_history WHERE timestamp > 1;
                CREATE TRIGGER protect_metadata BEFORE DELETE ON history_metadata
                    BEGIN SELECT RAISE(ABORT, 'protected'); END;
                INSERT INTO metrics_history VALUES (1, X'010203'), (2, NULL);
                INSERT INTO query_observations VALUES (1, '查询'), (2, 'recent');
                INSERT INTO history_metadata VALUES ('layout', 'original');
                PRAGMA user_version=23;
                PRAGMA application_id=1234;
            """)
        self.add_free_pages(self.metrics)

    def add_free_pages(self, path):
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE spare_payloads(id INTEGER PRIMARY KEY AUTOINCREMENT, payload BLOB)")
            connection.executemany("INSERT INTO spare_payloads(payload) VALUES (zeroblob(2048))", [()] * 1600)
            connection.execute("DELETE FROM spare_payloads WHERE id<=1200")
            self.assertGreater(connection.execute("PRAGMA freelist_count").fetchone()[0], 0)

    def snapshot(self, path):
        with closing(sqlite3.connect(path)) as connection:
            schema = connection.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
            rows = {}
            for kind, name, table, sql in schema:
                if kind == "table":
                    quoted = '"' + name.replace('"', '""') + '"'
                    rows[name] = sorted(connection.execute("SELECT * FROM " + quoted).fetchall(), key=repr)
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            return (schema, rows, connection.execute("PRAGMA user_version").fetchone(),
                    connection.execute("PRAGMA application_id").fetchone())

    def test_compaction_preserves_all_tables_summaries_assets_and_schema(self):
        with closing(sqlite3.connect(self.gpu)) as connection, connection:
            connection.execute("CREATE TABLE gpu_history(timestamp TEXT,ip TEXT,gpu_index TEXT,gpu_name TEXT,"
                               "memory_used INTEGER,memory_total INTEGER,utilization INTEGER,"
                               "power_draw TEXT,power_limit TEXT,top_user TEXT)")
            connection.executemany("INSERT INTO gpu_history VALUES (?,?,?,?,?,?,?,?,?,?)", [
                (stamp, "server", "0", "GPU", 1, 10, 20, "3", "5", "alice")
                for stamp in ("2026-01-01 10:00:00", "2026-01-01 10:01:00", "2026-12-01 10:00:00")])
        now = datetime(2026, 12, 2, 12).timestamp()
        self.storage.clean(self.storage.preview("gpu", 30, now), threading.Event())
        store = AutomationStore(self.iq)
        settings = options({"aihub_automation": {"daily_test_limit": 0, "daily_budget_usd": 0}})
        for manual in (False, True):
            test_id = store.reserve("scope", 1, settings, "question", {}, now - 86400, manual=manual)
            store.finish(test_id, "passed", json.dumps({"task": {"svg": "<svg>" + "drawing" * 200 + "</svg>"}}),
                         "verdict", now)
            store.pin_record("scope", test_id, True)
        with closing(sqlite3.connect(self.iq)) as connection, connection:
            connection.execute("INSERT INTO state VALUES ('scope', '{}')")
            connection.execute("INSERT INTO decisions(scope,at,payload) VALUES ('scope',1,'decision')")
            connection.execute("INSERT INTO observation_sessions VALUES ('scope',1,'session')")
        for path in (self.gpu, self.iq):
            self.add_free_pages(path)
        for key, path in (("queries", self.metrics), ("gpu_summary", self.gpu), ("iq_manual", self.iq)):
            with self.subTest(key=key):
                before = self.snapshot(path)
                size = self.storage._file_bytes(path)
                identity = path.stat().st_ino
                result = self.storage.compact(key, self.cancelled)
                self.assertEqual(self.snapshot(path), before)
                self.assertEqual(path.stat().st_ino, identity)
                self.assertEqual(result["before_bytes"], size)
                self.assertEqual(result["after_bytes"], self.storage._file_bytes(path))
                self.assertTrue(result["released"])
                self.assertEqual(result["released_bytes"], size - result["after_bytes"])
                self.assertEqual(result["warning"], "")
                expected_sources = {"queries": ["metrics", "queries"], "gpu_summary": ["gpu", "gpu_summary"],
                                    "iq_manual": ["iq", "iq_auto", "iq_manual"]}
                self.assertEqual(result["sources"], expected_sources[key])

    def test_alias_sources_use_one_registered_physical_path(self):
        before = self.snapshot(self.metrics)
        for key in ("metrics", "queries"):
            with self.subTest(key=key), patch.object(self.storage, "_connect", wraps=self.storage._connect) as connect:
                result = self.storage.compact(key, self.cancelled)
                connect.assert_called_once_with(self.metrics.resolve(), write=True)
                self.assertEqual(result["sources"], ["metrics", "queries"])
                self.assertEqual(result["path"], str(self.metrics.resolve()))
                self.assertEqual(self.snapshot(self.metrics), before)
        # Even differently spelled registered paths identify the same physical file.
        (self.root / "nested").mkdir()
        storage = HistoryStorage(self.metrics, self.root / "nested" / ".." / self.metrics.name, self.metrics)
        result = storage.compact("gpu_summary", self.cancelled)
        self.assertEqual(set(result["sources"]), set(storage.sources))

    def test_missing_and_unregistered_paths_are_never_created_or_opened(self):
        absent = self.root / "absent.db"
        storage = HistoryStorage(absent, absent, absent)
        with patch.object(storage, "_connect") as connect:
            for key in (str(self.metrics), "../metrics.db", "metrics"):
                with self.subTest(key=key), self.assertRaises(StorageError):
                    storage.compact(key, self.cancelled)
            connect.assert_not_called()
        self.assertFalse(absent.exists())

    def test_precancelled_compaction_does_not_open_database(self):
        self.cancelled.set()
        original = self.metrics.read_bytes()
        with patch.object(self.storage, "_connect") as connect, self.assertRaisesRegex(StorageError, "取消"):
            self.storage.compact("metrics", self.cancelled)
        connect.assert_not_called()
        self.assertEqual(self.metrics.read_bytes(), original)

    def test_cancelling_running_vacuum_rolls_back_original_file(self):
        cancelled = self.cancelled
        progress_calls = []

        class CancellingConnection(sqlite3.Connection):
            vacuum_started = False

            def execute(self, sql, parameters=()):
                self.vacuum_started = sql == "VACUUM"
                return super().execute(sql, parameters)

            def set_progress_handler(self, callback, steps):
                if callback is None:
                    return super().set_progress_handler(None, steps)

                def progress():
                    if self.vacuum_started:
                        progress_calls.append(1)
                        if len(progress_calls) == 2:
                            cancelled.set()
                    return callback()

                return super().set_progress_handler(progress, steps)

        for journal in ("DELETE", "WAL"):
            with self.subTest(journal=journal):
                cancelled.clear()
                progress_calls.clear()
                with closing(sqlite3.connect(self.metrics)) as connection:
                    connection.execute("PRAGMA journal_mode=" + journal)
                before = self.snapshot(self.metrics)
                original = self.metrics.read_bytes()
                with patch.object(self.storage, "_connect", side_effect=lambda path, write=False: sqlite3.connect(
                        path, factory=CancellingConnection)), self.assertRaisesRegex(StorageError, "取消.*保留"):
                    self.storage.compact("metrics", cancelled)
                self.assertEqual(len(progress_calls), 2)
                self.assertEqual(self.metrics.read_bytes(), original)
                self.assertEqual(self.snapshot(self.metrics), before)

    def test_database_busy_or_locked_fails_promptly_and_preserves_records(self):
        for journal, transaction in (("DELETE", "BEGIN EXCLUSIVE"), ("WAL", "BEGIN IMMEDIATE")):
            with self.subTest(journal=journal), closing(sqlite3.connect(self.metrics)) as lock:
                lock.execute("PRAGMA journal_mode=" + journal)
                before = self.snapshot(self.metrics)
                lock.execute(transaction)
                try:
                    started = time.monotonic()
                    with self.assertRaisesRegex(StorageError, "忙|锁定"):
                        self.storage.compact("queries", self.cancelled)
                    self.assertLess(time.monotonic() - started, 1.5)
                finally:
                    lock.rollback()
                self.assertEqual(self.snapshot(self.metrics), before)

    def test_insufficient_database_or_temp_disk_space_stops_before_vacuum(self):
        original = self.metrics.read_bytes()
        statements = []
        connect = self.storage._connect

        def traced_connect(path, write=False):
            connection = connect(path, write)
            connection.set_trace_callback(statements.append)
            return connection

        for free in ([Mock(free=0)], [Mock(free=10**12), Mock(free=0)]):
            with self.subTest(free=free), patch("core.history_storage.shutil.disk_usage", side_effect=free), \
                    patch.object(self.storage, "_connect", side_effect=traced_connect):
                with self.assertRaisesRegex(StorageError, "磁盘空间不足"):
                    self.storage.compact("metrics", self.cancelled)
                self.assertNotIn("VACUUM", statements)
                self.assertEqual(self.metrics.read_bytes(), original)

    def test_runtime_disk_full_and_locked_errors_keep_original_database(self):
        original = self.metrics.read_bytes()
        for code, message in ((sqlite3.SQLITE_FULL, "磁盘空间不足"),
                              (sqlite3.SQLITE_LOCKED | 256, "忙|锁定"), (sqlite3.SQLITE_IOERR, "压缩失败")):
            error = sqlite3.OperationalError("fixture failure")
            error.sqlite_errorcode = code

            class FailingConnection(sqlite3.Connection):
                def execute(self, sql, parameters=()):
                    if sql == "VACUUM":
                        raise error
                    return super().execute(sql, parameters)

            with self.subTest(code=code), patch.object(self.storage, "_connect", side_effect=lambda path, write=False:
                    sqlite3.connect(path, factory=FailingConnection)), self.assertRaisesRegex(StorageError, message):
                self.storage.compact("metrics", self.cancelled)
            self.assertEqual(self.metrics.read_bytes(), original)
            self.snapshot(self.metrics)

    def test_wal_reader_defers_release_and_reports_busy_log_without_data_loss(self):
        with closing(sqlite3.connect(self.metrics)) as keeper, closing(sqlite3.connect(self.metrics)) as reader:
            keeper.execute("PRAGMA journal_mode=WAL")
            keeper.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM metrics_history").fetchall()
            before = self.snapshot(self.metrics)
            result = self.storage.compact("metrics", self.cancelled)
            self.assertIn("日志仍被占用", result["warning"])
            self.assertFalse(result["released"])
            self.assertEqual(self.snapshot(self.metrics), before)
            reader.rollback()
            result = self.storage.compact("metrics", self.cancelled)
            self.assertEqual(result["warning"], "")
            self.assertTrue(result["released"])
            self.assertEqual(self.snapshot(self.metrics), before)

    def test_no_free_pages_reports_no_actual_release(self):
        path = self.root / "small.db"
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("CREATE TABLE metrics_history(timestamp REAL)")
            connection.execute("INSERT INTO metrics_history VALUES (1)")
        result = HistoryStorage(path, self.gpu, self.iq).compact("metrics", self.cancelled)
        self.assertEqual(result["before_bytes"], result["after_bytes"])
        self.assertEqual(result["released_bytes"], 0)
        self.assertFalse(result["released"])

    def test_cancellation_after_vacuum_commit_reports_completed_result(self):
        cancelled = self.cancelled

        class LateCancellationConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                result = super().execute(sql, parameters)
                if sql == "VACUUM":
                    cancelled.set()
                return result

        before = self.snapshot(self.metrics)
        with patch.object(self.storage, "_connect", side_effect=lambda path, write=False:
                sqlite3.connect(path, factory=LateCancellationConnection)):
            result = self.storage.compact("metrics", cancelled)
        self.assertTrue(cancelled.is_set())
        self.assertTrue(result["released"])
        self.assertEqual(self.snapshot(self.metrics), before)
