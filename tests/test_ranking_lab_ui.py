"""Disk fallback survives initial render without becoming fresh evidence."""
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication
from ui.relay_view import RelayStationView


class AIHubOfflineUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        guard = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network"))
        guard.start()
        self.addCleanup(guard.stop)
        self.view = RelayStationView()
        self.addCleanup(self.view.deleteLater)

    def test_first_offline_snapshot_renders_original_time_and_failed_status(self):
        self.view.update_aihub_data({"success": False, "stale": True, "reference_model": "a",
            "error": "离线", "fetched_at": 123, "updated_at": "01:02:03",
            "monitored_providers": [{"code": "S108-Mix"}]})
        self.assertEqual(self.view._aihub_data["fetched_at"], 123)
        self.assertFalse(self.view._aihub_data["success"])
        self.assertEqual(self.view._aihub_data["monitored_providers"][0]["code"], "S108-Mix")
        self.assertIn("旧数据", self.view.aihub_status_lbl.text())
        self.assertFalse(self.view._aihub_rows[0]["name"].isHidden())

    def test_failure_without_snapshot_cannot_borrow_another_model(self):
        self.view.update_aihub_data({"success": True, "reference_model": "a",
                                    "monitored_providers": [{"code": "model-a-only"}]})
        self.view.update_aihub_data({"success": False, "reference_model": "b", "error": "离线"})
        self.assertEqual(self.view._aihub_data["reference_model"], "b")
        self.assertFalse(self.view._aihub_data.get("monitored_providers"))



if __name__ == "__main__":
    unittest.main()
