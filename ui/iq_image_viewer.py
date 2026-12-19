"""In-memory viewer for IQ drawings already validated by parse_drawing.

Use DrawingPreview in place of the existing QTextEdit and call
set_drawing(svg) alongside inserting the thumbnail into its document.
"""

import math

from PyQt5.QtCore import QByteArray, QEvent, QPointF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QImage, QPainter, QPixmap, QTextCursor
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QTextEdit, QVBoxLayout,
)

from ui.styles import SCROLL_AREA_STYLE


MAX_RENDER_DIMENSION = 4096
MAX_RENDER_PIXELS = 8_000_000
ZOOM_STEP = 1.25


def _bounded_size(native_size, scale):
    """Bound before allocating, including very large or narrow SVG canvases."""
    width, height = native_size.width(), native_size.height()
    scale = min(scale, MAX_RENDER_DIMENSION / max(width, height),
                math.sqrt(MAX_RENDER_PIXELS / (width * height)))
    return QSize(max(1, int(width * scale)), max(1, int(height * scale)))


class DrawingViewer(QDialog):
    """Modeless SVG viewer with bounded native size, fit, zoom, and scrolling.

    Every zoom renders the original vector data. The 100% action uses the
    renderer's defaultSize(), capped by the rendering limits above.
    Parent ownership and WA_DeleteOnClose release the viewer on close.
    """

    def __init__(self, svg, parent=None):
        super().__init__(parent)
        self.renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")), self)
        self.native_size = self.renderer.defaultSize()
        if not self.renderer.isValid() or self.native_size.isEmpty():
            self.deleteLater()
            raise ValueError("无法预览绘图")

        flags = self.windowFlags() & ~Qt.WindowContextHelpButtonHint
        ancestor = parent
        while ancestor is not None:
            if ancestor.windowFlags() & Qt.WindowStaysOnTopHint:
                flags |= Qt.WindowStaysOnTopHint
            ancestor = ancestor.parentWidget()
        self.setWindowFlags(flags | Qt.WindowMinMaxButtonsHint)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle("IQ 绘图原图")
        self.resize(960, 720)
        self.setMinimumSize(320, 240)
        self.setStyleSheet("""
            QDialog { background: #151923; }
            QLabel, QPushButton { color: #E3EBF5; font-size: 13px; }
            QPushButton { background: #27364b; border: 0; border-radius: 5px;
                          padding: 7px 12px; }
            QPushButton:hover { background: #344b69; }
        """)

        width, height = self.native_size.width(), self.native_size.height()
        self._maximum_zoom = min(MAX_RENDER_DIMENSION / max(width, height),
                                 math.sqrt(MAX_RENDER_PIXELS / (width * height)))
        self._minimum_zoom = min(0.05, 32 / max(width, height))
        self._zoom = 1.0
        self._fit_mode = True
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.timeout.connect(self.fit_to_window)

        layout = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        for title, action in (("适应窗口", self.fit_to_window),
                              ("100%", self.actual_size),
                              ("−", self.zoom_out), ("+", self.zoom_in)):
            button = QPushButton(title, self)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(action)
            toolbar.addWidget(button)
        self.zoom_label = QLabel(self)
        toolbar.addWidget(self.zoom_label)
        toolbar.addStretch()
        close_button = QPushButton("关闭", self)
        close_button.clicked.connect(self.close)
        toolbar.addWidget(close_button)
        layout.addLayout(toolbar)

        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(False)
        self.scroll_area.setAlignment(Qt.AlignCenter)
        self.scroll_area.setStyleSheet(SCROLL_AREA_STYLE)
        self.scroll_area.setToolTip("滚轮放大缩小 · 拖动滚动条查看细节")
        self.image_label = QLabel()
        self.image_label.setStyleSheet("background: #ffffff;")
        self.scroll_area.setWidget(self.image_label)
        self.scroll_area.viewport().installEventFilter(self)
        self.image_label.installEventFilter(self)
        layout.addWidget(self.scroll_area, 1)
        self._render(1.0, preserve_center=False)

    @property
    def zoom(self):
        return self._zoom

    def fit_to_window(self):
        self._fit_mode = True
        viewport = self.scroll_area.viewport()
        scale = min(1.0, max(1, viewport.width() - 2) / self.native_size.width(),
                    max(1, viewport.height() - 2) / self.native_size.height())
        self._render(scale, preserve_center=False)

    def actual_size(self):
        self._set_zoom(1.0)

    def zoom_in(self):
        self._set_zoom(self._zoom * ZOOM_STEP)

    def zoom_out(self):
        self._set_zoom(self._zoom / ZOOM_STEP)

    def _set_zoom(self, scale):
        self._fit_mode = False
        self._fit_timer.stop()
        self._render(max(self._minimum_zoom, scale))

    def _render(self, scale, preserve_center=True):
        self._zoom = min(self._maximum_zoom,
                         max(1 / max(self.native_size.width(), self.native_size.height()), scale))
        size = _bounded_size(self.native_size, self._zoom)
        self.zoom_label.setText(f"{self._zoom * 100:.1f}% · {size.width()} × {size.height()}")
        current = self.image_label.pixmap()
        if current is not None and current.size() == size:
            return

        viewport = self.scroll_area.viewport()
        horizontal = self.scroll_area.horizontalScrollBar()
        vertical = self.scroll_area.verticalScrollBar()
        center_x = (horizontal.value() + min(viewport.width(), self.image_label.width()) / 2)
        center_x /= max(1, self.image_label.width())
        center_y = (vertical.value() + min(viewport.height(), self.image_label.height()) / 2)
        center_y /= max(1, self.image_label.height())
        image = QImage(size, QImage.Format_ARGB32_Premultiplied)
        if image.isNull():
            raise ValueError("无法分配绘图内存")
        image.fill(Qt.transparent)
        painter = QPainter(image)
        try:
            painter.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing
                                   | QPainter.SmoothPixmapTransform)
            self.renderer.render(painter)
        finally:
            painter.end()
        self.image_label.setPixmap(QPixmap.fromImage(image))
        self.image_label.resize(size)
        if preserve_center:
            horizontal.setValue(round(center_x * size.width() - viewport.width() / 2))
            vertical.setValue(round(center_y * size.height() - viewport.height() / 2))

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Wheel:
            delta = event.angleDelta().y() or event.pixelDelta().y()
            steps = max(-8, min(8, delta / 120))
            self._set_zoom(self._zoom * ZOOM_STEP ** steps)
            event.accept()
            return True
        if (watched is self.scroll_area.viewport() and event.type() == QEvent.Resize
                and self._fit_mode):
            self._fit_timer.start(0)
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        if self._fit_mode:
            self._fit_timer.start(0)


class DrawingPreview(QTextEdit):
    """Existing thumbnail document plus its original, validated SVG.

    set_drawing(svg), or assigning drawing, retains the SVG without changing
    the document. A left click on an inline image emits clicked(svg) and
    opens a viewer. clear() also clears the retained original.
    """

    clicked = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._drawing = ""
        self._image_press = None
        self.setReadOnly(True)
        self.setMouseTracking(True)
        self.clicked.connect(self.open_viewer)

    @property
    def drawing(self):
        return self._drawing

    @drawing.setter
    def drawing(self, svg):
        self.set_drawing(svg)

    def set_drawing(self, svg):
        self._drawing = svg or ""
        self._image_press = None
        self.setToolTip("点击图片查看原图 · 滚轮放大缩小" if self._drawing else "")

    def clear(self):
        self.set_drawing("")
        self.viewport().setCursor(Qt.IBeamCursor)
        super().clear()

    def _image_at(self, position):
        if not self._drawing:
            return False
        point = QPointF(position) + QPointF(self.horizontalScrollBar().value(),
                                           self.verticalScrollBar().value())
        index = self.document().documentLayout().hitTest(point, Qt.ExactHit)
        if index < 0:
            return False
        cursor = QTextCursor(self.document())
        cursor.setPosition(index)
        cursor.movePosition(QTextCursor.NextCharacter, QTextCursor.KeepAnchor)
        return cursor.charFormat().isImageFormat()

    def mousePressEvent(self, event):
        self._image_press = (event.pos() if event.button() == Qt.LeftButton
                             and self._image_at(event.pos()) else None)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        pressed = self._image_press
        self._image_press = None
        super().mouseReleaseEvent(event)
        if (pressed is not None and event.button() == Qt.LeftButton
                and (event.pos() - pressed).manhattanLength() < QApplication.startDragDistance()
                and self._image_at(event.pos())):
            self.clicked.emit(self._drawing)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        self.viewport().setCursor(Qt.PointingHandCursor if self._image_at(event.pos())
                                  else Qt.IBeamCursor)

    def open_viewer(self, svg=None):
        svg = self._drawing if svg is None else svg
        if not svg:
            return
        try:
            viewer = DrawingViewer(svg, self.window())
        except ValueError as error:
            self.setToolTip(str(error))
            return
        viewer.show()
        viewer.raise_()
        viewer.activateWindow()
