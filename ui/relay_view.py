"""
Relay Station View Widget.
Renders real-time monitored tables for Square API and AIHub.
Supports provider filtering, exclusion controls, and on-demand test images.
"""

from typing import Dict, Any, List, Optional
import re
import time
from datetime import datetime, timedelta, timezone
from html import escape
from math import isfinite

from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFrame, QStackedWidget, QScrollArea, QGridLayout, QSizePolicy
)
from PyQt5.QtCore import Qt, pyqtSignal, QRect, QRectF, QEvent, QPoint, QTimer
from ui.aihub_model_selector import ReferenceModelCombo
from ui.typography import pixel_font
from ui.provider_rating import ProviderRatingButton
from core.aihub_alerts import iq_role_colors
from core.aihub_automation import COVERAGE_HOURS
from PyQt5.QtGui import QColor, QFont, QPainter, QBrush, QFontMetrics, QPen



from ui.styles import SCROLL_AREA_STYLE as SCROLL_STYLE
from ui.aihub_automation import AUTOMATION_MODE_LABELS, CANDIDATE_POOL_LABELS, RESULT_LABELS
from ui.iq_scores import comparison_text, fingerprint_display, record_status, scores_html
from ui.aihub_probe_controls import evidence_marker, group_role
from core.aihub_client import (effective_multiplier_display, ranked_snapshot, ranking_score, ranking_settings,
                               corrected_input_price, input_price_display, report_comparison_display,
                               report_ratio_mean, select_input_price, RANGES)
from core.aihub_visual_review import INITIAL_SCORE_THRESHOLD, MAP_SCORE_THRESHOLD
from core.metric_colors import METRIC_LABELS, metric_color_hint, metric_color_ranges


def interpolate_color(c1, c2, ratio: float):
    return tuple(int(round(a + (b - a) * ratio)) for a, b in zip(c1, c2))

COLOR_RED = (239, 68, 68)      # #EF4444
COLOR_YELLOW = (245, 158, 11)  # #F59E0B (midpoint)
COLOR_GREEN = (16, 185, 129)   # #10B981

def get_metric_color(val: Optional[float], min_v: float, max_v: float, higher_is_better: bool = True) -> str:
    """
    Compute smooth gradient color between Red, Yellow, and Green.
    - If higher_is_better (Cache, Success Rate):
        val <= min_v -> Red
        val >= max_v -> Green
        min_v < val < max_v -> gradient Red -> Yellow -> Green
    - If not higher_is_better (Multiplier):
        val <= min_v -> Green (0.10 and below)
        val >= max_v -> Red (0.20 and above)
        min_v < val < max_v -> gradient Green -> Yellow -> Red
    """
    if val is None:
        return "#64748B"
    try:
        v = float(val)
    except (ValueError, TypeError):
        return "#64748B"
    if not isfinite(v):
        return "#64748B"

    v = max(min_v, min(max_v, v))
    t = (v - min_v) / (max_v - min_v) if max_v > min_v else 1.0
    if not higher_is_better:
        t = 1.0 - t

    if t <= 0.5:
        rgb = interpolate_color(COLOR_RED, COLOR_YELLOW, t / 0.5)
    else:
        rgb = interpolate_color(COLOR_YELLOW, COLOR_GREEN, (t - 0.5) / 0.5)
    return f"#{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"


def _site_score_display(raw, field: str, source_max: float, divisor: float):
    raw_text = "缺失" if raw is None else str(raw)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        raw_text = f"{raw:g}"
    try:
        value = None if isinstance(raw, bool) else float(raw)
    except (TypeError, ValueError, OverflowError):
        value = None

    if value is not None and isfinite(value) and 0 <= value <= source_max:
        score = value / divisor
        display = f"{score:.2f}".rstrip("0").rstrip(".")
        color = get_metric_color(score, 0, 5, higher_is_better=True)
        if divisor == 1:
            detail = f"显示评分：{display} / 5"
        else:
            detail = f"换算：{raw_text} ÷ {divisor:g} = {display} / 5"
        tooltip = (f"站点字段 {field} 原始值：{raw_text}\n"
                   f"原始范围：0–{source_max:g}\n{detail}")
        return display, color, tooltip

    reason = "字段缺失" if raw is None else "原始值无效或超出范围"
    tooltip = (f"站点字段 {field} 原始值：{raw_text}\n"
               f"有效范围：0–{source_max:g}\n{reason}，显示 —")
    return "—", "#64748B", tooltip


def compact_rate_text(value: str) -> str:
    """Use H for a full percentage while preserving other rate values."""
    parts = []
    for part in str(value).replace("%", "").split("/"):
        text = part.strip()
        try:
            if float(text) == 100:
                text = "H"
        except ValueError:
            pass
        parts.append(text)
    return "/".join(parts)


def main_group_health_color(health, evidence):
    """Return the current main group's health color without using fingerprint confidence."""
    evidence = evidence if isinstance(evidence, dict) else {}
    items = [evidence.get(name) for name in ("fingerprint", "map", "skeleton")]
    if evidence.get("failed") or any(isinstance(item, dict) and item.get("status") == "failed"
                                      for item in items):
        return "#EF4444"
    expires = evidence.get("expires")
    if isinstance(expires, (int, float)) and expires > 0 and time.time() >= expires:
        return "#64748B"
    state = health.get("status") if isinstance(health, dict) else health
    if state is None and any(isinstance(item, dict) and item.get("last_attempt_at") for item in items):
        state = "unknown"
    dated_items = [item for item in items if isinstance(item, dict) and item.get("at")]
    if dated_items and all(isinstance(item.get("expires"), (int, float))
                           and item["expires"] > 0 and time.time() >= item["expires"]
                           for item in dated_items):
        return "#64748B"
    if state == "failed":
        return "#EF4444"
    if state == "passed":
        return "#10B981"
    if state == "partial":
        return "#F59E0B"
    if state in ("unknown", "inconclusive"):
        has_evidence = any(isinstance(item, dict) and
                           (item.get("at") or item.get("last_attempt_at")) for item in items)
        return "#F59E0B" if has_evidence else "#64748B"
    return "#64748B"


def format_multi_gradient_html(val_str: str, min_v: float, max_v: float, higher_is_better: bool = True,
                               *, compact_hundred: bool = False, underline=(), raw_values=None) -> str:
    """Format slash-separated multi-period stats with individually colored values."""
    if not val_str or val_str == "--":
        return "<span style='color: #64748B;'>--</span>"
    parts = val_str.split("/")
    html_parts = []
    slash_html = "<span style='color: #475569;'>/</span>"
    for index, p in enumerate(parts):
        clean_p = p.strip()
        num_str = clean_p.replace("%", "").replace("x", "").strip()
        try:
            num = float(num_str) if raw_values is None or raw_values[index] is None else raw_values[index]
            color = get_metric_color(num, min_v, max_v, higher_is_better)
            display = compact_rate_text(clean_p) if compact_hundred else clean_p
            display = escape(display)
            if index in underline:
                display = f"<u>{display}</u>"
            html_parts.append(f"<span style='color: {color};'>{display}</span>")
        except ValueError:
            html_parts.append(f"<span style='color: #64748B;'>{clean_p}</span>")
    return slash_html.join(html_parts)



class DetectionDot(QWidget):
    """
    Compact circular status dot for AIHub model verification status:
    - passed: emerald green (#10B981)
    - suspected: electric amber orange (#F59E0B)
    - other/none: muted slate gray (#64748B)
    Renders as a clean single circular dot without any background oval.
    Clicking emits clicked(str) to open 24h history timeline.
    """
    clicked = pyqtSignal(str)

    def __init__(self, status: str = "other", tooltip: str = "", size: int = 7, parent=None):
        super().__init__(parent)
        self.status = status
        self._size = size
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        if tooltip:
            self.setToolTip(tooltip)

    def set_status(self, status: str, tooltip: str = ""):
        self.status = status
        if tooltip:
            self.setToolTip(tooltip)
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.status)
            event.accept()
        else:
            super().mousePressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        if self.status == "passed":
            color = QColor("#10B981")
        elif self.status == "suspected":
            color = QColor("#F59E0B")
        elif self.status in ("failed", "wrong", "degraded"):
            color = QColor("#EF4444")
        else:
            color = QColor("#64748B")

        dot_d = max(4.0, float(self._size))
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF((w - dot_d) / 2.0, (h - dot_d) / 2.0, dot_d, dot_d))
        painter.end()


class CandyDot(QWidget):
    """
    Compact circular status dot for AIHub candy question test result (糖果题):
    - correct (通过 / 21): emerald green (#10B981)
    - wrong (未通过 / 非21): rose red (#EF4444)
    - none/empty (无数据): muted slate gray (#64748B)
    Renders as a circular dot matching DetectionDot.
    Clicking emits clicked(str) to open 24h history timeline.
    """
    clicked = pyqtSignal(str)

    def __init__(self, status: str = "none", label: str = "--", scale: float = 1.0, tooltip: str = "", size: int = 7, parent=None):
        super().__init__(parent)
        self.scale = max(0.5, float(scale))
        self.status = status
        self.label = label
        self._size = size
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        if tooltip:
            self.setToolTip(tooltip)

    def set_data(self, status: str, label: str = "--", tooltip: str = ""):
        self.status = status
        self.label = label
        if tooltip:
            self.setToolTip(tooltip)
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.status)
            event.accept()
        else:
            super().mousePressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        if self.status == "correct":
            color = QColor("#10B981")
        elif self.status == "wrong":
            color = QColor("#EF4444")
        else:
            color = QColor("#64748B")

        dot_d = max(4.0, float(self._size))
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF((w - dot_d) / 2.0, (h - dot_d) / 2.0, dot_d, dot_d))
        painter.end()


class DetectionStatusGrid(QWidget):
    """Four checks in reading order, sharing one link to quality history."""

    clicked = pyqtSignal(str)
    legend = "左上：模型检测 · 右上：糖果答案\n左下：官网图片审核 · 右下：地图与骨架检测"

    def __init__(self, size=6, parent=None, clickable=True):
        super().__init__(parent)
        self._size = size
        self._gap = max(2, round(size / 3))
        self._clickable = clickable
        extent = 2 * size + self._gap
        self.setFixedSize(extent, extent)
        if clickable:
            self.setCursor(Qt.PointingHandCursor)
        self.set_provider({}, {})

    def set_provider(self, provider, records):
        record = records.get(str(provider.get("group_id")))
        result = record.get("grid_status", record.get("status")) if record else None
        local_status = result if result in ("passed", "failed") else "suspected" if result else "other"
        self.statuses = (
            provider.get("detection_status"),
            provider.get("candy_status"),
            provider.get("image_verification_status"),
            local_status,
        )
        result_label = RESULT_LABELS.get(result, RESULT_LABELS["unknown"])[0] if result else "暂无有效检测"
        model = f" · {record['model']}" if record and record.get("model") else ""
        if record and record.get("finished"):
            if record.get("payload_archived_at"):
                result_label = "已归档"
            elif not result:
                result_label = "暂无有效检测"
            finished = datetime.fromtimestamp(record["finished"], timezone(timedelta(hours=8)))
            model += f" · {finished:%m-%d %H:%M} 完成（北京时间）"
        coverage = " · 已超过复测周期" if record and record.get("coverage_due") else ""
        tips = [
            provider.get("detection_tip") or "模型检测 · 暂无记录",
            provider.get("candy_tip") or "糖果答案 · 暂无记录",
            provider.get("image_verification_tip") or "官网图片审核 · 暂无记录",
            f"地图与骨架检测 · {result_label}{model}{coverage}\n本组最近完成的检测，包含所有绘图模型。覆盖周期 {COVERAGE_HOURS} 小时，切组另验有效期。",
        ]
        if self._clickable:
            tips.append("点击查看质量历史")
        self.setToolTip(self.legend + "\n\n" + "\n".join(tips))
        self.setAccessibleName("；".join(tips[:4]))
        self.update()

    def mousePressEvent(self, event):
        if self._clickable and event.button() == Qt.LeftButton:
            self.clicked.emit("dual")
            event.accept()
        else:
            super().mousePressEvent(event)

    def paintEvent(self, event):
        colors = {
            "passed": "#10B981", "correct": "#10B981", "suspected": "#F59E0B",
            "failed": "#EF4444", "wrong": "#EF4444", "degraded": "#EF4444",
        }
        painter = QPainter(self)
        step = self._size + self._gap
        left = (self.width() - self._size - step) // 2
        for index, status in enumerate(self.statuses):
            painter.fillRect(QRect(left + (index % 2) * step, (index // 2) * step,
                                   self._size, self._size), QColor(colors.get(status, "#64748B")))
        painter.end()


# Backward compatibility alias
CandyBadge = CandyDot


class ReviewDot(QWidget):
    """
    Compact circular status dot for codex-auto-review support (审阅):
    - True (支持 / 绿点): emerald green (#10B981)
    - False (不支持 / 红点): rose red (#EF4444)
    Renders as a clean circular dot matching DetectionDot & CandyDot.
    """
    def __init__(self, supported: bool = False, scale: float = 1.0, tooltip: str = "", size: int = 7, parent=None):
        super().__init__(parent)
        self.scale = max(0.5, float(scale))
        self.supported = supported
        self._size = size
        self.setFixedSize(size, size)
        if tooltip:
            self.setToolTip(tooltip)

    def set_supported(self, supported: bool, tooltip: str = ""):
        self.supported = supported
        if tooltip:
            self.setToolTip(tooltip)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        color = QColor("#10B981") if self.supported else QColor("#EF4444")
        dot_d = max(4.0, float(self._size))
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF((w - dot_d) / 2.0, (h - dot_d) / 2.0, dot_d, dot_d))
        painter.end()


class ProviderNameLabel(QWidget):
    """
    Renders provider index + code (bold whitish) and optional public detail (grey subtext).
    Uses a compact 2-line vertical layout when detail is present, ensuring detail is always
    cleanly visible and never clipped horizontally by the code name.
    """
    def __init__(self, code: str, detail: str = "", scale: float = 1.0, parent=None):
        super().__init__(parent)
        self.code = code
        self.detail = detail
        self.featured = False
        self.fingerprint_icon = ""
        self.fingerprint_time = None
        self.group_role = ""
        self.group_health_color = "#64748B"
        self.group_evidence = {}
        self.group_fingerprint_marker = ""
        self.group_fingerprint_color = "#F59E0B"
        self.provider_tip = ""
        self.scale = max(0.5, float(scale))
        self._init_fonts()
        self.setCursor(Qt.PointingHandCursor)

    def _init_fonts(self):
        code_px = max(6, int(round(9.0 * self.scale)))
        det_px = max(5, int(round(8.0 * self.scale)))
        self.code_font = QFont("Segoe UI")
        self.code_font.setPixelSize(code_px)
        self.code_font.setBold(True)
        self.det_font = QFont("Segoe UI")
        self.det_font.setPixelSize(det_px)

    def set_scale(self, scale: float):
        self.scale = max(0.5, float(scale))
        self._init_fonts()
        self.update()

    def set_fingerprint(self, record, reference):
        icon, color, text = fingerprint_display(record)
        self.fingerprint_time = None
        if record and record.get("fingerprint"):
            evidence = record["fingerprint"]
            model = evidence.get("requested_model") or record.get("model")
            text += f" · 请求 {model or '未知'}"
            at = evidence.get("sampled_at") or record.get("finished") or record.get("started")
            if type(at) in (int, float) and 0 < at <= time.time():
                self.fingerprint_time = at
                text += datetime.fromtimestamp(at, timezone(timedelta(hours=8))).strftime(" · %m-%d %H:%M 北京时间")
            if reference and reference != model:
                icon, color = "–", "#64748B"
                text = "当前指纹模型未测，上轮 " + text
        self.fingerprint_icon = icon
        self.fingerprint_color = color
        self.setToolTip(f"Dubias 指纹 · {text}\n括号内为参考库内置信度\n" + self.provider_tip)
        self.setAccessibleName(f"{self.code} · 指纹 {text}")
        self.update()

    def set_group_evidence(self, role, evidence):
        self.group_role = role or ""
        self.group_evidence = evidence if isinstance(evidence, dict) else {}
        self.group_health_color = main_group_health_color(
            getattr(self, "main_group_health", None), self.group_evidence)
        lines = []
        for key, label in (("fingerprint", "指纹"), ("map", "地图"), ("skeleton", "骨架")):
            if key not in self.group_evidence:
                if key == "fingerprint":
                    self.group_fingerprint_marker = ""
                continue
            item = self.group_evidence[key]
            is_current_fingerprint = (key == "fingerprint" and isinstance(item, dict)
                                      and item.get("status") in ("passed", "failed", "unknown")
                                      and "valid" in item)
            if key == "fingerprint" and not is_current_fingerprint:
                self.group_fingerprint_marker = ""
                lines.append(f"{label} {self.fingerprint_icon or '?'} · 保留历史指纹记录")
                continue
            marker, color, details = evidence_marker(item)
            lines.append(f"{label} {marker} · {details}")
            if key == "fingerprint":
                at = item.get("at")
                if isinstance(at, (int, float)) and at > 0:
                    self.group_fingerprint_marker = marker.split()[0]
                    self.fingerprint_time = at
                else:
                    self.group_fingerprint_marker = marker.split()[0]
                self.group_fingerprint_color = color
                self.fingerprint_icon = marker.split()[0]
        for key, label in (("eligible", "资格"), ("temporary", "临时"),
                           ("failed", "失败"), ("recent", "近期")):
            if key in self.group_evidence:
                lines.append(f"{label} {self.group_evidence[key]}")
        role_text = {"main": "主组", "standby": "备用组", "temporary": "临时组"}.get(role, "")
        if role_text:
            lines.insert(0, role_text)
        if lines:
            self.setToolTip("\n".join(lines) + "\n" + self.provider_tip)
        self.update()

    def fingerprint_marker(self):
        if not self.fingerprint_time or self.fingerprint_icon == "–":
            return self.fingerprint_icon
        hours = max(0, time.time() - self.fingerprint_time) / 3600
        age = f"{hours:.1f}" if hours < 10 else str(int(hours))
        return f"{self.fingerprint_icon}{age}h"

    def set_data(self, code: str, detail: str = "", featured: bool = False):
        if self.code != code or self.detail != detail or self.featured != featured:
            self.code = code
            self.detail = detail
            self.featured = featured
            self.update()

    def paintEvent(self, event):
        try:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setClipRect(self.rect())

            avail_w = max(10, self.width() - 2)
            fm_code = QFontMetrics(self.code_font)
            is_off = "[下架]" in self.code
            name_color = QColor("#94A3B8") if is_off else QColor("#FBBF24" if self.featured else "#CBD5E1")
            marker = self.fingerprint_marker()
            if self.group_fingerprint_marker:
                marker = self.group_fingerprint_marker
                if self.fingerprint_time:
                    age_hours = max(0, time.time() - self.fingerprint_time) / 3600
                    age_text = f"{age_hours:.1f}" if age_hours < 10 else str(int(age_hours))
                    marker += age_text + "h"
            marker_font = self.det_font if self.fingerprint_time else self.code_font
            icon_width = QFontMetrics(marker_font).horizontalAdvance(marker) + 4 if marker else 0
            elided_code = fm_code.elidedText(self.code, Qt.ElideRight, max(1, avail_w - icon_width))
            y_code = (fm_code.ascent() + 2 if self.detail else
                      (self.height() + fm_code.ascent() - fm_code.descent()) // 2)
            painter.setFont(self.code_font)
            painter.setPen(name_color)
            painter.drawText(0, y_code, elided_code)
            if self.fingerprint_icon or self.group_fingerprint_marker:
                painter.setFont(marker_font)
                painter.setPen(QColor(self.group_fingerprint_color if self.group_fingerprint_marker
                                      else self.fingerprint_color))
                painter.drawText(QRect(fm_code.horizontalAdvance(elided_code), y_code - fm_code.ascent(),
                                       icon_width, fm_code.height()), Qt.AlignCenter, marker)
            if self.group_role:
                role_pen = QPen(QColor({"main": self.group_health_color, "standby": "#CBD5E1",
                                        "temporary": "#F59E0B"}.get(self.group_role, "#CBD5E1")))
                role_pen.setWidth(1)
                role_pen.setStyle(Qt.DashLine if self.group_role == "temporary" else Qt.SolidLine)
                painter.setPen(role_pen)
                name_width = min(avail_w, fm_code.horizontalAdvance(elided_code))
                underline_y = y_code + 2
                painter.drawLine(0, underline_y, name_width, underline_y)
                if self.group_role == "main":
                    painter.drawLine(0, underline_y + 2, name_width, underline_y + 2)
            if self.detail:

                painter.setFont(self.det_font)
                painter.setPen(QColor("#EF4444") if is_off else QColor("#64748B"))
                fm_det = QFontMetrics(self.det_font)
                disp_det = "[官方大厅已下架]" if is_off else self.detail
                elided_det = fm_det.elidedText(disp_det, Qt.ElideRight, avail_w)
                y_det = self.height() - fm_det.descent() - 2
                painter.drawText(0, y_det, elided_det)
            painter.end()
        except Exception:
            pass


class SuccessRateBarWidget(QWidget):
    """
    Renders benchmark success rate sparkline:
    Vertical rounded pill bars followed by percentage text (e.g. 100.0% or 83.7%).
    Supports dynamic hourly time-series slices matching Square official website.
    """

    def __init__(self, count: int = 8, success_rate: Optional[float] = None, series: Optional[List[Dict[str, Any]]] = None, parent=None, scale: float = 1.0):
        super().__init__(parent)
        self.scale = max(0.5, float(scale))
        self.bar_count = max(4, min(count, 8))
        self.set_data(success_rate, series)
        self.setFixedHeight(max(10, round(14 * self.scale)))
        self.setFixedWidth(max(44, int(round(52 * self.scale))))
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    @staticmethod
    def valid_rate(value):
        if isinstance(value, bool):
            return None
        try:
            rate = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return rate if 0 <= rate <= 100 else None

    @property
    def rate_text(self):
        return f"{self.rate:.1f}%" if self.rate is not None else "—"

    def set_data(self, rate: Optional[float], series: Optional[List[Dict[str, Any]]] = None):
        self.rate = self.valid_rate(rate)
        self.series = []
        for point in series or []:
            if isinstance(point, dict):
                value = self.valid_rate(point.get("success_rate"))
                if value is not None:
                    self.series.append({**point, "success_rate": value})
        self.setAccessibleName("成功率")
        self.setAccessibleDescription(self.rate_text)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        bar_w = 1.0
        bar_h = 7.5
        gap = 0.5
        y = (self.height() - bar_h) / 2.0

        emerald = QColor("#10B981")
        amber = QColor("#F59E0B")
        rose = QColor("#EF4444")

        x = 0.5
        if self.series:
            # Draw real historical time slices (last 6 points)
            pts = self.series[-6:]
            for pt in pts:
                sr = pt["success_rate"]
                if sr >= 99.0:
                    painter.setBrush(QBrush(emerald))
                elif sr >= 75.0:
                    painter.setBrush(QBrush(amber))
                else:
                    painter.setBrush(QBrush(rose))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(QRectF(x, y, bar_w, bar_h), 0.5, 0.5)
                x += bar_w + gap
        elif self.rate is not None:
            has_fail = self.rate < 99.0
            is_bad = self.rate < 75.0
            for i in range(self.bar_count):
                if is_bad:
                    painter.setBrush(QBrush(rose if i % 2 == 0 else amber))
                elif has_fail and i == self.bar_count - 2:
                    painter.setBrush(QBrush(amber))
                else:
                    painter.setBrush(QBrush(emerald))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(QRectF(x, y, bar_w, bar_h), 0.5, 0.5)
                x += bar_w + gap

        # Percentage text
        x += 1.5
        if self.rate is None:
            text_color = QColor("#64748B")
        else:
            text_color = rose if self.rate < 75.0 else (amber if self.rate < 99.0 else emerald)
        painter.setPen(text_color)
        font = pixel_font("Segoe UI", max(5, int(round(9 * self.scale))), QFont.Bold)
        painter.setFont(font)

        text = self.rate_text
        rect = QRectF(x, 0, self.width() - x, self.height())
        painter.drawText(rect, Qt.AlignLeft | Qt.AlignVCenter, text)
        painter.end()



class FrozenLeftScrollArea(QScrollArea):
    """
    Pinned left-column scroll area for AIHub table.
    Hides scrollbars and forwards mouse wheel vertical scrolling to the right scroll area.
    """
    def __init__(self, target_scroll: Optional[QScrollArea] = None, parent=None):
        super().__init__(parent)
        self.target_scroll = target_scroll

    def set_target_scroll(self, target_scroll: QScrollArea):
        self.target_scroll = target_scroll

    def wheelEvent(self, event):
        if self.target_scroll:
            delta = event.angleDelta().y()
            bar = self.target_scroll.verticalScrollBar()
            if bar:
                step = bar.singleStep() or 20
                num_steps = delta / 120.0
                bar.setValue(int(round(bar.value() - num_steps * step * 2)))
                event.accept()
                return
        super().wheelEvent(event)


class MetricGridContent(QWidget):
    """Draw subtle separators in the gaps without intercepting table clicks."""

    def __init__(self, vertical=True):
        super().__init__()
        self.vertical_lines = vertical

    def paintEvent(self, event):
        super().paintEvent(event)
        grid = self.layout()
        if grid is None:
            return
        columns, rows = {}, {}
        for index in range(grid.count()):
            item = grid.itemAt(index)
            widget = item.widget()
            row, column, row_span, column_span = grid.getItemPosition(index)
            if widget is None or widget.isHidden() or row_span != 1 or column_span != 1:
                continue
            rect = widget.geometry()
            columns[column] = max(columns.get(column, 0), rect.right())
            rows[row] = max(rows.get(row, 0), rect.bottom())
        if not columns:
            return
        painter = QPainter(self)
        painter.setPen(QPen(QColor("#343B46"), 1))
        right = max(columns.values()) + 1
        bottom = max(rows.values()) + 1
        if self.vertical_lines:
            for column in sorted(columns)[:-1]:
                x = columns[column] + 1
                painter.setPen(QPen(QColor("#475569" if column == 1 else "#343B46"), 1))
                painter.drawLine(x, 0, x, max(0, bottom - 1))
            painter.setPen(QPen(QColor("#343B46"), 1))
        for y in rows.values():
            painter.drawLine(0, y + 1, right, y + 1)


class RelayStationView(QWidget):
    """Component for displaying Square API & AIHub live stats in expanded mode."""

    filter_dialog_requested = pyqtSignal()
    square_changes_requested = pyqtSignal()
    aihub_filter_requested = pyqtSignal()
    automation_history_requested = pyqtSignal()
    automation_settings_requested = pyqtSignal()
    history_timeline_requested = pyqtSignal(str, str)  # emits (provider_code, dimension)
    refresh_requested = pyqtSignal()

    def __init__(self, parent=None, scale: float = 1.0, *, config=None):
        super().__init__(parent)
        self.config = config
        self.scale = max(0.5, float(scale))
        self.current_tab = 0
        self._square_data: Dict[str, Any] = {}
        self._aihub_data: Dict[str, Any] = {}
        self._show_input_prices = True
        self._sq_rows: List[Dict[str, Any]] = []
        self._aihub_rows: List[Dict[str, Any]] = []
        self._provider_tests = {}
        self._recent_fingerprints = {}
        self._fingerprint_timer = QTimer(self)
        self._fingerprint_timer.timeout.connect(self._refresh_fingerprint_ages)
        self._fingerprint_timer.start(60000)
        self._metric_color_ranges = metric_color_ranges()
        self.sq_empty_lbl = None
        self.aihub_empty_lbl = None
        self.aihub_empty_left = None
        self.init_ui()

    def _clear_sq_rows(self):
        if self.sq_empty_lbl is not None:
            try:
                self.sq_empty_lbl.hide()
                self.sq_empty_lbl.setParent(None)
                self.sq_empty_lbl.deleteLater()
            except RuntimeError:
                pass
            self.sq_empty_lbl = None
        if hasattr(self, "sq_grid") and self.sq_grid:
            for i in reversed(range(self.sq_grid.count())):
                item = self.sq_grid.itemAt(i)
                if item:
                    row, col, rspan, cspan = self.sq_grid.getItemPosition(i)
                    if row > 0:
                        w = item.widget()
                        self.sq_grid.removeItem(item)
                        if w:
                            try:
                                w.hide()
                                w.setParent(None)
                                w.deleteLater()
                            except RuntimeError:
                                pass
        self._sq_rows.clear()

    def _clear_aihub_rows(self):
        for attr in ("aihub_empty_lbl", "aihub_empty_left"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
                except RuntimeError:
                    pass
                setattr(self, attr, None)
        for grid in (getattr(self, "aihub_grid_left", None), getattr(self, "aihub_grid_right", None)):
            if grid is not None:
                while grid.count():
                    item = grid.takeAt(0)
                    w = item.widget()
                    if w:
                        try:
                            w.hide()
                            w.setParent(None)
                            w.deleteLater()
                        except RuntimeError:
                            pass
        self._aihub_rows.clear()

    def set_metric_color_ranges(self, value):
        ranges = metric_color_ranges(value)
        if ranges == self._metric_color_ranges:
            return
        self._metric_color_ranges = ranges
        self._update_metric_color_headers()
        if self._aihub_data:
            self.update_aihub_data(self._aihub_data)

    def _update_metric_color_headers(self):
        for column, key in enumerate(("multiplier", "cache", "success", "average", "tps"), 1):
            header = self.aihub_header_grid_right.itemAtPosition(0, column).widget()
            description = (f"{METRIC_LABELS[key]} · 1h / 6h / 24h / 7d 官方统计\n"
                           + metric_color_hint(key, self._metric_color_ranges[key]))
            if key == "multiplier":
                title = "真实价格" if self._show_input_prices else "真实倍率"
                header.setText(f"{title}\n(1/6h|1/7d)")
                if self._show_input_prices:
                    description = ("校正后真实价格 · 上游币种/百万输入 Token\n"
                                   + metric_color_hint("price", self._metric_color_ranges["price"])
                                   + "\n点击切换至真实倍率")
                else:
                    description += "\n点击切换至真实价格"
            elif key == "tps":
                description += "\n单位 tokens/s，跟随当前参考模型，缺少数据的时间窗显示 --"
            elif key == "average":
                description += "\n官网用户首字延迟（TTFT），单位秒，保留两位有效数字，缺少数据的时间窗显示 --"
            elif key in ("cache", "success"):
                description += "\nH 表示 100%"
            header.setToolTip(description)

    def _aihub_left_column_widths(self):
        font_size = max(6, round(9 * self.scale))
        metrics = QFontMetrics(pixel_font("Segoe UI", font_size, QFont.Bold))
        compact = max(metrics.horizontalAdvance(title) for title in ("评价", "检测"))
        dot_size = max(5, round(6 * self.scale))
        grid_width = 2 * dot_size + max(2, round(dot_size / 3))
        return [max(compact, dot_size + 4), max(compact, grid_width), max(72, round(98 * self.scale))]

    def _toggle_input_prices(self):
        self._show_input_prices = not self._show_input_prices
        self._update_metric_color_headers()
        if self._aihub_data:
            self.update_aihub_data(self._aihub_data)

    def _aihub_column_widths(self):
        titles = ("倍率", "真实倍率\n(1/6h|1/7d)", "缓存率", "成功率", "TTFT", "TPS", "审阅",
                  "热度", "评分", "参考\n缓存率")
        header_metrics = QFontMetrics(pixel_font("Segoe UI", max(6, round(9 * self.scale)), QFont.Bold))
        data_metrics = QFontMetrics(pixel_font("Segoe UI", max(6, round(9 * self.scale)), QFont.Bold))
        title_metrics = QFontMetrics(pixel_font("Segoe UI", max(7, round(10 * self.scale)), QFont.Bold))
        padding = [max(4, round(5 * self.scale))] * 2 + [max(2, round(2 * self.scale))] * 8
        widths = [max(header_metrics.horizontalAdvance(line) for line in title.splitlines()) + padding[column]
                  for column, title in enumerate(titles)]
        providers = self._aihub_data.get("monitored_providers") or self._aihub_data.get("top_groups") or []
        for provider in providers:
            values = (provider.get("multiplier_str") or "--",
                      input_price_display(provider) if self._show_input_prices else
                      "/".join(effective_multiplier_display(provider)[0]),
                      provider.get("cache_hit_multi_str") or f"{provider.get('cache_hit_rate', '-')}/--/--/--",
                      provider.get("success_rate_multi_str") or "--/--/--/--",
                      provider.get("average_duration_multi_str") or "--/--/--/--", self._aihub_tps_text(provider), "",
                      _site_score_display(provider.get("popularity"), "popularity", 100, 20)[0],
                      _site_score_display(provider.get("stars"), "stars", 5, 1)[0],
                      str(provider.get("reference_cache_hit_rate") or "--"))
            for column, value in enumerate(values):
                metrics = title_metrics if column == 0 else data_metrics
                display = compact_rate_text(value) if column in (2, 3, 9) else str(value).replace("%", "")
                widths[column] = max(widths[column], metrics.horizontalAdvance(display) + padding[column])
        return widths

    @staticmethod
    def _aihub_tps_text(provider):
        if provider.get("tps_multi_str"):
            return provider["tps_multi_str"]
        try:
            value = float(str(provider.get("tps_str") or "--").removesuffix(" t/s"))
            first = f"{value:.0f}" if isfinite(value) and value >= 0 else "--"
        except (ValueError, OverflowError):
            first = "--"
        return f"{first}/--/--/--"

    def set_scale(self, scale: float):
        """Update scale and re-render header and tables."""
        self.scale = max(0.5, float(scale))
        self._apply_header_styles()
        self._style_automation_status()
        self._clear_sq_rows()
        self._clear_aihub_rows()
        hdr_row_h = max(24, int(round(28 * self.scale)))
        left_w = sum(self._aihub_left_column_widths()) + max(6, round(6 * self.scale))
        right_col_widths = self._aihub_column_widths()
        right_w = sum(right_col_widths) + 3 + len(right_col_widths) - 1
        if hasattr(self, "sq_scroll"):
            self.sq_scroll.setMinimumHeight(0)
        if hasattr(self, "aihub_table_container"):
            self.aihub_table_container.setMinimumHeight(0)
        if hasattr(self, "aihub_left_container"):
            self.aihub_left_container.setFixedWidth(left_w)
            self.aihub_left_container.setMinimumHeight(0)
        if hasattr(self, "aihub_header_left"):
            self.aihub_header_left.setFixedHeight(hdr_row_h)
            self.aihub_header_left.setFixedWidth(left_w)
        if hasattr(self, "aihub_scroll_left"):
            self.aihub_scroll_left.setFixedWidth(left_w)
            self.aihub_scroll_left.setMinimumHeight(0)
        if hasattr(self, "aihub_scroll_content_left"):
            self.aihub_scroll_content_left.setFixedWidth(left_w)
        if hasattr(self, "aihub_sep"):
            self.aihub_sep.setMinimumHeight(0)
        if hasattr(self, "aihub_right_container"):
            self.aihub_right_container.setMinimumHeight(0)
        if hasattr(self, "aihub_header_scroll_right"):
            self.aihub_header_scroll_right.setFixedHeight(hdr_row_h)
        if hasattr(self, "aihub_header_content_right"):
            self.aihub_header_content_right.setMinimumWidth(right_w)
        if hasattr(self, "aihub_scroll_right"):
            self.aihub_scroll_right.setMinimumHeight(0)
        if hasattr(self, "aihub_scroll"):
            self.aihub_scroll.setMinimumHeight(0)
        if hasattr(self, "aihub_scroll_content_right"):
            self.aihub_scroll_content_right.setMinimumWidth(right_w)

        # Safely clear and rebuild permanent headers on zoom/scale change
        header_grids = [self.sq_grid]
        if hasattr(self, "aihub_header_grid_left") and self.aihub_header_grid_left:
            header_grids.append(self.aihub_header_grid_left)
        if hasattr(self, "aihub_header_grid_right") and self.aihub_header_grid_right:
            header_grids.append(self.aihub_header_grid_right)
        for grid in header_grids:
            for i in reversed(range(grid.count())):
                item = grid.itemAt(i)
                if item and item.widget():
                    w = item.widget()
                    grid.removeItem(item)
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
        self._init_square_headers()
        self._init_aihub_headers()

        if self._square_data:
            self.update_square_data(self._square_data)
        if self._aihub_data:
            self.update_aihub_data(self._aihub_data)

    def _apply_header_styles(self):
        title_fs = max(7, int(round(10 * self.scale)))
        self.title_lbl.setStyleSheet(f"font-size: {title_fs}px; font-weight: 700; color: #E2E8F0;")
        tab_h = max(16, int(round(20 * self.scale)))
        self.btn_square.setFixedHeight(tab_h)
        self.btn_aihub.setFixedHeight(tab_h)
        btn_sz = max(16, int(round(20 * self.scale)))
        self.btn_refresh.setFixedSize(btn_sz, btn_sz)
        for name, base in (
            ("btn_square", 9), ("btn_aihub", 9), ("btn_refresh", 11),
            ("sq_status_lbl", 10), ("aihub_title_lbl", 10), ("aihub_status_lbl", 8),
            ("btn_sq_filter", 8), ("btn_aihub_filter", 8),
            ("btn_aihub_history", 8), ("btn_aihub_rank", 8),
        ):
            control = getattr(self, name, None)
            if control is not None:
                style = re.sub(r"font-size:\s*[\d.]+px;", f"font-size: {max(6, round(base * self.scale))}px;", control.styleSheet())
                if name in ("btn_square", "btn_aihub"):
                    style = re.sub(r"min-width:\s*[\d.]+px;", f"min-width: {round(44 * self.scale)}px;", style)
                control.setStyleSheet(style)
        if hasattr(self, "aihub_model_combo"):
            self.aihub_model_combo.set_leaderboard_scale(self.scale)
        self.card.layout().setContentsMargins(round(6 * self.scale), round(5 * self.scale), round(6 * self.scale), round(5 * self.scale))
        self.card.layout().setSpacing(max(2, round(5 * self.scale)))

    def init_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # Main Card container
        self.card = QFrame(self)
        self.card.setProperty("class", "CardSection")
        self.card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(6, 5, 6, 5)
        card_layout.setSpacing(5)

        # 1. Header with Tab Toggle
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)

        title_fs = max(7, int(round(10 * self.scale)))
        self.title_lbl = QLabel("中转站")
        self.title_lbl.setStyleSheet(f"font-size: {title_fs}px; font-weight: 700; color: #E2E8F0;")

        tab_h = max(16, int(round(20 * self.scale)))
        # Tab Buttons
        self.btn_square = QPushButton("Square")
        self.btn_square.setCheckable(True)
        self.btn_square.setChecked(False)
        self.btn_square.setCursor(Qt.PointingHandCursor)
        self.btn_square.setFixedHeight(tab_h)

        self.btn_aihub = QPushButton("AIHub")
        self.btn_aihub.setCheckable(True)
        self.btn_aihub.setChecked(True)
        self.btn_aihub.setCursor(Qt.PointingHandCursor)
        self.btn_aihub.setFixedHeight(tab_h)

        btn_sz = max(16, int(round(20 * self.scale)))
        self.btn_refresh = QPushButton("🔄")
        self.btn_refresh.setFixedSize(btn_sz, btn_sz)
        self.btn_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_refresh.setToolTip("刷新中转站数据")
        self.btn_refresh.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                font-size: 11px;
                color: #64748B;
            }
            QPushButton:hover {
                color: #38BDF8;
            }
        """)
        self.btn_refresh.clicked.connect(self.refresh_requested.emit)

        tab_btn_style = """
            QPushButton {
                background: rgba(255, 255, 255, 0.05);
                color: #94A3B8;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 4px;
                padding: 1px 5px;
                font-size: 9px;
                font-weight: 600;
                min-width: 44px;
            }
            QPushButton:hover {
                background: rgba(255, 255, 255, 0.1);
                color: #F8FAFC;
            }
            QPushButton:checked {
                background: rgba(59, 130, 246, 0.25);
                border-color: #3B82F6;
                color: #60A5FA;
            }
        """
        self.btn_square.setStyleSheet(tab_btn_style)
        self.btn_aihub.setStyleSheet(tab_btn_style)

        self.btn_square.clicked.connect(lambda: self.switch_tab(1))
        self.btn_aihub.clicked.connect(lambda: self.switch_tab(0))

        header.addWidget(self.title_lbl)
        header.addStretch()
        header.addWidget(self.btn_aihub)
        header.addWidget(self.btn_square)
        header.addWidget(self.btn_refresh)
        card_layout.addLayout(header)

        # Divider
        div = QFrame(self.card)
        div.setFrameShape(QFrame.HLine)
        div.setStyleSheet("background-color: rgba(255, 255, 255, 0.05); height: 1px; border: none;")
        card_layout.addWidget(div)

        # 2. Stacked Content (AIHub vs Square API)
        self.stack = QStackedWidget(self.card)

        # Panel 0: AIHub
        self.aihub_panel = QWidget(self.stack)
        self.init_aihub_panel()
        self.stack.addWidget(self.aihub_panel)

        # Panel 1: Square API
        self.square_panel = QWidget()
        self.init_square_panel()
        self.stack.addWidget(self.square_panel)

        card_layout.addWidget(self.stack)
        main_layout.addWidget(self.card)
        self._apply_header_styles()

    def init_square_panel(self):
        p_layout = QVBoxLayout(self.square_panel)
        p_layout.setContentsMargins(0, 1, 0, 1)
        p_layout.setSpacing(4)

        # Sub-header with Filter Button
        sub_hdr = QHBoxLayout()
        self.sq_status_lbl = QLabel("🟢 Square (实时监控)")
        self.sq_status_lbl.setStyleSheet("font-size: 10px; font-weight: 600; color: #10B981;")

        self.btn_sq_filter = QPushButton("⚙ 勾选")
        self.btn_sq_filter.setCursor(Qt.PointingHandCursor)
        self.btn_sq_filter.setToolTip("手动勾选想要监控的分组与模型")
        self.btn_sq_filter.setStyleSheet("""
            QPushButton {
                background: rgba(59, 130, 246, 0.15);
                border: 1px solid rgba(59, 130, 246, 0.35);
                border-radius: 3px;
                color: #60A5FA;
                font-size: 8px;
                font-weight: 600;
                padding: 1px 4px;
            }
            QPushButton:hover {
                background: rgba(59, 130, 246, 0.28);
                color: #93C5FD;
            }
        """)
        self.btn_sq_filter.clicked.connect(self.filter_dialog_requested.emit)
        self.btn_sq_changes = QPushButton("倍率记录")
        self.btn_sq_changes.setStyleSheet(self.btn_sq_filter.styleSheet())
        self.btn_sq_changes.setCursor(Qt.PointingHandCursor)
        self.btn_sq_changes.clicked.connect(self.square_changes_requested.emit)

        sub_hdr.setSpacing(6)
        sub_hdr.addWidget(self.sq_status_lbl)
        sub_hdr.addStretch()
        sub_hdr.addWidget(self.btn_sq_changes)
        sub_hdr.addWidget(self.btn_sq_filter)
        p_layout.addLayout(sub_hdr)

        # Scroll Area for Square Monitored Rows
        self.sq_scroll = QScrollArea()
        self.sq_scroll.setWidgetResizable(True)
        self.sq_scroll.setMinimumHeight(0)
        self.sq_scroll.setStyleSheet(SCROLL_STYLE)
        self.sq_scroll.viewport().setStyleSheet("background-color: #171C25; border: none;")
        self.sq_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.sq_scroll_content = QWidget()
        self.sq_scroll_content.setStyleSheet("background-color: #171C25;")
        self.sq_grid = QGridLayout(self.sq_scroll_content)
        self.sq_grid.setContentsMargins(1, 1, 2, 1)
        self.sq_grid.setHorizontalSpacing(3)
        self.sq_grid.setVerticalSpacing(2)
        self.sq_grid.setAlignment(Qt.AlignTop)
        self.sq_scroll.setWidget(self.sq_scroll_content)
        p_layout.addWidget(self.sq_scroll, 1)
        self._init_square_headers()

    def _edit_aihub_ranking(self):
        from ui.aihub_ranking import RankingDialog
        dialog = RankingDialog(self.config, self)
        if dialog.exec_() and self._aihub_data:
            self.update_aihub_data(self._aihub_data)
        dialog.deleteLater()

    def init_aihub_panel(self):
        p_layout = QVBoxLayout(self.aihub_panel)
        p_layout.setContentsMargins(0, 1, 0, 1)
        p_layout.setSpacing(4)

        # Sub-header with Filter Button (NO balance display per user request)
        sub_hdr = QHBoxLayout()
        self.aihub_title_lbl = QLabel("🟢 AIHub 实测")
        self.aihub_title_lbl.setTextFormat(Qt.PlainText)
        self.aihub_title_lbl.setStyleSheet("font-size: 10px; font-weight: 700; color: #10B981;")
        self.aihub_model_combo = ReferenceModelCombo(self.config, self.aihub_panel, leaderboard=True)
        self.aihub_model_combo.setAccessibleName("AIHub 榜单参考模型")
        self.aihub_model_combo.set_leaderboard_scale(self.scale)

        self.btn_aihub_filter = QPushButton("⚙ 勾选")
        self.btn_aihub_filter.setCursor(Qt.PointingHandCursor)
        self.btn_aihub_filter.setToolTip("筛选供应商，管理精选池和剔除名单")
        self.btn_aihub_filter.setStyleSheet("""
            QPushButton {
                background: rgba(16, 185, 129, 0.15);
                border: 1px solid rgba(16, 185, 129, 0.35);
                border-radius: 3px;
                color: #34D399;
                font-size: 8px;
                font-weight: 600;
                padding: 1px 4px;
            }
            QPushButton:hover {
                background: rgba(16, 185, 129, 0.28);
                color: #6EE7B7;
            }
        """)
        self.btn_aihub_filter.clicked.connect(self.aihub_filter_requested.emit)

        self.btn_aihub_history = QPushButton("📊 历史")
        self.btn_aihub_history.setCursor(Qt.PointingHandCursor)
        self.btn_aihub_history.setToolTip("查看 AIHub 探针检测与糖果题 24h 历史时序图")
        self.btn_aihub_history.setStyleSheet("""
            QPushButton {
                background: rgba(56, 189, 248, 0.15);
                border: 1px solid rgba(56, 189, 248, 0.35);
                border-radius: 3px;
                color: #38BDF8;
                font-size: 8px;
                font-weight: 600;
                padding: 1px 4px;
            }
            QPushButton:hover {
                background: rgba(56, 189, 248, 0.28);
                color: #7DD3FC;
            }
        """)
        self.btn_aihub_history.clicked.connect(lambda: self.history_timeline_requested.emit("", "dual"))

        self.btn_aihub_rank = QPushButton("排序")
        self.btn_aihub_rank.setStyleSheet(self.btn_aihub_history.styleSheet())
        self.btn_aihub_rank.setCursor(Qt.PointingHandCursor)
        self.btn_aihub_rank.setAccessibleName("AIHub 排序与权重")
        self.btn_aihub_rank.setToolTip("自定义供应商排序权重")
        self.btn_aihub_rank.clicked.connect(self._edit_aihub_ranking)

        self.aihub_status_lbl = QLabel("实时更新")
        self.aihub_status_lbl.setStyleSheet("font-size: 8px; color: #94A3B8;")

        sub_hdr.setSpacing(4)
        sub_hdr.addWidget(self.aihub_title_lbl)
        sub_hdr.addWidget(self.aihub_model_combo)
        sub_hdr.addStretch()
        sub_hdr.addWidget(self.btn_aihub_rank)
        sub_hdr.addWidget(self.btn_aihub_filter)
        sub_hdr.addWidget(self.btn_aihub_history)
        sub_hdr.addWidget(self.aihub_status_lbl)
        p_layout.addLayout(sub_hdr)

        hdr_row_h = max(24, int(round(28 * self.scale)))
        left_w = sum(self._aihub_left_column_widths()) + max(6, round(6 * self.scale))
        right_col_widths = self._aihub_column_widths()
        right_w = sum(right_col_widths) + 3 + len(right_col_widths) - 1

        # AIHub dual-scroll frozen table structure: pinned left columns + scrollable right columns
        self.aihub_table_container = QWidget()
        self.aihub_table_container.setMinimumHeight(0)
        self.aihub_table_container.setStyleSheet("background: transparent;")
        table_layout = QHBoxLayout(self.aihub_table_container)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(0)
        table_layout.setAlignment(Qt.Alignment())

        # Left frozen column container (fixed width)
        self.aihub_left_container = QWidget()
        self.aihub_left_container.setFixedWidth(left_w)
        self.aihub_left_container.setMinimumHeight(0)
        self.aihub_left_container.setStyleSheet("background: transparent;")
        left_vbox = QVBoxLayout(self.aihub_left_container)
        left_vbox.setContentsMargins(0, 0, 0, 0)
        left_vbox.setSpacing(0)
        left_vbox.setAlignment(Qt.Alignment())

        # Left fixed header widget (never scrolls vertically)
        self.aihub_header_left = QWidget()
        self.aihub_header_left.setFixedHeight(hdr_row_h)
        self.aihub_header_left.setFixedWidth(left_w)
        self.aihub_header_left.setStyleSheet("background-color: #171C25;")
        self.aihub_header_grid_left = QGridLayout(self.aihub_header_left)
        self.aihub_header_grid_left.setContentsMargins(1, 0, 2, 0)
        self.aihub_header_grid_left.setHorizontalSpacing(1)
        self.aihub_header_grid_left.setVerticalSpacing(0)
        self.aihub_header_grid_left.setAlignment(Qt.AlignVCenter)
        left_vbox.addWidget(self.aihub_header_left)

        # Right container holds right fixed header + right data scroll area
        self.aihub_right_container = QWidget()
        self.aihub_right_container.setMinimumHeight(0)
        self.aihub_right_container.setStyleSheet("background: transparent;")
        right_vbox = QVBoxLayout(self.aihub_right_container)
        right_vbox.setContentsMargins(0, 0, 0, 0)
        right_vbox.setSpacing(0)
        right_vbox.setAlignment(Qt.Alignment())

        # Right data scrollable area (created before header and left scroll so they can reference it)
        self.aihub_scroll_right = QScrollArea()
        self.aihub_scroll_right.setFrameShape(QFrame.NoFrame)
        self.aihub_scroll_right.setMinimumHeight(0)
        self.aihub_scroll_right.setWidgetResizable(True)
        self.aihub_scroll_right.setStyleSheet(SCROLL_STYLE)
        self.aihub_scroll_right.viewport().setStyleSheet("background-color: #171C25; border: none;")
        self.aihub_scroll_right.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.aihub_scroll_right.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        self.aihub_scroll_content_right = MetricGridContent()
        self.aihub_scroll_content_right.setStyleSheet("background-color: #171C25;")
        self.aihub_scroll_content_right.setMinimumWidth(right_w)
        self.aihub_grid_right = QGridLayout(self.aihub_scroll_content_right)
        self.aihub_grid_right.setContentsMargins(1, 0, 2, 0)
        self.aihub_grid_right.setHorizontalSpacing(1)
        self.aihub_grid_right.setVerticalSpacing(2)
        self.aihub_grid_right.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.aihub_scroll_right.setWidget(self.aihub_scroll_content_right)

        # Right fixed header scroll area (syncs horizontally with right data table, never scrolls vertically)
        self.aihub_header_scroll_right = FrozenLeftScrollArea(target_scroll=self.aihub_scroll_right)
        self.aihub_header_scroll_right.setFrameShape(QFrame.NoFrame)
        self.aihub_header_scroll_right.setFixedHeight(hdr_row_h)
        self.aihub_header_scroll_right.setWidgetResizable(True)
        self.aihub_header_scroll_right.setStyleSheet(SCROLL_STYLE)
        self.aihub_header_scroll_right.viewport().setStyleSheet("background-color: #171C25; border: none;")
        self.aihub_header_scroll_right.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.aihub_header_scroll_right.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.aihub_header_content_right = MetricGridContent()
        self.aihub_header_content_right.setStyleSheet("background-color: #171C25;")
        self.aihub_header_content_right.setMinimumWidth(right_w)
        self.aihub_header_grid_right = QGridLayout(self.aihub_header_content_right)
        self.aihub_header_grid_right.setContentsMargins(1, 0, 2, 0)
        self.aihub_header_grid_right.setHorizontalSpacing(1)
        self.aihub_header_grid_right.setVerticalSpacing(0)
        self.aihub_header_grid_right.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.aihub_header_scroll_right.setWidget(self.aihub_header_content_right)

        right_vbox.addWidget(self.aihub_header_scroll_right)
        right_vbox.addWidget(self.aihub_scroll_right, 1)

        # Left frozen data scroll area
        self.aihub_scroll_left = FrozenLeftScrollArea(target_scroll=self.aihub_scroll_right)
        self.aihub_scroll_left.setFrameShape(QFrame.NoFrame)
        self.aihub_scroll_left.setFixedWidth(left_w)
        self.aihub_scroll_left.setMinimumHeight(0)
        self.aihub_scroll_left.setWidgetResizable(True)
        self.aihub_scroll_left.setStyleSheet(SCROLL_STYLE)
        self.aihub_scroll_left.viewport().setStyleSheet("background-color: #171C25; border: none;")
        self.aihub_scroll_left.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.aihub_scroll_left.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self.aihub_scroll_content_left = MetricGridContent(vertical=False)
        self.aihub_scroll_content_left.setFixedWidth(left_w)
        self.aihub_scroll_content_left.setStyleSheet("background-color: #171C25;")
        self.aihub_grid_left = QGridLayout(self.aihub_scroll_content_left)
        self.aihub_grid_left.setContentsMargins(1, 0, 2, 0)
        self.aihub_grid_left.setHorizontalSpacing(1)
        self.aihub_grid_left.setVerticalSpacing(2)
        self.aihub_grid_left.setAlignment(Qt.AlignTop)
        self.aihub_scroll_left.setWidget(self.aihub_scroll_content_left)
        left_vbox.addWidget(self.aihub_scroll_left, 1)

        # Left bottom dummy bar to match right horizontal scrollbar height (9px)
        self.aihub_left_dummy = QWidget()
        self.aihub_left_dummy.setFixedHeight(9)
        self.aihub_left_dummy.setStyleSheet("background: transparent;")
        left_vbox.addWidget(self.aihub_left_dummy)

        # Bi-directional vertical scroll synchronization between left and right data tables
        self.aihub_scroll_right.verticalScrollBar().valueChanged.connect(
            self.aihub_scroll_left.verticalScrollBar().setValue
        )
        self.aihub_scroll_left.verticalScrollBar().valueChanged.connect(
            self.aihub_scroll_right.verticalScrollBar().setValue
        )

        # Horizontal scroll synchronization between right data table and right fixed header
        self.aihub_scroll_right.horizontalScrollBar().valueChanged.connect(
            self.aihub_header_scroll_right.horizontalScrollBar().setValue
        )
        self.aihub_scroll_right.verticalScrollBar().rangeChanged.connect(self._sync_aihub_header_margin)

        # Subtle vertical separator line between frozen left columns and scrollable right columns
        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setMinimumHeight(0)
        sep.setStyleSheet("background-color: rgba(255, 255, 255, 0.08); width: 1px; border: none;")
        self.aihub_sep = sep

        table_layout.addWidget(self.aihub_left_container)
        table_layout.addWidget(sep)
        table_layout.addWidget(self.aihub_right_container)

        p_layout.addWidget(self.aihub_table_container, 1)
        automation_panel = QFrame()
        automation_panel.setObjectName("AIHubAutomationStatus")
        automation_panel.setStyleSheet(
            "QFrame#AIHubAutomationStatus { background: #1C2330; border-radius: 5px; }"
        )
        self.automation_layout = QHBoxLayout(automation_panel)
        summary = QVBoxLayout()
        summary.setSpacing(2)
        self.automation_live = QLabel()
        self.automation_recent = QLabel()
        self.automation_live.setTextFormat(Qt.RichText)
        self.automation_live.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.automation_live.setWordWrap(False)
        self.automation_live.setStyleSheet("color: #CBD5E1;")
        summary.addWidget(self.automation_live)
        self.automation_recent.setTextFormat(Qt.RichText)
        self.automation_recent.setWordWrap(False)
        self.automation_recent.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.automation_recent.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.automation_recent.setStyleSheet("color: #CBD5E1;")
        self.automation_log = QScrollArea()
        self.automation_log.setFrameShape(QFrame.NoFrame)
        self.automation_log.setWidgetResizable(True)
        self.automation_log.setStyleSheet("QScrollArea { background: transparent; }" + SCROLL_STYLE)
        self.automation_log.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.automation_log.setWidget(self.automation_recent)
        summary.addWidget(self.automation_log)
        self.automation_layout.addLayout(summary, 1)
        self.automation_history_button = QPushButton("IQ")
        self.automation_history_button.setToolTip("打开 IQ 历史")
        self.automation_history_button.setAccessibleName("IQ 历史")
        self.automation_history_button.clicked.connect(self.automation_history_requested)
        self.automation_history_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        automation_actions = QWidget(automation_panel)
        automation_actions_layout = QVBoxLayout(automation_actions)
        automation_actions_layout.setContentsMargins(0, 0, 0, 0)
        automation_actions_layout.setSpacing(1)
        automation_actions_layout.addWidget(self.automation_history_button, 0, Qt.AlignHCenter)
        self.automation_settings_button = QPushButton("⚙", automation_actions)
        self.automation_settings_button.setToolTip("AIHub 质量检测设置")
        self.automation_settings_button.setAccessibleName("AIHub 质量检测设置")
        self.automation_settings_button.clicked.connect(self.automation_settings_requested)
        self.automation_settings_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        automation_actions_layout.addWidget(self.automation_settings_button, 0, Qt.AlignHCenter)
        self.automation_layout.addWidget(automation_actions, 0, Qt.AlignVCenter)
        p_layout.addWidget(automation_panel)
        self._style_automation_status()
        self.update_automation_status({})

        # Aliases for backward compatibility
        self.aihub_scroll = self.aihub_scroll_right
        self.aihub_scroll_content = self.aihub_scroll_content_right
        self.aihub_grid = self.aihub_grid_right

        self._init_aihub_headers()

    def _sync_aihub_header_margin(self, minimum, maximum):
        scrollbar = self.aihub_scroll_right.verticalScrollBar()
        margin = scrollbar.sizeHint().width() if maximum > minimum else 0
        self.aihub_header_scroll_right.setViewportMargins(0, 0, margin, 0)
        self.aihub_header_scroll_right.horizontalScrollBar().setValue(
            self.aihub_scroll_right.horizontalScrollBar().value())

    def _style_automation_status(self):
        margin = max(3, round(5 * self.scale))
        self.automation_layout.setContentsMargins(2 * margin, margin, margin, margin)
        for widget in (self.automation_live, self.automation_recent, self.automation_history_button,
                       self.automation_settings_button):
            widget.setFont(pixel_font("Segoe UI", max(9, round(10 * self.scale))))
        line_height = self.automation_recent.fontMetrics().lineSpacing()
        self.automation_live.setFixedHeight(line_height * 2 + 2)
        self.automation_log.setFixedHeight(line_height * 4 + 3)
        side = max(19, round(24 * self.scale))
        self.automation_history_button.setFixedSize(side, side)
        self.automation_settings_button.setFixedSize(side, side)
        self.automation_settings_button.setStyleSheet(
            "QPushButton { color: #CBD5E1; background: #25354A; border: none; border-radius: 4px; padding: 0; }"
            "QPushButton:hover { background: #344D69; }")

    def _refresh_fingerprint_ages(self):
        for entry in self._aihub_rows:
            entry["name"].update()

    def _fingerprint_model(self):
        settings = (self.config.get("aihub_automation") or {}) if self.config is not None else {}
        return settings.get("fingerprint_model") or settings.get("model") or self._aihub_data.get("reference_model")

    def _fingerprint_record(self, group_id):
        key = str(group_id)
        saved = self._provider_tests.get(key)
        if saved:
            saved = saved.get("fingerprint_record", saved)
        recent = self._recent_fingerprints.get(key)
        if recent and (not saved or recent["id"] > saved.get("id", 0)):
            return recent
        return saved

    def update_provider_tests(self, records):
        self._provider_tests = records
        if not records:
            self._recent_fingerprints.clear()
        providers = self._aihub_data.get("monitored_providers") or self._aihub_data.get("top_groups", [])
        for provider, entry in zip(providers, self._aihub_rows):
            entry["statuses"].set_provider(provider, records)
            entry["name"].set_fingerprint(self._fingerprint_record(provider.get("group_id")),
                                          self._fingerprint_model())
            key = str(provider.get("group_id"))
            evidence_row = records.get(key, {}) if isinstance(records, dict) else {}
            self._set_provider_role(entry["name"], provider.get("group_id"), evidence_row)

    def _set_provider_role(self, name_label, group_id, provider_record=None):
        key = str(group_id)
        row = provider_record if isinstance(provider_record, dict) else {}
        status = getattr(self, "_automation_status", {})
        evidence = (status.get("group_evidence") or {}).get(key)
        if evidence is None:
            evidence = row.get("evidence") or {}
        detail = dict(evidence) if isinstance(evidence, dict) else {}
        role = group_role(group_id, status, row)
        health = status.get("main_health") if str(status.get("main_health_group_id")) == key else None
        name_label.main_group_health = health
        name_label.set_group_evidence(role, detail)

    def update_automation_status(self, status):
        self._automation_status = status if isinstance(status, dict) else {}
        # The drawing phase may run for minutes after fingerprint sampling finishes.
        recent = {}
        target_model = self._fingerprint_model()
        for row in status.get("recent_tests") or []:
            evidence = row.get("fingerprint")
            if (evidence and row.get("id") and (not target_model
                    or (evidence.get("requested_model") or row.get("model")) == target_model)):
                recent.setdefault(str(row["group_id"]), row)
        if recent != self._recent_fingerprints:
            self._recent_fingerprints = recent
            for provider, entry in zip(self._aihub_data.get("monitored_providers", []), self._aihub_rows):
                entry["name"].set_fingerprint(self._fingerprint_record(provider.get("group_id")),
                                              target_model)
        providers = self._aihub_data.get("monitored_providers") or self._aihub_data.get("top_groups", [])
        for provider, entry in zip(providers, self._aihub_rows):
            key = str(provider.get("group_id"))
            row = self._provider_tests.get(key, {}) if isinstance(self._provider_tests, dict) else {}
            self._set_provider_role(entry["name"], provider.get("group_id"), row)
        routing = status.get("routing", "等待读取")
        if status.get("unlock_at"):
            unlock = datetime.fromtimestamp(status["unlock_at"]).strftime("%m-%d %H:%M")
            routing += f" · 最早 {unlock} 解锁"
        count = status.get("calls_10m")
        calls = "近 10 分钟调用数未知" if count is None else f"近 10 分钟 {count} 次"
        group = status.get("main_group") or status.get("current_group") or "—"
        test_group = status.get("test_group") or status.get("current_group") or "—"
        main_name = status.get("main_key_name") or "未选择"
        test_name = status.get("test_key_name") or "未选择"
        standby_group = status.get("standby_group")
        standby_text = (f"备用 {standby_group.strip()}"
                        if isinstance(standby_group, str) and standby_group.strip() else "")
        coverage_text = ""
        try:
            coverage_total = int(status.get("coverage_total"))
            coverage_pending = int(status.get("coverage_pending"))
            if coverage_total > 0:
                coverage_text = f"6h 覆盖待测 {coverage_pending}/{coverage_total}"
                if status.get("coverage_group"):
                    coverage_text += f" · 正在测 {status['coverage_group']}"
        except (TypeError, ValueError, OverflowError):
            pass
        patrol_text = ""
        try:
            patrol_pending = int(status.get("patrol_pending"))
            patrol_total = int(status.get("patrol_total"))
            if patrol_pending >= 0 and patrol_total >= 0:
                patrol_text = f"巡查 {patrol_pending}/{patrol_total}"
        except (TypeError, ValueError, OverflowError):
            pass
        state_details = " · ".join(value for value in (standby_text, patrol_text, coverage_text) if value)
        main_color, test_color = iq_role_colors(status)
        self.automation_history_button.setStyleSheet(
            f"QPushButton {{ color: {main_color}; background: #25354A; border-radius: 4px; "
            "font-weight: 700; padding: 0; } QPushButton:hover { background: #344D69; }"
        )
        main_message = status.get("main_message") or routing
        names = status.get("group_names") or {}
        def name_for(group_id):
            return escape(str(names.get(str(group_id), f"分组 #{group_id}")))

        switch = status.get("recent_switch") or {}
        main_key_id = str(status.get("main_key_id") or "")
        switch_role = switch.get("key_role")
        is_main_switch = (switch_role == "main" or
                          (main_key_id and str(switch.get("key_id") or "") == main_key_id))
        if switch.get("at") and is_main_switch:
            at = datetime.fromtimestamp(switch["at"]).strftime("%H:%M")
            outcome = {"confirmed": "已确认", "superseded": "已被后续操作替代"}.get(switch.get("status"), "待确认")
            transition = f"{at} · {name_for(switch['old_group'])} → {name_for(switch['new_group'])} · {outcome}"
        else:
            transition = "暂无记录"
        records = status.get("recent_tests") or []
        threshold = status.get("score_threshold", INITIAL_SCORE_THRESHOLD)
        map_threshold = status.get("map_score_threshold", MAP_SCORE_THRESHOLD)
        lines = []
        comparisons = []
        for record in records:
            at = datetime.fromtimestamp(record["started"]).strftime("%H:%M")
            group_id = str(record["group_id"])
            group_name = name_for(group_id)
            verdict = record_status(record, threshold, map_threshold)
            label, color = RESULT_LABELS.get(verdict, RESULT_LABELS["unknown"])
            if verdict in ("unknown", "inconclusive"):
                color = "#F59E0B"
            elif verdict == "passed" and group_id == str(status.get("test_group_id")) and group_id != str(status.get("main_group_id")):
                color = "#60A5FA"
            lines.append(f"{at} &nbsp; <b style='color:{color}'>{group_name} · {label}</b> {scores_html(record)}")
            comparisons.append(f"{at} · {group_name} · {escape(comparison_text(record, threshold, map_threshold))}")
        recent = lines[0] if lines else "暂无检测"
        if status.get("testing_group_id") is not None:
            testing = escape(str(status.get("testing_group") or test_group))
            items = status.get("testing_items") or []
            item_labels = {"fingerprint": "指纹", "map": "地图", "skeleton": "骨骼"}
            item_text = "、".join(item_labels[item] for item in items if item in item_labels)
            testing_text = f"{testing} · 检测中" + (f" · {item_text}" if item_text else "")
            recent = f"<b style='color:{test_color}'>{testing_text}</b><br>{recent}"
        if transition != "暂无记录":
            recent += f"<br><b style='color:{main_color}'>主 Key 切组 &nbsp; {transition}</b>"
        if len(lines) > 1:
            recent += "<br>" + "<br>".join(lines[1:])
        mode = status.get("mode")
        mode_label = AUTOMATION_MODE_LABELS.get(mode, "模式待读取")
        pool_label = CANDIDATE_POOL_LABELS.get(status.get("candidate_pool"))
        pool_text = f" · 候选池 {pool_label}" if pool_label else ""
        mode_colors = {"disabled": "#94A3B8", "off": "#94A3B8", "patrol": "#60A5FA",
                       "observe": "#F59E0B", "automatic": "#A78BFA"}
        mode_color = mode_colors.get(mode, "#A9B9CE")
        if standby_text:
            standby_record = status.get("standby_last_test")
            if not isinstance(standby_record, dict):
                standby_id = next((group_id for group_id, code in names.items()
                                   if str(code) == str(standby_group)), None)
                standby_record = next((record for record in records
                                       if str(record.get("group_id")) == str(standby_id)), None)
            if standby_record:
                standby_verdict = record_status(standby_record, threshold, map_threshold)
                standby_color = RESULT_LABELS.get(standby_verdict, RESULT_LABELS["unknown"])[1]
                if standby_verdict in ("unknown", "inconclusive"):
                    standby_color = "#F59E0B"
            else:
                standby_color = "#64748B"
            standby_text = f"<span style='color:{standby_color}'>{escape(standby_text)}</span>"
        frequency = "高频" if status.get("high_monitor") else status.get("activity")
        frequency_color = {"高频": "#F59E0B", "普通": "#10B981", "低频": "#60A5FA",
                           "空闲": "#94A3B8"}.get(frequency)
        usage = "调用数未知" if count is None else f"{count} 次/10m"
        if count is not None and frequency_color:
            usage = f"<b style='color:{frequency_color}'>{frequency}</b> · {usage}"
        self.automation_live.setText(
            f"<b style='color:{main_color}'>主：{escape(str(group))}</b>"
            f" &nbsp; <b style='color:{test_color}'>测试：{escape(str(test_group))}</b><br>"
            f"<b style='color:{mode_color}'>{mode_label}</b>{pool_text}"
            f" &nbsp; {usage}"
            f"{(' · ' + standby_text) if standby_text else ''}"
            f"{(' · ' + escape(patrol_text)) if patrol_text else ''}"
            f"{(' · ' + escape(coverage_text)) if coverage_text else ''}")
        self.automation_live.setToolTip(
            f"<b style='color:{main_color}'>主 Key {escape(str(main_name))} · {escape(str(group))}</b>"
            f" · 当前模式 {mode_label}{pool_text}<br>"
            f"<b style='color:{test_color}'>测试 Key {escape(str(test_name))} · {escape(str(test_group))}</b>"
            f"  |  {calls}<br>{escape(state_details)}<br>{escape(main_message)}<br>"
            f"{escape(status.get('message', ''))}<br>最近切组 &nbsp; {transition}")
        if self.automation_recent.text() != recent:
            self.automation_recent.setText(recent)
        self.automation_recent.setToolTip(recent + ("<hr>" + "<br>".join(comparisons) if comparisons else ""))

    def _init_square_headers(self):
        """Build permanent header row for Square table (never deleted on refresh)."""
        hdr_fs = max(6, int(round(10 * self.scale)))
        h_titles = ["分组/模型", "倍率", "输出/M", "速度", "首字", "延迟", "成功率"]
        h_aligns = [Qt.AlignLeft, Qt.AlignCenter, Qt.AlignCenter, Qt.AlignRight, Qt.AlignRight, Qt.AlignRight, Qt.AlignRight]
        sq_col_widths = [
            None,
            max(22, int(round(26 * self.scale))),
            max(26, int(round(30 * self.scale))),
            max(32, int(round(38 * self.scale))),
            max(26, int(round(32 * self.scale))),
            max(26, int(round(32 * self.scale))),
            max(46, int(round(52 * self.scale))),
        ]
        for col_idx, (title, align, col_w) in enumerate(zip(h_titles, h_aligns, sq_col_widths)):
            h_lbl = QLabel(title)
            h_lbl.setAlignment(align | Qt.AlignVCenter)
            h_lbl.setStyleSheet(f"font-size: {hdr_fs}px; font-weight: 700; color: #64748B;")
            if col_w:
                h_lbl.setFixedWidth(col_w)
            self.sq_grid.addWidget(h_lbl, 0, col_idx)

        self.sq_grid.setColumnStretch(0, 1)
        for c in range(1, 7):
            self.sq_grid.setColumnStretch(c, 0)

    def _init_aihub_headers(self):
        """Build permanent fixed header rows for AIHub (locked at top, never scrolled out vertically)."""
        hdr_fs = max(6, int(round(9 * self.scale)))
        left_h_titles = ["评价", "检测", "供应商"]
        left_h_aligns = [Qt.AlignCenter, Qt.AlignCenter, Qt.AlignLeft]
        left_col_widths = self._aihub_left_column_widths()

        for col_idx, (title, align, col_w) in enumerate(zip(left_h_titles, left_h_aligns, left_col_widths)):
            h_lbl = QLabel(title)
            h_lbl.setFont(pixel_font("Segoe UI", hdr_fs, QFont.Bold))
            h_lbl.setAlignment(align | Qt.AlignVCenter)
            h_lbl.setStyleSheet("color: #64748B;")
            if col_w:
                h_lbl.setFixedWidth(col_w)
            if title == "检测":
                h_lbl.setToolTip(DetectionStatusGrid.legend + "\n点击查看质量历史。")
            elif title == "评价":
                h_lbl.setToolTip("个人评价。点击方块选择未评价、红、橙或绿。")
            elif title == "供应商":
                h_lbl.setToolTip("供应商通道与名称 (固定列，左右滑动时始终固定在左侧)")
            self.aihub_header_grid_left.addWidget(h_lbl, 0, col_idx)

        for c_i in range(len(left_col_widths)):
            self.aihub_header_grid_left.setColumnStretch(c_i, 0)
            self.aihub_grid_left.setColumnStretch(c_i, 0)

        right_h_titles = [
            "倍率",
            "真实倍率\n(1/6h|1/7d)", "缓存率", "成功率",
            "TTFT", "TPS", "审阅", "热度", "评分", "参考\n缓存率"
        ]
        right_h_aligns = [Qt.AlignCenter] * len(right_h_titles)
        right_col_widths = self._aihub_column_widths()

        for col_idx, (title, align, col_w) in enumerate(zip(right_h_titles, right_h_aligns, right_col_widths)):
            if col_idx == 1:
                h_lbl = QPushButton(title)
                h_lbl.setCursor(Qt.PointingHandCursor)
                h_lbl.clicked.connect(self._toggle_input_prices)
                h_lbl.setStyleSheet(f"QPushButton {{font-size: {hdr_fs}px; font-weight: 700; color: #4B82E8;"
                                    "background: transparent; border: none; padding: 0; }"
                                    "QPushButton:hover { color: #76A5FF; }")
            else:
                h_lbl = QLabel(title)
                h_lbl.setAlignment(align | Qt.AlignVCenter)
                h_lbl.setStyleSheet(f"font-size: {hdr_fs}px; font-weight: 700; color: #64748B;")
            header_font = pixel_font("Segoe UI", hdr_fs, QFont.Bold)
            header_font.setUnderline(col_idx == 1)
            h_lbl.setFont(header_font)
            if col_w:
                h_lbl.setFixedWidth(col_w)
            if title.startswith("参考"):
                h_lbl.setToolTip("官方参考缓存率基准:\n来自接口 runtime_cache_1h 的 reference_cache_hit_rate\n(全网模型统一参考缓存基准)")
            elif title == "审阅":
                h_lbl.setToolTip("Codex Auto Review 审阅模型支持 (codex-auto-review):\n🟢 绿点: 该分组支持 codex-auto-review 审阅模型\n🔴 红点: 不支持 codex-auto-review")
            elif title == "热度":
                h_lbl.setToolTip("站点 popularity 原始值为 0–100，显示时除以 20 换算为 0–5。")
            elif title == "评分":
                h_lbl.setToolTip("站点 stars 原始值，量程 0–5。")
            self.aihub_header_grid_right.addWidget(h_lbl, 0, col_idx)

        for c_i in range(len(right_h_titles)):
            self.aihub_header_grid_right.setColumnStretch(c_i, 0)
            self.aihub_grid_right.setColumnStretch(c_i, 0)
        self._update_metric_color_headers()

    def switch_tab(self, index: int):
        self.current_tab = index
        self.stack.setCurrentIndex(index)
        self.btn_square.setChecked(index == 1)
        self.btn_aihub.setChecked(index == 0)


    @staticmethod
    def _square_read_time(timestamp):
        if timestamp is None:
            return "未知"
        try:
            return datetime.fromtimestamp(float(timestamp)).strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError, OverflowError, OSError):
            return "未知"

    def _square_source_summary(self, label, source):
        if source.get("stale"):
            status = "过期缓存"
        elif not source.get("success"):
            status = "更新失败" if source.get("error") else "未知"
        else:
            status = "缓存样本" if source.get("cached") else "已读取"
        text = (f"{label} · {status}\n来源 {source.get('source') or '未知'}\n"
                f"读取时间 {self._square_read_time(source.get('fetched_at'))}")
        if source.get("error"):
            text += "\n" + source["error"]
        return text

    def _update_square_status(self):
        data = self._square_data
        details = ["公开行情"]
        tips = []
        missing = sum(not row.get("perf_available", False) for row in data.get("monitored_rows", []))
        if missing:
            details.append(f"{missing} 项暂无样本")
        if data and not data.get("success"):
            details.append("部分更新" if data.get("partial") else data.get("error") or "获取失败")
        if data.get("stale"):
            details.append("含过期数据")
        if data.get("refreshing"):
            details.append("正在更新")
        if data.get("error"):
            tips.append(data["error"])
        for name, label in (("groups", "分组"), ("pricing", "定价")):
            source = data.get("sources", {}).get(name)
            if source:
                tips.append(self._square_source_summary(label, source))
        warning = bool(data and (not data.get("success") or data.get("stale")))
        self.sq_status_lbl.setText(("⚠️" if warning else "🟢")
                                   + " Square (" + " · ".join(details or ["实时监控"]) + ")")
        self.sq_status_lbl.setStyleSheet("font-size: 10px; font-weight: 600; color: "
                                       + ("#F59E0B" if warning else "#10B981") + ";")
        self.sq_status_lbl.setToolTip("\n\n".join(tips))

    def update_square_data(self, data: Dict[str, Any]):
        """Render available Square results with their source and original read time."""
        if not data.get("success") and not data.get("partial"):
            previous = self._square_data
            sources = data.get("sources")
            if sources is None:
                sources = {name: {**source, "success": False,
                                  "stale": source.get("fetched_at") is not None}
                           for name, source in previous.get("sources", {}).items()}
            data = {**previous, **data, "success": False, "partial": False,
                    "monitored_rows": previous.get("monitored_rows", []),
                    "stale": bool(previous.get("monitored_rows")) or data.get("stale", False),
                    "sources": sources}
        self._square_data = {key: value for key, value in data.items() if key != "balance"}
        self._update_square_status()

        row_title_fs = max(7, int(round(11 * self.scale)))
        row_sub_fs = max(6, int(round(9 * self.scale)))
        sq_col_widths = [
            None,
            max(22, int(round(26 * self.scale))),
            max(26, int(round(30 * self.scale))),
            max(32, int(round(38 * self.scale))),
            max(26, int(round(32 * self.scale))),
            max(26, int(round(32 * self.scale))),
            max(46, int(round(52 * self.scale))),
        ]

        monitored_rows = data.get("monitored_rows", [])
        if not monitored_rows:
            if not self.sq_empty_lbl:
                self.sq_empty_lbl = QLabel()
                self.sq_empty_lbl.setFont(pixel_font("Segoe UI", row_title_fs))
                self.sq_grid.addWidget(self.sq_empty_lbl, 1, 0, 1, 7, Qt.AlignCenter)
            empty_text = ("关注分组暂无可用数据" if not data.get("success") else
                          "暂无勾选的分组，请点击右上角 [⚙️ 勾选监控] 选择")
            self.sq_empty_lbl.setText(f"<span style='color: #94A3B8; padding: 10px;'>{empty_text}</span>")
            self.sq_empty_lbl.show()
            for extra in self._sq_rows:
                for w in (extra["g_box"], extra["mult"], extra["out_price"], extra["tps"], extra["ttft"], extra["lat"], extra["bar"]):
                    w.hide()
            return

        if self.sq_empty_lbl:
            self.sq_empty_lbl.hide()

        font_title = pixel_font("Segoe UI", row_title_fs, QFont.Bold)
        font_sub = pixel_font("Segoe UI", row_sub_fs)
        font_sub_bold = pixel_font("Segoe UI", row_sub_fs, QFont.Bold)

        for row_idx, r in enumerate(monitored_rows, start=1):
            color = r.get("color", "#10B981")
            short_g = r.get("short_name", r["group_name"][:6])
            focus_m = r.get("focus_model_display") or r.get("focus_model") or ""
            sources = data.get("sources", {})
            retained = not data.get("success") and not data.get("partial")
            group_tip = self._square_source_summary("分组", sources.get("groups", {}))
            price_source = sources.get("pricing", {})
            price_tip = self._square_source_summary("定价", {
                **price_source,
                "source": r.get("price_source") or price_source.get("source"),
                "fetched_at": r.get("price_fetched_at", price_source.get("fetched_at")),
                "stale": retained or r.get("price_stale") or price_source.get("stale"),
            })
            window = f"{r['perf_hours']} 小时" if r.get("perf_hours") is not None else "未知"
            perf_tip = (f"性能模型 {r.get('perf_model') or r.get('focus_model') or '未知'}\n"
                        f"统计时间窗 {window}\n") + self._square_source_summary("性能", {
                "source": r.get("perf_source"), "fetched_at": r.get("perf_fetched_at"),
                "success": r.get("perf_available"), "cached": r.get("perf_cached"),
                "stale": retained or r.get("perf_stale"), "error": r.get("perf_error"),
            })

            breakdowns = [m.get("breakdown") for m in r.get("models", []) if m.get("breakdown")]
            calc_str = ("\n折算明细:\n  • " + "\n  • ".join(breakdowns)) if breakdowns else ""
            tip_text = (
                f"分组: {r['group_name']}\n"
                f"关注模型: {focus_m}\n"
                f"分组基准倍率: {r.get('ratio_str', '--')}\n"
                f"综合折算倍率: {r.get('effective_ratio_str', '--')}\n"
                f"输出价格: {r.get('output_price_tip', r.get('output_price', '--'))}\n"
                f"官方说明: {r.get('desc') or '未知'}"
                f"{calc_str}\n\n{group_tip}"
            )

            bar_cnt = r.get("bar_count", 8)
            sr_val = r.get("success_rate") if r.get("has_success_rate", True) else None
            series_data = r.get("series", [])

            if row_idx - 1 < len(self._sq_rows):
                entry = self._sq_rows[row_idx - 1]
                entry["g_lbl"].setText(f"<span style='color: {color}; font-weight: 700;'>{short_g}</span>")
                if focus_m:
                    entry["m_lbl"].setText(f"<span style='color: #94A3B8;'>{focus_m}</span>")
                    entry["m_lbl"].show()
                else:
                    entry["m_lbl"].hide()
                entry["g_box"].setToolTip(tip_text)
                entry["mult"].setText(f"<span style='color: #60A5FA; font-weight: 600;'>{r.get('ratio_str', '--')}</span>")
                entry["mult"].setToolTip(tip_text)
                entry["out_price"].setText(f"<span style='color: #F59E0B; font-weight: 700;'>{r.get('output_price', '—')}</span>")
                entry["out_price"].setToolTip(r.get("output_price_tip") or "输出 token 价格")
                entry["tps"].setText(f"<span style='color: #CBD5E1;'>{r.get('tps', '--')}</span>")
                entry["ttft"].setText(f"<span style='color: #94A3B8;'>{r.get('ttft', '--')}</span>")
                entry["lat"].setText(f"<span style='color: #94A3B8;'>{r.get('latency', '--')}</span>")
                entry["bar"].set_data(sr_val, series_data)
                for w in (entry["g_box"], entry["mult"], entry["out_price"], entry["tps"], entry["ttft"], entry["lat"], entry["bar"]):
                    w.show()
            else:
                g_box = QWidget()
                g_box.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
                g_lay = QVBoxLayout(g_box)
                g_lay.setContentsMargins(0, 1, 0, 1)
                g_lay.setSpacing(1)

                g_lbl = QLabel()
                g_lbl.setFont(font_title)
                g_lbl.setText(f"<span style='color: {color}; font-weight: 700;'>{short_g}</span>")
                g_lay.addWidget(g_lbl)

                m_lbl = QLabel()
                m_lbl.setFont(font_sub)
                if focus_m:
                    m_lbl.setText(f"<span style='color: #94A3B8;'>{focus_m}</span>")
                    m_lbl.show()
                else:
                    m_lbl.hide()
                g_lay.addWidget(m_lbl)
                g_box.setToolTip(tip_text)

                mult_lbl = QLabel()
                mult_lbl.setFont(font_sub_bold)
                mult_lbl.setText(f"<span style='color: #60A5FA; font-weight: 600;'>{r.get('ratio_str', '--')}</span>")
                mult_lbl.setToolTip(tip_text)
                mult_lbl.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                mult_lbl.setFixedWidth(sq_col_widths[1])

                out_price_lbl = QLabel()
                out_price_lbl.setFont(font_sub_bold)
                out_price_lbl.setText(f"<span style='color: #F59E0B; font-weight: 700;'>{r.get('output_price', '—')}</span>")
                out_price_lbl.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                out_price_lbl.setFixedWidth(sq_col_widths[2])
                out_price_lbl.setToolTip(r.get("output_price_tip") or "输出 token 价格")

                tps_lbl = QLabel()
                tps_lbl.setFont(font_sub)
                tps_lbl.setText(f"<span style='color: #CBD5E1;'>{r.get('tps', '--')}</span>")
                tps_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                tps_lbl.setFixedWidth(sq_col_widths[3])

                ttft_lbl = QLabel()
                ttft_lbl.setFont(font_sub)
                ttft_lbl.setText(f"<span style='color: #94A3B8;'>{r.get('ttft', '--')}</span>")
                ttft_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                ttft_lbl.setFixedWidth(sq_col_widths[4])

                lat_lbl = QLabel()
                lat_lbl.setFont(font_sub)
                lat_lbl.setText(f"<span style='color: #94A3B8;'>{r.get('latency', '--')}</span>")
                lat_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                lat_lbl.setFixedWidth(sq_col_widths[5])

                bar_widget = SuccessRateBarWidget(count=bar_cnt, success_rate=sr_val, series=series_data, scale=self.scale)
                bar_widget.setFixedWidth(sq_col_widths[6])

                self.sq_grid.addWidget(g_box, row_idx, 0)
                self.sq_grid.addWidget(mult_lbl, row_idx, 1)
                self.sq_grid.addWidget(out_price_lbl, row_idx, 2)
                self.sq_grid.addWidget(tps_lbl, row_idx, 3)
                self.sq_grid.addWidget(ttft_lbl, row_idx, 4)
                self.sq_grid.addWidget(lat_lbl, row_idx, 5)
                self.sq_grid.addWidget(bar_widget, row_idx, 6, Qt.AlignRight | Qt.AlignVCenter)

                self._sq_rows.append({
                    "g_box": g_box, "g_lbl": g_lbl, "m_lbl": m_lbl,
                    "mult": mult_lbl, "out_price": out_price_lbl,
                    "tps": tps_lbl, "ttft": ttft_lbl, "lat": lat_lbl, "bar": bar_widget
                })

            entry = self._sq_rows[row_idx - 1]
            entry["out_price"].setToolTip((r.get("output_price_tip") or "输出价格未知")
                                         + "\n\n" + price_tip + "\n\n" + group_tip)
            for key in ("tps", "ttft", "lat"):
                entry[key].setToolTip(perf_tip)
            bar = entry["bar"]
            bar.setToolTip(f"成功率 {bar.rate_text}\n有效时段样本 {len(bar.series)} 个\n\n{perf_tip}")

        for extra in self._sq_rows[len(monitored_rows):]:
            for w in (extra["g_box"], extra["mult"], extra["out_price"], extra["tps"], extra["ttft"], extra["lat"], extra["bar"]):
                w.hide()

    def update_aihub_data(self, data: Dict[str, Any]):
        """Render provider metrics and controls without fetching image data."""
        refreshing = data.get("refreshing", False)
        if not data.get("success") and not refreshing:
            error = data.get("error") or "AIHub 获取失败"
            # A disk fallback supplied on first startup carries the last good
            # rows. Do not discard it in favour of an empty in-memory view.
            same_model = self._aihub_data.get("reference_model") == data.get("reference_model")
            previous = self._aihub_data if same_model else {}
            data = {**previous, **data, "success": False, "refreshing": False,
                    "error": error, "display_error": error}
        ranking = ranking_settings(self.config)
        data = self._aihub_data = ranked_snapshot(data, ranking)
        monitored = data["monitored_providers"]
        weighted = ranking["mode"] == "weighted"
        self.btn_aihub_rank.setToolTip("当前按自定义权重排序，点击调整" if weighted else "当前按校正真实倍率排序，点击调整")
        reference = data.get("reference_model")
        model_caption = (str(reference) if reference else
                         "全模型汇总" if "reference_model" in data else "模型未记录")
        if data.get("market_platform"):
            model_caption = f"{data['market_platform']} / {model_caption}"
        self.aihub_title_lbl.setToolTip(
            f"行情参考模型 {model_caption}\n用于此表的模型统计；IQ 历史分别显示每轮实际检测使用的模型。")

        self._apply_header_styles()
        # Display average TTFT and success rate on the top header per user suggestion
        if monitored:
            valid_tts = [g["ttft_ms"] for g in monitored if g.get("ttft_ms") and g["ttft_ms"] < 90000]
            avg_ttft = f"{sum(valid_tts)/len(valid_tts)/1000:.1f}s" if valid_tts else "--"
            valid_srs = [g["success_rate"] for g in monitored if g.get("success_rate") is not None]
            avg_sr = f"{sum(valid_srs)/len(valid_srs):.1f}%" if valid_srs else "--"
            up_time = str(data.get('updated_at', ''))
            time_part = up_time[-8:-3] if len(up_time) >= 8 else up_time
            self.aihub_status_lbl.setText(f"{avg_ttft} · {avg_sr} · {time_part}")
            self.aihub_status_lbl.setToolTip(f"平均 TTFT: {avg_ttft}\n平均成功率: {avg_sr}\n更新时间: {up_time}")
        else:
            up_time = str(data.get('updated_at', '刚刚'))
            time_part = up_time[-8:-3] if len(up_time) >= 8 else up_time
            self.aihub_status_lbl.setText(f"{time_part}")
            self.aihub_status_lbl.setToolTip(f"更新时间: {up_time}")

        warnings = [data[key] for key in ("warning", "availability_warning", "history_warning") if data.get(key)]
        if warnings:
            self.aihub_status_lbl.setText(f"⚠️ {time_part}")
            self.aihub_status_lbl.setToolTip("\n".join(warnings))
        if refreshing:
            self.aihub_status_lbl.setText("正在读取")
            self.aihub_status_lbl.setToolTip("正在读取当前参考模型的行情")
        elif not data.get("success"):
            self.aihub_status_lbl.setText("⚠️ 旧数据 · 重试中" if monitored else "⚠️ 读取失败 · 重试中")
            self.aihub_status_lbl.setToolTip(data["error"] + "\n保留上次展示，按刷新间隔自动重试")

        hdr_row_h = max(24, int(round(28 * self.scale)))
        self.aihub_table_container.setMinimumHeight(0)
        self.aihub_left_container.setMinimumHeight(0)
        self.aihub_scroll_left.setMinimumHeight(0)
        self.aihub_scroll_right.setMinimumHeight(0)
        if hasattr(self, "aihub_right_container"):
            self.aihub_right_container.setMinimumHeight(0)
        if hasattr(self, "aihub_header_left"):
            self.aihub_header_left.setFixedHeight(hdr_row_h)
        if hasattr(self, "aihub_header_scroll_right"):
            self.aihub_header_scroll_right.setFixedHeight(hdr_row_h)
        if hasattr(self, "aihub_sep"):
            self.aihub_sep.setMinimumHeight(0)

        row_title_fs = max(7, int(round(10 * self.scale)))
        row_sub_fs = max(6, int(round(9 * self.scale)))
        row_multi_fs = max(6, int(round(9 * self.scale)))

        left_col_widths = self._aihub_left_column_widths()
        right_col_widths = self._aihub_column_widths()
        right_w = sum(right_col_widths) + 3 + len(right_col_widths) - 1
        self.aihub_header_content_right.setMinimumWidth(right_w)
        self.aihub_scroll_content_right.setMinimumWidth(right_w)
        for column, width in enumerate(right_col_widths):
            self.aihub_header_grid_right.itemAtPosition(0, column).widget().setFixedWidth(width)

        for row in range(len(monitored), len(self._aihub_rows)):
            self.aihub_grid_left.setRowMinimumHeight(row, 0)
            self.aihub_grid_right.setRowMinimumHeight(row, 0)

        if not monitored:
            self.aihub_grid_right.setAlignment(Qt.AlignTop)
            if not self.aihub_empty_lbl:
                self.aihub_empty_lbl = QLabel()
                self.aihub_empty_lbl.setFont(pixel_font("Segoe UI", row_title_fs))
                self.aihub_empty_lbl.setAlignment(Qt.AlignLeft | Qt.AlignTop)
                self.aihub_grid_right.addWidget(self.aihub_empty_lbl, 0, 0, 1, len(right_col_widths))
            error = data.get("display_error")
            summary = data.get("filter_summary") or {}
            if refreshing:
                empty_text = "正在读取当前参考模型的行情"
            elif error:
                empty_text = f"数据读取失败\n{error}"
            elif data.get("missing_ranges"):
                empty_text = f"指标读取不完整\n{', '.join(data['missing_ranges'])} 暂缺，等待下次刷新"
            elif summary.get("missing_metrics"):
                empty_text = f"等待供应商指标\n{summary['missing_metrics']} 个分组指标暂缺，刷新后自动重试"
            elif summary and not summary["total"]:
                empty_text = "当前参考模型暂无供应商数据\n刷新后自动重试，也可从榜单上方切换模型"
            elif data.get("unknown_availability_codes"):
                empty_text = "模型状态待更新\n当前状态尚未确认，刷新后自动重试"
            elif summary and not summary["online"]:
                empty_text = "当前没有可用分组\n可检查官网状态及剔除筛选"
            else:
                empty_text = "当前筛选无匹配\n点击右上角「勾选」调整筛选"
            self.aihub_empty_lbl.setText(empty_text)
            self.aihub_empty_lbl.setWordWrap(True)
            self.aihub_empty_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            self.aihub_empty_lbl.setStyleSheet("color: #94A3B8; padding: 6px;")
            if not self.aihub_empty_left:
                self.aihub_empty_left = QLabel()
                self.aihub_empty_left.setFont(pixel_font("Segoe UI", row_title_fs))
                self.aihub_empty_left.setText("<span style='color: #94A3B8; padding: 10px;'>暂无数据</span>")
                self.aihub_grid_left.addWidget(self.aihub_empty_left, 0, 0, 1, len(left_col_widths), Qt.AlignCenter)
            try:
                if self.aihub_empty_lbl:
                    self.aihub_empty_lbl.show()
            except RuntimeError:
                self.aihub_empty_lbl = None
            try:
                if self.aihub_empty_left:
                    self.aihub_empty_left.show()
            except RuntimeError:
                self.aihub_empty_left = None

            for extra in self._aihub_rows:
                for w in (extra["statuses"], extra["name"], extra["rating"], extra["nom"], extra["eff"],
                          extra["hit"], extra["sr"], extra["ref"], extra["tps"], extra.get("average"),
                          extra.get("review"), extra.get("heat"), extra.get("stars")):
                    if w:
                        try:
                            w.hide()
                        except RuntimeError:
                            pass
            return

        self.aihub_grid_right.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        if self.aihub_empty_lbl is not None:
            try:
                self.aihub_empty_lbl.hide()
            except RuntimeError:
                self.aihub_empty_lbl = None
        if self.aihub_empty_left is not None:
            try:
                self.aihub_empty_left.hide()
            except RuntimeError:
                self.aihub_empty_left = None

        dot_size = max(5, int(round(6 * self.scale)))
        data_row_h = max(24, int(round(28 * self.scale)))
        font_title = pixel_font("Segoe UI", row_title_fs, QFont.Bold)
        font_numbers = pixel_font("Segoe UI", row_multi_fs, QFont.Bold)
        color_bounds = {
            key: (min(endpoints.values()), max(endpoints.values()), key not in ("multiplier", "price", "average"))
            for key, endpoints in self._metric_color_ranges.items()
        }
        color_hints = {
            key: metric_color_hint(key, endpoints)
            for key, endpoints in self._metric_color_ranges.items()
        }

        for row_idx, g in enumerate(monitored):
            self.aihub_grid_left.setRowMinimumHeight(row_idx, data_row_h)
            self.aihub_grid_right.setRowMinimumHeight(row_idx, data_row_h)

            candy_label = g.get("candy_label", "--")
            candy_dot_emoji = g.get("candy_dot", "⚪")
            detail = (g.get("public_detail") or "").strip() or "公开供应商线路"
            is_on = bool(g.get("available", True)) and bool(g.get("visible_in_hall", True))
            code_text = f"{row_idx + 1}. {g['code']}" + ("" if is_on else " [下架]")

            eff_mult_str = g.get("effective_multiplier_str") or "--"
            if not g.get("effective_multiplier_ready") and g.get("effective_multiplier_reason"):
                eff_mult_str = f"-- ({g['effective_multiplier_reason']})"
            display_values, corrections = effective_multiplier_display(g)
            eff_multi_str = "/".join(display_values)
            report_badge, report_details = report_comparison_display(g)
            reporting_note = "\n".join(filter(None, (report_badge, report_details)))
            report_ratio, _ = report_ratio_mean(g)
            highlight_correction = report_ratio is not None and report_ratio > 1
            correction_note = "\n" + "\n".join(corrections.values()) if corrections else ""
            if "1h" in corrections:
                eff_mult_str = f"{display_values[0]}x"
            cache_multi_str = g.get("cache_hit_multi_str") or f"{g.get('cache_hit_rate', '-')}/--/--/--"
            sr_multi_str = g.get("success_rate_multi_str") or "--/--/--/--"
            tps_multi_str = self._aihub_tps_text(g)
            average_multi_str = g.get("average_duration_multi_str") or "--/--/--/--"
            nom_mult_str = g.get("multiplier_str", "--")
            det_label = g.get("detection_label", "未检")
            det_dot_emoji = g.get("detection_dot", "⚪")
            price = select_input_price(g)
            price_details = "站点输入实价：未知"
            if price is not None:
                value, window, basis = price
                if basis == "site":
                    price_details = f"站点输入实价（{window}）：{value:.6g} 上游币种/百万输入 Token"
                else:
                    price_details += f"\n速查表估算（{window}）：{value:.6g} 美元/百万输入 Token"
            probe_rate = g.get("group_probe_success_rate_6h")
            probe_text = f"{probe_rate:.6g}%" if probe_rate is not None else "未知"
            probe_details = f"分组 6h 端到端探测可用率：{probe_text}"
            success_label = "模型请求成功率" if reference else "分组汇总成功率"
            if g.get("success_rate_6h_uses_group_probe"):
                success_label += "（6h 沿用分组探测值）"
            total_duration = "6h 全样本平均总耗时：未知"
            rank_tip = "排序依据 · 1h 校正真实倍率升序"
            if weighted:
                notes = []
                score = ranking_score(g, ranking, notes)
                rank_tip = f"排序分 {score:.2f} / 100 · 四窗加权"
                if notes:
                    rank_tip += "\n" + "\n".join(notes)
            tip_text = (
                f"供应商: {g['code']}\n"
                f"{rank_tip}\n"
                f"行情参考模型: {model_caption}\n"
                f"模型检测: {det_dot_emoji} {det_label}\n"
                f"糖果题: {candy_dot_emoji} {candy_label}\n"
                f"图片验证: {g.get('image_verification_label', '未验证')}\n"
                f"标准倍率: {nom_mult_str}\n"
                f"真实折算倍率: {eff_mult_str}\n"
                f"{price_details}\n"
                f"当前实测缓存率: {g.get('cache_hit_rate', '-')}\n"
                f"真实倍率(1h/6h/24h/7d): {eff_multi_str}{correction_note}\n"
                f"{reporting_note}\n"
                f"缓存率(1h/6h/24h/7d): {cache_multi_str}\n"
                f"{success_label} (1h/6h/24h/7d): {sr_multi_str}\n"
                f"{probe_details}\n"
                f"参考缓存基准: {g.get('reference_cache_hit_rate', '--')}\n"
                f"TTFT 首字延迟: {g.get('ttft_str', '--')}\n"
                f"输出速度 TPS (1h/6h/24h/7d): {tps_multi_str}\n"
                f"TTFT（秒，1h/6h/24h/7d）: {average_multi_str}\n"
                f"{total_duration}\n"
                f"💡 点击前方检测方块可查看质量历史"
            )
            if not is_on:
                err_cat = g.get('error_category')
                off_desc = f"探针异常: {err_cat}" if err_cat else "官方大厅未在架/服务异常"
                tip_text += f"\n⚠️ [官网状态]: 当前大厅已下架 ({off_desc})"
            if detail:
                tip_text += f"\n官方说明: {detail}"
            if g.get("detection_model"):
                tip_text += f"\n检测目标: {g['detection_model']}"

            nom_val = g.get("rate_multiplier", 1.0)
            nom_color = get_metric_color(nom_val, *color_bounds["multiplier"])
            underlined = [index for index, window in enumerate(RANGES)
                          if highlight_correction and window in corrections]
            html_eff = format_multi_gradient_html(eff_multi_str, *color_bounds["multiplier"], underline=underlined)
            html_hit = format_multi_gradient_html(cache_multi_str.replace("%", ""), *color_bounds["cache"], compact_hundred=True)
            html_sr = format_multi_gradient_html(sr_multi_str.replace("%", ""), *color_bounds["success"], compact_hundred=True)
            html_tps = format_multi_gradient_html(tps_multi_str, *color_bounds["tps"])
            html_average = format_multi_gradient_html(average_multi_str, *color_bounds["average"])

            ref_cache_str = compact_rate_text(g.get("reference_cache_hit_rate") or "--")
            ref_cache_val = g.get("reference_cache_val")
            if ref_cache_val is not None:
                ref_color = get_metric_color(ref_cache_val, *color_bounds["cache"])
            else:
                ref_color = "#64748B"

            note_str = "• 1h/6h/24h/7d：AIHub 站点各窗统计"
            eff_tip = (f"真实倍率 (1h/6h/24h/7d):\n{eff_multi_str}\n{price_details}\n"
                       f"参考模型 {model_caption}\n{reporting_note}\n{note_str}\n"
                       f"{color_hints['multiplier']}{correction_note}")
            correction_hint = "各窗乘以上报比均值。均值大于 1 时，有值的校正项加下划线。"
            eff_tip += f"\n{correction_hint}"
            if self._show_input_prices:
                prices = input_price_display(g)
                price_values = [corrected_input_price(g, window) for window in RANGES]
                html_eff = format_multi_gradient_html(
                    prices, *color_bounds["price"], raw_values=price_values,
                    underline=[index for index, price_value in enumerate(price_values)
                               if highlight_correction and price_value is not None])
                eff_tip = (f"真实价格（上游币种/百万输入 Token）· 1h/6h/24h/7d\n{prices}\n"
                           f"参考模型 {model_caption} · 缺失显示 --\n{reporting_note}\n"
                           f"{correction_hint}\n{color_hints['price']}")
            hit_tip = f"缓存命中率 (1h/6h/24h/7d):\n{cache_multi_str}\n• 1h实时缓存率: {g.get('cache_hit_rate', '-')}\n{note_str}\n{color_hints['cache']}"
            sr_tip = (f"{success_label} (1h/6h/24h/7d):\n{sr_multi_str}\n{probe_details}\n"
                      f"参考模型 {model_caption}\n{note_str}\n{color_hints['success']}")
            tps_tip = (f"输出速度（tokens/s）· 1h / 6h / 24h / 7d\n{tps_multi_str}\n"
                       f"参考模型 {model_caption}\n{note_str}\n"
                       f"{color_hints['tps']}\n缺少数据的时间窗显示 --")

            sample_percent = g.get("average_sample_percent_by_range") or {}
            sample_scopes = "/".join(
                "全部样本" if sample_percent.get(key) == 100 else (
                    f"最快{sample_percent[key]}%" if sample_percent.get(key) else "官网样本口径未提供")
                for key in ("1h", "6h", "24h", "7d")
            )
            average_tip = (f"TTFT（秒）· 1h / 6h / 24h / 7d\n{average_multi_str}\n"
                           f"参考模型 {model_caption}\n样本范围 {sample_scopes}\n"
                           f"{color_hints['average']}\n"
                           "官网用户首字延迟均值，保留两位有效数字。缺少数据的时间窗显示 --\n"
                           f"{total_duration}")

            has_review = bool(g.get("has_codex_review"))
            rev_tip = g.get("review_tip") or (
                f"审阅 (codex-auto-review): {'🟢 支持' if has_review else '🔴 不支持'}\n供应商: {g.get('code', '')}"
            )
            heat_text, heat_color, heat_tip = _site_score_display(g.get("popularity"), "popularity", 100, 20)
            stars_text, stars_color, stars_tip = _site_score_display(g.get("stars"), "stars", 5, 1)
            heat_html = f"<span style='color: {heat_color}; font-weight: 600;'>{heat_text}</span>"
            stars_html = f"<span style='color: {stars_color}; font-weight: 600;'>{stars_text}</span>"

            if row_idx < len(self._aihub_rows):
                entry = self._aihub_rows[row_idx]
                entry["rating"].bind(g["code"])
                entry["code"] = g["code"]
                for column, key in enumerate(("nom", "eff", "hit", "sr", "average", "tps", "review", "heat", "stars", "ref")):
                    entry[key].setFixedWidth(right_col_widths[column])
                entry["statuses"].set_provider(g, self._provider_tests)
                entry["name"].set_data(code_text, detail=detail, featured=bool(g.get("featured")))

                entry["nom"].setText(f"<span style='color: {nom_color}; font-weight: 700;'>{nom_mult_str}</span>")
                entry["nom"].setToolTip(tip_text)
                entry["eff"].setText(html_eff)
                entry["eff"].setToolTip(eff_tip)
                entry["hit"].setText(html_hit)
                entry["hit"].setToolTip(hit_tip)
                entry["sr"].setText(html_sr)
                entry["sr"].setToolTip(sr_tip)
                entry["ref"].setText(f"<span style='color: {ref_color}; font-weight: 600;'>{ref_cache_str}</span>")
                entry["ref"].setToolTip(f"官方参考缓存率基准:\n{g.get('reference_cache_hit_rate', '--')} ({g.get('code')})\nH 表示 100%\n(来自官方 runtime_cache_1h 全网参考缓存基准)")
                entry["tps"].setText(html_tps)
                entry["tps"].setToolTip(tps_tip)
                entry["average"].setText(html_average)
                entry["average"].setToolTip(average_tip)
                entry["heat"].setText(heat_html)
                entry["heat"].setToolTip(heat_tip)
                entry["stars"].setText(stars_html)
                entry["stars"].setToolTip(stars_tip)
                if "review" in entry:
                    entry["review"].set_supported(has_review, tooltip=rev_tip)

            else:
                entry_dict = {"code": g["code"]}
                statuses = DetectionStatusGrid(size=dot_size, parent=self.aihub_scroll_content_left)
                statuses.setFixedWidth(left_col_widths[1])
                statuses.set_provider(g, self._provider_tests)
                statuses.clicked.connect(
                    lambda _, e=entry_dict: self.history_timeline_requested.emit(e.get("code", ""), "dual")
                )

                c_name = ProviderNameLabel(code_text, detail=detail, scale=self.scale, parent=self.aihub_scroll_content_left)
                c_name.set_data(code_text, detail=detail, featured=bool(g.get("featured")))
                c_name.setFixedWidth(left_col_widths[2])
                c_name.setFixedHeight(data_row_h)

                c_rating = ProviderRatingButton(self.config, left_col_widths[0], 2 * dot_size + 2,
                                                self.aihub_scroll_content_left, square_size=dot_size)
                c_rating.bind(g["code"])

                c_nom = QLabel()
                c_nom.setFont(font_title)
                c_nom.setText(f"<span style='color: {nom_color}; font-weight: 700;'>{nom_mult_str}</span>")
                c_nom.setToolTip(tip_text)
                c_nom.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_nom.setFixedWidth(right_col_widths[0])
                c_nom.setFixedHeight(data_row_h)

                c_eff_multi = QLabel(html_eff)
                c_eff_multi.setFont(font_numbers)
                c_eff_multi.setToolTip(eff_tip)
                c_eff_multi.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_eff_multi.setFixedWidth(right_col_widths[1])
                c_eff_multi.setFixedHeight(data_row_h)

                c_hit_multi = QLabel(html_hit)
                c_hit_multi.setFont(font_numbers)
                c_hit_multi.setToolTip(hit_tip)
                c_hit_multi.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_hit_multi.setFixedWidth(right_col_widths[2])
                c_hit_multi.setFixedHeight(data_row_h)

                c_sr_multi = QLabel(html_sr)
                c_sr_multi.setFont(font_numbers)
                c_sr_multi.setToolTip(sr_tip)
                c_sr_multi.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_sr_multi.setFixedWidth(right_col_widths[3])
                c_sr_multi.setFixedHeight(data_row_h)

                c_heat = QLabel(heat_html)
                c_heat.setTextFormat(Qt.RichText)
                c_heat.setFont(font_numbers)
                c_heat.setToolTip(heat_tip)
                c_heat.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_heat.setFixedWidth(right_col_widths[7])
                c_heat.setFixedHeight(data_row_h)

                c_stars = QLabel(stars_html)
                c_stars.setTextFormat(Qt.RichText)
                c_stars.setFont(font_numbers)
                c_stars.setToolTip(stars_tip)
                c_stars.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_stars.setFixedWidth(right_col_widths[8])
                c_stars.setFixedHeight(data_row_h)

                c_ref = QLabel()
                c_ref.setFont(font_numbers)
                c_ref.setText(f"<span style='color: {ref_color}; font-weight: 600;'>{ref_cache_str}</span>")
                c_ref.setToolTip(f"官方参考缓存率基准:\n{g.get('reference_cache_hit_rate', '--')} ({g.get('code')})\nH 表示 100%\n(来自官方 runtime_cache_1h 全网参考缓存基准)")
                c_ref.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_ref.setFixedWidth(right_col_widths[9])
                c_ref.setFixedHeight(data_row_h)

                c_review = ReviewDot(has_review, scale=self.scale, tooltip=rev_tip, size=dot_size, parent=self.aihub_scroll_content_right)
                c_review.setFixedWidth(right_col_widths[6])
                c_review.setFixedHeight(data_row_h)

                c_tps = QLabel(html_tps)
                c_tps.setTextFormat(Qt.RichText)
                c_tps.setFont(font_numbers)
                c_tps.setToolTip(tps_tip)
                c_tps.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_tps.setFixedWidth(right_col_widths[5])
                c_tps.setFixedHeight(data_row_h)

                c_average = QLabel(html_average)
                c_average.setTextFormat(Qt.RichText)
                c_average.setFont(font_numbers)
                c_average.setToolTip(average_tip)
                c_average.setAlignment(Qt.AlignCenter | Qt.AlignVCenter)
                c_average.setFixedWidth(right_col_widths[4])
                c_average.setFixedHeight(data_row_h)

                self.aihub_grid_left.addWidget(c_rating, row_idx, 0, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_left.addWidget(statuses, row_idx, 1, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_left.addWidget(c_name, row_idx, 2, Qt.AlignLeft | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_nom, row_idx, 0, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_eff_multi, row_idx, 1, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_hit_multi, row_idx, 2, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_sr_multi, row_idx, 3, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_average, row_idx, 4, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_tps, row_idx, 5, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_review, row_idx, 6, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_heat, row_idx, 7, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_stars, row_idx, 8, Qt.AlignCenter | Qt.AlignVCenter)
                self.aihub_grid_right.addWidget(c_ref, row_idx, 9, Qt.AlignCenter | Qt.AlignVCenter)

                entry_dict.update({
                    "statuses": statuses, "name": c_name, "rating": c_rating, "nom": c_nom,
                    "eff": c_eff_multi, "hit": c_hit_multi,
                    "sr": c_sr_multi, "ref": c_ref, "tps": c_tps, "average": c_average,
                    "review": c_review, "heat": c_heat, "stars": c_stars
                })
                self._aihub_rows.append(entry_dict)

            entry = self._aihub_rows[row_idx]
            entry["name"].provider_tip = tip_text
            entry["name"].set_fingerprint(self._fingerprint_record(g.get("group_id")), self._fingerprint_model())
            key = str(g.get("group_id"))
            evidence_row = self._provider_tests.get(key, {}) if isinstance(self._provider_tests, dict) else {}
            self._set_provider_role(entry["name"], g.get("group_id"), evidence_row)
            for widget in (entry.get("statuses"), entry["name"], entry["rating"],
                           entry["nom"], entry["eff"], entry["hit"], entry["sr"], entry["ref"],
                           entry["tps"], entry.get("average"), entry.get("review"),
                           entry.get("heat"), entry.get("stars")):
                if widget:
                    widget.show()

        for extra in self._aihub_rows[len(monitored):]:
            for w in (extra.get("statuses"), extra["name"], extra["rating"], extra["nom"], extra["eff"], extra["hit"], extra["sr"], extra["ref"], extra["tps"], extra.get("average"), extra.get("review"), extra.get("heat"), extra.get("stars")):
                if w:
                    w.hide()

