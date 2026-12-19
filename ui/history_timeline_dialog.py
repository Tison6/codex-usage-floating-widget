"""
AIHub model, candy and official image verification history timeline.
Features:
- Daily rows (1 row per day, latest date at the top).
- Seven days of history with 48 half-hour slots per day.
- Three color-coded layers for model detection, candy and official image verification.
- Interactive hover tooltips and bottom detail inspection card.
- Provider switcher with instant search and filter.
"""

import sys
from html import escape
from typing import Dict, Any, List, Optional
from PyQt5.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFrame, QComboBox, QScrollArea, QGraphicsDropShadowEffect, QSizePolicy, QApplication, QCheckBox
)
from ui.styles import SCROLL_AREA_STYLE
from ui.display_geometry import DialogDisplayFit
from PyQt5.QtCore import pyqtSlot, Qt, QRectF, QPoint, QPointF, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QBrush, QPen, QFont, QCursor

from core.aihub_client import (AIHubClient, effective_multiplier_display, is_banned_provider,
                               report_comparison_display)
from ui.provider_rating import ProviderRatingButton
from ui.relay_view import DetectionStatusGrid
from core.aihub_quality import single_task_name
from ui.manual_iq_gallery import ManualIQGallery
from ui.aihub_automation import BackgroundTask


COLOR_PASSED = QColor("#10B981")     # Emerald Green
COLOR_SUSPECTED = QColor("#F59E0B")  # Amber Orange
COLOR_WRONG = QColor("#EF4444")      # Rose Red
COLOR_EMPTY = QColor("#1E293B")      # Slate Dark
COLOR_FUTURE = COLOR_EMPTY
COLOR_NO_DATA = QColor("#64748B")
COLOR_BORDER = QColor(255, 255, 255, 18)
COLOR_HOVER = QColor("#38BDF8")      # Sky Blue


def image_verification_display(status, label=""):
    label = label or {"passed": "通过", "degraded": "降质", "unverified": "未验证",
                      "no_data": "本时段无新图片审核结果"}.get(status, "无法判断")
    color = {"passed": COLOR_PASSED, "degraded": COLOR_WRONG}.get(status, COLOR_NO_DATA)
    dot = {"passed": "🟢", "degraded": "🔴"}.get(status, "⚪")
    return label, color, dot


def image_record_description(slot):
    published = slot.get("image_sample_time") or "无可用时间"
    description = f"官网图片发布时间（published_at） {published}"
    result_id = slot.get("image_result_id")
    if result_id is not None and result_id != "":
        description += f" · 图片审核记录 ID {result_id}"
    return description


def slot_history_message(slot):
    if slot.get("history_read_error"):
        return "历史读取失败，暂无法确定缺失的时段结果，请稍后重试。"
    if slot.get("has_sample") or slot.get("image_status") in ("passed", "degraded", "unverified"):
        return ""
    if slot.get("was_queried"):
        return "已查询供应商列表，但没有本时段的新检测结果。上游可能仍返回较早的结果。"
    return "未采样 / 无历史记录，可能未运行或查询未成功。"


class TimelineCanvas(QWidget):
    """
    High-performance custom-painted 24-hour timeline grid.
    Renders one daily row with model, candy and official image verification layers.
    The legacy mode name "dual" remains supported by existing callers.
    """

    slot_hovered = pyqtSignal(dict)   # Emits hovered slot dict or empty dict
    slot_clicked = pyqtSignal(dict)   # Emits clicked slot dict

    def __init__(self, parent=None):
        super().__init__(parent)
        self.timeline_data: Dict[str, Any] = {}
        self.mode: str = "dual"
        self.selected_slot_key: Optional[str] = None  # f"{day_idx}_{slot_idx}"
        self.hovered_slot_key: Optional[str] = None
        self.hovered_slot_info: Optional[Dict[str, Any]] = None

        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        # Layout metrics
        self.label_width = 82
        self.summary_width = 132
        self.header_height = 23
        self.cell_height_dual = 33
        self.row_padding = 3
        self.cell_gap = 2

        # Pre-cached fonts to prevent runtime allocations and float-type crashes
        self.font_axis = QFont("Segoe UI", 8)
        self.font_day_normal = QFont("Segoe UI", 8, QFont.Normal)
        self.font_day_bold = QFont("Segoe UI", 8, QFont.Bold)
        self.font_summary = QFont("Segoe UI", 7, QFont.Bold)

        # Pre-cached brushes and pens for 60fps zero-allocation painting
        self.brush_passed = QBrush(COLOR_PASSED)
        self.brush_suspected = QBrush(COLOR_SUSPECTED)
        self.brush_wrong = QBrush(COLOR_WRONG)
        self.brush_empty = QBrush(COLOR_EMPTY)
        self.brush_no_data = QBrush(COLOR_NO_DATA)
        self.brush_future = QBrush(COLOR_FUTURE)

        self.pen_hover = QPen(COLOR_HOVER, 1.5)
        self.pen_select = QPen(QColor("#FFFFFF"), 1.5)
        self.pen_tick = QPen(QColor(255, 255, 255, 12), 1, Qt.DotLine)
        self.pen_none = Qt.NoPen

    def set_data(self, data: Dict[str, Any], mode: str = "dual"):
        self.timeline_data = data
        self.mode = "dual"
        self.selected_slot_key = None
        self.hovered_slot_key = None
        self.hovered_slot_info = None
        self.setToolTip("")
        self._update_geometry()
        self.update()

    def set_mode(self, mode: str):
        self.mode = "dual"
        self._update_geometry()
        self.update()

    def _update_geometry(self):
        daily_rows = self.timeline_data.get("daily_rows", [])
        num_days = max(1, len(daily_rows))
        row_h = self.cell_height_dual
        total_h = self.header_height + num_days * (row_h + self.row_padding) + 4
        self.setFixedHeight(total_h)

    def _get_grid_metrics(self):
        w = max(400, self.width())
        grid_left = self.label_width + 8
        grid_right = w - self.summary_width - 8
        grid_width = max(100, grid_right - grid_left)
        slots_per_day = self.timeline_data.get("slots_per_day", 48)
        cell_w = (grid_width - (slots_per_day - 1) * self.cell_gap) / max(1, slots_per_day)
        return grid_left, grid_width, slots_per_day, cell_w

    def _get_status_brush(self, status: Optional[str], is_future: bool) -> QBrush:
        if is_future:
            return self.brush_future
        if status == "no_data":
            return self.brush_no_data
        if status == "passed":
            return self.brush_passed
        if status in ("suspected", "inconclusive"):
            return self.brush_suspected
        if status in ("wrong", "failed"):
            return self.brush_wrong
        return self.brush_empty

    def _get_candy_brush(self, status: Optional[str], is_future: bool) -> QBrush:
        if is_future:
            return self.brush_future
        if status == "no_data":
            return self.brush_no_data
        if status == "correct":
            return self.brush_passed
        if status == "wrong":
            return self.brush_wrong
        return self.brush_empty

    def _get_image_brush(self, status: Optional[str], is_future: bool) -> QBrush:
        if is_future:
            return self.brush_future
        if status == "passed":
            return self.brush_passed
        if status == "degraded":
            return self.brush_wrong
        return self.brush_no_data

    def paintEvent(self, event):
        daily_rows = self.timeline_data.get("daily_rows", [])
        if not daily_rows:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        grid_left, grid_width, slots_per_day, cell_w = self._get_grid_metrics()
        row_h = self.cell_height_dual
        layer_h = (row_h - 2) / 3.0

        # -------------------------------------------------------------
        # 1. Header Time Axis (00:00, 02:00, ... 24:00)
        # -------------------------------------------------------------
        painter.setFont(self.font_axis)
        painter.setPen(QColor("#64748B"))

        painter.drawText(QRectF(4, 2, self.label_width, 18), Qt.AlignLeft | Qt.AlignVCenter, "日期")
        summary_left = grid_left + grid_width + 8
        painter.drawText(QRectF(summary_left, 2, self.summary_width, 18), Qt.AlignLeft | Qt.AlignVCenter, "当日概览 (检测/糖果/图片)")

        for hour in range(0, 25, 2):
            frac = hour / 24.0
            x = grid_left + frac * grid_width
            label = f"{hour:02d}:00" if hour < 24 else "24h"
            t_rect = QRectF(x - 18, 2, 36, 16)
            painter.drawText(t_rect, Qt.AlignCenter, label)

            painter.setPen(self.pen_tick)
            painter.drawLine(QPointF(x, 18), QPointF(x, self.height() - 6))
            painter.setPen(QColor("#64748B"))

        # -------------------------------------------------------------
        # 2. Daily Rows (Latest day on top)
        # -------------------------------------------------------------
        for d_idx, day_info in enumerate(daily_rows):
            y = self.header_height + d_idx * (row_h + self.row_padding)

            is_today = day_info.get("is_today", False)
            painter.setFont(self.font_day_bold if is_today else self.font_day_normal)
            if is_today:
                painter.setPen(QColor("#38BDF8"))
            elif d_idx == 1:
                painter.setPen(QColor("#94A3B8"))
            else:
                painter.setPen(QColor("#64748B"))

            label_rect = QRectF(4, y, self.label_width, row_h)
            painter.drawText(label_rect, Qt.AlignLeft | Qt.AlignVCenter, day_info.get("display_label", ""))

            summaries = (
                ("🎯", "det", "det_passed"),
                ("🍬", "candy", "candy_correct"),
                ("🖼", "image", "image_passed"),
            )
            for layer, (symbol, prefix, count_key) in enumerate(summaries):
                passed = day_info.get(count_key, 0)
                total = day_info.get(prefix + "_total", 0)
                rate = day_info.get(prefix + "_rate_str", "--")
                ratio = passed / max(1, total)
                color = COLOR_PASSED if ratio >= 0.9 else COLOR_WRONG
                if prefix == "det" and 0.7 <= ratio < 0.9:
                    color = COLOR_SUSPECTED
                if not total or rate == "--":
                    color = COLOR_NO_DATA
                summary_rect = QRectF(summary_left, y + layer * (layer_h + 1), self.summary_width, layer_h)
                painter.setFont(self.font_summary)
                painter.setPen(color)
                painter.drawText(summary_rect, Qt.AlignLeft | Qt.AlignVCenter, f"{symbol} {rate} ({passed}/{total})")

            # Each time slot has three layers in the same order as the summary.
            slots = day_info.get("slots", [])
            for s_idx, slot in enumerate(slots):
                x = grid_left + s_idx * (cell_w + self.cell_gap)
                slot_key = f"{d_idx}_{s_idx}"
                is_hovered = (self.hovered_slot_key == slot_key)
                is_selected = (self.selected_slot_key == slot_key)
                is_future = slot.get("is_future", False)

                painter.setPen(self.pen_none)
                brushes = (
                    self._get_status_brush(slot.get("det_status"), is_future),
                    self._get_candy_brush(slot.get("candy_status"), is_future),
                    self._get_image_brush(slot.get("image_status"), is_future),
                )
                for layer, brush in enumerate(brushes):
                    cell = QRectF(x, y + layer * (layer_h + 1), cell_w, layer_h)
                    painter.setBrush(brush)
                    painter.drawRoundedRect(cell, 1.5, 1.5)

                # Highlight outline if hovered or selected
                if is_hovered or is_selected:
                    full_r = QRectF(x - 1, y - 1, cell_w + 2, row_h + 2)
                    painter.setPen(self.pen_select if is_selected else self.pen_hover)
                    painter.setBrush(Qt.NoBrush)
                    painter.drawRoundedRect(full_r, 2.5, 2.5)

        painter.end()

    def _get_status_color(self, status: Optional[str], is_future: bool) -> QColor:
        if is_future:
            return COLOR_FUTURE
        if status == "passed":
            return COLOR_PASSED
        elif status in ("suspected", "inconclusive"):
            return COLOR_SUSPECTED
        elif status in ("wrong", "failed"):
            return COLOR_WRONG
        elif status == "no_data":
            return COLOR_NO_DATA
        else:
            return COLOR_EMPTY

    def _get_candy_color(self, status: Optional[str], is_future: bool) -> QColor:
        if is_future:
            return COLOR_FUTURE
        if status == "correct":
            return COLOR_PASSED
        elif status == "wrong":
            return COLOR_WRONG
        elif status == "no_data":
            return COLOR_NO_DATA
        else:
            return COLOR_EMPTY

    def mouseMoveEvent(self, event):
        slot_key, slot_info = self._get_slot_at_pos(event.pos())
        if slot_key != self.hovered_slot_key:
            self.hovered_slot_key = slot_key
            self.hovered_slot_info = slot_info
            self.update()
            if slot_info:
                self.slot_hovered.emit(slot_info)
                self._show_slot_tooltip(slot_info, event.globalPos())
            else:
                self.slot_hovered.emit({})
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self.hovered_slot_key is not None:
            self.hovered_slot_key = None
            self.hovered_slot_info = None
            self.update()
            self.slot_hovered.emit({})
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            slot_key, slot_info = self._get_slot_at_pos(event.pos())
            if slot_info:
                self.selected_slot_key = slot_key
                self.update()
                self.slot_clicked.emit(slot_info)
        super().mousePressEvent(event)

    def _get_slot_at_pos(self, pos: QPoint):
        daily_rows = self.timeline_data.get("daily_rows", [])
        if not daily_rows:
            return None, None

        grid_left, grid_width, slots_per_day, cell_w = self._get_grid_metrics()
        row_h = self.cell_height_dual

        px = pos.x()
        py = pos.y()

        # Check vertical range
        if py < self.header_height:
            return None, None

        d_idx = int((py - self.header_height) // (row_h + self.row_padding))
        if d_idx < 0 or d_idx >= len(daily_rows):
            return None, None
        if (py - self.header_height) % (row_h + self.row_padding) >= row_h:
            return None, None

        # Check horizontal range
        if px < grid_left or px > grid_left + grid_width:
            return None, None

        s_idx = int((px - grid_left) // (cell_w + self.cell_gap))
        if s_idx < 0 or s_idx >= slots_per_day:
            return None, None
        if px - grid_left - s_idx * (cell_w + self.cell_gap) > cell_w:
            return None, None

        day_info = daily_rows[d_idx]
        slots = day_info.get("slots", [])
        if s_idx < len(slots):
            slot = slots[s_idx]
            info = {
                "day_index": d_idx,
                "date_str": day_info.get("date_str"),
                "display_label": day_info.get("display_label"),
                "slot_index": s_idx,
                "time_range": slot.get("time_range"),
                "det_status": slot.get("det_status"),
                "det_label": slot.get("det_label"),
                "candy_status": slot.get("candy_status"),
                "candy_label": slot.get("candy_label"),
                "candy_ans": slot.get("candy_ans"),
                "image_status": slot.get("image_status"),
                "image_label": slot.get("image_label"),
                "image_sample_time": slot.get("image_sample_time"),
                "image_result_id": slot.get("image_result_id"),
                "model": slot.get("model"),
                "reason": slot.get("reason"),
                "sample_time": slot.get("sample_time"),
                "eff": slot.get("eff"),
                "cache": slot.get("cache"),
                "sr": slot.get("sr"),
                "is_future": slot.get("is_future"),
                "has_sample": slot.get("has_sample", False),
                "was_queried": slot.get("was_queried", False),
                "history_read_error": slot.get("history_read_error", False),
            }
            return f"{d_idx}_{s_idx}", info

        return None, None

    def _show_slot_tooltip(self, slot: Dict[str, Any], global_pos: QPoint):
        if slot.get("is_future"):
            self.setToolTip(f"{slot.get('display_label')} {slot.get('time_range')}\n⏱ 未到时间")
            return

        date_lbl = slot.get("display_label", "")
        time_range = slot.get("time_range", "")
        det_lbl = slot.get("det_label") or "无法判断"
        candy_lbl = slot.get("candy_label") or "无法判断"
        image_lbl, _, _ = image_verification_display(slot.get("image_status"), slot.get("image_label"))
        candy_ans = slot.get("candy_ans", "")
        sample_time = slot.get("sample_time")
        model = slot.get("model", "")
        reason = slot.get("reason", "")

        candy_desc = f"{candy_lbl} (回答: {candy_ans})" if candy_ans else candy_lbl

        lines = [
            f"📅 {date_lbl} [{time_range}]",
            f"🎯 模型真实性检测: {det_lbl} (测试目标: {model or '默认'})",
            f"🍬 糖果题实测结果: {candy_desc}",
            f"🖼 官网图片审核 · {image_lbl}",
            image_record_description(slot),
        ]
        message = slot_history_message(slot)
        if message:
            lines.append(message)
        if reason:
            lines.append(f"📝 官方检测说明: {reason}")
        if slot.get("eff") is not None or slot.get("cache") is not None or slot.get("sr") is not None:
            eff_s = f"{slot['eff']:.2f}x" if slot.get("eff") is not None else "--"
            c_s = f"{slot['cache']:.1f}%" if slot.get("cache") is not None else "--"
            sr_s = f"{slot['sr']:.1f}%" if slot.get("sr") is not None else "--"
            lines.append(f"⚡ 链路实测指标: 真实倍率 {eff_s} · 缓存率 {c_s} · 成功率 {sr_s}")
        if sample_time:
            lines.append(f"⏱ 时段记录采样时间 · {sample_time}")

        self.setToolTip("<qt>" + "<br>".join(escape(line) for line in lines) + "</qt>")


class TimelineIQGallery(ManualIQGallery):
    def _record_loaded(self, version, record, error):
        super()._record_loaded(version, record, error)
        if error or not record or self._selected_record != version:
            return
        selected_task = single_task_name(record.get("expected"))
        if selected_task:
            for button in self.buttons:
                if button.name != selected_task:
                    button.set_result("", button.context, "本轮未测")


class AIHubHistoryDialog(QDialog):
    """
    Modern dark-themed popup dialog for inspecting 24-hour probe timeline history.
    """

    filters_changed = pyqtSignal()

    def __init__(self, aihub_client: AIHubClient, initial_code: str = "", initial_dimension: str = "dual", parent=None, automation=None):
        super().__init__(parent)
        self.aihub_client = aihub_client
        self.automation = automation
        ancestor = parent
        while self.automation is None and ancestor is not None:
            self.automation = getattr(ancestor, "aihub_automation", None)
            ancestor = ancestor.parentWidget()
        self.current_code = initial_code
        self.current_dimension = "dual"  # Legacy name for the three-layer view.
        self.current_granularity = 30    # 30 mins (48 blocks/day)
        self.current_days = 7            # 7 days
        self.featured_codes = set()
        self._timeline_task = None
        self._image_history_task = None
        self._image_history_generation = -1
        self._timeline_generation = 0
        self._timeline_closed = False
        self.finished.connect(self._on_finished)

        # Available provider codes (filter out any banned or offline providers)
        self.all_providers = []
        if self.aihub_client.cached_data:
            self.all_providers = self.aihub_client.cached_data.get("all_providers", [])
        if not self.all_providers and not hasattr(parent, "aihub_snapshot_updated") and not hasattr(parent, "refresh_provider_list"):
            try:
                data = self.aihub_client.fetch_data()
                self.all_providers = data.get("all_providers", [])
            except Exception:
                pass

        self.all_providers = [p for p in self.all_providers if not is_banned_provider(p.get("code", ""), p)]

        if (not self.current_code or is_banned_provider(self.current_code)) and self.all_providers:
            self.current_code = self.all_providers[0]["code"]

        self.init_window()
        self.init_ui()
        self.refresh_history({"all_providers": self.all_providers})

    def init_window(self):
        self.setWindowTitle("AIHub 探针实测与质量历史 (24h时间轴)")
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setSizeGripEnabled(True)
        self.resize(1080, 860)
        self._display_fit = DialogDisplayFit(self, 1080, 860, refresh=self._refresh_display_previews)

    def _refresh_display_previews(self):
        self._size_timeline()
        self.iq_gallery.refresh_previews()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._size_timeline()

    def _size_timeline(self):
        if not hasattr(self, "content_scroll"):
            return
        day_height = self.canvas.cell_height_dual + self.canvas.row_padding
        days = max(1, min(self.current_days, len(self.canvas.timeline_data.get("daily_rows", []))))
        full_height = self.canvas.header_height + days * day_height + 6
        root_margins = self.layout().contentsMargins()
        content_layout = self.content_scroll.widget().layout()
        other_height = content_layout.minimumSize().height() - self.timeline_scroll.minimumHeight()
        available_height = self.height() - root_margins.top() - root_margins.bottom() - other_height
        self.timeline_scroll.setFixedHeight(min(full_height, max(80, available_height - 14)))

    def init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)

        container = QWidget(self)
        container.setObjectName("HistoryContainer")
        container.setStyleSheet("""
            QWidget#HistoryContainer {
                background-color: rgba(18, 22, 31, 0.98);
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 12px;
            }
        """)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(22)
        shadow.setColor(QColor(0, 0, 0, 190))
        shadow.setOffset(0, 4)
        container.setGraphicsEffect(shadow)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(4)

        # -------------------------------------------------------------
        # 1. Header Bar: Title + Provider Selector + Close Button
        # -------------------------------------------------------------
        header = QHBoxLayout()
        header.setSpacing(4)

        title_lbl = QLabel("📊 AIHub 质量历史")
        title_lbl.setWordWrap(False)
        title_lbl.setToolTip(
            "近 7 天，每格 30 分钟。上层为模型检测，中层为糖果题，下层为官网图片审核。\n"
            "官网图片审核按 published_at 的真实发布时间归入时段。")
        title_lbl.setStyleSheet("font-size: 13px; font-weight: 700; color: #F1F5F9;")
        header.addWidget(title_lbl)

        self.use_group = QPushButton("使用该分组")
        self.use_group.setCursor(Qt.PointingHandCursor)
        self.use_group.setAutoDefault(False)
        self.use_group.setStyleSheet("""
            QPushButton { background: #B91C1C; color: white; border: 1px solid #EF4444;
                          border-radius: 4px; font-size: 10px; font-weight: 700; padding: 3px 8px; }
            QPushButton:hover { background: #DC2626; }
            QPushButton:pressed { background: #991B1B; }
            QPushButton:disabled { background: #61262D; border-color: #88404A; color: #FECACA; }
        """)
        self.use_group.clicked.connect(self._use_current_group)
        header.addWidget(self.use_group)
        self.switch_note = QLabel()
        self.switch_note.setTextFormat(Qt.PlainText)
        self.switch_note.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.switch_note.setStyleSheet("color: #CBD5E1; font-size: 10px;")
        header.addWidget(self.switch_note, 1)
        if hasattr(self.automation, "main_switch_finished"):
            self.automation.main_switch_finished.connect(self._main_switch_finished)
            self.automation.updated.connect(self._update_switch_button)

        # Provider Selector ComboBox
        self.combo_provider = QComboBox()
        self.combo_provider.setToolTip("供应商")
        self.combo_provider.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.combo_provider.setStyleSheet("""
            QComboBox {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 4px;
                color: #38BDF8;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 8px;
                min-width: 100px;
            }
            QComboBox QAbstractItemView {
                background: #1E293B;
                color: #F8FAFC;
                selection-background-color: #3B82F6;
                padding: 3px;
            }
            QComboBox[featured="true"] { color: #FBBF24; }
            QComboBox[excluded="true"] { color: #94A3B8; }
        """)
        self.combo_provider.currentIndexChanged.connect(self._on_provider_changed)
        header.addWidget(self.combo_provider)

        self.cb_exclude = QCheckBox("剔除")
        self.cb_exclude.setStyleSheet("""
            QCheckBox { color: #F87171; font-size: 10px; spacing: 4px; }
            QCheckBox::indicator {
                width: 12px;
                height: 12px;
                border: 1px solid #B45353;
                border-radius: 2px;
                background: #20242C;
            }
            QCheckBox::indicator:hover { border-color: #F87171; }
            QCheckBox::indicator:checked { background: #EF4444; }
        """)
        self.cb_exclude.setToolTip("剔除当前供应商，自动和手动监控均生效；取消勾选可恢复")
        self.cb_exclude.toggled.connect(self._on_exclusion_toggled)
        header.addWidget(self.cb_exclude)
        self.rating = ProviderRatingButton(getattr(self.aihub_client, "config", None), parent=self)
        header.addWidget(self.rating)
        evaluation = QLabel("评价")
        evaluation.setStyleSheet("color: #94A3B8; font-size: 10px;")
        header.addWidget(evaluation)
        detection = QLabel("检测")
        detection.setStyleSheet("color: #94A3B8; font-size: 10px;")
        detection.setToolTip(DetectionStatusGrid.legend)
        header.addWidget(detection)
        self.provider_detection = DetectionStatusGrid(size=5, parent=self, clickable=False)
        header.addWidget(self.provider_detection)
        if self.automation is not None and hasattr(self.automation, "provider_tests_updated"):
            self.automation.provider_tests_updated.connect(self._update_provider_detection)

        self.cb_featured = QCheckBox("精选")
        self.cb_featured.setStyleSheet("""
            QCheckBox { color: #FBBF24; font-size: 10px; spacing: 4px; }
            QCheckBox::indicator {
                width: 12px; height: 12px; border: 1px solid #A88020;
                border-radius: 2px; background: #20242C;
            }
            QCheckBox::indicator:checked { background: #FBBF24; }
        """)
        self.cb_featured.setToolTip("即时保存精选供应商，名称显示金色。剔除优先，已剔除供应商暂停监控与手动检测。")
        self.cb_featured.toggled.connect(self._on_featured_toggled)
        header.addWidget(self.cb_featured)

        # Close button
        btn_close = QPushButton("✕")
        btn_close.setFixedSize(24, 24)
        btn_close.setCursor(Qt.PointingHandCursor)
        btn_close.setStyleSheet("""
            QPushButton {
                background: rgba(255, 255, 255, 0.08);
                color: #94A3B8;
                border: none;
                border-radius: 12px;
                font-size: 12px;
                font-weight: 700;
            }
            QPushButton:hover {
                background: rgba(239, 68, 68, 0.3);
                color: #EF4444;
            }
        """)
        btn_close.clicked.connect(self.close)

        header.addWidget(btn_close)
        layout.addLayout(header)

        # -------------------------------------------------------------
        # 3. Provider Live Overview Banner
        # -------------------------------------------------------------
        self.banner_frame = QFrame()
        self.banner_frame.setObjectName("ProviderOverview")
        self.banner_frame.setStyleSheet("""
            QFrame#ProviderOverview {
                background: transparent;
                border: none;
            }
            QFrame#ProviderOverview QLabel { background: transparent; border: none; padding: 0px; }
        """)
        banner_lay = QVBoxLayout(self.banner_frame)
        banner_lay.setContentsMargins(6, 0, 6, 0)
        banner_lay.setSpacing(2)

        self.lbl_provider_detail = QLabel()
        self.lbl_provider_detail.setTextFormat(Qt.PlainText)
        self.lbl_provider_detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.lbl_provider_detail.setStyleSheet("font-size: 10px; color: #94A3B8;")
        banner_lay.addWidget(self.lbl_provider_detail)

        self.lbl_banner_info = QLabel("正在加载供应商历史...")
        self.lbl_banner_info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.lbl_banner_info.setStyleSheet("font-size: 10px; color: #CBD5E1;")
        banner_lay.addWidget(self.lbl_banner_info)
        layout.addWidget(self.banner_frame)

        # -------------------------------------------------------------
        # 4. Timeline Grid Canvas inside Scroll Area
        # -------------------------------------------------------------
        scroll = QScrollArea()
        self.timeline_scroll = scroll
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(SCROLL_AREA_STYLE)
        scroll.viewport().setStyleSheet("background: transparent; border: none;")

        self.canvas = TimelineCanvas(self)
        self.canvas.slot_hovered.connect(self._on_slot_hovered)
        self.canvas.slot_clicked.connect(self._on_slot_clicked)
        scroll.setWidget(self.canvas)
        layout.addWidget(scroll)

        # -------------------------------------------------------------
        # 5. Detail Inspector Panel (Shows details of hovered / clicked cell)
        # -------------------------------------------------------------
        self.inspect_frame = QFrame()
        self.inspect_frame.setObjectName("TimelineInspector")
        self.inspect_frame.setStyleSheet("""
            QFrame#TimelineInspector {
                background: rgba(0, 0, 0, 0.4);
                border: 1px solid rgba(56, 189, 248, 0.25);
                border-radius: 6px;
            }
            QFrame#TimelineInspector QLabel { background: transparent; border: none; padding: 0px; }
        """)
        inspect_lay = QHBoxLayout(self.inspect_frame)
        inspect_lay.setContentsMargins(8, 3, 8, 3)
        inspect_lay.setSpacing(8)

        self.lbl_inspect_title = QLabel("💡 鼠标移动或点击上方时间方格，查看具体时间段实测详情")
        self.lbl_inspect_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.lbl_inspect_title.setStyleSheet("font-size: 10px; font-weight: 700; color: #38BDF8;")
        inspect_lay.addWidget(self.lbl_inspect_title, 3)

        self.lbl_inspect_desc = QLabel("查看模型检测、糖果题回答、官网图片审核及其发布时间，以及当时链路倍率、缓存率与成功率。")
        self.lbl_inspect_desc.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.lbl_inspect_desc.setTextFormat(Qt.PlainText)
        self.lbl_inspect_desc.setStyleSheet("font-size: 9.5px; color: #94A3B8;")
        inspect_lay.addWidget(self.lbl_inspect_desc, 2)

        layout.addWidget(self.inspect_frame)

        self.iq_gallery = TimelineIQGallery(self.automation, self)
        self.iq_gallery.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout.addWidget(self.iq_gallery, 1)

        # -------------------------------------------------------------
        # 6. Legend & Footer Bar
        # -------------------------------------------------------------
        legend = QLabel(
            "<span style='color:#10B981'>● 通过 / 答案正确</span>　"
            "<span style='color:#F59E0B'>● 疑似 / 证据不足</span>　"
            "<span style='color:#EF4444'>● 未通过 / 图片降质</span>　"
            "<span style='color:#94A3B8'>● 未验证 / 未知 / 无新结果</span>　"
            "<span style='color:#64748B'>● 未采样 / 未来</span>"
        )
        legend.setStyleSheet("font-size: 9px;")
        legend.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        legend.setToolTip(legend.text())
        layout.addWidget(legend)

        self.content_scroll = QScrollArea(self)
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.NoFrame)
        self.content_scroll.setStyleSheet(SCROLL_AREA_STYLE + "\nQScrollArea { background: transparent; }")
        self.content_scroll.viewport().setStyleSheet("background: transparent;")
        self.content_scroll.setWidget(container)
        root.addWidget(self.content_scroll)
        self._size_timeline()

    def refresh_history(self, data):
        self.featured_codes = set(self.aihub_client.get_featured_providers())
        self.all_providers = data.get("all_providers", [])
        self.combo_provider.blockSignals(True)
        self.combo_provider.clear()
        for provider in self.all_providers:
            code = provider["code"]
            self.combo_provider.addItem("", code)
            self._update_provider_item(self.combo_provider.count() - 1, provider)
        index = self.combo_provider.findData(self.current_code)
        if index < 0 and self.current_code:
            self.combo_provider.addItem(self.current_code, self.current_code)
            index = self.combo_provider.count() - 1
        self.combo_provider.setCurrentIndex(max(0, index))
        self.current_code = self.combo_provider.currentData() or ""
        self.combo_provider.blockSignals(False)
        self._refresh_provider_colors()
        self.load_data()

    def _update_provider_item(self, index, provider):
        image_label, _, image_dot = image_verification_display(
            provider.get("image_verification_status"), provider.get("image_verification_label"))
        det_dot = provider.get("detection_dot") or "⚪"
        candy_dot = provider.get("candy_dot") or "⚪"
        self.combo_provider.setItemText(index, f"{det_dot}{candy_dot}{image_dot} {provider.get('code', '')}")
        tooltip = (f"检测 · {provider.get('detection_label') or '无法判断'}\n"
                   f"糖果 · {provider.get('candy_label') or '无法判断'}\n官网图片审核 · {image_label}")
        self.combo_provider.setItemData(index, tooltip, Qt.ToolTipRole)
        if index == self.combo_provider.currentIndex():
            self.combo_provider.setToolTip(tooltip)

    def _update_provider_detection(self, _records=None):
        self.provider_detection.set_provider(
            self._detection_provider, getattr(self.automation, "provider_tests", {}))

    def _switch_target(self):
        provider = next((p for p in self.all_providers if p.get("code") == self.current_code), {})
        group_id = str(provider.get("group_id") or "")
        if (not group_id.isdecimal() or int(group_id) <= 0
                or is_banned_provider(self.current_code, provider) or self.cb_exclude.isChecked()):
            return None
        return int(group_id)

    def _update_switch_button(self, *_):
        target = self._switch_target()
        active = (getattr(self.automation, "status", {}) or {}).get("main_group_id")
        pending = getattr(self.automation, "main_switch_target", None)
        current = target is not None and str(active) == str(target)
        enabled = target is not None and hasattr(self.automation, "manage_keys")
        self.use_group.setEnabled(enabled and not current and pending is None)
        self.use_group.setText("切换中…" if pending is not None else "当前主分组" if current else "使用该分组")
        self.use_group.setToolTip(f"将主 Key 切换到 {self.current_code}" if enabled else "当前分组不可切换，请检查分组和剔除状态")

    def _use_current_group(self):
        target = self._switch_target()
        if target is None or not self.use_group.isEnabled():
            return
        self.switch_note.setText(f"正在切换至 {self.current_code}…")
        self.switch_note.setToolTip(self.switch_note.text())
        self.automation.manage_keys("main", target)

    def _main_switch_finished(self, target, error):
        if self._timeline_closed:
            return
        self._update_switch_button()
        code = next((p["code"] for p in self.all_providers if str(p.get("group_id")) == str(target)), str(target))
        text = f"{code} · {error}" if error else f"主 Key 已切换至 {code}"
        self.switch_note.setText(text)
        self.switch_note.setToolTip(text)

    def load_data(self):
        self._timeline_generation += 1
        self._detection_provider = next(
            (p for p in self.all_providers if p.get("code") == self.current_code), {})
        self._update_provider_detection()
        self.cb_exclude.blockSignals(True)
        self.cb_exclude.setChecked(self.current_code in self.aihub_client.get_excluded_providers())
        self.cb_exclude.setEnabled(bool(self.current_code))
        self.cb_exclude.blockSignals(False)
        self._update_switch_button()
        self.rating.bind(self.current_code)
        self.cb_featured.blockSignals(True)
        self.cb_featured.setChecked(self.current_code in self.featured_codes)
        self.cb_featured.setEnabled(bool(self.current_code))
        self.cb_featured.blockSignals(False)
        if not self.current_code:
            self.lbl_provider_detail.setText("暂无供应商说明")
            self.iq_gallery.set_provider({})
            self.canvas.set_data({}, mode=self.current_dimension)
            self.lbl_banner_info.setText("暂无供应商历史")
            self.lbl_inspect_title.setText("请选择供应商查看历史")
            self.lbl_inspect_desc.setText("")
            return

        self.canvas.set_data({}, mode=self.current_dimension)
        self.lbl_banner_info.setText("正在读取历史…")
        provider = next((p for p in self.all_providers if p.get("code") == self.current_code), {})
        self.iq_gallery.set_provider({**provider, "code": self.current_code,
                                      "is_excluded": self.cb_exclude.isChecked()})
        self.lbl_inspect_title.setText("请选择时段查看详情")
        self.lbl_inspect_desc.setText("")
        if self._timeline_task is None and not self._timeline_closed:
            self._start_timeline_read()

    def _on_finished(self, _result):
        self._timeline_closed = True

    def closeEvent(self, event):
        self._timeline_closed = True
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._display_fit.fit()
        if self._timeline_closed:
            self._timeline_closed = False
            self.load_data()

    def _start_timeline_read(self):
        generation = self._timeline_generation
        code, days, granularity = self.current_code, self.current_days, self.current_granularity
        client = self.aihub_client
        self._timeline_task = BackgroundTask(
            lambda: client.get_provider_timeline_data(code, days, granularity), self)
        self._timeline_task.generation = generation
        self._timeline_task.completed.connect(self._timeline_finished)
        self._timeline_task.start()

    @pyqtSlot(object, str)
    def _timeline_finished(self, result, error):
        task = self.sender()
        if task is self._timeline_task:
            self._timeline_loaded(task.generation, result, error)

    def _timeline_loaded(self, generation, result, error):
        task, self._timeline_task = self._timeline_task, None
        if task:
            task.deleteLater()
        if self._timeline_closed:
            return
        if generation != self._timeline_generation:
            if self.current_code:
                self._start_timeline_read()
            return
        if error:
            self.lbl_banner_info.setText("历史读取失败，请重新选择供应商或稍后重试。")
            return
        self._display_timeline(result, refresh_gallery=False)
        self._start_image_history_read()

    def _start_image_history_read(self):
        if (self._timeline_closed or self._timeline_task is not None or self._image_history_task is not None
                or self._image_history_generation == self._timeline_generation):
            return
        provider = next((p for p in self.all_providers if p.get("code") == self.current_code), {})
        if provider.get("detections_enabled") is not True:
            return
        generation = self._timeline_generation
        code, days, granularity = self.current_code, self.current_days, self.current_granularity
        client = self.aihub_client

        def backfill():
            client.refresh_provider_image_history(code)
            return client.get_provider_timeline_data(code, days, granularity)

        self._image_history_generation = generation
        self._image_history_task = BackgroundTask(backfill, self)
        self._image_history_task.generation = generation
        self._image_history_task.completed.connect(self._image_history_finished)
        self._image_history_task.start()

    @pyqtSlot(object, str)
    def _image_history_finished(self, result, error):
        task = self.sender()
        if task is not self._image_history_task:
            return
        self._image_history_task = None
        generation = task.generation
        task.deleteLater()
        if self._timeline_closed:
            return
        if generation != self._timeline_generation:
            self._start_image_history_read()
            return
        if error:
            self.lbl_banner_info.setToolTip("官网图片历史暂未补齐，可重新打开重试。")
            return
        self._display_timeline(result, refresh_gallery=False)

    def _display_timeline(self, tl_data, refresh_gallery=True):
        # Update banner
        cached_provider = next((p for p in self.all_providers if p.get("code") == self.current_code), {})
        prov = {**cached_provider, **(tl_data.get("provider") or {})}
        self._detection_provider = prov
        self._update_provider_detection()
        detail = (prov.get("public_detail") or "").strip()
        self.lbl_provider_detail.setText(" ".join(detail.splitlines()) or "暂无供应商说明")
        self.lbl_provider_detail.setToolTip(escape(detail).replace("\n", "<br>"))
        if refresh_gallery:
            self.iq_gallery.set_provider({**prov, "code": self.current_code,
                                          "is_excluded": self.cb_exclude.isChecked()})
        provider_index = self.combo_provider.findData(self.current_code)
        if provider_index >= 0:
            self._update_provider_item(provider_index, {**prov, "code": self.current_code})
        self._refresh_provider_colors()
        self._update_banner(tl_data)
        self.canvas.set_data(tl_data, mode=self.current_dimension)
        self._size_timeline()

    def _update_banner(self, tl_data):
        cached_provider = next((p for p in self.all_providers if p.get("code") == self.current_code), {})
        prov = {**cached_provider, **(tl_data.get("provider") or {})}
        det_dot = prov.get("detection_dot") or "⚪"
        det_lbl = prov.get("detection_label") or "未检"
        candy_dot = prov.get("candy_dot") or "⚪"
        candy_lbl = prov.get("candy_label") or "--"
        image_lbl, image_color, image_dot = image_verification_display(
            prov.get("image_verification_status"), prov.get("image_verification_label"))
        nom_mult = prov.get("multiplier_str") or "--"
        eff_mult = escape(prov.get("effective_multiplier_str") or "--")
        values, corrections = effective_multiplier_display(cached_provider)
        if "1h" in corrections:
            eff_mult = f"<u>{values[0]}x</u>"
        sr_str = prov.get("success_rate_str") or "--"
        cache_str = prov.get("cache_hit_rate") or "--"

        daily_rows = tl_data.get("daily_rows", [])
        total_det_tested = sum(r.get("det_total", 0) for r in daily_rows)
        total_det_passed = sum(r.get("det_passed", 0) for r in daily_rows)
        total_candy_tested = sum(r.get("candy_total", 0) for r in daily_rows)
        total_candy_correct = sum(r.get("candy_correct", 0) for r in daily_rows)
        total_image_tested = sum(r.get("image_total", 0) for r in daily_rows)
        total_image_passed = sum(r.get("image_passed", 0) for r in daily_rows)

        det_rate = f"{(total_det_passed / total_det_tested * 100):.1f}%" if total_det_tested > 0 else "--"
        candy_rate = f"{(total_candy_correct / total_candy_tested * 100):.1f}%" if total_candy_tested > 0 else "--"
        image_rate = f"{(total_image_passed / total_image_tested * 100):.1f}%" if total_image_tested > 0 else "--"
        image_rate_color = COLOR_NO_DATA if not total_image_tested else (
            COLOR_PASSED if total_image_passed == total_image_tested else COLOR_WRONG)
        name_color = self.combo_provider.currentData(Qt.ForegroundRole).name()
        report_badge, report_details = report_comparison_display(cached_provider)
        badge_html = (f" · <b style='color: #F59E0B;'>⚠ {escape(report_badge)}</b>" if report_badge else "")

        b_text = (
            f"<b>供应商</b> <span style='color: {name_color}; font-weight: 700;'>{escape(self.current_code)}</span> "
            f"| <b>当前检测</b> {escape(det_dot)} {escape(det_lbl)} | <b>当前糖果</b> {escape(candy_dot)} {escape(candy_lbl)} "
            f"| <b>官网图片审核</b> {image_dot} <b style='color: {image_color.name()};'>{escape(image_lbl)}</b> "
            f"| <b>倍率</b> {escape(nom_mult)} (1h 实折 {eff_mult}) | <b>缓存</b> {escape(cache_str)} "
            f"| <b>成功率</b> {escape(sr_str)}{badge_html}<br>"
            f"<span style='color: #94A3B8;'>历史统计 ({self.current_days}天): "
            f"模型检测通过率 <b style='color: #10B981;'>{det_rate}</b> ({total_det_passed}/{total_det_tested}) · "
            f"糖果题通过率 <b style='color: #10B981;'>{candy_rate}</b> ({total_candy_correct}/{total_candy_tested}) · "
            f"官网图片审核通过率 <b style='color: {image_rate_color.name()};'>{image_rate}</b> ({total_image_passed}/{total_image_tested})</span>"
        )
        warning = tl_data.get("history_warning")
        if warning:
            b_text = f"<span style='color: #F59E0B;'>{escape(warning)}</span><br>" + b_text
        self.lbl_banner_info.setText(b_text)
        details_html = "<br>".join(escape(text) for text in (report_details, *corrections.values()))
        self.lbl_banner_info.setToolTip(f"{b_text}<hr>{details_html}")

    def _refresh_provider_colors(self):
        excluded = set(self.aihub_client.get_excluded_providers())
        for index in range(self.combo_provider.count()):
            code = self.combo_provider.itemData(index)
            color = "#94A3B8" if code in excluded else (
                "#FBBF24" if code in self.featured_codes else "#38BDF8")
            self.combo_provider.setItemData(index, QColor(color), Qt.ForegroundRole)
        self.combo_provider.setProperty("featured", self.current_code in self.featured_codes)
        self.combo_provider.setProperty("excluded", self.current_code in excluded)
        self.combo_provider.style().unpolish(self.combo_provider)
        self.combo_provider.style().polish(self.combo_provider)
        self.combo_provider.update()

    def _on_featured_toggled(self, checked):
        if not self.current_code:
            return
        featured = set(self.aihub_client.get_featured_providers())
        if checked:
            featured.add(self.current_code)
        else:
            featured.discard(self.current_code)
        try:
            saved = self.aihub_client.set_featured_providers(sorted(featured))
        except Exception:
            saved = False
        if saved is False:
            self.cb_featured.blockSignals(True)
            self.cb_featured.setChecked(self.current_code in self.featured_codes)
            self.cb_featured.blockSignals(False)
            self.cb_featured.setToolTip("精选保存失败，请重试")
            return
        self.featured_codes = featured
        self.cb_featured.setToolTip("已保存。精选名称显示金色，剔除优先。")
        self._refresh_provider_colors()
        if self.canvas.timeline_data:
            self._update_banner(self.canvas.timeline_data)
        self.filters_changed.emit()

    def _on_exclusion_toggled(self, checked: bool):
        if not self.current_code:
            return
        excluded = set(self.aihub_client.get_excluded_providers())
        if checked:
            excluded.add(self.current_code)
        else:
            excluded.discard(self.current_code)
        self.aihub_client.set_excluded_providers(sorted(excluded))
        self._update_switch_button()
        self.iq_gallery.excluded = checked
        self.iq_gallery._update_button()
        self._refresh_provider_colors()
        if self.canvas.timeline_data:
            self._update_banner(self.canvas.timeline_data)
        self.filters_changed.emit()

    def _set_dimension(self, dim: str = "dual"):
        self.current_dimension = "dual"
        self.canvas.set_mode("dual")

    def _on_provider_changed(self, idx: int):
        code = self.combo_provider.itemData(idx)
        self.combo_provider.setToolTip(self.combo_provider.itemData(idx, Qt.ToolTipRole) or "")
        if code and code != self.current_code:
            self.current_code = code
            self._refresh_provider_colors()
            self.load_data()

    def _on_slot_hovered(self, slot: Dict[str, Any]):
        if not slot:
            return
        self._display_slot_details(slot)

    def _on_slot_clicked(self, slot: Dict[str, Any]):
        if not slot:
            return
        self._display_slot_details(slot, is_pinned=True)

    def _display_slot_details(self, slot: Dict[str, Any], is_pinned: bool = False):
        if slot.get("is_future"):
            self.lbl_inspect_title.setText(f"⏱ {slot.get('display_label')} {slot.get('time_range')} (未到时间)")
            self.lbl_inspect_desc.setText("该时段尚未发生，等待后续检测与图片审核记录。")
            self.inspect_frame.setToolTip(self.lbl_inspect_title.text() + "<br>" + self.lbl_inspect_desc.text())
            return

        date_lbl = slot.get("display_label", "")
        time_range = slot.get("time_range", "")
        det_lbl = slot.get("det_label") or "无法判断"
        det_st = slot.get("det_status", "")
        candy_lbl = slot.get("candy_label") or "无法判断"
        candy_st = slot.get("candy_status", "")
        candy_ans = slot.get("candy_ans", "")
        model = slot.get("model", "")
        reason = slot.get("reason", "")
        image_lbl, image_color, _ = image_verification_display(slot.get("image_status"), slot.get("image_label"))

        det_color = "#10B981" if det_st == "passed" else ("#F59E0B" if det_st in ("suspected", "inconclusive") else ("#EF4444" if det_st in ("wrong", "failed") else "#64748B"))
        candy_color = "#10B981" if candy_st == "correct" else ("#EF4444" if candy_st == "wrong" else "#64748B")

        ans_desc = f"(回答: {escape(str(candy_ans))})" if candy_ans else ""
        pin_tag = " 📌 [已选定]" if is_pinned else ""

        self.lbl_inspect_title.setText(
            f"⏱ <b>{escape(date_lbl or '')} [{escape(time_range or '')}]</b>{pin_tag}  "
            f"🎯 模型检测 · <b style='color: {det_color};'>{escape(det_lbl)}</b> ({escape(model or '默认')})  "
            f"🍬 糖果题实测 · <b style='color: {candy_color};'>{escape(candy_lbl)}</b> {ans_desc}  "
            f"🖼 官网图片审核 · <b style='color: {image_color.name()};'>{escape(image_lbl)}</b>"
        )

        eff_s = f"{slot['eff']:.2f}x" if slot.get("eff") is not None else "--"
        c_s = f"{slot['cache']:.1f}%" if slot.get("cache") is not None else "--"
        sr_s = f"{slot['sr']:.1f}%" if slot.get("sr") is not None else "--"
        details = [image_record_description(slot)]
        message = slot_history_message(slot)
        if message:
            details.append(message)
        if reason:
            details.append(f"官方检测说明 · {reason}")
        if slot.get("sample_time"):
            details.append(f"时段记录采样时间 · {slot['sample_time']}")
        if slot.get("eff") is not None or slot.get("cache") is not None or slot.get("sr") is not None:
            details.append(f"瞬时真实倍率 {eff_s} · 实测缓存率 {c_s} · 接口成功率 {sr_s}")
        self.lbl_inspect_desc.setText(" · ".join(" ".join(detail.splitlines()) for detail in details))
        self.inspect_frame.setToolTip(self.lbl_inspect_title.text() + "<br>" + "<br>".join(map(escape, details)))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_pos = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if event.buttons() == Qt.LeftButton and hasattr(self, "_drag_pos"):
            self.move(event.globalPos() - self._drag_pos)
            event.accept()
