"""
Main Desktop Floating Widget.
Supports frameless dragging, screen edge snapping, mini-capsule / compact expanded modes,
dynamic opacity, stay-on-top, size scaling, ChatGPT CodeX status light,
click-to-expand, auto-collapse on focus loss, and health-based color transitions.
"""

from typing import List, Dict, Any, Optional
from datetime import datetime
from html import escape
import logging
import os
import sys
import time
import ctypes
from ctypes import wintypes
from PyQt5 import sip

from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton, QStyle, QStyleOptionButton, QStylePainter,
    QFrame, QScrollArea, QSizePolicy, QMenu, QAction, QApplication, QDesktopWidget, QGraphicsDropShadowEffect, QDialog, QToolTip, QMessageBox, QPlainTextEdit
)
from PyQt5.QtCore import Qt, QPoint, QRect, QTimer, QThread, pyqtSignal, QEvent, QObject, QSignalBlocker
from PyQt5.QtGui import QColor, QCursor, QFont

from core.config_manager import ConfigManager, SCALE_OPTIONS
from core.bt_scanner import BluetoothScanner
from core.codex_client import CodexUsageClient
from core.claude_client import ClaudeUsageClient
from core.quota_tracker import QuotaTracker
from core.codex_activity_tracker import CodexActivityTracker
from core.claude_activity_tracker import ClaudeActivityTracker
from core.antigravity_client import AntigravityQuotaClient
from core.square_client import SquareAPIClient
from core.square_alerts import FLASH_INTERVAL_MS, confirm_changes, track_ratio_changes
from core.aihub_client import AIHubClient
from core.aihub_alerts import border_alert, iq_role_colors, iq_role_states, pending_alerts
from core.server_monitor import MultiServerMonitor, get_hex_for_cpu
from core.gpu_monitor import GPUMonitor, get_hex_for_gpu_vram
from ui.mini_group_label import MiniGroupLabel
from ui.antigravity_view import AntigravityQuotaView
from ui.battery_view import BatteryView
from ui.codex_view import CodexQuotaView
from ui.status_light import CodexStatusLight
from ui.settings_dialog import SettingsDialog
from ui.relay_view import RelayStationView
from ui.gpu_view import GPUServerView
from ui.pelican_viewer import PelicanViewerDialog
from ui.icons import get_antigravity_pixmap, get_claude_pixmap, get_openai_pixmap, get_cpu_pixmap, get_nvidia_pixmap
from ui.quota_display import format_quota_value, quota_health_color, quota_value_markup
from ui.typography import pixel_font
from ui.display_geometry import (
    dpi_compensation, is_display_notification, native_display_handle, native_window_dpi,
    watch_windows_session, window_screen,
)
from ui.styles import MAIN_STYLESHEET, get_main_stylesheet
from ui.aihub_automation import (
    AutomationController, AutomationSettingsDialog, AutomationStatusDialog, RESULT_LABELS, options, scope_for,
)


LOG = logging.getLogger("widget.display")
DISPLAY_CHECK_DELAYS_MS = (250, 750, 2000)


class ClickableMiniGroupLabel(MiniGroupLabel):
    """Show the main group below the capsule and open its quality details on click."""

    def __init__(self, owner):
        super().__init__(owner, clickable=True)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("点击查看 AIHub 质量检测详情")

    def sync(self, owner, group, color):
        super().sync(owner, group, color)
        if self.isVisible():
            width = self.fontMetrics().horizontalAdvance(group) + 8
            x = owner.x() + (owner.width() - width) // 2
            screen = window_screen(owner)
            if screen is not None:
                area = screen.availableGeometry()
                x = max(area.left(), min(x, area.right() - width + 1))
            y = self.y()
            self.clearMask()
            self.setGeometry(x, y, width, self.height())

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            event.accept()
            self.parentWidget().open_iq_status(show_group_details=True)
            return
        super().mouseReleaseEvent(event)


class AlertReasonButton(QPushButton):
    """Keep the alert on one line without widening the title bar."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("AlertReason")
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(0)
        self.setCursor(Qt.PointingHandCursor)
        self.setEnabled(False)

    def paintEvent(self, event):
        painter = QStylePainter(self)
        option = QStyleOptionButton()
        self.initStyleOption(option)
        option.text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, max(0, self.width() - 12))
        painter.drawControl(QStyle.CE_PushButton, option)


USER32 = None
if sys.platform == "win32":
    USER32 = ctypes.WinDLL("user32", use_last_error=True)
    USER32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    USER32.SetWindowPos.restype = wintypes.BOOL
    USER32.IsWindowVisible.argtypes = [wintypes.HWND]
    USER32.IsWindowVisible.restype = wintypes.BOOL
    USER32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    USER32.ShowWindow.restype = wintypes.BOOL
    USER32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    USER32.SetWindowLongPtrW.restype = ctypes.c_ssize_t


def get_health_color(percent: int) -> str:
    """Return health color dynamically based on remaining percentage."""
    return quota_health_color(percent)


class BluetoothScanWorker(QThread):
    """Background worker to scan Bluetooth devices without blocking the main UI thread."""
    devices_ready = pyqtSignal(list)
    
    def __init__(self, only_connected: bool = True):
        super().__init__()
        self.only_connected = only_connected
        
    def run(self):
        try:
            devs = BluetoothScanner.get_connected_devices(only_connected=self.only_connected, include_standby=True)
            self.devices_ready.emit(devs)
        except Exception:
            self.devices_ready.emit([])


class CodexFetchWorker(QThread):
    """Asynchronous worker thread to query ChatGPT / Codex usage without blocking UI."""
    data_ready = pyqtSignal(dict)
    
    def __init__(self, client: CodexUsageClient, force: bool = False):
        super().__init__()
        self.client = client
        self.force = force
        
    def run(self):
        result = self.client.fetch_usage(force=self.force)
        self.data_ready.emit(result)


class RelayFetchWorker(QThread):
    """Background worker to query Square API and AIHub without freezing UI."""
    square_ready = pyqtSignal(dict)
    aihub_ready = pyqtSignal(dict)

    def __init__(self, square_client: SquareAPIClient, aihub_client: AIHubClient, force: bool = False,
                 model: str = ""):
        super().__init__()
        self.sq_client = square_client
        self.ai_client = aihub_client
        self.force = force
        self.model = model

    def run(self):
        try:
            if self.sq_client is None:
                return
            sq = self.sq_client.fetch_data(force=self.force)
            self.square_ready.emit(sq)
        except Exception as e:
            self.square_ready.emit({"success": False, "error": str(e)})

        try:
            if self.ai_client is None:
                return
            ai = self.ai_client.fetch_data(force=self.force, model=self.model)
            self.aihub_ready.emit(ai)
        except Exception as e:
            self.aihub_ready.emit({"success": False, "error": str(e)})


class AIHubFetchWorker(RelayFetchWorker):
    def run(self):
        try:
            self.snapshot_scope = self.ai_client.snapshot_scope_id()
            data = self.ai_client.fetch_data(force=self.force, model=self.model)
            self.aihub_ready.emit(data)
        except Exception:
            self.aihub_ready.emit({"success": False, "error": "AIHub 刷新失败",
                                   "reference_model": (self.model or "").strip() or None})


class CodexActivityWorker(QThread):
    """Check Codex activity without scanning session files on the UI thread."""
    activity_ready = pyqtSignal(bool, bool, object)

    def __init__(self, tracker: CodexActivityTracker, claude_tracker):
        super().__init__()
        self.tracker = tracker
        self.claude_tracker = claude_tracker
        self.antigravity_client = AntigravityQuotaClient()

    def run(self):
        try:
            is_running, _ = self.tracker.check_is_running()
        except Exception:
            is_running = False
        try:
            claude_running, _ = self.claude_tracker.check_is_running()
        except Exception:
            claude_running = False
        try:
            antigravity_running = self.antigravity_client.check_task_running()
        except Exception:
            antigravity_running = None
        self.activity_ready.emit(is_running, claude_running, antigravity_running)


class AntigravityQuotaWorker(QThread):
    quota_ready = pyqtSignal(dict)

    def run(self):
        self.quota_ready.emit(AntigravityQuotaClient().fetch())


class ToolTipZOrderFilter(QObject):
    """Event filter ensuring Qt QToolTip windows always render in front of topmost frameless widgets."""
    def __init__(self, main_win):
        super().__init__(main_win)
        self.main_win = main_win

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.ToolTip:
            QTimer.singleShot(1, self.main_win.fix_tooltip_zorder)
            QTimer.singleShot(35, self.main_win.fix_tooltip_zorder)
        return False


class FloatingWidget(QWidget):
    """Frameless translucent desktop floating widget with auto-collapse & instant interaction."""
    
    aihub_snapshot_updated = pyqtSignal(dict)

    def __init__(self, config_manager: ConfigManager):
        super().__init__()
        self.cfg = config_manager
        self.codex_client = CodexUsageClient(self.cfg.get("auth_file_path"))
        self.quota_tracker = QuotaTracker()
        self.claude_client = ClaudeUsageClient(self.cfg.get("claude_auth_file_path"))
        self.claude_tracker = QuotaTracker(history_name="claude_quota_history.json")
        self._claude_worker = None
        self._watched_screen = None
        self._watched_display_window = None
        self._session_hwnd = None
        self._last_display_calibration = None
        self._display_update_timer = QTimer(self, singleShot=True)
        self._display_update_timer.timeout.connect(self._run_display_update)
        self._codex_retry_timer = QTimer(self)
        self._codex_retry_timer.setSingleShot(True)
        self._codex_retry_timer.timeout.connect(self._retry_codex_quota)
        self._codex_retry_attempts = 0
        
        # State variables
        self.is_mini = self.cfg.get("is_mini_mode", False)
        self.is_locked = self.cfg.get("lock_position", False)
        self.requested_scale = float(self.cfg.get("scale", 1.0))
        saved_pos = self.cfg.get("window_pos", [100, 100])
        screen = QApplication.screenAt(QPoint(*saved_pos)) or QApplication.primaryScreen()
        self.widget_scale = self._fit_scale(self.requested_scale, screen)
        self.mini_scale = self._fit_scale(self.requested_scale, screen, mini=True)

        # Tooltip Z-order event filter (prevents QToolTip from being drawn behind the topmost widget)
        self._tooltip_filter = ToolTipZOrderFilter(self)
        app_inst = QApplication.instance()
        if app_inst:
            app_inst.installEventFilter(self._tooltip_filter)
        
        self._drag_pos = QPoint()
        self._press_global_pos = QPoint()
        self._is_dragging = False
        self._user_hidden = False
        self._closing = False
        self._current_devices: List[Dict[str, Any]] = []
        self._current_codex_data: Dict[str, Any] = {}
        self._current_claude_data: Dict[str, Any] = {}
        
        # Async workers & Mature Activity tracker
        self._bt_worker: Optional[BluetoothScanWorker] = None
        self._codex_worker: Optional[CodexFetchWorker] = None
        self._relay_worker: Optional[RelayFetchWorker] = None
        self._aihub_fetch_worker = None
        self._aihub_configuration_revision = 0
        self._aihub_refresh_pending = False
        self._square_refresh_pending = False
        self._activity_worker: Optional[CodexActivityWorker] = None
        self._antigravity_worker: Optional[AntigravityQuotaWorker] = None
        self._antigravity_quota_result = None
        self.activity_tracker = CodexActivityTracker(self.cfg.get("codex_home"))
        self.claude_activity_tracker = ClaudeActivityTracker()
        
        # Relay Station clients
        self.square_client = SquareAPIClient(config=self.cfg)
        self.aihub_client = AIHubClient(
            config=self.cfg,
            openai_market_only=True,
        )
        
        # Multi-Server CPU Monitor (quad, e5, 8375c)
        self.server_monitor = MultiServerMonitor(
            self.cfg.get("servers", []), self.cfg.get("gpu_servers", [])
        )
        self.server_monitor.servers_updated.connect(self.on_server_cpu_updated)
        self.server_monitor.start()

        # Multi-Server GPU Monitor with local connection and history settings.
        gpu_db_path = self.cfg.get("gpu_db_path") or os.path.join(
            os.path.dirname(self.cfg.config_path), "data", "gpu_history.db"
        )
        self.gpu_monitor = GPUMonitor(
            db_path=os.path.expanduser(gpu_db_path),
            servers=self.cfg.get("gpu_servers", []),
        )
        self.gpu_monitor.realtime_updated.connect(self.on_gpu_data_updated)
        self.gpu_monitor.start()
        from core.history_storage import HistoryStorage
        from core.history_retention import HistoryRetention
        self.history_retention = HistoryRetention(self.cfg, HistoryStorage(
            self.aihub_client.metrics_history_db, self.gpu_monitor.db_path,
            os.path.join(os.path.dirname(self.cfg.config_path), "data", "aihub_automation.sqlite3")), self)
        
        # Window setup
        self.init_window_flags()
        self.init_ui()
        self.square_flash_timer = QTimer(self)
        self.square_flash_timer.setInterval(FLASH_INTERVAL_MS)
        self.square_flash_timer.timeout.connect(self._advance_square_flash)
        self._refresh_square_alert()
        self.aihub_automation = AutomationController(self.cfg, self.aihub_client, self)
        self.aihub_automation.updated.connect(self.update_iq_status)
        self.aihub_automation.provider_tests_updated.connect(self.relay_view.update_provider_tests)
        self.relay_view.update_provider_tests(self.aihub_automation.provider_tests)
        self.aihub_automation.alerts_changed.connect(self._refresh_border_alert)
        self.aihub_automation.configuration_changed.connect(self._on_aihub_configuration_changed)
        self.update_iq_status(self.aihub_automation.status)
        self.apply_theme_and_opacity()
        self.restore_position()
        
        # Timers
        self.setup_timers()
        
        # Initial fetch
        self.refresh_all_data(force=True)

    def init_window_flags(self):
        """Set a frameless taskbar window with transparency and optional topmost mode."""
        flags = Qt.FramelessWindowHint | Qt.Tool
        if self.cfg.get("always_on_top", True):
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFont(pixel_font("Segoe UI", max(7, round(10 * self.widget_scale))))
        FloatingWidget._apply_main_stylesheet(self)

    def _apply_main_stylesheet(self):
        colors = dict(self.cfg.get("activity_colors") or {})
        harness_colors = self.cfg.get("harness_colors") or {}
        running_count = sum((getattr(self, "_codex_running", False),
                             getattr(self, "_claude_running", False),
                             getattr(self, "_antigravity_running", False)))
        if running_count >= 2:
            color = QColor(harness_colors.get("multiple", "#EF4444"))
            colors["both"] = color.name().upper() if color.isValid() else "#EF4444"
        elif getattr(self, "_antigravity_running", False):
            color = QColor(harness_colors.get("antigravity", "#E6FF00"))
            colors["codex"] = color.name().upper() if color.isValid() else "#E6FF00"
        window_style = get_main_stylesheet(
            self.widget_scale, colors, self.cfg.get("square_alert_colors"),
            self.cfg.get("aihub_automation"))
        if self.styleSheet() != window_style:
            self.setStyleSheet(window_style)

    def init_ui(self):
        """Build widget layout for both Expanded and Mini modes."""
        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(0, 0, 0, 0)
        self.root_layout.setSpacing(0)

        # -------------------------------------------------------------
        # 1. Expanded Mode Container
        # -------------------------------------------------------------
        self.expanded_container = QWidget(self)
        self.expanded_container.setObjectName("MainWidget")
        self.exp_layout = QVBoxLayout(self.expanded_container)
        self.exp_layout.setContentsMargins(8, 7, 8, 7)
        self.exp_layout.setSpacing(6)
        
        # Title Bar (No '✕' button - close is managed via tray)
        title_bar = QHBoxLayout()
        title_bar.setContentsMargins(2, 0, 2, 0)
        
        self.title_icon = QLabel("⚡", self.expanded_container)
        self.title_icon.setStyleSheet(f"font-size: {max(8, int(round(11 * self.widget_scale)))}px;")
        
        self.title_text = QLabel("状态小组件", self.expanded_container)
        self.title_text.setProperty("class", "TitleLabel")
        
        btn_sz = max(14, int(round(18 * self.widget_scale)))
        self.btn_mini_toggle = QPushButton("➖", self.expanded_container)
        self.btn_mini_toggle.setProperty("class", "IconButton")
        self.btn_mini_toggle.setFixedSize(btn_sz, btn_sz)
        self.btn_mini_toggle.setToolTip("收起为迷你胶囊模式")
        self.btn_mini_toggle.clicked.connect(self.collapse_to_mini)
        
        self.btn_settings = QPushButton("⚙️", self.expanded_container)
        self.btn_settings.setProperty("class", "IconButton")
        self.btn_settings.setFixedSize(btn_sz, btn_sz)
        self.btn_settings.setToolTip("偏好设置")
        self.btn_settings.clicked.connect(self.open_settings)
        
        title_bar.addWidget(self.title_icon)
        title_bar.addWidget(self.title_text)
        self.alert_reason_button = AlertReasonButton(self.expanded_container)
        self.alert_reason_button.clicked.connect(self._acknowledge_header_alerts)
        title_bar.addWidget(self.alert_reason_button, 1)
        title_bar.addWidget(self.btn_mini_toggle)
        title_bar.addWidget(self.btn_settings)
        self.exp_layout.addLayout(title_bar)
        
        # Horizontal Three-Column Content (Left: Bluetooth + Codex, Middle: Relay Stations, Right: GPU Servers)
        self.cols_widget = QWidget(self.expanded_container)
        cols_layout = QHBoxLayout(self.cols_widget)
        cols_layout.setContentsMargins(0, 0, 0, 0)
        cols_layout.setSpacing(6)
        self.cols_layout = cols_layout
        
        # --- Left Column: Devices & Official Codex ---
        self.left_col = QWidget(self.cols_widget)
        self.left_col.setFixedWidth(round(190 * self.widget_scale))
        left_layout = QVBoxLayout(self.left_col)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)
        
        # Bluetooth Battery View
        self.battery_view = BatteryView(self.left_col, scale=self.widget_scale)
        left_layout.addWidget(self.battery_view)
        
        # Divider Line
        divider = QFrame(self.left_col)
        divider.setFrameShape(QFrame.HLine)
        divider.setStyleSheet("background-color: rgba(255, 255, 255, 0.06); height: 1px; border: none;")
        left_layout.addWidget(divider)
        
        self.claude_view = CodexQuotaView(
            self.claude_tracker, self.left_col, scale=self.widget_scale, provider="Claude"
        )
        self.claude_view.refresh_requested.connect(lambda: self.fetch_claude_async(force=True))
        left_layout.addWidget(self.claude_view)
        self.claude_view.setVisible(bool(self.cfg.get("claude_quota_enabled", True)))

        # Codex Quota View
        self.codex_view = CodexQuotaView(self.quota_tracker, self.left_col, scale=self.widget_scale)
        self.codex_view.refresh_requested.connect(lambda: self.fetch_codex_async(force=True))
        left_layout.addWidget(self.codex_view)

        self.antigravity_view = AntigravityQuotaView(self.left_col, scale=self.widget_scale)
        left_layout.addWidget(self.antigravity_view)
        left_layout.addStretch()
        self.left_col.installEventFilter(self)
        self.left_scroll = QScrollArea(self.cols_widget)
        self.left_scroll.setWidgetResizable(True)
        self.left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.left_scroll.setFrameShape(QFrame.NoFrame)
        self.left_scroll.setWidget(self.left_col)
        cols_layout.addWidget(self.left_scroll)
        
        # Vertical Separator between Left and Middle
        v_sep = QFrame(self.cols_widget)
        v_sep.setFrameShape(QFrame.VLine)
        v_sep.setStyleSheet("background-color: rgba(255, 255, 255, 0.08); width: 1px; border: none;")
        cols_layout.addWidget(v_sep)
        
        # --- Middle Column: Relay Stations (Square API & AIHub) ---
        self.mid_col = QWidget(self.cols_widget)
        self.mid_col.setMinimumWidth(0)
        self.mid_col.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        mid_layout = QVBoxLayout(self.mid_col)
        mid_layout.setContentsMargins(0, 0, 0, 0)
        mid_layout.setSpacing(6)
        
        self.relay_view = RelayStationView(self.mid_col, scale=self.widget_scale, config=self.cfg)
        self.relay_view.aihub_model_combo.activated[int].connect(self._save_aihub_reference_model)
        self.relay_view.set_metric_color_ranges(self.cfg.get("aihub_metric_color_ranges"))
        self.relay_view.automation_history_requested.connect(self.open_iq_status)
        self.relay_view.automation_settings_requested.connect(self.open_aihub_quality_settings)
        self.relay_view.filter_dialog_requested.connect(self.open_square_filter_dialog)
        self.relay_view.square_changes_requested.connect(self.open_square_changes)
        self.relay_view.aihub_filter_requested.connect(self.open_aihub_filter_dialog)
        self.relay_view.history_timeline_requested.connect(self.open_aihub_history_dialog)
        self.relay_view.refresh_requested.connect(lambda: self.fetch_relay_async(force=True))
        mid_layout.addWidget(self.relay_view, 1)
        cols_layout.addWidget(self.mid_col, 1)

        # Vertical Separator between Middle and Right
        v_sep2 = QFrame(self.cols_widget)
        v_sep2.setFrameShape(QFrame.VLine)
        v_sep2.setStyleSheet("background-color: rgba(255, 255, 255, 0.08); width: 1px; border: none;")
        cols_layout.addWidget(v_sep2)

        # --- Right Column: GPU Servers (matching dark aesthetic of left column) ---
        self.right_col = QWidget(self.cols_widget)
        self.right_col.setFixedWidth(int(round(178 * self.widget_scale)))
        right_layout = QVBoxLayout(self.right_col)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)

        self.gpu_view = GPUServerView(self.gpu_monitor, self.right_col, scale=self.widget_scale)
        self.server_monitor.host_stats_updated.connect(self.gpu_view.update_host_stats)
        right_layout.addWidget(self.gpu_view)
        cols_layout.addWidget(self.right_col)
        
        self.exp_layout.addWidget(self.cols_widget)
        self.root_layout.addWidget(self.expanded_container)

        self._init_mini_ui()
        self.update_mini_scale_styling()
        self._apply_expanded_spacing()
        self.update_mode_visibility()

    def _init_mini_ui(self):
        self.mini_container = QWidget(self)
        self.mini_container.setObjectName("MiniWidget")
        self.mini_container.setCursor(Qt.PointingHandCursor)
        self.mini_container.setToolTip("点击展开状态小组件 (按住可自由拖拽)")
        
        self.mini_vbox = QGridLayout(self.mini_container)
        self.mini_vbox.setContentsMargins(6, 2, 6, 2)
        self.mini_vbox.setSpacing(1)
        self.mini_vbox.setColumnStretch(0, 1)

        # === Row 1 (Top): 1 BT + 5 GPUs + 3 GPU-Server CPUs ===
        self.row1_layout = QHBoxLayout()
        self.row1_layout.setContentsMargins(0, 0, 0, 0)
        self.row1_layout.setSpacing(max(1, int(round(2 * self.widget_scale))))

        self.mini_bt_lbl = QLabel("📶 --", self.mini_container)

        self.mini_nvidia_icon = QLabel(self.mini_container)
        self.mini_nvidia_icon.setToolTip("GPU 显存占用 (7号 L40S x3 · 8号 A100 x2)")

        # 5 GPU card labels (7号: 0, 1, 2; 8号: 0, 1) interleaved with '·'
        self.mini_gpu_0 = QLabel("--", self.mini_container)
        self.mini_gpu_1 = QLabel("--", self.mini_container)
        self.mini_gpu_2 = QLabel("--", self.mini_container)
        self.mini_gpu_3 = QLabel("--", self.mini_container)
        self.mini_gpu_4 = QLabel("--", self.mini_container)

        self.mini_gpu_labels = [
            self.mini_gpu_0, self.mini_gpu_1, self.mini_gpu_2,
            self.mini_gpu_3, self.mini_gpu_4
        ]

        self.row1_layout.addWidget(self.mini_nvidia_icon)

        self.mini_gpu_dots = []
        for i, lbl in enumerate(self.mini_gpu_labels):
            if i > 0:
                dot = QLabel("·", self.mini_container)
                self.mini_gpu_dots.append(dot)
                self.row1_layout.addWidget(dot)
            self.row1_layout.addWidget(lbl)

        # Separator '|' between 5 GPUs and 3 GPU-Server CPUs
        self.mini_sep_gpu_cpu = QLabel("|", self.mini_container)
        self.row1_layout.addWidget(self.mini_sep_gpu_cpu)

        # 3 GPU-Server CPU labels (4号, 7号, 8号) interleaved with '·' (no extra logo)
        self.mini_gpu_cpu_4 = QLabel("--", self.mini_container)
        self.mini_gpu_cpu_7 = QLabel("--", self.mini_container)
        self.mini_gpu_cpu_8 = QLabel("--", self.mini_container)

        self.mini_gpu_cpu_labels = {
            "4": self.mini_gpu_cpu_4,
            "7": self.mini_gpu_cpu_7,
            "8": self.mini_gpu_cpu_8,
        }

        self.mini_gpu_cpu_dots = []
        gpu_srv_keys = ["4", "7", "8"]
        for i, sid in enumerate(gpu_srv_keys):
            if i > 0:
                dot = QLabel("·", self.mini_container)
                self.mini_gpu_cpu_dots.append(dot)
                self.row1_layout.addWidget(dot)
            self.row1_layout.addWidget(self.mini_gpu_cpu_labels[sid])

        self.row1_layout.addStretch()
        self.mini_vbox.addLayout(self.row1_layout, 0, 0, 1, 2)

        # === Row 2 (Bottom): OpenAI Quotas + Battery + CPUs ===
        self.row2_layout = QHBoxLayout()
        self.row2_layout.setContentsMargins(0, 0, 0, 0)
        self.row2_layout.setSpacing(max(1, int(round(2 * self.widget_scale))))

        self.mini_antigravity_icon = QLabel(self.mini_container)
        self.mini_antigravity_icon.setAccessibleName("Antigravity 配额")
        self.mini_antigravity_icon.setToolTip("Antigravity Gemini 5小时与周限额")
        self.mini_antigravity_quota = QLabel("—", self.mini_container)
        self.mini_antigravity_quota.setTextFormat(Qt.RichText)
        self.mini_antigravity_quota.setToolTip("Antigravity Gemini 5小时与周限额")
        self.mini_antigravity_sep = QLabel("|", self.mini_container)
        self.row2_layout.addWidget(self.mini_antigravity_icon)
        self.row2_layout.addWidget(self.mini_antigravity_quota)
        self.row2_layout.addWidget(self.mini_antigravity_sep)

        self.mini_claude_icon = QLabel(self.mini_container)
        self.mini_claude_5h = QLabel("--", self.mini_container)
        self.mini_claude_dot = QLabel("·", self.mini_container)
        self.mini_claude_wk = QLabel("--", self.mini_container)
        self.mini_claude_sep = QLabel("|", self.mini_container)
        for label in (self.mini_claude_icon, self.mini_claude_5h, self.mini_claude_dot, self.mini_claude_wk, self.mini_claude_sep):
            self.row2_layout.addWidget(label)
            label.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        self.mini_openai_icon = QLabel(self.mini_container)
        self.mini_openai_icon.setToolTip("ChatGPT / Codex 剩余限额")

        self.mini_cdx_5h = QLabel("--", self.mini_container)
        self.mini_cdx_dot = QLabel("·", self.mini_container)
        self.mini_cdx_wk = QLabel("--", self.mini_container)

        self.mini_sep1 = QLabel("|", self.mini_container)
        self.mini_sep2 = QLabel("|", self.mini_container)

        self.mini_cpu_icon = QLabel(self.mini_container)
        self.mini_cpu_icon.setToolTip("服务器 CPU 利用率 (quad / e5 / 8375c)")

        self.mini_srv_quad = QLabel("--", self.mini_container)
        self.mini_srv_e5 = QLabel("--", self.mini_container)
        self.mini_srv_8375c = QLabel("--", self.mini_container)

        self.mini_srv_labels = {
            "quad": self.mini_srv_quad,
            "e5": self.mini_srv_e5,
            "8375c": self.mini_srv_8375c,
        }

        self.row2_layout.addWidget(self.mini_openai_icon)
        self.row2_layout.addWidget(self.mini_cdx_5h)
        self.row2_layout.addWidget(self.mini_cdx_dot)
        self.row2_layout.addWidget(self.mini_cdx_wk)
        self.row2_layout.addWidget(self.mini_sep1)
        self.row2_layout.addWidget(self.mini_bt_lbl)
        self.row2_layout.addWidget(self.mini_sep2)
        self.row2_layout.addWidget(self.mini_cpu_icon)

        self.mini_srv_dots = []
        srv_keys = ["quad", "e5", "8375c"]
        for i, sid in enumerate(srv_keys):
            if i > 0:
                dot = QLabel("·", self.mini_container)
                self.mini_srv_dots.append(dot)
                self.row2_layout.addWidget(dot)
            self.row2_layout.addWidget(self.mini_srv_labels[sid])

        self.row2_layout.addStretch()
        self.mini_vbox.addLayout(self.row2_layout, 1, 0, 1, 2)

        # Ensure clicks anywhere on labels trigger container expand
        all_mini_widgets = [
            self.mini_nvidia_icon,
            self.mini_antigravity_icon, self.mini_antigravity_quota, self.mini_antigravity_sep,
            *self.mini_gpu_labels, *self.mini_gpu_dots,
            self.mini_sep_gpu_cpu,
            *self.mini_gpu_cpu_labels.values(), *self.mini_gpu_cpu_dots,
            self.mini_openai_icon, self.mini_cdx_5h, self.mini_cdx_dot, self.mini_cdx_wk,
            self.mini_sep1, self.mini_bt_lbl, self.mini_sep2, self.mini_cpu_icon,
            *self.mini_srv_labels.values(), *self.mini_srv_dots
        ]
        for w in all_mini_widgets:
            w.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            
        self.mini_container.mousePressEvent = self.mousePressEvent
        self.mini_container.mouseMoveEvent = self.mouseMoveEvent
        self.mini_container.mouseReleaseEvent = self.mouseReleaseEvent
        
        self.root_layout.addWidget(self.mini_container)
        self.mini_group_label = ClickableMiniGroupLabel(self)
        self._mini_main_group = ""
        self._mini_group_color = "#94A3B8"

    def get_mini_font_size(self, base_px: int = 10) -> int:
        """Calculate scaled font size for mini capsule items."""
        return max(7, int(round(base_px * self.mini_scale + 1e-5)))

    def update_mini_scale_styling(self):
        """Update fonts, icon sizes, and layout paddings for mini capsule based on scale."""
        if not hasattr(self, "mini_container"):
            return

        scale = self.mini_scale

        # 1. Margins and Spacing
        pad_x = max(3, int(round(5 * scale)))
        pad_y = max(1, int(round(2 * scale)))
        self.mini_vbox.setContentsMargins(pad_x, pad_y, pad_x, pad_y)
        self.mini_vbox.setSpacing(max(1, int(round(1 * scale))))
        
        spacing = max(1, int(round(2 * scale)))
        self.row1_layout.setSpacing(spacing)
        self.row2_layout.setSpacing(spacing)
        self.mini_vbox.setHorizontalSpacing(max(4, round(5 * scale)))

        icon_sz = max(9, int(round(13 * scale)))
        ag_icon_size = icon_sz
        self.mini_antigravity_icon.setFixedSize(ag_icon_size, ag_icon_size)
        self.mini_antigravity_icon.setPixmap(get_antigravity_pixmap(ag_icon_size))
        self.mini_antigravity_icon.setAlignment(Qt.AlignCenter)
        self.mini_antigravity_quota.setStyleSheet(
            f"font-size: {self.get_mini_font_size(9)}px;")

        # 2. Icon sizes
        self.mini_nvidia_icon.setPixmap(get_nvidia_pixmap(icon_sz))
        self.mini_openai_icon.setPixmap(get_openai_pixmap(icon_sz))
        self.mini_claude_icon.setPixmap(get_claude_pixmap(icon_sz))
        self.mini_cpu_icon.setPixmap(get_cpu_pixmap(icon_sz))

        # 3. Separators & Dots
        sep_fs = self.get_mini_font_size(9)
        dot_fs = self.get_mini_font_size(9)
        sep_style = f"font-size: {sep_fs}px; color: #4B5563; font-weight: 400; padding: 0 {max(1, int(round(2 * scale)))}px;"
        dot_style = f"font-size: {dot_fs}px; color: #6B7280; font-weight: 400;"

        self.mini_claude_sep.setStyleSheet(sep_style)
        self.mini_antigravity_sep.setStyleSheet(sep_style)
        self.mini_claude_dot.setStyleSheet(dot_style)
        self.mini_sep1.setStyleSheet(sep_style)
        self.mini_sep_gpu_cpu.setStyleSheet(sep_style)
        self.mini_sep2.setStyleSheet(sep_style)
        self.mini_cdx_dot.setStyleSheet(dot_style)
        for dot in self.mini_gpu_dots:
            dot.setStyleSheet(dot_style)
        for dot in self.mini_gpu_cpu_dots:
            dot.setStyleSheet(dot_style)
        for dot in self.mini_srv_dots:
            dot.setStyleSheet(dot_style)

        # 4. Re-apply border color state
        self._set_status_light_running(getattr(self, "_codex_running", False),
                                       getattr(self, "_claude_running", False),
                                       getattr(self, "_antigravity_running", False))

        # 5. Re-render labels with new scaled font sizes
        self._render_mini_bluetooth()
        self.update_mini_quota_display()
        self.update_mini_claude_display()
        self._render_mini_server_cpu()
        self._render_mini_gpu()
        if hasattr(self, "aihub_automation"):
            self.update_iq_status(self.aihub_automation.status)

    def _recenter_around(self, center_point):
        """Reposition window so that its center matches center_point while staying within screen bounds."""
        screen = QApplication.screenAt(center_point) if center_point is not None else None
        if screen is None:
            screen = window_screen(self)
            if screen is None:
                return
            area = screen.availableGeometry()
            center_point = QPoint(area.right() - 150, area.top() + 100)

        w = self.width()
        h = self.height()
        area = screen.availableGeometry()
        new_x = max(area.left() + 6, min(center_point.x() - w // 2, area.right() - w - 6))
        new_y = max(area.top() + 6, min(center_point.y() - h // 2, area.bottom() - h - 6))
        self.move(new_x, new_y)
        self.cfg.set("window_pos", [new_x, new_y])

    def expand_to_full(self):
        """Expand to full detailed card, expanding symmetrically around center."""
        if self.is_mini:
            old_center = self.frameGeometry().center()
            self._last_mini_pos = self.pos()
            self._last_mini_center = old_center
            self._expanded_dragged = False
            self.is_mini = False
            self._expand_timestamp = time.time()
            self.cfg.set("is_mini_mode", False)
            self.update_mode_visibility()
            self._recenter_around(old_center)
            self.raise_()
            self.activateWindow()
            self.setFocus()

    def collapse_to_mini(self):
        """Collapse back to mini capsule, shrinking back symmetrically to center."""
        if not self.is_mini:
            old_center = self.frameGeometry().center()
            self.is_mini = True
            self.cfg.set("is_mini_mode", True)
            self.update_mode_visibility()
            
            center_to_use = old_center
            mini_center = getattr(self, "_last_mini_center", None)
            if mini_center is not None and not getattr(self, "_expanded_dragged", False):
                current_screen = window_screen(self)
                if current_screen is not None and QApplication.screenAt(mini_center) is current_screen:
                    center_to_use = mini_center
                
            self._recenter_around(center_to_use)

    def toggle_mode(self):
        """Toggle between Mini capsule and Expanded card."""
        if self.is_mini:
            self.expand_to_full()
        else:
            self.collapse_to_mini()

    def _has_active_modal_or_dialog(self) -> bool:
        """Check if any modal, popup, or active dialog is currently open or visible."""
        if QApplication.activeModalWidget() is not None:
            return True
        if QApplication.activePopupWidget() is not None:
            return True
        for d in self.findChildren(QDialog):
            if d.isVisible():
                return True
        for w in QApplication.topLevelWidgets():
            if isinstance(w, (QDialog, QMenu)) and w.isVisible() and w != self:
                return True
        return False

    def _check_auto_collapse_safety(self):
        """Safety check to auto-collapse if window is expanded but lost active focus."""
        if self.is_mini or self._user_hidden:
            return
        if time.time() - getattr(self, "_expand_timestamp", 0) < 0.6:
            return
        if QApplication.mouseButtons() != Qt.NoButton or getattr(self, "_dragging", False):
            return
        if self._has_active_modal_or_dialog():
            return
        if not self.isActiveWindow():
            self.collapse_to_mini()

    def changeEvent(self, event):
        """Auto-collapse to mini capsule when losing window focus; reject minimization unless user-hidden."""
        if event.type() == QEvent.WindowStateChange:
            if self.isMinimized() and not getattr(self, "_user_hidden", False):
                QTimer.singleShot(0, self.ensure_topmost)
        elif event.type() in (QEvent.ActivationChange, QEvent.WindowDeactivate):
            if not self.isActiveWindow() and not self.is_mini and not self._user_hidden:
                # Do not collapse if user is interacting with an open dialog or menu
                if not self._has_active_modal_or_dialog():
                    self.collapse_to_mini()
        super().changeEvent(event)

    def nativeEvent(self, eventType, message):
        """Observe display notifications and protect the floating widget from Win+D."""
        if sys.platform == "win32" and bytes(eventType) == b"windows_generic_MSG":
            try:
                msg = wintypes.MSG.from_address(int(message))
                if is_display_notification(msg.message, msg.wParam):
                    self._schedule_display_update()
                # WM_SYSCOMMAND (0x0112): Block SC_MINIMIZE (0xF020)
                if msg.message == 0x0112 and (msg.wParam & 0xFFF0) == 0xF020:
                    if not getattr(self, "_user_hidden", False):
                        return True, 0
                # WM_WINDOWPOSCHANGING (0x0046): Block moving to -32000 (Win+D minimize)
                elif msg.message == 0x0046 and msg.lParam:
                    class _WINDOWPOS(ctypes.Structure):
                        _fields_ = [
                            ('hwnd', wintypes.HWND),
                            ('hwndInsertAfter', wintypes.HWND),
                            ('x', ctypes.c_int),
                            ('y', ctypes.c_int),
                            ('cx', ctypes.c_int),
                            ('cy', ctypes.c_int),
                            ('flags', wintypes.UINT)
                        ]
                    pos = _WINDOWPOS.from_address(msg.lParam)
                    if (pos.x <= -30000 or pos.y <= -30000) and not getattr(self, "_user_hidden", False):
                        pos.flags |= (0x0001 | 0x0002)  # SWP_NOSIZE | SWP_NOMOVE
                        return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def _sync_mini_group(self):
        label = getattr(self, "mini_group_label", None)
        if label is not None:
            label.sync(self, self._mini_main_group, self._mini_group_color)

    def moveEvent(self, event):
        super().moveEvent(event)
        self._sync_mini_group()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_mini_group()

    def hideEvent(self, event):
        """Catch accidental system hiding (e.g. Win+D or screen power cycle) and resurrect."""
        if not getattr(self, "_user_hidden", False) and not getattr(self, "_closing", False):
            QTimer.singleShot(150, self.ensure_topmost)
        if hasattr(self, "mini_group_label"):
            self.mini_group_label.hide()
        super().hideEvent(event)

    def hide_to_tray(self):
        self._user_hidden = True
        self.hide()

    def show_from_tray(self):
        if self._closing:
            return
        self._user_hidden = False
        self.ensure_topmost()
        self.raise_()
        self.activateWindow()

    def fix_tooltip_zorder(self):
        """Ensure any active QToolTip window is owned by this window and placed at the top of the topmost band."""
        if sys.platform != "win32":
            return
        try:
            u32 = USER32
            hwnd_main = int(self.winId())
            for w in QApplication.topLevelWidgets():
                if w != self and "QLabel" in w.__class__.__name__:
                    hwnd_tip = int(w.winId())
                    # Setting the main window as owner ensures Windows always paints the tooltip in front
                    u32.SetWindowLongPtrW(hwnd_tip, -8, hwnd_main)  # GWLP_HWNDPARENT = -8
                    u32.SetWindowPos(hwnd_tip, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass

    def ensure_topmost(self):
        """Ensure window remains visible and topmost unless user explicitly hid it."""
        if getattr(self, "_user_hidden", False) or getattr(self, "_closing", False):
            return
        if self.isMinimized():
            self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
            self.showNormal()
        if not self.isVisible():
            self.show()
        if USER32 is not None:
            hwnd = int(self.winId())
            if not USER32.IsWindowVisible(hwnd):
                USER32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
            if self.cfg.get("always_on_top", True) and not QToolTip.isVisible() and not self._has_active_modal_or_dialog():
                USER32.SetWindowPos(
                    hwnd, -1, 0, 0, 0, 0,
                    0x0001 | 0x0002 | 0x0010 | 0x0040 | 0x0200,
                )  # Keep size, position, focus and owner order while restoring visibility.
        elif self.cfg.get("always_on_top", True) and not QToolTip.isVisible() and not self._has_active_modal_or_dialog():
            self.raise_()

    def update_mode_visibility(self):
        """Instant toggle between mini and expanded views with zero lag."""
        base_w = int(round(850 * self.widget_scale))
        base_h = self._expanded_content_height()
        if self.is_mini:
            self.root_layout.setContentsMargins(0, 0, 0, 0)
            self.expanded_container.hide()
            self.mini_container.show()
            self._resize_mini_to_contents()
        else:
            self.root_layout.setContentsMargins(0, 0, 0, 0)
            self.mini_container.hide()
            self.expanded_container.show()
            self.setFixedSize(base_w, base_h)
            self._schedule_content_resize()

        self._sync_mini_group()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "left_col", None) and event.type() == QEvent.LayoutRequest:
            self._schedule_content_resize()
        return super().eventFilter(obj, event)

    def _expanded_content_height(self):
        for component in (self.battery_view, self.claude_view, self.codex_view):
            component.ensurePolished()
            component.layout().invalidate()
            component.layout().activate()
        self.left_col.layout().invalidate()
        content = self.left_col.layout().sizeHint().height()
        margins = self.exp_layout.contentsMargins()
        title = self.exp_layout.itemAt(0).sizeHint().height()
        desired = max(round(360 * self.widget_scale), content + title + margins.top() + margins.bottom() + self.exp_layout.spacing() + 4)
        desired = round(desired * 1.25)
        screen = self.windowHandle().screen() if self.windowHandle() else QApplication.primaryScreen()
        if screen is None or sip.isdeleted(screen):
            screen = QApplication.primaryScreen()
        if screen is None:
            return desired
        return max(1, min(desired, screen.availableGeometry().height() - 20))

    def _schedule_content_resize(self):
        if getattr(self, "_height_update_pending", False):
            return
        self._height_update_pending = True
        QTimer.singleShot(100, self._resize_expanded_to_contents)

    def _resize_expanded_to_contents(self):
        self._height_update_pending = False
        if self.is_mini:
            return
        height = self._expanded_content_height()
        if height != self.height():
            self.setFixedSize(round(850 * self.widget_scale), height)
            self._keep_on_screen(window_screen(self))

    def _resize_mini_to_contents(self):
        if not self.is_mini:
            return
        self.mini_vbox.invalidate()
        hint = self.mini_vbox.sizeHint()
        self.setFixedSize(
            max(round(178 * self.mini_scale), hint.width() + 4),
            max(round(35 * self.mini_scale), hint.height() + 4),
        )

    @staticmethod
    def _fit_scale(requested, screen, mini=False):
        if screen is None or sip.isdeleted(screen):
            screen = QApplication.primaryScreen()
        if screen is None:
            return max(0.5, float(requested))
        available = screen.availableGeometry()
        width, height = (350, 55) if mini else (850, 450)
        return max(0.1, min(max(0.5, float(requested)),
                            (available.width() - 20) / width,
                            (available.height() - 20) / height))

    def _apply_expanded_spacing(self):
        scale = self.widget_scale
        self.exp_layout.setContentsMargins(round(8 * scale), round(7 * scale), round(8 * scale), round(7 * scale))
        self.exp_layout.setSpacing(max(2, round(6 * scale)))
        self.cols_layout.setSpacing(max(2, round(6 * scale)))
        self.left_scroll.setFixedWidth(round(190 * scale))
        # The scrollbar uses space within the left column only when needed.
        self.left_col.setMinimumWidth(0)
        self.left_col.setMaximumWidth(16777215)
        for col in (self.left_col, self.mid_col, self.right_col):
            col.layout().setSpacing(max(2, round(6 * scale)))

    def event(self, event):
        handled = super().event(event)
        if event.type() == QEvent.WinIdChange:
            self._schedule_display_update()
        return handled

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_mini_group()
        if not getattr(self, "_screen_connected", False):
            app = QApplication.instance()
            app.screenAdded.connect(self._schedule_display_update)
            app.screenRemoved.connect(self._schedule_display_update)
            app.primaryScreenChanged.connect(self._schedule_display_update)
            self._screen_connected = True
        self._schedule_display_update()

    def _watch_display_window(self, handle, hwnd):
        previous = getattr(self, "_watched_display_window", None)
        if handle is not previous:
            if previous is not None and not sip.isdeleted(previous):
                previous.screenChanged.disconnect(self._schedule_display_update)
            self._watched_display_window = handle
            if handle is not None:
                handle.screenChanged.connect(self._schedule_display_update)
        registered = getattr(self, "_session_hwnd", None)
        if hwnd != registered:
            if registered is not None:
                watch_windows_session(registered, False)
            self._session_hwnd = hwnd if hwnd is not None and watch_windows_session(hwnd, True) else None

    def _watch_screen(self, screen):
        if screen is not None and sip.isdeleted(screen):
            screen = QApplication.primaryScreen()
        if screen is self._watched_screen:
            return
        previous = self._watched_screen
        if previous is not None:
            try:
                previous.availableGeometryChanged.disconnect(self._schedule_display_update)
                previous.geometryChanged.disconnect(self._schedule_display_update)
                previous.logicalDotsPerInchChanged.disconnect(self._schedule_display_update)
                previous.physicalDotsPerInchChanged.disconnect(self._schedule_display_update)
            except (RuntimeError, TypeError):
                pass
        self._watched_screen = screen
        if screen is not None:
            screen.availableGeometryChanged.connect(self._schedule_display_update)
            screen.geometryChanged.connect(self._schedule_display_update)
            screen.logicalDotsPerInchChanged.connect(self._schedule_display_update)
            screen.physicalDotsPerInchChanged.connect(self._schedule_display_update)

    def _schedule_display_update(self, *args):
        timer = getattr(self, "_display_update_timer", None)
        if timer is not None and not getattr(self, "_closing", False):
            self._display_check_index = 0
            timer.start(DISPLAY_CHECK_DELAYS_MS[0])

    def _run_display_update(self):
        if self._closing:
            return
        self._display_check_index += 1
        self._refresh_display_metrics()
        # A screen change during layout may already have scheduled a fresh series.
        if (not self._closing and not self._display_update_timer.isActive()
                and self._display_check_index < len(DISPLAY_CHECK_DELAYS_MS)):
            self._display_update_timer.start(DISPLAY_CHECK_DELAYS_MS[self._display_check_index])

    def _check_display_recovery(self):
        calibration = self._last_display_calibration
        if calibration is not None and not self._display_update_timer.isActive():
            _, _, last_dpr, compensation, *_ = calibration
            # Qt can update the backing store DPR without emitting a screen DPI signal.
            if compensation != 1.0 and self.devicePixelRatioF() != last_dpr:
                self._schedule_display_update()

    def _scales_for_display(self, screen, compensation):
        requested = self.requested_scale * compensation
        return self._fit_scale(requested, screen), self._fit_scale(requested, screen, mini=True)

    def _refresh_display_metrics(self):
        hwnd = native_display_handle(self)
        self._watch_display_window(self.windowHandle(), hwnd)
        screen = window_screen(self)
        self._watch_screen(screen)
        if screen is None:
            return
        native_dpi = native_window_dpi(hwnd)
        qt_dpr = self.devicePixelRatioF()
        compensation = dpi_compensation(native_dpi, qt_dpr)
        scales = self._scales_for_display(screen, compensation)
        if scales != (self.widget_scale, self.mini_scale):
            self._apply_display_scale(screen, scales)
        else:
            self.update_mode_visibility()
            self._keep_on_screen(screen)

        calibration = (screen.name(), native_dpi, qt_dpr, compensation, self.requested_scale, *scales)
        if calibration != self._last_display_calibration:
            self._last_display_calibration = calibration
            LOG.info("Display calibration screen=%r native_dpi=%s qt_dpr=%.3f compensation=%.3f "
                     "requested=%.3f expanded=%.3f mini=%.3f mode=%s logical_size=%dx%d",
                     *calibration, "mini" if self.is_mini else "expanded", self.width(), self.height())

    def _keep_on_screen(self, screen):
        if getattr(self, "_is_dragging", False):
            return
        if screen is None or sip.isdeleted(screen):
            screen = QApplication.screenAt(self.geometry().center()) or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(
            max(area.left(), min(self.x(), area.right() - self.width() + 1)),
            max(area.top(), min(self.y(), area.bottom() - self.height() + 1)),
        )

    def set_scale(self, scale_val: float, persist: bool = True):
        """Set UI size scale and dynamically recompute all fonts, margins, and subviews."""
        self.requested_scale = max(0.5, float(scale_val))
        screen = window_screen(self)
        if persist:
            self.cfg.set("scale", self.requested_scale)
        native_dpi = native_window_dpi(native_display_handle(self))
        compensation = dpi_compensation(native_dpi, self.devicePixelRatioF())
        self._apply_display_scale(screen, self._scales_for_display(screen, compensation))

    def _apply_display_scale(self, screen, scales):
        self.widget_scale, self.mini_scale = scales

        # 1. Update window-level QSS stylesheet (dynamically scales all standard fonts)
        self.setFont(pixel_font("Segoe UI", max(7, round(10 * self.widget_scale))))
        self._apply_main_stylesheet()
        
        # 2. Update title bar buttons and icon
        title_fs = max(8, int(round(11 * self.widget_scale)))
        self.title_icon.setStyleSheet(f"font-size: {title_fs}px;")
        btn_sz = max(14, int(round(18 * self.widget_scale)))
        self.btn_mini_toggle.setFixedSize(btn_sz, btn_sz)
        self.btn_settings.setFixedSize(btn_sz, btn_sz)
        
        # 3. Update column fixed widths
        if hasattr(self, "left_col"):
            self.left_scroll.setFixedWidth(round(190 * self.widget_scale))
        if hasattr(self, "right_col"):
            self.right_col.setFixedWidth(int(round(178 * self.widget_scale)))
            
        # 4. Notify subviews to update their custom internal fonts and item heights
        if hasattr(self, "battery_view") and hasattr(self.battery_view, "set_scale"):
            self.battery_view.set_scale(self.widget_scale)
        if hasattr(self, "codex_view") and hasattr(self.codex_view, "set_scale"):
            self.codex_view.set_scale(self.widget_scale)
        if hasattr(self, "relay_view") and hasattr(self.relay_view, "set_scale"):
            self.relay_view.set_scale(self.widget_scale)
        if hasattr(self, "gpu_view") and hasattr(self.gpu_view, "set_scale"):
            self.gpu_view.set_scale(self.widget_scale)
            
        self.claude_view.set_scale(self.widget_scale)
        self.antigravity_view.set_scale(self.widget_scale)
        self._apply_expanded_spacing()

        # 5. Update mini capsule fonts, icon pixmaps, and spacings
        self.update_mini_scale_styling()
        
        # 6. Re-apply mode visibility and geometry
        self.update_mode_visibility()
        self._keep_on_screen(screen)

    def apply_theme_and_opacity(self):
        """Apply configured opacity."""
        opacity = self.cfg.get("opacity", 0.95)
        self.setWindowOpacity(float(opacity))

    def restore_position(self):
        """Restore saved window coordinates or place near top-right."""
        pos = self.cfg.get("window_pos")
        screen = QApplication.screenAt(QPoint(*pos)) if pos and len(pos) == 2 else None
        screen = screen or QApplication.primaryScreen()
        area = screen.availableGeometry()
        if pos and len(pos) == 2:
            self.move(*pos)
        else:
            self.move(area.right() - self.width() - 20, area.top() + 80)
        self._keep_on_screen(screen)

    def setup_timers(self):
        """Setup non-blocking timers."""
        # 1. Bluetooth timer
        self.bt_timer = QTimer(self)
        self.bt_timer.timeout.connect(self.scan_bluetooth_async)
        bt_sec = max(3, int(self.cfg.get("bt_interval_sec", 10)))
        self.bt_timer.start(bt_sec * 1000)
        
        # 2. Codex Quota timer (every minute)
        self.codex_timer = QTimer(self)
        self.codex_timer.timeout.connect(lambda: self.fetch_codex_async(force=True))
        cdx_sec = max(20, int(self.cfg.get("codex_interval_sec", 60)))
        self.codex_timer.setInterval(cdx_sec * 1000)
        if self.cfg.get("codex_quota_enabled", True):
            self.codex_timer.start()
        
        self.claude_timer = QTimer(self)
        self.claude_timer.timeout.connect(self.fetch_claude_async)
        self.claude_timer.setInterval(max(60, int(self.cfg.get("claude_interval_sec", 60))) * 1000)
        if self.cfg.get("claude_quota_enabled", True):
            self.claude_timer.start()

        # 3. Status Light & Activity timer. The file scan runs in a worker.
        self.activity_timer = QTimer(self)
        self.activity_timer.timeout.connect(self.check_codex_activity_fast)
        self.activity_timer.start(2000)

        self.antigravity_quota_timer = QTimer(self)
        self.antigravity_quota_timer.timeout.connect(self._refresh_antigravity_async)
        self._apply_antigravity_quota_interval()
        self.antigravity_quota_timer.start()
        QTimer.singleShot(500, self._refresh_antigravity_async)

        # 4. Relay Station timer (Square API & AIHub, every minute)
        self.relay_timer = QTimer(self)
        self.relay_timer.timeout.connect(lambda: self.fetch_relay_async(force=True))
        relay_sec = max(20, int(self.cfg.get("relay_interval_sec", 60)))
        self.relay_timer.start(relay_sec * 1000)

        # 5. Safety auto-collapse check timer
        self._expand_timestamp = 0
        self.focus_check_timer = QTimer(self)
        self.focus_check_timer.timeout.connect(self._check_auto_collapse_safety)
        self.focus_check_timer.start(350)

        # 6. Anti-disappearing and topmost watchdog timer (every 2.5s)
        self.watchdog_timer = QTimer(self)
        self.watchdog_timer.timeout.connect(self.ensure_topmost)
        self.watchdog_timer.timeout.connect(self._check_display_recovery)
        self.watchdog_timer.start(2500)

    # -------------------------------------------------------------
    # Fast Activity & Data Methods
    # -------------------------------------------------------------
    def check_codex_activity_fast(self):
        """Schedule an activity check without blocking the UI event loop."""
        if self._activity_worker is not None:
            return

        self._activity_worker = CodexActivityWorker(self.activity_tracker, self.claude_activity_tracker)
        self._activity_worker.activity_ready.connect(self._set_status_light_running)
        self._activity_worker.finished.connect(self._on_activity_worker_finished)
        self._activity_worker.start()

    def _on_activity_worker_finished(self):
        worker = self.sender()
        if worker is None:
            return
        if worker is self._activity_worker:
            self._activity_worker = None
        worker.deleteLater()

    def _set_status_light_running(self, running: bool, claude_running: bool = False,
                                  antigravity_running: Optional[bool] = None):
        self._codex_running = running
        self._claude_running = claude_running
        antigravity_running = antigravity_running is True
        self._antigravity_running = antigravity_running
        running_count = sum((running, claude_running, antigravity_running))
        state = "both" if running_count >= 2 else "codex" if running or antigravity_running else "claude" if claude_running else "idle"
        colors = dict(self.cfg.get("activity_colors") or {})
        harness_colors = self.cfg.get("harness_colors") or {}
        if running_count >= 2:
            color = QColor(harness_colors.get("multiple", "#EF4444"))
            colors["both"] = color.name().upper() if color.isValid() else "#EF4444"
        elif antigravity_running:
            color = QColor(harness_colors.get("antigravity", "#E6FF00"))
            colors["codex"] = color.name().upper() if color.isValid() else "#E6FF00"
        self._apply_main_stylesheet()
        for container in (self.mini_container, self.expanded_container):
            if container.property("activity_state") == state:
                continue
            container.setProperty("activity_state", state)
            container.style().unpolish(container)
            container.style().polish(container)
            container.update()

    def refresh_all_data(self, force: bool = True):
        """Trigger async scan for Bluetooth, Codex, and Relay Stations."""
        self.scan_bluetooth_async()
        self.fetch_codex_async(force=force)
        self.fetch_claude_async(force=force)
        self._refresh_antigravity_async()
        self.fetch_relay_async(force=force)

    def scan_bluetooth_async(self):
        """Asynchronously scan Bluetooth devices in background thread."""
        if self._bt_worker is not None:
            return
            
        only_conn = self.cfg.get("only_connected", True)
        self._bt_worker = BluetoothScanWorker(only_connected=only_conn)
        self._bt_worker.devices_ready.connect(self.on_bluetooth_devices_received)
        self._bt_worker.finished.connect(self._on_bt_worker_finished)
        self._bt_worker.start()

    def _on_bt_worker_finished(self):
        worker = self.sender()
        if worker is None:
            return
        if worker is self._bt_worker:
            self._bt_worker = None
        worker.deleteLater()

    def on_bluetooth_devices_received(self, devices: List[Dict[str, Any]]):
        """Receive devices from background worker without blocking UI."""
        self._current_devices = devices
        previous_count = len(self.battery_view._last_devices)
        self.battery_view.update_devices(devices)
        if min(previous_count, 2) != min(len(devices), 2):
            self._schedule_content_resize()
        self._render_mini_bluetooth()

    def _render_mini_bluetooth(self):
        """Render Bluetooth device battery in mini capsule."""
        all_devices = getattr(self, "_current_devices", [])
        devices = [device for device in all_devices if isinstance(device.get("battery"), (int, float))]
        fs = self.get_mini_font_size(10)
        if devices:
            # Priority 1: Microphone (DJI, Mic, Rode, Shure, 麦克风, or 🎙️ icon)
            mic_dev = next((d for d in devices if any(k in d.get("name", "").lower() for k in ["dji", "mic", "rode", "麦克风", "话筒", "shure", "lark", "hollyland"]) or d.get("icon") == "🎙️"), None)
            if mic_dev:
                target_dev = mic_dev
            else:
                # Priority 2: Fallback to the connected device with the lowest battery
                target_dev = min(devices, key=lambda x: x.get("battery", 100))
                
            icon = target_dev.get("icon", "📶")
            bat = target_dev.get("battery", 0)
            color = target_dev.get("status_color", "#10B981")
            
            self.mini_bt_lbl.setText(f"{icon} {bat}")
            self.mini_bt_lbl.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: {color};")
            self.mini_bt_lbl.setToolTip(f"显示外设: {target_dev.get('name')} ({bat}%)\n(共 {len(all_devices)} 台设备在线)")
        else:
            self.mini_bt_lbl.setText(f"📶 {len(all_devices)}台" if all_devices else "📶 --")
            self.mini_bt_lbl.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: #9CA3AF;")
            self.mini_bt_lbl.setToolTip("在线设备未提供电量" if all_devices else "无在线蓝牙设备")

    def fetch_claude_async(self, force=False):
        if not self.cfg.get("claude_quota_enabled", True):
            self.on_claude_data_received({"success": False, "disabled": True, "error": "额度检测已关闭"})
            return
        if self._claude_worker is not None:
            return
        self._claude_worker = CodexFetchWorker(self.claude_client, force=force)
        self._claude_worker.data_ready.connect(self.on_claude_data_received)
        self._claude_worker.finished.connect(self._on_claude_worker_finished)
        self._claude_worker.start()

    def on_claude_data_received(self, data):
        if not self.cfg.get("claude_quota_enabled", True):
            data = {"success": False, "disabled": True, "error": "额度检测已关闭"}
        self._current_claude_data = data
        self.claude_view.setVisible(not data.get("disabled", False))
        self.claude_view.update_data(data)
        self._schedule_content_resize()
        self.update_mini_claude_display()

    def _on_claude_worker_finished(self):
        worker = self.sender()
        if worker is None:
            return
        if worker is self._claude_worker:
            self._claude_worker = None
        worker.deleteLater()

    def fetch_codex_async(self, force: bool = False):
        """Run async thread for ChatGPT/Codex quota lookup."""
        if self._closing:
            return
        self._codex_retry_timer.stop()
        if not self.cfg.get("codex_quota_enabled", True):
            self.on_codex_data_received({"success": False, "disabled": True, "error": "额度检测已关闭"})
            return
        if self._codex_worker is not None:
            return
            
        self._codex_worker = CodexFetchWorker(self.codex_client, force=force)
        self._codex_worker.data_ready.connect(self.on_codex_data_received)
        self._codex_worker.finished.connect(self._on_codex_worker_finished)
        self._codex_worker.start()

    def _on_codex_worker_finished(self):
        worker = self.sender()
        if worker is None:
            return
        if worker is self._codex_worker:
            self._codex_worker = None
        worker.deleteLater()

    def on_codex_data_received(self, data: Dict[str, Any]):
        """Callback when Codex data arrives."""
        if not self.cfg.get("codex_quota_enabled", True):
            data = {"success": False, "disabled": True, "error": "额度检测已关闭"}
        self._current_codex_data = data
        self.codex_view.update_data(data)
        self._schedule_content_resize()
        self.update_mini_quota_display()
        
        self._codex_retry_timer.stop()
        if data.get("success") or data.get("disabled"):
            self._codex_retry_attempts = 0
        elif not self._closing and self._codex_retry_attempts < 3:
            delay = (5000, 15000, 45000)[self._codex_retry_attempts]
            self._codex_retry_attempts += 1
            self._codex_retry_timer.start(delay)
            
        if not self.is_mini:
            self._schedule_content_resize()

    def _retry_codex_quota(self):
        if not self._closing and self.cfg.get("codex_quota_enabled", True):
            self.fetch_codex_async(force=True)

    def fetch_relay_async(self, force: bool = False, *, square: bool = True, aihub: bool = True):
        """Asynchronously fetch Square API and AIHub data in background."""
        if self._closing:
            return
        if square and self._relay_worker is not None and force:
            self._square_refresh_pending = True
        if square and self._relay_worker is None:
            self._relay_worker = RelayFetchWorker(self.square_client, None, force=force)
            self._relay_worker.square_ready.connect(self.on_square_data_received)
            self._relay_worker.finished.connect(self._on_relay_worker_finished)
            self._relay_worker.start()
        if aihub and self._aihub_fetch_worker is not None and force:
            self._aihub_refresh_pending = True
        if aihub and self._aihub_fetch_worker is None:
            self._aihub_fetch_worker = AIHubFetchWorker(
                None, self.aihub_client, force=force,
                model=options(self.cfg).get("reference_model", ""))
            self._aihub_fetch_worker.configuration_revision = self._aihub_configuration_revision
            self._aihub_fetch_worker.aihub_ready.connect(self.on_aihub_data_received)
            self._aihub_fetch_worker.finished.connect(self._on_relay_worker_finished)
            self._aihub_fetch_worker.start()

    def _on_relay_worker_finished(self):
        worker = self.sender()
        if worker is None:
            return
        if worker is self._relay_worker:
            self._relay_worker = None
            if self._square_refresh_pending and not self._closing:
                self._square_refresh_pending = False
                self.fetch_relay_async(force=True, aihub=False)
        if worker is self._aihub_fetch_worker:
            self._aihub_fetch_worker = None
            if self._aihub_refresh_pending and not self._closing:
                self._aihub_refresh_pending = False
                self.aihub_client.cached_data = None
                self.aihub_client.last_fetch_time = 0
                self.fetch_relay_async(force=True, square=False)
        worker.deleteLater()

    def _save_aihub_reference_model(self, _index):
        if self._closing:
            return
        current_model = options(self.cfg)["reference_model"]
        model = self.relay_view.aihub_model_combo.selected_model()
        saved = self.cfg.get("aihub_automation") or {}
        if model == current_model and (model or saved.get("reference_model_explicit") is True):
            return
        settings = {**saved, "reference_model": model, "reference_model_explicit": True}
        if not self.cfg.set("aihub_automation", settings):
            with QSignalBlocker(self.relay_view.aihub_model_combo):
                self.relay_view.aihub_model_combo.set_model(current_model)
            QMessageBox.warning(self, "保存失败", self.cfg.last_error or "榜单参考模型未保存，请重试。")
            return
        self.aihub_automation.reconfigure()

    def _on_aihub_configuration_changed(self):
        if self._closing:
            return
        self._aihub_configuration_revision += 1
        self.aihub_client.cached_data = None
        self.aihub_client.last_fetch_time = 0
        self._apply_main_stylesheet()
        self._refresh_border_alert()
        model = options(self.cfg)["reference_model"]
        combo = getattr(self.relay_view, "aihub_model_combo", None)
        if isinstance(combo, QObject):
            with QSignalBlocker(combo):
                combo.set_model(model)
        else:
            combo.set_model(model)
        previous = getattr(self.relay_view, "_aihub_data", None)
        if not isinstance(previous, dict):
            previous = {}
        loading = {**previous, "success": False, "refreshing": True,
                   "requested_reference_model": model or None}
        if not previous:
            loading.update({"reference_model": model or None,
                            "monitored_providers": [], "all_providers": []})
        self.relay_view.update_aihub_data(loading)
        self.fetch_relay_async(force=True, square=False)

    def on_square_data_received(self, data: Dict[str, Any]):
        """Render Square API data."""
        # A request already in flight can finish after the filter was saved.
        if (("selected_groups" in data
             and data["selected_groups"] != self.square_client.get_selected_groups())
                or ("selected_models" in data
                    and data["selected_models"] != self.square_client.get_selected_models())):
            return
        self.relay_view.update_square_data({**data, "refreshing": self._square_refresh_pending})
        scope = self._square_alert_scope()
        if data.get("ratio_scope") == scope:
            state = self.cfg.get("square_ratio_history", {}).get(scope, {})
            observed = track_ratio_changes(state, data["ratio_observations"],
                                           self.square_client.get_selected_groups(),
                                           data["ratio_observed_at"])
            if observed != state and not self._save_square_alert_state(scope, observed):
                self.relay_view.btn_sq_changes.setToolTip("倍率记录保存失败，下次刷新时重试")
            else:
                self.relay_view.btn_sq_changes.setToolTip("查看已关注分组的倍率变动")
        self._refresh_square_alert()
        if not self.is_mini:
            self._schedule_content_resize()

    def _square_alert_scope(self):
        return self.square_client.ratio_scope()

    def _save_square_alert_state(self, scope, state):
        return self.cfg.set("square_ratio_history", {**self.cfg.get("square_ratio_history", {}), scope: state})

    def _set_square_flash(self, phase):
        for container in (self.expanded_container, self.mini_container):
            if container.property("square_flash") != phase:
                container.setProperty("square_flash", phase)
                container.style().unpolish(container)
                container.style().polish(container)
                container.update()

    def _advance_square_flash(self):
        kind = self._border_alert_kind
        property_name = "square_flash" if kind == "square" else "aihub_flash"
        phase = self.expanded_container.property(property_name)
        self._set_alert_flash(kind, "second" if phase == "first" else "first")

    def _set_alert_flash(self, kind, phase):
        properties = {"square_flash": phase if kind == "square" else "",
                      "aihub_alert": kind if kind in ("degradation", "recommendation") else "",
                      "aihub_flash": phase if kind in ("degradation", "recommendation") else ""}
        for container in (self.expanded_container, self.mini_container):
            for name, value in properties.items():
                container.setProperty(name, value)
            container.style().unpolish(container)
            container.style().polish(container)
            container.update()

    def _refresh_border_alert(self):
        square_state = self.cfg.get("square_ratio_history", {}).get(self._square_alert_scope(), {})
        square_events = ([event for event in square_state.get("events", []) if not event.get("confirmed")]
                         if self.cfg.get("square_alert_enabled", True) else [])
        controller = getattr(self, "aihub_automation", None)
        state = controller.alert_state() if controller is not None else {}
        events = pending_alerts(state)
        kind = border_alert(state, bool(square_events))
        self._refresh_alert_reason(controller, events, square_events, kind)
        if kind != getattr(self, "_border_alert_kind", "") or not kind:
            self._set_alert_flash(kind, "first" if kind else "")
        self._border_alert_kind = kind
        if kind:
            if not self.square_flash_timer.isActive():
                self.square_flash_timer.start()
        else:
            self.square_flash_timer.stop()

    def _refresh_alert_reason(self, controller, events, square_events, kind):
        self._header_alert_snapshot = {
            "aihub_scope": controller.alert_scope() if controller is not None else None,
            "aihub_ids": {event["id"] for event in events},
            "square_scope": self._square_alert_scope(),
            "square_ids": {event["id"] for event in square_events},
        }
        names = {}
        if events:
            names = controller.store.group_names(scope_for(options(self.cfg), self.cfg.get("aihub_email", "")))
            names.update(controller.status.get("group_names") or {})
        def group_name(identity):
            return names.get(str(identity)) or f"分组 #{identity}"

        summaries, details = [], []
        for alert_kind, label in (("degradation", "主分组降智"), ("recommendation", "建议切换")):
            matching = [event for event in events if event["kind"] == alert_kind]
            for event in matching:
                groups = group_name(event["group_id"])
                if alert_kind == "recommendation":
                    groups += " → " + group_name(event["target_group_id"])
                stamp = time.strftime("%m-%d %H:%M", time.localtime(event["at"]))
                details.append(f"{stamp} · {label} · {groups} · {event['message']}")
            if matching:
                latest = matching[-1]
                target = group_name(latest.get("target_group_id", latest["group_id"]))
                summaries.append(f"{label} · {target}" + (f"（{len(matching)} 条）" if len(matching) > 1 else ""))
        for event in square_events:
            stamp = time.strftime("%m-%d %H:%M", time.localtime(event["at"]))
            details.append(f"{stamp} · Square 倍率变动 · {event['name']} · {event['before']}× → {event['after']}×")
        if square_events:
            latest = square_events[-1]
            summaries.append(f"Square 倍率变动 · {latest['name']} {latest['before']}× → {latest['after']}×"
                             + (f"（{len(square_events)} 条）" if len(square_events) > 1 else ""))
        button = self.alert_reason_button
        action = "点击停止闪烁" if kind else "点击确认提醒"
        text = "  |  ".join(summaries) + (f" · {action}" if summaries else "")
        button.setText(text)
        button.setAccessibleName(text)
        button.setToolTip("\n".join(details + [action]) if details else "")
        button.setEnabled(bool(summaries))
        if button.property("alert_kind") != kind:
            button.setProperty("alert_kind", kind)
            button.style().unpolish(button)
            button.style().polish(button)
            button.update()

    def _acknowledge_header_alerts(self):
        snapshot = self._header_alert_snapshot
        controller = getattr(self, "aihub_automation", None)
        saved = True
        if snapshot["aihub_ids"] and controller is not None:
            saved = controller.acknowledge_alerts(snapshot["aihub_scope"], snapshot["aihub_ids"])
        if snapshot["square_ids"]:
            scope = snapshot["square_scope"]
            latest = self.cfg.get("square_ratio_history", {}).get(scope, {})
            saved = self._save_square_alert_state(scope, confirm_changes(latest, snapshot["square_ids"])) and saved
        self._refresh_square_alert()
        if not saved:
            self.alert_reason_button.setText("提醒确认保存失败 · 点击重试")
            self.alert_reason_button.setToolTip("确认未能保存，提醒仍保留。点击重试。")

    def _refresh_square_alert(self):
        state = self.cfg.get("square_ratio_history", {}).get(self._square_alert_scope(), {})
        pending = sum(not event["confirmed"] for event in state.get("events", []))
        self.relay_view.btn_sq_changes.setText(f"倍率变动 ({pending})" if pending else "倍率记录")
        self._refresh_border_alert()

    def open_square_changes(self):
        from decimal import Decimal
        scope = self._square_alert_scope()
        state = self.cfg.get("square_ratio_history", {}).get(scope, {})
        events = state.get("events", [])
        pending = {event["id"] for event in events if not event["confirmed"]}
        dialog = QDialog(self)
        dialog.setWindowTitle("Square 关注分组倍率记录")
        dialog.resize(580, 320)
        layout = QVBoxLayout(dialog)
        lines = []
        for event in reversed(events):
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(event["at"]))
            before, after = Decimal(event["before"]), Decimal(event["after"])
            change = f"{(after / before - 1) * 100:+.2f}%" if before else "由零上涨"
            label = "已确认" if event["confirmed"] else "待确认"
            lines.append(f"{stamp}  {event['name']}  {before:f}× → {after:f}×  {change}  {label}")
        details = QPlainTextEdit("\n".join(lines) or "暂无倍率变动", dialog)
        details.setReadOnly(True)
        layout.addWidget(details)
        confirm = QPushButton("确认已查看的变动", dialog)
        confirm.setEnabled(bool(pending))
        confirm.clicked.connect(dialog.accept)
        layout.addWidget(confirm)
        if dialog.exec_() == QDialog.Accepted:
            latest = self.cfg.get("square_ratio_history", {}).get(scope, {})
            if not self._save_square_alert_state(scope, confirm_changes(latest, pending)):
                QMessageBox.warning(self, "保存失败", self.cfg.last_error)
            self._refresh_square_alert()
        dialog.deleteLater()

    def on_aihub_data_received(self, data: Dict[str, Any]):
        """Render AIHub data."""
        if self._closing:
            return
        worker = self.sender()
        if isinstance(worker, AIHubFetchWorker) and (
                worker is not self._aihub_fetch_worker
                or worker.configuration_revision != self._aihub_configuration_revision
                or getattr(worker, "snapshot_scope", None) != self.aihub_client.snapshot_scope_id()):
            return
        reference_model = options(self.cfg)["reference_model"]
        if "reference_model" not in data or (data["reference_model"] or "") != reference_model:
            return
        # Apply current exclusions even if a worker started before the user's click.
        excluded = set(self.aihub_client.get_excluded_providers())
        featured = set(self.aihub_client.get_featured_providers())
        visible_data = dict(data)
        for key in ("all_providers", "monitored_providers", "top_groups"):
            if key in data:
                visible_data[key] = [{**row, "featured": row.get("code") in featured}
                                     for row in data[key] or []
                                     if key == "all_providers" or row.get("code") not in excluded]
        visible_data["candidate_pool"] = self.aihub_client.get_candidate_pool()
        visible_data["candidate_providers"] = [row for row in visible_data.get("monitored_providers", [])
                                               if visible_data["candidate_pool"] == "displayed" or row["featured"]]
        visible_data["excluded_codes"] = sorted(excluded)
        if not data.get("success"):
            previous = getattr(self.relay_view, "_aihub_data", None)
            if isinstance(previous, dict) and "reference_model" in previous:
                error = data.get("error") or "AIHub 获取失败"
                visible_data = {**previous, "success": False, "refreshing": False,
                                "stale": True, "error": error, "display_error": error,
                                "requested_reference_model": reference_model}
        self.relay_view.update_aihub_data(visible_data)
        displayed = getattr(self.relay_view, "_aihub_data", visible_data)
        if not isinstance(displayed, dict):
            displayed = visible_data
        if data.get("success") or displayed.get("stale"):
            self.aihub_snapshot_updated.emit(displayed)
        if not self.is_mini:
            self._schedule_content_resize()

    def on_aihub_history_filters_changed(self):
        """Apply a history-window exclusion immediately, then recompute monitored rows."""
        self.on_aihub_data_received(self.relay_view._aihub_data)
        self.relay_view.aihub_status_lbl.setText("正在更新")
        self.fetch_relay_async(force=True, square=False)

    def open_pelican_viewer(self, provider_item_or_images=None, code=""):
        """Open Pelican Test Image Viewer dialog with all historical images loaded dynamically online."""
        if hasattr(self, "_pelican_dlg") and self._pelican_dlg is not None:
            try:
                if self._pelican_dlg.isVisible():
                    self._pelican_dlg.raise_()
                    self._pelican_dlg.activateWindow()
                    return
            except Exception:
                self._pelican_dlg = None

        from ui.pelican_viewer import PelicanViewerDialog
        dlg = PelicanViewerDialog(provider_item_or_images, aihub_client=self.aihub_client, operator_code=code, parent=self)
        self._pelican_dlg = dlg
        try:
            dlg.exec_()
        finally:
            self._pelican_dlg = None
            dlg.deleteLater()
            self.raise_()
            self.activateWindow()

    def open_square_filter_dialog(self):
        """Open Square API interactive group and model filter selection dialog."""
        try:
            from ui.square_filter_dialog import SquareFilterDialog
            dlg = SquareFilterDialog(self.square_client, parent=self)
            dlg.filters_changed.connect(self._on_square_filters_changed)
            try:
                dlg.exec_()
            finally:
                dlg.deleteLater()
                self.raise_()
                self.activateWindow()
        except Exception as e:
            import traceback
            traceback.print_exc()

    def _on_square_filters_changed(self):
        scope = self._square_alert_scope()
        state = self.cfg.get("square_ratio_history", {}).get(scope, {})
        if state:
            filtered = track_ratio_changes(state, {}, self.square_client.get_selected_groups(), time.time())
            if filtered != state:
                self._save_square_alert_state(scope, filtered)
        displayed = dict(self.relay_view._square_data)
        selected = set(self.square_client.get_selected_groups())
        models = set(self.square_client.get_selected_models())
        displayed["monitored_rows"] = [row for row in displayed.get("monitored_rows", [])
                                       if row.get("group_name") in selected
                                       and (not models or row.get("focus_model") in models)]
        displayed["refreshing"] = True
        self.relay_view.update_square_data(displayed)
        self.fetch_relay_async(force=True, aihub=False)

    def open_aihub_filter_dialog(self):
        """Open AIHub interactive provider filter selection dialog with live stats."""
        try:
            from ui.square_filter_dialog import AIHubFilterDialog
            dlg = AIHubFilterDialog(self.aihub_client, parent=self)
            self.aihub_snapshot_updated.connect(dlg.refresh_provider_list)
            self.fetch_relay_async()
            dlg.filters_changed.connect(self.on_aihub_history_filters_changed)
            try:
                dlg.exec_()
            finally:
                dlg.deleteLater()
                self.raise_()
                self.activateWindow()
        except Exception as e:
            import traceback
            traceback.print_exc()

    def open_aihub_history_dialog(self, code: str = "", dimension: str = "dual"):
        """Open AIHub 24-hour probe and candy timeline visualization dialog."""
        try:
            from ui.history_timeline_dialog import AIHubHistoryDialog
            dlg = AIHubHistoryDialog(self.aihub_client, initial_code=code, initial_dimension=dimension,
                                     parent=self, automation=self.aihub_automation)
            self.aihub_snapshot_updated.connect(dlg.refresh_history)
            self.fetch_relay_async()
            dlg.filters_changed.connect(self.on_aihub_history_filters_changed)
            try:
                dlg.exec_()
            finally:
                dlg.deleteLater()
                self.raise_()
                self.activateWindow()
        except Exception as e:
            import traceback
            traceback.print_exc()

    def update_mini_quota_display(self):
        self._render_mini_quota(
            self._current_codex_data, "ChatGPT", self.mini_cdx_5h, self.mini_cdx_dot,
            self.mini_cdx_wk, self.mini_openai_icon, self.quota_tracker,
        )

    def update_mini_claude_display(self):
        self._render_mini_quota(
            self._current_claude_data, "Claude", self.mini_claude_5h, self.mini_claude_dot,
            self.mini_claude_wk, self.mini_claude_icon, self.claude_tracker,
        )

    def _render_mini_quota(self, data, provider, short_label, dot, weekly_label, icon, tracker):
        data = data or {}
        setting = "claude_quota_enabled" if provider == "Claude" else "codex_quota_enabled"
        enabled = self.cfg.get(setting, True) and not data.get("disabled", False)
        separator = self.mini_claude_sep if provider == "Claude" else self.mini_sep1
        separator.setVisible(enabled)
        icon.setVisible(enabled)
        short_label.setVisible(enabled)
        if not enabled:
            dot.hide()
            weekly_label.hide()
            self._resize_mini_to_contents()
            return
        fs = self.get_mini_font_size(10)
        if not data or not data.get("success"):
            limited = provider == "Claude" and "请求受限" in data.get("error", "")
            short_label.setText("已关" if data.get("disabled") else "限流" if limited else "--")
            color = "#94A3B8" if data.get("disabled") else "#EF4444"
            short_label.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: {color};")
            dot.hide()
            weekly_label.hide()
            error_tip = f"{provider} 状态: {data.get('error', '获取失败')}"
            if data.get("retry_at"):
                error_tip += "\n下次重试: " + datetime.fromtimestamp(data["retry_at"]).strftime("%H:%M:%S")
            short_label.setToolTip(error_tip)
            icon.setToolTip(error_tip)
            self._resize_mini_to_contents()
            return

        five_h = data.get("five_hour_window")
        weekly = data.get("weekly_window") or data.get("primary_window")
        
        fh_rem = five_h.get("remaining_percent", 100) if five_h else None
        wk_rem = weekly.get("remaining_percent", 100) if weekly else None
        
        if provider == "Claude":
            fh_rem = round(float(fh_rem)) if fh_rem is not None else None
            wk_rem = round(float(wk_rem)) if wk_rem is not None else None

        col_5h = get_health_color(fh_rem) if fh_rem is not None else "#10B981"
        col_wk = get_health_color(wk_rem) if wk_rem is not None else "#10B981"
        
        if five_h and weekly:
            short_label.setText(str(fh_rem))
            short_label.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: {col_5h};")
            short_label.show()
            dot.show()
            weekly_label.setText(str(wk_rem))
            weekly_label.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: {col_wk};")
            weekly_label.show()
        elif weekly:
            short_label.setText(str(wk_rem))
            short_label.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: {col_wk};")
            short_label.show()
            dot.hide()
            weekly_label.hide()
        elif five_h:
            short_label.setText(str(fh_rem))
            short_label.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: {col_5h};")
            short_label.show()
            dot.hide()
            weekly_label.hide()
        else:
            short_label.setText("OK")
            short_label.setStyleSheet(f"font-size: {fs}px; font-weight: 700; color: #10B981;")
            dot.hide()
            weekly_label.hide()

        if data.get("stale"):
            stale_label = weekly_label if weekly and five_h else short_label
            stale_label.setText(stale_label.text() + "*")

        tip_lines = [f"{provider} {data.get('plan_type','PLUS')}"]
        if data.get("stale"):
            tip_lines.append("* 暂用旧数据。" + data.get("error", "等待刷新"))
            if data.get("fetched_at"):
                tip_lines.append("最近读取: " + datetime.fromtimestamp(data["fetched_at"]).strftime("%m-%d %H:%M:%S"))
        if five_h:
            fh_tip = f"• 5H 剩余: {fh_rem}% (倒计时: {five_h.get('reset_countdown','')})"
            if tracker:
                fh_ana = tracker.get_analysis_for_current_cycle(five_h)
                if fh_ana.get("has_data") and fh_ana.get("exhaustion_text"):
                    fh_tip += f" [{fh_ana['exhaustion_text']}]"
            tip_lines.append(fh_tip)
        if weekly:
            wk_tip = f"• 周限额 剩余: {wk_rem}% (倒计时: {weekly.get('reset_countdown','')})"
            if tracker:
                wk_ana = tracker.get_analysis_for_current_cycle(weekly)
                if wk_ana.get("has_data") and wk_ana.get("exhaustion_text"):
                    wk_tip += f" [{wk_ana['exhaustion_text']}]"
            tip_lines.append(wk_tip)
        tooltip = "\n".join(tip_lines)
        short_label.setToolTip(tooltip)
        weekly_label.setToolTip(tooltip)
        icon.setToolTip(tooltip)

        self._resize_mini_to_contents()

    def on_server_cpu_updated(self, data: Dict[str, float]):
        """Update mini capsule with 3 server CPU utilization values (quad, e5, 8375c)."""
        self._current_server_cpu = data
        self._render_mini_server_cpu()
        self._resize_mini_to_contents()

    def _render_mini_server_cpu(self):
        """Render server CPU values in mini capsule (Row 1: 7, 8, 4; Row 2: quad, e5, 8375c)."""
        data = getattr(self, "_current_server_cpu", {})
        fs = self.get_mini_font_size(10)

        # 1. GPU Server CPUs in Row 1: 4号, 7号, 8号
        if hasattr(self, "mini_gpu_cpu_labels"):
            gpu_tip_parts = []
            gpu_srv_names = {"4": "4号 (2080Ti)", "7": "7号 (L40S)", "8": "8号 (A100)"}
            for sid in ["4", "7", "8"]:
                val = data.get(sid, -1.0)
                lbl = self.mini_gpu_cpu_labels.get(sid)
                if not lbl:
                    continue
                name = gpu_srv_names.get(sid, sid)
                if val < 0:
                    lbl.setText("--")
                    style = f"font-size: {fs}px; font-weight: 700; color: #64748B;"
                    if lbl.styleSheet() != style:
                        lbl.setStyleSheet(style)
                    gpu_tip_parts.append(f"{name}: 离线")
                else:
                    num_str = f"{int(round(val))}"
                    color = get_hex_for_cpu(val)
                    lbl.setText(num_str)
                    style = f"font-size: {fs}px; font-weight: 700; color: {color};"
                    if lbl.styleSheet() != style:
                        lbl.setStyleSheet(style)
                    gpu_tip_parts.append(f"{name}: {val:.1f}%")

            gpu_cpu_tt = "GPU服务器 CPU利用率 (4号 / 7号 / 8号)\n" + " | ".join(gpu_tip_parts)
            if hasattr(self, "mini_sep_gpu_cpu"):
                self.mini_sep_gpu_cpu.setToolTip(gpu_cpu_tt)
            for lbl in self.mini_gpu_cpu_labels.values():
                lbl.setToolTip(gpu_cpu_tt)

        # 2. CPU Server CPUs in Row 2: quad, e5, 8375c
        if hasattr(self, "mini_srv_labels"):
            cpu_tip_parts = []
            for sid in ["quad", "e5", "8375c"]:
                val = data.get(sid, -1.0)
                lbl = self.mini_srv_labels.get(sid)
                if not lbl:
                    continue
                if val < 0:
                    lbl.setText("--")
                    style = f"font-size: {fs}px; font-weight: 700; color: #64748B;"
                    if lbl.styleSheet() != style:
                        lbl.setStyleSheet(style)
                    cpu_tip_parts.append(f"{sid}: 离线")
                else:
                    num_str = f"{int(round(val))}"
                    color = get_hex_for_cpu(val)
                    lbl.setText(num_str)
                    style = f"font-size: {fs}px; font-weight: 700; color: {color};"
                    if lbl.styleSheet() != style:
                        lbl.setStyleSheet(style)
                    cpu_tip_parts.append(f"{sid}: {val:.1f}%")

            tooltip = "CPU服务器 CPU利用率 (quad / e5 / 8375c)\n" + " | ".join(cpu_tip_parts)
            if hasattr(self, "mini_cpu_icon"):
                self.mini_cpu_icon.setToolTip(tooltip)
            for lbl in self.mini_srv_labels.values():
                lbl.setToolTip(tooltip)

    def on_gpu_data_updated(self, data: Dict[str, Any]):
        """Render GPU mini stats and refresh expanded view."""
        self._current_gpu_data = data
        self._render_mini_gpu()

    def _render_mini_gpu(self):
        """Render GPU card stats in mini capsule."""
        data = getattr(self, "_current_gpu_data", {})
        fs = self.get_mini_font_size(10)
        if not data or not data.get("success"):
            for lbl in self.mini_gpu_labels:
                lbl.setText("--")
                style = f"font-size: {fs}px; font-weight: 700; color: #64748B;"
                if lbl.styleSheet() != style:
                    lbl.setStyleSheet(style)
                lbl.setToolTip("GPU: 离线")
            self.mini_nvidia_icon.setToolTip("GPU 服务器: 离线")
            return

        five_cards = data.get("five_cards", [])
        for i, lbl in enumerate(self.mini_gpu_labels):
            if i < len(five_cards):
                c = five_cards[i]
                val = c.get("val", 0)
                num_str = f"{int(round(val))}"
                lbl.setText(num_str)
                style = f"font-size: {fs}px; font-weight: 700; color: {c.get('color', '#64748B')};"
                if lbl.styleSheet() != style:
                    lbl.setStyleSheet(style)
                lbl.setToolTip(c.get("tooltip", ""))
            else:
                lbl.setText("--")
                style = f"font-size: {fs}px; font-weight: 700; color: #64748B;"
                if lbl.styleSheet() != style:
                    lbl.setStyleSheet(style)
                lbl.setToolTip("GPU: 无数据")

        tt = data.get("five_cards_tt", "GPU 显存占用 (7号 L40S x3 · 8号 A100 x2)")
        self.mini_nvidia_icon.setToolTip(tt)

    # -------------------------------------------------------------
    # Mouse Dragging & Click-to-Expand Interaction
    # -------------------------------------------------------------
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and not self.is_locked:
            self._is_dragging = False
            self._press_global_pos = event.globalPos()
            self._drag_pos = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if (event.buttons() & Qt.LeftButton) and not self.is_locked:
            delta = (event.globalPos() - self._press_global_pos).manhattanLength()
            if delta > 4:
                self._is_dragging = True
                if not self.is_mini:
                    self._expanded_dragged = True
                self.move(event.globalPos() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            # If clicked without dragging while in mini capsule mode -> Expand!
            if not self._is_dragging and self.is_mini:
                self.expand_to_full()
            elif self._is_dragging:
                self._is_dragging = False
                if self.cfg.get("auto_snap", True):
                    self.snap_to_screen_edge()
                pos = self.pos()
                if pos.x() > -1000 and pos.y() > -1000:
                    self.cfg.set("window_pos", [pos.x(), pos.y()])
                    if self.is_mini:
                        self._last_mini_pos = pos
                        self._last_mini_center = self.frameGeometry().center()
            event.accept()

    def snap_to_screen_edge(self):
        """Snap window to edge if within 25px threshold."""
        geo = self.frameGeometry()
        display = QApplication.screenAt(geo.center()) or window_screen(self)
        if display is None:
            return
        screen = display.availableGeometry()
        snap_threshold = 25
        
        new_x = geo.x()
        new_y = geo.y()
        
        if abs(geo.left() - screen.left()) < snap_threshold:
            new_x = screen.left() + 6
        elif abs(geo.right() - screen.right()) < snap_threshold:
            new_x = screen.right() - geo.width() - 6
            
        if abs(geo.top() - screen.top()) < snap_threshold:
            new_y = screen.top() + 6
        elif abs(geo.bottom() - screen.bottom()) < snap_threshold:
            new_y = screen.bottom() - geo.height() - 6
            
        self.move(new_x, new_y)

    # -------------------------------------------------------------
    # Context Menu & Settings
    # -------------------------------------------------------------
    def contextMenuEvent(self, event):
        """Show modern dark right-click menu."""
        menu = QMenu(self)
        menu.setStyleSheet(get_main_stylesheet(self.widget_scale, self.cfg.get("activity_colors")))
        
        act_mode = menu.addAction("💊 切换为迷你胶囊" if not self.is_mini else "📖 展开详细面板")
        act_mode.triggered.connect(self.toggle_mode)
        
        menu.addSeparator()
        
        # Size Scaling Submenu
        size_menu = menu.addMenu("📏 窗口缩放尺寸")
        for label, scale_v in SCALE_OPTIONS:
            act_s = size_menu.addAction(label)
            act_s.setCheckable(True)
            act_s.setChecked(abs(self.requested_scale - scale_v) < 0.05)
            act_s.triggered.connect(lambda checked, s=scale_v: self.set_scale(s))
        
        menu.addSeparator()
        
        is_top = self.cfg.get("always_on_top", True)
        act_top = menu.addAction("📌 窗口置顶" + (" (已开启)" if is_top else " (已关闭)"))
        act_top.setCheckable(True)
        act_top.setChecked(is_top)
        act_top.triggered.connect(self.toggle_stay_on_top)
        
        act_lock = menu.addAction("🔒 锁定窗口位置" + (" (已锁定)" if self.is_locked else ""))
        act_lock.setCheckable(True)
        act_lock.setChecked(self.is_locked)
        act_lock.triggered.connect(self.toggle_lock_position)
        
        menu.addSeparator()
        
        act_refresh = menu.addAction("🔄 立即刷新数据")
        act_refresh.triggered.connect(lambda: self.refresh_all_data(force=True))

        act_aihub = menu.addAction("AIHub 提醒与检测记录…")
        act_aihub.triggered.connect(self.open_iq_status)
        
        act_settings = menu.addAction("⚙️ 偏好设置...")
        act_settings.triggered.connect(self.open_settings)
        
        menu.addSeparator()
        
        act_hide = menu.addAction("🗕 隐藏到系统托盘")
        act_hide.triggered.connect(self.hide_to_tray)
        
        act_exit = menu.addAction("✕ 退出程序")
        act_exit.triggered.connect(self.close)
        
        menu.exec_(QCursor.pos())

    def toggle_stay_on_top(self):
        """Toggle stay on top flag dynamically."""
        curr = self.cfg.get("always_on_top", True)
        new_val = not curr
        self.cfg.set("always_on_top", new_val)
        
        pos = self.pos()
        self.init_window_flags()
        self.move(pos)
        self.ensure_topmost()

    def toggle_lock_position(self):
        """Toggle mouse drag locking."""
        self.is_locked = not self.is_locked
        self.cfg.set("lock_position", self.is_locked)

    def open_settings(self):
        """Open settings dialog."""
        dlg = SettingsDialog(self.cfg, self)
        dlg.settings_saved.connect(self.on_settings_applied)
        try:
            dlg.exec_()
        finally:
            dlg.deleteLater()
            self.raise_()
            self.activateWindow()

    def open_iq_status(self, *, show_group_details=False):
        dialog = AutomationStatusDialog(self.aihub_automation, self)
        try:
            if show_group_details:
                dialog.details_toggle.setChecked(True)
            dialog.exec_()
        finally:
            dialog.deleteLater()

    def open_aihub_quality_settings(self):
        dialog = AutomationSettingsDialog(self.aihub_automation.config, self)
        dialog.saved.connect(self.aihub_automation.reconfigure)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()

    def _apply_antigravity_quota_interval(self):
        interval = int(self.cfg.get("antigravity_interval_sec", 300))
        self.antigravity_quota_timer.setInterval(min(600, max(20, interval)) * 1000)

    def _refresh_antigravity_async(self):
        if self._closing or self._antigravity_worker is not None:
            return
        worker = AntigravityQuotaWorker(self)
        self._antigravity_worker = worker
        worker.quota_ready.connect(self._on_antigravity_quota_ready)
        worker.finished.connect(self._on_antigravity_worker_finished)
        worker.start()

    def _on_antigravity_quota_ready(self, result):
        if self._closing:
            return
        self._antigravity_quota_result = result
        five_hour = result.get("gemini_5h") if result.get("success") else None
        weekly = result.get("gemini_weekly") if result.get("success") else None
        values = [quota_value_markup((pool or {}).get("remaining_percent"))
                  for pool in (five_hour, weekly)]
        separator = '<span style="color:#6B7280; font-weight:400"> · </span>'
        self.mini_antigravity_quota.setText(separator.join(values))
        updated_at = result.get("updated_at")
        updated_text = time.strftime("%m-%d %H:%M", time.localtime(updated_at)) if updated_at else "未知"
        pool_names = [name for name, pool in (("Gemini 5小时", five_hour), ("Gemini 周", weekly))
                      if isinstance(pool, dict)]
        pool_description = " · ".join(pool_names) if pool_names else "暂无可用配额"
        tooltip = f"Antigravity Gemini 配额，{pool_description}<br>数据时间 {updated_text}"
        if not result.get("success"):
            tooltip += "<br>" + escape(result.get("error") or "暂无配额数据")
        if result.get("stale"):
            tooltip += "<br>本次读取失败，显示本地缓存：" + escape(result.get("error") or "")
        self.mini_antigravity_icon.setToolTip(tooltip)
        self.mini_antigravity_quota.setToolTip(tooltip)

        self._update_antigravity_view(self.antigravity_view, result)

    @staticmethod
    def _compact_quota(pool):
        if not isinstance(pool, dict) or pool.get("remaining_percent") is None:
            return "—"
        return format_quota_value(pool.get("remaining_percent"))

    @staticmethod
    def _update_antigravity_view(view, result):
        if not result.get("success"):
            view.set_unavailable(result.get("error") or "暂无配额数据")
            return
        view.update_pools(
            result.get("gemini_5h"),
            result.get("gemini_weekly"),
            claude_gpt_5h=result.get("claude_gpt_5h"),
            claude_gpt_weekly=result.get("claude_gpt_weekly"),
        )
        if result.get("stale"):
            view.status_label.setText(
                "显示最近一次成功读取的数据。本次刷新失败：" + str(result.get("error") or "未知错误")
            )
            view.status_label.show()

    def _on_antigravity_worker_finished(self):
        worker = self.sender()
        if worker is self._antigravity_worker:
            self._antigravity_worker = None
        if worker is not None:
            worker.deleteLater()

    def update_iq_status(self, status):
        group = str(status.get("main_group") or "")
        self._mini_main_group = "" if group in ("—", "待读取", "未选择") else group
        main_color, test_color = iq_role_colors(status)
        main_state, _ = iq_role_states(status)
        self._mini_group_color = main_color
        self._sync_mini_group()
        tooltip = (
            f"<b>AIHub 质量检测</b><br><b style='color:{main_color}'>"
            f"主 Key {escape(str(status.get('main_key_name', '未选择')))} · {escape(group or '待读取')}</b><br>"
            f"主分组质量 {RESULT_LABELS.get(main_state, RESULT_LABELS['unknown'])[0]}<br>"
            f"<b style='color:{test_color}'>测试 Key {escape(str(status.get('test_key_name', '未选择')))} · "
            f"{escape(str(status.get('test_group') or status.get('current_group') or '待读取'))}</b><br>"
            f"{escape(status.get('message') or '')}"
        )
        if hasattr(self, "aihub_automation"):
            self._refresh_border_alert()
            events = pending_alerts(self.aihub_automation.alert_state())
            if events:
                tooltip += f"<br>待确认 AIHub 提醒 {len(events)} 条，点击查看并确认"
        if status.get("main_message"):
            tooltip += "<br>" + escape(status["main_message"])
        if status.get("last_test"):
            test = status["last_test"]
            tooltip += "<br>" + time.strftime("%m-%d %H:%M:%S", time.localtime(test["started"]))
            tooltip += "<br>" + escape(test.get("detail") or "")
        if status.get("next_test"):
            tooltip += "<br>下次检测 " + time.strftime("%H:%M", time.localtime(status["next_test"]))
        self._mini_group_tooltip = tooltip + "<br>点击查看 AIHub 质量检测详情"
        group_label = getattr(self, "mini_group_label", None)
        if group_label is not None:
            group_label.setToolTip(self._mini_group_tooltip)
        self.relay_view.update_automation_status(status)
        self.relay_view.automation_history_button.setToolTip(tooltip + "<br>点击打开 IQ 历史")

    def on_settings_applied(self):
        """Reload timers and styles after settings saved."""
        self.relay_view.set_metric_color_ranges(self.cfg.get("aihub_metric_color_ranges"))
        self._apply_main_stylesheet()
        self._refresh_square_alert()
        new_scale = float(self.cfg.get("scale", 1.0))
        if abs(new_scale - self.requested_scale) > 0.001:
            self.set_scale(new_scale)

        self.apply_theme_and_opacity()
        
        bt_sec = max(3, int(self.cfg.get("bt_interval_sec", 10)))
        self.bt_timer.setInterval(bt_sec * 1000)
        
        cdx_sec = max(20, int(self.cfg.get("codex_interval_sec", 60)))
        self.codex_timer.setInterval(cdx_sec * 1000)
        self._apply_antigravity_quota_interval()

        for provider, timer in (("codex", self.codex_timer), ("claude", self.claude_timer)):
            if self.cfg.get(provider + "_quota_enabled", True):
                timer.start()
            else:
                timer.stop()
        
        self.codex_client = CodexUsageClient(self.cfg.get("auth_file_path"))
        self.aihub_automation.reconfigure_if_changed()
        self.refresh_all_data(force=True)

    def closeEvent(self, event):
        self._exit_requested = True
        self.shutdown()
        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None:
            QTimer.singleShot(0, app.quit)

    def shutdown(self):
        """Clean shutdown of background threads on close."""
        if self._closing:
            return
        self._closing = True
        immediate = getattr(self, "_exit_requested", False)
        retention = getattr(self, "history_retention", None)
        if retention is not None:
            retention.stop(timeout=0 if immediate else 3.5)
        self.aihub_automation.stop()
        for timer_name in (
            "bt_timer", "codex_timer", "claude_timer", "activity_timer", "relay_timer",
            "antigravity_quota_timer", "focus_check_timer", "watchdog_timer", "_display_update_timer",
            "_codex_retry_timer", "square_flash_timer",
        ):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                timer.stop()

        self._watch_screen(None)
        self._watch_display_window(None, None)
        if getattr(self, "_screen_connected", False):
            app = QApplication.instance()
            app.screenAdded.disconnect(self._schedule_display_update)
            app.screenRemoved.disconnect(self._schedule_display_update)
            app.primaryScreenChanged.disconnect(self._schedule_display_update)
            self._screen_connected = False

        workers = [
            (attr_name, getattr(self, attr_name, None))
            for attr_name in ("_bt_worker", "_codex_worker", "_claude_worker", "_relay_worker",
                              "_aihub_fetch_worker", "_activity_worker", "_antigravity_worker")
        ]
        workers = [(attr_name, worker) for attr_name, worker in workers if worker is not None]

        for _, worker in workers:
            try:
                if worker.isRunning():
                    worker.requestInterruption()
            except RuntimeError:
                pass

        deadline = time.monotonic() + (0 if immediate else 8.0)
        for attr_name, worker in workers:
            try:
                if worker.isRunning():
                    remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                    if remaining_ms:
                        worker.wait(remaining_ms)
                if not worker.isRunning():
                    worker.deleteLater()
                    setattr(self, attr_name, None)
            except RuntimeError:
                setattr(self, attr_name, None)

        app_inst = QApplication.instance()
        if app_inst and getattr(self, "_tooltip_filter", None) is not None:
            app_inst.removeEventFilter(self._tooltip_filter)

        if hasattr(self, "server_monitor") and self.server_monitor:
            try:
                self.server_monitor.stop(timeout=0 if immediate else 5.0)
            except Exception:
                pass
        if hasattr(self, "gpu_monitor") and self.gpu_monitor:
            try:
                self.gpu_monitor.stop(timeout=0 if immediate else 5.0)
            except Exception:
                pass
