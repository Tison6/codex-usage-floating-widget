"""Regression coverage for automatic retention, hourly archives and shutdown."""

from contextlib import closing
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from PyQt5.QtGui import QPalette

from core.config_manager import ConfigManager
from core.gpu_monitor import GPUCollectorWorker, GPUHistoryWorker
from core.history_retention import (
    HistoryRetention, maintain_history, preview_retention, retention_policy,
)
from core.history_storage import HistoryStorage, StorageError
from ui.history_storage import HistoryStorageDialog


class GPUArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "gpu.db"
        self.storage = HistoryStorage(self.root / "metrics.db", self.path, self.root / "iq.db")
        worker = GPUCollectorWorker(str(self.path), servers=[])
        self.assertTrue(worker._init_db())
        self.now = datetime(2026, 12, 2, 12, 30).timestamp()

    def insert(self, timestamp, user="alice", power="20"):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("INSERT INTO gpu_history VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (timestamp, "192.0.2.7", "0", "L40S", 10, 100, 50, power, "100", user))

    def rows(self, table):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute("SELECT * FROM " + table).fetchall()

    def archive(self):
        return self.storage.clean(self.storage.preview("gpu", 30, self.now), threading.Event())

    def test_archive_preserves_sample_counts_metrics_users_and_gaps(self):
        for timestamp, user in (("2026-10-01 10:00:00", "alice"),
                                ("2026-10-01 10:01:00", "alice"),
                                ("2026-10-01 10:02:00", "bob"),
                                ("2026-10-01 10:03:00", "alice"),
                                ("2026-10-01 10:10:00", "alice"),
                                ("2026-10-01 11:00:00", "alice"),
                                ("2026-12-02 10:00:00", "alice")):
            self.insert(timestamp, user)
        self.assertTrue(self.archive()["summarized"])
        rows = self.rows("gpu_history_hourly")
        self.assertEqual(len(rows), 5)
        self.assertEqual(sum(row[8] for row in rows), 6)
        self.assertEqual(sum(row[9] for row in rows), 60)
        self.assertEqual(sum(row[14] for row in rows), 120)
        self.assertEqual(len(self.rows("gpu_history")), 1)
        self.assertEqual(rows[0][6:9], ("2026-10-01 10:00:00", "2026-10-01 10:01:00", 2))
        self.assertEqual(self.storage.preview("gpu", 30, self.now)["count"], 0)

    def test_history_entry_point_reads_archives_with_same_occupancy_intervals(self):
        for timestamp in ("2026-10-01 10:00:00", "2026-10-01 10:01:00", "2026-10-01 10:10:00"):
            self.insert(timestamp)
        worker = GPUHistoryWorker(days=365, db_path=str(self.path))
        original = worker._compute_intervals()
        self.archive()
        archived = worker._compute_intervals()
        comparable = lambda rows: [{key: value for key, value in row.items() if key != "summarized"} for row in rows]
        self.assertEqual(comparable(original), comparable(archived))
        self.assertTrue(all(row["summarized"] for row in archived))

    def test_changed_old_content_invalidates_preview(self):
        self.insert("2026-10-01 10:00:00")
        preview = self.storage.preview("gpu", 30, self.now)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE gpu_history SET top_user='bob'")
        with self.assertRaisesRegex(StorageError, "已变化"):
            self.storage.clean(preview, threading.Event())
        self.assertEqual(len(self.rows("gpu_history")), 1)

    def test_archive_failure_or_cancellation_rolls_back_both_tables(self):
        self.insert("2026-10-01 10:00:00")
        cancelled = threading.Event()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TRIGGER cancel_retention AFTER DELETE ON gpu_history "
                               "BEGIN SELECT cancel_retention(); END")
        connect = self.storage._connect

        def cancellable_connection(path, write=False):
            connection = connect(path, write)
            connection.create_function("cancel_retention", 0, cancelled.set)
            return connection

        self.storage._connect = cancellable_connection
        preview = self.storage.preview("gpu", 30, self.now)
        with self.assertRaisesRegex(StorageError, "取消"):
            self.storage.clean(preview, cancelled)
        self.assertEqual(len(self.rows("gpu_history")), 1)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM sqlite_master WHERE name='gpu_history_hourly'").fetchone())

    def test_invalid_timestamp_preserves_original_samples(self):
        self.insert("2026-10-01 invalid")
        with self.assertRaises(StorageError):
            self.archive()
        self.assertEqual(len(self.rows("gpu_history")), 1)

    def test_invalid_power_is_excluded_from_power_average(self):
        self.insert("2026-10-01 10:00:00", power="N/A")
        self.insert("2026-10-01 10:01:00", power="nan")
        self.insert("2026-10-01 10:02:00", power="20")
        self.archive()
        row = self.rows("gpu_history_hourly")[0]
        self.assertEqual(row[14:17], (20, 1, 20))

    def test_hour_boundary_and_summary_retention_leave_recent_detail(self):
        self.insert("2026-11-02 12:15:00")
        self.insert("2026-11-02 11:59:59")
        self.archive()
        self.assertEqual(len(self.rows("gpu_history")), 1)
        preview = self.storage.preview("gpu_summary", 20, self.now)
        self.assertEqual(preview["count"], 1)
        self.storage.clean(preview, threading.Event())
        self.assertEqual(self.rows("gpu_history_hourly"), [])

    def test_missing_summary_is_empty_and_read_only_preview_creates_nothing(self):
        preview = self.storage.preview("gpu_summary", 180, self.now)
        self.assertEqual(preview["count"], 0)
        row = next(item for item in self.storage.inspect() if item["key"] == "gpu_summary")
        self.assertEqual(row["count"], 0)
        self.assertNotIn("error", row)


class RetentionPolicyTests(unittest.TestCase):
    def test_default_is_disabled_and_invalid_config_uses_bounded_defaults(self):
        for saved in (None, [], {"enabled": 1, "sources": {"gpu": {"days": 0}}},
                      {"sources": {"gpu": {"days": True}, "iq_manual": {"days": 99999}}}):
            policy = retention_policy({"history_retention": saved})
            self.assertFalse(policy["enabled"])
            self.assertEqual(policy["sources"]["gpu"]["days"], 30)
            self.assertEqual(policy["sources"]["iq_manual"]["days"], 90)

    def test_disabled_policy_performs_no_io(self):
        storage = Mock()
        self.assertEqual(maintain_history(storage, retention_policy({}), threading.Event())["results"], [])
        storage.preview.assert_not_called()

    def test_background_rejects_short_summary_or_empty_policy_before_io(self):
        storage = Mock()
        policy = retention_policy({"history_retention": {"enabled": True}})
        policy["sources"]["gpu_summary"]["days"] = 10
        for operation in (preview_retention, maintain_history):
            with self.assertRaisesRegex(StorageError, "至少覆盖"):
                operation(storage, policy, threading.Event())
        for settings in policy["sources"].values():
            settings["enabled"] = False
        for operation in (preview_retention, maintain_history):
            with self.assertRaisesRegex(StorageError, "至少选择"):
                operation(storage, policy, threading.Event())
        storage.preview.assert_not_called()
        storage.clean.assert_not_called()

    def test_source_failure_reports_partial_and_continues_independent_sources(self):
        policy = retention_policy({"history_retention": {"enabled": True}})
        storage = Mock()
        storage.sources = {key: (Mock(is_file=Mock(return_value=True)),) for key in policy["sources"]}
        storage.preview.side_effect = [StorageError("busy"), *[{"count": 1}] * 5]
        storage.clean.return_value = {"deleted": 1}
        result = maintain_history(storage, policy, threading.Event())
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(len(result["results"]), 5)
        self.assertEqual(storage.clean.call_count, 5)

    def test_cancelled_or_missing_sources_do_not_create_files(self):
        policy = retention_policy({"history_retention": {"enabled": True}})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = HistoryStorage(root / "a.db", root / "b.db", root / "c.db")
            self.assertTrue(all(row["missing"] for row in preview_retention(storage, policy, threading.Event())))
            result = maintain_history(storage, policy, threading.Event())
            self.assertEqual(result["results"], [])
            self.assertEqual(list(root.iterdir()), [])
            cancelled = threading.Event()
            cancelled.set()
            self.assertTrue(maintain_history(storage, policy, cancelled)["cancelled"])


class RetentionUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = ConfigManager(str(self.root))
        self.storage = HistoryStorage(self.root / "a.db", self.root / "b.db", self.root / "c.db")

    def dialog(self):
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = HistoryStorageDialog(self.root / "a.db", self.root / "b.db", self.root / "c.db", config=self.config)
        dialog.task.completed.emit({"result": []}, "")
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        return dialog

    def test_enabling_requires_preview_and_parameter_changes_invalidate_it(self):
        dialog = self.dialog()
        self.assertFalse(dialog.automatic_enabled.isChecked())
        dialog.automatic_enabled.setChecked(True)
        self.assertFalse(dialog.automatic_save.isEnabled())
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog.preview_policy()
        task = dialog.task
        task.completed.emit({"result": task.work()["result"]}, "")
        self.assertTrue(dialog.automatic_save.isEnabled())
        dialog.retention_sources["gpu"][1].setValue(45)
        self.assertFalse(dialog.automatic_save.isEnabled())
        dialog.save_policy()
        self.assertIsNone(self.config.get("history_retention"))

    def test_report_and_scroll_surface_use_dark_background(self):
        dialog = self.dialog()
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.report.palette().color(QPalette.Base).name(), "#182131")
        self.assertEqual(dialog.palette().color(QPalette.Window).name(), "#111827")

    def test_save_persists_policy_and_disabled_save_needs_no_preview(self):
        dialog = self.dialog()
        dialog.automatic_enabled.setChecked(True)
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog.preview_policy()
        dialog.task.completed.emit({"result": dialog.task.work()["result"]}, "")
        dialog.save_policy()
        self.assertTrue(ConfigManager(str(self.root)).get("history_retention")["enabled"])
        dialog.automatic_enabled.setChecked(False)
        self.assertTrue(dialog.automatic_save.isEnabled())
        dialog.save_policy()
        self.assertFalse(ConfigManager(str(self.root)).get("history_retention")["enabled"])

    def test_shorter_summary_retention_is_rejected_before_preview(self):
        dialog = self.dialog()
        dialog.retention_sources["gpu_summary"][1].setValue(10)
        dialog.preview_policy()
        self.assertIsNone(dialog.task)
        self.assertIn("至少覆盖", dialog.automatic_status.text())

    def test_scheduler_runs_once_daily_and_shutdown_cancels_work(self):
        self.config.set("history_retention", {"enabled": True})
        controller = HistoryRetention(self.config, self.storage)
        self.addCleanup(controller.deleteLater)
        self.addCleanup(controller.stop)
        with patch("core.history_retention.maintain_history", return_value={"results": [], "errors": [], "cancelled": False}) as maintain:
            controller.check()
            controller.thread.join(2)
            QTest.qWait(20)
            self.assertEqual(controller.status["state"], "completed")
            self.assertTrue(self.config.get("history_retention_last_run")["at"])
            controller.check()
            self.assertEqual(maintain.call_count, 1)
        controller.stop()
        self.assertTrue(controller.cancelled.is_set())
        self.assertFalse(controller.timer.isActive())

    def test_disabling_cancels_active_run_and_late_result_cannot_save_success(self):
        self.config.set("history_retention", {"enabled": True})
        controller = HistoryRetention(self.config, self.storage)
        self.addCleanup(controller.deleteLater)
        self.addCleanup(controller.stop)
        started = threading.Event()

        def wait_for_cancel(storage, policy, cancelled, now):
            started.set()
            cancelled.wait(2)
            return {"results": [], "errors": [], "cancelled": cancelled.is_set()}

        with patch("core.history_retention.maintain_history", side_effect=wait_for_cancel):
            controller.check()
            self.assertTrue(started.wait(1))
            self.config.set("history_retention", {"enabled": False})
            controller.reconfigure()
            controller.thread.join(2)
            QTest.qWait(20)
        self.assertEqual(controller.status["state"], "disabled")
        self.assertIsNone(self.config.get("history_retention_last_run"))


if __name__ == "__main__":
    unittest.main()
