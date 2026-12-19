"""Keep AIHub windows usable when Windows replaces or rescales a display."""

import ctypes
from ctypes import wintypes
import math
import sys

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QObject, QSize, Qt, QTimer, pyqtSlot
from PyQt5.QtWidgets import QApplication


WM_SETTINGCHANGE = 0x001A
WM_DISPLAYCHANGE = 0x007E
WM_POWERBROADCAST = 0x0218
WM_WTSSESSION_CHANGE = 0x02B1
WM_DPICHANGED = 0x02E0

_get_window_dpi = _get_awareness_context = _get_awareness = None
_register_session = _unregister_session = None
if sys.platform == "win32":
    user32 = ctypes.windll.user32
    try:
        _get_window_dpi = user32.GetDpiForWindow
        _get_window_dpi.argtypes = [wintypes.HWND]
        _get_window_dpi.restype = wintypes.UINT
        _get_awareness_context = user32.GetWindowDpiAwarenessContext
        _get_awareness_context.argtypes = [wintypes.HWND]
        _get_awareness_context.restype = ctypes.c_void_p
        _get_awareness = user32.GetAwarenessFromDpiAwarenessContext
        _get_awareness.argtypes = [ctypes.c_void_p]
        _get_awareness.restype = ctypes.c_int
    except AttributeError:
        _get_window_dpi = None
    try:
        wtsapi32 = ctypes.windll.wtsapi32
        _register_session = wtsapi32.WTSRegisterSessionNotification
        _register_session.argtypes = [wintypes.HWND, wintypes.DWORD]
        _register_session.restype = wintypes.BOOL
        _unregister_session = wtsapi32.WTSUnRegisterSessionNotification
        _unregister_session.argtypes = [wintypes.HWND]
        _unregister_session.restype = wintypes.BOOL
    except (AttributeError, OSError):
        _register_session = _unregister_session = None


def is_display_notification(message, detail):
    return (
        message in (WM_DPICHANGED, WM_DISPLAYCHANGE, WM_SETTINGCHANGE)
        or (message == WM_POWERBROADCAST and detail in (0x06, 0x07, 0x12))  # Resume
        or (message == WM_WTSSESSION_CHANGE and detail in (1, 3, 5, 8))  # Connect, logon, unlock
    )


def watch_windows_session(hwnd, enabled):
    if hwnd is None or _register_session is None:
        return False
    if enabled:
        return bool(_register_session(hwnd, 0))  # NOTIFY_FOR_THIS_SESSION
    return bool(_unregister_session(hwnd))


def native_display_handle(window):
    if sys.platform == "win32" and QApplication.platformName() == "windows":
        # Avoid creating or recreating a native window just to query its DPI.
        hwnd = window.effectiveWinId()
        return int(hwnd) if hwnd else None
    return None


def native_window_dpi(hwnd):
    if hwnd is None or _get_window_dpi is None:
        return None
    if _get_awareness(_get_awareness_context(hwnd)) != 2:  # PER_MONITOR_AWARE
        return None
    return _get_window_dpi(hwnd) or None


def dpi_compensation(native_dpi, qt_dpr):
    if not native_dpi or not math.isfinite(qt_dpr) or qt_dpr <= 0:
        return 1.0
    ratio = native_dpi / (96 * qt_dpr)
    return 1.0 if math.isclose(ratio, 1.0, abs_tol=0.001) else ratio


def window_screen(window):
    handle = window.windowHandle()
    screen = handle.screen() if handle is not None else None
    screens = QApplication.screens()
    if screen is not None and not sip.isdeleted(screen) and screen in screens:
        return screen
    return QApplication.screenAt(window.frameGeometry().center()) or QApplication.primaryScreen()


def display_work_area(screen):
    area = screen.availableGeometry()
    return area.adjusted(8, 8, -8, -8) if area.width() > 16 and area.height() > 16 else area


class DialogDisplayFit(QObject):
    """Temporarily fit a dialog to its display without losing its normal size."""

    def __init__(self, dialog, width, height, *, adjust_layout=None, refresh=None):
        super().__init__(dialog)
        self.dialog = dialog
        self.preferred_size = QSize(width, height)
        self.adjust_layout = adjust_layout
        self.refresh = refresh
        self._last_display = None
        self._fitting = False
        self._screen = None
        self._handle = None
        self._timer = QTimer(self, singleShot=True, interval=200)
        self._timer.timeout.connect(self.fit)
        app = QApplication.instance()
        app.screenAdded.connect(self.schedule)
        app.screenRemoved.connect(self.schedule)
        app.primaryScreenChanged.connect(self.schedule)
        dialog.installEventFilter(self)

    @pyqtSlot()
    def schedule(self):
        if self.dialog.isVisible():
            self._timer.start()

    def _watch_handle(self):
        handle = self.dialog.windowHandle()
        if handle is self._handle:
            return
        if self._handle is not None and not sip.isdeleted(self._handle):
            self._handle.screenChanged.disconnect(self.schedule)
        self._handle = handle
        if handle is not None:
            handle.screenChanged.connect(self.schedule)

    def _watch_screen(self, screen):
        if screen is self._screen:
            return
        previous, self._screen = self._screen, screen
        if previous is not None and not sip.isdeleted(previous):
            previous.availableGeometryChanged.disconnect(self.schedule)
            previous.logicalDotsPerInchChanged.disconnect(self.schedule)
            previous.physicalDotsPerInchChanged.disconnect(self.schedule)
        if screen is not None:
            screen.availableGeometryChanged.connect(self.schedule)
            screen.logicalDotsPerInchChanged.connect(self.schedule)
            screen.physicalDotsPerInchChanged.connect(self.schedule)

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Resize and not self._fitting
                and not self._timer.isActive() and self._last_display is not None
                and self.dialog.isVisible() and not self.dialog.windowState() & (
                    Qt.WindowMinimized | Qt.WindowMaximized | Qt.WindowFullScreen)):
            screen = window_screen(self.dialog)
            if screen is not None and self._last_display == (
                    screen, display_work_area(screen), self.dialog.devicePixelRatioF()):
                self.preferred_size = event.size()
        return False

    @pyqtSlot()
    def fit(self):
        if not self.dialog.isVisible():
            return
        self._watch_handle()
        screen = window_screen(self.dialog)
        self._watch_screen(screen)
        if screen is None:
            return
        available = display_work_area(screen)
        if not available.isValid():
            return
        self._last_display = screen, available, self.dialog.devicePixelRatioF()
        if not (self.dialog.isMaximized() or self.dialog.isMinimized() or self.dialog.isFullScreen()):
            self._fitting = True
            try:
                self._fit_normal_window(available)
            finally:
                self._fitting = False
        if self.refresh is not None:
            self.refresh()

    def _fit_normal_window(self, available):
        dialog = self.dialog
        frame = dialog.frameGeometry()
        size_limit = QSize(max(1, available.width() - max(0, frame.width() - dialog.width())),
                           max(1, available.height() - max(0, frame.height() - dialog.height())))
        if self.adjust_layout is not None:
            self.adjust_layout(size_limit)
        dialog.resize(self.preferred_size.boundedTo(size_limit))
        frame = dialog.frameGeometry()
        left = max(available.left(), min(frame.left(), available.right() - frame.width() + 1))
        top = max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1))
        if (left, top) != (frame.left(), frame.top()):
            dialog.move(left, top)
