"""Check editable status colors and the two key selectors through the dialogs."""

import copy
import json
import os
import sqlite3
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent, QRect
from PyQt5 import sip
from PyQt5.QtWidgets import QApplication, QDialog
from PyQt5.QtTest import QTest

from core.activity_colors import activity_colors
from core.metric_colors import DEFAULT_METRIC_COLOR_RANGES, metric_color_ranges
from core.config_manager import ConfigManager
from core.aihub_quality import EXPECTED
from ui.aihub_automation import AutomationController, AutomationSettingsDialog, AutomationStatusDialog, ObservationHistoryDialog
from ui.settings_dialog import SettingsDialog
from ui.styles import get_main_stylesheet
from ui.history_storage import HistoryStorageDialog
from ui.iq_scores import record_version


class KeyControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = ConfigManager(directory.name)
        self.config.config.update(aihub_automation={"key_id": "10", "main_key_id": "20"})

    def tearDown(self):
        for widget in self.app.topLevelWidgets():
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_four_colors_save_and_survive_reloading(self):
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            self.assertEqual(len(dialog.color_buttons), 4)
            dialog.selected_colors["codex"] = "#12ABCD"
            dialog.save_values()
        reloaded = ConfigManager(str(Path(self.config.config_path).parent))
        self.assertEqual(reloaded.get("activity_colors")["codex"], "#12ABCD")
        stylesheet = get_main_stylesheet(1.2, reloaded.get("activity_colors"))
        self.assertEqual(stylesheet.count("border-color: #12ABCD"), 2)
        self.assertEqual(activity_colors({"codex": "invalid"})["codex"], "#E6FF00")

    def test_harness_colors_save_and_survive_reloading(self):
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            dialog.selected_harness_colors["multiple"] = "#AB1212"
            dialog.selected_harness_colors["antigravity"] = "#DDEE22"
            dialog.save_values()
        reloaded = ConfigManager(str(Path(self.config.config_path).parent))
        self.assertEqual(reloaded.get("harness_colors"), {
            "multiple": "#AB1212", "antigravity": "#DDEE22"})

    def test_failed_settings_save_keeps_dialog_open_and_restores_values(self):
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            before = copy.deepcopy(self.config.config)
            dialog.selected_colors["codex"] = "#12ABCD"
            accepted = Mock()
            dialog.settings_saved.connect(accepted)
            with patch.object(self.config, "save_config", return_value=False), \
                    patch("ui.settings_dialog.QMessageBox.warning") as warning:
                dialog.save_values()
        warning.assert_called_once()
        accepted.assert_not_called()
        self.assertEqual(self.config.config, before)
        self.assertNotEqual(dialog.result(), QDialog.Accepted)

    def test_metrics_reference_model_is_available_in_preferences_and_preserves_iq_settings(self):
        self.config.config["aihub_automation"].update(model="iq-model", daily_budget_usd=0)
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            combo = dialog.reference_model
            self.assertEqual(combo.selected_model(), "gpt-6.3-astra")
            combo.load_models({"available_reference_models": ["gpt-6.1-sol", "gpt-6.2-sol"]})
            self.assertEqual(combo.findData("gpt-6.1-sol"), -1)
            self.assertEqual(combo.itemText(combo.findData("gpt-6.2-sol")), "6.2-sol")
            combo.setCurrentIndex(combo.findData("gpt-6.2-sol"))
            dialog.save_values()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        reloaded = ConfigManager(str(Path(self.config.config_path).parent))
        settings = reloaded.get("aihub_automation")
        self.assertEqual(settings["reference_model"], "gpt-6.2-sol")
        self.assertIs(settings["reference_model_explicit"], True)
        self.assertEqual(settings["model"], "iq-model")
        self.assertEqual(settings["main_key_id"], "20")
        self.assertEqual(settings["key_id"], "10")
        self.assertEqual(settings["daily_budget_usd"], 0)
        with patch.object(reloaded, "check_autostart_active", return_value=False):
            again = SettingsDialog(reloaded)
            self.assertEqual(again.reference_model.currentText(), "6.2-sol")
            self.assertEqual(again.reference_model.selected_model(), "gpt-6.2-sol")

    def test_metrics_reference_model_failed_save_rolls_back_selection(self):
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            before = copy.deepcopy(self.config.config)
            dialog.reference_model.set_model("gpt-6.2-sol")
            with patch.object(self.config, "save_config", return_value=False), \
                    patch("ui.settings_dialog.QMessageBox.warning"):
                dialog.save_values()
        self.assertEqual(self.config.config, before)
        self.assertNotEqual(dialog.result(), QDialog.Accepted)

    def test_metric_ranges_save_reload_and_reset_to_existing_defaults(self):
        self.config.config.pop("aihub_metric_color_ranges", None)
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            for key, endpoints in DEFAULT_METRIC_COLOR_RANGES.items():
                for endpoint, value in endpoints.items():
                    self.assertEqual(dialog.metric_range_inputs[key][endpoint].value(), value)
            changes = {
                "multiplier": {"red": 0.125, "green": 0.025},
                "price": {"red": 0.105, "green": 0.051},
                "cache": {"red": 80.5, "green": 95.5},
                "success": {"red": 85.5, "green": 99.5},
                "average": {"red": 18.5, "green": 3.5},
                "tps": {"red": 0.0, "green": 90.0},
            }
            for key, endpoints in changes.items():
                for endpoint, value in endpoints.items():
                    dialog.metric_range_inputs[key][endpoint].setValue(value)
            dialog.save_values()
            reloaded = ConfigManager(str(Path(self.config.config_path).parent))
            self.assertEqual(reloaded.get("aihub_metric_color_ranges"), changes)
            again = SettingsDialog(reloaded)
            self.assertEqual(again.metric_range_inputs["multiplier"]["red"].value(), 0.125)
            self.assertEqual(again.metric_range_inputs["average"]["red"].value(), 18.5)
            self.assertEqual(again.metric_range_inputs["average"]["green"].value(), 3.5)
            self.assertEqual(again.metric_range_inputs["average"]["red"].suffix(), " 秒")
            again.reset_metric_ranges()
            again.save_values()
        final = ConfigManager(str(Path(self.config.config_path).parent))
        self.assertEqual(final.get("aihub_metric_color_ranges"), DEFAULT_METRIC_COLOR_RANGES)

    def test_metric_invalid_equal_or_reversed_bounds_leave_config_unsaved(self):
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            before = copy.deepcopy(self.config.config)
            for key in DEFAULT_METRIC_COLOR_RANGES:
                for red, green in ((50, 50), (10, 20) if key in ("multiplier", "price", "average") else (80, 60)):
                    with self.subTest(metric=key, red=red, green=green):
                        dialog.reset_metric_ranges()
                        dialog.metric_range_inputs[key]["red"].setValue(red)
                        dialog.metric_range_inputs[key]["green"].setValue(green)
                        with patch.object(self.config, "save_config") as save, \
                                patch("ui.settings_dialog.QMessageBox.warning") as warning:
                            dialog.save_values()
                        warning.assert_called_once()
                        save.assert_not_called()
                        self.assertEqual(self.config.config, before)
                        self.assertNotEqual(dialog.result(), QDialog.Accepted)

    def test_invalid_stored_metric_ranges_fall_back_per_metric(self):
        custom = {"red": 20, "green": 80}
        for invalid in (None, {}, {"red": "bad", "green": 80}, {"red": 60, "green": 60},
                        {"red": float("nan"), "green": 80}, {"red": 20, "green": float("inf")},
                        {"red": -1, "green": 80}, {"red": 20, "green": 101}):
            with self.subTest(invalid=invalid):
                ranges = metric_color_ranges({"cache": invalid, "tps": custom})
                self.assertEqual(ranges["cache"], DEFAULT_METRIC_COLOR_RANGES["cache"])
                self.assertEqual(ranges["tps"], custom)
        ranges = metric_color_ranges()
        ranges["tps"]["red"] = 999
        self.assertEqual(metric_color_ranges()["tps"]["red"], 30)

    def test_legacy_metric_ranges_keep_existing_values_and_supply_average_defaults(self):
        legacy = {key: dict(endpoints) for key, endpoints in DEFAULT_METRIC_COLOR_RANGES.items()
                  if key != "average"}
        legacy["tps"] = {"red": 20, "green": 90}
        self.config.config["aihub_metric_color_ranges"] = legacy
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
            for endpoint, value in DEFAULT_METRIC_COLOR_RANGES["average"].items():
                self.assertEqual(dialog.metric_range_inputs["average"][endpoint].value(), value)
            self.assertEqual(dialog.metric_range_inputs["tps"]["green"].value(), 90)
        for invalid in ({"red": 5, "green": 15}, {"red": 5, "green": 5},
                        {"red": float("inf"), "green": 5}, {"red": 15, "green": -1}):
            with self.subTest(invalid=invalid):
                normalized = metric_color_ranges({**legacy, "average": invalid})
                self.assertEqual(normalized["average"], DEFAULT_METRIC_COLOR_RANGES["average"])
                self.assertEqual(normalized["tps"], legacy["tps"])

    def test_status_notices_update_when_history_is_cached(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            dialog.refresh({})
            dialog.refresh({"history_error": "统计读取失败", "use_observation": {"state": "awaiting_usage"}})
        self.assertIn("统计读取失败", dialog.summary.text())
        self.assertIn("等待可归属", dialog.summary.toolTip())

    def test_compact_iq_detail_prioritizes_images_and_bounds_explanations(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.manage_keys = Mock()
        drawing = ('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400">'
                   '<rect width="800" height="400" fill="black"/></svg>')
        names = ("综合题", "世界地图", "人体骨架")
        results = {name: {"svg": drawing, "score": 90, "reason": "较长说明" * 200} for name in names}
        results["综合题"]["number"] = 21
        record = {"id": 1, "group_id": 1, "model": "gpt-example", "started": 1,
                  "finished": 2, "status": "passed", "expected": json.dumps(EXPECTED),
                  "answer": json.dumps(results), "detail": "完整说明" * 300}
        with patch("ui.aihub_automation.BackgroundTask.start"), patch(
                "ui.display_geometry.display_work_area", return_value=QRect(8, 8, 1264, 884)):
            dialog = AutomationStatusDialog(controller)
            dialog.show()
            self.app.processEvents()
            dialog.rounds.blockSignals(True)
            dialog.rounds.addItem("测试记录", record)
            dialog.rounds.blockSignals(False)
            dialog.loaded_record = (record_version(dialog.record_scope, record), record)
            dialog.render_record()
            self.app.processEvents()
            self.assertFalse(dialog.details_scroll.isVisible())
            self.assertGreater(dialog.preview_row.height(), dialog.height() * 0.5)
            self.assertNotIn("完整说明", dialog.verdict.text())
            self.assertIn("完整说明", dialog.record_details.toPlainText())
            self.assertLessEqual(dialog.record_details.height(), 108)
            for name, preview in dialog.previews.items():
                self.assertIn("90 分", dialog.preview_titles[name].text())
                self.assertIn("#67D6FF", dialog.preview_titles[name].text())
                self.assertNotIn("较长说明", preview.toPlainText())
                self.assertTrue(preview.drawing)
            dialog.details_toggle.setChecked(True)
            self.app.processEvents()
            self.assertTrue(dialog.details_scroll.isVisible())
            self.assertLessEqual(dialog.details_scroll.height(), 220)
            self.assertTrue(all(preview.height() >= 200 for preview in dialog.previews.values()))
            dialog.reject()

    def test_iq_details_and_actions_fit_short_remote_desktop(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.manage_keys = Mock()
        with patch("ui.aihub_automation.BackgroundTask.start"), patch(
                "ui.display_geometry.display_work_area", return_value=QRect(8, 8, 784, 464)):
            dialog = AutomationStatusDialog(controller)
            dialog.show()
            self.app.processEvents()
            dialog.details_toggle.setChecked(True)
            self.app.processEvents()
            dialog._display_fit.fit()
            self.app.processEvents()
            self.assertTrue(QRect(8, 8, 784, 464).contains(dialog.frameGeometry()))
            self.assertGreaterEqual(dialog.preview_row.height(), 120)
            for button in (dialog.test, dialog.details_toggle):
                self.assertTrue(dialog.rect().contains(button.mapTo(dialog, button.rect().bottomRight())))
            self.assertTrue(dialog.details_scroll.verticalScrollBar().maximum() > 0)
            dialog.reject()

    def test_stop_cancels_pending_startup_before_it_can_run(self):
        controller = AutomationController(self.config, Mock())
        controller.engine.tick = Mock()
        controller.startup_timer.setInterval(0)
        controller.stop()
        QTest.qWait(20)
        controller.engine.tick.assert_not_called()
        self.assertIsNone(controller.task)

    def test_closed_status_cancels_key_refresh_and_ignores_late_history(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.manage_keys = Mock()
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            task = dialog.task
            summary = dialog.summary.text()
            dialog.reject()
            task.completed.emit(None, "late error")
            dialog.refresh({"message": "late status"})
            self.app.processEvents()
        controller.manage_keys.assert_not_called()
        self.assertFalse(dialog.key_timer.isActive())
        self.assertEqual(dialog.summary.text(), summary)
        self.assertNotIn("late error", dialog.verdict.text())

    def test_destroyed_status_disconnects_background_history(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            task = dialog.task
            task.setParent(None)
            try:
                self.assertEqual(task.receivers(task.completed), 1)
                dialog.reject()
                dialog.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                self.assertTrue(sip.isdeleted(dialog))
                self.assertEqual(task.receivers(task.completed), 0)
                task.completed.emit(None, "late error")
                self.app.processEvents()
            finally:
                task.deleteLater()

    def test_connection_failure_preserves_configured_keys_without_verified_groups(self):
        self.config.config["aihub_automation"].update(key_name="测试", main_key_name="自动")
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.cancellation.clear()
        controller.status.update(main_group="S001-Pro", test_group="S002-Pro")
        controller._finished(None, "登录失败")
        self.assertEqual(controller.status["main_key_name"], "自动")
        self.assertEqual(controller.status["test_key_name"], "测试")
        self.assertEqual(controller.status["main_group"], "待读取")
        self.assertEqual(controller.status["test_group"], "待读取")
        controller._progress({"iq": "unknown", "message": "网络中断"})
        self.assertEqual(controller.status["main_key_name"], "自动")
        with patch.object(controller, "tick"):
            controller.reconfigure()
        self.assertEqual(controller.status["test_key_name"], "测试")

    def test_reconfigure_during_key_read_discards_old_account_and_resumes(self):
        controller = AutomationController(self.config, Mock())
        controller._stop_timers()
        controller.timer.start()
        controller.key_state = {"keys": [{"id": "20", "name": "old account"}]}
        self.addCleanup(controller.stop)
        with patch("ui.aihub_automation.BackgroundTask.start"), patch.object(controller, "tick") as tick:
            controller.manage_keys()
            task = controller.management_task
            self.config.config["aihub_email"] = "changed@example.invalid"
            controller.reconfigure()
            self.assertEqual(controller.key_state, {})
            tick.assert_not_called()
            task.completed.emit({"keys": [{"id": "20", "name": "old account", "group": "old group"}],
                                 "groups": []}, "")
            self.assertIsNone(controller.management_task)
            self.assertEqual(controller.key_state, {})
            self.assertNotEqual(controller.status.get("main_group"), "old group")
            tick.assert_called_once_with()

    def test_appearance_changes_keep_active_detection_and_key_bindings(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.cancellation.clear()
        controller.key_state = {"keys": [{"id": "10", "group": "S108-Mix"}]}
        revision = controller._configuration_revision
        self.config.config.update(scale=1.5, opacity=0.8, activity_colors={"idle": "#FFEE00"})
        with patch.object(controller, "tick"):
            controller.reconfigure_if_changed()
        self.assertFalse(controller.cancellation.is_set())
        self.assertEqual(controller._configuration_revision, revision)
        self.assertEqual(controller.key_state["keys"][0]["group"], "S108-Mix")
        self.config.config["aihub_automation"]["model"] = "changed-model"
        with patch.object(controller, "tick"):
            controller.reconfigure_if_changed()
        self.assertTrue(controller.cancellation.is_set())
        self.assertGreater(controller._configuration_revision, revision)

    def test_key_read_preserves_verified_groups_when_history_is_locked(self):
        controller = AutomationController(self.config, Mock())
        controller._stop_timers()
        self.addCleanup(controller.stop)
        controller.store = Mock()
        controller.store.history.side_effect = sqlite3.OperationalError("locked")
        result = {"keys": [{"id": "20", "name": "自动", "group_id": 2, "group": "S002-Pro"},
                           {"id": "10", "name": "测试", "group_id": 1, "group": "S001-Pro"}],
                  "groups": []}
        with patch("ui.aihub_automation.BackgroundTask.start"):
            controller.manage_keys()
            controller.management_task.completed.emit(result, "")
        self.assertIsNone(controller.management_task)
        self.assertEqual(controller.status["main_group"], "S002-Pro")
        self.assertEqual(controller.status["test_group"], "S001-Pro")
        self.assertIn("历史", controller.status["history_error"])
        controller.store.history.side_effect = None
        controller.store.history.return_value = ([], [])
        controller.store.group_names.return_value = {}
        with patch("ui.aihub_automation.BackgroundTask.start"):
            controller.manage_keys()
            controller.management_task.completed.emit(result, "")
        self.assertNotIn("history_error", controller.status)

    def test_auth_check_runs_in_background_once_and_closes_session(self):
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
        client = Mock()
        client.fetch_usage.return_value = {"success": True}
        with patch("ui.settings_dialog.CodexUsageClient", return_value=client), \
                patch("ui.aihub_automation.BackgroundTask.start") as start:
            dialog.test_auth()
            task = dialog.auth_task
            dialog.test_auth()
            start.assert_called_once()
            client.fetch_usage.assert_not_called()
            self.assertFalse(dialog.btn_test_auth.isEnabled())
            result = task.work()
        client.fetch_usage.assert_called_once_with(force=True)
        client.session.close.assert_called_once()
        with patch("ui.settings_dialog.QMessageBox.information") as information:
            dialog._auth_test_completed(result, "")
        information.assert_called_once()
        self.assertIsNone(dialog.auth_task)
        self.assertTrue(dialog.btn_test_auth.isEnabled())

    def test_closed_settings_ignore_late_auth_error(self):
        with patch.object(self.config, "check_autostart_active", return_value=False):
            dialog = SettingsDialog(self.config)
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog.test_auth()
        dialog.reject()
        with patch("ui.settings_dialog.QMessageBox.warning") as warning:
            dialog._auth_test_completed(None, "网络异常")
        warning.assert_not_called()
        self.assertIsNone(dialog.auth_task)

    def test_observation_search_uses_background_snapshot_and_filters_archives(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        store = controller.store = Mock()
        store.decisions.return_value = []
        store.group_names.return_value = {"3": "S003-Pro"}
        store.state.return_value = {}
        store.observation_sessions.return_value = [{
            "started": 1000, "actual_group_id": 3, "end_reason": "配置变化",
            "configuration": {"model": "gpt-6.2-sol", "strategy_version": "review-v2"},
        }]
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = ObservationHistoryDialog(controller)
            store.decisions.assert_not_called()
            task = dialog.task
            dialog.refresh()
            self.assertTrue(dialog._reload_pending)
            dialog._reload_pending = False
            dialog._history_loaded(task.work(), "")
            dialog.search.setText("6.2-sol")
            dialog.render_history()
            self.assertIn("S003-Pro", dialog.records.toPlainText())
            self.assertIn("review-v2", dialog.records.toPlainText())
            dialog.search.setText("review-v2")
            dialog.render_history()
            self.assertIn("已结束的观察会话", dialog.records.toPlainText())
            dialog.state.setCurrentIndex(dialog.state.findData("active"))
            self.assertNotIn("已结束的观察会话", dialog.records.toPlainText())
            store.decisions.assert_called_once()
            dialog.refresh()
            dialog.reject()
            dialog._history_loaded(None, "数据库忙")
            self.assertTrue(dialog._closed)

    def test_settings_exposes_both_roles_with_current_groups(self):
        dialog = AutomationSettingsDialog(self.config)
        dialog.task = Mock()
        dialog.account_loaded(("https://aihub.dog", "example", "secret"), [
            {"id": 10, "name": "测试", "group": {"public_code": "S001-Pro"}},
            {"id": 20, "name": "自动", "group": {"public_code": "S002-Pro"}},
            {"id": 30, "name": "GPT", "group": {"public_code": "S003-Pro"}},
        ], "")
        self.assertEqual(dialog.main_key.currentData(), "20")
        self.assertEqual(dialog.key.currentData(), "10")
        self.assertIn("S002-Pro", dialog.key_groups.text())
        self.assertIn("S001-Pro", dialog.key_groups.text())
        dialog.main_key.setCurrentIndex(dialog.main_key.findData("30"))
        self.assertIn("S003-Pro", dialog.key_groups.text())

    def test_observation_discards_previous_account_read_and_reconnects(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.status = {"scope": "stale-controller-scope"}
        store = controller.store = Mock()
        store.decisions.return_value = []
        store.group_names.return_value = {}
        store.state.return_value = {}
        store.observation_sessions.return_value = []
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = ObservationHistoryDialog(controller)
            old_result = dialog.task.work()
            self.assertNotEqual(old_result[0], "stale-controller-scope")
            self.config.config["aihub_email"] = "another@example.test"
            dialog.records.setPlainText("previous account")
            dialog.refresh()
            self.assertEqual(dialog.records.toPlainText(), "")
            dialog._history_loaded(old_result, "")
            self.assertIsNone(dialog._history)
            new_result = dialog.task.work()
            self.assertNotEqual(new_result[0], old_result[0])
            dialog._history_loaded(new_result, "")
            self.assertEqual(dialog._history[0], new_result[0])
            dialog.close()
            self.assertTrue(dialog._closed)
            dialog.show()
            self.assertFalse(dialog._closed)
            dialog._history_loaded(dialog.task.work(), "")
            controller.updated.emit({})
            self.assertIsNotNone(dialog.task)
            dialog.close()
            dialog._history_loaded(None, "late error")
            self.assertIsNone(dialog.task)
            self.assertNotIn("暂时无法读取", dialog.stats.text())

    def test_storage_reopen_reloads_after_cancelled_background_read(self):
        root = Path(self.config.config_path).parent
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = HistoryStorageDialog(root / "metrics.db", root / "gpu.db", root / "iq.db")
            old_task = dialog.task
            dialog.close()
            self.assertTrue(dialog.cancelled.is_set())
            dialog.show()
            self.assertIs(dialog.task, old_task)
            self.assertTrue(dialog.cancelled.is_set())
            old_task.completed.emit({"result": []}, "")
            self.assertIsNotNone(dialog.task)
            self.assertIsNot(dialog.task, old_task)
            self.assertFalse(dialog.cancelled.is_set())
            dialog.task.completed.emit({"result": []}, "")
            self.assertTrue(dialog.refresh_button.isEnabled())
            self.assertIn("已读取", dialog.status.text())

    def test_window_key_identities_are_read_only_and_groups_can_switch(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.reconfigure = Mock()
        state = {"keys": [{"id": "10", "name": "测试", "group_id": 1, "group": "S001-Pro"},
                          {"id": "20", "name": "自动", "group_id": 2, "group": "S002-Pro"},
                          {"id": "30", "name": "GPT", "group_id": 3, "group": "S003-Pro"}],
                 "groups": [{"id": n, "name": f"S00{n}-Pro"} for n in (1, 2, 3)]}
        controller.key_state = state
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
        dialog.keys_loaded(state, "")
        self.assertFalse(hasattr(dialog, "key_combos"))
        self.assertEqual(dialog.key_labels["main"].text(), "自动")
        self.assertEqual(dialog.key_labels["test"].text(), "测试")
        saved = self.config.get("aihub_automation")
        self.assertEqual(saved["main_key_id"], "20")
        self.assertEqual(saved["key_id"], "10")
        changed = copy.deepcopy(state["keys"])
        changed[1].update(group_id=1, group="S001-Pro")
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog.refresh({"keys": changed})
        self.assertIn("S001-Pro", dialog.key_group_labels["main"].text())
        controller.manage_keys = Mock()
        dialog.group_combos["main"].setCurrentIndex(dialog.group_combos["main"].findData(2))
        dialog.switch_group("main")
        controller.manage_keys.assert_called_once_with("main", 2)
        dialog.done(QDialog.Accepted)

    def test_iq_history_preserves_dialog_with_malformed_payload(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.store = Mock()
        row = {"id": 1, "group_id": 1, "model": "gpt-example",
               "started": 1, "finished": 2, "status": "passed", "expected": "invalid"}
        controller.store.history.return_value = ([row], [])
        controller.store.group_names.return_value = {}
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            task = dialog.task
            task.completed.emit(task.work(), "")
            record_task = dialog.record_task
            record_task.completed.emit({**row, "answer": "invalid"}, "")
            self.assertIn("invalid", dialog.legacy.toPlainText())
            for answer in ("invalid", "[]", json.dumps({"世界地图": [1]})):
                record = {**row, "expected": json.dumps(EXPECTED), "answer": answer}
                dialog.rounds.setItemData(0, record)
                dialog.loaded_record = (record_version(dialog.record_scope, record), record)
                dialog.render_record()
                self.assertIn("无法读取", dialog.verdict.text() +
                              " ".join(preview.toPlainText() for preview in dialog.previews.values()))

    def test_iq_history_discards_previous_account_query(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        controller.store = Mock()
        controller.store.history.return_value = ([], [])
        controller.store.group_names.return_value = {}
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            old_task = dialog.task
            old_scope = dialog.record_scope
            dialog.rounds.blockSignals(True)
            dialog.rounds.addItem("previous account", {"id": 1})
            dialog.rounds.blockSignals(False)
            dialog.switch_view.setPlainText("previous switch")
            self.config.config["aihub_email"] = "another@example.invalid"
            dialog.refresh(controller.status)
            self.assertNotEqual(dialog.record_scope, old_scope)
            self.assertEqual(dialog.rounds.count(), 0)
            self.assertEqual(dialog.switch_view.toPlainText(), "")
            old_task.completed.emit((([
                {"id": 1, "group_id": 1, "model": "gpt-example",
                 "started": 1, "status": "passed", "expected": "{}"}
            ], []), {"1": "previous supplier"}), "")
            self.assertEqual(dialog.rounds.count(), 0)
            self.assertEqual(dialog.names, {})
            self.assertIsNotNone(dialog.task)
            self.assertIsNot(dialog.task, old_task)
            self.assertEqual(dialog.history_request_scope, dialog.record_scope)
            new_task = dialog.task
            new_task.completed.emit(new_task.work(), "")
            self.assertEqual(dialog.rounds.count(), 0)

    def test_iq_history_loads_only_selected_record_and_discards_stale_result(self):
        controller = AutomationController(self.config, Mock())
        controller.stop()
        store = controller.store = Mock()
        store.history.return_value = ([
            {"id": number, "group_id": number, "model": "gpt-example",
             "started": number, "finished": number + 1, "status": "passed",
             "expected": "{}"} for number in (2, 1)
        ], [])
        store.group_names.return_value = {}
        store.record.side_effect = lambda scope, number: {
            **store.history.return_value[0][2 - number], "answer": str(number)}
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            history_task = dialog.task
            history_task.completed.emit(history_task.work(), "")
            store.history.assert_called_once()
            self.assertTrue(store.history.call_args.kwargs["summary"])
            self.assertNotIn("answer", dialog.rounds.currentData())
            first_task = dialog.record_task
            first_result = first_task.work()
            dialog.rounds.setCurrentIndex(1)
            first_task.completed.emit(first_result, "")
            self.assertIsNone(dialog.loaded_record)
            self.assertNotEqual(dialog.record_task, first_task)
            second_task = dialog.record_task
            second_task.completed.emit(second_task.work(), "")
            self.assertEqual(dialog.loaded_record[1]["id"], 1)
            self.assertIn("1", dialog.legacy.toPlainText())
            self.assertEqual(store.record.call_count, 2)
            dialog.render_record()
            self.assertIsNone(dialog.record_task)


if __name__ == "__main__":
    unittest.main()
