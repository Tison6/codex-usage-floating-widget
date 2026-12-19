"""Manual compression stays responsive and respects the storage dialog lifecycle."""

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QTimer
from PyQt5.QtGui import QPalette
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QScrollArea
from PyQt5 import sip

from core.history_storage import HistoryStorage, StorageError
from ui.history_storage import HistoryStorageDialog


class HistoryCompressionUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = {}
        with patch.object(HistoryStorage, "inspect", return_value=[]):
            self.dialog = HistoryStorageDialog(self.root / "metrics.db", self.root / "gpu.db",
                                               self.root / "iq.db", config=self.config)
            self.wait_for(lambda: self.dialog.task is None)
        self.addCleanup(self.dispose_dialog)

    def wait_for(self, condition):
        deadline = time.monotonic() + 3
        while not condition() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(condition(), "Background task did not finish within the test deadline")

    def dispose_dialog(self):
        if sip.isdeleted(self.dialog):
            return
        self.dialog.close()
        self.wait_for(lambda: self.dialog.task is None)
        self.dialog.deleteLater()
        self.app.processEvents()

    def result(self, key="queries", released=1024):
        return {"key": key, "label": "AIHub 查询记录", "path": str(self.root / "metrics.db"),
                "sources": ["metrics", "queries"], "before_bytes": 4096,
                "after_bytes": 4096 - released, "released_bytes": released,
                "released": bool(released), "warning": ""}

    def test_manual_entry_uses_worker_and_shared_source_with_responsive_cancel(self):
        dialog = self.dialog
        dialog.source.setCurrentIndex(dialog.source.findData("queries"))
        entered = threading.Event()
        worker_threads = []
        timer_ticks = []

        def compact(key, cancelled):
            worker_threads.append(threading.get_ident())
            entered.set()
            if not cancelled.wait(2):
                raise StorageError("Test cancellation timed out")
            raise StorageError("压缩已取消，原有记录已保留")

        timer = QTimer(dialog)
        timer.setInterval(5)
        timer.timeout.connect(lambda: timer_ticks.append(1))
        timer.start()
        with patch.object(dialog.storage, "compact", side_effect=compact) as operation:
            dialog.compact_button.click()
            self.wait_for(entered.is_set)
            self.assertFalse(dialog.compact_button.isEnabled())
            self.assertFalse(dialog.source.isEnabled())
            self.assertFalse(dialog.automatic_save.isEnabled())
            self.assertTrue(dialog.cancel_button.isEnabled())
            self.wait_for(lambda: len(timer_ticks) >= 3)
            dialog.compact()
            self.assertEqual(operation.call_count, 1)
            dialog.cancel_button.click()
            self.wait_for(lambda: dialog.task is None)
            operation.assert_called_once_with("queries", dialog.cancelled)
        timer.stop()
        self.assertNotEqual(worker_threads, [threading.get_ident()])
        self.assertIn("压缩已取消", dialog.status.text())
        self.assertTrue(dialog.compact_button.isEnabled())
        self.assertTrue(dialog.source.isEnabled())
        self.assertFalse(dialog.cancel_button.isEnabled())
        self.assertEqual(self.config, {})
        self.assertFalse(dialog.automatic_enabled.isChecked())

    def test_success_reports_size_release_and_every_shared_source_on_ui_thread(self):
        dialog = self.dialog
        callback_threads = []
        original = dialog.compacted

        def completed(result):
            callback_threads.append(threading.get_ident())
            original(result)

        dialog.compacted = completed
        dialog.preview = {"count": 3}
        with patch.object(dialog.storage, "compact", return_value=self.result()):
            dialog.compact_button.click()
            self.wait_for(lambda: dialog.task is None)
        self.assertEqual(callback_threads, [threading.get_ident()])
        self.assertIsNone(dialog.preview)
        self.assertFalse(dialog.clean_button.isEnabled())
        for text in ("压缩完成", "AIHub 指标", "AIHub 查询记录", "含日志", "→", "1,024 字节"):
            self.assertIn(text, dialog.status.text())
        self.assertTrue(dialog.compact_button.isEnabled())
        self.assertEqual(self.config, {})

    def test_no_release_and_deferred_wal_release_are_reported(self):
        result = self.result(released=0)
        result["warning"] = "压缩已完成，数据库日志仍被占用，部分空间待读写结束后释放。"
        with patch.object(self.dialog.storage, "compact", return_value=result):
            self.dialog.compact_button.click()
            self.wait_for(lambda: self.dialog.task is None)
        self.assertIn("未实际释放", self.dialog.status.text())
        self.assertIn("日志仍被占用", self.dialog.status.text())

    def test_failure_restores_controls_and_uses_storage_error_message(self):
        with patch.object(self.dialog.storage, "compact", side_effect=StorageError("数据库正忙或已锁定")):
            self.dialog.compact_button.click()
            self.wait_for(lambda: self.dialog.task is None)
        self.assertIn("锁定", self.dialog.status.text())
        self.assertTrue(self.dialog.compact_button.isEnabled())
        self.assertTrue(self.dialog.preview_button.isEnabled())
        self.assertTrue(self.dialog.refresh_button.isEnabled())
        self.assertFalse(self.dialog.cancel_button.isEnabled())

    def test_close_cancels_worker_and_ignores_late_result(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def compact(key, cancelled):
            entered.set()
            release.wait(2)
            return self.result()

        with patch.object(self.dialog.storage, "compact", side_effect=compact):
            self.dialog.compact_button.click()
            self.wait_for(entered.is_set)
            status = self.dialog.status.text()
            started = time.monotonic()
            self.dialog.close()
            self.assertLess(time.monotonic() - started, 0.2)
            self.assertTrue(self.dialog.cancelled.is_set())
            release.set()
            self.wait_for(lambda: self.dialog.task is None)
        self.assertEqual(self.dialog.status.text(), status)
        self.assertTrue(self.dialog.closed)

    def test_reopen_waits_for_old_worker_then_refreshes_without_stale_completion(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def compact(key, cancelled):
            entered.set()
            release.wait(2)
            return self.result()

        with patch.object(self.dialog.storage, "compact", side_effect=compact), \
                patch.object(self.dialog.storage, "inspect", return_value=[]) as inventory:
            self.dialog.compact_button.click()
            self.wait_for(entered.is_set)
            task = self.dialog.task
            self.dialog.close()
            self.dialog.show()
            self.assertIs(self.dialog.task, task)
            self.assertTrue(self.dialog.cancelled.is_set())
            self.assertFalse(self.dialog.compact_button.isEnabled())
            release.set()
            self.wait_for(lambda: self.dialog.task is None)
            inventory.assert_called_once_with()
        self.assertIn("已读取", self.dialog.status.text())
        self.assertNotIn("压缩完成", self.dialog.status.text())
        self.assertFalse(self.dialog.cancelled.is_set())
        self.assertTrue(self.dialog.compact_button.isEnabled())

    def test_destroying_dialog_cancels_worker_without_a_late_ui_callback(self):
        entered = threading.Event()
        finished = threading.Event()
        cancelled = self.dialog.cancelled

        def compact(key, event):
            entered.set()
            event.wait(2)
            finished.set()
            raise StorageError("压缩已取消，原有记录已保留")

        with patch.object(self.dialog.storage, "compact", side_effect=compact):
            self.dialog.compact_button.click()
            self.wait_for(entered.is_set)
            sip.delete(self.dialog)
            self.assertTrue(cancelled.is_set())
            self.wait_for(finished.is_set)
        self.app.processEvents()

    def test_compression_controls_and_popup_use_dark_colors(self):
        self.dialog.show()
        self.app.processEvents()
        self.assertEqual(self.dialog.compact_button.palette().color(QPalette.Button).name(), "#1f2937")
        self.assertEqual(self.dialog.source.palette().color(QPalette.Base).name(), "#1f2937")
        self.assertEqual(self.dialog.palette().color(QPalette.Window).name(), "#111827")
        self.assertEqual(self.dialog.report.palette().color(QPalette.Base).name(), "#182131")
        scrollbar = self.dialog.findChild(QScrollArea).verticalScrollBar()
        self.assertEqual(scrollbar.palette().color(QPalette.Window).name(), "#182131")

    def test_export_button_saves_selected_path_with_background_feedback(self):
        destination = str(self.root / "history.zip")
        result = {"path": destination, "bytes": 2048, "entries": {
            "tests.jsonl": {"count": 3}, "iq_reviews.jsonl": {"count": 2},
            "switches.jsonl": {"count": 4}}}
        worker_threads = []

        def export(path, cancelled):
            worker_threads.append(threading.get_ident())
            return result

        with patch("ui.history_storage.QFileDialog.getSaveFileName", return_value=(destination, "ZIP")), \
                patch.object(self.dialog.storage, "export_iq", side_effect=export) as operation:
            self.dialog.export_button.click()
            self.wait_for(lambda: self.dialog.task is None)
        operation.assert_called_once_with(destination, self.dialog.cancelled)
        self.assertNotEqual(worker_threads, [threading.get_ident()])
        self.assertIn("3 轮检测", self.dialog.status.text())
        self.assertIn("2 条复核", self.dialog.status.text())
        self.assertIn("4 条切组", self.dialog.status.text())
        self.assertTrue(self.dialog.export_button.isEnabled())
        self.assertFalse(self.dialog.cancel_button.isEnabled())

    def test_export_cancel_is_responsive_and_prevents_duplicate_operations(self):
        entered = threading.Event()

        def export(path, cancelled):
            entered.set()
            cancelled.wait(2)
            raise StorageError("历史导出已取消")

        with patch("ui.history_storage.QFileDialog.getSaveFileName", return_value=("history.zip", "ZIP")), \
                patch.object(self.dialog.storage, "export_iq", side_effect=export) as operation:
            self.dialog.export_button.click()
            self.wait_for(entered.is_set)
            self.assertFalse(self.dialog.export_button.isEnabled())
            self.assertFalse(self.dialog.compact_button.isEnabled())
            self.assertFalse(self.dialog.source.isEnabled())
            self.dialog.export_history()
            self.dialog.cancel_button.click()
            self.wait_for(lambda: self.dialog.task is None)
        self.assertEqual(operation.call_count, 1)
        self.assertIn("导出已取消", self.dialog.status.text())
        self.assertTrue(self.dialog.export_button.isEnabled())

    def test_dismissed_file_selection_does_not_start_export(self):
        with patch("ui.history_storage.QFileDialog.getSaveFileName", return_value=("", "")), \
                patch.object(self.dialog.storage, "export_iq") as operation:
            self.dialog.export_button.click()
        operation.assert_not_called()
        self.assertIsNone(self.dialog.task)


if __name__ == "__main__":
    unittest.main()
