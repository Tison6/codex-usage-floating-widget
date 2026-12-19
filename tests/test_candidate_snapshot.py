"""Rebuild worker candidates from current preferences while supplier data is cached."""

import copy
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from core.config_manager import ConfigManager
from ui.aihub_automation import AutomationController


class CandidateSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = ConfigManager(directory.name)
        self.config.config["aihub_automation"] = {"enabled": True}
        rows = [{"group_id": group, "code": code} for group, code in (
            (1, "S108-Mix"), (2, "S045-Pro"), (3, "S001-Pro"))]
        self.excluded = []
        self.client = SimpleNamespace(
            cached_data={"success": True, "reference_model": "gpt-6.3-astra", "all_providers": rows,
                         "monitored_providers": rows, "candidate_providers": [rows[2]]},
            get_excluded_providers=lambda: self.excluded,
        )

    def capture_reader(self):
        with patch("ui.aihub_automation.AutomationStore"), patch("ui.aihub_automation.AutomationEngine"):
            controller = AutomationController(self.config, self.client)
        controller._stop_timers()
        self.addCleanup(controller.stop)
        controller.engine = Mock()
        with patch("ui.aihub_automation.BackgroundTask.start"):
            self.assertTrue(controller.tick())
            controller.task.work()
        call = controller.engine.tick.call_args
        return call.kwargs["snapshot_reader"], call.args[0]

    def test_manual_fifo_precedes_coalesced_ticks_and_settings_do_not_cancel(self):
        with patch("ui.aihub_automation.BackgroundTask.start"), patch("ui.aihub_automation.AutomationStore"):
            controller = AutomationController(self.config, self.client)
            self.addCleanup(controller.stop)
            controller.engine.tick = Mock(return_value={})
            controller.tick()
            active = controller.task
            active.work()
            callbacks = controller.engine.tick.call_args.kwargs
            controller.tick(manual=True, manual_group_id=2)
            controller.tick(manual=True, manual_group_id="2")
            controller.tick(manual=True)
            controller.tick()
            controller.tick()
            self.assertIs(controller.task, active)
            self.assertTrue(callbacks["manual_waiting"]())
            self.assertEqual(controller.manual_position(2), 1)
            self.assertEqual(controller.manual_position(None), 2)
            self.config.config["aihub_automation"]["model"] = "new-model"
            controller.reconfigure()
            self.assertTrue(callbacks["superseded"]())
            self.assertFalse(controller.cancellation.is_set())
            active.completed.emit({}, "")
            self.assertEqual(controller.manual_position(2), 0)
            self.assertEqual(controller.manual_position(None), 1)
            controller.task.completed.emit(None, "模拟失败")
            self.assertEqual(controller.manual_position(None), 0)
            controller.task.completed.emit({}, "")
            self.assertFalse(controller._manual_task)
            controller.task.completed.emit({}, "")
            self.assertFalse(controller.busy())

    def test_stop_cancels_active_and_discards_queued_manual_detections(self):
        with patch("ui.aihub_automation.BackgroundTask.start"), patch("ui.aihub_automation.AutomationStore"):
            controller = AutomationController(self.config, self.client)
            self.addCleanup(controller.stop)
            controller.tick()
            controller.tick(manual=True, manual_group_id=1)
            active = controller.task
            controller.stop()
            self.assertTrue(controller.cancellation.is_set())
            self.assertFalse(controller.timer.isActive())
            self.assertFalse(controller.tick())
            self.assertIsNone(controller.manual_position(1))
            active.completed.emit({"continue_queue": True}, "")
            self.assertFalse(controller.busy())

    def test_latest_client_featured_membership_replaces_cached_candidates(self):
        featured = ["S108-Mix", "S045-Pro"]
        self.client.get_featured_providers = lambda: featured
        self.client.get_candidate_pool = lambda: "featured"
        self.excluded.append("S045-Pro")
        before = copy.deepcopy(self.client.cached_data)
        read_snapshot, worker_config = self.capture_reader()

        live = read_snapshot()
        self.assertEqual([row["group_id"] for row in live["monitored_providers"]], [1, 3])
        self.assertEqual([row["group_id"] for row in live["candidate_providers"]], [1])
        featured[:] = ["S001-Pro"]
        live = read_snapshot()
        self.assertEqual([row["group_id"] for row in live["candidate_providers"]], [3])
        self.assertEqual(live["featured_codes"], ["S001-Pro"])
        self.assertEqual(worker_config["aihub_featured_providers"], ["S001-Pro"])
        self.assertEqual(self.client.cached_data, before)

    def test_switching_to_displayed_pool_preserves_visible_order_and_exclusions(self):
        pool = "featured"
        self.client.get_featured_providers = lambda: ["S108-Mix"]
        self.client.get_candidate_pool = lambda: pool
        read_snapshot, worker_config = self.capture_reader()
        self.assertEqual([row["group_id"] for row in read_snapshot()["candidate_providers"]], [1])

        pool = "displayed"
        self.excluded.append("S045-Pro")
        live = read_snapshot()
        self.assertEqual([row["group_id"] for row in live["candidate_providers"]], [1, 3])
        self.assertEqual(live["candidate_providers"], live["monitored_providers"])
        self.assertEqual(worker_config["aihub_candidate_pool"], "displayed")

    def test_legacy_client_falls_back_to_replaced_current_configuration(self):
        self.config.config.update(aihub_candidate_pool="displayed", aihub_featured_providers=[])
        read_snapshot, worker_config = self.capture_reader()
        self.assertEqual([row["group_id"] for row in read_snapshot()["candidate_providers"]], [1, 2, 3])

        self.config.config = {**self.config.config, "aihub_candidate_pool": "featured",
                              "aihub_featured_providers": ["S045-Pro"]}
        live = read_snapshot()
        self.assertEqual([row["group_id"] for row in live["candidate_providers"]], [2])
        self.assertEqual(worker_config["aihub_candidate_pool"], "featured")
        self.assertEqual(worker_config["aihub_featured_providers"], ["S045-Pro"])
        self.assertIsNot(worker_config, self.config.config)

    def test_reference_model_mismatch_leaves_candidates_empty(self):
        self.client.cached_data["reference_model"] = "another-model"
        read_snapshot, _ = self.capture_reader()
        live = read_snapshot()
        self.assertEqual(live["monitored_providers"], [])
        self.assertEqual(live["candidate_providers"], [])
        self.assertEqual(live["candidate_pool"], "featured")


if __name__ == "__main__":
    unittest.main()
