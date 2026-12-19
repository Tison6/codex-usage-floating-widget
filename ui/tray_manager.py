"""
System Tray Icon and Context Menu Manager.
"""

import logging
from pathlib import Path

from PyQt5.QtWidgets import QSystemTrayIcon, QMenu, QActionGroup, QApplication, QMessageBox
from PyQt5.QtGui import QIcon, QPixmap, QPainter, QColor, QFont, QDesktopServices
from PyQt5.QtCore import Qt, QTimer, QUrl

from core.diagnostics import APPLICATION_LOG_NAME, LOG_LEVELS, set_application_log_level


def create_tray_icon_pixmap() -> QPixmap:
    """Generate a crisp programmatic icon for the system tray."""
    size = 32
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    
    # Background circle
    painter.setBrush(QColor(59, 130, 246))
    painter.setPen(Qt.NoPen)
    painter.drawRoundedRect(2, 2, 28, 28, 6, 6)
    
    # Inner symbol (⚡)
    painter.setPen(QColor(255, 255, 255))
    font = QFont("Segoe UI Emoji", 14, QFont.Bold)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignCenter, "⚡")
    
    painter.end()
    return pixmap


class TrayManager:
    """Manages Windows System Tray icon and interactions."""
    
    def __init__(self, floating_widget, parent=None, config_manager=None):
        self.widget = floating_widget
        self.config_manager = config_manager
        self.tray = QSystemTrayIcon(parent or floating_widget)
        
        # Set icon
        pixmap = create_tray_icon_pixmap()
        self.tray.setIcon(QIcon(pixmap))
        self.widget.setWindowIcon(QIcon(pixmap))
        self.tray.setToolTip("桌面悬浮插件 (蓝牙电量 + ChatGPT限额)")
        
        self.init_menu()
        self.tray.activated.connect(self.on_tray_activated)
        self.tray.show()
        self.recovery_timer = QTimer(self.tray)
        self.recovery_timer.setInterval(15000)
        self.recovery_timer.timeout.connect(self.ensure_tray_visible)
        self.recovery_timer.start()
        self.startup_timer = QTimer(self.tray)
        self.startup_timer.setSingleShot(True)
        self.startup_timer.setInterval(1000)
        self.startup_timer.timeout.connect(self.ensure_tray_visible)
        self.startup_timer.start()
        QApplication.instance().aboutToQuit.connect(self.stop)

    def ensure_tray_visible(self):
        """Restore the icon after Explorer or the remote desktop shell restarts."""
        if getattr(self.widget, "_closing", False):
            return
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if not self.tray.isVisible() or not self.tray.geometry().isValid():
            self.tray.hide()
            self.tray.show()

    def stop(self):
        self.startup_timer.stop()
        self.recovery_timer.stop()
        self.tray.hide()

    def init_menu(self):
        self.menu = QMenu(self.widget)
        menu = self.menu
        menu.setStyleSheet("""
            QMenu {
                background-color: #181E2C;
                color: #E5E7EB;
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 6px;
                padding: 4px;
            }
            QMenu::item {
                padding: 6px 18px 6px 12px;
                border-radius: 4px;
                font-size: 12px;
            }
            QMenu::item:selected {
                background-color: #3B82F6;
                color: #FFFFFF;
            }
            QMenu::separator {
                height: 1px;
                background: rgba(255, 255, 255, 0.1);
                margin: 4px 6px;
            }
        """)
        
        self.visibility_action = menu.addAction("显示悬浮窗")
        self.visibility_action.triggered.connect(self.toggle_widget_visibility)
        menu.aboutToShow.connect(self.update_visibility_action)
        
        act_mode = menu.addAction("💊 切换迷你 / 展开模式")
        act_mode.triggered.connect(self.widget.toggle_mode)
        
        menu.addSeparator()
        
        act_refresh = menu.addAction("🔄 立即刷新数据")
        act_refresh.triggered.connect(lambda: self.widget.refresh_all_data(force=True))
        
        act_settings = menu.addAction("⚙️ 偏好设置...")
        act_settings.triggered.connect(self.widget.open_settings)
        act_square_changes = menu.addAction("Square 倍率记录")
        act_square_changes.triggered.connect(self.widget.open_square_changes)
        if self.config_manager is not None:
            self.add_log_menu(menu)
        
        menu.addSeparator()
        
        act_exit = menu.addAction("✕ 退出程序")
        act_exit.triggered.connect(self.widget.close)
        
        self.tray.setContextMenu(menu)

    def add_log_menu(self, menu):
        log_menu = menu.addMenu("运行日志")
        log_menu.addAction("打开日志文件", self.open_application_log)
        levels_menu = log_menu.addMenu("最低记录级别")
        levels = QActionGroup(levels_menu)
        levels.setExclusive(True)
        active = logging.getLevelName(logging.getLogger("widget").getEffectiveLevel())
        for level, label in zip(LOG_LEVELS, ("调试", "信息", "警告", "错误", "严重错误")):
            action = levels_menu.addAction(f"{label} · {level}")
            action.setCheckable(True)
            action.setChecked(level == active)
            action.setData(level)
            levels.addAction(action)
        levels.triggered.connect(self.change_log_level)

    def change_log_level(self, action):
        level = action.data()
        active = logging.getLevelName(logging.getLogger("widget").getEffectiveLevel())
        if level == active:
            return
        if self.config_manager.set("log_level", level):
            set_application_log_level(level)
            return
        for choice in action.actionGroup().actions():
            if choice.data() == active:
                choice.setChecked(True)
                break
        QMessageBox.warning(self.widget, "日志级别未保存", "请检查配置文件权限后重试。")

    def open_application_log(self):
        path = Path(self.config_manager.config_path).resolve().with_name(APPLICATION_LOG_NAME)
        if not path.is_file() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            QMessageBox.warning(self.widget, "日志未打开", "日志文件尚未生成，或系统无法打开该文件。")

    def on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_and_activate_widget()

    def update_visibility_action(self):
        visible = self.widget.isVisible() and not self.widget.isMinimized()
        self.visibility_action.setText("隐藏悬浮窗" if visible else "显示悬浮窗")

    def show_and_activate_widget(self):
        self.widget.show_from_tray()
        self.update_visibility_action()

    def toggle_widget_visibility(self):
        if self.widget.isMinimized() or not self.widget.isVisible():
            self.show_and_activate_widget()
        else:
            self.widget.hide_to_tray()
            self.update_visibility_action()
