"""Focused offscreen coverage for original SVG viewing and render bounds."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import sip
from PyQt5.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QSize, Qt, QUrl
from PyQt5.QtGui import QImage, QTextDocument, QTextImageFormat, QWheelEvent
from PyQt5.QtTest import QSignalSpy, QTest
from PyQt5.QtWidgets import QApplication, QDialog

from ui.iq_image_viewer import (
    DrawingPreview, DrawingViewer, MAX_RENDER_DIMENSION, MAX_RENDER_PIXELS,
)


ORIGINAL = ('<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="1000">'
            '<rect width="1600" height="1000" fill="#e04040"/></svg>')


class DrawingViewerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        for widget in self.app.topLevelWidgets():
            widget.close()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def settle(self):
        for _ in range(4):
            self.app.processEvents()

    def preview(self, parent=None):
        preview = DrawingPreview(parent)
        preview.resize(320, 240)
        preview.setPlainText("模型答案 21 · 正确答案 21\n")
        thumbnail = QImage(160, 100, QImage.Format_ARGB32_Premultiplied)
        thumbnail.fill(Qt.blue)
        url = QUrl("iq-preview:result")
        preview.document().addResource(QTextDocument.ImageResource, url, thumbnail)
        image_format = QTextImageFormat()
        image_format.setName(url.toString())
        image_format.setWidth(160)
        image_format.setHeight(100)
        cursor = preview.textCursor()
        cursor.movePosition(cursor.End)
        cursor.insertImage(image_format)
        preview.set_drawing(ORIGINAL)
        preview.show()
        self.settle()
        return preview

    def test_image_click_opens_original_and_close_deletes_dialog(self):
        parent = QDialog(None, Qt.Window | Qt.WindowStaysOnTopHint)
        parent.show()
        preview = self.preview(parent)
        clicks = QSignalSpy(preview.clicked)
        QTest.mouseClick(preview.viewport(), Qt.LeftButton, pos=QPoint(40, 60))
        self.settle()
        self.assertEqual(len(clicks), 1)
        self.assertEqual(clicks[0][0], ORIGINAL)
        viewers = parent.findChildren(DrawingViewer)
        self.assertEqual(len(viewers), 1)
        viewer = viewers[0]
        self.assertTrue(viewer.isVisible())
        self.assertTrue(viewer.windowFlags() & Qt.WindowStaysOnTopHint)
        self.assertTrue(viewer.testAttribute(Qt.WA_DeleteOnClose))
        self.assertEqual(viewer.native_size, QSize(1600, 1000))
        viewer.actual_size()
        pixmap = viewer.image_label.pixmap()
        self.assertEqual(pixmap.size(), QSize(1600, 1000))
        self.assertEqual(pixmap.toImage().pixelColor(800, 500).name(), "#e04040")
        viewer.close()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.assertTrue(sip.isdeleted(viewer))
        self.assertEqual(parent.findChildren(DrawingViewer), [])

    def test_text_blank_and_cleared_preview_do_not_open_viewer(self):
        preview = self.preview()
        clicks = QSignalSpy(preview.clicked)
        for button, position in ((Qt.LeftButton, QPoint(30, 12)),
                                 (Qt.LeftButton, QPoint(250, 150)),
                                 (Qt.LeftButton, QPoint(250, 60)),
                                 (Qt.RightButton, QPoint(40, 60))):
            QTest.mouseClick(preview.viewport(), button, pos=position)
        self.assertEqual(len(clicks), 0)
        preview.clear()
        self.assertEqual(preview.drawing, "")
        preview.setPlainText("暂无图片")
        preview.drawing = ORIGINAL
        self.assertEqual(preview.drawing, ORIGINAL)
        QTest.mouseClick(preview.viewport(), Qt.LeftButton, pos=QPoint(40, 60))
        self.assertEqual(len(clicks), 0)

    def test_fit_native_zoom_plain_wheel_and_scrolling(self):
        viewer = DrawingViewer(ORIGINAL)
        viewer.resize(640, 480)
        viewer.show()
        self.settle()
        self.assertLess(viewer.zoom, 1)
        self.assertLessEqual(viewer.image_label.width(), viewer.scroll_area.viewport().width())
        self.assertLessEqual(viewer.image_label.height(), viewer.scroll_area.viewport().height())
        viewer.actual_size()
        self.settle()
        self.assertEqual(viewer.zoom, 1)
        self.assertGreater(viewer.scroll_area.horizontalScrollBar().maximum(), 0)
        self.assertGreater(viewer.scroll_area.verticalScrollBar().maximum(), 0)
        viewer.zoom_in()
        self.assertEqual(viewer.image_label.size(), QSize(2000, 1250))
        viewer.zoom_out()
        self.assertEqual(viewer.image_label.size(), QSize(1600, 1000))
        viewport = viewer.scroll_area.viewport()
        event = QWheelEvent(QPointF(40, 40), QPointF(viewport.mapToGlobal(QPoint(40, 40))),
                            QPoint(), QPoint(0, 120), Qt.NoButton, Qt.NoModifier,
                            Qt.NoScrollPhase, False)
        QApplication.sendEvent(viewport, event)
        self.assertEqual(viewer.image_label.size(), QSize(2000, 1250))
        scrollbar = viewer.scroll_area.verticalScrollBar()
        scrollbar.setValue(0)
        event = QWheelEvent(QPointF(40, 40), QPointF(viewport.mapToGlobal(QPoint(40, 40))),
                            QPoint(), QPoint(0, -120), Qt.NoButton, Qt.NoModifier,
                            Qt.NoScrollPhase, False)
        QApplication.sendEvent(viewport, event)
        self.assertEqual(viewer.zoom, 1)
        self.assertEqual(viewer.image_label.size(), QSize(1600, 1000))
        viewer.fit_to_window()
        self.settle()
        viewer.resize(480, 360)
        self.settle()
        self.assertEqual(viewer.scroll_area.horizontalScrollBar().maximum(), 0)
        self.assertEqual(viewer.scroll_area.verticalScrollBar().maximum(), 0)

    def test_large_and_extreme_aspect_canvases_stay_bounded(self):
        for width, height in ((100_000, 100_000), (1_000_000, 1), (1, 1_000_000)):
            with self.subTest(width=width, height=height):
                svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
                       f'<rect width="{width}" height="{height}" fill="red"/></svg>')
                viewer = DrawingViewer(svg)
                self.assertEqual(viewer.native_size, QSize(width, height))
                viewer.actual_size()
                for _ in range(3):
                    size = viewer.image_label.pixmap().size()
                    self.assertGreaterEqual(min(size.width(), size.height()), 1)
                    self.assertLessEqual(max(size.width(), size.height()), MAX_RENDER_DIMENSION)
                    self.assertLessEqual(size.width() * size.height(), MAX_RENDER_PIXELS)
                    viewer.zoom_in()
                viewer.close()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


if __name__ == "__main__":
    unittest.main()
