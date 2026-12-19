"""A compact editor for the supplier's local, personal rating."""

from weakref import WeakKeyDictionary

from PyQt5.QtCore import QObject, QPoint, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QIcon, QPixmap
from PyQt5.QtWidgets import QActionGroup, QMenu, QPushButton, QToolTip


RATING_KEY = "aihub_provider_ratings"
LEVELS = {
    "unset": ("未评价", "#64748B"),
    "red": ("红色 · 较差", "#EF4444"),
    "orange": ("橙色 · 一般", "#F59E0B"),
    "green": ("绿色 · 良好", "#10B981"),
}
LEGACY_LEVELS = {1: "red", 2: "red", 3: "orange", 4: "green", 5: "green"}


class _RatingUpdates(QObject):
    changed = pyqtSignal(str)


_updates = WeakKeyDictionary()


def _square_icon(color, size):
    square = QPixmap(size, size)
    square.fill(QColor(color))
    return QIcon(square)


class ProviderRatingButton(QPushButton):
    def __init__(self, config, width=16, height=18, parent=None, *, square_size=None):
        super().__init__(parent)
        self.config = config
        self.code = ""
        self.setFixedSize(width, height)
        self.setCursor(Qt.PointingHandCursor)
        self._style_template = """
            QPushButton { background: transparent; border: 1px solid {color}; border-radius: 1px; padding: 0; }
            QPushButton:hover, QPushButton:focus { border-color: #475569; background: #252F40; }
        """
        self._outlined = square_size is None
        self._menu = QMenu(self)
        self._actions = QActionGroup(self._menu)
        size = square_size if square_size is not None else max(8, min(width, height) - 4)
        self.setIconSize(QSize(size, size))
        self._icons = {level: _square_icon(color, size) for level, (_, color) in LEVELS.items()}
        for level, (label, _) in LEVELS.items():
            action = self._menu.addAction(self._icons[level], label)
            action.setData(level)
            action.setCheckable(True)
            self._actions.addAction(action)
        self._actions.triggered.connect(lambda action: self.set_rating(action.data()))
        self.clicked.connect(self._show_choices)
        if config is not None:
            if config not in _updates:
                _updates[config] = _RatingUpdates()
            _updates[config].changed.connect(self._rating_changed)
        self.bind("")

    def _ratings(self):
        values = self.config.get(RATING_KEY, {}) if self.config is not None else {}
        return values if isinstance(values, dict) else {}

    def bind(self, code):
        if code != self.code:
            self._menu.close()
        self.code = code
        self.setEnabled(bool(code and self.config is not None))
        value = self._ratings().get(code)
        if type(value) is int:
            value = LEGACY_LEVELS.get(value)
        self.level = value if isinstance(value, str) and value in LEVELS else "unset"
        self.setIcon(self._icons[self.level])
        border_color = LEVELS[self.level][1] if self._outlined else "transparent"
        self.setStyleSheet(self._style_template.replace("{color}", border_color))
        for action in self._actions.actions():
            action.setChecked(action.data() == self.level)
        label = LEVELS[self.level][0]
        self.setToolTip(f"{code} · 个人评级：{label}。点击修改。")
        self.setAccessibleName(f"{code} 个人评级：{label}")

    def _show_choices(self):
        self._menu.popup(self.mapToGlobal(QPoint(0, self.height())))

    def _rating_changed(self, code):
        if self.code == code:
            self.bind(code)

    def set_rating(self, level):
        if not self.isEnabled() or level not in LEVELS or level == self.level:
            return
        ratings = dict(self._ratings())
        if level == "unset":
            ratings.pop(self.code, None)
        else:
            ratings[self.code] = level
        if self.config.set(RATING_KEY, ratings):
            _updates[self.config].changed.emit(self.code)
        else:
            self.bind(self.code)
            QToolTip.showText(self.mapToGlobal(QPoint(0, self.height())), "评级保存失败，请重试", self)
