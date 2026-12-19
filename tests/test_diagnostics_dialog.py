"""Diagnostic results from a closed window must not overwrite a new request."""

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import sip
from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QApplication

from ui.diagnostics_dialog import DiagnosticsDialog


class DeferredTask(QObject):
    completed = pyqtSignal(object, str)

    def __init__(self, collect, parent):
        super().__init__(parent)

    def start(self):
        pass


class DiagnosticsDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.patch = patch("ui.diagnostics_dialog.BackgroundTask", DeferredTask)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.dialog = DiagnosticsDialog(None)
        self.addCleanup(self.dialog.deleteLater)
        self.addCleanup(self.dialog.close)

    def test_reopened_dialog_discards_previous_collection(self):
        self.dialog.show()
        first_task = self.dialog.task
        self.dialog.reject()
        self.dialog.show()
        first_task.completed.emit({"old": True}, "")
        self.assertIsNone(self.dialog.report)
        self.assertIsNot(self.dialog.task, first_task)
        self.assertFalse(self.dialog.export_button.isEnabled())
        self.dialog.task.completed.emit({"current": True}, "")
        self.assertEqual(self.dialog.report, {"current": True})
        self.assertTrue(self.dialog.export_button.isEnabled())

    def test_closed_dialog_ignores_completion(self):
        task = self.dialog.task
        self.dialog.reject()
        task.completed.emit({"old": True}, "")
        self.assertIsNone(self.dialog.report)
        self.assertIsNone(self.dialog.task)
        self.dialog.show()
        self.assertIsNotNone(self.dialog.task)

    def test_failure_can_be_retried_without_exporting_stale_data(self):
        self.dialog.task.completed.emit(None, "failure")
        self.assertIsNone(self.dialog.report)
        self.assertTrue(self.dialog.refresh_button.isEnabled())
        self.assertFalse(self.dialog.export_button.isEnabled())
        self.dialog.refresh()
        self.dialog.task.completed.emit({"current": True}, "")
        self.assertEqual(self.dialog.report, {"current": True})

    def test_destroyed_dialog_disconnects_background_completion(self):
        dialog = DiagnosticsDialog(None)
        task = dialog.task
        # Keep the sender alive to simulate a result arriving after destruction.
        task.setParent(None)
        try:
            self.assertEqual(task.receivers(task.completed), 1)
            dialog.close()
            sip.delete(dialog)
            self.assertTrue(sip.isdeleted(dialog))
            self.assertEqual(task.receivers(task.completed), 0)
            task.completed.emit({"late": True}, "")
        finally:
            task.deleteLater()


if __name__ == "__main__":
    unittest.main()
