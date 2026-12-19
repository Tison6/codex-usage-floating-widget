"""
Relay Stations Group & Provider Selection Dialogs.
Allows users to manually check and uncheck which Square groups/models and AIHub providers to monitor,
displaying live parameters (multiplier, cache rate, TTFT/latency, success rates) to make informed choices.
"""

from typing import List, Dict, Any, Set, Optional
from PyQt5.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTabWidget, QWidget, QScrollArea, QCheckBox, QFrame,
    QGraphicsDropShadowEffect, QComboBox, QLineEdit, QSizePolicy
)
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QCursor

from core.square_client import DEFAULT_SELECTED_GROUPS, DEFAULT_SELECTED_MODELS, DEFAULT_GROUP_MODELS
from core.aihub_client import DEFAULT_FEATURED_PROVIDERS, is_ds_or_glm_provider, is_banned_provider
from ui.relay_view import DetectionDot, CandyDot, CandyBadge, DetectionStatusGrid, SuccessRateBarWidget
from PyQt5.QtCore import QRectF
from PyQt5.QtGui import QPainter

from ui.styles import SCROLL_AREA_STYLE as SCROLL_STYLE
from ui.provider_rating import ProviderRatingButton
from core.aihub_client import effective_multiplier_display

CHECKBOX_STYLE = """
    QCheckBox {
        color: #E2E8F0;
        font-size: 11px;
        font-weight: 600;
        spacing: 6px;
    }
    QCheckBox::indicator {
        width: 14px;
        height: 14px;
        border: 1px solid rgba(255, 255, 255, 0.25);
        border-radius: 3px;
        background: rgba(255, 255, 255, 0.05);
    }
    QCheckBox::indicator:hover {
        border-color: #38BDF8;
        background: rgba(56, 189, 248, 0.1);
    }
    QCheckBox::indicator:checked {
        background: #10B981;
        border-color: #10B981;
    }
"""


class SquareFilterDialog(QDialog):
    """Modern dark-themed popup dialog for configuring Square monitored groups and models."""

    filters_changed = pyqtSignal()

    def __init__(self, square_client, parent=None):
        super().__init__(parent)
        self.square_client = square_client
        self.group_checkboxes: Dict[str, QCheckBox] = {}
        self.model_checkboxes: Dict[str, QCheckBox] = {}

        self.init_window()
        self.init_ui()

    def init_window(self):
        self.setWindowTitle("Square API 监控项筛选")
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(560, 520)

    def init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)

        container = QWidget(self)
        container.setObjectName("FilterContainer")
        container.setStyleSheet("""
            QWidget#FilterContainer {
                background-color: rgba(20, 24, 33, 0.98);
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 12px;
            }
        """)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(20)
        shadow.setColor(QColor(0, 0, 0, 180))
        shadow.setOffset(0, 4)
        container.setGraphicsEffect(shadow)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        # 1. Header Bar
        header = QHBoxLayout()
        title_lbl = QLabel("⚙️ 勾选 Square 监控项 (实时生效)")
        title_lbl.setStyleSheet("font-size: 13px; font-weight: 700; color: #F1F5F9;")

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

        header.addWidget(title_lbl)
        header.addStretch()
        header.addWidget(btn_close)
        layout.addLayout(header)

        # 2. Tabs: Groups vs Models
        tabs = QTabWidget()
        tabs.setStyleSheet("""
            QTabWidget::pane {
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 6px;
                background: rgba(15, 18, 26, 0.6);
            }
            QTabBar::tab {
                background: rgba(255, 255, 255, 0.05);
                color: #94A3B8;
                border-top-left-radius: 6px;
                border-top-right-radius: 6px;
                padding: 5px 12px;
                font-size: 11px;
                font-weight: 600;
                margin-right: 4px;
            }
            QTabBar::tab:selected {
                background: rgba(59, 130, 246, 0.25);
                border: 1px solid rgba(59, 130, 246, 0.4);
                border-bottom: none;
                color: #60A5FA;
            }
        """)

        # Tab 1: Groups Tab
        tab_groups = QWidget()
        self.init_groups_tab(tab_groups)
        tabs.addTab(tab_groups, "1. 勾选关注分组 (含实时参数)")

        # Tab 2: Models Tab
        tab_models = QWidget()
        self.init_models_tab(tab_models)
        tabs.addTab(tab_models, "2. 勾选关注模型")

        layout.addWidget(tabs, 1)

        # 3. Footer Bar with Quick Actions and Save
        footer = QHBoxLayout()
        btn_preset = QPushButton("推荐预设")
        btn_preset.setCursor(Qt.PointingHandCursor)
        btn_preset.setStyleSheet("""
            QPushButton {
                background: rgba(59, 130, 246, 0.15);
                color: #60A5FA;
                border: 1px solid rgba(59, 130, 246, 0.3);
                border-radius: 5px;
                padding: 4px 10px;
                font-size: 11px;
            }
            QPushButton:hover {
                background: rgba(59, 130, 246, 0.25);
            }
        """)
        btn_preset.clicked.connect(self.apply_recommended_preset)

        btn_save = QPushButton("保存并应用")
        btn_save.setCursor(Qt.PointingHandCursor)
        btn_save.setStyleSheet("""
            QPushButton {
                background: #10B981;
                color: #FFFFFF;
                border: none;
                border-radius: 5px;
                padding: 4px 16px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton:hover {
                background: #059669;
            }
        """)
        btn_save.clicked.connect(self.save_and_apply)

        self.save_message = QLabel()
        self.save_message.setWordWrap(True)
        self.save_message.setStyleSheet("color: #F59E0B; font-size: 11px;")
        layout.addWidget(self.save_message)
        footer.addWidget(btn_preset)
        footer.addStretch()
        footer.addWidget(btn_save)
        layout.addLayout(footer)

        root.addWidget(container)

    def init_groups_tab(self, parent_widget: QWidget):
        layout = QVBoxLayout(parent_widget)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # Actions row
        act_row = QHBoxLayout()
        tip_lbl = QLabel("提示: 勾选分组将在主界面展示其速度、延迟与成功率")
        tip_lbl.setStyleSheet("font-size: 10px; color: #94A3B8;")
        act_row.addWidget(tip_lbl)
        act_row.addStretch()

        btn_all = QPushButton("全选")
        btn_all.setFixedHeight(20)
        btn_all.setCursor(Qt.PointingHandCursor)
        btn_all.setStyleSheet("font-size: 10px; color: #60A5FA; background: transparent; border: none;")
        btn_all.clicked.connect(lambda: self.toggle_all_groups(True))

        btn_none = QPushButton("清空")
        btn_none.setFixedHeight(20)
        btn_none.setCursor(Qt.PointingHandCursor)
        btn_none.setStyleSheet("font-size: 10px; color: #64748B; background: transparent; border: none;")
        btn_none.clicked.connect(lambda: self.toggle_all_groups(False))

        act_row.addWidget(btn_all)
        act_row.addWidget(btn_none)
        layout.addLayout(act_row)

        # Table Column Header
        h_row = QHBoxLayout()
        h_row.setContentsMargins(8, 2, 8, 2)
        h_g = QLabel("分组名称")
        h_g.setStyleSheet("font-size: 9px; font-weight: 700; color: #64748B;")
        h_row.addWidget(h_g)
        h_row.addStretch()

        for title, w in [("倍率", 44), ("速度", 50), ("延迟", 48), ("成功率", 52)]:
            lbl = QLabel(title)
            lbl.setFixedWidth(w)
            lbl.setAlignment(Qt.AlignCenter if title in ["倍率", "成功率"] else Qt.AlignRight)
            lbl.setStyleSheet("font-size: 9px; font-weight: 700; color: #64748B;")
            h_row.addWidget(lbl)
        layout.addLayout(h_row)

        # Scroll Area
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(SCROLL_STYLE)
        scroll.viewport().setStyleSheet("background: transparent; border: none;")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        c_layout = QVBoxLayout(content)
        c_layout.setContentsMargins(2, 2, 2, 2)
        c_layout.setSpacing(4)

        all_groups = (self.square_client.cached_data or {}).get("all_groups", [])
        cur_selected = set(self.square_client.get_selected_groups())

        if not all_groups:
            all_groups = [{"name": g, "ratio_str": "--", "desc": ""} for g in DEFAULT_SELECTED_GROUPS]

        for g in all_groups:
            g_name = g["name"]
            row = QFrame()
            row.setStyleSheet("""
                QFrame {
                    background: rgba(255, 255, 255, 0.03);
                    border: 1px solid rgba(255, 255, 255, 0.05);
                    border-radius: 4px;
                }
                QFrame:hover {
                    background: rgba(255, 255, 255, 0.06);
                }
            """)
            r_lay = QHBoxLayout(row)
            r_lay.setContentsMargins(6, 4, 6, 4)
            r_lay.setSpacing(6)

            cb = QCheckBox(g_name)
            cb.setChecked(g_name in cur_selected)
            cb.setStyleSheet(CHECKBOX_STYLE)
            self.group_checkboxes[g_name] = cb
            r_lay.addWidget(cb)
            r_lay.addStretch()

            # Multiplier badge
            ratio_lbl = QLabel(g.get("ratio_str", "--"))
            ratio_lbl.setFixedWidth(44)
            ratio_lbl.setAlignment(Qt.AlignCenter)
            ratio_lbl.setStyleSheet("""
                background: rgba(59, 130, 246, 0.2);
                color: #60A5FA;
                border-radius: 3px;
                padding: 1px 3px;
                font-size: 9px;
                font-weight: 700;
            """)
            r_lay.addWidget(ratio_lbl)

            # Speed
            tps_lbl = QLabel(g.get("tps", "--"))
            tps_lbl.setFixedWidth(50)
            tps_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tps_lbl.setStyleSheet("font-size: 9px; color: #CBD5E1;")
            r_lay.addWidget(tps_lbl)

            # Latency
            lat_lbl = QLabel(g.get("latency", "--"))
            lat_lbl.setFixedWidth(48)
            lat_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            lat_lbl.setStyleSheet("font-size: 9px; color: #94A3B8;")
            r_lay.addWidget(lat_lbl)

            # Success rate
            sr_val = SuccessRateBarWidget.valid_rate(g.get("success_rate")) if g.get("has_success_rate", True) else None
            sr_lbl = QLabel(f"{sr_val:.1f}%" if sr_val is not None else "—")
            sr_lbl.setFixedWidth(52)
            sr_lbl.setAlignment(Qt.AlignCenter)
            sr_color = "#10B981" if sr_val is not None else "#64748B"
            sr_lbl.setStyleSheet(f"font-size: 9px; font-weight: 700; color: {sr_color};")
            r_lay.addWidget(sr_lbl)

            c_layout.addWidget(row)

        c_layout.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll)

    def init_models_tab(self, parent_widget: QWidget):
        layout = QVBoxLayout(parent_widget)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # Actions row
        act_row = QHBoxLayout()
        tip_lbl = QLabel("提示: 勾选的模型将自动映射并在所属分组下列出")
        tip_lbl.setStyleSheet("font-size: 10px; color: #94A3B8;")
        act_row.addWidget(tip_lbl)
        act_row.addStretch()

        btn_all = QPushButton("全选")
        btn_all.setFixedHeight(20)
        btn_all.setCursor(Qt.PointingHandCursor)
        btn_all.setStyleSheet("font-size: 10px; color: #60A5FA; background: transparent; border: none;")
        btn_all.clicked.connect(lambda: self.toggle_all_models(True))

        btn_none = QPushButton("清空")
        btn_none.setFixedHeight(20)
        btn_none.setCursor(Qt.PointingHandCursor)
        btn_none.setStyleSheet("font-size: 10px; color: #64748B; background: transparent; border: none;")
        btn_none.clicked.connect(lambda: self.toggle_all_models(False))

        act_row.addWidget(btn_all)
        act_row.addWidget(btn_none)
        layout.addLayout(act_row)

        # Scroll Area
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(SCROLL_STYLE)
        scroll.viewport().setStyleSheet("background: transparent; border: none;")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        c_layout = QVBoxLayout(content)
        c_layout.setContentsMargins(2, 2, 2, 2)
        c_layout.setSpacing(4)

        all_models = (self.square_client.cached_data or {}).get("all_models", [])
        cur_selected = set(self.square_client.get_selected_models())

        if not all_models:
            all_models = [{"name": m, "display_name": m, "enable_groups": []} for m in DEFAULT_SELECTED_MODELS]

        for m in all_models:
            m_name = m["name"]
            d_name = m.get("display_name", m_name)
            row = QFrame()
            row.setStyleSheet("""
                QFrame {
                    background: rgba(255, 255, 255, 0.03);
                    border: 1px solid rgba(255, 255, 255, 0.05);
                    border-radius: 4px;
                }
                QFrame:hover {
                    background: rgba(255, 255, 255, 0.06);
                }
            """)
            r_lay = QHBoxLayout(row)
            r_lay.setContentsMargins(6, 4, 6, 4)

            cb = QCheckBox(f"{d_name} ({m_name})")
            cb.setChecked(m_name in cur_selected)
            cb.setStyleSheet(CHECKBOX_STYLE)
            self.model_checkboxes[m_name] = cb
            r_lay.addWidget(cb)
            r_lay.addStretch()

            eg_count = len(m.get("enable_groups", []))
            cnt_lbl = QLabel(f"支持 {eg_count} 个分组")
            cnt_lbl.setStyleSheet("font-size: 10px; color: #64748B;")
            r_lay.addWidget(cnt_lbl)

            c_layout.addWidget(row)

        c_layout.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll)

    def toggle_all_groups(self, checked: bool):
        for cb in self.group_checkboxes.values():
            cb.setChecked(checked)

    def toggle_all_models(self, checked: bool):
        for cb in self.model_checkboxes.values():
            cb.setChecked(checked)

    def apply_recommended_preset(self):
        for name, cb in self.group_checkboxes.items():
            cb.setChecked(name in DEFAULT_SELECTED_GROUPS)
        for name, cb in self.model_checkboxes.items():
            cb.setChecked(name in DEFAULT_SELECTED_MODELS)

    def save_and_apply(self):
        selected_groups = [name for name, cb in self.group_checkboxes.items() if cb.isChecked()]
        selected_models = [name for name, cb in self.model_checkboxes.items() if cb.isChecked()]

        config = self.square_client.config
        if config is None or not hasattr(config, "save_config"):
            self.save_message.setText("配置不可用，无法保存关注分组与模型")
            return
        previous_config = config.config.copy()
        config.set("square_selected_groups", selected_groups, auto_save=False)
        config.set("square_selected_models", selected_models, auto_save=False)
        if not config.save_config():
            config.config = previous_config
            self.save_message.setText("关注分组与模型未能保存，请检查配置文件后重试")
            return
        self.save_message.clear()
        self.filters_changed.emit()
        self.close()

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


class AIHubFilterDialog(QDialog):
    """Modern dark-themed popup dialog for configuring AIHub monitored providers with live stats."""

    filters_changed = pyqtSignal()

    def __init__(self, aihub_client, parent=None):
        super().__init__(parent)
        self.aihub_client = aihub_client
        self.provider_checkboxes: Dict[str, QCheckBox] = {}
        self.provider_exclude_checkboxes: Dict[str, QCheckBox] = {}
        self.provider_row_frames: Dict[str, QFrame] = {}
        self.provider_status_grids: Dict[str, DetectionStatusGrid] = {}
        automation = getattr(parent, "aihub_automation", None)
        self._provider_tests = getattr(automation, "provider_tests", {})
        if automation is not None and hasattr(automation, "provider_tests_updated"):
            automation.provider_tests_updated.connect(self.update_provider_tests)
        self.provider_name_labels: Dict[str, QLabel] = {}
        self.provider_data_map: Dict[str, Dict[str, Any]] = {}
        self.featured_providers = set(self.aihub_client.get_featured_providers())
        self.excluded_providers = {c for c in (self.aihub_client.get_excluded_providers() or []) if not is_banned_provider(c)}

        if not self.aihub_client.cached_data and not hasattr(parent, "aihub_snapshot_updated"):
            try:
                self.aihub_client.fetch_data()
            except Exception:
                pass

        # Prefer the displayed snapshot, including an explicitly empty leaderboard.
        displayed_data = self.aihub_client.cached_data or {}
        if parent and hasattr(parent, "relay_view"):
            parent_data = getattr(parent.relay_view, "_aihub_data", {})
            if "monitored_providers" in parent_data or "top_groups" in parent_data:
                displayed_data = parent_data
        m_list = displayed_data.get("monitored_providers", displayed_data.get("top_groups", []))
        self.current_page_codes = [p["code"] for p in m_list if p.get("code")]
        self.current_page_set = set(self.current_page_codes)
        self.current_page_rank = {code: idx + 1 for idx, code in enumerate(self.current_page_codes)}

        self.init_window()
        self.init_ui()

    def init_window(self):
        self.setWindowTitle("AIHub 供应商监控项筛选")
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.resize(650, 530)

    def init_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)

        container = QWidget(self)
        container.setObjectName("FilterContainer")
        container.setStyleSheet("""
            QWidget#FilterContainer {
                background-color: rgba(20, 24, 33, 0.98);
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 12px;
            }
        """)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(20)
        shadow.setColor(QColor(0, 0, 0, 180))
        shadow.setOffset(0, 4)
        container.setGraphicsEffect(shadow)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        # 1. Header Bar
        header = QHBoxLayout()
        title_lbl = QLabel("⚙️ AIHub 精选与供应商筛选")
        title_lbl.setStyleSheet("font-size: 13px; font-weight: 700; color: #F1F5F9;")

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

        header.addWidget(title_lbl)
        header.addStretch()
        header.addWidget(btn_close)
        layout.addLayout(header)

        # Candidate pool is independent of the visible provider scope.
        mode_frame = QFrame()
        mode_frame.setStyleSheet("""
            QFrame {
                background: rgba(255, 255, 255, 0.03);
                border: 1px solid rgba(255, 255, 255, 0.06);
                border-radius: 6px;
            }
        """)
        mode_lay = QHBoxLayout(mode_frame)
        mode_lay.setContentsMargins(8, 4, 8, 4)
        mode_lay.setSpacing(8)

        lbl_mode_title = QLabel("选池")
        lbl_mode_title.setStyleSheet("font-size: 10px; font-weight: 700; color: #E2E8F0;")
        mode_lay.addWidget(lbl_mode_title)

        self.candidate_pool = QComboBox()
        self.candidate_pool.addItem("当前显示池", "displayed")
        self.candidate_pool.addItem("精选池", "featured")
        self.candidate_pool.addItem("前10 + 精选", "top10_featured")
        config = self.aihub_client.config
        pool = config.get("aihub_candidate_pool", "featured") if config is not None else "featured"
        if pool not in ("displayed", "featured", "top10_featured"):
            pool = "featured"
        self.candidate_pool.setCurrentIndex(self.candidate_pool.findData(pool))
        self.candidate_pool.setAccessibleName("AIHub 候选选池")
        self.candidate_pool.setToolTip("前10 + 精选按当前展示榜顺序取前10个分组，并合并全部精选分组。剔除与执行资格继续生效。")
        mode_lay.addWidget(self.candidate_pool)
        mode_lay.addStretch()
        layout.addWidget(mode_frame)

        # Subtitle & Action bar
        act_row = QHBoxLayout()
        tip_lbl = QLabel("查看各供应商实时倍率、缓存率与成功率，低成功率(<50%)已高亮标红")
        tip_lbl.setStyleSheet("font-size: 10px; color: #94A3B8;")
        act_row.addWidget(tip_lbl)
        act_row.addStretch()

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("搜索供应商名称，例如 064")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setFixedWidth(210)
        self.search_input.setStyleSheet("""
            QLineEdit {
                color: #E2E8F0;
                background: #10151E;
                border: 1px solid #475569;
                border-radius: 5px;
                padding: 4px 7px;
                font-size: 11px;
            }
            QLineEdit:focus { border-color: #38BDF8; }
        """)
        self.search_input.textChanged.connect(self._apply_row_visibility)
        act_row.addWidget(self.search_input)

        self.provider_scope = QComboBox()
        self.provider_scope.addItem("全部", "all")
        self.provider_scope.addItem("当前", "current")
        self.provider_scope.addItem("剔除", "excluded")
        self.provider_scope.addItem("审阅", "reviewed")
        self.provider_scope.setCursor(Qt.PointingHandCursor)
        self.provider_scope.setAccessibleName("供应商显示范围")
        self.provider_scope.setToolTip("全部供应商 / 当前展示页的分组 / 已勾选剔除的供应商 / 有 Codex 审阅的供应商")
        self.provider_scope.setFixedWidth(72)
        self.provider_scope.setStyleSheet("""
            QComboBox {
                background: #10151E;
                border: 1px solid #475569;
                border-radius: 5px;
                color: #38BDF8;
                font-size: 10px;
                font-weight: 700;
                padding: 4px 7px;
            }
            QComboBox:hover, QComboBox:focus {
                border-color: #38BDF8;
            }
            QComboBox QAbstractItemView {
                background: #1E293B;
                color: #F8FAFC;
                selection-background-color: #3B82F6;
            }
        """)
        self.candidate_pool.setStyleSheet(self.provider_scope.styleSheet())
        self.provider_scope.currentIndexChanged.connect(self._apply_row_visibility)
        act_row.addWidget(self.provider_scope)

        btn_good = QPushButton("默认精选")
        btn_good.setFixedHeight(20)
        btn_good.setCursor(Qt.PointingHandCursor)
        btn_good.setStyleSheet("font-size: 10px; color: #34D399; background: transparent; border: none; font-weight: 600;")
        btn_good.setToolTip("恢复客户端默认的四个精选供应商")
        btn_good.clicked.connect(self.apply_good_preset)

        btn_all = QPushButton("全选")
        btn_all.setFixedHeight(20)
        btn_all.setCursor(Qt.PointingHandCursor)
        btn_all.setStyleSheet("font-size: 10px; color: #60A5FA; background: transparent; border: none;")
        btn_all.clicked.connect(lambda: self.toggle_all(True))

        btn_none = QPushButton("清空")
        btn_none.setFixedHeight(20)
        btn_none.setCursor(Qt.PointingHandCursor)
        btn_none.setStyleSheet("font-size: 10px; color: #64748B; background: transparent; border: none;")
        btn_none.clicked.connect(lambda: self.toggle_all(False))

        act_row.addWidget(btn_good)
        act_row.addWidget(btn_all)
        act_row.addWidget(btn_none)
        layout.addLayout(act_row)

        # 2. Numeric Composite Filter Bar (Filtering by success rate, cache rate, effective & nominal multiplier)
        f_frame = QFrame()
        f_frame.setStyleSheet("""
            QFrame {
                background: rgba(255, 255, 255, 0.03);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 6px;
            }
            QLabel {
                font-size: 10px;
                color: #CBD5E1;
            }
        """)
        f_lay = QHBoxLayout(f_frame)
        f_lay.setContentsMargins(8, 4, 8, 4)
        f_lay.setSpacing(5)

        lbl_f = QLabel("复合筛选:")
        lbl_f.setStyleSheet("font-size: 10px; font-weight: 700; color: #38BDF8;")
        f_lay.addWidget(lbl_f)

        input_style = """
            QLineEdit {
                background: rgba(0, 0, 0, 0.45);
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 3px;
                color: #F8FAFC;
                font-size: 10px;
                font-weight: 600;
                padding: 1px 3px;
            }
            QLineEdit:focus {
                border-color: #38BDF8;
            }
        """

        # 1. 成功率 >=
        f_lay.addWidget(QLabel("成功率≥"))
        self.edit_min_sr = QLineEdit("80")
        self.edit_min_sr.setFixedWidth(34)
        self.edit_min_sr.setAlignment(Qt.AlignCenter)
        self.edit_min_sr.setStyleSheet(input_style)
        f_lay.addWidget(self.edit_min_sr)
        f_lay.addWidget(QLabel("%"))

        # 2. 缓存率 >=
        f_lay.addWidget(QLabel("缓存率≥"))
        self.edit_min_cache = QLineEdit("80")
        self.edit_min_cache.setFixedWidth(34)
        self.edit_min_cache.setAlignment(Qt.AlignCenter)
        self.edit_min_cache.setStyleSheet(input_style)
        f_lay.addWidget(self.edit_min_cache)
        f_lay.addWidget(QLabel("%"))

        # 3. 真实倍率 <=
        f_lay.addWidget(QLabel("真实倍率≤"))
        self.edit_max_eff = QLineEdit("0.20")
        self.edit_max_eff.setFixedWidth(40)
        self.edit_max_eff.setAlignment(Qt.AlignCenter)
        self.edit_max_eff.setStyleSheet(input_style)
        f_lay.addWidget(self.edit_max_eff)

        # 4. 标准倍率 <=
        f_lay.addWidget(QLabel("标准倍率≤"))
        self.edit_max_nom = QLineEdit("0.20")
        self.edit_max_nom.setFixedWidth(40)
        self.edit_max_nom.setAlignment(Qt.AlignCenter)
        self.edit_max_nom.setStyleSheet(input_style)
        f_lay.addWidget(self.edit_max_nom)

        # 5. 模型检测状态
        f_lay.addWidget(QLabel("检测:"))
        self.combo_detect = QComboBox()
        self.combo_detect.addItems(["全部", "仅通过 🟢", "通过+待定 🟢⚪", "仅疑似 🟠"])
        self.combo_detect.setStyleSheet("""
            QComboBox {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 4px;
                color: #CBD5E1;
                font-size: 9px;
                padding: 1px 4px;
            }
            QComboBox QAbstractItemView {
                background: #1E293B;
                color: #F8FAFC;
                selection-background-color: #3B82F6;
            }
        """)
        f_lay.addWidget(self.combo_detect)

        # 6. 糖果题实测
        f_lay.addWidget(QLabel("糖果:"))
        self.combo_candy = QComboBox()
        self.combo_candy.addItems(["全部", "仅正确 🟢 (21)", "仅错误 🔴"])
        self.combo_candy.setStyleSheet("""
            QComboBox {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 4px;
                color: #CBD5E1;
                font-size: 9px;
                padding: 1px 4px;
            }
            QComboBox QAbstractItemView {
                background: #1E293B;
                color: #F8FAFC;
                selection-background-color: #3B82F6;
            }
        """)
        f_lay.addWidget(self.combo_candy)

        # 7. 审阅模型 (codex-auto-review)
        f_lay.addWidget(QLabel("审阅:"))
        self.combo_review = QComboBox()
        self.combo_review.addItems(["全部", "仅支持 🟢", "仅不支持 🔴"])
        self.combo_review.setStyleSheet("""
            QComboBox {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.15);
                border-radius: 4px;
                color: #CBD5E1;
                font-size: 9px;
                padding: 1px 4px;
            }
            QComboBox QAbstractItemView {
                background: #1E293B;
                color: #F8FAFC;
                selection-background-color: #3B82F6;
            }
        """)
        f_lay.addWidget(self.combo_review)

        f_lay.addStretch()

        btn_filter = QPushButton("确定筛选")
        btn_filter.setCursor(Qt.PointingHandCursor)
        btn_filter.setFixedHeight(22)
        btn_filter.setStyleSheet("""
            QPushButton {
                background: rgba(59, 130, 246, 0.25);
                border: 1px solid rgba(59, 130, 246, 0.5);
                border-radius: 4px;
                color: #93C5FD;
                font-size: 10px;
                font-weight: 700;
                padding: 1px 8px;
            }
            QPushButton:hover {
                background: rgba(59, 130, 246, 0.45);
                color: #FFFFFF;
            }
        """)
        btn_filter.clicked.connect(self.apply_numeric_filter)
        f_lay.addWidget(btn_filter)

        layout.addWidget(f_frame)

        # 3. Table Column Header
        h_row = QHBoxLayout()
        h_row.setContentsMargins(8, 2, 13, 2)
        h_row.setSpacing(6)

        h_rating = QLabel("评价")
        h_rating.setFixedWidth(22)
        h_rating.setAlignment(Qt.AlignCenter)
        h_rating.setStyleSheet("font-size: 9px; font-weight: 700; color: #64748B;")
        h_rating.setToolTip("点击色块选择未评价、红、橙或绿。")
        h_row.addWidget(h_rating)

        h_sel = QLabel("精选")
        h_sel.setFixedWidth(22)
        h_sel.setStyleSheet("font-size: 9px; font-weight: 700; color: #FBBF24;")
        h_sel.setToolTip("勾选加入精选池，精选供应商名称显示为金色")
        h_row.addWidget(h_sel)

        h_exc = QLabel("剔除")
        h_exc.setFixedWidth(24)
        h_exc.setStyleSheet("font-size: 9px; font-weight: 700; color: #EF4444;")
        h_exc.setToolTip("剔除的供应商不参与候选选择")
        h_row.addWidget(h_exc)

        h_prov = QLabel("供应商代码")
        h_prov.setStyleSheet("font-size: 9px; font-weight: 700; color: #64748B;")
        h_det = QLabel("检测")
        h_det.setFixedWidth(24)
        h_det.setAlignment(Qt.AlignCenter)
        h_det.setStyleSheet("font-size: 9px; font-weight: 700; color: #64748B;")
        h_det.setToolTip(DetectionStatusGrid.legend + "\n点击查看质量历史。")
        h_row.addWidget(h_det)
        h_row.addWidget(h_prov, 1)

        for title, w in [("倍率", 40), ("真实倍率", 46), ("缓存率", 44), ("TTFT", 40), ("成功率", 52), ("实测图", 36), ("审阅", 36)]:
            lbl = QLabel(title)
            lbl.setFixedWidth(w)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setStyleSheet("font-size: 9px; font-weight: 700; color: #64748B;")
            if title == "审阅":
                lbl.setToolTip("Codex Auto Review 审阅模型支持 (codex-auto-review):\n🟢 绿色: 支持 codex-auto-review 审阅模型\n🔴 红色: 不支持 codex-auto-review")
            h_row.addWidget(lbl)
        layout.addLayout(h_row)

        # 4. Scroll Area for Providers
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(SCROLL_STYLE)
        scroll.viewport().setStyleSheet("background: transparent; border: none;")
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)

        content = QWidget()
        content.setStyleSheet("background: transparent;")
        c_layout = QVBoxLayout(content)
        c_layout.setContentsMargins(2, 2, 2, 2)
        c_layout.setSpacing(4)

        self.provider_layout = c_layout
        c_layout.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        # Footer
        footer = QHBoxLayout()
        self.count_lbl = QLabel("")
        self.count_lbl.setStyleSheet("font-size: 10px; color: #94A3B8;")
        self.refresh_provider_list(self.aihub_client.cached_data or {}, update_current=False)
        footer.addWidget(self.count_lbl)
        footer.addStretch()

        btn_save = QPushButton("保存并应用")
        btn_save.setCursor(Qt.PointingHandCursor)
        btn_save.setStyleSheet("""
            QPushButton {
                background: #10B981;
                color: #FFFFFF;
                border: none;
                border-radius: 5px;
                padding: 4px 16px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton:hover {
                background: #059669;
            }
        """)
        btn_save.clicked.connect(self.save_and_apply)
        footer.addWidget(btn_save)
        layout.addLayout(footer)

        self.save_message = QLabel()
        self.save_message.setWordWrap(True)
        self.save_message.setStyleSheet("font-size: 10px; color: #EF4444;")
        layout.addWidget(self.save_message)

        root.addWidget(container)

    def update_provider_tests(self, records):
        self._provider_tests = records
        for code, grid in self.provider_status_grids.items():
            grid.set_provider(self.provider_data_map[code], records)

    def refresh_provider_list(self, data, update_current=True):
        displayed = data.get("monitored_providers", data.get("top_groups"))
        if update_current and displayed is not None:
            self.current_page_codes = [provider["code"] for provider in displayed if provider.get("code")]
            self.current_page_set = set(self.current_page_codes)
            self.current_page_rank = {code: index + 1 for index, code in enumerate(self.current_page_codes)}
        for provider in data.get("all_providers", []):
            code = provider.get("code")
            if code in self.provider_data_map:
                self.provider_data_map[code] = provider
                self.provider_status_grids[code].set_provider(provider, self._provider_tests)
        new_providers = [
            p for p in data.get("all_providers", [])
            if p.get("code") not in self.provider_row_frames
            and not is_banned_provider(p.get("code", ""), p)
        ]
        if new_providers:
            self._add_provider_rows(sorted(new_providers, key=lambda p: p["code"].casefold()), self.featured_providers)
        self._apply_row_visibility()

    def _add_provider_rows(self, all_providers, cur_selected):
        for p in all_providers:
            code = p["code"]
            self.provider_data_map[code] = p

            row = QFrame()
            self.provider_row_frames[code] = row
            row.setStyleSheet("""
                QFrame {
                    background: rgba(255, 255, 255, 0.03);
                    border: 1px solid rgba(255, 255, 255, 0.05);
                    border-radius: 4px;
                }
                QFrame:hover {
                    background: rgba(255, 255, 255, 0.06);
                }
            """)
            r_lay = QHBoxLayout(row)
            r_lay.setContentsMargins(6, 4, 6, 4)
            r_lay.setSpacing(6)

            is_exc = code in self.excluded_providers

            rating = ProviderRatingButton(getattr(self.aihub_client, "config", None), width=16,
                                          height=16, parent=row, square_size=6)
            rating.bind(code)
            rating_cell = QWidget()
            rating_cell.setFixedWidth(22)
            rating_layout = QHBoxLayout(rating_cell)
            rating_layout.setContentsMargins(0, 0, 0, 0)
            rating_layout.addWidget(rating, 0, Qt.AlignCenter)
            r_lay.addWidget(rating_cell)

            # Featured membership remains independent of exclusion.
            cb = QCheckBox()
            cb.setFixedWidth(22)
            cb.setChecked(code in cur_selected)
            cb.setStyleSheet(CHECKBOX_STYLE)
            cb.setCursor(Qt.PointingHandCursor)
            cb.setToolTip(f"精选 {code}")
            cb.setAccessibleName(f"精选 {code}")
            cb.stateChanged.connect(self.update_count_label)
            self.provider_checkboxes[code] = cb
            r_lay.addWidget(cb)

            # Exclude Checkbox (剔除)
            cb_exc = QCheckBox()
            cb_exc.setFixedWidth(24)
            cb_exc.setChecked(is_exc)
            cb_exc.setCursor(Qt.PointingHandCursor)
            cb_exc.setToolTip(f"剔除 {code} 后不参与候选选择")
            cb_exc.setStyleSheet("""
                QCheckBox {
                    padding-left: 2px;
                }
                QCheckBox::indicator {
                    width: 13px;
                    height: 13px;
                    border-radius: 3px;
                    border: 1px solid rgba(239, 68, 68, 0.45);
                    background: rgba(255, 255, 255, 0.04);
                }
                QCheckBox::indicator:hover {
                    border-color: #EF4444;
                    background: rgba(239, 68, 68, 0.18);
                }
                QCheckBox::indicator:checked {
                    background-color: #EF4444;
                    border-color: #EF4444;
                }
            """)
            def on_exclusion_changed(excluded, provider_code=code):
                self._update_provider_name_color(provider_code)
                self._apply_row_visibility()

            cb_exc.toggled.connect(on_exclusion_changed)
            self.provider_exclude_checkboxes[code] = cb_exc
            r_lay.addWidget(cb_exc)
            statuses = DetectionStatusGrid(parent=row)
            statuses.setFixedWidth(24)
            statuses.set_provider(p, self._provider_tests)
            statuses.clicked.connect(lambda dimension, c=code: self._open_history(c, dimension))
            self.provider_status_grids[code] = statuses
            r_lay.addWidget(statuses)

            # Provider Code Label + Gray Description Note
            detail = (p.get("public_detail") or "").strip()
            is_on = bool(p.get("available", True)) and bool(p.get("visible_in_hall", True))
            off_tag = "" if is_on else " <span style='font-size: 8px; color: #EF4444; font-weight: 700;'>[暂不可用]</span>"
            rank_badge = ""
            if code in self.current_page_rank:
                r_num = self.current_page_rank[code]
                rank_badge = f"<span style='font-size: 8.5px; color: #38BDF8; font-weight: 700; background: rgba(56, 189, 248, 0.16); border-radius: 3px; padding: 0 3px; margin-right: 2px;'>[#{r_num}]</span> "

            if detail:
                code_lbl = QLabel(f"{rank_badge}<span style='font-size: 10px; font-weight: 600;'>{code}</span>{off_tag} <span style='font-size: 8.5px; color: #64748B;'>{detail}</span>")
            else:
                code_lbl = QLabel(f"{rank_badge}<span style='font-size: 10px; font-weight: 600;'>{code}</span>{off_tag}")
            code_lbl.setCursor(Qt.PointingHandCursor)
            code_lbl.mousePressEvent = lambda e, featured_checkbox=cb: featured_checkbox.setChecked(not featured_checkbox.isChecked())
            self.provider_name_labels[code] = code_lbl
            cb.toggled.connect(lambda checked, provider_code=code: self._on_featured_changed(provider_code, checked))
            self._update_provider_name_color(code)
            code_lbl.setMinimumWidth(0)
            code_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            code_lbl.setToolTip(f"{code}\n{detail}")
            r_lay.addWidget(code_lbl, 1)

            # Multipliers: Standard/Nominal and Real/Effective
            nom_mult = p.get("multiplier_str", "--")
            eff_mult = p.get("effective_multiplier_str") or "--"
            values, corrections = effective_multiplier_display(p)
            correction = corrections.get("1h")
            if correction:
                eff_mult = f"{values[0]}x"

            nom_lbl = QLabel(nom_mult)
            nom_lbl.setFixedWidth(40)
            nom_lbl.setAlignment(Qt.AlignCenter)
            nom_lbl.setToolTip(f"标准/原始倍率: {nom_mult}")
            nom_lbl.setStyleSheet("""
                background: rgba(59, 130, 246, 0.15);
                color: #60A5FA;
                border-radius: 3px;
                padding: 1px 2px;
                font-size: 9px;
                font-weight: 600;
            """)
            r_lay.addWidget(nom_lbl)

            mult_lbl = QLabel(eff_mult)
            if correction:
                font = mult_lbl.font()
                font.setUnderline(True)
                mult_lbl.setFont(font)
            mult_lbl.setFixedWidth(46)
            mult_lbl.setAlignment(Qt.AlignCenter)
            mult_lbl.setToolTip(f"1h 真实倍率：{eff_mult}\n名义倍率：{nom_mult}"
                                + (f"\n{correction}" if correction else ""))
            mult_lbl.setStyleSheet("""
                background: rgba(16, 185, 129, 0.18);
                color: #34D399;
                border-radius: 3px;
                padding: 1px 2px;
                font-size: 9px;
                font-weight: 700;
            """)
            r_lay.addWidget(mult_lbl)

            # Cache hit rate
            cache_lbl = QLabel(p.get("cache_hit_rate", "-"))
            cache_lbl.setFixedWidth(44)
            cache_lbl.setAlignment(Qt.AlignCenter)
            cache_lbl.setStyleSheet("font-size: 9px; color: #94A3B8;")
            r_lay.addWidget(cache_lbl)

            # TTFT
            ttft_lbl = QLabel(p.get("ttft_str", "--"))
            ttft_lbl.setFixedWidth(40)
            ttft_lbl.setAlignment(Qt.AlignCenter)
            ttft_lbl.setStyleSheet("font-size: 9px; color: #64748B;")
            r_lay.addWidget(ttft_lbl)

            # Success rate with warning color if bad
            has_sr = bool(p.get("has_success_rate"))
            sr_raw = p.get("success_rate")
            sr_text = p.get("success_rate_str", "--")
            sr_lbl = QLabel()
            sr_lbl.setFixedWidth(52)
            sr_lbl.setAlignment(Qt.AlignCenter)

            if not has_sr or sr_raw is None or sr_text == "--":
                sr_lbl.setText("--")
                sr_lbl.setStyleSheet("font-size: 9px; color: #64748B;")
                sr_lbl.setToolTip("暂无实测成功率统计")
            else:
                sr_val = float(sr_raw)
                if sr_val < 50.0:
                    sr_lbl.setText(f"⚠️ {sr_text}")
                    sr_lbl.setStyleSheet("""
                        background: rgba(239, 68, 68, 0.2);
                        border: 1px solid rgba(239, 68, 68, 0.4);
                        color: #EF4444;
                        border-radius: 3px;
                        padding: 1px 2px;
                        font-size: 8px;
                        font-weight: 700;
                    """)
                    sr_lbl.setToolTip(f"该供应商成功率仅 {sr_val:.1f}%，极不稳定，建议取消勾选！")
                elif sr_val < 90.0:
                    sr_lbl.setText(sr_text)
                    sr_lbl.setStyleSheet("font-size: 9px; font-weight: 600; color: #F59E0B;")
                else:
                    sr_lbl.setText(sr_text)
                    sr_lbl.setStyleSheet("font-size: 9px; font-weight: 600; color: #10B981;")

            r_lay.addWidget(sr_lbl)

            # Has image indicator
            has_img = bool(p.get("has_image"))
            img_lbl = QLabel("📷" if has_img else "-")
            img_lbl.setFixedWidth(36)
            img_lbl.setAlignment(Qt.AlignCenter)
            img_lbl.setStyleSheet("font-size: 10px; color: #10B981;" if has_img else "font-size: 9px; color: #475569;")
            if has_img:
                img_lbl.setCursor(Qt.PointingHandCursor)
                img_lbl.setToolTip("点击查看实测图 (鹈鹕测图记录)")
                def _make_pelican_handler(prov=p):
                    def _open_pelican(e):
                        try:
                            from ui.pelican_viewer import PelicanViewerDialog
                            dlg = PelicanViewerDialog(prov, self.aihub_client, prov.get("code", ""), self)
                            dlg.exec_()
                        except Exception as err:
                            print(f"Error opening Pelican viewer: {err}")
                    return _open_pelican
                img_lbl.mousePressEvent = _make_pelican_handler(p)
            r_lay.addWidget(img_lbl)

            # Column: Codex auto-review support indicator (审阅)
            has_rev = bool(p.get("has_codex_review"))
            rev_lbl = QLabel("🟢" if has_rev else "🔴")
            rev_lbl.setFixedWidth(36)
            rev_lbl.setAlignment(Qt.AlignCenter)
            rev_lbl.setStyleSheet("font-size: 8px;")
            rev_tip = (
                f"审阅模型支持: 🟢 支持 codex-auto-review\n供应商: {code}\n可直接用于 Codex 自动代码审查"
                if has_rev else
                f"审阅模型支持: 🔴 不支持 codex-auto-review\n供应商: {code}"
            )
            rev_lbl.setToolTip(rev_tip)
            r_lay.addWidget(rev_lbl)

            self.provider_layout.insertWidget(self.provider_layout.count() - 1, row)

    def _apply_row_visibility(self):
        scope = self.provider_scope.currentData()
        search_text = self.search_input.text().strip().casefold()
        for code, row in self.provider_row_frames.items():
            matches_scope = True
            if scope == "current":
                matches_scope = code in self.current_page_set
            elif scope == "excluded":
                matches_scope = self.provider_exclude_checkboxes[code].isChecked()
            elif scope == "reviewed":
                matches_scope = bool(self.provider_data_map[code].get("has_codex_review"))
            row.setVisible(matches_scope and search_text in code.casefold())
        self.update_count_label()

    def _on_featured_changed(self, code, checked):
        if checked:
            self.featured_providers.add(code)
        else:
            self.featured_providers.discard(code)
        self._update_provider_name_color(code)
        self.update_count_label()

    def _update_provider_name_color(self, code):
        label = self.provider_name_labels.get(code)
        if label is not None:
            excluded = self.provider_exclude_checkboxes[code].isChecked()
            color = "#FBBF24" if code in self.featured_providers else "#64748B" if excluded else "#E2E8F0"
            label.setStyleSheet(f"color: {color};")

    def update_count_label(self):
        checked = len(self.featured_providers)
        excluded = sum(1 for cb_e in self.provider_exclude_checkboxes.values() if cb_e.isChecked())
        total = len(self.provider_checkboxes)
        shown = sum(1 for row in self.provider_row_frames.values() if not row.isHidden()) if hasattr(self, "provider_row_frames") else total
        if shown < total:
            self.count_lbl.setText(f"精选 {checked}  |  🚫 已剔除 {excluded}  |  当前显示 {shown}/{total} 个供应商")
        else:
            self.count_lbl.setText(f"精选 {checked}  |  🚫 已剔除 {excluded}  |  总计 {total} 个供应商")

    def toggle_all(self, checked: bool):
        for code, cb in self.provider_checkboxes.items():
            if hasattr(self, "provider_row_frames") and self.provider_row_frames[code].isHidden():
                continue
            cb.setChecked(checked)
        self.update_count_label()

    def apply_numeric_filter(self):
        """Filter provider checkboxes based on numeric threshold inputs."""
        def parse_val(text: str) -> Optional[float]:
            t = text.strip().replace("%", "").replace("x", "")
            if not t:
                return None
            try:
                return float(t)
            except ValueError:
                return None

        min_sr = parse_val(self.edit_min_sr.text())
        min_cache = parse_val(self.edit_min_cache.text())
        max_eff = parse_val(self.edit_max_eff.text())
        max_nom = parse_val(self.edit_max_nom.text())
        det_mode = self.combo_detect.currentText()
        candy_mode = self.combo_candy.currentText()
        review_mode = self.combo_review.currentText() if hasattr(self, "combo_review") else "全部"

        for code, p in self.provider_data_map.items():
            if self.provider_row_frames[code].isHidden():
                continue
            cb = self.provider_checkboxes.get(code)
            cb_e = self.provider_exclude_checkboxes.get(code)
            if not cb:
                continue

            # Excluded providers are skipped and left unchecked
            if cb_e and cb_e.isChecked():
                cb.setChecked(False)
                continue

            # Model verification filter
            det_status = p.get("detection_status", "other")
            if "仅通过" in det_mode and det_status != "passed":
                cb.setChecked(False)
                continue
            elif "通过+待定" in det_mode and det_status == "suspected":
                cb.setChecked(False)
                continue
            elif "仅疑似" in det_mode and det_status != "suspected":
                cb.setChecked(False)
                continue

            # Candy question filter
            candy_status = p.get("candy_status", "none")
            if "仅正确" in candy_mode and candy_status != "correct":
                cb.setChecked(False)
                continue
            elif "仅错误" in candy_mode and candy_status != "wrong":
                cb.setChecked(False)
                continue

            # Codex auto-review model support filter
            has_rev = bool(p.get("has_codex_review"))
            if "仅支持" in review_mode and not has_rev:
                cb.setChecked(False)
                continue
            elif "仅不支持" in review_mode and has_rev:
                cb.setChecked(False)
                continue

            has_sr = bool(p.get("has_success_rate"))
            sr_raw = p.get("success_rate")
            if min_sr is not None:
                if not has_sr or sr_raw is None or float(sr_raw) < min_sr:
                    cb.setChecked(False)
                    continue

            has_cache = bool(p.get("has_cache_rate"))
            cache_val = p.get("cache_hit_val", 0.0)
            if min_cache is not None:
                if not has_cache or cache_val < min_cache:
                    cb.setChecked(False)
                    continue

            eff_raw = p.get("effective_multiplier")
            if max_eff is not None:
                if eff_raw is None or float(eff_raw) > max_eff:
                    cb.setChecked(False)
                    continue

            nom_mult = float(p.get("rate_multiplier", 1.0))
            if max_nom is not None and nom_mult > max_nom:
                cb.setChecked(False)
                continue

            cb.setChecked(True)

        self.update_count_label()

    def apply_good_preset(self):
        self.featured_providers = set(DEFAULT_FEATURED_PROVIDERS)
        for code, cb in self.provider_checkboxes.items():
            cb.setChecked(code in self.featured_providers)
            self._update_provider_name_color(code)
        self.update_count_label()

    def save_and_apply(self):
        excluded_codes = self.excluded_providers.difference(self.provider_exclude_checkboxes)
        excluded_codes.update(code for code, checkbox in self.provider_exclude_checkboxes.items() if checkbox.isChecked())
        config = self.aihub_client.config
        if config is None:
            self.save_message.setText("配置不可用，无法保存精选与选池设置")
            return
        previous_config = config.config.copy()
        try:
            config.set("aihub_excluded_providers", sorted(excluded_codes), auto_save=False)
            config.set("aihub_candidate_pool", self.candidate_pool.currentData(), auto_save=False)
            # The featured setter commits all three settings and invalidates model caches.
            if self.aihub_client.set_featured_providers(sorted(self.featured_providers)) is False:
                raise OSError("Configuration save failed")
        except Exception:
            config.config.clear()
            config.config.update(previous_config)
            self.save_message.setText("精选与选池设置未能保存，请检查配置文件后重试")
            return
        self.save_message.clear()

        self.filters_changed.emit()
        self.close()

    def _open_history(self, code: str, dimension: str = "dual"):
        try:
            from ui.history_timeline_dialog import AIHubHistoryDialog
            dlg = AIHubHistoryDialog(self.aihub_client, initial_code=code, initial_dimension=dimension, parent=self)
            snapshot_updated = getattr(self.parent(), "aihub_snapshot_updated", None)
            if snapshot_updated is not None:
                snapshot_updated.connect(dlg.refresh_history)
            try:
                dlg.exec_()
            finally:
                dlg.deleteLater()
        except Exception as e:
            print("Error opening history dialog:", e)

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
