"""Local AIHub leaderboard settings."""

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton,
    QSpinBox, QVBoxLayout, QWidget,
)

from core.aihub_client import DEFAULT_RANKING, RANK_METRICS, RANKING_KEY, ranking_settings
from core.aihub_snapshot_cache import RANGES


METRIC_TIPS = {
    "multiplier": "标称倍率，0.05× 及以下满分，0.30× 及以上零分",
    "effective_price": "每百万输入 Token 实价，0.05 及以下满分，0.30 及以上零分",
    "ttft": "首字延迟时间（TTFT），2 秒及以内满分，50 秒及以上零分",
    "cache_hit_rate": "65% 及以下零分，92% 及以上满分",
    "success_rate": "50% 及以下零分，100% 满分",
    "tps": "每秒输出 Token 数，达到 40 满分。图片分组跳过此项。",
}


class RankingDialog(QDialog):
    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("AIHub 供应商排序")
        self.setMinimumWidth(486)
        self.setStyleSheet("""
            QDialog {background: #141922; color: #E2E8F0;}
            QLabel {color: #CBD5E1;}
            QComboBox, QSpinBox, QPushButton {background: #222C3B; color: #E2E8F0;
                border: 1px solid #38475D; border-radius: 4px; padding: 4px 7px;}
            QPushButton:hover, QSpinBox:focus {border-color: #38BDF8;}
            QPushButton#apply {background: #075985; border-color: #0284C7; color: white;}
            QLabel#window {color: #7DD3FC; font-weight: bold;}
            QSpinBox:disabled, QLabel:disabled {color: #78869B;}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(12)
        header = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.addItem("自定义权重", "weighted")
        self.mode.addItem("真实倍率优先", "multiplier")
        self.mode.setAccessibleName("排序方式")
        header.addWidget(self.mode)
        header.addStretch()
        self.total = QLabel()
        header.addWidget(self.total)
        layout.addLayout(header)

        self.controls = QWidget()
        grid = QGridLayout(self.controls)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        self.inputs = {}
        headers = ("1h", "6h", "1d", "7d")
        grid.addWidget(QLabel("指标"), 0, 0)
        for column, header in enumerate(headers, 1):
            title = QLabel(header)
            title.setObjectName("window")
            title.setAlignment(Qt.AlignCenter)
            grid.addWidget(title, 0, column)
            grid.setColumnStretch(column, 1)
        for index, (key, (label, *_)) in enumerate(RANK_METRICS.items(), 1):
            name = QLabel(label)
            name.setToolTip(METRIC_TIPS[key])
            grid.addWidget(name, index, 0)
            self.inputs[key] = {}
            for column, window in enumerate(RANGES, 1):
                number = QSpinBox()
                number.setRange(0, 200 if key == "ttft" else 100)
                number.setMinimumWidth(72)
                number.setAlignment(Qt.AlignCenter)
                number.setAccessibleName(f"{label} {headers[column - 1]} 权重")
                number.setToolTip(METRIC_TIPS[key])
                number.valueChanged.connect(self._update_state)
                self.inputs[key][window] = number
                grid.addWidget(number, index, column)
        layout.addWidget(self.controls)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setStyleSheet("color: #94A3B8")
        layout.addWidget(self.note)
        buttons = QHBoxLayout()
        reset = QPushButton("恢复默认")
        reset.clicked.connect(lambda: self._set_values(DEFAULT_RANKING))
        buttons.addWidget(reset)
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.apply_button = QPushButton("应用")
        self.apply_button.setObjectName("apply")
        self.apply_button.setDefault(True)
        self.apply_button.clicked.connect(self._save)
        buttons.addWidget(self.apply_button)
        layout.addLayout(buttons)
        self.mode.currentIndexChanged.connect(self._update_state)
        self._set_values(ranking_settings(config))

    def _set_values(self, settings):
        self.mode.setCurrentIndex(self.mode.findData(settings["mode"]))
        for key, row in self.inputs.items():
            for window, number in row.items():
                number.setValue(settings["weights"][key][window])
        self._update_state()

    def _update_state(self):
        total = sum(number.value() for row in self.inputs.values() for number in row.values())
        weighted = self.mode.currentData() == "weighted"
        self.controls.setEnabled(weighted)
        self.apply_button.setEnabled(not weighted or total > 0)
        self.total.setText(f"总权重 {total} · 自动归一化" if weighted else "1h 校正倍率升序")
        if not weighted:
            self.note.setText("按校正后的 1h 真实倍率从低到高排列，缺失值排在末尾。")
        elif not total:
            self.note.setText("请至少为一项基础指标设置正权重。")
        else:
            self.note.setText("缺值用本组同指标其他时窗的均值。四窗全缺计 0 分，可估算的实价除外。\n旧配置的全样本耗时与 TTFT 权重合并，每窗最高 200。")

    def _save(self):
        weights = {key: {window: number.value() for window, number in row.items()}
                   for key, row in self.inputs.items()}
        if not any(sum(row.values()) for row in weights.values()):
            weights = DEFAULT_RANKING["weights"]
        settings = {"mode": self.mode.currentData(), "weights": weights}
        if not self.config or not self.config.set(RANKING_KEY, settings):
            self.note.setText("排序设置保存失败，请检查配置文件写入权限。")
            return
        self.accept()
