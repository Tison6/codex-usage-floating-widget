"""Gemini and Claude/GPT quota display for Antigravity."""

from datetime import datetime

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ui.sparkline_widget import QuotaSparklineWidget
from ui.quota_display import quota_value_markup


GEMINI_WEEKLY_COLOR = "#60A5FA"
CLAUDE_GPT_WEEKLY_COLOR = "#F59E0B"


class AntigravityQuotaView(QWidget):
    """Show both model pools and their weekly quota trends."""

    def __init__(self, parent=None, scale=1.0):
        super().__init__(parent)
        self.scale = max(0.5, float(scale))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        self.group_title = QLabel("Antigravity 配额池", self)
        header.addWidget(self.group_title)
        header.addStretch()
        layout.addLayout(header)

        self.card = QFrame(self)
        self.card.setProperty("class", "CardSection")
        self.card_layout = QVBoxLayout(self.card)

        self.quota_grid = QGridLayout()
        self.quota_grid.setColumnStretch(2, 1)
        self.pool_labels = []
        self.pool_titles = []
        for index, name in enumerate(("Gemini", "Claude/GPT")):
            row = index * 3
            title = QLabel(name, self.card)
            self.pool_titles.append(title)
            self.quota_grid.addWidget(title, row, 0, 1, 2)
            labels = []
            for column in range(2):
                quota = QLabel(self.card)
                quota.setTextFormat(Qt.RichText)
                quota.setWordWrap(True)
                quota.setAlignment(Qt.AlignLeft | Qt.AlignTop)
                reset = QLabel(self.card)
                reset.setWordWrap(True)
                reset.setAlignment(Qt.AlignLeft | Qt.AlignTop)
                self.quota_grid.addWidget(quota, row + 1, column)
                self.quota_grid.addWidget(reset, row + 2, column)
                labels.append((quota, reset))
            self.pool_labels.append(labels)
        self.card_layout.addLayout(self.quota_grid)

        self.chart_legend = QLabel(self.card)
        self.chart_legend.setTextFormat(Qt.RichText)
        self.chart_legend.setWordWrap(True)
        self.card_layout.addWidget(self.chart_legend)

        self.chart = QuotaSparklineWidget(self.card)
        self.chart.setToolTip("横轴为各配额池周周期的进度，纵轴为剩余额度。灰色虚线表示匀速消耗。")
        self.card_layout.addWidget(self.chart)

        self.status_label = QLabel(self.card)
        self.status_label.setWordWrap(True)
        self.card_layout.addWidget(self.status_label)
        layout.addWidget(self.card)
        self.set_scale(self.scale)
        self.set_unavailable("正在等待配额数据")

    def set_scale(self, scale):
        self.scale = max(0.5, float(scale))
        heading_size = max(7, round(11 * self.scale))
        detail_size = max(6, round(10 * self.scale))
        heading_style = f"font-size: {heading_size}px; font-weight: 600; color: #E5E7EB;"
        detail_style = f"font-size: {detail_size}px; color: #9CA3AF;"
        margin_x = round(6 * self.scale)
        margin_y = round(5 * self.scale)
        self.card_layout.setContentsMargins(margin_x, margin_y, margin_x, margin_y)
        self.card_layout.setSpacing(max(2, round(3 * self.scale)))
        self.group_title.setStyleSheet(heading_style)
        for title, labels in zip(self.pool_titles, self.pool_labels):
            title.setStyleSheet(heading_style)
            for quota, reset in labels:
                quota.setStyleSheet(f"font-size: {heading_size}px; color: #E5E7EB;")
                reset.setStyleSheet(detail_style)
        self.quota_grid.setHorizontalSpacing(max(2, round(4 * self.scale)))
        self.quota_grid.setVerticalSpacing(max(2, round(2 * self.scale)))
        self.chart_legend.setStyleSheet(f"font-size: {detail_size}px; color: #E5E7EB;")
        self.status_label.setStyleSheet(f"font-size: {detail_size}px; color: #F59E0B;")
        self.chart.set_scale(self.scale)

    def set_unavailable(self, message):
        self.chart.set_series_data([])
        for title, labels in zip(self.pool_titles, self.pool_labels):
            title.hide()
            for quota, reset in labels:
                quota.hide()
                reset.hide()
        self.chart_legend.hide()
        self.chart.hide()
        self.status_label.setText(str(message))
        self.status_label.show()

    def update_pools(self, five_hour_pool, weekly_pool, claude_gpt_5h=None, claude_gpt_weekly=None):
        for title, labels, pools in zip(
            self.pool_titles, self.pool_labels,
            ((five_hour_pool, weekly_pool), (claude_gpt_5h, claude_gpt_weekly)),
        ):
            title.setVisible(any(pool is not None for pool in pools))
            for (quota, reset), pool, (name, color) in zip(
                labels, pools, (("5小时", "#60A5FA"), ("周限额", "#F59E0B")),
            ):
                quota.setVisible(pool is not None)
                reset.setVisible(pool is not None)
                if pool is not None:
                    quota.setText(
                        f'<span style="color:{color}">{name}</span> '
                        + quota_value_markup(pool.get("remaining_percent"))
                    )
                    reset_at = pool.get("reset_at")
                    countdown = self._countdown(int(reset_at)) if reset_at is not None else "—"
                    reset.setText(countdown if countdown == "即将重置" else f"重置：{countdown}")

        series = []
        for name, pool, color in (
            ("Gemini", weekly_pool, GEMINI_WEEKLY_COLOR),
            ("Claude/GPT", claude_gpt_weekly, CLAUDE_GPT_WEEKLY_COLOR),
        ):
            points = (pool or {}).get("curve_points")
            if points:
                series.append({"name": name, "color": color, "points": points})

        self.chart.set_series_data(series)
        self.chart_legend.setText("周限额 · " + " &nbsp; ".join(
            f'<span style="color:{item["color"]}">{item["name"]}</span>' for item in series
        ))
        self.chart_legend.setVisible(bool(series))
        self.chart.setVisible(bool(series))
        self.status_label.setText("周限额趋势等待本地采样")
        self.status_label.setVisible(not series)

    @staticmethod
    def _countdown(reset_at):
        remaining = max(0, reset_at - int(datetime.now().timestamp()))
        days, remainder = divmod(remaining, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes = remainder // 60
        return f"{days}d{hours}h" if days else f"{hours}h{minutes}m" if hours else "即将重置" if minutes == 0 else f"{minutes}m"
