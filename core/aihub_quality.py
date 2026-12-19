"""Fixed visual benchmark and validation for model-produced drawings."""

import ast
import base64
import binascii
import json
import re
import struct
import xml.etree.ElementTree as ET

from core.iq_python_runner import RenderError, render_python


PROMPT_VERSION = "map-skeleton-local-python-20261214-v3"
IMAGE_ONLY_SUFFIX = "本机提供离线 Python 和 Pillow。可返回完整 Python 代码块，将 PNG 写入当前目录，也可直接交付 PNG 或自包含 SVG。"

TASKS = (
    ("世界地图", "low",
     "不要联网，不要调用外部数据，仅凭你已有的地理知识，用代码生成PNG（画布 `800x400`，"
     "纯黑背景，纯白填充）画一张世界地图。\n" + IMAGE_ONLY_SUFFIX),
    ("人体骨架", "low",
     "不要联网，不要调用外部数据，仅凭你已有的人体解剖学知识，用代码生成一张 PNG"
     "（画布 800x1600 像素，纯黑背景），完整地绘制一具正面直立的 adult 人体骨架。\n\n"
     "- 绝不能使用单一颜色。你必须自主为不同的骨骼系统与邻接骨骼设计一套高对比度的多色方案。\n"
     "- 要求：通过不同的颜色来清晰展示骨骼之间的上下、左右、前后的衔接、重叠与层级关系。\n"
     + IMAGE_ONLY_SUFFIX),
)
EXPECTED = {"suite": "visual-map-skeleton"}
LEGACY_EXPECTED = {"suite": "visual-v2-reviewed", "综合题": 21}
TASK_NAMES = tuple(name for name, _, _ in TASKS)
HISTORY_TASK_NAMES = ("综合题", *TASK_NAMES)
TASK_SIZES = {"世界地图": (800, 400), "人体骨架": (800, 1600)}
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
ET.register_namespace("xlink", XLINK_NS)
DRAWING_TAGS = {"svg", "g", "defs", "title", "desc", "path", "rect", "circle", "ellipse",
                "line", "polyline", "polygon", "text", "tspan", "linearGradient",
                "radialGradient", "stop", "clipPath", "use", "symbol", "image"}
DRAWING_ATTRIBUTES = {
    "id", "width", "height", "viewBox", "preserveAspectRatio", "x", "y", "x1", "y1",
    "x2", "y2", "cx", "cy", "r", "rx", "ry", "fx", "fy", "dx", "dy", "d", "points",
    "transform", "fill", "fill-rule", "fill-opacity", "stroke", "stroke-width",
    "stroke-linejoin", "stroke-linecap", "stroke-dasharray", "stroke-opacity",
    "opacity", "clip-path", "clip-rule", "offset", "stop-color", "stop-opacity",
    "gradientUnits", "gradientTransform", "font-family", "font-size", "font-weight",
    "text-anchor", "dominant-baseline", "letter-spacing",
    "font-style", "text-decoration", "stroke-miterlimit", "vector-effect",
    "textLength", "lengthAdjust", "paint-order",
    "href", "clipPathUnits", "color", "font-variant", "word-spacing",
    "role", "aria-label", "aria-labelledby", "aria-describedby", "aria-hidden",
}
OUTPUT_LIMIT = 80_000
IMAGE_OUTPUT_LIMIT = 2_000_000


def single_task_name(metadata):
    """Read an explicit one-question plan from expected JSON or review metadata."""
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            return None
    name = metadata.get("single_task") if isinstance(metadata, dict) else None
    return name if name in TASK_NAMES else None


def png_size(data_url):
    """Validate a bounded inline PNG before Qt decodes or renders it."""
    from PyQt5.QtGui import QImage

    prefix = "data:image/png;base64,"
    if not data_url.startswith(prefix) or len(data_url) > IMAGE_OUTPUT_LIMIT:
        raise ValueError("PNG 图片格式无效或过大")
    try:
        payload = base64.b64decode(data_url[len(prefix):], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("PNG 图片编码无效") from None
    if len(payload) < 33 or payload[:8] != b"\x89PNG\r\n\x1a\n" or payload[12:16] != b"IHDR":
        raise ValueError("PNG 图片格式无效")
    width, height = struct.unpack(">II", payload[16:24])
    if not (0 < width <= 8192 and 0 < height <= 8192 and width * height <= 16_000_000):
        raise ValueError("PNG 图片尺寸超出限制")
    image = QImage.fromData(payload, "PNG")
    if image.isNull() or image.width() != width or image.height() != height:
        raise ValueError("PNG 图片无法解码")
    return width, height


def python_drawing(output):
    if not isinstance(output, str) or len(output) > OUTPUT_LIMIT:
        return None
    blocks = re.findall(r"```(?:python|py)\b[^\S\r\n]*\r?\n([\s\S]*?)\r?\n```", output, re.I)
    return "\n\n".join(blocks).strip() or None


def benchmark_image(output, name, *, cancelled=lambda: False):
    """Accept an image or render the returned Python code locally."""
    from PyQt5.QtCore import QByteArray, QBuffer, QIODevice, Qt
    from PyQt5.QtGui import QImage, QPainter
    from PyQt5.QtSvg import QSvgRenderer

    width, height = TASK_SIZES[name]
    code = python_drawing(output)
    if code:
        try:
            ast.parse(code)
        except (SyntaxError, ValueError, RecursionError):
            raise RenderError("render_syntax", "上游绘图代码语法无效") from None
        png = render_python(code, (width, height), cancelled)
        return parse_drawing("data:image/png;base64," + base64.b64encode(png).decode("ascii"), False)[1]
    try:
        _, svg = parse_drawing(output, False)
    except (ValueError, TypeError) as error:
        raise RenderError("drawing_format", str(error)) from None
    root = ET.fromstring(svg)
    if len(root) == 1 and root[0].tag == f"{{{SVG_NS}}}image":
        inline = root[0].get(f"{{{XLINK_NS}}}href", "")
        if inline.startswith("data:image/png;base64,") and png_size(inline) == (width, height):
            return svg
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    if not renderer.isValid() or renderer.defaultSize().isEmpty():
        raise ValueError("本机无法渲染绘图")
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(Qt.black)
    painter = QPainter(image)
    try:
        painter.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
        renderer.render(painter)
    finally:
        painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise ValueError("本机 PNG 编码失败")
    encoded = base64.b64encode(bytes(buffer.data())).decode("ascii")
    return parse_drawing("data:image/png;base64," + encoded, False)[1]


def parse_drawing(output, needs_answer):
    if len(output) > IMAGE_OUTPUT_LIMIT:
        raise ValueError("绘图输出超过大小限制")
    if "<svg" not in output:
        png = re.search(r"data:image/png;base64,[A-Za-z0-9+/=]+", output)
        if png:
            source = png.group()
            width, height = png_size(source)
            # A validated inline image uses the existing preview, zoom and review paths.
            return None, (f'<svg xmlns="{SVG_NS}" xmlns:xlink="{XLINK_NS}" width="{width}" height="{height}" '
                          f'viewBox="0 0 {width} {height}">'
                          f'<image width="{width}" height="{height}" xlink:href="{source}"/></svg>')
    if len(output) > OUTPUT_LIMIT and "data:image/png;base64," not in output:
        raise ValueError("绘图输出超过大小限制")
    match = re.search(r"<svg(?:\s|>)", output)
    if not match:
        if re.search(r"`{3}(?:python|py|javascript|js|html)\b|\bfrom PIL import\b|\bimport (?:PIL|matplotlib|turtle)\b", output, re.I):
            raise ValueError("上游只返回绘图程序，未交付 PNG 或可在本机渲染的 SVG")
        if re.search(r"sandbox:/[^\s)]+\.png\b", output, re.I):
            raise ValueError("上游只返回会话内部的 PNG 路径，当前接口无法读取该文件")
        raise ValueError("未返回可读取的 PNG 或 SVG 图片")
    prefix = output[:match.start()]
    if "<!" in prefix:
        raise ValueError("绘图包含不支持的声明")
    number = None
    if needs_answer:
        prefix = re.sub(r"```(?:svg|xml|text)?|<\?xml[^?]*\?>", "", prefix).strip()
        if re.fullmatch(r"[0-9]{1,8}", prefix):
            number = int(prefix)
    svg = output[match.start():].strip().removesuffix("```").strip()
    # XML comments are inert and are commonly emitted to label drawing sections.
    svg = re.sub(r"<!--[\s\S]*?-->", "", svg)
    if "<!" in svg or "<?" in svg:
        raise ValueError("绘图包含不支持的声明")
    try:
        root = ET.fromstring(svg)
    except ET.ParseError as error:
        raise ValueError("SVG 无法解析") from error
    if root.tag not in ("svg", f"{{{SVG_NS}}}svg"):
        raise ValueError("缺少 SVG 根节点")
    for index, element in enumerate(root.iter()):
        if index >= 2400:
            raise ValueError("SVG 图元过多")
        if element.tag.startswith(f"{{{SVG_NS}}}"):
            element.tag = element.tag.split("}", 1)[1]
        if element.tag not in DRAWING_TAGS:
            raise ValueError(f"SVG 含有不支持的元素 {element.tag}")
        xlink = element.attrib.pop("{http://www.w3.org/1999/xlink}href", None)
        if xlink is not None:
            element.set("href", xlink)
        style = element.attrib.pop("style", "")
        for declaration in style.split(";"):
            if not declaration.strip():
                continue
            property_name, separator, value = declaration.partition(":")
            property_name, value = property_name.strip(), value.strip()
            if not separator or property_name not in DRAWING_ATTRIBUTES:
                raise ValueError("SVG 含有不支持的样式")
            element.set(property_name, value)
        for name, value in element.attrib.items():
            if name == "href" and not re.fullmatch(r"#[\w.-]+", value):
                if element.tag != "image" or not value.startswith("data:image/png;base64,"):
                    raise ValueError("SVG 只允许引用内部图形或内嵌 PNG")
                png_size(value)
                continue
            if (name not in DRAWING_ATTRIBUTES or
                    ("url" in value.lower() and not re.fullmatch(r"url\(#[\w.-]+\)", value))):
                raise ValueError(f"SVG 含有不支持的属性 {name}")
    definitions = {element.get("id"): element for element in root.iter() if element.get("id")}
    verified_references = set()

    def check_reference(identifier, ancestors):
        if identifier in ancestors or len(ancestors) > 32:
            raise ValueError("SVG 内部图形引用存在循环或嵌套过深")
        if identifier in verified_references:
            return
        target = definitions.get(identifier)
        if target is None:
            raise ValueError("SVG 内部图形引用不存在")
        for child in target.iter():
            if child.tag == "use" and child.get("href"):
                check_reference(child.get("href")[1:], ancestors | {identifier})
        verified_references.add(identifier)

    for element in root.iter("use"):
        if element.get("href"):
            check_reference(element.get("href")[1:], set())
    for element in root.iter("image"):
        if element.get("href"):
            element.set(f"{{{XLINK_NS}}}href", element.attrib.pop("href"))
    if not any(element.tag in {"path", "polygon", "polyline", "circle", "ellipse", "line", "rect", "image"}
               for element in root.iter()):
        raise ValueError("SVG 缺少图形")
    root.set("xmlns", SVG_NS)
    return number, ET.tostring(root, encoding="unicode")
