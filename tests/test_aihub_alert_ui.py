"""Offscreen checks for notice persistence, borders and reference selection."""

import os
import copy
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent, QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QWidget

from core.aihub_alerts import pending_alerts
from core.aihub_automation import options, scope_for
from core.config_manager import ConfigManager
from ui.aihub_automation import (
    AutomationController, AutomationSettingsDialog, AutomationStatusDialog, ObservationHistoryDialog,
)
from ui.aihub_model_selector import ReferenceModelCombo
from ui.floating_widget import AIHubFetchWorker, AlertReasonButton, FloatingWidget
from ui.relay_view import RelayStationView
from ui.styles import get_main_stylesheet
from ui.manual_iq_gallery import ManualIQGallery
from tests.test_aihub_alerts import health_status, recommendation


class BorderWidget(QWidget):
    """Exercise widget methods without starting monitors or the application."""

    aihub_snapshot_updated = pyqtSignal(dict)

    _refresh_border_alert = FloatingWidget._refresh_border_alert
    _set_alert_flash = FloatingWidget._set_alert_flash
    _advance_square_flash = FloatingWidget._advance_square_flash
    _refresh_alert_reason = FloatingWidget._refresh_alert_reason
    _acknowledge_header_alerts = FloatingWidget._acknowledge_header_alerts
    _save_square_alert_state = FloatingWidget._save_square_alert_state
    _refresh_square_alert = FloatingWidget._refresh_square_alert
    _set_status_light_running = FloatingWidget._set_status_light_running
    on_aihub_data_received = FloatingWidget.on_aihub_data_received
    fetch_relay_async = FloatingWidget.fetch_relay_async
    _on_relay_worker_finished = FloatingWidget._on_relay_worker_finished
    _save_aihub_reference_model = FloatingWidget._save_aihub_reference_model
    _on_aihub_configuration_changed = FloatingWidget._on_aihub_configuration_changed
    on_aihub_history_filters_changed = FloatingWidget.on_aihub_history_filters_changed
    _on_square_filters_changed = FloatingWidget._on_square_filters_changed
    update_iq_status = FloatingWidget.update_iq_status
    _sync_mini_group = FloatingWidget._sync_mini_group

    def __init__(self, config, controller):
        super().__init__()
        self.cfg = config
        self.aihub_automation = controller
        self._square_alert_scope = lambda: "square-account"
        self.square_flash_timer = QTimer(self)
        self.square_flash_timer.timeout.connect(self._advance_square_flash)
        self.expanded_container = QWidget(self)
        self.mini_container = QWidget(self)
        self.aihub_client = Mock()
        self.aihub_client.get_excluded_providers.return_value = []
        self.aihub_client.get_featured_providers.return_value = []
        self.aihub_client.get_candidate_pool.return_value = "featured"
        self.aihub_client.snapshot_scope_id.return_value = "test-account"
        self.aihub_client.cached_data = None
        self.square_client = Mock()
        self.on_square_data_received = Mock()
        self.relay_view = Mock()
        self._apply_main_stylesheet = Mock()
        self._aihub_configuration_revision = 0
        self._relay_worker = None
        self._aihub_fetch_worker = None
        self._aihub_refresh_pending = False
        self._square_refresh_pending = False
        self._closing = False
        self.is_mini = True
        self.widget_scale = 1.0
        self.mini_scale = 1.0
        self.get_mini_font_size = Mock(return_value=10)
        self.relay_view.automation_history_button = QPushButton(self)
        self.mini_group_label = QLabel(self)
        self.mini_group_label.sync = Mock()
        self.alert_reason_button = AlertReasonButton(self)
        self.alert_reason_button.clicked.connect(self._acknowledge_header_alerts)
        for container, name in ((self.expanded_container, "MainWidget"), (self.mini_container, "MiniWidget")):
            container.setObjectName(name)
            container.setAttribute(Qt.WA_StyledBackground)
            container.resize(100, 60)
        self.setStyleSheet(get_main_stylesheet(1, {"codex": "#D02020", "both": "#AA00AA"},
                                             aihub_settings=config.get("aihub_automation")))
        controller.alerts_changed.connect(self._refresh_border_alert)
        controller.updated.connect(self.update_iq_status)


class TextStub:
    def __init__(self):
        self.value = ""

    def setText(self, value):
        self.value = value

    def text(self):
        return self.value


class AIHubAlertUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        background = patch("ui.aihub_automation.BackgroundTask.start")
        background.start()
        self.addCleanup(background.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.config = ConfigManager(self.directory.name)
        self.config.set("aihub_automation", {"main_key_id": "20", "key_id": "10"})
        self.controller = self.make_controller(self.config)

    def make_controller(self, config):
        client = Mock(cached_data={})
        client.get_excluded_providers.return_value = []
        with patch.object(AutomationController, "refresh_provider_tests"):
            controller = AutomationController(config, client)
        # Exercise a running controller without letting timers launch unattended work.
        controller._stop_timers()
        self.addCleanup(controller.deleteLater)
        self.addCleanup(controller.stop)
        return controller

    def configure_health_monitor(self, mode="observe"):
        self.config.config["aihub_automation"].update(
            enabled=True, quality_enabled=True, mode=mode,
            cc_provider_id="provider-1", cc_app_type="codex")
        self.controller.engine.usage = Mock()

    def test_usage_health_monitor_runs_in_background_and_calls_emergency_check_for_unstable_health(self):
        self.configure_health_monitor()
        usage = self.controller.engine.usage
        usage.health.return_value = {"unstable": True, "count_60s": 8, "failed_streak": 0}
        settings = options(self.config)
        scope = scope_for(settings, self.config.get("aihub_email", ""))
        state = self.controller.store.state(scope)
        state["main_last_switch"] = 940
        self.controller.store.save_state(scope, state)
        self.controller.engine.emergency_check = Mock(return_value={
            "main_last_switch": 940,
            "main_health": {"status": "failed"},
            "routing": "紧急检查完成",
            "calls_10m": 20,
        })
        with patch("ui.aihub_automation.BackgroundTask.start") as start, \
                patch.object(self.controller, "_settings_identity", return_value=("same",)), \
                patch("ui.aihub_automation.time.time", return_value=1000):
            self.controller._check_usage_health()
            task = self.controller._usage_health_task
            self.assertIsNotNone(task)
            self.assertEqual(self.controller.usage_health_timer.interval(), 5000)
            result = task.work()
            self.assertEqual(result["health"], usage.health.return_value)
            self.assertEqual(result["emergency_status"]["main_last_switch"], 940)
            usage.health.assert_called_once_with("provider-1", "codex", 940, 1000)
            self.controller.engine.emergency_check.assert_called_once()
            self.controller._check_usage_health()
            start.assert_called_once()
            self.controller._usage_health_finished(result, "")
            self.assertEqual(self.controller.status["main_last_switch"], 940)
            self.assertEqual(self.controller.status["routing"], "紧急检查完成")

        usage.health.reset_mock()
        usage.health.return_value = {"unstable": False, "count_60s": 1, "failed_streak": 0}
        self.controller.engine.emergency_check.reset_mock()
        with patch("ui.aihub_automation.BackgroundTask.start"), \
                patch.object(self.controller, "_settings_identity", return_value=("same",)), \
                patch("ui.aihub_automation.time.time", return_value=1004):
            self.controller._check_usage_health()
            task = self.controller._usage_health_task
            result = task.work()
            self.assertIsNone(result["emergency_status"])
            self.controller._usage_health_finished(result, "")
            self.controller.engine.emergency_check.assert_not_called()

    def test_usage_health_monitor_runs_during_detection_and_ignores_patrol_and_late_results(self):
        self.configure_health_monitor("patrol")
        with patch("ui.aihub_automation.BackgroundTask.start"):
            self.controller._check_usage_health()
            self.assertIsNone(self.controller._usage_health_task)

        self.config.config["aihub_automation"]["mode"] = "automatic"
        self.controller.task = object()
        with patch("ui.aihub_automation.BackgroundTask.start"):
            self.controller._check_usage_health()
            self.assertIsNotNone(self.controller._usage_health_task)
            task = self.controller._usage_health_task
            result = task.work()
            self.assertTrue(self.controller.engine.usage.health.called)
            self.controller._usage_health_finished(result, "")
        self.controller.task = None

        with patch("ui.aihub_automation.BackgroundTask.start"), \
                patch.object(self.controller, "_settings_identity", return_value=("same",)):
            self.controller._check_usage_health()
            task = self.controller._usage_health_task
            self.controller._configuration_revision += 1
            result = task.work()
            self.controller._usage_health_finished(result, "")
            self.assertNotIn("main_last_switch", self.controller.status)

        with patch("ui.aihub_automation.BackgroundTask.start"), \
                patch.object(self.controller, "_settings_identity", return_value=("same",)):
            self.controller._check_usage_health()
            task = self.controller._usage_health_task
            self.controller.stop()
            result = task.work()
            self.controller._usage_health_finished(result, "")
            self.assertNotIn("main_last_switch", self.controller.status)

    def test_relay_automation_status_shows_standby_group_and_patrol_progress(self):
        view = RelayStationView(config=self.config)
        view.update_automation_status({
            "mode": "patrol", "standby_group": "Backup <A>",
            "patrol_pending": 2, "patrol_total": 7,
        })
        self.assertIn("备用 Backup &lt;A&gt;", view.automation_live.text())
        self.assertIn("巡查 2/7", view.automation_live.text())
        self.assertIn("巡查 2/7", view.automation_live.toolTip())
        view.update_automation_status({"mode": "patrol", "standby_group": 12,
                                       "patrol_pending": "unknown", "patrol_total": 3})
        self.assertNotIn("待机组", view.automation_live.text())
        self.assertNotIn("巡查 2/7", view.automation_live.text())

    def tearDown(self):
        for widget in self.app.topLevelWidgets():
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.directory.cleanup()

    def test_persistent_scope_and_acknowledgement_survive_controller_restart(self):
        status = health_status()
        self.controller.updated.emit(status)
        restarted = self.make_controller(ConfigManager(self.directory.name))
        self.assertEqual(len(pending_alerts(restarted.alert_state())), 1)
        self.assertNotIn("active_degradation", restarted.alert_state())
        identities = {event["id"] for event in pending_alerts(restarted.alert_state())}
        self.assertTrue(restarted.acknowledge_alerts(restarted.alert_scope(), identities))
        restarted.updated.emit(status)
        again = self.make_controller(ConfigManager(self.directory.name))
        self.assertFalse(pending_alerts(again.alert_state()))
        self.config.config["aihub_email"] = "another@example.invalid"
        self.assertEqual(self.controller.alert_state(), {})
        self.controller.updated.emit(status)
        self.assertEqual(len(pending_alerts(self.controller.alert_state())), 1)

    def test_failed_save_keeps_notice_visible_and_retries_without_duplicates(self):
        with patch.object(self.controller, "_save_alert_state", return_value=False):
            status = health_status()
            self.controller.updated.emit(status)
            self.assertIn("alert_error", status)
            scope = self.controller.alert_scope()
            identities = {event["id"] for event in pending_alerts(self.controller.alert_state())}
            self.assertFalse(self.controller.acknowledge_alerts(scope, identities))
        self.controller.updated.emit(health_status())
        self.assertEqual(len(pending_alerts(self.controller.alert_state())), 1)
        restarted = self.make_controller(ConfigManager(self.directory.name))
        self.assertEqual(len(pending_alerts(restarted.alert_state())), 1)

    def test_both_borders_follow_priority_flash_and_latest_activity_after_ack(self):
        self.config.set("activity_colors", {"codex": "#D02020"})
        self.config.set("square_ratio_history", {"square-account": {"events": [self.square_event()]}})
        widget = BorderWidget(self.config, self.controller)
        widget._refresh_border_alert()
        self.assertEqual(widget._border_alert_kind, "square")
        self.controller.updated.emit(recommendation())
        widget._refresh_border_alert()
        self.assertEqual(widget._border_alert_kind, "square")
        self.controller.updated.emit(health_status())
        widget._refresh_border_alert()
        self.assertEqual(widget._border_alert_kind, "degradation")
        widget._set_status_light_running(True, True)
        for expected in ("#e6ff00", "#00c8ff"):
            for container in (widget.expanded_container, widget.mini_container):
                self.assertEqual(container.grab().toImage().pixelColor(49, 1).name(), expected)
            widget._advance_square_flash()
        degradation = {event["id"] for event in pending_alerts(self.controller.alert_state())
                       if event["kind"] == "degradation"}
        self.controller.acknowledge_alerts(self.controller.alert_scope(), degradation)
        self.assertEqual(widget._border_alert_kind, "square")
        identities = {event["id"] for event in pending_alerts(self.controller.alert_state())}
        self.controller.acknowledge_alerts(self.controller.alert_scope(), identities)
        self.assertEqual(widget._border_alert_kind, "square")
        self.config.set("square_ratio_history", {})
        widget._set_status_light_running(True, False)
        widget._refresh_border_alert()
        self.assertFalse(widget.square_flash_timer.isActive())
        for container in (widget.expanded_container, widget.mini_container):
            self.assertEqual(container.grab().toImage().pixelColor(49, 1).name(), "#d02020")

    def test_acknowledgement_refreshes_both_tooltips_without_another_engine_update(self):
        widget = BorderWidget(self.config, self.controller)
        self.controller.cancellation.clear()
        status = {**health_status(), **recommendation(), "iq": "passed"}
        self.controller.progress.emit(status)
        for button in (widget.relay_view.automation_history_button, widget.mini_group_label):
            self.assertIn("待确认 AIHub 提醒 2 条", button.toolTip())
        degradation = {event["id"] for event in pending_alerts(self.controller.alert_state())
                       if event["kind"] == "degradation"}
        self.assertTrue(self.controller.acknowledge_alerts(self.controller.alert_scope(), degradation))
        self.assertEqual(widget._border_alert_kind, "")
        for button in (widget.relay_view.automation_history_button, widget.mini_group_label):
            self.assertIn("待确认 AIHub 提醒 1 条", button.toolTip())
            self.assertIn("主分组质量 未通过", button.toolTip())
        remaining = {event["id"] for event in pending_alerts(self.controller.alert_state())}
        self.assertTrue(self.controller.acknowledge_alerts(self.controller.alert_scope(), remaining))
        self.assertEqual(widget._border_alert_kind, "")
        for button in (widget.relay_view.automation_history_button, widget.mini_group_label):
            self.assertNotIn("待确认 AIHub 提醒", button.toolTip())
            self.assertIn("主分组质量 未通过", button.toolTip())
        self.assertEqual(widget._mini_group_color, "#EF4444")

    @staticmethod
    def square_event(identity=1):
        return {"id": identity, "name": "cc2", "before": "0.4", "after": "0.3",
                "at": 100, "confirmed": False}

    def test_header_lists_all_causes_and_click_persists_confirmation(self):
        self.controller.status["group_names"] = {"1": "S108-Mix", "2": "S045-Pro"}
        self.config.set("square_ratio_history", {"square-account": {"events": [self.square_event()]}})
        widget = BorderWidget(self.config, self.controller)
        self.controller.updated.emit({**health_status(), **recommendation(), **self.controller.status})
        button = widget.alert_reason_button
        for text in ("主分组降智", "S108-Mix", "建议切换", "S045-Pro", "Square 倍率变动", "0.4× → 0.3×", "点击停止闪烁"):
            self.assertIn(text, button.text())
        self.assertIn("主分组检测未通过", button.toolTip())
        button.click()
        self.assertFalse(widget.square_flash_timer.isActive())
        self.assertFalse(button.isEnabled())
        self.assertEqual(button.text(), "")
        for container in (widget.expanded_container, widget.mini_container):
            self.assertEqual(container.property("aihub_flash"), "")
            self.assertEqual(container.property("square_flash"), "")
        restarted = self.make_controller(ConfigManager(self.directory.name))
        self.assertFalse(pending_alerts(restarted.alert_state()))
        saved = ConfigManager(self.directory.name).get("square_ratio_history")["square-account"]
        self.assertTrue(saved["events"][0]["confirmed"])
        self.controller.updated.emit(health_status(test_id=999))
        self.assertTrue(widget.square_flash_timer.isActive())
        self.assertTrue(button.isEnabled())

    def test_header_uses_persisted_group_names_before_first_refresh(self):
        from core.aihub_automation import options, scope_for
        scope = scope_for(options(self.config), self.config.get("aihub_email", ""))
        self.controller.store.group_names(scope, {1: "S108-Mix"})
        self.controller._track_alerts(health_status())
        widget = BorderWidget(self.config, self.controller)
        widget._refresh_border_alert()
        self.assertIn("S108-Mix", widget.alert_reason_button.text())
        self.assertNotIn("#1", widget.alert_reason_button.text())

    def test_header_confirm_failure_keeps_blink_and_allows_retry(self):
        widget = BorderWidget(self.config, self.controller)
        self.controller.updated.emit(health_status())
        with patch.object(self.controller, "_save_alert_state", return_value=False):
            widget.alert_reason_button.click()
        self.assertTrue(widget.square_flash_timer.isActive())
        self.assertIn("保存失败", widget.alert_reason_button.text())
        self.assertEqual(len(pending_alerts(self.controller.alert_state())), 1)
        widget.alert_reason_button.click()
        self.assertFalse(widget.square_flash_timer.isActive())

    def test_header_acknowledges_snapshot_and_preserves_later_events(self):
        widget = BorderWidget(self.config, self.controller)
        self.controller.updated.emit(health_status())
        self.controller._track_alerts(health_status(test_id=999))
        widget.alert_reason_button.click()
        self.assertEqual([event["test_id"] for event in pending_alerts(self.controller.alert_state())], [999])
        self.assertTrue(widget.square_flash_timer.isActive())
        self.assertIn("主分组降智", widget.alert_reason_button.text())

    def test_header_confirmation_keeps_current_account_events_separate(self):
        widget = BorderWidget(self.config, self.controller)
        self.controller.updated.emit(health_status())
        previous_scope = self.controller.alert_scope()
        self.config.set("aihub_email", "other@example.invalid")
        self.controller._track_alerts(health_status(test_id=999))
        widget.alert_reason_button.click()
        self.assertEqual([event["test_id"] for event in pending_alerts(self.controller.alert_state())], [999])
        self.assertFalse(pending_alerts(self.controller._alert_states[previous_scope]))

    def test_long_header_reason_keeps_title_and_controls_inside_window(self):
        widget = QWidget()
        layout = QHBoxLayout(widget)
        title = QPushButton("状态小组件")
        button = AlertReasonButton()
        controls = QPushButton("IQ   −   ⚙")
        layout.addWidget(title)
        layout.addWidget(button, 1)
        layout.addWidget(controls)
        widget.resize(500, 50)
        widget.show()
        self.app.processEvents()
        width = widget.width()
        button.setEnabled(True)
        button.setText("主分组降智 · S108-Mix " * 100)
        self.app.processEvents()
        self.assertEqual(widget.width(), width)
        self.assertLess(controls.geometry().right(), width)
        self.assertGreater(button.width(), 0)
        self.assertFalse(button.grab().isNull())

    def test_settings_keep_reference_model_iq_and_color_pairs_independent(self):
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config)
        self.assertEqual(options(self.config)["reference_model"], "gpt-6.3-astra")
        self.assertEqual(dialog.selected_reference_model(), "gpt-6.3-astra")
        dialog.reference_model.load_models({
            "available_reference_models": ["gpt-6.3-sol"]})
        dialog.reference_model.setCurrentIndex(dialog.reference_model.findData("gpt-6.3-sol"))
        dialog.model.setCurrentText("gpt-6.2-sol")
        dialog.selected_alert_colors["degradation"] = ["#123456", "#654321"]
        dialog.selected_alert_colors["recommendation"] = ["#ABCDEF", "#FEDCBA"]
        dialog.spins["high_frequency_count"].setValue(25)
        self.assertIn("达到 25 次", dialog.schedule_note.text())
        self.assertIn("默认值 · 高频 20 次 / 5 分钟", dialog.schedule_note.text())
        with patch("ui.aihub_automation.read_password", return_value=""):
            dialog.save()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        saved = ConfigManager(self.directory.name).get("aihub_automation")
        self.assertEqual(saved["model"], "gpt-6.2-sol")
        self.assertEqual(saved["reference_model"], "gpt-6.3-sol")
        self.assertIs(saved["reference_model_explicit"], True)
        self.assertEqual(saved["degradation_alert_colors"], ["#123456", "#654321"])
        self.assertEqual(saved["recommendation_alert_colors"], ["#ABCDEF", "#FEDCBA"])

    def test_rollback_settings_roundtrip_and_dynamic_defaults(self):
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config)
        dialog.rollback_enabled.setChecked(False)
        dialog.spins["rollback_failures"].setValue(4)
        dialog.spins["rollback_window_minutes"].setValue(12)
        dialog.spins["unstable_minutes"].setValue(45)
        dialog.rollback_types["server"].setChecked(False)
        dialog.rollback_types["rate_limit"].setChecked(True)
        note = dialog.section_notes["rollback"].text()
        for text in ("12 分钟", "4 次", "45 分钟", "默认", "10 分钟", "3 次", "30 分钟"):
            self.assertIn(text, note)
        with patch("ui.aihub_automation.read_password", return_value=""):
            dialog.save()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        saved = ConfigManager(self.directory.name).get("aihub_automation")
        self.assertFalse(saved["rollback_enabled"])
        self.assertEqual(saved["rollback_failures"], 4)
        self.assertEqual(saved["rollback_error_types"], ["network", "rate_limit"])

    def test_schedule_descriptions_follow_all_current_controls_and_label_defaults(self):
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config)
        values = {"high_frequency_count": 37, "high_interval_minutes": 7,
                  "normal_interval_minutes": 13, "low_interval_minutes": 41,
                  "cooldown_minutes": 19, "min_improvement_percent": 23,
                  "daily_test_limit": 7, "daily_budget_usd": 2.5, "test_reserve_usd": 0.125}
        for name, value in values.items():
            dialog.spins[name].setValue(value)
        expected = {
            "high": ("达到 37 次", "每 7 分钟", "默认阈值 20 次", "间隔 5 分钟"),
            "normal": ("至少 5 次且少于 37 次", "每 13 分钟", "默认高频阈值 20 次", "普通间隔 10 分钟"),
            "low": ("每 41 分钟", "默认 30 分钟", "空闲 30 分钟且无在途请求"),
            "switch": ("冷却 19 分钟（默认 10 分钟）", "费用改善 23%（默认 15%）",
                       "主组降智、无法判断且缺少有效通过图片", "跳过冷却和费用门槛", "核对服务器回读结果"),
            "budget": ("上限 7 轮", "默认 48 轮", "预算 2.500 美元", "默认 1.000 美元",
                       "每次请求估算 0.125 美元", "默认 0.050 美元"),
        }
        for name, fragments in expected.items():
            for fragment in fragments:
                with self.subTest(section=name, fragment=fragment):
                    self.assertIn(fragment, dialog.section_notes[name].text())
        self.assertIn("指纹和图片分别按到期时间检测", dialog.schedule_note.text())
        self.assertIn("冷却 19 分钟", dialog.main_key.toolTip())
        self.assertIn("达到 37 次调用", dialog.key.toolTip())
        self.assertIn("默认值 · 高频 20 次 / 5 分钟", dialog.schedule_note.text())
        self.assertIn("每 13 分钟", dialog.schedule_note.text())
        self.assertIn("每 41 分钟", dialog.schedule_note.text())
        self.assertIn("主组降智、无法判断且缺少有效通过图片", dialog.schedule_note.text())
        dialog.spins["daily_test_limit"].setValue(0)
        dialog.spins["daily_budget_usd"].setValue(0)
        self.assertIn("上限 不限", dialog.section_notes["budget"].text())
        self.assertIn("预算 不限", dialog.section_notes["budget"].text())

    def test_fingerprint_model_setting_is_independent_and_can_follow_drawings(self):
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]), \
                patch("ui.aihub_automation.read_password", return_value=""):
            dialog = AutomationSettingsDialog(self.config)
            self.assertFalse(dialog.model.isEditable())
            self.assertFalse(dialog.fingerprint_model.isEditable())
            self.assertEqual(dialog.fingerprint_model.currentText(), "跟随绘图模型")
            dialog.model.setCurrentText("gpt-6.2-sol")
            dialog.fingerprint_model.setCurrentText("gpt-6.3-astra")
            dialog.save()
            reloaded = AutomationSettingsDialog(ConfigManager(self.directory.name))
            self.assertEqual(reloaded.model.currentText(), "gpt-6.2-sol")
            self.assertEqual(reloaded.fingerprint_model.currentText(), "gpt-6.3-astra")
            reloaded.fingerprint_model.setCurrentIndex(0)
            reloaded.save()
            self.assertEqual(ConfigManager(self.directory.name).get("aihub_automation")["fingerprint_model"], "")

    def test_reference_empty_label_and_live_tooltips_describe_aggregate_selection(self):
        self.config.config["aihub_automation"]["reference_model"] = "gpt-6.2-sol"
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config)
        self.assertEqual(dialog.reference_model.itemText(0), "聚合（不筛选模型）")
        self.assertEqual(dialog.reference_model.itemData(0), "")
        self.assertIn("默认 gpt-6.3-astra", dialog.reference_model.toolTip())
        dialog.reference_model.setCurrentIndex(dialog.reference_model.findData("gpt-6.2-sol"))
        dialog.model.setCurrentText("gpt-6.2-sol")
        self.assertIn("当前参考模型 6.2-sol", dialog.reference_model.toolTip())
        self.assertEqual(dialog.selected_reference_model(), "gpt-6.2-sol")
        dialog.reference_model.setCurrentIndex(0)
        self.assertEqual(dialog.selected_reference_model(), "")
        self.assertIn("当前参考模型 聚合", dialog.reference_model.toolTip())
        self.assertNotIn("跟随", dialog.reference_model.toolTip())
        with patch("ui.aihub_automation.read_password", return_value=""):
            dialog.save()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        reloaded = ConfigManager(self.directory.name)
        self.assertEqual(options(reloaded)["reference_model"], "")
        self.assertIs(reloaded.get("aihub_automation")["reference_model_explicit"], True)

    def test_alert_description_explains_current_final_result_policy(self):
        self.config.config["aihub_automation"].update(degradation_alert_colors=["#123456", "#654321"])
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config)
        self.assertIn("当前主分组降智颜色 #123456 / #654321", dialog.alert_note.text())
        with patch("ui.aihub_automation.QColorDialog.getColor", return_value=QColor("#112233")):
            dialog.choose_alert_color("degradation", 0)
        self.assertIn("当前主分组降智颜色 #112233 / #654321", dialog.alert_note.text())
        self.assertIn("当前主分组明确未通过", dialog.alert_note.text())
        self.assertIn("切换确认后解除", dialog.alert_note.text())


    def test_reference_models_from_snapshot_populate_settings(self):
        parent = QWidget()
        parent.controller = self.controller
        self.controller.client.cached_data = {"available_reference_models": ["gpt-6.3-sol", "gpt-6.2-sol"]}
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config, parent)
        self.assertGreater(dialog.reference_model.findText("6.2-sol"), 0)
        self.assertEqual(dialog.selected_reference_model(), "gpt-6.3-astra")

    def test_preferences_entry_finds_snapshot_models_through_parent_dialog(self):
        widget = BorderWidget(self.config, self.controller)
        preferences = QDialog(widget)
        self.controller.client.cached_data = {"available_reference_models": ["gpt-6.3-sol"]}
        self.config.config["aihub_automation"]["reference_model"] = "gpt-6.2-sol"
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config, preferences)
        self.assertGreater(dialog.reference_model.findText("6.3-sol"), 0)
        self.assertEqual(dialog.selected_reference_model(), "gpt-6.2-sol")

    def test_reference_model_labels_preserve_api_identifiers_when_saving(self):
        parent = QWidget()
        parent.controller = self.controller
        self.controller.client.cached_data = {
            "available_reference_models": ["gpt-6.1-sol", "gpt-6.2-sol"]}
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config, parent)
        dialog.reference_model.setCurrentIndex(dialog.reference_model.findData("gpt-6.2-sol"))
        self.assertEqual(dialog.reference_model.currentText(), "6.2-sol")
        self.assertEqual(dialog.selected_reference_model(), "gpt-6.2-sol")
        with patch("ui.aihub_automation.read_password", return_value=""):
            dialog.save()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(self.config.get("aihub_automation")["reference_model"], "gpt-6.2-sol")

    def test_reference_model_choices_refresh_from_polling_without_changing_user_selection(self):
        widget = BorderWidget(self.config, self.controller)
        preferences = QDialog(widget)
        self.controller.client.cached_data = {
            "available_reference_models": ["gpt-6.2-sol"]}
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]):
            dialog = AutomationSettingsDialog(self.config, preferences)
        for index, selection in enumerate(("", "gpt-6.2-sol")):
            with self.subTest(selection=selection):
                if selection:
                    dialog.reference_model.setCurrentIndex(dialog.reference_model.findData(selection))
                else:
                    dialog.reference_model.setCurrentIndex(0)
                model = "gpt-6.3-sol"
                widget.aihub_snapshot_updated.emit({"available_reference_models": [model]})
                self.assertGreater(dialog.reference_model.findData(model), 0)
                self.assertEqual(dialog.selected_reference_model(), selection)
                self.assertEqual(dialog.reference_model.itemData(0), "")

    def test_independent_pairs_render_on_each_size_and_phase(self):
        self.config.config["aihub_automation"].update(
            degradation_alert_colors=["#123456", "#654321"],
            recommendation_alert_colors=["#ABCDEF", "#FEDCBA"])
        widget = BorderWidget(self.config, self.controller)
        for kind, colors in (("degradation", ("#123456", "#654321")),
                             ("recommendation", ("#abcdef", "#fedcba"))):
            for phase, color in zip(("first", "second"), colors):
                widget._set_alert_flash(kind, phase)
                for container in (widget.expanded_container, widget.mini_container):
                    self.assertEqual(container.grab().toImage().pixelColor(49, 1).name(), color)

    def test_worker_passes_reference_model_and_ui_rejects_wrong_scope_or_revision(self):
        self.config.config["aihub_automation"]["reference_model"] = "gpt-6.2-sol"
        widget = BorderWidget(self.config, self.controller)
        client = widget.aihub_client
        client.fetch_data.return_value = {"success": True, "reference_model": "gpt-6.2-sol"}
        worker = AIHubFetchWorker(None, client, force=True, model="gpt-6.2-sol")
        worker.configuration_revision = 0
        widget._aihub_fetch_worker = worker
        worker.aihub_ready.connect(widget.on_aihub_data_received)
        worker.run()
        client.fetch_data.assert_called_once_with(force=True, model="gpt-6.2-sol")
        widget.relay_view.update_aihub_data.assert_called_once()
        widget.relay_view.reset_mock()
        worker.aihub_ready.emit({"success": True, "reference_model": "wrong-model"})
        self.assertFalse(widget.relay_view.update_aihub_data.called)
        client.snapshot_scope_id.return_value = "other-account"
        worker.aihub_ready.emit({"success": True, "reference_model": "gpt-6.2-sol"})
        self.assertFalse(widget.relay_view.update_aihub_data.called)
        widget._aihub_configuration_revision = 1
        worker.run()
        self.assertFalse(widget.relay_view.update_aihub_data.called)

    def test_blank_reference_worker_accepts_aggregate_snapshot(self):
        self.config.config["aihub_automation"].update(reference_model="", reference_model_explicit=True)
        widget = BorderWidget(self.config, self.controller)
        client = widget.aihub_client
        client.fetch_data.return_value = {"success": True, "reference_model": None}
        worker = AIHubFetchWorker(None, client, model="")
        self.addCleanup(worker.deleteLater)
        worker.configuration_revision = 0
        widget._aihub_fetch_worker = worker
        worker.aihub_ready.connect(widget.on_aihub_data_received)
        worker.run()
        client.fetch_data.assert_called_once_with(force=False, model="")
        widget.relay_view.update_aihub_data.assert_called_once()

    def test_decision_history_labels_and_filters_all_modes(self):
        modes = {"off": "旧版关闭切组", "disabled": "关闭检测", "patrol": "巡查",
                 "observe": "观察", "automatic": "正式切换"}
        store = self.controller.store = Mock()
        store.decisions.return_value = [
            {"at": 1000, "mode": mode, "action": "switch", "state": "active",
             "main_group_id": 1, "target_group_id": 2, "reason": f"record-{mode}"}
            for mode in modes
        ]
        store.group_names.return_value = {"1": "主分组", "2": "候选分组"}
        store.state.return_value = {}
        store.observation_sessions.return_value = [{"started": 900, "end_reason": "归档观察"}]
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = ObservationHistoryDialog(self.controller)
            dialog._history_loaded(dialog.task.work(), "")
        text = dialog.records.toPlainText()
        for mode, label in modes.items():
            self.assertIn(f" · {label} · 建议切换", text)
            self.assertIn(f"record-{mode}", text)
        for selected in (*modes, None):
            with self.subTest(mode=selected):
                index = dialog.mode.findData(selected)
                self.assertGreaterEqual(index, 0)
                dialog.mode.setCurrentIndex(index)
                text = dialog.records.toPlainText()
                for mode in modes:
                    self.assertEqual(f"record-{mode}" in text, selected in (None, mode))
                self.assertEqual("归档观察" in text, selected in (None, "observe"))

    def test_decision_history_keeps_missing_and_unknown_modes_explicit(self):
        store = self.controller.store = Mock()
        store.decisions.return_value = [
            {"at": 1000, "reason": "旧记录未保存模式"},
            {"at": 1001, "mode": "future-mode", "reason": "未知模式记录"},
        ]
        store.group_names.return_value = {}
        store.state.return_value = {}
        store.observation_sessions.return_value = []
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = ObservationHistoryDialog(self.controller)
            dialog._history_loaded(dialog.task.work(), "")
        text = dialog.records.toPlainText()
        self.assertEqual(text.count(" · 未知模式 · 建议切换"), 2)
        self.assertNotIn(" · 自动切换 · 建议切换", text)

    def test_decision_summary_conditions_follow_mode_and_preserve_emergency_reason(self):
        reason = "主分组确认降智，候选通过，绕过冷却和费用改善门槛"
        with patch("ui.aihub_automation.BackgroundTask.start"), \
                patch("ui.aihub_automation.time.time", return_value=1000):
            dialog = AutomationStatusDialog(self.controller)
            for mode, expected in (
                ("off", "自动切换已关闭，仅记录推荐"),
                ("disabled", "检测已关闭"),
                ("patrol", "巡查模式仅检测候选，不切换主分组"),
                ("observe", "观察模式，仅记录建议和模拟切换"),
                ("automatic", "执行条件已满足，切组前仍需复核"),
            ):
                with self.subTest(mode=mode):
                    decision = {"mode": mode, "action": "switch", "state": "active",
                                "reason": reason, "blockers": [], "earliest": 900, "expires": 2000}
                    dialog.refresh({"decision": decision, "main_message": "已确认主分组降智"})
                    text = dialog.status_details.text()
                    self.assertIn(expected, text)
                    self.assertIn(reason, text)
                    self.assertIn("已确认主分组降智", text)
                    self.assertEqual("执行条件已满足" in text, mode == "automatic")

    def test_decision_summary_preserves_blockers_and_keep_wait_actions(self):
        with patch("ui.aihub_automation.BackgroundTask.start"), \
                patch("ui.aihub_automation.time.time", return_value=1000):
            dialog = AutomationStatusDialog(self.controller)
            for action, expected in (("keep", "建议保持当前分组"),
                                     ("wait", "等待检测恢复后重新评估"),
                                     ("switch", "等待条件满足后重新评估")):
                for mode in ("off", "observe", "automatic"):
                    with self.subTest(action=action, mode=mode):
                        decision = {"mode": mode, "action": action, "state": "active",
                                    "reason": "决策原因", "expires": 2000,
                                    "blockers": ["冷却中"]}
                        dialog.refresh({"decision": decision})
                        text = dialog.status_details.text()
                        if action != "switch" or mode == "automatic":
                            self.assertIn(expected, text)
                        self.assertIn("冷却中", text)
                        self.assertNotIn("等待主 key 在途请求完成", text)
                        self.assertNotIn("执行条件已满足", text)
            for action, expected in (("keep", "建议保持当前分组"),
                                     ("wait", "等待检测恢复后重新评估")):
                with self.subTest(action=action, blockers=[]):
                    dialog.refresh({"decision": {"mode": "automatic", "action": action,
                                                  "reason": "决策原因", "blockers": []}})
                    self.assertIn(expected, dialog.status_details.text())
                    self.assertNotIn("执行条件已满足", dialog.status_details.text())

    def test_decision_summary_terminal_states_cannot_claim_execution_readiness(self):
        states = (({"state": "active", "expires": 999}, "已过期"),
                  ({"state": "executed"}, "已执行"),
                  ({"state": "invalidated"}, "已失效"),
                  ({"state": "superseded"}, "已替代"))
        with patch("ui.aihub_automation.BackgroundTask.start"), \
                patch("ui.aihub_automation.time.time", return_value=1000):
            dialog = AutomationStatusDialog(self.controller)
            for fields, expected in states:
                with self.subTest(state=fields):
                    decision = {"mode": "automatic", "action": "switch", "reason": "原决策原因",
                                "blockers": [], **fields}
                    dialog.refresh({"decision": decision})
                    self.assertIn(expected, dialog.status_details.text())
                    self.assertIn("本条决策已结束", dialog.status_details.text())
                    self.assertIn("原决策原因", dialog.status_details.text())
                    self.assertNotIn("执行条件已满足", dialog.status_details.text())

    def test_decision_summary_legacy_mode_fallback_and_future_execution_time(self):
        decision = {"action": "switch", "reason": "候选通过", "blockers": [], "expires": 2000}
        with patch("ui.aihub_automation.BackgroundTask.start"), \
                patch("ui.aihub_automation.time.time", return_value=1000):
            dialog = AutomationStatusDialog(self.controller)
            self.config.config["aihub_automation"]["mode"] = "off"
            dialog.refresh({"decision": decision})
            self.assertIn("检测已关闭", dialog.status_details.text())
            dialog.refresh({"mode": "observe", "decision": decision})
            self.assertIn("观察模式，仅记录建议和模拟切换", dialog.status_details.text())
            dialog.refresh({"mode": "automatic", "decision": {**decision, "earliest": 1100}})
            self.assertIn("等待最早执行时间", dialog.status_details.text())
            self.assertNotIn("执行条件已满足", dialog.status_details.text())

    def test_main_health_unknown_is_separate_from_test_key_result(self):
        widget = BorderWidget(self.config, self.controller)
        status = {**health_status(health="unknown"), "iq": "failed", "main_message": "主分组质量待确认"}
        self.controller.updated.emit(status)
        self.assertEqual(widget._border_alert_kind, "")
        self.assertIn("主分组质量 无法判断", widget.mini_group_label.toolTip())
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(self.controller)
            dialog.refresh(status)
            self.assertIn("主分组质量 <b style='color:#94A3B8'>无法判断</b>", dialog.status_details.text())
            stale = {**health_status(), "main_group_id": 2, "iq": "passed"}
            self.controller.updated.emit(stale)
            dialog.refresh(stale)
            self.assertEqual(widget._border_alert_kind, "")
            self.assertIn("主分组质量 无法判断", widget.relay_view.automation_history_button.toolTip())
            self.assertIn("主分组质量 <b style='color:#94A3B8'>无法判断</b>", dialog.status_details.text())
            for health, label, color in (("partial", "部分通过", "#10B981"), ("failed", "未通过", "#EF4444")):
                status = {**health_status(health=health), "iq": "passed"}
                self.controller.updated.emit(status)
                dialog.refresh(status)
                self.assertEqual(widget._border_alert_kind, "degradation" if health == "failed" else "")
                self.assertIn(f"主分组质量 {label}", widget.relay_view.automation_history_button.toolTip())
                self.assertIn(f"主分组质量 <b style='color:{color}'>{label}</b>", dialog.status_details.text())

    def test_dictionary_health_progress_updates_summary_borders_and_persistent_acknowledgement(self):
        widget = BorderWidget(self.config, self.controller)
        self.controller.cancellation.clear()
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(self.controller)
            for health, label, color in (("unknown", "无法判断", "#94A3B8"),
                                         ("passed", "通过", "#10B981"),
                                         ("failed", "未通过", "#EF4444"),
                                         ("partial", "部分通过", "#10B981")):
                with self.subTest(health=health):
                    status = {**health_status(), "main_health": {"status": health}, "iq": "passed"}
                    self.controller.progress.emit(status)
                    self.assertIn(f"主分组质量 {label}", widget.mini_group_label.toolTip())
                    self.assertIn(f"主分组质量 <b style='color:{color}'>{label}</b>", dialog.status_details.text())
                    expected = "degradation" if health == "failed" else ""
                    self.assertEqual(widget._border_alert_kind, expected)
        self.assertEqual(len(pending_alerts(self.controller.alert_state())), 1)
        identities = {event["id"] for event in pending_alerts(self.controller.alert_state())}
        self.assertTrue(self.controller.acknowledge_alerts(self.controller.alert_scope(), identities))
        self.assertEqual(widget._border_alert_kind, "")
        restarted = self.make_controller(ConfigManager(self.directory.name))
        restarted.cancellation.clear()
        restarted.progress.emit(status)
        self.assertFalse(pending_alerts(restarted.alert_state()))

    def test_timer_phase_survives_candidate_scan_until_main_binding_changes(self):
        widget = BorderWidget(self.config, self.controller)
        widget._set_status_light_running(True, True)
        self.controller.updated.emit(recommendation())
        self.assertFalse(widget.square_flash_timer.isActive())
        self.assertIn("点击确认提醒", widget.alert_reason_button.text())
        self.controller.updated.emit(health_status())
        self.assertEqual(widget._border_alert_kind, "degradation")
        widget.square_flash_timer.timeout.emit()
        self.controller.updated.emit({"main_group_id": 1, "iq": "passed", "routing": "切换确认失败"})
        self.assertEqual(widget._border_alert_kind, "degradation")
        for container in (widget.expanded_container, widget.mini_container):
            self.assertEqual(container.property("aihub_flash"), "second")
            self.assertEqual(container.grab().toImage().pixelColor(49, 1).name(), "#00c8ff")
        self.controller.updated.emit({"main_group_id": 2, "iq": "passed"})
        self.assertFalse(widget.square_flash_timer.isActive())
        self.assertIn("点击确认提醒", widget.alert_reason_button.text())
        for container in (widget.expanded_container, widget.mini_container):
            self.assertEqual(container.grab().toImage().pixelColor(49, 1).name(), "#aa00aa")


    def test_controller_ignores_cached_snapshot_for_another_reference_model(self):
        self.config.config["aihub_automation"].update(
            enabled=True, quality_enabled=True, mode="observe", reference_model="gpt-6.3-sol")
        self.controller.client.cached_data = {"success": True, "reference_model": "gpt-6.3-astra",
                                              "monitored_providers": [{"code": "old-provider"}]}
        self.controller.engine.tick = Mock(return_value={})
        self.assertTrue(self.controller.tick())
        self.controller.task.work()
        snapshot = self.controller.engine.tick.call_args.args[1]
        self.assertFalse(snapshot.get("success"))
        self.assertEqual(snapshot["monitored_providers"], [])
        reader = self.controller.engine.tick.call_args.kwargs["snapshot_reader"]
        self.assertEqual(reader()["monitored_providers"], [])
        self.controller.client.cached_data = {"success": True, "reference_model": "gpt-6.3-sol",
                                              "monitored_providers": [{"code": "new-provider"}]}
        self.assertEqual(reader()["monitored_providers"], [{"code": "new-provider"}])

    def test_worker_failure_preserves_reference_scope_for_error_feedback(self):
        self.config.config["aihub_automation"]["reference_model"] = "gpt-6.2-sol"
        widget = BorderWidget(self.config, self.controller)
        client = widget.aihub_client
        client.fetch_data.side_effect = RuntimeError("private error detail")
        worker = AIHubFetchWorker(None, client, model="gpt-6.2-sol")
        self.addCleanup(worker.deleteLater)
        worker.configuration_revision = 0
        widget._aihub_fetch_worker = worker
        worker.aihub_ready.connect(widget.on_aihub_data_received)
        worker.run()
        result = widget.relay_view.update_aihub_data.call_args.args[0]
        self.assertEqual(result["reference_model"], "gpt-6.2-sol")
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "AIHub 刷新失败")

    def test_reference_change_replaces_inflight_fetch_then_polls_selected_model(self):
        self.config.config["aihub_automation"]["reference_model"] = "old-model"
        widget = BorderWidget(self.config, self.controller)
        widget.relay_view._aihub_data = {
            "success": True,
            "reference_model": "old-model",
            "updated_at": "2026-12-14 09:10:11",
            "monitored_providers": [{"code": "old-provider"}],
        }

        def render(data):
            widget.relay_view._aihub_data = dict(data)

        widget.relay_view.update_aihub_data.side_effect = render
        with patch("ui.floating_widget.RelayFetchWorker.start"):
            widget.fetch_relay_async()
            old_worker = widget._aihub_fetch_worker
            old_worker.snapshot_scope = "test-account"
            self.addCleanup(widget._relay_worker.deleteLater)
            self.assertEqual(old_worker.model, "old-model")
            self.config.config["aihub_automation"]["reference_model"] = "new-model"
            widget._on_aihub_configuration_changed()
            self.assertIs(widget._aihub_fetch_worker, old_worker)
            self.assertTrue(widget._aihub_refresh_pending)
            loading = widget.relay_view.update_aihub_data.call_args.args[0]
            self.assertTrue(loading["refreshing"])
            self.assertEqual(loading["reference_model"], "old-model")
            self.assertEqual(loading["updated_at"], "2026-12-14 09:10:11")
            self.assertEqual(loading["monitored_providers"], [{"code": "old-provider"}])
            self.assertEqual(loading["requested_reference_model"], "new-model")
            widget.relay_view.reset_mock()
            widget.aihub_client.cached_data = {"reference_model": "old-model"}
            old_worker.aihub_ready.emit({"success": True, "reference_model": "old-model"})
            old_worker.aihub_ready.emit({"success": True, "reference_model": "new-model"})
            self.assertFalse(widget.relay_view.update_aihub_data.called)
            old_worker.finished.emit()
            replacement = widget._aihub_fetch_worker
            self.assertIsNot(replacement, old_worker)
            self.assertEqual(replacement.model, "new-model")
            self.assertEqual(replacement.configuration_revision, 1)
            self.assertTrue(replacement.force)
            self.assertFalse(widget._aihub_refresh_pending)
            self.assertIsNone(widget.aihub_client.cached_data)
            self.assertEqual(widget.aihub_client.last_fetch_time, 0)
            replacement.snapshot_scope = "test-account"
            old_worker.aihub_ready.emit({"success": True, "reference_model": "new-model"})
            widget.relay_view.update_aihub_data.assert_not_called()
            replacement.aihub_ready.emit({"success": False, "stale": True,
                                           "reference_model": "new-model", "error": "离线",
                                           "updated_at": "2026-12-14 09:20:22",
                                           "monitored_providers": [{"code": "new-provider"}]})
            widget.relay_view.update_aihub_data.assert_called_once()
            failed = widget.relay_view.update_aihub_data.call_args.args[0]
            self.assertEqual(failed["reference_model"], "old-model")
            self.assertEqual(failed["updated_at"], "2026-12-14 09:10:11")
            self.assertEqual(failed["monitored_providers"], [{"code": "old-provider"}])
            self.assertEqual(failed["requested_reference_model"], "new-model")
            self.assertEqual(failed["error"], "离线")
            self.assertIsNone(widget.aihub_client.cached_data)
            replacement.aihub_ready.emit({"success": True, "reference_model": "new-model",
                                           "updated_at": "2026-12-14 09:30:33",
                                           "monitored_providers": [{"code": "new-provider"}]})
            refreshed = widget.relay_view.update_aihub_data.call_args.args[0]
            self.assertEqual(refreshed["reference_model"], "new-model")
            self.assertEqual(refreshed["updated_at"], "2026-12-14 09:30:33")
            self.assertEqual(refreshed["monitored_providers"], [{"code": "new-provider", "featured": False}])
            replacement.finished.emit()
            self.assertIsNone(widget._aihub_fetch_worker)
            widget.fetch_relay_async()
            self.addCleanup(widget._aihub_fetch_worker.deleteLater)
            self.assertEqual(widget._aihub_fetch_worker.model, "new-model")
            self.assertFalse(widget._aihub_fetch_worker.force)

    def test_leaderboard_selection_persists_and_uses_shared_model_on_rapid_switches(self):
        widget = BorderWidget(self.config, self.controller)
        combo = ReferenceModelCombo(self.config, widget, leaderboard=True)
        widget.relay_view = Mock()
        widget.relay_view.aihub_model_combo = combo
        widget.relay_view.aihub_status_lbl = TextStub()
        widget.relay_view._aihub_data = {}
        widget.aihub_automation.client = widget.aihub_client

        def render(data):
            widget.relay_view._aihub_data = dict(data)
            if data.get("refreshing"):
                widget.relay_view.aihub_status_lbl.setText("正在读取")
            elif not data.get("success"):
                widget.relay_view.aihub_status_lbl.setText("⚠️ 旧数据 · 重试中")

        widget.relay_view.update_aihub_data.side_effect = render
        combo.activated[int].connect(widget._save_aihub_reference_model)

        default = "gpt-6.3-astra"
        self.assertEqual(combo.selected_model(), default)
        self.assertEqual(combo.itemText(0), "全模型")
        self.assertFalse(combo.isEditable())
        self.assertIn("立即保存", combo.toolTip())
        widget._aihub_fetch_worker = object()
        reconfigure = patch.object(self.controller, "reconfigure")
        reconfigure.start()
        self.addCleanup(reconfigure.stop)
        widget.on_aihub_data_received({"success": True, "reference_model": default,
                                       "available_reference_models": [default, "gpt-6.2-sol", "gpt-6.3-sol", "new-model"],
                                       "updated_at": "2026-12-14 10:00:00",
                                       "monitored_providers": [{"code": "Astra-Only"}]})
        self.assertEqual(combo.findData(default), combo.currentIndex())
        for model in ("gpt-6.2-sol", "gpt-6.3-sol", ""):
            index = combo.findData(model)
            self.assertGreaterEqual(index, 0)
            combo.setCurrentIndex(index)
            combo.activated[int].emit(index)
            widget._on_aihub_configuration_changed()
            reloaded = ConfigManager(self.directory.name)
            self.assertEqual(options(reloaded)["reference_model"], model)
            settings = reloaded.get("aihub_automation")
            self.assertIs(settings["reference_model_explicit"], True)
            self.assertEqual(settings["key_id"], "10")
            self.assertEqual(widget.relay_view._aihub_data["reference_model"], default)
            self.assertEqual(widget.relay_view._aihub_data["updated_at"], "2026-12-14 10:00:00")
            self.assertEqual(widget.relay_view._aihub_data["monitored_providers"],
                             [{"code": "Astra-Only", "featured": False}])
            self.assertEqual(widget.relay_view.aihub_status_lbl.text(), "正在读取")

        self.assertFalse(combo.isEditable())
        self.assertEqual(combo.findData("new-model"), -1)

        widget.on_aihub_data_received({"success": False, "stale": True,
                                       "reference_model": "", "error": "离线",
                                       "updated_at": "2026-12-14 10:20:00",
                                       "monitored_providers": [{"code": "New-Model"}]})
        self.assertEqual(widget.relay_view._aihub_data["reference_model"], default)
        self.assertEqual(widget.relay_view._aihub_data["monitored_providers"][0]["code"], "Astra-Only")
        self.assertEqual(widget.relay_view._aihub_data["updated_at"], "2026-12-14 10:00:00")
        self.assertEqual(widget.relay_view._aihub_data["requested_reference_model"], "")
        self.assertIn("旧数据", widget.relay_view.aihub_status_lbl.text())
        self.assertIsNone(widget.aihub_client.cached_data)

        widget.on_aihub_data_received({"success": True, "reference_model": "",
                                       "updated_at": "2026-12-14 10:30:00",
                                       "monitored_providers": [{"code": "New-Model"}]})
        self.assertEqual(widget.relay_view._aihub_data["reference_model"], "")
        self.assertEqual(widget.relay_view._aihub_data["updated_at"], "2026-12-14 10:30:00")
        self.assertEqual(widget.relay_view._aihub_data["monitored_providers"],
                         [{"code": "New-Model", "featured": False}])

    def test_leaderboard_failed_save_restores_selection_without_refresh(self):
        widget = BorderWidget(self.config, self.controller)
        widget.relay_view = RelayStationView(widget, config=self.config)
        combo = widget.relay_view.aihub_model_combo
        combo.activated[int].connect(widget._save_aihub_reference_model)
        original = self.config.config.copy()
        combo.setCurrentIndex(0)
        with patch.object(self.config, "save_config", return_value=False), \
                patch("ui.floating_widget.QMessageBox.warning") as warning, \
                patch.object(self.controller, "reconfigure") as reconfigure:
            combo.activated[int].emit(0)
        warning.assert_called_once()
        reconfigure.assert_not_called()
        self.assertEqual(self.config.config, original)
        self.assertEqual(combo.selected_model(), "gpt-6.3-astra")

    def test_forced_refresh_during_fetch_is_coalesced_for_each_service(self):
        for service in ("square", "aihub"):
            with self.subTest(service=service), patch("ui.floating_widget.RelayFetchWorker.start"):
                widget = BorderWidget(self.config, self.controller)
                arguments = {"square": service == "square", "aihub": service == "aihub"}
                field = "_relay_worker" if service == "square" else "_aihub_fetch_worker"
                other = "_aihub_fetch_worker" if service == "square" else "_relay_worker"
                widget.fetch_relay_async(**arguments)
                original = getattr(widget, field)
                for _ in range(3):
                    widget.fetch_relay_async(force=True, **arguments)
                self.assertIs(getattr(widget, field), original)
                original.finished.emit()
                replacement = getattr(widget, field)
                self.assertIsNot(replacement, original)
                self.assertTrue(replacement.force)
                self.assertIsNone(getattr(widget, other))
                replacement.finished.emit()
                self.assertIsNone(getattr(widget, field))
                self.assertIsNone(getattr(widget, other))

    def test_closing_widget_does_not_restart_pending_refresh(self):
        widget = BorderWidget(self.config, self.controller)
        with patch("ui.floating_widget.RelayFetchWorker.start") as start:
            widget.fetch_relay_async()
            workers = (widget._relay_worker, widget._aihub_fetch_worker)
            widget.fetch_relay_async(force=True)
            widget._closing = True
            for worker in workers:
                worker.finished.emit()
            widget.fetch_relay_async(force=True)
            self.assertEqual(start.call_count, 2)
            self.assertIsNone(widget._relay_worker)
            self.assertIsNone(widget._aihub_fetch_worker)

    def test_filter_changes_apply_visible_choices_before_network_refresh(self):
        widget = BorderWidget(self.config, self.controller)
        widget.fetch_relay_async = Mock()
        widget.square_client.get_selected_groups.return_value = ["followed"]
        widget.square_client.get_selected_models.return_value = ["kept-model"]
        kept = {"group_name": "followed", "focus_model": "kept-model"}
        widget.relay_view._square_data = {
            "success": True, "monitored_rows": [kept,
                {"group_name": "removed", "focus_model": "kept-model"},
                {"group_name": "followed", "focus_model": "removed-model"}],
        }
        widget._on_square_filters_changed()
        shown = widget.relay_view.update_square_data.call_args.args[0]
        self.assertEqual(shown["monitored_rows"], [kept])
        self.assertTrue(shown["refreshing"])
        widget.fetch_relay_async.assert_called_once_with(force=True, aihub=False)
        widget.fetch_relay_async.reset_mock()
        widget.relay_view._aihub_data = {"success": True, "reference_model": "gpt-6.3-astra",
                                        "monitored_providers": [
            {"code": "kept"}, {"code": "removed"}]}
        widget.aihub_client.get_excluded_providers.return_value = ["removed"]
        widget.on_aihub_history_filters_changed()
        shown = widget.relay_view.update_aihub_data.call_args.args[0]
        self.assertEqual([row["code"] for row in shown["monitored_providers"]], ["kept"])
        widget.relay_view.aihub_status_lbl.setText.assert_called_with("正在更新")
        widget.fetch_relay_async.assert_called_once_with(force=True, square=False)

    def test_square_fetch_started_before_filter_save_cannot_restore_old_choices(self):
        widget = BorderWidget(self.config, self.controller)
        widget.square_client.get_selected_groups.return_value = ["followed"]
        widget.square_client.get_selected_models.return_value = ["kept-model"]
        widget._refresh_square_alert = Mock()
        current = {"success": True, "selected_groups": ["followed"],
                   "selected_models": ["kept-model"], "monitored_rows": []}
        for changed in ({"selected_groups": ["removed"]},
                        {"selected_models": ["removed-model"]}):
            with self.subTest(changed=changed):
                FloatingWidget.on_square_data_received(widget, {**current, **changed})
                widget.relay_view.update_square_data.assert_not_called()
        widget._square_refresh_pending = True
        FloatingWidget.on_square_data_received(widget, current)
        self.assertTrue(widget.relay_view.update_square_data.call_args.args[0]["refreshing"])
        widget._square_refresh_pending = False
        FloatingWidget.on_square_data_received(widget, current)
        self.assertFalse(widget.relay_view.update_square_data.call_args.args[0]["refreshing"])

    def test_confirmation_button_persists_only_displayed_notices(self):
        self.controller.status = health_status()
        self.controller.updated.emit(self.controller.status)
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(self.controller)
        self.controller._track_alerts(recommendation())
        dialog.confirm_shown_alerts()
        remaining = pending_alerts(self.controller.alert_state())
        self.assertEqual([event["kind"] for event in remaining], ["recommendation"])

    def test_queued_progress_from_old_configuration_cannot_create_wrong_scope_alert(self):
        self.controller._configuration_revision = 1
        self.controller.cancellation.clear()
        self.controller._progress({**health_status(), "configuration_revision": 0})
        self.assertEqual(self.controller.alert_state(), {})
        self.controller._progress({**health_status(), "configuration_revision": 1})
        self.assertEqual(len(pending_alerts(self.controller.alert_state())), 1)

    def test_published_progress_preserves_nested_evidence_before_engine_updates(self):
        self.config.config["aihub_automation"]["enabled"] = True
        published = []
        self.controller.progress.connect(published.append)

        def complete_scan(config, snapshot, cancelled, *, progress, **kwargs):
            status = {**health_status(), **recommendation(), "main_health": {"status": "failed"}}
            progress(status)
            status["main_health"]["status"] = "passed"
            status["decision"]["state"] = "executed"
            status["decision"]["blockers"].clear()
            return status

        self.controller.engine.tick = Mock(side_effect=complete_scan)
        with patch("ui.aihub_automation.BackgroundTask.start"):
            self.assertTrue(self.controller.tick())
            completed = self.controller.task.work()
        self.assertEqual(completed["main_health"]["status"], "passed")
        self.assertEqual(completed["decision"]["state"], "executed")
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["main_health"]["status"], "failed")
        self.assertEqual(published[0]["decision"]["state"], "active")
        self.assertEqual(published[0]["decision"]["blockers"], ["冷却中"])
        self.assertEqual(self.controller.status["main_health"]["status"], "failed")
        self.assertEqual(self.controller.status["decision"]["state"], "active")
        self.assertEqual({event["kind"] for event in pending_alerts(self.controller.alert_state())},
                         {"degradation", "recommendation"})

    def test_both_manual_iq_buttons_ignore_automatic_switches_and_keep_saved_settings(self):
        self.config.config.update(aihub_email="example@example.invalid")
        settings = self.config.config["aihub_automation"]
        settings.update(cc_provider_id="test-provider", model="test-model", mode="off")
        dialog = AutomationStatusDialog(self.controller)
        dialog.key_timer.stop()
        gallery = ManualIQGallery(self.controller)
        gallery.set_provider({"group_id": 1, "code": "First"})
        self.controller.engine.tick = Mock(return_value={"message": "已完成检测"})
        with patch("ui.aihub_automation.BackgroundTask.start"):
            for enabled in (False, True):
                for quality_enabled in (False, True):
                    settings.update(enabled=enabled, quality_enabled=quality_enabled)
                    saved = copy.deepcopy(self.config.config)
                    for button, expected_group in ((dialog.test, None), (gallery.detect_button, 1)):
                        with self.subTest(enabled=enabled, quality_enabled=quality_enabled, group=expected_group):
                            dialog.refresh(self.controller.status)
                            gallery._update_button()
                            self.assertTrue(button.isEnabled(), button.toolTip())
                            button.click()
                            self.controller.task.work()
                            call = self.controller.engine.tick.call_args
                            self.assertTrue(call.kwargs["manual"])
                            self.assertEqual(call.kwargs["manual_group_id"], expected_group)
                            effective = call.args[0]["aihub_automation"]
                            self.assertTrue(effective["enabled"])
                            self.assertTrue(effective["quality_enabled"])
                            self.assertEqual(effective["mode"], "observe")
                            self.assertEqual(self.config.config, saved)
                            self.controller._finished({"message": "已完成检测"}, "")

    def test_both_manual_iq_buttons_require_config_and_respect_busy_work(self):
        self.config.config.update(aihub_email="example@example.invalid")
        settings = self.config.config["aihub_automation"]
        settings.update(enabled=False, quality_enabled=False, cc_provider_id="test-provider", model="test-model")
        dialog = AutomationStatusDialog(self.controller)
        dialog.key_timer.stop()
        gallery = ManualIQGallery(self.controller)
        gallery.set_provider({"group_id": 1, "code": "First"})
        cases = ((settings, "key_id", "测试 key"), (settings, "cc_provider_id", "CC Switch"),
                 (settings, "model", "IQ 检测模型"), (self.config.config, "aihub_email", "AIHub 账号"))
        for target, name, reason in cases:
            previous = target[name]
            for value in ("", "   "):
                with self.subTest(missing=name, value=value):
                    target[name] = value
                    dialog.refresh(self.controller.status)
                    gallery._update_button()
                    for button in (dialog.test, gallery.detect_button):
                        self.assertFalse(button.isEnabled())
                        self.assertIn(reason, button.toolTip())
            target[name] = previous
        for task_name in ("task", "management_task", "review_task"):
            with self.subTest(busy=task_name):
                setattr(self.controller, task_name, object())
                dialog.refresh(self.controller.status)
                gallery._update_button()
                self.assertTrue(dialog.test.isEnabled())
                self.assertTrue(gallery.detect_button.isEnabled())
                self.assertIn("排队", dialog.test.text())
                self.assertIn("排队", gallery.detect_button.text())
                setattr(self.controller, task_name, None)
        dialog.refresh(self.controller.status)
        gallery._update_button()
        self.assertTrue(dialog.test.isEnabled())
        self.assertTrue(gallery.detect_button.isEnabled())

    def test_status_button_tracks_the_explicit_test_group_in_the_manual_queue(self):
        self.config.config.update(aihub_email="example@example.invalid")
        self.config.config["aihub_automation"].update(cc_provider_id="test-provider", model="gpt-6.2-sol")
        self.controller.status.update(test_group_id=17, group_id=23)
        self.controller.management_task = object()
        dialog = AutomationStatusDialog(self.controller)
        dialog.key_timer.stop()

        dialog.test.click()
        self.assertEqual(self.controller.manual_position(17), 1)
        self.assertIsNone(self.controller.manual_position(23))
        self.assertEqual(dialog.test.text(), "排队第 1 位")
        self.assertFalse(dialog.test.isEnabled())

        self.controller.management_task = None
        self.controller._dispatch()
        self.assertEqual(self.controller.manual_group_id, 17)
        self.assertEqual(dialog.test.text(), "检测中…")
        self.assertFalse(dialog.test.isEnabled())
