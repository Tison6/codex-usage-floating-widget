"""Offline evidence for the fail-closed SVG pattern compatibility boundary.

Qt accepting an SVG document does not prove that it painted its pattern.
The renderer probe checks pixels against equivalent explicit vector tiles.
"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QByteArray, qInstallMessageHandler
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import QApplication

from core.aihub_quality import OUTPUT_LIMIT, parse_drawing


HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20" '
        'viewBox="0 0 40 20">')
BACKGROUND = '<rect width="40" height="20" fill="white"/>'
TILE = ('<rect width="5" height="10" fill="red"/>'
        '<rect x="5" width="5" height="10" fill="blue"/>')
PATTERNS = {
    "userSpaceOnUse": ('<pattern id="p" width="10" height="10" '
                       'patternUnits="userSpaceOnUse">' + TILE + '</pattern>'),
    "objectBoundingBox": (
        '<pattern id="p" width="0.25" height="0.5" '
        'patternContentUnits="objectBoundingBox">'
        '<rect width="0.125" height="0.5" fill="red"/>'
        '<rect x="0.125" width="0.125" height="0.5" fill="blue"/></pattern>'),
    "viewBox": ('<pattern id="p" width="10" height="10" '
                'patternUnits="userSpaceOnUse" viewBox="0 0 10 10">'
                + TILE + '</pattern>'),
}


def pattern_svg(pattern):
    return (HEAD + '<defs>' + pattern + '</defs>' + BACKGROUND
            + '<rect width="40" height="20" fill="url(#p)"/></svg>')


class IQPatternTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def render(self, svg):
        renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
        self.assertTrue(renderer.isValid())
        image = QImage(40, 20, QImage.Format_ARGB32)
        image.fill(0)
        painter = QPainter(image)
        try:
            renderer.render(painter)
        finally:
            painter.end()
        return image

    def test_correct_numeric_answer_does_not_bypass_pattern_rejection(self):
        for name, pattern in PATTERNS.items():
            with self.subTest(pattern=name):
                with self.assertRaisesRegex(ValueError, "不支持的元素 pattern"):
                    parse_drawing("21\n" + pattern_svg(pattern), True)

    def test_native_renderer_probe_checks_pixels_instead_of_isvalid_only(self):
        explicit = HEAD + BACKGROUND + ''.join(
            f'<g transform="translate({x},{y})">{TILE}</g>'
            for y in (0, 10) for x in (0, 10, 20, 30)) + '</svg>'
        _, explicit = parse_drawing(explicit, False)
        control = self.render(explicit)
        expected = ["#ff0000", "#0000ff"] * 4
        positions = (2, 7, 12, 17, 22, 27, 32, 37)
        for y in (2, 12):
            self.assertEqual([control.pixelColor(x, y).name() for x in positions], expected)
        for name, pattern in PATTERNS.items():
            with self.subTest(pattern=name):
                messages = []
                previous = qInstallMessageHandler(
                    lambda kind, context, message: messages.append(message))
                try:
                    image = self.render(pattern_svg(pattern))
                finally:
                    qInstallMessageHandler(previous)
                if image == control:
                    # A future renderer may implement pattern; it must paint every tile.
                    self.assertFalse(any("Could not resolve property: #p" in m for m in messages))
                else:
                    # Document today's unsupported result without treating it as support.
                    background = self.render(HEAD + BACKGROUND + '</svg>')
                    self.assertEqual(image, background)
                    self.assertTrue(any("Could not resolve property: #p" in m for m in messages),
                                    messages)

    def test_active_content_external_resources_and_declarations_stay_rejected(self):
        bodies = (
            '<script>alert(1)</script>',
            '<foreignObject/>',
            '<rect width="10" height="10" onclick="alert(1)"/>',
            '<image href="https://example.invalid/tile.png"/>',
            '<image href="file:///C:/tile.png"/>',
            '<use href="https://example.invalid/tile.svg#tile"/>',
            '<rect width="10" height="10" fill="url(https://example.invalid/tile.svg#p)"/>',
            '<rect width="10" height="10" style="fill:url(file:///C:/tile.svg#p)"/>',
        )
        for body in bodies:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    parse_drawing(HEAD + body + '</svg>', False)
        with self.assertRaisesRegex(ValueError, "声明"):
            parse_drawing('<!DOCTYPE svg [<!ENTITY x "tile">]>' + HEAD + BACKGROUND + '</svg>', False)

    def test_reference_cycles_missing_targets_and_depth_stay_bounded(self):
        bodies = (
            '<use href="#missing"/>',
            '<defs><g id="a"><use href="#a"/></g></defs><use href="#a"/>',
            '<defs><g id="a"><use href="#b"/></g>'
            '<g id="b"><use href="#a"/></g></defs><use href="#a"/>',
            '<defs>' + ''.join(f'<g id="n{i}"><use href="#n{i+1}"/></g>' for i in range(34))
            + '<g id="n34"><rect width="1" height="1"/></g></defs><use href="#n0"/>',
        )
        for body in bodies:
            with self.subTest(body=body):
                with self.assertRaisesRegex(ValueError, "内部图形引用"):
                    parse_drawing(HEAD + body + '</svg>', False)

    def test_output_and_element_count_limits_stay_enforced(self):
        with self.assertRaisesRegex(ValueError, "大小限制"):
            parse_drawing(HEAD + BACKGROUND + ' ' * OUTPUT_LIMIT + '</svg>', False)
        with self.assertRaisesRegex(ValueError, "图元过多"):
            parse_drawing(HEAD + '<rect/>' * 2400 + '</svg>', False)


if __name__ == "__main__":
    unittest.main()
