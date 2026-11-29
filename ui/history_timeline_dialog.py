"""
AIHub Inspection & Candy Question 24-Hour History Timeline Dialog.
Features:
- Daily rows (1 row per day, latest date at the top).
- 24-hour horizontal time axis with configurable granularity (30m / 15m / 1h).
- Color-coded cells for Model Detection (🟢 通过 / 🟠 疑似 / 🔴 失败 / ⚪ 无数据)
  and Candy Question (🟢 通过 / 🔴 不通过 / ⚪ 无数据).
- Interactive hover tooltips and bottom detail inspection card.
- Provider switcher with instant search and filter.
"""

import sys
from typing import Dict, Any, List, Optional
from PyQt5.QtWidgets import (
    QDialog, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFrame, QComboBox, QScrollArea, QGraphicsDropShadowEffect, QSizePolicy, QApplication, QCheckBox, QToolButton
)
from PyQt5.QtCore import Qt, QRectF, QPoint, QPointF, pyqtSignal, QEvent, QSize
from PyQt5.QtGui import QColor, QPainter, QBrush, QPen, QFont, QCursor, QIcon, QPixmap

from core.aihub_client import AIHubClient, is_banned_provider


COLOR_PASSED = QColor("#10B981")     # Emerald Green
COLOR_SUSPECTED = QColor("#F59E0B")  # Amber Orange
COLOR_WRONG = QColor("#EF4444")      # Rose Red
COLOR_EMPTY = QColor("#1E293B")      # Slate Dark
COLOR_FUTURE = COLOR_EMPTY
COLOR_NO_DATA = QColor("#94A3B8")
COLOR_BORDER = QColor(255, 255, 255, 18)
COLOR_HOVER = QColor("#38BDF8")      # Sky Blue


class TimelineCanvas(QWidget):
    """
    High-performance custom-painted 24-hour timeline grid.
    Renders 1 row per day (today at top down to 7 days) in dual-dimension mode:
    top half = Model Detection, bottom half = Candy Question.
    """

    slot_hovered = pyqtSignal(dict)   # Emits hovered slot dict or empty dict
    slot_clicked = pyqtSignal(dict)   # Emits clicked slot dict

    def __init__(self, parent=None):
        super().__init__(parent)
        self.timeline_data: Dict[str, Any] = {}
        self.mode: str = "dual"  # Locked to dual dimension
        self.selected_slot_key: Optional[str] = None  # f"{day_idx}_{slot_idx}"
        self.hovered_slot_key: Optional[str] = None
        self.hovered_slot_info: Optional[Dict[str, Any]] = None

        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        # Layout metrics
        self.label_width = 82
        self.summary_width = 110
        self.header_height = 28
        self.cell_height_dual = 28
        self.row_padding = 6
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
        total_h = self.header_height + num_days * (row_h + self.row_padding) + 16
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

    def paintEvent(self, event):
        daily_rows = self.timeline_data.get("daily_rows", [])
        if not daily_rows:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        grid_left, grid_width, slots_per_day, cell_w = self._get_grid_metrics()
        row_h = self.cell_height_dual
        half_h = (row_h - 1) / 2.0

        # -------------------------------------------------------------
        # 1. Header Time Axis (00:00, 02:00, ... 24:00)
        # -------------------------------------------------------------
        painter.setFont(self.font_axis)
        painter.setPen(QColor("#64748B"))

        painter.drawText(QRectF(4, 2, self.label_width, 18), Qt.AlignLeft | Qt.AlignVCenter, "日期")
        summary_left = grid_left + grid_width + 8
        painter.drawText(QRectF(summary_left, 2, self.summary_width, 18), Qt.AlignLeft | Qt.AlignVCenter, "当日概览 (检测/糖果)")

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

            # Right Summary Badge: Dual split summary (Top: Model Detection, Bottom: Candy Question)
            sum_rect_det = QRectF(summary_left, y, self.summary_width, half_h)
            sum_rect_candy = QRectF(summary_left, y + half_h + 1, self.summary_width, half_h)

            det_rate_str = day_info.get("det_rate_str", "--")
            det_cnt_str = f"{day_info.get('det_passed', 0)}/{day_info.get('det_total', 0)}"
            d_rate = day_info.get("det_passed", 0) / max(1, day_info.get("det_total", 1))
            c_det_rate = "#10B981" if d_rate >= 0.9 else ("#F59E0B" if d_rate >= 0.7 else "#EF4444")
            if det_rate_str == "--":
                c_det_rate = "#64748B"

            painter.setFont(self.font_summary)
            painter.setPen(QColor(c_det_rate))
            painter.drawText(sum_rect_det, Qt.AlignLeft | Qt.AlignVCenter, f"🎯 {det_rate_str} ({det_cnt_str})")

            candy_rate_str = day_info.get("candy_rate_str", "--")
            candy_cnt_str = f"{day_info.get('candy_correct', 0)}/{day_info.get('candy_total', 0)}"
            c_rate = day_info.get("candy_correct", 0) / max(1, day_info.get("candy_total", 1))
            c_candy_rate = "#10B981" if c_rate >= 0.9 else "#EF4444"
            if candy_rate_str == "--":
                c_candy_rate = "#64748B"

            painter.setFont(self.font_summary)
            painter.setPen(QColor(c_candy_rate))
            painter.drawText(sum_rect_candy, Qt.AlignLeft | Qt.AlignVCenter, f"🍬 {candy_rate_str} ({candy_cnt_str})")

            # Slots Grid for this Day: Always dual-dimension split cells
            slots = day_info.get("slots", [])
            for s_idx, slot in enumerate(slots):
                x = grid_left + s_idx * (cell_w + self.cell_gap)
                slot_key = f"{d_idx}_{s_idx}"
                is_hovered = (self.hovered_slot_key == slot_key)
                is_selected = (self.selected_slot_key == slot_key)
                is_future = slot.get("is_future", False)

                # Split cell: top half is detection, bottom half is candy
                r_det = QRectF(x, y, cell_w, half_h)
                r_candy = QRectF(x, y + half_h + 1, cell_w, half_h)

                b_det = self._get_status_brush(slot.get("det_status"), is_future)
                b_candy = self._get_candy_brush(slot.get("candy_status"), is_future)

                painter.setPen(self.pen_none)
                painter.setBrush(b_det)
                painter.drawRoundedRect(r_det, 1.5, 1.5)

                painter.setBrush(b_candy)
                painter.drawRoundedRect(r_candy, 1.5, 1.5)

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
        row_h = self.cell_height_dual if self.mode == "dual" else self.cell_height_single

        px = pos.x()
        py = pos.y()

        # Check vertical range
        if py < self.header_height:
            return None, None

        d_idx = int((py - self.header_height) // (row_h + self.row_padding))
        if d_idx < 0 or d_idx >= len(daily_rows):
            return None, None

        # Check horizontal range
        if px < grid_left or px > grid_left + grid_width:
            return None, None

        s_idx = int((px - grid_left) // (cell_w + self.cell_gap))
        if s_idx < 0 or s_idx >= slots_per_day:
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
                "model": slot.get("model"),
                "reason": slot.get("reason"),
                "sample_time": slot.get("sample_time"),
                "eff": slot.get("eff"),
                "cache": slot.get("cache"),
                "sr": slot.get("sr"),
                "is_future": slot.get("is_future"),
                "has_sample": slot.get("has_sample", False),
                "was_queried": slot.get("was_queried", False),
            }
            return f"{d_idx}_{s_idx}", info

        return None, None

    def _show_slot_tooltip(self, slot: Dict[str, Any], global_pos: QPoint):
        if slot.get("is_future"):
            self.setToolTip(f"{slot.get('display_label')} {slot.get('time_range')}\n⏱ 未到时间")
            return

        date_lbl = slot.get("display_label", "")
        time_range = slot.get("time_range", "")
        det_lbl = slot.get("det_label", "")
        candy_lbl = slot.get("candy_label", "")
        candy_ans = slot.get("candy_ans", "")
        sample_time = slot.get("sample_time")
        model = slot.get("model", "")
        reason = slot.get("reason", "")

        if not slot.get("has_sample"):
            message = "已查询供应商列表，但没有本时段的新检测结果。查询成功不代表上游执行了新检测。" if slot.get("was_queried") else "未采样 / 无历史记录，可能未运行或查询未成功"
            self.setToolTip(f"📅 {date_lbl} [{time_range}]\n{message}")
            return

        candy_desc = f"{candy_lbl} (回答: {candy_ans})" if candy_ans else candy_lbl

        lines = [
            f"📅 {date_lbl} [{time_range}]",
            f"🎯 模型真实性检测: {det_lbl} (测试目标: {model or '默认'})",
            f"🍬 糖果题实测结果: {candy_desc}",
        ]
        if reason:
            lines.append(f"📝 官方检测说明: {reason}")
        if slot.get("eff") is not None or slot.get("cache") is not None or slot.get("sr") is not None:
            eff_s = f"{slot['eff']:.2f}x" if slot.get("eff") is not None else "--"
            c_s = f"{slot['cache']:.1f}%" if slot.get("cache") is not None else "--"
            sr_s = f"{slot['sr']:.1f}%" if slot.get("sr") is not None else "--"
            lines.append(f"⚡ 链路实测指标: 真实倍率 {eff_s} · 缓存率 {c_s} · 成功率 {sr_s}")
        if sample_time:
            lines.append(f"⏱ 采样时间: {sample_time}")

        self.setToolTip("\n".join(lines))


class HistoryPreviewButton(QToolButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(100)

    def sizeHint(self):
        return QSize(144, 100)

    def minimumSizeHint(self):
        return QSize(70, 100)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setIconSize(QSize(max(1, self.width() - 8), self.height() - 24))


class AIHubHistoryDialog(QDialog):
    """
    Modern dark-themed popup dialog for inspecting 24-hour probe timeline history.
    """

    filters_changed = pyqtSignal()

    def __init__(self, aihub_client: AIHubClient, initial_code: str = "", initial_dimension: str = "dual", parent=None):
        super().__init__(parent)
        self.aihub_client = aihub_client
        self.current_code = initial_code
        self.current_dimension = "dual"  # Always dual dimension
        self.current_granularity = 30    # 30 mins (48 blocks/day)
        self.current_days = 7            # 7 days
        self._preview_code = None
        self._preview_group = None
        self._preview_urls = {}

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
        from ui.pelican_viewer import PelicanDownloadManager
        self._image_manager = PelicanDownloadManager.instance()
        self._image_manager.history_ready.connect(self._on_preview_history)
        self._image_manager.history_error.connect(self._on_preview_error)
        self._image_manager.image_loaded.connect(self._on_preview_image)
        self._image_manager.image_failed.connect(self._on_preview_image_failed)
        self.finished.connect(self._disconnect_previews)
        self.refresh_history({"all_providers": self.all_providers})

    def init_window(self):
        self.setWindowTitle("AIHub 探针实测与质量历史 (24h时间轴)")
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(760, 540)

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
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(6)

        # -------------------------------------------------------------
        # 1. Header Bar: Title + Provider Selector + Close Button
        # -------------------------------------------------------------
        header = QHBoxLayout()
        header.setSpacing(8)

        title_lbl = QLabel("📊 AIHub 探针实测与质量历史 (24h时间轴)")
        title_lbl.setStyleSheet("font-size: 13px; font-weight: 700; color: #F1F5F9;")
        header.addWidget(title_lbl)

        header.addStretch()

        # Provider Selector ComboBox
        lbl_sel = QLabel("供应商:")
        lbl_sel.setStyleSheet("font-size: 10px; color: #94A3B8; font-weight: 600;")
        header.addWidget(lbl_sel)

        self.combo_provider = QComboBox()
        self.combo_provider.setStyleSheet("""
            QComboBox {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 4px;
                color: #38BDF8;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 8px;
                min-width: 140px;
            }
            QComboBox QAbstractItemView {
                background: #1E293B;
                color: #F8FAFC;
                selection-background-color: #3B82F6;
                padding: 3px;
            }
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
        # 2. Control Row: Dual Dimension Badge + Granularity + Days
        # -------------------------------------------------------------
        ctrl_frame = QFrame()
        ctrl_frame.setStyleSheet("""
            QFrame {
                background: rgba(255, 255, 255, 0.03);
                border: 1px solid rgba(255, 255, 255, 0.06);
                border-radius: 6px;
            }
        """)
        ctrl_lay = QHBoxLayout(ctrl_frame)
        ctrl_lay.setContentsMargins(8, 4, 8, 4)
        ctrl_lay.setSpacing(8)

        lbl_mode_badge = QLabel("📋 双维度时序 (上半格: 🎯模型真实性检测 · 下半格: 🍬糖果题实测)")
        lbl_mode_badge.setStyleSheet("""
            QLabel {
                background: rgba(56, 189, 248, 0.12);
                border: 1px solid rgba(56, 189, 248, 0.3);
                border-radius: 4px;
                color: #38BDF8;
                font-size: 10px;
                font-weight: 700;
                padding: 3px 8px;
            }
        """)
        ctrl_lay.addWidget(lbl_mode_badge)

        ctrl_lay.addStretch()

        # Granularity
        lbl_gran = QLabel("时序格数:")
        lbl_gran.setStyleSheet("font-size: 10px; font-weight: 700; color: #CBD5E1;")
        ctrl_lay.addWidget(lbl_gran)

        self.combo_gran = QComboBox()
        self.combo_gran.addItems(["30分钟 / 格 (48格/天) [推荐]", "15分钟 / 格 (96格/天)", "1小时 / 格 (24格/天)"])
        self.combo_gran.setStyleSheet("""
            QComboBox {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 4px;
                color: #CBD5E1;
                font-size: 9.5px;
                padding: 1px 6px;
            }
        """)
        self.combo_gran.currentIndexChanged.connect(self._on_granularity_changed)
        ctrl_lay.addWidget(self.combo_gran)

        # Days
        self.combo_days = QComboBox()
        self.combo_days.addItems(["近 7 天历史", "近 3 天历史", "仅今天"])
        self.combo_days.setStyleSheet("""
            QComboBox {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 4px;
                color: #CBD5E1;
                font-size: 9.5px;
                padding: 1px 6px;
            }
        """)
        self.combo_days.currentIndexChanged.connect(self._on_days_changed)
        ctrl_lay.addWidget(self.combo_days)

        layout.addWidget(ctrl_frame)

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
        self.lbl_provider_detail.setWordWrap(True)
        self.lbl_provider_detail.setStyleSheet("font-size: 10px; color: #94A3B8;")
        banner_lay.addWidget(self.lbl_provider_detail)

        self.lbl_banner_info = QLabel("正在加载供应商历史...")
        self.lbl_banner_info.setStyleSheet("font-size: 10px; color: #CBD5E1;")
        banner_lay.addWidget(self.lbl_banner_info)
        layout.addWidget(self.banner_frame)

        # -------------------------------------------------------------
        # 4. Timeline Grid Canvas inside Scroll Area
        # -------------------------------------------------------------
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("""
            QScrollArea {
                background: transparent;
                border: 1px solid rgba(255, 255, 255, 0.06);
                border-radius: 6px;
            }
            QScrollBar:vertical {
                background: rgba(0, 0, 0, 0.2);
                width: 6px;
                border-radius: 3px;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 0.18);
                border-radius: 3px;
            }
        """)
        scroll.viewport().setStyleSheet("background: transparent; border: none;")

        self.canvas = TimelineCanvas(self)
        scroll.setMinimumHeight(
            self.canvas.header_height
            + 4 * (self.canvas.cell_height_dual + self.canvas.row_padding)
            + 4
        )
        self.canvas.slot_hovered.connect(self._on_slot_hovered)
        self.canvas.slot_clicked.connect(self._on_slot_clicked)
        scroll.setWidget(self.canvas)
        layout.addWidget(scroll, 1)

        # -------------------------------------------------------------
        # 5. Detail Inspector Panel (Shows details of hovered / clicked cell)
        # -------------------------------------------------------------
        self.inspect_frame = QFrame()
        self.inspect_frame.setObjectName("TimelineInspector")
        self.inspect_frame.setFixedHeight(48)
        self.inspect_frame.setStyleSheet("""
            QFrame#TimelineInspector {
                background: rgba(0, 0, 0, 0.4);
                border: 1px solid rgba(56, 189, 248, 0.25);
                border-radius: 6px;
            }
            QFrame#TimelineInspector QLabel { background: transparent; border: none; padding: 0px; }
        """)
        inspect_lay = QVBoxLayout(self.inspect_frame)
        inspect_lay.setContentsMargins(8, 4, 8, 4)
        inspect_lay.setSpacing(2)

        self.lbl_inspect_title = QLabel("💡 鼠标移动或点击上方时间方格，查看具体时间段实测详情")
        self.lbl_inspect_title.setStyleSheet("font-size: 10px; font-weight: 700; color: #38BDF8;")
        inspect_lay.addWidget(self.lbl_inspect_title)

        self.lbl_inspect_desc = QLabel("支持查看模型真实性检测（测试目标/结论）、糖果题回答（21为通过）以及当时链路瞬时倍率、缓存率与成功率。")
        self.lbl_inspect_desc.setStyleSheet("font-size: 9.5px; color: #94A3B8;")
        inspect_lay.addWidget(self.lbl_inspect_desc)

        layout.addWidget(self.inspect_frame)

        previews = QHBoxLayout()
        previews.setSpacing(4)
        self.preview_buttons = []
        for _ in range(4):
            button = HistoryPreviewButton()
            button.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
            button.setText("暂无实测图")
            button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            button.setStyleSheet("""
                QToolButton {
                    color: #94A3B8;
                    background: #171C25;
                    border: 1px solid #303B48;
                    border-radius: 4px;
                    font-size: 9px;
                    padding: 2px;
                }
                QToolButton:hover { border-color: #38BDF8; }
            """)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(self._open_provider_images)
            previews.addWidget(button, 1)
            self.preview_buttons.append(button)
        layout.addLayout(previews)

        # -------------------------------------------------------------
        # 6. Legend & Footer Bar
        # -------------------------------------------------------------
        footer = QHBoxLayout()
        footer.setSpacing(10)

        # Legend dots
        legend_items = [
            ("🟢", "#10B981", "通过 / 答案正确 (21)"),
            ("🟠", "#F59E0B", "疑似 / 证据不足"),
            ("🔴", "#EF4444", "未通过 / 答案错误"),
            ("⚪", "#94A3B8", "已查询，无本时段结果"),
            ("⬛", "#1E293B", "未采样 / 未来"),
        ]
        for emo, col, desc in legend_items:
            lbl_leg = QLabel(f"<span style='color: {col}; font-weight: 700;'>{emo}</span> <span style='font-size: 9px; color: #94A3B8;'>{desc}</span>")
            footer.addWidget(lbl_leg)

        lbl_split_desc = QLabel("<span style='font-size: 9px; color: #38BDF8; font-weight: 700;'>[方格结构: 上半格=模型检测 · 下半格=糖果题]</span>")
        footer.addWidget(lbl_split_desc)

        footer.addStretch()

        btn_ok = QPushButton("确定")
        btn_ok.setCursor(Qt.PointingHandCursor)
        btn_ok.setStyleSheet("""
            QPushButton {
                background: #10B981;
                color: #FFFFFF;
                border: none;
                border-radius: 4px;
                padding: 4px 18px;
                font-size: 10.5px;
                font-weight: 700;
            }
            QPushButton:hover {
                background: #059669;
            }
        """)
        btn_ok.clicked.connect(self.close)
        footer.addWidget(btn_ok)
        layout.addLayout(footer)

        root.addWidget(container)

    def refresh_history(self, data):
        self.all_providers = data.get("all_providers", [])
        self.combo_provider.blockSignals(True)
        self.combo_provider.clear()
        for provider in self.all_providers:
            code = provider["code"]
            self.combo_provider.addItem(
                f'{provider.get("detection_dot", "")}{provider.get("candy_dot", "")} {code}', code
            )
        index = self.combo_provider.findData(self.current_code)
        if index < 0 and self.current_code:
            self.combo_provider.addItem(self.current_code, self.current_code)
            index = self.combo_provider.count() - 1
        self.combo_provider.setCurrentIndex(max(0, index))
        self.current_code = self.combo_provider.currentData() or ""
        self.combo_provider.blockSignals(False)
        self.load_data()

    def load_data(self):
        self.cb_exclude.blockSignals(True)
        self.cb_exclude.setChecked(self.current_code in self.aihub_client.get_excluded_providers())
        self.cb_exclude.setEnabled(bool(self.current_code))
        self.cb_exclude.blockSignals(False)
        if not self.current_code:
            self.lbl_provider_detail.setText("暂无供应商说明")
            return

        # Fetch timeline data from AIHubClient
        tl_data = self.aihub_client.get_provider_timeline_data(
            code=self.current_code,
            days=self.current_days,
            granularity_mins=self.current_granularity
        )

        # Update banner
        prov = tl_data.get("provider") or {}
        cached_provider = next((p for p in self.all_providers if p.get("code") == self.current_code), {})
        detail = (prov.get("public_detail") or cached_provider.get("public_detail") or "").strip()
        self.lbl_provider_detail.setText(detail or "暂无供应商说明")
        if self._preview_code != self.current_code or self._preview_group != (prov or cached_provider).get("group_id"):
            self._load_previews({**cached_provider, **prov})
        det_dot = prov.get("detection_dot", "⚪")
        det_lbl = prov.get("detection_label", "未检")
        candy_dot = prov.get("candy_dot", "⚪")
        candy_lbl = prov.get("candy_label", "--")
        nom_mult = prov.get("multiplier_str", "--")
        eff_mult = prov.get("effective_multiplier_str") or "--"
        sr_str = prov.get("success_rate_str", "--")
        cache_str = prov.get("cache_hit_rate", "--")

        daily_rows = tl_data.get("daily_rows", [])
        total_det_tested = sum(r.get("det_total", 0) for r in daily_rows)
        total_det_passed = sum(r.get("det_passed", 0) for r in daily_rows)
        total_candy_tested = sum(r.get("candy_total", 0) for r in daily_rows)
        total_candy_correct = sum(r.get("candy_correct", 0) for r in daily_rows)

        det_rate = f"{(total_det_passed / total_det_tested * 100):.1f}%" if total_det_tested > 0 else "--"
        candy_rate = f"{(total_candy_correct / total_candy_tested * 100):.1f}%" if total_candy_tested > 0 else "--"

        b_text = (
            f"<b>供应商:</b> <span style='color: #38BDF8; font-weight: 700;'>{self.current_code}</span> "
            f"| <b>当前检测:</b> {det_dot} {det_lbl} | <b>当前糖果:</b> {candy_dot} {candy_lbl} "
            f"| <b>倍率:</b> {nom_mult} (实折 {eff_mult}) | <b>缓存:</b> {cache_str} | <b>成功率:</b> {sr_str}<br>"
            f"<span style='color: #94A3B8;'>历史统计 ({self.current_days}天): "
            f"模型检测通过率 <b style='color: #10B981;'>{det_rate}</b> ({total_det_passed}/{total_det_tested}) · "
            f"糖果题通过率 <b style='color: #10B981;'>{candy_rate}</b> ({total_candy_correct}/{total_candy_tested})</span>"
        )
        self.lbl_banner_info.setText(b_text)

        # Update canvas
        self.canvas.set_data(tl_data, mode=self.current_dimension)

    def _load_previews(self, provider):
        self._preview_code = self.current_code
        self._preview_group = provider.get("group_id")
        self._preview_urls.clear()
        for button in self.preview_buttons:
            button.setIcon(QIcon())
            button.setText("加载中…" if self._preview_group is not None else "暂无实测图")
            button.setToolTip("点击查看全部实测图")
        if self._preview_group is not None:
            self._image_manager.request_history(self.aihub_client, self._preview_group)
        else:
            self._on_preview_history(None, provider.get("operator_images") or [])

    def _on_preview_history(self, group_id, items):
        if group_id != self._preview_group:
            return
        self._preview_urls.clear()
        images = sorted(
            (item for item in items if item.get("url")),
            key=lambda item: str(item.get("published_at") or item.get("published_at_str") or ""),
            reverse=True,
        )[:4]
        for index, button in enumerate(self.preview_buttons):
            button.setIcon(QIcon())
            if index >= len(images):
                button.setText("暂无实测图")
                continue
            item = images[index]
            url = item["url"]
            timestamp = str(item.get("published_at_str") or item.get("published_at") or "")
            button.setText(timestamp[:19].replace("T", " ") or "实测图")
            button.setToolTip(f"{timestamp}\n点击查看全部实测图")
            self._preview_urls.setdefault(url, []).append(button)
            self._image_manager.request_image(url)

    def _on_preview_image(self, url, image):
        for button in self._preview_urls.get(url, []):
            button.setIcon(QIcon(QPixmap.fromImage(image)))

    def _on_preview_error(self, group_id, error):
        if group_id == self._preview_group:
            for button in self.preview_buttons:
                button.setText("图片获取失败，点击重试")

    def _on_preview_image_failed(self, url):
        for button in self._preview_urls.get(url, []):
            button.setText("图片加载失败，点击查看")

    def _disconnect_previews(self, result):
        self._preview_group = None
        self._preview_urls.clear()
        self._image_manager.history_ready.disconnect(self._on_preview_history)
        self._image_manager.history_error.disconnect(self._on_preview_error)
        self._image_manager.image_loaded.disconnect(self._on_preview_image)
        self._image_manager.image_failed.disconnect(self._on_preview_image_failed)

    def _open_provider_images(self):
        provider = next((p for p in self.all_providers if p.get("code") == self.current_code), None)
        if not provider:
            return
        from ui.pelican_viewer import PelicanViewerDialog
        dialog = PelicanViewerDialog(provider, aihub_client=self.aihub_client, parent=self)
        try:
            dialog.exec_()
        finally:
            dialog.deleteLater()

    def _on_exclusion_toggled(self, checked: bool):
        if not self.current_code:
            return
        excluded = set(self.aihub_client.get_excluded_providers())
        if checked:
            excluded.add(self.current_code)
        else:
            excluded.discard(self.current_code)
        self.aihub_client.set_excluded_providers(sorted(excluded))
        self.filters_changed.emit()

    def _set_dimension(self, dim: str = "dual"):
        self.current_dimension = "dual"
        self.canvas.set_mode("dual")

    def _on_granularity_changed(self, idx: int):
        if idx == 0:
            self.current_granularity = 30
        elif idx == 1:
            self.current_granularity = 15
        else:
            self.current_granularity = 60
        self.load_data()

    def _on_days_changed(self, idx: int):
        if idx == 0:
            self.current_days = 7
        elif idx == 1:
            self.current_days = 3
        else:
            self.current_days = 1
        self.load_data()

    def _on_provider_changed(self, idx: int):
        code = self.combo_provider.itemData(idx)
        if code and code != self.current_code:
            self.current_code = code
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
            self.lbl_inspect_desc.setText("该时段尚未发生，等待探针后续自动采样。")
            return

        if not slot.get("has_sample"):
            self.lbl_inspect_title.setText(f"⏱ {slot.get('display_label', '')} [{slot.get('time_range', '')}]")
            self.lbl_inspect_desc.setText(
                "已查询供应商列表，但没有本时段的新检测结果。上游可能仍返回较早的结果。" if slot.get("was_queried")
                else "该时段未采样或无历史记录，可能未运行或查询未成功。"
            )
            return

        date_lbl = slot.get("display_label", "")
        time_range = slot.get("time_range", "")
        det_lbl = slot.get("det_label", "")
        det_st = slot.get("det_status", "")
        candy_lbl = slot.get("candy_label", "")
        candy_st = slot.get("candy_status", "")
        candy_ans = slot.get("candy_ans", "")
        model = slot.get("model", "")
        reason = slot.get("reason", "")

        det_color = "#10B981" if det_st == "passed" else ("#F59E0B" if det_st in ("suspected", "inconclusive") else ("#EF4444" if det_st in ("wrong", "failed") else "#64748B"))
        candy_color = "#10B981" if candy_st == "correct" else ("#EF4444" if candy_st == "wrong" else "#64748B")

        ans_desc = f"(回答: {candy_ans})" if candy_ans else ""
        pin_tag = " 📌 [已选定]" if is_pinned else ""

        self.lbl_inspect_title.setText(
            f"⏱ <b>{date_lbl} [{time_range}]</b>{pin_tag}  "
            f"🎯 模型检测: <b style='color: {det_color};'>{det_lbl}</b> ({model or '默认'})  "
            f"🍬 糖果题实测: <b style='color: {candy_color};'>{candy_lbl}</b> {ans_desc}"
        )

        eff_s = f"{slot['eff']:.2f}x" if slot.get("eff") is not None else "--"
        c_s = f"{slot['cache']:.1f}%" if slot.get("cache") is not None else "--"
        sr_s = f"{slot['sr']:.1f}%" if slot.get("sr") is not None else "--"
        sample_t = slot.get("sample_time") or "时段内聚合"

        reason_str = f"说明: {reason} | " if reason else ""
        self.lbl_inspect_desc.setText(
            f"{reason_str}采样时效: {sample_t} | 瞬时真实倍率: {eff_s} | 实测缓存率: {c_s} | 接口成功率: {sr_s}"
        )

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
