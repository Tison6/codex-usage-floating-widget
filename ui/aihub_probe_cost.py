"""脱敏展示 AIHub 质量检测费用，并在后台读取只读账单。"""

import copy
import threading

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (QDialog, QHBoxLayout, QLabel, QPushButton, QTableWidget,
                             QTableWidgetItem, QVBoxLayout)

from core.aihub_probe_cost import STAGES, WINDOWS, cached_report
from ui.aihub_automation import BackgroundTask


def _money(value):
    return f"${value:.6f}" if isinstance(value, (int, float)) else "未知"


class ProbeCostDialog(QDialog):
    def __init__(self, parent, config, store):
        super().__init__(parent)
        self.config = config
        self.store = store
        self._cancelled = threading.Event()
        self.task = None
        self.setWindowTitle("AIHub 检测费用")
        self.resize(920, 520)
        if parent:
            self.setStyleSheet(parent.styleSheet())
        layout = QVBoxLayout(self)
        self.status = QLabel("按 key、分组、模型和检测时间读取最近 7 天账单。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget(len(STAGES), 7, self)
        self.table.setHorizontalHeaderLabels(("检测阶段", "今日实扣", "今日估算",
                                              "24 小时实扣", "24 小时估算",
                                              "7 天实扣", "7 天估算"))
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setStretchLastSection(True)
        for index, stage in enumerate(STAGES):
            self.table.setItem(index, 0, QTableWidgetItem(stage))
        layout.addWidget(self.table, 1)
        controls = QHBoxLayout()
        self.refresh_button = QPushButton("读取费用")
        self.refresh_button.clicked.connect(self.refresh)
        controls.addWidget(self.refresh_button)
        controls.addStretch(1)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.close)
        controls.addWidget(close_button)
        layout.addLayout(controls)
        self.refresh()

    def refresh(self):
        if self.task is not None or self._cancelled.is_set():
            return
        config = copy.deepcopy(self.config)
        store = self.store
        cancelled = self._cancelled.is_set
        self.status.setText("正在后台读取 AIHub 用量账单与本地检测记录…")
        self.refresh_button.setEnabled(False)
        self.task = BackgroundTask(lambda: cached_report(config, store, cancelled), self)
        self.task.completed.connect(self._loaded)
        self.task.start()

    def _loaded(self, report, error):
        task, self.task = self.task, None
        if task is not None:
            task.deleteLater()
        if self._cancelled.is_set():
            return
        self.refresh_button.setEnabled(True)
        if error:
            self.status.setText(error)
            return
        self.status.setText(
            f"统计时间：北京时间 {self._local_time(report['as_of'])}　"
            f"币种：美元　来源：{report['source']}　缓存有效期：5 分钟。"
            "归属按匿名 key 指纹、检测分组、模型和时间窗匹配。"
            f"参与统计的 key：{'、'.join(key['role'] + ' ' + key['key_ref'] for key in report['keys'])}。"
            "账单无法唯一匹配检测阶段时计入未归属。主 key 与普通业务可能重叠的账单不会分摊到检测阶段。")
        for row, stage in enumerate(STAGES):
            self.table.item(row, 0).setText(stage)
            for period_index, (period, _) in enumerate(WINDOWS):
                actual = report["windows"][period][stage]
                estimate = report["estimated"][period].get(stage)
                estimate_count = report["estimated_samples"][period].get(stage, 0)
                actual_column = 1 + period_index * 2
                actual_text = (f"{_money(actual['usd'])} · {actual['count']} 笔"
                               if actual["count"] else "无匹配账单")
                estimate_text = _money(estimate) if estimate_count else "无估算样本"
                for column, text in ((actual_column, actual_text),
                                     (actual_column + 1, estimate_text)):
                    item = QTableWidgetItem(text)
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    self.table.setItem(row, column, item)
        self.table.resizeColumnsToContents()

    @staticmethod
    def _local_time(timestamp):
        from datetime import datetime, timezone, timedelta
        return datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

    def closeEvent(self, event):
        self._cancelled.set()
        super().closeEvent(event)


def show_probe_cost(parent, config, store):
    """Open the probe cost page using the caller's config dict and automation store."""
    dialog = ProbeCostDialog(parent, config, store)
    dialog.exec_()
