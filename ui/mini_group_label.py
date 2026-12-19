"""Transparent companion label for the main key's actual group."""

from PyQt5.QtCore import QPointF, Qt
from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import QLabel
from ui.display_geometry import window_screen


class MiniGroupLabel(QLabel):
    def __init__(self, owner, *, clickable=False):
        flags = Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
        if not clickable:
            flags |= Qt.WindowTransparentForInput
        super().__init__(owner, flags)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, not clickable)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAlignment(Qt.AlignCenter)

    def sync(self, owner, group, color):
        visible = owner.isVisible() and owner.is_mini and not owner.isMinimized()
        visible = visible and not getattr(owner, "_closing", False) and bool(group)
        if not visible:
            self.hide()
            return
        topmost = bool(owner.cfg.get("always_on_top", True))
        if bool(self.windowFlags() & Qt.WindowStaysOnTopHint) != topmost:
            self.setWindowFlag(Qt.WindowStaysOnTopHint, topmost)
        self.setText(group)
        self._text_color = QColor(color)
        size = owner.get_mini_font_size(10)
        self.setStyleSheet(f"color:{color}; background:transparent; border:none; "
                          f"font-family:'Segoe UI';font-weight:700;font-size:{size}px;")
        hint = self.sizeHint()
        width = max(owner.width(), hint.width() + 8)
        height = hint.height() + 4
        screen = window_screen(owner)
        area = screen.availableGeometry() if screen else None
        x = owner.x() + (owner.width() - width) // 2
        y = owner.y() + owner.height()
        if area:
            x = max(area.left(), min(x, area.right() - width + 1))
            if y + height > area.bottom() + 1:
                y = owner.y() - height
        self.setGeometry(x, y, width, height)
        self.show()
        self.update()

    def paintEvent(self, event):
        path = QPainterPath()
        path.addText(QPointF(0, 0), self.font(), self.text())
        bounds = path.boundingRect()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.translate((self.width() - bounds.width()) / 2 - bounds.left(),
                          (self.height() - bounds.height()) / 2 - bounds.top())
        painter.setPen(QPen(QColor("#10151F"), 3, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(self._text_color)
        painter.drawPath(path)
        painter.fillPath(path, self._text_color)
