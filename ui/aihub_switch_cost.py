"""Read-only, nonblocking cache switching cost observations."""

import copy
from datetime import datetime
from html import escape

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton, QTextEdit, QVBoxLayout

from core.aihub_automation import AutomationEngine, options
from core.aihub_switch_cost import load_observation
from ui.aihub_automation import BackgroundTask


def money(value):
    return f"{value:.6f} 美元" if value is not None else "待取得数据"


def observation_html(report):
    heading = (f"<b>{escape(str(report.get('group', report['group_id'])))} → "
               f"{escape(str(report.get('candidate') or '未选择'))}</b> · "
               f"{escape(report['model'].removeprefix('gpt-'))}")
    at = datetime.fromtimestamp(report["at"]).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    parts = [f"<p style='color:#00C8FF'>{heading}</p>",
             f"<p style='color:#94A3B8'>读取时间 {at}<br>{escape(report['source'])}<br>"
             f"可用 {report['sample_count']} 条 · 字段或计费口径排除 {report['excluded_count']} 条</p>"]
    if report.get("sample_start"):
        start = datetime.fromtimestamp(report["sample_start"]).astimezone().strftime("%m-%d %H:%M")
        end = datetime.fromtimestamp(report["sample_end"]).astimezone().strftime("%m-%d %H:%M")
        parts.append(f"<p style='color:#94A3B8'>样本时间 {start} ～ {end} · 每轮实付均值 "
                     f"{money(report.get('observed_average'))}</p>")
    if report.get("reference_stale"):
        parts.append("<p style='color:#F59E0B'>官网参考数据已过期，刷新列表后重新读取费用观察。</p>")
    if "new_steady_cost" in report:
        items = (("同 token 量的当前分组费用", money(report["old_steady_cost"])),
                 ("候选稳态每轮费用", money(report["new_steady_cost"])),
                 ("预计每轮节省", money(report["saving_per_round"])),
                 ("主 key 实测缓存率", f"{report['observed_cache_percent']:.2f}%"),
                 ("候选参考缓存率", f"{report['target_cache_percent']:.2f}%"),
                 ("平均输入 / 输出 token", f"{report['average_input_tokens']:.1f} / {report['average_output_tokens']:.1f}"))
        parts.append("<table cellspacing='8'>" + "".join(
            f"<tr><td style='color:#94A3B8'>{label}</td><td style='color:#38BDF8'><b>{value}</b></td></tr>"
            for label, value in items) + "</table>")
    for scenario in report["scenarios"]:
        rounds = f"{scenario['rounds']} 轮" if scenario['rounds'] is not None else "不回本"
        color = "#10B981" if scenario["rounds"] is not None else "#EF4444"
        parts.append(f"<p><b>{escape(scenario['label'])}</b><br>首轮 {money(scenario['cold_cost'])} · "
                     f"重建增量 {money(scenario['rebuild_increment'])}<br>"
                     f"<span style='color:{color}'>预计切后累计 {rounds}</span></p>")
    if report["missing"]:
        parts.append("<p style='color:#F59E0B'><b>待取得的数据</b><br>" + "<br>".join(
            escape(item) for item in report["missing"]) + "</p>")
    parts.extend(f"<p style='color:#94A3B8'>{escape(item)}</p>" for item in report.get("assumptions", []))
    return "".join(parts)


class CostObservationDialog(QDialog):
    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.task = None
        self._closed = False
        self.setWindowTitle("缓存与切换费用观察")
        self.resize(820, 650)
        self.setStyleSheet(parent.styleSheet() if parent else "")
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("比较候选"))
        self.candidate = QComboBox()
        top.addWidget(self.candidate, 1)
        self.read = QPushButton("读取费用观察")
        self.read.clicked.connect(self.refresh)
        top.addWidget(self.read)
        layout.addLayout(top)
        self.records = QTextEdit()
        self.records.setReadOnly(True)
        layout.addWidget(self.records, 1)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        layout.addWidget(close)
        self.finished.connect(self._finish)
        QTimer.singleShot(0, self.refresh)

    def _finish(self):
        self._closed = True

    def refresh(self):
        if self.task is not None or self._closed:
            return
        config = copy.deepcopy(self.controller.config.config)
        snapshot = copy.deepcopy(self.controller.client.cached_data or {})
        previous = self.candidate.currentData() or {}
        self.candidate.clear()
        for row in AutomationEngine._candidate_rows(snapshot, options(config)):
            self.candidate.addItem(row["code"], row)
            if str(row.get("group_id")) == str(previous.get("group_id")):
                self.candidate.setCurrentIndex(self.candidate.count() - 1)
        candidate = self.candidate.currentData() or {}
        self.read.setEnabled(False)
        self.candidate.setEnabled(False)
        self.read.setText("正在读取…")
        self.records.setPlainText("正在读取主 key 当前分组与真实账单…")
        store = self.controller.store
        self.task = BackgroundTask(lambda: load_observation(config, snapshot, candidate, store), self)
        self.task.configuration = config
        self.task.completed.connect(self.loaded)
        self.task.start()

    def loaded(self, report, error):
        task, self.task = self.task, None
        configuration = task.configuration
        task.deleteLater()
        if self._closed:
            return
        self.read.setEnabled(True)
        self.candidate.setEnabled(True)
        self.read.setText("读取费用观察")
        if (options(configuration) != options(self.controller.config)
                or configuration.get("aihub_email") != self.controller.config.get("aihub_email")):
            self.records.setPlainText("设置已变化，请重新读取费用观察。")
        elif error:
            self.records.setPlainText(error)
        else:
            self.records.setHtml(observation_html(report))
