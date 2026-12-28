"""
Settings & Preferences Dialog.
Allows customizing refresh rates, opacity, autostart, UI scale, and auth file path.
"""

import os
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QSpinBox, QSlider,
    QCheckBox, QLineEdit, QPushButton, QFileDialog, QMessageBox, QGroupBox, QComboBox,
    QColorDialog, QScrollArea, QWidget, QGridLayout, QDoubleSpinBox
)
from PyQt5.QtGui import QColor
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from core.config_manager import ConfigManager, SCALE_OPTIONS
from core.codex_client import CodexUsageClient
from core.activity_colors import ACTIVITY_LABELS, activity_colors
from core.square_alerts import FLASH_INTERVAL_MS, alert_colors
from core.metric_colors import METRIC_LABELS, METRIC_LIMITS, metric_color_ranges
from core.aihub_automation import options
from ui.aihub_model_selector import ReferenceModelCombo


DEFAULT_HARNESS_COLORS = {"multiple": "#EF4444", "antigravity": "#E6FF00"}
HARNESS_COLOR_LABELS = {"multiple": "两个或更多 harness 同时运行", "antigravity": "仅 Antigravity 运行"}


class SettingsDialog(QDialog):
    """Settings Configuration Dialog."""
    
    settings_saved = pyqtSignal()
    
    def __init__(self, config_manager: ConfigManager, parent=None):
        super().__init__(parent)
        self.cfg = config_manager
        self.auth_task = None
        self.finished.connect(self._hide_auth_progress)
        self.setWindowTitle("桌面悬浮插件 - 偏好设置")
        self.resize(390, 680)
        self.setMinimumSize(350, 360)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setStyleSheet("""
            QDialog {
                background-color: #111827;
                color: #F3F4F6;
            }
            QScrollArea, QWidget#PreferencesBody {
                background-color: #111827;
                border: none;
            }
            QGroupBox {
                border: 1px solid #374151;
                border-radius: 8px;
                margin-top: 10px;
                font-weight: bold;
                color: #9CA3AF;
                padding-top: 10px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
            }
            QLabel {
                color: #E5E7EB;
                font-size: 11px;
            }
            QSpinBox, QDoubleSpinBox, QLineEdit, QComboBox {
                background-color: #1F2937;
                border: 1px solid #374151;
                border-radius: 4px;
                color: #F9FAFB;
                padding: 3px 6px;
                font-size: 11px;
            }
            QCheckBox {
                color: #E5E7EB;
                font-size: 11px;
                spacing: 6px;
            }
            QPushButton {
                background-color: #374151;
                color: #FFFFFF;
                border: none;
                border-radius: 5px;
                padding: 5px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #4B5563;
            }
            QPushButton#SaveBtn {
                background-color: #3B82F6;
            }
            QPushButton#SaveBtn:hover {
                background-color: #2563EB;
            }
        """)
        
        self.init_ui()
        self.load_values()

    def init_ui(self):
        outer = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        body = QWidget()
        body.setObjectName("PreferencesBody")
        layout = QVBoxLayout(body)
        scroll.setWidget(body)
        outer.addWidget(scroll)
        layout.setSpacing(10)
        layout.setContentsMargins(14, 10, 14, 14)
        
        # 1. Basic & Appearance
        grp_app = QGroupBox("外观与紧凑度", self)
        lay_app = QVBoxLayout(grp_app)
        lay_app.setSpacing(6)
        
        # Scale
        scale_lay = QHBoxLayout()
        scale_lbl = QLabel("界面尺寸缩放:", grp_app)
        self.combo_scale = QComboBox(grp_app)
        for label, scale in SCALE_OPTIONS:
            self.combo_scale.addItem(label, scale)
        scale_lay.addWidget(scale_lbl)
        scale_lay.addStretch()
        scale_lay.addWidget(self.combo_scale)
        lay_app.addLayout(scale_lay)
        
        # Opacity slider
        op_layout = QHBoxLayout()
        op_lbl = QLabel("窗口不透明度:", grp_app)
        self.op_val_lbl = QLabel("95%", grp_app)
        self.op_val_lbl.setStyleSheet("color: #60A5FA; font-weight: bold;")
        self.slider_opacity = QSlider(Qt.Horizontal, grp_app)
        self.slider_opacity.setRange(40, 100)
        self.slider_opacity.setValue(95)
        self.slider_opacity.valueChanged.connect(lambda v: self.op_val_lbl.setText(f"{v}%"))
        
        op_layout.addWidget(op_lbl)
        op_layout.addWidget(self.slider_opacity)
        op_layout.addWidget(self.op_val_lbl)
        lay_app.addLayout(op_layout)
        
        # Checkboxes
        self.chk_top = QCheckBox("总是窗口置顶 (Always on Top)", grp_app)
        self.chk_snap = QCheckBox("屏幕边缘自动吸附", grp_app)
        self.chk_only_conn = QCheckBox("只显示当前已连接设备 (推荐)", grp_app)
        self.chk_autostart = QCheckBox("开机自动启动", grp_app)
        lay_app.addWidget(self.chk_top)
        lay_app.addWidget(self.chk_snap)
        lay_app.addWidget(self.chk_only_conn)
        lay_app.addWidget(self.chk_autostart)
        
        layout.addWidget(grp_app)

        colors = QGroupBox("运行状态边框颜色", self)
        color_layout = QGridLayout(colors)
        self.selected_colors = activity_colors(self.cfg.get("activity_colors"))
        self.color_buttons = {}
        for index, (state, label) in enumerate(ACTIVITY_LABELS.items()):
            button = QPushButton()
            button.clicked.connect(lambda checked=False, key=state: self.choose_color(key))
            self.color_buttons[state] = button
            color_layout.addWidget(QLabel(label), index // 2, (index % 2) * 2)
            color_layout.addWidget(button, index // 2, (index % 2) * 2 + 1)
        reset_colors = QPushButton("恢复默认颜色")
        reset_colors.clicked.connect(self.reset_colors)
        color_layout.addWidget(reset_colors, 2, 0, 1, 4)
        self.refresh_color_buttons()
        layout.addWidget(colors)

        harness_colors = QGroupBox("Harness 运行边框颜色", self)
        harness_layout = QGridLayout(harness_colors)
        saved_harness_colors = self.cfg.get("harness_colors")
        saved_harness_colors = saved_harness_colors if isinstance(saved_harness_colors, dict) else {}
        self.selected_harness_colors = dict(DEFAULT_HARNESS_COLORS)
        for state, default in DEFAULT_HARNESS_COLORS.items():
            value = saved_harness_colors.get(state)
            if isinstance(value, str) and QColor(value).isValid():
                self.selected_harness_colors[state] = QColor(value).name().upper()
        self.harness_color_buttons = {}
        for row, (state, label) in enumerate(HARNESS_COLOR_LABELS.items()):
            button = QPushButton()
            button.clicked.connect(lambda checked=False, key=state: self.choose_harness_color(key))
            self.harness_color_buttons[state] = button
            harness_layout.addWidget(QLabel(label), row, 0)
            harness_layout.addWidget(button, row, 1)
        reset_harness_colors = QPushButton("恢复默认 Harness 颜色")
        reset_harness_colors.clicked.connect(self.reset_harness_colors)
        harness_layout.addWidget(reset_harness_colors, len(HARNESS_COLOR_LABELS), 0, 1, 2)
        self.refresh_harness_color_buttons()
        layout.addWidget(harness_colors)

        reference = QGroupBox("AIHub 实测指标", self)
        reference_layout = QVBoxLayout(reference)
        reference_layout.addWidget(QLabel("指标参考模型", reference))
        self.reference_model = ReferenceModelCombo(self.cfg, self)
        reference_layout.addWidget(self.reference_model)
        reference_note = QLabel("倍率、缓存率、成功率、TTFT 及 TPS", reference)
        reference_note.setWordWrap(True)
        reference_note.setStyleSheet("color: #94A3B8;")
        reference_layout.addWidget(reference_note)
        layout.addWidget(reference)

        metrics = QGroupBox("AIHub 指标颜色范围", self)
        metric_layout = QGridLayout(metrics)
        metric_layout.setHorizontalSpacing(6)
        metric_layout.addWidget(QLabel("指标", metrics), 0, 0)
        for column, (title, color) in enumerate((("红色界限", "#EF4444"), ("绿色界限", "#10B981")), 1):
            label = QLabel(title, metrics)
            label.setStyleSheet(f"color: {color}; font-weight: bold;")
            metric_layout.addWidget(label, 0, column)
        self.metric_range_inputs = {}
        ranges = metric_color_ranges(self.cfg.get("aihub_metric_color_ranges"))
        for row, (key, title) in enumerate(METRIC_LABELS.items(), 1):
            metric_layout.addWidget(QLabel(title, metrics), row, 0)
            endpoints = {}
            for column, (endpoint, color) in enumerate((("red", "#EF4444"), ("green", "#10B981")), 1):
                spin = QDoubleSpinBox(metrics)
                spin.setDecimals(3 if key in ("multiplier", "price") else 1)
                spin.setRange(0, METRIC_LIMITS[key])
                spin.setSingleStep(0.001 if key == "price" else 0.01 if key == "multiplier" else 1)
                spin.setSuffix(" 秒" if key == "average" else "%" if key in ("cache", "success") else "")
                spin.setValue(ranges[key][endpoint])
                spin.setAccessibleName(f"{title}{'红色' if endpoint == 'red' else '绿色'}界限")
                spin.setStyleSheet(f"color: {color};")
                endpoints[endpoint] = spin
                metric_layout.addWidget(spin, row, column)
            self.metric_range_inputs[key] = endpoints
        hint = QLabel("倍率、真实价格、TTFT 越低越绿，其余越高越绿。两端之间渐变。保存后立即生效。", metrics)
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #94A3B8;")
        metric_layout.addWidget(hint, len(METRIC_LABELS) + 1, 0, 1, 3)
        reset_metrics = QPushButton("恢复默认范围", metrics)
        reset_metrics.clicked.connect(self.reset_metric_ranges)
        metric_layout.addWidget(reset_metrics, len(METRIC_LABELS) + 2, 0, 1, 3)
        layout.addWidget(metrics)

        square = QGroupBox("Square 倍率提醒", self)
        square_layout = QVBoxLayout(square)
        square_layout.addWidget(QLabel("公开行情 · 无需登录", square))
        self.square_alert_enabled = QCheckBox("已关注分组的倍率变化时闪烁外边框", square)
        self.square_alert_enabled.setChecked(self.cfg.get("square_alert_enabled", True))
        square_layout.addWidget(self.square_alert_enabled)
        self.square_colors = list(alert_colors(self.cfg.get("square_alert_colors")))
        self.square_color_buttons = []
        square_colors_row = QHBoxLayout()
        for index, name in enumerate(("颜色一", "颜色二")):
            button = QPushButton(square)
            button.setAccessibleName(name)
            button.clicked.connect(lambda checked=False, i=index: self.choose_square_color(i))
            self.square_color_buttons.append(button)
            square_colors_row.addWidget(QLabel(name, square))
            square_colors_row.addWidget(button)
        reset_square = QPushButton("恢复默认", square)
        reset_square.clicked.connect(self.reset_square_colors)
        square_colors_row.addWidget(reset_square)
        square_layout.addLayout(square_colors_row)
        self.square_preview = QPushButton("预览闪烁", square)
        self.square_preview.setCheckable(True)
        self.square_preview.toggled.connect(self.toggle_square_preview)
        self.square_preview_timer = QTimer(self)
        self.square_preview_timer.setInterval(FLASH_INTERVAL_MS)
        self.square_preview_timer.timeout.connect(self.advance_square_preview)
        self.finished.connect(self.square_preview_timer.stop)
        self.square_preview_phase = 0
        square_layout.addWidget(self.square_preview)
        self.refresh_square_colors()
        layout.addWidget(square)
        
        # 2. Refresh Intervals
        grp_int = QGroupBox("刷新频率", self)
        lay_int = QVBoxLayout(grp_int)
        lay_int.setSpacing(6)

        quota_switches = QHBoxLayout()
        self.chk_claude_quota = QCheckBox("Claude 额度检测", grp_int)
        self.chk_codex_quota = QCheckBox("GPT 额度检测", grp_int)
        quota_switches.addWidget(self.chk_claude_quota)
        quota_switches.addWidget(self.chk_codex_quota)
        lay_int.addLayout(quota_switches)
        
        bt_int_lay = QHBoxLayout()
        bt_int_lbl = QLabel("蓝牙检测间隔 (秒):", grp_int)
        self.spin_bt_interval = QSpinBox(grp_int)
        self.spin_bt_interval.setRange(3, 60)
        self.spin_bt_interval.setValue(10)
        bt_int_lay.addWidget(bt_int_lbl)
        bt_int_lay.addStretch()
        bt_int_lay.addWidget(self.spin_bt_interval)
        lay_int.addLayout(bt_int_lay)
        
        cdx_int_lay = QHBoxLayout()
        cdx_int_lbl = QLabel("ChatGPT 额度查询间隔 (秒):", grp_int)
        self.spin_cdx_interval = QSpinBox(grp_int)
        self.spin_cdx_interval.setRange(20, 600)
        self.spin_cdx_interval.setValue(60)
        cdx_int_lay.addWidget(cdx_int_lbl)
        cdx_int_lay.addStretch()
        cdx_int_lay.addWidget(self.spin_cdx_interval)
        lay_int.addLayout(cdx_int_lay)

        ag_int_lay = QHBoxLayout()
        ag_int_lay.addWidget(QLabel("Antigravity 额度查询间隔 (秒):", grp_int))
        ag_int_lay.addStretch()
        self.spin_antigravity_interval = QSpinBox(grp_int)
        self.spin_antigravity_interval.setRange(20, 600)
        ag_int_lay.addWidget(self.spin_antigravity_interval)
        lay_int.addLayout(ag_int_lay)
        
        layout.addWidget(grp_int)
        
        # 3. Auth Path & Test
        grp_auth = QGroupBox("ChatGPT 凭证配置", self)
        lay_auth = QVBoxLayout(grp_auth)
        lay_auth.setSpacing(6)
        
        path_lay = QHBoxLayout()
        self.edit_auth_path = QLineEdit(grp_auth)
        self.edit_auth_path.setPlaceholderText("~/.codex/auth.json")
        btn_browse = QPushButton("浏览...", grp_auth)
        btn_browse.clicked.connect(self.browse_auth_file)
        path_lay.addWidget(self.edit_auth_path)
        path_lay.addWidget(btn_browse)
        lay_auth.addLayout(path_lay)
        
        self.btn_test_auth = QPushButton("🔍 测试凭据与消耗曲线", grp_auth)
        self.btn_test_auth.clicked.connect(self.test_auth)
        lay_auth.addWidget(self.btn_test_auth)
        
        layout.addWidget(grp_auth)
        btn_aihub = QPushButton("AIHub 账号、API 密钥与自动切组…", self)
        btn_aihub.clicked.connect(self.open_aihub_settings)
        layout.addWidget(btn_aihub)
        btn_storage = QPushButton("历史记录与空间管理…", self)
        btn_storage.clicked.connect(self.open_history_storage)
        layout.addWidget(btn_storage)
        btn_diagnostics = QPushButton("运行诊断与报告导出…", self)
        btn_diagnostics.clicked.connect(self.open_diagnostics)
        layout.addWidget(btn_diagnostics)
        btn_identity = QPushButton("服务器身份与指纹…", self)
        btn_identity.clicked.connect(self.open_server_identities)
        layout.addWidget(btn_identity)
        layout.addStretch()
        
        # Bottom Buttons
        btn_box = QHBoxLayout()
        btn_cancel = QPushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("保存设置", self)
        btn_save.setObjectName("SaveBtn")
        btn_save.clicked.connect(self.save_values)
        
        btn_box.addStretch()
        btn_box.addWidget(btn_cancel)
        btn_box.addWidget(btn_save)
        outer.addLayout(btn_box)

    def reset_metric_ranges(self):
        for key, endpoints in metric_color_ranges().items():
            for endpoint, value in endpoints.items():
                self.metric_range_inputs[key][endpoint].setValue(value)

    def refresh_color_buttons(self):
        for state, button in self.color_buttons.items():
            value = self.selected_colors[state]
            foreground = "#111827" if QColor(value).lightness() > 140 else "#FFFFFF"
            button.setText(value)
            button.setStyleSheet(f"background: {value}; color: {foreground}; padding: 5px;")

    def choose_color(self, state):
        color = QColorDialog.getColor(QColor(self.selected_colors[state]), self,
                                      ACTIVITY_LABELS[state], QColorDialog.DontUseNativeDialog)
        if color.isValid():
            self.selected_colors[state] = color.name().upper()
            self.refresh_color_buttons()

    def reset_colors(self):
        self.selected_colors = activity_colors()
        self.refresh_color_buttons()

    def refresh_harness_color_buttons(self):
        for state, button in self.harness_color_buttons.items():
            value = self.selected_harness_colors[state]
            foreground = "#111827" if QColor(value).lightness() > 140 else "#FFFFFF"
            button.setText(value)
            button.setStyleSheet(f"background: {value}; color: {foreground}; padding: 5px;")

    def choose_harness_color(self, state):
        color = QColorDialog.getColor(QColor(self.selected_harness_colors[state]), self,
                                      HARNESS_COLOR_LABELS[state], QColorDialog.DontUseNativeDialog)
        if color.isValid():
            self.selected_harness_colors[state] = color.name().upper()
            self.refresh_harness_color_buttons()

    def reset_harness_colors(self):
        self.selected_harness_colors = dict(DEFAULT_HARNESS_COLORS)
        self.refresh_harness_color_buttons()

    def choose_square_color(self, index):
        color = QColorDialog.getColor(QColor(self.square_colors[index]), self,
                                      "Square 提醒颜色", QColorDialog.DontUseNativeDialog)
        if color.isValid():
            self.square_colors[index] = color.name().upper()
            self.refresh_square_colors()

    def reset_square_colors(self):
        self.square_colors = list(alert_colors())
        self.refresh_square_colors()

    def refresh_square_colors(self):
        for button, value in zip(self.square_color_buttons, self.square_colors):
            foreground = "#111827" if QColor(value).lightness() > 140 else "#FFFFFF"
            button.setText(value)
            button.setStyleSheet(f"background: {value}; color: {foreground}; padding: 5px;")
        color = self.square_colors[self.square_preview_phase]
        self.square_preview.setStyleSheet(f"border: 3px solid {color};" if self.square_preview.isChecked() else "")

    def toggle_square_preview(self, active):
        self.square_preview_phase = 0
        if active:
            self.square_preview_timer.start()
        else:
            self.square_preview_timer.stop()
        self.square_preview.setText("停止预览" if active else "预览闪烁")
        self.refresh_square_colors()

    def advance_square_preview(self):
        self.square_preview_phase = 1 - self.square_preview_phase
        self.refresh_square_colors()

    def load_values(self):
        self.slider_opacity.setValue(int(self.cfg.get("opacity", 0.95) * 100))
        self.chk_top.setChecked(self.cfg.get("always_on_top", True))
        self.chk_snap.setChecked(self.cfg.get("auto_snap", True))
        self.chk_only_conn.setChecked(self.cfg.get("only_connected", True))
        self.chk_autostart.setChecked(self.cfg.check_autostart_active())
        self.chk_claude_quota.setChecked(self.cfg.get("claude_quota_enabled", True))
        self.chk_codex_quota.setChecked(self.cfg.get("codex_quota_enabled", True))
        self.spin_bt_interval.setValue(self.cfg.get("bt_interval_sec", 10))
        self.spin_cdx_interval.setValue(self.cfg.get("codex_interval_sec", 60))
        self.spin_antigravity_interval.setValue(self.cfg.get("antigravity_interval_sec", 300))
        self.edit_auth_path.setText(self.cfg.get("auth_file_path", "~/.codex/auth.json"))
        
        # Scale
        current_scale = float(self.cfg.get("scale", 1.0))
        best_idx = 0
        min_diff = 999.0
        for i in range(self.combo_scale.count()):
            val = float(self.combo_scale.itemData(i))
            diff = abs(val - current_scale)
            if diff < min_diff:
                min_diff = diff
                best_idx = i
        self.combo_scale.setCurrentIndex(best_idx)

    def browse_auth_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 auth.json 凭证文件", os.path.expanduser("~/.codex"), "JSON Files (*.json)")
        if path:
            self.edit_auth_path.setText(path)

    def open_aihub_settings(self):
        from ui.aihub_automation import AutomationSettingsDialog
        dialog = AutomationSettingsDialog(self.cfg, self)
        dialog.saved.connect(self.settings_saved.emit)
        dialog.exec_()
        if dialog.result() == QDialog.Accepted:
            self.reference_model.load_models()
            self.reference_model.set_model(options(self.cfg).get("reference_model", ""))
        dialog.deleteLater()


    def open_history_storage(self):
        from ui.history_storage import HistoryStorageDialog
        storage = self.history_storage()
        dialog = HistoryStorageDialog(
            storage.sources["metrics"][0], storage.sources["gpu"][0],
            storage.sources["iq"][0], self, config=self.cfg)
        retention = getattr(self.parent(), "history_retention", None)
        if retention is not None:
            dialog.policy_saved.connect(retention.reconfigure)
        dialog.exec_()
        dialog.deleteLater()

    def history_storage(self):
        from core.history_storage import HistoryStorage
        retention = getattr(self.parent(), "history_retention", None)
        if retention is not None:
            return retention.storage
        project_dir = os.path.dirname(self.cfg.config_path)
        parent = self.parent()
        client = getattr(parent, "aihub_client", None)
        monitor = getattr(parent, "gpu_monitor", None)
        metrics_path = (client.metrics_history_db if client else
                        os.path.join(project_dir, "data", "aihub_history.sqlite3"))
        gpu_path = (monitor.db_path if monitor else self.cfg.get("gpu_db_path") or
                    os.path.join(project_dir, "data", "gpu_history.db"))
        return HistoryStorage(
            metrics_path, os.path.expanduser(gpu_path),
            os.path.join(project_dir, "data", "aihub_automation.sqlite3"))

    def open_server_identities(self):
        from ui.ssh_identity_dialog import SSHIdentityDialog
        dialog = SSHIdentityDialog(self)
        dialog.exec_()
        dialog.deleteLater()

    def open_diagnostics(self):
        from ui.diagnostics_dialog import DiagnosticsDialog
        dialog = DiagnosticsDialog(self.history_storage(), self)
        dialog.exec_()
        dialog.deleteLater()

    def test_auth(self):
        if self.auth_task is not None:
            return
        from ui.aihub_automation import BackgroundTask
        path = self.edit_auth_path.text().strip()
        self._auth_result_visible = True
        self.btn_test_auth.setEnabled(False)
        self.btn_test_auth.setText("正在测试凭据…")

        def fetch():
            client = CodexUsageClient(path)
            try:
                return client.fetch_usage(force=True)
            finally:
                client.session.close()

        self.auth_task = BackgroundTask(fetch, self)
        self.auth_task.completed.connect(self._auth_test_completed)
        self.auth_task.start()

    def _hide_auth_progress(self, result):
        self._auth_result_visible = False

    def _auth_test_completed(self, res, error):
        task, self.auth_task = self.auth_task, None
        if task is not None:
            task.deleteLater()
        self.btn_test_auth.setEnabled(True)
        self.btn_test_auth.setText("🔍 测试凭据与消耗曲线")
        if not self._auth_result_visible:
            return
        res = res or {"success": False, "error": error or "未收到有效结果"}
        if res.get("success"):
            plan = res.get("plan_type", "")
            pw = res.get("primary_window", {}) or {}
            remain = pw.get("remaining_percent", 0)
            countdown = pw.get("reset_countdown", "")
            QMessageBox.information(
                self, "凭证测试成功",
                f"✅ 连接成功！\n"
                f"会员级别: {plan}\n"
                f"当前剩余用量: {remain}%\n"
                f"重置倒计时: {countdown}\n"
                f"账户: {res.get('email', '')}"
            )
        else:
            QMessageBox.warning(self, "凭证测试失败", f"❌ 无法连接: {res.get('error', '未知错误')}")

    def save_values(self):
        ranges = {
            key: {endpoint: spin.value() for endpoint, spin in inputs.items()}
            for key, inputs in self.metric_range_inputs.items()
        }
        for key, values in ranges.items():
            red, green = values["red"], values["green"]
            if not (green < red if key in ("multiplier", "price", "average") else red < green):
                order = "绿色界限必须小于红色界限" if key in ("multiplier", "price", "average") else "红色界限必须小于绿色界限"
                QMessageBox.warning(self, "颜色范围无效", f"{METRIC_LABELS[key]}的{order}。")
                self.metric_range_inputs[key]["red"].setFocus()
                return
        previous = self.cfg.config.copy()
        settings = {**(self.cfg.get("aihub_automation") or {}),
                    "reference_model": self.reference_model.selected_model(),
                    "reference_model_explicit": True}
        self.cfg.set("aihub_automation", settings, auto_save=False)
        self.cfg.set("aihub_metric_color_ranges", ranges, auto_save=False)
        self.cfg.set("activity_colors", dict(self.selected_colors), auto_save=False)
        self.cfg.set("harness_colors", dict(self.selected_harness_colors), auto_save=False)
        self.cfg.set("square_alert_enabled", self.square_alert_enabled.isChecked(), auto_save=False)
        self.cfg.set("square_alert_colors", list(self.square_colors), auto_save=False)
        self.cfg.set("claude_quota_enabled", self.chk_claude_quota.isChecked(), auto_save=False)
        self.cfg.set("codex_quota_enabled", self.chk_codex_quota.isChecked(), auto_save=False)
        self.cfg.set("opacity", self.slider_opacity.value() / 100.0, auto_save=False)
        self.cfg.set("scale", self.combo_scale.currentData(), auto_save=False)
        self.cfg.set("always_on_top", self.chk_top.isChecked(), auto_save=False)
        self.cfg.set("auto_snap", self.chk_snap.isChecked(), auto_save=False)
        self.cfg.set("only_connected", self.chk_only_conn.isChecked(), auto_save=False)
        self.cfg.set("bt_interval_sec", self.spin_bt_interval.value(), auto_save=False)
        self.cfg.set("codex_interval_sec", self.spin_cdx_interval.value(), auto_save=False)
        self.cfg.set("antigravity_interval_sec", self.spin_antigravity_interval.value(), auto_save=False)
        self.cfg.set("auth_file_path", self.edit_auth_path.text().strip(), auto_save=False)
        
        main_py_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "main.py")
        if self.chk_autostart.isChecked() == self.cfg.check_autostart_active():
            saved = self.cfg.save_config()
        else:
            saved = self.cfg.set_autostart(self.chk_autostart.isChecked(), main_py_path)
        if not saved:
            self.cfg.config = previous
            QMessageBox.warning(self, "保存失败", self.cfg.last_error or "设置未保存，请重试。")
            return
        self.settings_saved.emit()
        self.accept()
