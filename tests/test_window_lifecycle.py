"""Regressions for disappearing windows, missing tray icons and remote displays."""

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QByteArray, QEventLoop, QMargins, QPoint, QRect, QTimer, Qt
from PyQt5 import sip
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLabel, QSystemTrayIcon, QVBoxLayout, QWidget

from ui.display_geometry import (
    WM_DISPLAYCHANGE, WM_DPICHANGED, WM_POWERBROADCAST, WM_SETTINGCHANGE, WM_WTSSESSION_CHANGE,
    dpi_compensation,
)
from ui.floating_widget import FloatingWidget
from ui.tray_manager import TrayManager
from ui.mini_group_label import MiniGroupLabel
from ui.gpu_view import GPUServerView
from ui.styles import get_main_stylesheet


class DisplayTestWindow(FloatingWidget):
    """Use the production layouts without starting clients, monitors or background work."""

    def __init__(self):
        QWidget.__init__(self)
        self.cfg = Mock()
        self.cfg.get.side_effect = {"always_on_top": False}.get
        self.is_mini = True
        self._user_hidden = self._closing = False
        self._watched_screen = None
        self._last_display_calibration = None
        self._display_update_timer = QTimer(self, singleShot=True)
        self._display_update_timer.timeout.connect(self._run_display_update)
        self._current_devices = []
        self._current_codex_data = self._current_claude_data = {}
        self.quota_tracker = self.claude_tracker = Mock()
        self.gpu_monitor = Mock(persistence_status={})
        self.server_monitor = Mock()
        self.reported_dpr = 1.0
        self.requested_scale = self.widget_scale = self.mini_scale = 1.2
        self.init_window_flags()
        self.init_ui()
        self._mini_main_group = "Test group"

    def devicePixelRatioF(self):
        return self.reported_dpr

    def changeEvent(self, event):
        QWidget.changeEvent(self, event)


class WindowLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_window_uses_tray_only_type_and_topmost_setting(self):
        for topmost in (False, True):
            with self.subTest(topmost=topmost):
                widget = QWidget()
                widget.cfg = {"always_on_top": topmost}
                widget.widget_scale = 1.2
                FloatingWidget.init_window_flags(widget)
                self.assertEqual(widget.windowFlags() & Qt.WindowType_Mask, Qt.Tool)
                self.assertEqual(bool(widget.windowFlags() & Qt.WindowStaysOnTopHint), topmost)
                widget.deleteLater()

    def test_main_group_label_is_transparent_tool_and_follows_mini_owner(self):
        owner = QWidget()
        owner.cfg = {"always_on_top": True}
        owner.is_mini = True
        owner.get_mini_font_size = Mock(return_value=12)
        owner.resize(260, 55)
        owner.move(50, 50)
        label = MiniGroupLabel(owner)
        try:
            owner.show()
            label.sync(owner, "S108-Mix", "#10B981")
            self.assertTrue(label.isVisible())
            self.assertEqual(label.text(), "S108-Mix")
            self.assertEqual(label.windowFlags() & Qt.WindowType_Mask, Qt.Tool)
            self.assertTrue(label.windowFlags() & Qt.WindowTransparentForInput)
            self.assertTrue(label.windowFlags() & Qt.WindowDoesNotAcceptFocus)
            self.assertTrue(label.testAttribute(Qt.WA_TranslucentBackground))
            self.assertTrue(label.testAttribute(Qt.WA_TransparentForMouseEvents))
            self.assertEqual(label.y(), owner.y() + owner.height())
            image = label.grab().toImage()
            self.assertTrue(any(image.pixelColor(x, y).name() == "#10b981"
                                for y in range(image.height()) for x in range(image.width())))
            owner.move(80, 90)
            label.sync(owner, "S045-Pro", "#EF4444")
            self.assertEqual(label.text(), "S045-Pro")
            self.assertIn("#EF4444", label.styleSheet())
            owner.is_mini = False
            label.sync(owner, "S045-Pro", "#EF4444")
            self.assertFalse(label.isVisible())
            owner.is_mini = True
            label.sync(owner, "", "#EF4444")
            self.assertFalse(label.isVisible())
        finally:
            owner.close()
            owner.deleteLater()

    def test_capsule_group_tooltip_and_color_follow_current_main_verdict(self):
        widget = QWidget()
        widget.widget_scale = 1.0
        widget.mini_scale = 1.0
        widget.mini_group_label = QLabel(widget)
        widget.relay_view = Mock()
        widget._sync_mini_group = Mock()
        try:
            for status, color in (("passed", "#10B981"), ("failed", "#EF4444"),
                                  ("partial", "#10B981"), ("unknown", "#94A3B8"),
                                  ("inconclusive", "#F59E0B")):
                with self.subTest(status=status):
                    state = {"main_group": "S108-Mix", "main_group_id": 7,
                             "main_health_group_id": 7, "main_health": status, "iq": "passed"}
                    FloatingWidget.update_iq_status(widget, state)
                    self.assertEqual(widget._mini_group_color, color)
                    self.assertIn("主 Key", widget.mini_group_label.toolTip())
                    widget.relay_view.update_automation_status.assert_called_with(state)
        finally:
            widget.deleteLater()

    def test_square_flash_overrides_and_restores_current_activity_border(self):
        widget = QWidget()
        widget.setStyleSheet(get_main_stylesheet(1, {"both": "#D02020"}, ["#E6FF00", "#00C8FF"]))
        widget.expanded_container = QWidget(widget)
        widget.mini_container = QWidget(widget)
        for container, name in ((widget.expanded_container, "MainWidget"),
                                (widget.mini_container, "MiniWidget")):
            container.setObjectName(name)
            container.setAttribute(Qt.WA_StyledBackground)
            container.setProperty("activity_state", "both")
            container.resize(100, 60)
        try:
            for phase, color in (("first", "#e6ff00"), ("second", "#00c8ff"), ("", "#d02020")):
                FloatingWidget._set_square_flash(widget, phase)
                for container in (widget.expanded_container, widget.mini_container):
                    actual = container.grab().toImage().pixelColor(49, 1).name()
                    self.assertEqual(actual, color)
        finally:
            widget.deleteLater()

    def test_harness_activity_uses_configured_frame_colors(self):
        widget = QWidget()
        widget.widget_scale = 1.0
        widget.cfg = {
            "activity_colors": {"both": "#112233", "codex": "#445566"},
            "harness_colors": {"multiple": "#AA0000", "antigravity": "#CCCC00"},
            "square_alert_colors": ["#E6FF00", "#00C8FF"],
        }
        widget._apply_main_stylesheet = lambda: FloatingWidget._apply_main_stylesheet(widget)
        widget.mini_container = QWidget(widget)
        widget.expanded_container = QWidget(widget)
        try:
            FloatingWidget._set_status_light_running(widget, False, False, True)
            self.assertEqual(widget.mini_container.property("activity_state"), "codex")
            self.assertIn("border-color: #CCCC00", widget.styleSheet())

            FloatingWidget._set_status_light_running(widget, True, False, True)
            self.assertEqual(widget.mini_container.property("activity_state"), "both")
            self.assertIn("border-color: #AA0000", widget.styleSheet())

            FloatingWidget._set_status_light_running(widget, True, False, None)
            self.assertEqual(widget.mini_container.property("activity_state"), "codex")
            self.assertIn("border-color: #445566", widget.styleSheet())

            FloatingWidget._set_status_light_running(widget, False, False, False)
            self.assertEqual(widget.mini_container.property("activity_state"), "idle")
            self.assertIn("border: 3px solid #16A34A", widget.styleSheet())
        finally:
            widget.deleteLater()

    def test_capsule_shows_antigravity_quota_inline_without_extra_dialog(self):
        class Capsule(QWidget):
            open_iq_status = FloatingWidget.open_iq_status

        widget = Capsule()
        widget.cfg = {"always_on_top": False}
        widget.widget_scale = 1.0
        widget.is_mini = True
        widget._antigravity_quota_result = None
        widget.get_mini_font_size = Mock(return_value=10)
        widget.aihub_automation = Mock()
        widget._watch_screen = Mock()
        widget._closing = False
        widget.root_layout = QVBoxLayout(widget)
        FloatingWidget._init_mini_ui(widget)
        widget.move(20, 20)
        widget.show()
        label = widget.mini_group_label
        label.sync(widget, "Main Group", "#10B981")
        try:
            self.assertFalse(hasattr(widget, "mini_iq_button"))
            self.assertFalse(hasattr(widget, "mini_quality_settings_button"))
            self.assertEqual(widget.row2_layout.itemAt(0).widget(), widget.mini_antigravity_icon)
            self.assertEqual(widget.row2_layout.itemAt(1).widget(), widget.mini_antigravity_quota)
            self.assertIsInstance(widget.mini_antigravity_icon, QLabel)
            self.assertGreater(widget.mini_antigravity_icon.width(), 0)
            self.assertFalse(hasattr(widget, "open_antigravity_details"))
            self.assertFalse(hasattr(widget, "_antigravity_dialog"))
            self.assertEqual(int(label.windowFlags() & Qt.WindowTransparentForInput), 0)
            self.assertLess(label.width(), widget.width())

            with patch("ui.floating_widget.AutomationStatusDialog") as status:
                QTest.mouseClick(label, Qt.LeftButton, pos=label.rect().center())
                status.return_value.details_toggle.setChecked.assert_called_once_with(True)

        finally:
            label.hide()
            widget.hide()
            widget.deleteLater()

    def test_tray_click_reveals_window_instead_of_hiding_it(self):
        class TrayWidget(QWidget):
            hide_to_tray = FloatingWidget.hide_to_tray
            show_from_tray = FloatingWidget.show_from_tray

        widget = TrayWidget()
        widget._closing = False
        widget._user_hidden = True
        widget.ensure_topmost = Mock(side_effect=widget.show)
        widget.activateWindow = Mock()
        widget.toggle_mode = Mock()
        widget.refresh_all_data = Mock()
        widget.open_settings = Mock()
        widget.open_square_changes = Mock()
        manager = TrayManager(widget)
        try:
            self.assertIs(manager.tray.contextMenu(), manager.menu)
            self.assertFalse(widget.windowIcon().isNull())
            manager.update_visibility_action()
            self.assertEqual(manager.visibility_action.text(), "显示悬浮窗")
            manager.on_tray_activated(QSystemTrayIcon.Trigger)
            manager.on_tray_activated(QSystemTrayIcon.Trigger)
            self.assertTrue(widget.isVisible())
            self.assertFalse(widget._user_hidden)
            self.assertEqual(widget.activateWindow.call_count, 2)
            self.assertEqual(manager.visibility_action.text(), "隐藏悬浮窗")
            widget.hide_to_tray()
            manager.update_visibility_action()
            self.assertEqual(manager.visibility_action.text(), "显示悬浮窗")
            FloatingWidget.ensure_topmost(widget)
            self.assertFalse(widget.isVisible())
            self.assertTrue(widget._user_hidden)
            manager.visibility_action.trigger()
            self.assertTrue(widget.isVisible())
            manager.visibility_action.trigger()
            self.assertFalse(widget.isVisible())
            self.assertTrue(widget._user_hidden)
        finally:
            manager.stop()
            widget.close()
            widget.deleteLater()

    def test_missing_tray_registration_is_retried_but_shutdown_is_respected(self):
        manager = TrayManager.__new__(TrayManager)
        manager.widget = Mock(_closing=False)
        manager.tray = Mock()
        manager.tray.isVisible.return_value = True
        manager.tray.geometry.return_value = QRect()
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            manager.ensure_tray_visible()
            manager.tray.hide.assert_called_once()
            manager.tray.show.assert_called_once()
            manager.tray.reset_mock()
            manager.widget._closing = True
            manager.ensure_tray_visible()
            manager.tray.show.assert_not_called()
        manager.widget._closing = False
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            manager.ensure_tray_visible()
            manager.tray.show.assert_not_called()

    def test_destroyed_tray_cancels_initial_registration_retry(self):
        widget = QWidget()
        widget._closing = False
        widget.toggle_mode = Mock()
        widget.refresh_all_data = Mock()
        widget.open_settings = Mock()
        widget.open_square_changes = Mock()
        manager = TrayManager(widget)
        errors = []
        sip.delete(widget)
        loop = QEventLoop()
        QTimer.singleShot(1100, loop.quit)
        with patch.object(sys, "excepthook", side_effect=lambda *args: errors.append(args[1])), \
                patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            loop.exec_()
        QApplication.instance().aboutToQuit.disconnect(manager.stop)
        self.assertEqual(errors, [])

    def test_display_recovery_and_dpi_messages_queue_calibration(self):
        widget = DisplayTestWindow()
        self.addCleanup(sip.delete, widget)
        widget._schedule_display_update = Mock()
        messages = (
            (WM_DPICHANGED, 0), (WM_DISPLAYCHANGE, 0), (WM_SETTINGCHANGE, 0),
            (WM_WTSSESSION_CHANGE, 1), (WM_WTSSESSION_CHANGE, 3), (WM_WTSSESSION_CHANGE, 8),
            (WM_POWERBROADCAST, 0x07), (WM_POWERBROADCAST, 0x12),
            (WM_WTSSESSION_CHANGE, 4), (WM_WTSSESSION_CHANGE, 7), (WM_POWERBROADCAST, 4),
        )
        with patch("ui.floating_widget.sys.platform", "win32"):
            for index, (message, detail) in enumerate(messages):
                with self.subTest(message=message, detail=detail):
                    msg = wintypes.MSG(message=message, wParam=detail)
                    widget._schedule_display_update.reset_mock()
                    handled, _ = widget.nativeEvent(QByteArray(b"windows_generic_MSG"),
                                                    sip.voidptr(ctypes.addressof(msg)))
                    self.assertFalse(handled)
                    self.assertEqual(widget._schedule_display_update.call_count, int(index < 8))

    def test_display_calibration_rescales_capsule_label_and_expanded_layout(self):
        widget = DisplayTestWindow()
        self.addCleanup(sip.delete, widget)
        widget.move(50, 50)
        widget.show()
        widget._display_update_timer.stop()
        screen = QApplication.primaryScreen()
        with patch.object(type(screen), "availableGeometry", return_value=QRect(0, 0, 2000, 1200)), \
                patch("ui.floating_widget.native_window_dpi", return_value=144) as native_dpi:
            baseline = widget.size()
            self.assertEqual(widget.mini_group_label.font().pixelSize(), 12)
            with self.assertLogs("widget.display", level="INFO") as logged:
                widget._refresh_display_metrics()
                self.assertAlmostEqual(widget.mini_scale, 1.8)
                self.assertGreater(widget.width(), baseline.width())
                self.assertGreater(widget.height(), baseline.height())
                self.assertEqual(widget.mini_group_label.font().pixelSize(), 18)
                self.assertEqual(widget.mini_group_label.y(), widget.y() + widget.height())
                enlarged = widget.size()
                widget._refresh_display_metrics()
                self.assertEqual(widget.size(), enlarged)

                # Reuse the expanded layout's normal resize path under compensation.
                widget.is_mini = False
                widget.update_mode_visibility()
                self.assertEqual(widget.width(), 1530)
                self.assertEqual(widget.left_scroll.width(), 342)
                self.assertFalse(widget.mini_group_label.isVisible())
                widget.reported_dpr = 1.5
                widget._refresh_display_metrics()
                self.assertEqual(widget.width(), 1020)
                self.assertEqual(widget.left_scroll.width(), 228)

                # Move to a 100% display while Qt still reports the previous monitor's DPR.
                native_dpi.return_value = 96
                widget._refresh_display_metrics()
                self.assertAlmostEqual(widget.widget_scale, 0.8)
                self.assertEqual(widget.width(), 680)
                widget.reported_dpr = 1.0
                widget._refresh_display_metrics()
                self.assertEqual(widget.width(), 1020)
                widget.is_mini = True
                widget.update_mode_visibility()
                self.assertEqual(widget.size(), baseline)
                self.assertEqual(widget.mini_group_label.font().pixelSize(), 12)
            self.assertEqual(len(logged.output), 4)
            self.assertIn("native_dpi=144 qt_dpr=1.000 compensation=1.500", logged.output[0])
            self.assertIn("native_dpi=144 qt_dpr=1.500 compensation=1.000", logged.output[1])
            self.assertEqual(widget.requested_scale, 1.2)
            widget.cfg.set.assert_not_called()

    def test_delayed_display_probes_coalesce_then_notice_silent_qt_recovery(self):
        widget = DisplayTestWindow()
        self.addCleanup(sip.delete, widget)
        widget.show()
        loop = QEventLoop()
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        scales = []

        def record_probe():
            scales.append(widget.mini_scale)
            if not widget._display_update_timer.isActive():
                loop.quit()

        widget._display_update_timer.timeout.connect(record_probe)
        with patch("ui.floating_widget.DISPLAY_CHECK_DELAYS_MS", (10, 20, 30)), \
                patch("ui.floating_widget.native_window_dpi", return_value=144):
            widget._schedule_display_update()
            widget._schedule_display_update()
            deadline.start(2000)
            loop.exec_()
            deadline.stop()
            self.assertEqual(len(scales), 3)
            for scale in scales:
                self.assertAlmostEqual(scale, 1.8)
            self.assertFalse(widget._display_update_timer.isActive())
            widget.reported_dpr = 1.5
            widget._check_display_recovery()
            self.assertTrue(widget._display_update_timer.isActive())
            deadline.start(2000)
            loop.exec_()
            deadline.stop()
            self.assertAlmostEqual(widget.mini_scale, 1.2)
            self.assertFalse(widget._display_update_timer.isActive())
            widget._closing = True
            widget._schedule_display_update()
            self.assertFalse(widget._display_update_timer.isActive())
            widget.cfg.set.assert_not_called()

    def test_session_notifications_follow_native_window_replacement(self):
        widget = DisplayTestWindow()
        self.addCleanup(sip.delete, widget)
        widget.show()
        handle = widget.windowHandle()
        with patch("ui.floating_widget.watch_windows_session", return_value=True) as watch:
            widget._watch_display_window(handle, 42)
            widget._watch_display_window(handle, 42)
            widget._watch_display_window(handle, 84)
            widget._watch_display_window(None, None)
        self.assertEqual(watch.call_args_list, [call(42, True), call(42, False),
                                                call(84, True), call(84, False)])
        self.assertIsNone(widget._session_hwnd)

    def test_missing_native_dpi_leaves_qt_scaling_in_place(self):
        self.assertEqual(dpi_compensation(None, 1.5), 1.0)
        self.assertEqual(dpi_compensation(144, 0), 1.0)
        self.assertEqual(dpi_compensation(144, 1.5001), 1.0)

    def test_recenter_preserves_a_display_at_negative_coordinates(self):
        widget = DisplayTestWindow()
        self.addCleanup(sip.delete, widget)
        screen = Mock()
        screen.availableGeometry.return_value = QRect(-2560, 0, 2560, 1440)
        with patch.object(QApplication, "screenAt", return_value=screen):
            widget._recenter_around(QPoint(-1500, 360))
        self.assertLess(widget.x(), -1000)
        self.assertTrue(screen.availableGeometry().contains(widget.geometry()))

    def test_removed_rdp_screen_uses_current_screen(self):
        widget = QWidget()
        widget.resize(200, 50)
        widget.move(-32000, -32000)
        stale = object()
        with patch("ui.floating_widget.sip.isdeleted", side_effect=lambda screen: screen is stale):
            FloatingWidget._keep_on_screen(widget, stale)
            self.assertTrue(QApplication.primaryScreen().availableGeometry().intersects(widget.geometry()))
            self.assertGreater(FloatingWidget._fit_scale(1.2, stale), 0)
        widget.deleteLater()

    def test_mini_does_not_shrink_to_fit_expanded_window_on_retina(self):
        screen = Mock()
        screen.availableGeometry.return_value = QRect(0, 0, 960, 520)
        with patch("ui.floating_widget.sip.isdeleted", return_value=False):
            for requested in (0.96, 1.2, 1.44):
                with self.subTest(requested=requested):
                    self.assertAlmostEqual(
                        FloatingWidget._fit_scale(requested, screen, mini=True), requested)
            self.assertLess(FloatingWidget._fit_scale(1.2, screen), 1.2)

    def test_mini_font_uses_own_scale_after_remote_display_change(self):
        widget = QWidget()
        widget.widget_scale = 0.6
        widget.mini_scale = 1.2
        try:
            self.assertEqual(FloatingWidget.get_mini_font_size(widget, 10), 12)
            widget.mini_scale = 1.44
            self.assertEqual(FloatingWidget.get_mini_font_size(widget, 10), 14)
        finally:
            widget.deleteLater()

    def test_destroyed_server_history_does_not_receive_delayed_scroll(self):
        monitor = Mock(persistence_status={})
        view = GPUServerView(monitor)
        errors = []
        view.switch_tab(1)
        view.update_history_data([])
        sip.delete(view)
        loop = QEventLoop()
        QTimer.singleShot(100, loop.quit)
        with patch.object(sys, "excepthook", side_effect=lambda *args: errors.append(args[1])):
            loop.exec_()
        self.assertEqual(errors, [])

    def test_expanded_height_recovers_when_rdp_screen_is_removed(self):
        widget = Mock(widget_scale=1.2)
        widget.left_col.layout.return_value.sizeHint.return_value.height.return_value = 300
        widget.exp_layout.contentsMargins.return_value = QMargins(8, 8, 8, 8)
        widget.exp_layout.itemAt.return_value.sizeHint.return_value.height.return_value = 20
        widget.exp_layout.spacing.return_value = 6
        stale = object()
        widget.windowHandle.return_value.screen.return_value = stale
        with patch("ui.floating_widget.sip.isdeleted", side_effect=lambda screen: screen is stale):
            height = FloatingWidget._expanded_content_height(widget)
        self.assertGreater(height, 0)
        self.assertLessEqual(height, QApplication.primaryScreen().availableGeometry().height() - 20)
        widget.windowHandle.return_value.screen.return_value = None
        with patch.object(QApplication, "primaryScreen", return_value=None):
            self.assertGreater(FloatingWidget._expanded_content_height(widget), 0)

    def test_close_exits_process_and_runs_cleanup_once(self):
        script = textwrap.dedent('''
            import os
            os.environ['QT_QPA_PLATFORM'] = 'offscreen'
            from unittest.mock import Mock
            from PyQt5.QtCore import QTimer
            from PyQt5.QtWidgets import QApplication, QWidget
            from ui.floating_widget import FloatingWidget
            class TestWindow(FloatingWidget):
                def __init__(self):
                    QWidget.__init__(self)
                    self._closing = False
                    self._user_hidden = False
                    self._screen_connected = False
                    self.is_mini = True
                    self.aihub_automation = Mock()
                    self._watch_screen = Mock()
            app = QApplication([])
            app.setQuitOnLastWindowClosed(False)
            widget = TestWindow()
            app.aboutToQuit.connect(widget.shutdown)
            QTimer.singleShot(0, widget.close)
            QTimer.singleShot(2000, lambda: app.exit(9))
            result = app.exec_()
            assert result == 0, result
            widget.aihub_automation.stop.assert_called_once()
        ''')
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_exit_menus_quit_immediately_while_busy(self):
        script = textwrap.dedent('''
            import os, sys
            os.environ['QT_QPA_PLATFORM'] = 'offscreen'
            from unittest.mock import Mock, patch
            from PyQt5.QtCore import QTimer
            from PyQt5.QtWidgets import QApplication, QWidget, QMenu
            from ui.floating_widget import FloatingWidget
            from ui.tray_manager import TrayManager

            class Window(FloatingWidget):
                def __init__(self):
                    QWidget.__init__(self)
                    self._closing = self._user_hidden = self.is_locked = False
                    self.is_mini = True
                    self.cfg = {}
                    self.widget_scale = self.requested_scale = 1.0
                    self.aihub_automation = Mock()
                    self.aihub_automation.busy.return_value = True
                    self.aihub_automation.stop = Mock()
                    self._watch_screen = Mock()

                def showEvent(self, event):
                    QWidget.showEvent(self, event)

            app = QApplication([])
            app.setQuitOnLastWindowClosed(False)
            window = Window()
            tray = TrayManager(window)
            window.show()
            def trigger(menu, *args):
                next(a for a in menu.actions() if "退出程序" in a.text()).trigger()
            with patch.object(tray.tray, "showMessage") as notify:
                if sys.argv[1] == "tray":
                    trigger(tray.menu)
                else:
                    with patch.object(QMenu, "exec_", trigger):
                        window.contextMenuEvent(None)
                window.close()
                assert not window.isVisible()
                assert window._exit_requested
                notify.assert_not_called()
            QTimer.singleShot(2000, lambda: app.exit(9))
            assert app.exec_() == 0
            window.aihub_automation.stop.assert_called_once()
        ''')
        for menu in ("tray", "widget"):
            with self.subTest(menu=menu):
                result = subprocess.run(
                    [sys.executable, "-c", script, menu], cwd=Path(__file__).resolve().parents[1],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_quota_fast_retries_are_bounded_and_reset_after_recovery(self):
        widget = QWidget()
        widget.cfg = {}
        widget._closing = False
        widget.is_mini = True
        widget.codex_view = Mock()
        widget._schedule_content_resize = Mock()
        widget.update_mini_quota_display = Mock()
        widget._codex_retry_timer = QTimer(widget)
        widget._codex_retry_timer.setSingleShot(True)
        widget._codex_retry_attempts = 0
        widget.fetch_codex_async = Mock()
        try:
            for interval in (5000, 15000, 45000):
                FloatingWidget.on_codex_data_received(widget, {"success": False})
                self.assertTrue(widget._codex_retry_timer.isActive())
                self.assertEqual(widget._codex_retry_timer.interval(), interval)
            FloatingWidget.on_codex_data_received(widget, {"success": False})
            self.assertFalse(widget._codex_retry_timer.isActive())
            FloatingWidget.on_codex_data_received(widget, {"success": True})
            self.assertEqual(widget._codex_retry_attempts, 0)
            FloatingWidget.on_codex_data_received(widget, {"success": False})
            self.assertEqual(widget._codex_retry_timer.interval(), 5000)
            widget._closing = True
            FloatingWidget._retry_codex_quota(widget)
            widget.fetch_codex_async.assert_not_called()
            widget._closing = False
            widget.cfg["codex_quota_enabled"] = False
            FloatingWidget._retry_codex_quota(widget)
            widget.fetch_codex_async.assert_not_called()
        finally:
            sip.delete(widget)

    def test_runtime_log_tracks_hidden_window_and_shutdown(self):
        script = textwrap.dedent('''
            import os
            import tempfile
            from pathlib import Path
            os.environ['QT_QPA_PLATFORM'] = 'offscreen'
            from PyQt5.QtCore import QTimer
            from PyQt5.QtWidgets import QApplication, QWidget
            from core.diagnostics import monitor_runtime
            app = QApplication([])
            app.setQuitOnLastWindowClosed(False)
            widget = QWidget()
            widget._user_hidden = False
            widget.show()
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'runtime.log'
                timer = monitor_runtime(app, widget, path)
                timer.setInterval(10)
                def hide():
                    widget._user_hidden = True
                    widget.hide()
                QTimer.singleShot(20, hide)
                QTimer.singleShot(80, app.quit)
                assert app.exec_() == 0
                assert not timer.isActive()
                content = path.read_text(encoding='utf-8')
                assert 'event=startup' in content, content
                assert 'event=heartbeat' in content, content
                assert 'event=shutdown' in content, content
                assert 'cpu_seconds=' in content, content
                assert 'io_write_bytes=' in content, content
                assert 'private_bytes=' in content, content
                assert 'handles=' in content, content
                assert 'visible=False minimized=False user_hidden=True' in content, content
        ''')
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
