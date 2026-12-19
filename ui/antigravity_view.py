"""Weekly Gemini and Claude/GPT quota comparison for Antigravity."""

from datetime import datetime
from html import escape

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ui.sparkline_widget import QuotaSparklineWidget
from ui.quota_display import format_quota_value, quota_health_color


class AntigravityQuotaView(QWidget):
    """Show two seven-day quota pools and their reset times."""

    def __init__(self, parent=None, scale=1.0):
        super().__init__(parent)
        self.scale = max(0.5, float(scale))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        self.group_title = QLabel("Antigravity 配额池", self)
        self.group_title.setStyleSheet("font-weight: 600; color: #E5E7EB;")
        header.addWidget(self.group_title)
        header.addStretch()
        layout.addLayout(header)

        self.card = QFrame(self)
        self.card.setProperty("class", "CardSection")
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(8, 6, 8, 6)
        card_layout.setSpacing(4)

        legend = QHBoxLayout()
        legend.setSpacing(10)
        self.gemini_legend = QLabel("● Gemini", self.card)
        self.gemini_legend.setTextFormat(Qt.RichText)
        self.gemini_legend.setStyleSheet("color: #60A5FA;")
        self.claude_gpt_legend = QLabel("● Claude/GPT", self.card)
        self.claude_gpt_legend.setTextFormat(Qt.RichText)
        self.claude_gpt_legend.setStyleSheet("color: #F59E0B;")
        legend.addWidget(self.gemini_legend)
        legend.addWidget(self.claude_gpt_legend)
        legend.addStretch()
        card_layout.addLayout(legend)

        self.chart = QuotaSparklineWidget(self.card)
        self.chart.set_scale(self.scale)
        card_layout.addWidget(self.chart)

        self.reset_rows = QVBoxLayout()
        self.reset_rows.setSpacing(2)
        card_layout.addLayout(self.reset_rows)

        self.status_label = QLabel(self.card)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #F59E0B;")
        card_layout.addWidget(self.status_label)
        layout.addWidget(self.card)
        self.set_unavailable("正在等待配额数据")

    def set_scale(self, scale):
        self.scale = max(0.5, float(scale))
        self.chart.set_scale(self.scale)

    def set_unavailable(self, message):
        self.chart.set_series_data([])
        self._clear_reset_rows()
        self.gemini_legend.hide()
        self.claude_gpt_legend.hide()
        self.status_label.setText(str(message))
        self.status_label.show()

    def update_pools(self, gemini_pool, claude_gpt_pool):
        pools = (
            ("Gemini", gemini_pool, "#60A5FA"),
            ("Claude/GPT", claude_gpt_pool, "#F59E0B"),
        )
        series = []
        active = []
        legends = {"Gemini": self.gemini_legend, "Claude/GPT": self.claude_gpt_legend}
        for name, pool, color in pools:
            legend = legends[name]
            legend.setVisible(isinstance(pool, dict))
            if not isinstance(pool, dict):
                continue
            remaining = pool.get("remaining_percent")
            legend.setText(
                f'<span style="color:{color}">● {escape(name)}</span> '
                f'<span style="color:{quota_health_color(remaining)}; font-weight:700">'
                f'{format_quota_value(remaining)}</span>'
            )
            points = pool.get("curve_points") or []
            if points:
                series.append({"name": name, "color": color, "points": points})
            if pool.get("reset_at") is not None:
                active.append((name, int(pool["reset_at"])))

        self.chart.set_series_data(series)
        self._clear_reset_rows()
        self._show_reset_rows(active)
        self.status_label.setText("" if series else "暂无可用的七天配额样本")
        self.status_label.setVisible(not bool(series))

    def _show_reset_rows(self, resets):
        if len(resets) == 2 and resets[0][1] == resets[1][1]:
            self._add_reset_row("共同重置", resets[0][1])
            return
        for name, reset_at in resets:
            self._add_reset_row(name, reset_at)

    def _add_reset_row(self, name, reset_at):
        label = QLabel(f"{name} 重置倒计时：{self._countdown(reset_at)}", self.card)
        label.setStyleSheet("color: #9CA3AF;")
        self.reset_rows.addWidget(label)

    @staticmethod
    def _countdown(reset_at):
        remaining = max(0, reset_at - int(datetime.now().timestamp()))
        days, remainder = divmod(remaining, 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes = remainder // 60
        return f"{days}d{hours}h" if days else f"{hours}h{minutes}m" if hours else "即将重置" if minutes == 0 else f"{minutes}m"

    def _clear_reset_rows(self):
        while self.reset_rows.count():
            item = self.reset_rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
