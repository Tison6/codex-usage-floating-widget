"""
Desktop Floating Widget - Main Entry Point.
Monitors connected Bluetooth device battery levels and ChatGPT/Codex usage quotas.
"""

import sys
import os
import logging
import traceback
import hashlib
import tempfile
import faulthandler
from datetime import datetime

# Ensure pythonw does not crash when printing
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

# Ensure current directory is in sys.path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Keep Python errors bounded and redact credentials before any output.
from core.diagnostics import (APPLICATION_LOG_NAME, configure_application_log, error_logger,
                              monitor_runtime, redact, set_application_log_level)

_error_logger = error_logger(os.path.join(BASE_DIR, "error.log"))
LOG = logging.getLogger("widget.main")


def excepthook(exc_type, exc_value, exc_tb):
    err_text = redact("".join(traceback.format_exception(exc_type, exc_value, exc_tb)))
    print("Unhandled exception:\n", err_text)
    try:
        _error_logger.error(err_text)
        if logging.getLogger("widget").handlers:
            LOG.error("Unhandled Python exception\n%s", err_text)
    except OSError:
        pass


sys.excepthook = excepthook

def enable_fault_log():
    """Only the instance owning the lock may rotate the native trace file."""
    path = os.path.join(BASE_DIR, "fault.log")
    try:
        if os.path.exists(path) and os.path.getsize(path) >= 2 * 1024 * 1024:
            os.replace(path, path + ".1")
        stream = open(path, "a", encoding="utf-8")
        stream.write(f"\nSession started {datetime.now().astimezone().isoformat(timespec='seconds')} pid={os.getpid()}\n")
        stream.flush()
        # A previous all-thread dump was interrupted by a second native fault.
        # Limit exception-time inspection while preserving the faulting stack.
        faulthandler.enable(file=stream, all_threads=False)
        return stream
    except OSError:
        return None

from PyQt5.QtWidgets import QApplication
from PyQt5.QtCore import Qt, QLockFile
from PyQt5.QtNetwork import QLocalServer, QLocalSocket

from core.config_manager import ConfigManager


def main():
    if sys.platform == "win32":
        import ctypes
        set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        set_app_id.argtypes = [ctypes.c_wchar_p]
        set_app_id.restype = ctypes.c_long
        set_app_id("DesktopFloatingWidget")
        # Establish per-monitor awareness before Qt creates any native windows.
        # RDP reconnects can change DPI without restarting the process.
        try:
            set_dpi = ctypes.windll.user32.SetProcessDpiAwarenessContext
            set_dpi.argtypes = [ctypes.c_void_p]
            set_dpi.restype = ctypes.c_bool
            set_dpi(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
        except AttributeError:
            pass  # Qt enables per-monitor awareness on older Windows versions.
    # Enable High DPI support
    if hasattr(Qt, 'AA_EnableHighDpiScaling'):
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    if hasattr(Qt, 'AA_UseHighDpiPixmaps'):
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    if hasattr(QApplication, "setHighDpiScaleFactorRoundingPolicy"):
        QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    app = QApplication(sys.argv)
    from ui.styles import SCROLLBAR_STYLE
    app.setStyleSheet(SCROLLBAR_STYLE)
    app.setQuitOnLastWindowClosed(False)  # Keep running in system tray
    app.setApplicationName("DesktopBatteryCodexWidget")
    app.setApplicationDisplayName("桌面悬浮插件 (蓝牙电量 & ChatGPT限额)")

    instance_name = "desktop-floating-widget-" + hashlib.sha256(os.path.normcase(BASE_DIR).encode()).hexdigest()[:20]
    # Windows named pipes allow multiple listeners, so use an exclusive file lock.
    instance_lock = QLockFile(os.path.join(tempfile.gettempdir(), instance_name + ".lock"))
    instance_lock.setStaleLockTime(0)
    if not instance_lock.tryLock(0):
        if instance_lock.error() != QLockFile.LockFailedError:
            raise RuntimeError("无法创建悬浮窗进程锁")
        existing = QLocalSocket(app)
        existing.connectToServer(instance_name)
        if existing.waitForConnected(1000):
            existing.disconnectFromServer()
        return

    configure_application_log(os.path.join(BASE_DIR, APPLICATION_LOG_NAME))
    fault_log = enable_fault_log()
    server = QLocalServer(app)
    if not server.listen(instance_name):
        raise RuntimeError("无法启动悬浮窗通信 " + server.errorString())

    from ui.floating_widget import FloatingWidget
    from ui.tray_manager import TrayManager

    config_mgr = ConfigManager(BASE_DIR)
    log_level = set_application_log_level(config_mgr.get("log_level"))
    LOG.info("Application starting pid=%s log_level=%s", os.getpid(), log_level)
    widget = FloatingWidget(config_mgr)
    tray = TrayManager(widget, config_manager=config_mgr)
    app.aboutToQuit.connect(widget.shutdown)

    def activate_existing():
        while server.hasPendingConnections():
            connection = server.nextPendingConnection()
            connection.disconnectFromServer()
            connection.deleteLater()
        tray.show_and_activate_widget()

    server.newConnection.connect(activate_existing)
    tray.show_and_activate_widget()

    runtime_timer = monitor_runtime(app, widget, os.path.join(BASE_DIR, "runtime.log"))
    exit_code = app.exec_()
    LOG.info("Application stopped exit_code=%s", exit_code)
    if fault_log is not None:
        faulthandler.disable()
        fault_log.close()
    if getattr(widget, "_exit_requested", False):
        # Qt cleanup and logging have run. Do not destroy live QThreads or
        # wait for network executor threads during interpreter teardown.
        server.close()
        instance_lock.unlock()
        logging.shutdown()
        os._exit(exit_code)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
