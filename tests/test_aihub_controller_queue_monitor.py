"""Offline tests for controller manual queues and emergency health monitoring."""

import os
import sys
import tempfile
import threading
import types
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ui_package = types.ModuleType("ui")
ui_package.__path__ = [os.path.abspath("ui")]
sys.modules.setdefault("ui", ui_package)

from PyQt5.QtCore import QCoreApplication, QEvent, QTimer
from PyQt5.QtWidgets import QApplication

from core.config_manager import ConfigManager
from core.aihub_scheduler import emergency_check as run_emergency_check
from ui.aihub_automation import AutomationController, AutomationStatusDialog


class FakeStore:
    def __init__(self, *_args):
        self.state_value = {"main_last_switch": 123}

    def recover_interrupted(self):
        pass

    def repair_visual_results(self):
        pass

    def latest_provider_tests(self, *_args):
        return {}

    def state(self, _scope):
        return dict(self.state_value)


class ControllerQueueMonitorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = ConfigManager(self.directory.name)
        self.config.config.update(
            aihub_email="test@example.invalid",
            aihub_automation={
                "enabled": True, "quality_enabled": True, "mode": "observe",
                "model": "configured-model", "fingerprint_model": "fingerprint-model",
                "cc_provider_id": "provider", "cc_app_type": "codex",
                "high_frequency_count": 20, "high_monitor_seconds": 5,
                "normal_monitor_seconds": 5, "low_monitor_seconds": 30,
            },
        )
        self.client = SimpleNamespace(
            cached_data={"reference_model": "gpt-6.3-astra", "monitored_providers": []},
            get_excluded_providers=lambda: [],
        )
        self.store = FakeStore()
        self.engine = SimpleNamespace(
            tick=Mock(return_value={}), usage=SimpleNamespace(health=Mock(return_value={"unstable": False})))
        self.single_shots = []
        self.single_shot_patch = patch.object(
            QTimer, "singleShot", side_effect=lambda delay, callback: self.single_shots.append((delay, callback)))
        self.single_shot_patch.start()
        self.addCleanup(self.single_shot_patch.stop)
        self.start_patch = patch("ui.aihub_automation.BackgroundTask.start")
        self.start_patch.start()
        self.addCleanup(self.start_patch.stop)
        self.store_patch = patch("ui.aihub_automation.AutomationStore", return_value=self.store)
        self.engine_patch = patch("ui.aihub_automation.AutomationEngine", return_value=self.engine)
        self.store_patch.start()
        self.engine_patch.start()
        self.addCleanup(self.store_patch.stop)
        self.addCleanup(self.engine_patch.stop)
        self.controller = AutomationController(self.config, self.client)
        self.addCleanup(self.controller.stop)
        self.controller._provider_tests_task = None

    def tearDown(self):
        for widget in self.app.topLevelWidgets():
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_summary_shows_configured_mode_at_start_and_during_manual_probe_failure(self):
        self.controller.stop()
        self.config.config["aihub_automation"]["mode"] = "automatic"
        self.config.config["aihub_candidate_pool"] = "top10_featured"
        controller = AutomationController(self.config, self.client)
        self.controller = controller
        self.addCleanup(controller.stop)
        dialog = AutomationStatusDialog(controller)
        dialog.key_timer.stop()

        def verify_summary():
            self.assertEqual(controller.status["mode"], "automatic")
            self.assertEqual(controller.status["candidate_pool"], "top10_featured")
            self.assertIsNone(controller.status.get("calls_10m"))
            self.assertIn("正式切换 · 候选池 前10 + 精选", dialog.summary.text())
            self.assertIn("近 10 分钟调用数未知", dialog.status_details.text())

        verify_summary()
        controller.tick(manual=True)
        verify_summary()
        controller.task.work()
        self.assertEqual(self.engine.tick.call_args.args[0]["aihub_automation"]["mode"], "observe")
        controller.progress.emit({"mode": "observe", "candidate_pool": "featured"})
        verify_summary()
        controller.task.completed.emit(None, "读取失败")
        verify_summary()
        self.assertIn("读取失败", dialog.summary.text())

    def test_reconfigure_while_waiting_discards_old_account_status_even_with_same_keys(self):
        controller = self.controller
        self.config.config["aihub_automation"].update(main_key_id="20", key_id="10")
        controller.reconfigure_if_changed()
        old_task = controller.task
        old_keys = [{"id": "20", "name": "旧主 Key", "group_id": 1, "group": "旧主组"}]
        old_status = {"keys": old_keys, "calls_10m": 18, "activity": "普通",
                      "recent_tests": [{"id": 11, "group_id": 1}]}
        controller.key_state = {"keys": old_keys}
        controller.progress.emit(old_status)
        self.assertEqual(controller.status["main_group"], "旧主组")

        self.config.config.update(aihub_email="other@example.invalid", aihub_candidate_pool="top10_featured")
        self.config.config["aihub_automation"]["mode"] = "automatic"
        controller.reconfigure_if_changed()
        pending = dict(controller.status)
        self.assertIs(controller.task, old_task)
        self.assertEqual(pending["message"], "设置已更新，当前检测完成后生效")
        self.assertEqual(pending["mode"], "automatic")
        self.assertEqual(pending["candidate_pool"], "top10_featured")
        self.assertEqual(pending["main_group"], "待读取")
        self.assertFalse(controller.key_state)
        for field in old_status:
            self.assertNotIn(field, pending)

        controller.progress.emit({**old_status, "configuration_revision": old_task.configuration_revision})
        self.assertEqual(controller.status, pending)
        old_task.completed.emit(old_status, "")
        self.assertEqual(controller.status, pending)
        self.assertIsNot(controller.task, old_task)

    def test_switch_main_during_probe_keeps_test_task_and_ignores_stale_status(self):
        controller = self.controller
        self.config.config["aihub_automation"].update(main_key_id="20", key_id="10")
        self.store.history = Mock(return_value=([], []))
        self.store.group_names = Mock(return_value={})
        self.engine.manual_switch = Mock(return_value={
            "keys": [{"id": "20", "group_id": 23, "name": "main", "group": "S023"}]})
        completed = []
        controller.main_switch_finished.connect(lambda *args: completed.append(args))
        controller.tick()
        controller._progress({"scheduled": True, "main_group_id": 1})
        original = controller.task
        controller.manage_keys("main", 23)
        result = controller.management_task.work()
        self.assertEqual(self.engine.manual_switch.call_args.args[1:3], ("main", 23))
        controller._keys_finished(result, "")
        self.assertEqual(completed, [(23, "")])
        self.assertIs(controller.task, original)
        self.assertFalse(controller.cancellation.is_set())
        controller._finished({"main_group_id": 1}, "")
        self.assertEqual(controller.status["main_group_id"], 23)

    def test_manual_probe_options_are_queued_shown_and_passed_to_engine(self):
        controller = self.controller
        controller.task = object()
        controller.tick(manual=True, manual_group_id=17,
                        probe_items=["map"], probe_model="custom-model")
        queued = controller.status["probe_queue"]
        self.assertEqual(queued[0]["items"], ["map"])
        self.assertEqual(queued[0]["model"], "custom-model")
        self.assertEqual(queued[0]["group_id"], 17)
        controller.task = None
        controller._dispatch()
        controller.task.work()
        self.assertEqual(controller.engine.tick.call_args.kwargs["probe_items"], ["map"])
        self.assertEqual(controller.engine.tick.call_args.kwargs["probe_model"], "custom-model")
        self.assertTrue(controller.engine.tick.call_args.kwargs["manual"])

    def test_manual_queue_runs_before_auto_continuation(self):
        controller = self.controller
        controller._auto_queue_pending = True
        controller.task = object()
        controller.tick(manual=True, manual_group_id=22,
                        probe_items=["fingerprint"], probe_model="probe-model")
        controller.task = None
        controller._dispatch()
        self.assertIsNotNone(controller.task)
        controller.task.work()
        self.assertEqual(controller.engine.tick.call_args.kwargs["manual_group_id"], 22)
        self.assertFalse(self.single_shots)

    def test_same_group_requests_with_different_probe_options_are_kept(self):
        controller = self.controller
        controller.task = object()
        controller.tick(manual=True, manual_group_id=17,
                        probe_items=["map"], probe_model="model-a")
        controller.tick(manual=True, manual_group_id=17,
                        probe_items=["skeleton"], probe_model="model-b")
        self.assertEqual(len(controller._manual_queue), 2)
        self.assertEqual([row["items"] for row in controller.status["probe_queue"]],
                         [["map"], ["skeleton"]])

    def test_continue_queue_schedules_a_single_one_second_resume(self):
        controller = self.controller
        controller.tick()
        task = controller.task
        task.completed.emit({"continue_queue": True}, "")
        scheduled = [(delay, callback) for delay, callback in self.single_shots if delay == 1000]
        self.assertEqual(len(scheduled), 1)
        controller._dispatch()
        self.assertEqual(len([delay for delay, _ in self.single_shots if delay == 1000]), 1)
        scheduled[0][1]()
        self.assertIsNotNone(controller.task)
        controller.task.work()
        self.assertFalse(controller._auto_queue_pending)

    def test_delayed_resume_waits_for_intervening_work_without_losing_queue(self):
        controller = self.controller
        controller.tick()
        controller.task.completed.emit({"continue_queue": True}, "")
        callback = next(callback for delay, callback in self.single_shots if delay == 1000)
        controller.task = object()
        callback()
        self.assertTrue(controller._auto_queue_pending)
        self.assertFalse(controller._queue_resume_pending)
        controller.task = None
        controller._dispatch()
        self.assertEqual(len([delay for delay, _ in self.single_shots if delay == 1000]), 2)

    def test_usage_health_runs_during_detection_and_merges_only_emergency_status(self):
        controller = self.controller
        controller.engine.usage.health.return_value = {
            "unstable": True, "count_60s": 8, "failed_streak": 1,
        }
        controller.engine.emergency_check = Mock(return_value={
            "main_last_switch": 123, "main_health": {"status": "failed"},
        })
        controller.status["calls_10m"] = 20
        controller.task = object()
        controller._check_usage_health()
        task = controller._usage_health_task
        result = task.work()
        controller._usage_health_finished(result, "")
        self.assertEqual(controller.engine.usage.health.call_args.args[2], 123)
        controller.engine.emergency_check.assert_called_once()
        self.assertEqual(controller.engine.emergency_check.call_args.args[0]["aihub_email"],
                         "test@example.invalid")
        self.assertIsNot(controller.engine.emergency_check.call_args.args[0], self.config.config)
        self.assertEqual(controller.usage_health_timer.interval(), 2000)
        self.assertIsNotNone(controller._usage_health_error_at)
        self.assertEqual(controller.status["main_health"], {"status": "failed"})
        self.assertEqual(controller.status["iq"], "unknown")

    def test_normal_health_poll_skips_market_snapshot_and_defers_database_read(self):
        controller = self.controller
        with patch.object(controller, "_read_snapshot") as read_snapshot, \
                patch.object(self.store, "state", wraps=self.store.state) as read_state:
            controller._check_usage_health()
            read_state.assert_not_called()
            task = controller._usage_health_task
            controller._usage_health_finished(task.work(), "")
            read_state.assert_called_once()
            read_snapshot.assert_not_called()

    def test_detection_defers_initial_market_snapshot_to_worker(self):
        controller = self.controller
        with patch.object(controller, "_read_snapshot", return_value={"success": True}) as read_snapshot:
            controller.tick()
            read_snapshot.assert_not_called()
            controller.task.work()
            read_snapshot.assert_called_once()
            self.assertEqual(controller.engine.tick.call_args.args[1], {"success": True})

    def test_successful_emergency_switch_merges_its_new_state_and_rejects_old_detection_progress(self):
        controller = self.controller
        controller.engine.usage.health.return_value = {
            "unstable": True, "count_60s": 8, "failed_streak": 1,
        }

        def emergency_switch(*_args):
            self.store.state_value["main_last_switch"] = 456
            return {
                "main_last_switch": 456,
                "main_health": {"status": "failed"},
                "routing": "切换已确认",
            }

        controller.engine.emergency_check = Mock(side_effect=emergency_switch)
        updated = Mock()
        controller.updated.connect(updated)
        controller.tick()
        detection_task = controller.task
        controller._check_usage_health()
        health_task = controller._usage_health_task
        result = health_task.work()
        controller._usage_health_finished(result, "")

        self.assertEqual(controller.status["main_last_switch"], 456)
        self.assertEqual(controller.status["main_health"], {"status": "failed"})
        self.assertEqual(updated.call_args.args[0]["main_last_switch"], 456)
        self.assertEqual(updated.call_args.args[0]["routing"], "切换已确认")
        controller._progress({
            "main_health": {"status": "passed"},
            "configuration_revision": controller._configuration_revision,
            "main_switch_revision": detection_task.main_switch_revision,
        })
        controller._finished({"main_health": {"status": "passed"}}, "")
        self.assertEqual(controller.status["main_health"], {"status": "failed"})

    def test_engine_emergency_result_carries_the_committed_switch_time(self):
        self.store.state_value.update(main_group_id=1, main_last_switch=123)
        engine = SimpleNamespace(
            api=object(), identity=("https://aihub.dog", "test@example.invalid"),
            store=self.store, usage=SimpleNamespace(activity=Mock(return_value={"count_10m": 20})),
            _route_lock=threading.RLock(),
        )

        class FakeRouting:
            def __init__(self, _engine, _config, _settings, _snapshot, _scope, status, _cancelled, _reader):
                self.status = status

            def route(self, *_args):
                self.status.update(routing="切换已确认")
                self.store.state_value["main_last_switch"] = 456

        FakeRouting.store = self.store
        with patch("core.aihub_scheduler._binding", return_value=(
                {"group_id": 1}, {"group_id": 2})), \
                patch("core.aihub_scheduler.frequency", return_value="high"), \
                patch("core.aihub_scheduler.Routing", FakeRouting):
            status = run_emergency_check(engine, self.config.config, {}, lambda: False)

        self.assertEqual(status["routing"], "切换已确认")
        self.assertEqual(status["main_last_switch"], 456)

    def test_usage_health_cadence_is_five_when_active_thirty_when_idle_and_two_after_error(self):
        controller = self.controller
        controller.status["calls_10m"] = 20
        controller._set_usage_monitor_interval({"count_60s": 4}, 100)
        self.assertEqual(controller.usage_health_timer.interval(), 5000)

        self.config.config["aihub_automation"]["high_monitor_seconds"] = 17
        controller._set_usage_monitor_interval({"count_60s": 4}, 100)
        self.assertEqual(controller.usage_health_timer.interval(), 17000)
        self.config.config["aihub_automation"]["high_monitor_seconds"] = 5

        controller.status["calls_10m"] = 0
        controller._set_usage_monitor_interval({"count_60s": 0}, 100)
        self.assertEqual(controller.usage_health_timer.interval(), 30000)

        controller._usage_health_error_at = 95
        controller._set_usage_monitor_interval({"count_60s": 4}, 100)
        self.assertEqual(controller.usage_health_timer.interval(), 2000)

    def test_usage_health_clears_error_window_when_failed_streak_is_zero(self):
        controller = self.controller
        controller._usage_health_error_at = 50
        controller.engine.usage.health.return_value = {
            "unstable": False, "count_60s": 2, "failed_streak": 0,
        }
        controller._check_usage_health()
        task = controller._usage_health_task
        controller._usage_health_finished(task.work(), "")
        self.assertIsNone(controller._usage_health_error_at)

    def test_stale_switch_or_stop_blocks_emergency_state_merge(self):
        controller = self.controller
        controller.engine.usage.health.return_value = {"unstable": True, "count_60s": 8}
        controller.engine.emergency_check = Mock(return_value={"main_health": {"status": "failed"}})
        controller._check_usage_health()
        task = controller._usage_health_task
        result = task.work()
        self.store.state_value["main_last_switch"] = 456
        controller._usage_health_finished(result, "")
        self.assertNotIn("main_health", controller.status)

        self.store.state_value["main_last_switch"] = 123
        controller._check_usage_health()
        task = controller._usage_health_task
        result = task.work()
        controller.stop()
        controller._usage_health_finished(result, "")
        self.assertNotIn("main_health", controller.status)


if __name__ == "__main__":
    unittest.main()
