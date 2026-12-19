"""Preview and export an allowlisted, asynchronous diagnostic snapshot."""

import json
from datetime import datetime

from PyQt5.QtCore import pyqtSlot
from PyQt5.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QTextEdit, QPushButton, QFileDialog, QMessageBox

from core.diagnostics import diagnostic_snapshot, save_diagnostic_report
from ui.aihub_automation import BackgroundTask


class DiagnosticsDialog(QDialog):
    def __init__(self, storage, parent=None):
        super().__init__(parent)
        self.storage = storage
        self.report = None
        self.task = None
        self.closed = False
        self._generation = 0
        self.finished.connect(self._finished)
        self.setWindowTitle("运行诊断")
        self.resize(680, 540)
        layout = QVBoxLayout(self)
        note = QLabel("报告包含版本、当前进程资源、历史记录数量与覆盖时间。可先预览，再保存用于排查。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.preview = QTextEdit()
        self.preview.setReadOnly(True)
        layout.addWidget(self.preview)
        controls = QHBoxLayout()
        self.refresh_button = QPushButton("刷新诊断")
        self.refresh_button.clicked.connect(self.refresh)
        self.export_button = QPushButton("保存诊断报告")
        self.export_button.clicked.connect(self.export)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.accept)
        controls.addWidget(self.refresh_button)
        controls.addWidget(self.export_button)
        controls.addStretch()
        controls.addWidget(close_button)
        layout.addLayout(controls)
        self.refresh()

    def _finished(self, result):
        if self.closed:
            return
        self.closed = True
        self._generation += 1

    def showEvent(self, event):
        if self.closed:
            self.closed = False
            self.refresh()
        super().showEvent(event)

    def refresh(self):
        if self.task is not None:
            return
        self.report = None
        self.refresh_button.setEnabled(False)
        self.export_button.setEnabled(False)
        self.preview.setPlainText("正在收集运行信息…")
        storage = self.storage
        generation = self._generation
        self.task = BackgroundTask(lambda: diagnostic_snapshot(storage), self)
        self.task.generation = generation
        self.task.completed.connect(self._collection_finished)
        self.task.start()

    @pyqtSlot(object, str)
    def _collection_finished(self, report, error):
        task = self.sender()
        if task is self.task:
            self._collected(report, error, task.generation)

    def _collected(self, report, error, generation):
        task, self.task = self.task, None
        if task:
            task.deleteLater()
        if self.closed:
            return
        if generation != self._generation:
            self.refresh()
            return
        self.refresh_button.setEnabled(True)
        if error or report is None:
            self.preview.setPlainText("收集失败，请稍后刷新。")
            return
        self.report = report
        self.preview.setPlainText(json.dumps(report, ensure_ascii=False, indent=2))
        self.export_button.setEnabled(True)

    def export(self):
        if self.report is None:
            return
        filename = "widget-diagnostics-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".json"
        path, _ = QFileDialog.getSaveFileName(self, "保存诊断报告", filename, "JSON (*.json)")
        if not path:
            return
        try:
            save_diagnostic_report(path, self.report)
        except (OSError, ValueError, TypeError):
            QMessageBox.warning(self, "保存失败", "报告保存失败，请检查目标目录后重试。")
            return
        QMessageBox.information(self, "已保存", "诊断报告已保存。")
