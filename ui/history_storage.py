"""Background history inventory, previewed cleanup and manual file compression."""

from datetime import datetime
import threading

from PyQt5.QtCore import pyqtSignal, pyqtSlot
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QFileDialog, QMessageBox, QPushButton, QScrollArea, QSpinBox, QTextEdit, QVBoxLayout, QWidget,
)

from core.history_storage import HistoryStorage, StorageError, IQ_SOURCES
from core.history_retention import (
    RETENTION_SOURCES, preview_retention, retention_policy, validate_retention_policy,
)
from ui.aihub_automation import BackgroundTask
from ui.styles import SCROLL_AREA_STYLE


def display_time(value, numeric):
    if value is None:
        return "暂无记录"
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M") if numeric else str(value)
    except (TypeError, ValueError, OverflowError, OSError):
        return "时间格式异常"


class HistoryStorageDialog(QDialog):
    policy_saved = pyqtSignal()

    def __init__(self, metrics_path, gpu_path, iq_path, parent=None, config=None):
        super().__init__(parent)
        self.config = config
        self.storage = HistoryStorage(metrics_path, gpu_path, iq_path)
        self.task = None
        self.preview = None
        self.cancelled = threading.Event()
        self.closed = False
        self._generation = 0
        self.setWindowTitle("历史与空间管理")
        self.setStyleSheet("""
            QDialog { background: #111827; color: #E5E7EB; }
            QLabel, QCheckBox { color: #B6C3D5; }
            QGroupBox { color: #E5E7EB; border: 1px solid #374151;
                        border-radius: 6px; margin-top: 10px; padding-top: 12px; }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; }
            QPushButton, QComboBox, QSpinBox {
                background: #1F2937; color: #E5E7EB; border: 1px solid #4B5563;
                border-radius: 5px; padding: 6px;
            }
            QPushButton:hover { background: #334155; border-color: #38BDF8; }
            QPushButton:disabled, QComboBox:disabled, QSpinBox:disabled { color: #6B7280; }
            QComboBox QAbstractItemView {
                background: #1F2937; color: #E5E7EB; selection-background-color: #374151;
            }
            QTextEdit { background: #182131; color: #B6C3D5; border: 1px solid #374151;
                        border-radius: 6px; padding: 6px; }
        """)
        self.resize(820, 820)
        self.finished.connect(self._closed)
        self.destroyed.connect(self.cancelled.set)
        outer = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(SCROLL_AREA_STYLE)
        scroll.verticalScrollBar().setStyleSheet("""
            QScrollBar { background: #182131; width: 9px; border: none; }
            QScrollBar::handle { background: #4B5563; min-height: 24px; border-radius: 4px; }
            QScrollBar::add-line, QScrollBar::sub-line { height: 0px; }
            QScrollBar::add-page, QScrollBar::sub-page { background: #182131; }
        """)
        content = QWidget(scroll)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        layout = QVBoxLayout(content)
        note = QLabel("按实际数据库显示记录范围与占用。AIHub 指标和查询记录共用一个文件，文件大小包含日志。")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.report = QTextEdit()
        self.report.setReadOnly(True)
        self.report.setMinimumHeight(130)
        layout.addWidget(self.report)
        controls = QHBoxLayout()
        self.source = QComboBox()
        for label, key in (("AIHub 指标", "metrics"), ("AIHub 查询记录", "queries"),
                           ("服务器占用明细（先汇总）", "gpu"), ("服务器小时汇总", "gpu_summary"),
                           ("自动 IQ 旧图片与原始回答", "iq_auto"),
                           ("手动 IQ 旧图片与原始回答", "iq_manual")):
            self.source.addItem(label, key)
        self.days = QSpinBox()
        self.days.setRange(1, 3650)
        self.days.setValue(30)
        self.days.setSuffix(" 天")
        controls.addWidget(self.source)
        controls.addWidget(QLabel("保留最近"))
        controls.addWidget(self.days)
        self.preview_button = QPushButton("预览清理")
        self.preview_button.clicked.connect(self.preview_cleanup)
        controls.addWidget(self.preview_button)
        self.clean_button = QPushButton("清理预览中的记录")
        self.clean_button.setEnabled(False)
        self.clean_button.clicked.connect(self.clean)
        controls.addWidget(self.clean_button)
        layout.addLayout(controls)
        self.status = QLabel("正在读取…")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        explanation = QLabel("清理后释放的数据库页供后续写入复用，文件大小可能保持原值。"
                             "IQ 清理保留检测结论、时间、费用和决策统计。可在供应商详情中标记保留重要轮次。")
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        compression = QHBoxLayout()
        self.compact_button = QPushButton("手动压缩所选数据库文件")
        self.compact_button.clicked.connect(self.compact)
        compression.addWidget(self.compact_button)
        compression_note = QLabel("压缩所选来源共用的整个文件，保留全部表记录。仅手动执行，可取消。"
                                 "前后占用包含数据库日志，执行时需临时磁盘空间。")
        compression_note.setWordWrap(True)
        compression.addWidget(compression_note, 1)
        layout.addLayout(compression)
        export_controls = QHBoxLayout()
        self.export_button = QPushButton("导出 IQ 与切组历史")
        self.export_button.clicked.connect(self.export_history)
        export_controls.addWidget(self.export_button)
        export_note = QLabel("归档本机已保存的全部账号检测摘要、逐题分数、复核版本与切组决策。"
                             "导出文件为 ZIP，内含可读取的 JSONL 记录和校验清单。")
        export_note.setWordWrap(True)
        export_controls.addWidget(export_note, 1)
        layout.addLayout(export_controls)
        self.automatic_controls = []
        self.approved_policy = None
        if self.config is not None:
            self.build_retention_settings(layout)
        buttons = QHBoxLayout()
        self.refresh_button = QPushButton("刷新占用")
        self.refresh_button.clicked.connect(self.refresh)
        self.cancel_button = QPushButton("取消当前操作")
        self.cancel_button.clicked.connect(self.cancelled.set)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        buttons.addWidget(self.refresh_button)
        buttons.addStretch()
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(close)
        outer.addLayout(buttons)
        self._retained_days = {}
        self._source_key = self.source.currentData()
        self.source.currentIndexChanged.connect(self.source_changed)
        self.days.valueChanged.connect(self.invalidate_preview)
        self.refresh()

    def build_retention_settings(self, layout):
        group = QGroupBox("自动保留", self)
        grid = QGridLayout(group)
        policy = retention_policy(self.config)
        self.automatic_enabled = QCheckBox("启用每日自动维护", group)
        self.automatic_enabled.setChecked(policy["enabled"])
        grid.addWidget(self.automatic_enabled, 0, 0, 1, 2)
        self.automatic_controls.append(self.automatic_enabled)
        self.retention_sources = {}
        for row, (key, label, default) in enumerate(RETENTION_SOURCES, 1):
            checkbox = QCheckBox(label, group)
            checkbox.setChecked(policy["sources"][key]["enabled"])
            days = QSpinBox(group)
            days.setRange(1, 3650)
            days.setValue(policy["sources"][key]["days"])
            days.setSuffix(" 天")
            days.setToolTip(f"保留最近天数，默认 {default} 天")
            self.retention_sources[key] = (checkbox, days)
            grid.addWidget(checkbox, row, 0)
            grid.addWidget(days, row, 1)
            self.automatic_controls.extend((checkbox, days))
            checkbox.toggled.connect(self.invalidate_policy_preview)
            days.valueChanged.connect(self.invalidate_policy_preview)
        note = QLabel("每日维护一次。服务器明细先按小时和连续占用段汇总，保留采样数量、峰值及占用区间。"
                      "IQ 按来源保留图片，固定保留及运行中轮次受保护。启用前请预览范围。", group)
        note.setWordWrap(True)
        grid.addWidget(note, 7, 0, 1, 2)
        saved = self.config.get("history_retention_last_run", {})
        last = saved.get("at") if isinstance(saved, dict) else None
        self.automatic_status = QLabel("最近完成 " + display_time(last, True), group)
        self.automatic_status.setWordWrap(True)
        grid.addWidget(self.automatic_status, 8, 0, 1, 2)
        self.automatic_preview = QPushButton("预览自动保留范围", group)
        self.automatic_preview.clicked.connect(self.preview_policy)
        self.automatic_save = QPushButton("保存自动保留", group)
        self.automatic_save.clicked.connect(self.save_policy)
        grid.addWidget(self.automatic_preview, 9, 0)
        grid.addWidget(self.automatic_save, 9, 1)
        self.automatic_controls.extend((self.automatic_preview, self.automatic_save))
        self.automatic_enabled.toggled.connect(self.invalidate_policy_preview)
        self.invalidate_policy_preview()
        layout.addWidget(group)

    def selected_policy(self):
        return {"enabled": self.automatic_enabled.isChecked(), "sources": {
            key: {"enabled": checkbox.isChecked(), "days": days.value()}
            for key, (checkbox, days) in self.retention_sources.items()}}

    def invalidate_policy_preview(self):
        self.approved_policy = None
        self.update_policy_controls()

    def update_policy_controls(self):
        if self.config is None:
            return
        enabled = self.automatic_enabled.isChecked()
        self.automatic_save.setEnabled(self.task is None and
                                       (not enabled or self.approved_policy == self.selected_policy()))

    def preview_policy(self):
        policy = self.selected_policy()
        try:
            validate_retention_policy(policy)
        except StorageError as error:
            self.automatic_status.setText(str(error))
            return

        def show_previews(rows):
            lines = []
            for row in rows:
                if row.get("missing"):
                    lines.append(f'{row["label"]} · 尚未创建，后续保留 {row["days"]} 天')
                else:
                    text = f'{row["label"]} · 保留 {row["days"]} 天 · 当前可处理 {row["count"]:,} 条'
                    if "payload_bytes" in row:
                        text += f' · 内容约 {row["payload_bytes"] / 1048576:.2f} MB'
                    lines.append(text)
            self.automatic_status.setText("\n".join(lines))
            self.approved_policy = policy
            self.update_policy_controls()

        self.automatic_status.setText("正在预览自动保留范围…")
        self.run(lambda: preview_retention(self.storage, policy, self.cancelled), show_previews, True)

    def save_policy(self):
        policy = self.selected_policy()
        if policy["enabled"] and policy != self.approved_policy:
            self.automatic_status.setText("请先预览当前保留设置。")
            return
        if self.config.set("history_retention", policy):
            self.automatic_status.setText("自动保留已保存，每日维护一次。" if policy["enabled"] else "自动维护已关闭。")
            self.policy_saved.emit()
        else:
            self.automatic_status.setText("保存失败，原自动保留设置继续生效。")

    def _closed(self, result):
        if self.closed:
            return
        self.closed = True
        self._generation += 1
        self.cancelled.set()

    def closeEvent(self, event):
        self._closed(0)
        super().closeEvent(event)

    def showEvent(self, event):
        if self.closed:
            self.closed = False
            self.refresh()
        super().showEvent(event)

    def invalidate_preview(self):
        self.preview = None
        self.clean_button.setEnabled(False)

    def source_changed(self):
        self._retained_days[self._source_key] = self.days.value()
        self._source_key = self.source.currentData()
        default = dict((key, days) for key, label, days in RETENTION_SOURCES)[self._source_key]
        self.days.setValue(self._retained_days.get(self._source_key, default))
        self.invalidate_preview()

    def run(self, work, completed, cancellable=False):
        if self.task is not None:
            return
        self.cancelled.clear()
        generation = self._generation
        for widget in (self.source, self.days, self.preview_button, self.clean_button, self.refresh_button,
                       self.compact_button, self.export_button,
                       *self.automatic_controls):
            widget.setEnabled(False)
        self.cancel_button.setEnabled(cancellable)

        def execute():
            try:
                return {"result": work()}
            except StorageError as error:
                return {"error": str(error)}

        self.task = BackgroundTask(execute, self)
        self.task.generation = generation
        self.task.on_result = completed
        self.task.completed.connect(self._operation_finished)
        self.task.start()

    @pyqtSlot(object, str)
    def _operation_finished(self, result, error):
        task = self.sender()
        if task is not self.task:
            return
        self.task = None
        generation = task.generation
        completed = task.on_result
        task.deleteLater()
        if self.closed:
            return
        if generation != self._generation:
            self.refresh()
            return
        for widget in (self.source, self.days, self.preview_button, self.refresh_button, self.compact_button,
                       self.export_button,
                       *self.automatic_controls):
            widget.setEnabled(True)
        self.cancel_button.setEnabled(False)
        problem = error or (result or {}).get("error")
        if problem:
            self.status.setText(problem)
            self.invalidate_preview()
        else:
            completed(result["result"])
        self.clean_button.setEnabled(bool(self.preview and self.preview["count"]))
        self.update_policy_controls()

    def refresh(self):
        self.invalidate_preview()
        self.status.setText("正在读取…")
        self.run(self.storage.inspect, self.show_inventory)

    def show_inventory(self, rows):
        lines = []
        for row in rows:
            lines.extend([row["label"], row["path"]])
            if row.get("error"):
                lines.append(row["error"])
            elif not row["exists"]:
                lines.append("尚未创建")
            else:
                lines.append(f'{row["count"]:,} 条记录 · 文件 {row["bytes"] / 1048576:.2f} MB'
                             f' · 可复用 {row["reusable_bytes"] / 1048576:.2f} MB')
                lines.append(f'{display_time(row["first"], row["numeric"])} 至 '
                             f'{display_time(row["last"], row["numeric"])}')
                if row.get("last_cleanup"):
                    lines.append("最近清理 " + display_time(row["last_cleanup"], True))
            lines.append("")
        self.report.setPlainText("\n".join(lines))
        self.status.setText("已读取。选择保留天数后可预览清理范围。")

    def preview_cleanup(self):
        self.invalidate_preview()
        key, days = self.source.currentData(), self.days.value()
        self.status.setText("正在计算清理范围…")
        self.run(lambda: self.storage.preview(key, days, cancelled=self.cancelled), self.show_preview, True)

    def show_preview(self, preview):
        self.preview = preview
        action = "拟清理图片与原始回答" if preview["key"] in IQ_SOURCES else "拟删除记录"
        self.status.setText(
            f'{preview["label"]} · {action} {preview["count"]:,} 条 · '
            f'{display_time(preview["first"], preview["numeric"])} 至 '
            f'{display_time(preview["last"], preview["numeric"])}')
        if preview["key"] in IQ_SOURCES:
            self.status.setText(self.status.text() + f' · 内容约 {preview["payload_bytes"] / 1048576:.2f} MB')
        if preview["key"] == "gpu":
            self.status.setText(self.status.text() + " · 先生成小时占用汇总并核对数量")

    def clean(self):
        if not self.preview or self.task:
            return
        preview = dict(self.preview)
        scope_note = "将清理旧图片和原始回答，保留检测结论与费用。" if preview["key"] in IQ_SOURCES else ""
        answer = QMessageBox.question(
            self, "确认清理历史",
            f'清理“{preview["label"]}”中预览的 {preview["count"]:,} 条旧记录？\n'
            f'保留最近 {preview["days"]} 天。{scope_note}清理提交后无法撤销。',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self.invalidate_preview()
        self.status.setText("正在清理，可取消…")
        self.run(lambda: self.storage.clean(preview, self.cancelled), self.cleaned, cancellable=True)

    def cleaned(self, result):
        unit = "轮图片与原始回答" if result.get("payload_only") else "条记录"
        self.status.setText(f'已清理{result["label"]} {result["deleted"]:,} {unit}。点击刷新占用查看结果。')

    def compact(self):
        if self.task is not None or self.closed:
            return
        key = self.source.currentData()
        self.invalidate_preview()
        self.status.setText("正在后台压缩数据库文件，可取消…")
        self.run(lambda: self.storage.compact(key, self.cancelled), self.compacted, cancellable=True)

    def export_history(self):
        if self.task is not None or self.closed:
            return
        filename = "widget-iq-history-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".zip"
        path, _ = QFileDialog.getSaveFileName(self, "导出 IQ 与切组历史", filename, "ZIP (*.zip)")
        if not path:
            return
        self.status.setText("正在后台导出 IQ 与切组历史，可取消…")
        self.run(lambda: self.storage.export_iq(path, self.cancelled), self.exported, cancellable=True)

    def exported(self, result):
        counts = result["entries"]
        tests = counts.get("tests.jsonl", {}).get("count", 0)
        switches = counts.get("switches.jsonl", {}).get("count", 0)
        reviews = counts.get("iq_reviews.jsonl", {}).get("count", 0)
        self.status.setText(f'已导出 {tests:,} 轮检测、{reviews:,} 条复核和 {switches:,} 条切组记录'
                            f' · {result["bytes"] / 1048576:.2f} MB\n{result["path"]}')

    def compacted(self, result):
        before = f'{result["before_bytes"] / 1048576:.2f} MB'
        after = result["after_bytes"]
        after_text = f'{after / 1048576:.2f} MB' if after is not None else "暂无法读取"
        if result["released"]:
            outcome = f'实际释放 {result["released_bytes"]:,} 字节'
        elif after is None:
            outcome = "释放量待刷新确认"
        else:
            outcome = "本次未实际释放磁盘空间"
        sources = "、".join(self.storage.sources[key][1] for key in result["sources"])
        self.status.setText(f'压缩完成 · {sources}\n{result["path"]}\n'
                            f'占用（含日志） {before} → {after_text} · {outcome}。'
                            + result["warning"] + " 点击刷新占用查看各表记录。")
