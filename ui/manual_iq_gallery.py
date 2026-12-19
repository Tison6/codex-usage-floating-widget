"""Compact provider gallery of automatic and manual IQ rounds."""

from datetime import datetime, timedelta, timezone
from html import escape
import json
import re
import sqlite3

from PyQt5.QtCore import QByteArray, QSize, Qt, pyqtSlot
from PyQt5.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QMessageBox, QSizePolicy,
    QTextBrowser, QToolButton, QVBoxLayout, QWidget,
)

from core.aihub_automation import AutomationError, options, scope_for
from core.aihub_quality import TASK_NAMES
from ui.iq_image_viewer import DrawingViewer, _bounded_size
from ui.aihub_automation import BackgroundTask, RESULT_LABELS, manual_detection_issue
from ui.iq_scores import (RESULT_COLOR_ROLE, ResultComboBox, ResultDelegate, comparison_text,
                          presentation_status, routing_html, score_html, score_text, stored_drawing, threshold_text)
from core.iq_history_review import preview_record
from ui.iq_scores import fingerprint_html
from ui.aihub_probe_controls import ManualProbeControls, ProbeQueueView


BEIJING = timezone(timedelta(hours=8))
GROUP_HISTORY = """
    t.group_id=? AND t.finished>=t.started AND t.status NOT IN ('cleared','running')
    AND (t.scope=? OR t.scope IN (SELECT scope FROM account_scopes WHERE account=
        (SELECT account FROM account_scopes WHERE scope=?)))
"""


def _history_time(timestamp):
    return datetime.fromtimestamp(timestamp, BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _source_caption(timestamp, fallback):
    source = "历史补显 · 来源" if fallback else "本轮 · 来源"
    return f"{source} · {_history_time(timestamp)}（北京时间）"


def _time_since_start(record, timestamp, label):
    if record["started"] <= timestamp <= record["finished"]:
        return f"\n开轮至{label} {timestamp - record['started']:.1f} 秒"
    return ""


def _drawing_time_detail(record, result):
    details = []
    output_times = []
    for key, label in (("correction_stream_progress", "纠错"),
                       ("retry_stream_progress", "重试"), ("stream_progress", "原请求")):
        progress = result.get(key)
        if not isinstance(progress, dict):
            continue
        first_text_ms = progress.get("first_text_ms")
        if type(first_text_ms) in (int, float) and first_text_ms >= 0:
            details.append(f"{label}首字延迟 {first_text_ms / 1000:.1f} 秒")
        stamp = progress.get("last_output_at")
        try:
            at = datetime.fromisoformat(stamp)
        except (ValueError, TypeError):
            continue
        if at.tzinfo is not None:
            output_times.append(at)
    if output_times:
        last_output = max(output_times, key=lambda value: value.timestamp())
        details.append(f"末次输出 {_history_time(last_output.timestamp())}（北京时间）")
        elapsed = _time_since_start(record, last_output.timestamp(), "该图末次输出").strip()
        if elapsed:
            details.append(elapsed)
    return "\n" + " · ".join(details) if details else ""


def _latest_sources(store, scope, record, missing_drawings):
    """Read only the missing items for the latest selectable round."""
    group = (record["group_id"], scope, scope)
    drawings = {}
    fingerprint = None
    with store.connect() as connection:
        for name in missing_drawings:
            path = f'$."{name}"'
            candidates = connection.execute(f"""
                SELECT t.scope, t.id FROM tests t WHERE {GROUP_HISTORY}
                AND (t.finished, t.id) < (?, ?) AND t.payload_archived_at IS NULL
                AND CASE WHEN json_valid(t.answer) THEN
                    json_type(t.answer, ?) IN ('text','object') OR json_type(t.answer, ?) IN ('text','object')
                    END
                ORDER BY t.finished DESC, t.id DESC
                """, (*group, record["finished"], record["id"], path + ".svg", path + ".raw_output"))
            for candidate in candidates:
                try:
                    source = store.record(candidate["scope"], candidate["id"])
                    if source is None:
                        continue
                    result = json.loads(source.get("answer") or "{}").get(name)
                except (ValueError, TypeError):
                    continue
                drawing, _ = stored_drawing(result)
                if drawing:
                    drawings[name] = source, result, drawing
                    break
        if not record.get("fingerprint"):
            row = connection.execute(f"""
                WITH evidence AS (
                    SELECT t.id, t.model, t.started, t.finished,
                           CASE WHEN json_valid(coalesce(t.answer, s.payload)) THEN
                               coalesce(t.answer, s.payload) END AS payload
                    FROM tests t LEFT JOIN iq_result_summaries s ON s.test_id=t.id
                    WHERE {GROUP_HISTORY}
                    AND (t.finished, t.id) < (?, ?)
                ) SELECT id, model, started, finished, json_extract(payload, '$._fingerprint') AS sample
                FROM evidence WHERE json_type(payload, '$._fingerprint')='object'
                AND json_extract(payload, '$._fingerprint.status') IS NOT NULL
                ORDER BY coalesce(json_extract(payload, '$._fingerprint.sampled_at'), finished) DESC, finished DESC, id DESC LIMIT 1
                """, (*group, record["finished"], record["id"])).fetchone()
            if row:
                fingerprint = {**dict(row), "fingerprint": json.loads(row["sample"])}
    return drawings, fingerprint


class IQDrawingButton(QToolButton):
    def __init__(self, name, parent=None):
        super().__init__(parent)
        self.name = name
        self.drawing = ""
        self._preview_metrics = None
        self.context = ""
        self.renderer = QSvgRenderer(self)
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.setStyleSheet("""
            QToolButton {
                color: #94A3B8; background: #171C25;
                border: 1px solid #303B48; border-radius: 4px;
                font-size: 10px; padding: 23px 2px 2px;
            }
            QToolButton:hover:enabled { border-color: #38BDF8; }
        """)
        self.score_label = QLabel(self)
        self.score_label.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.score_label.setAlignment(Qt.AlignCenter)
        self.score_label.setTextFormat(Qt.RichText)
        self.score_label.setStyleSheet(
            "color: #94A3B8; background: #171C25; border: none; font-size: 10px;"
        )
        self.clicked.connect(self.open_original)
        self.set_result("", "", "暂无检测记录")

    def sizeHint(self):
        return QSize(240, self.minimumHeight())

    def minimumSizeHint(self):
        return QSize(70, self.minimumHeight())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.score_label.setGeometry(3, 3, max(1, self.width() - 6), 19)
        self._render_preview()

    def set_result(self, svg, context, message="", score=None, reason="", caption=""):
        self.drawing = svg
        self._preview_metrics = None
        self.context = context
        self.setIcon(QIcon())
        self.setEnabled(bool(svg))
        self.setText(caption if svg else f"{self.name} · {message}")
        self.score_label.setText(
            f"<b style='color:#67D6FF'>{self.name}</b> · "
            f"<span style='font-size:14px'>{score_html(score)}</span>")
        self.score_label.setVisible(bool(svg) or score is not None)
        tooltip = f"{context}\n{self.name} · {score_text(score)}\n{reason}"
        self.setToolTip(tooltip + "\n点击查看原图 · 滚轮放大缩小" if svg else tooltip + "\n" + message)
        self.setCursor(Qt.PointingHandCursor if svg else Qt.ArrowCursor)
        if not svg:
            return
        if not self.renderer.load(QByteArray(svg.encode("utf-8"))) or self.renderer.defaultSize().isEmpty():
            self.set_result("", context, "图片无法预览")
            return
        self._render_preview()

    def _render_preview(self):
        if not self.drawing or not self.renderer.isValid():
            return
        native = self.renderer.defaultSize()
        ratio = self.devicePixelRatioF()
        caption_height = self.fontMetrics().lineSpacing() * len(self.text().splitlines()) + 4 if self.text() else 0
        extent = QSize(max(1, self.width() - 8), max(1, self.height() - 30 - caption_height))
        self.setIconSize(extent)
        metrics = (extent, ratio)
        if metrics == self._preview_metrics:
            return
        self._preview_metrics = metrics
        scale = min(extent.width() / native.width(), extent.height() / native.height()) * ratio
        size = _bounded_size(native, scale)
        image = QImage(size, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        try:
            painter.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing)
            self.renderer.render(painter)
        finally:
            painter.end()
        image.setDevicePixelRatio(ratio)
        self.setIcon(QIcon(QPixmap.fromImage(image)))

    def open_original(self):
        if not self.drawing:
            return
        try:
            viewer = DrawingViewer(self.drawing, self.window())
        except ValueError as error:
            self.setToolTip(str(error))
            return
        viewer.setWindowTitle(f"{self.name} · {self.context}")
        viewer.show()
        viewer.raise_()
        viewer.activateWindow()


class ManualIQGallery(QWidget):
    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.setStyleSheet("""
            QComboBox {
                color: #CBD5E1; background: #202631; border: 1px solid #303B48;
                border-radius: 4px; padding: 3px 6px; font-size: 10px;
            }
            QComboBox QAbstractItemView {
                color: #CBD5E1; background: #202631; selection-background-color: #334155;
            }
            QToolButton {
                color: #CBD5E1; background: #24354A; border: 1px solid #36475B;
                border-radius: 4px; padding: 3px 6px; font-size: 10px;
            }
            QToolButton:hover:enabled { background: #314B67; }
            QToolButton:checked { color: #FBBF24; border-color: #A88020; }
            QToolButton:disabled { color: #8295AB; }
        """)
        self.controller = controller
        self.scope = ""
        self.group_id = None
        self.code = ""
        self.excluded = False
        self._selected_record = None
        self._record_versions = {}
        self._record_task = None
        self._latest_id = None
        self._history_revision = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        header = QHBoxLayout()
        title = QLabel("IQ 检测结果")
        title.setStyleSheet("color: #CBD5E1; font-size: 10px; font-weight: 600;")
        header.addWidget(title)
        self.source_combo = QComboBox()
        self.source_combo.addItem("全部来源", None)
        self.source_combo.addItem("自动", False)
        self.source_combo.addItem("手动", True)
        self.source_combo.currentIndexChanged.connect(self.refresh)
        header.addWidget(self.source_combo)
        self.history_combo = ResultComboBox()
        self.history_combo.setItemDelegate(ResultDelegate(self.history_combo))
        self.history_combo.setMinimumWidth(0)
        self.history_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.history_combo.setStyleSheet("""
            QComboBox {
                color: #CBD5E1; background: #202631; border: 1px solid #303B48;
                border-radius: 4px; padding: 2px 6px; font-size: 10px;
            }
            QComboBox QAbstractItemView {
                color: #CBD5E1; background: #202631; selection-background-color: #334155;
            }
        """)
        self.history_combo.setToolTip("检测时间 · 模型 · 来源 · 结果\n最近 100 次自动和手动检测")
        self.history_combo.currentIndexChanged.connect(self._show_record)
        header.addWidget(self.history_combo, 1)
        self.fingerprint_label = QLabel()
        self.fingerprint_label.setTextFormat(Qt.RichText)
        self.fingerprint_label.setWordWrap(True)
        self.fingerprint_label.hide()
        self.new_results = QToolButton()
        self.new_results.setText("有新结果")
        self.new_results.setVisible(False)
        self.new_results.clicked.connect(lambda: self.history_combo.setCurrentIndex(0))
        header.addWidget(self.new_results)
        self.pin_button = QToolButton()
        self.pin_button.setText("保留此轮")
        self.pin_button.setCheckable(True)
        self.pin_button.setToolTip("保留此轮图片和原始回答，清理旧图片时跳过")
        self.pin_button.clicked.connect(self._pin_record)
        header.addWidget(self.pin_button)
        self.detect_button = QToolButton()
        self.detect_button.setText("立即检测")
        self.detect_button.setStyleSheet("""
            QToolButton { background: #24354A; color: #D9F1FF; padding: 3px 6px; border-radius: 4px; font-size: 10px; }
            QToolButton:hover:enabled { background: #314B67; }
            QToolButton:disabled { color: #8295AB; }
            QToolButton[running="true"]:disabled { color: #67D6FF; background: #18354A; }
        """)
        self.detect_button.clicked.connect(self.detect)
        header.addWidget(self.detect_button)
        self.routing_summary = QToolButton()
        self.routing_summary.setText("巡检记录")
        self.routing_summary.clicked.connect(self._open_routing_summary)
        self.routing_summary.hide()
        header.insertWidget(header.count() - 2, self.routing_summary)
        self.detect_feedback = QLabel()
        self.detect_feedback.setStyleSheet("color: #94A3B8;")
        self.detect_feedback.setTextFormat(Qt.PlainText)
        self.detect_feedback.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.detect_feedback.setMaximumWidth(180)
        self.detect_feedback.hide()
        header.insertWidget(3, self.detect_feedback, 1)
        layout.addLayout(header)
        layout.addWidget(self.fingerprint_label)
        self.probe_controls = ManualProbeControls(self)
        layout.addWidget(self.probe_controls)
        self.probe_queue = ProbeQueueView(self)
        layout.addWidget(self.probe_queue)
        drawings = QHBoxLayout()
        drawings.setSpacing(4)
        self.buttons = [IQDrawingButton(name, self) for name in TASK_NAMES]
        for button in self.buttons:
            drawings.addWidget(button, 1)
        layout.addLayout(drawings, 1)

        if controller is not None:
            controller.manual_tests_updated.connect(self.refresh)
            controller.configuration_changed.connect(self.refresh)
            controller.updated.connect(self._update_button)
            finished = getattr(controller, "manual_detection_finished", None)
            if finished is not None:
                finished.connect(self._finish_detection)
        self.refresh()

    def refresh_previews(self):
        for button in self.buttons:
            button._render_preview()

    def detect(self):
        self._update_button()
        if self.detect_button.isEnabled():
            self.detect_feedback.hide()
            probe_items, probe_model = self.probe_controls.request_values()
            if not self.controller.tick(manual=True, manual_group_id=self.group_id,
                                        probe_items=probe_items, probe_model=probe_model):
                self._finish_detection(self.group_id, "当前有其他任务，请稍后重试")

    def _finish_detection(self, group_id, message):
        if str(group_id) == str(self.group_id) and message:
            self.detect_feedback.setText(" ".join(message.splitlines()))
            self.detect_feedback.setToolTip(escape(message).replace("\n", "<br>"))
            self.detect_feedback.show()

    def _open_routing_summary(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("巡检记录")
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        layout = QVBoxLayout(dialog)
        details = QTextBrowser()
        details.setStyleSheet("background: #171C25; color: #CBD5E1; border: 1px solid #303B48;")
        details.setHtml(self.routing_summary.toolTip())
        layout.addWidget(details)
        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        available = self.window().width()
        dialog.resize(min(680, available), 260)
        dialog.open()

    def _update_button(self, status=None):
        reason = ""
        title = "立即检测"
        status = status or getattr(self.controller, "status", {})
        self.probe_queue.set_queue(status.get("probe_queue", []))
        if self.group_id is not None:
            evidence = (status.get("group_evidence") or {}).get(str(self.group_id))
            if evidence is None:
                provider_tests = getattr(self.controller, "provider_tests", {})
                row = provider_tests.get(str(self.group_id), {}) if isinstance(provider_tests, dict) else {}
                evidence = row.get("evidence", {}) if isinstance(row, dict) else {}
            self.probe_controls.set_evidence(evidence)
        cached = getattr(getattr(self.controller, "client", None), "cached_data", {}) or {}
        settings = options(self.controller.config) if self.controller is not None else {}
        model = settings.get("model", "")
        if (self.group_id is not None and str(self.group_id) == str(status.get("main_group_id"))
                and (status.get("probe_band") == "high" or status.get("high_monitor"))):
            model = settings.get("high_probe_model") or settings.get("fingerprint_model") or model
        self.probe_controls.set_models(cached.get("available_reference_models", []), model)
        manual_target = getattr(self.controller, "manual_group_id", None)
        queue_position = getattr(self.controller, "manual_position", None)
        position = queue_position(self.group_id) if queue_position else None
        target = manual_target if manual_target is not None else status.get("testing_group_id")
        running_here = (getattr(self.controller, "task", None) is not None
                        and self.group_id is not None and str(target) == str(self.group_id))
        client = getattr(self.controller, "client", None)
        excluded = self.excluded
        if client is not None:
            excluded = self.code in client.get_excluded_providers()
        if self.controller is None or self.group_id is None:
            reason = "请先选择供应商"
        elif excluded:
            reason = "此供应商已剔除"
        elif getattr(self.controller, "_stopped", False):
            reason = "程序正在退出"
        elif position:
            title = f"排队第 {position} 位"
            reason = "已加入手动优先队列"
        elif (getattr(self.controller, "task", None) or getattr(self.controller, "management_task", None)
              or getattr(self.controller, "review_task", None)):
            if running_here and (manual_target is not None or not queue_position):
                reason = status.get("message") or "正在检测，请稍候"
                progress = re.search(rf"已返回 (\d+/{len(TASK_NAMES)}) 题", reason)
                title = "正在看图复核…" if reason.startswith("正在复核") else (
                    f"检测中 · {progress[1]} 题" if progress else "检测中…")
            elif queue_position:
                title = "排队检测"
                reason = manual_detection_issue(self.controller.config)
            else:
                reason = "其他检测或切组任务正在进行"
        else:
            reason = manual_detection_issue(self.controller.config)
        self.detect_button.setEnabled(not reason)
        self.detect_button.setText(title)
        if self.detect_button.property("running") != running_here:
            self.detect_button.setProperty("running", running_here)
            self.detect_button.style().unpolish(self.detect_button)
            self.detect_button.style().polish(self.detect_button)
        self.detect_button.setToolTip(reason or "先采集 3 条指纹样本，再检测地图和骨架并复核，会产生 API 费用")

    def set_provider(self, provider):
        self.excluded = bool(provider.get("is_excluded"))
        self._update_button()
        group_id = provider.get("group_id")
        code = provider.get("code", "")
        if (group_id, code) != (self.group_id, self.code):
            self.group_id, self.code = group_id, code
            self._selected_record = None
            self.detect_feedback.hide()
            self.new_results.hide()
            self.refresh()
        self._update_button()

    def _clear(self, message):
        self.fingerprint_label.hide()
        self.fingerprint_label.clear()
        self.fingerprint_label.setToolTip("")
        self.routing_summary.setToolTip("")
        self.routing_summary.hide()
        self._selected_record = None
        self.pin_button.setEnabled(False)
        self._update_pin_button(False)
        for button in self.buttons:
            button.set_result("", "", message)

    def refresh(self):
        self._history_revision += 1
        previous_latest = self.history_combo.itemData(0)
        selected_id = self.history_combo.currentData()
        follow_latest = self.history_combo.currentIndex() <= 0
        self.history_combo.blockSignals(True)
        self.history_combo.clear()
        rows = []
        settings = options(self.controller.config if self.controller else {})
        threshold, map_threshold = settings["score_threshold"], settings["map_score_threshold"]
        message = "此供应商暂无检测记录"
        try:
            if self.controller is not None:
                config = self.controller.config
                scope = scope_for(options(config), config.get("aihub_email", ""))
                if scope != self.scope:
                    self.scope = scope
                    self._selected_record = None
                    follow_latest = True
                if self.group_id is not None:
                    rows = self.controller.store.provider_history(scope, self.group_id)
        except sqlite3.Error:
            message = "检测历史读取失败"
        self._latest_id = rows[0]["id"] if rows else None
        source_filter = self.source_combo.currentData()
        if source_filter is not None:
            rows = [row for row in rows if bool(row.get("manual")) == source_filter]
        self._record_versions = {row["id"]: (row["scope"], row["finished"], row["status"],
                                            row.get("pinned"), row.get("payload_archived_at"),
                                            row.get("review_version"), row.get("reviewed_at"),
                                            row.get("routing_updated"), threshold, map_threshold) for row in rows}
        for row in rows:
            timestamp = _history_time(row["started"])
            model = row["model"].removeprefix("gpt-")
            result, color = RESULT_LABELS.get(presentation_status(row, threshold, map_threshold), RESULT_LABELS["unknown"])
            source = "手动" if row.get("manual") else "自动"
            if row.get("payload_archived_at"):
                result += " · 已归档原结论"
            self.history_combo.addItem(f"{timestamp} · {model} · {source} · {result}", row["id"])
            if row.get("pinned"):
                self.history_combo.setItemText(self.history_combo.count() - 1,
                                              self.history_combo.itemText(self.history_combo.count() - 1) + " · 已保留")
            self.history_combo.setItemData(self.history_combo.count() - 1, color, RESULT_COLOR_ROLE)
            self.history_combo.setItemData(self.history_combo.count() - 1, QColor(color), Qt.ForegroundRole)
            assessed = preview_record(row, threshold, map_threshold)
            self.history_combo.setItemData(self.history_combo.count() - 1,
                                          comparison_text(row, threshold, map_threshold) + "\n" + assessed["threshold_detail"], Qt.ToolTipRole)
        self.history_combo.setToolTip(f"{threshold_text(threshold, map_threshold)}（含边界）\n"
                                     "检测时间 · 模型 · 来源 · 当前门槛对照\n已归档记录显示历史结论，分数保留")
        if not rows:
            self.history_combo.addItem(message)
        index = 0 if follow_latest else max(0, self.history_combo.findData(selected_id))
        self.history_combo.setCurrentIndex(index)
        self.history_combo.setEnabled(bool(rows))
        self.history_combo.blockSignals(False)
        self.new_results.setVisible(bool(rows and index > 0 and (
            not self.new_results.isHidden() or previous_latest != rows[0]["id"])))
        self._update_button()
        if rows:
            self._show_record()
        else:
            self._clear("暂无检测记录")

    def _selection_version(self, test_id):
        revision = self._history_revision if test_id == self._latest_id else None
        return self.scope, self.group_id, test_id, self._record_versions.get(test_id), revision

    def _show_record(self, index=0):
        if self.history_combo.currentIndex() == 0:
            self.new_results.hide()
        test_id = self.history_combo.currentData()
        version = self._selection_version(test_id)
        if version == self._selected_record:
            return
        self._clear("暂无图片")
        if self.controller is None or test_id is None:
            return
        record_version = self._record_versions.get(test_id)
        if not record_version or self._record_task is not None:
            return
        record_scope = record_version[0]
        store = self.controller.store
        scope, group_id = self.scope, self.group_id
        latest = test_id == self._latest_id
        task_names = tuple(button.name for button in self.buttons)

        def read_record():
            record = store.record(record_scope, test_id)
            if not record or str(record["group_id"]) != str(group_id):
                return None
            results = json.loads(record.get("answer") or "{}")
            if not isinstance(results, dict):
                raise ValueError("Invalid IQ answer")
            drawings, fingerprint = {}, None
            if latest:
                recorded = record.get("score_evidence") if record.get("payload_archived_at") else results
                missing = [name for name in task_names if not (recorded or {}).get(name)]
                if missing or not record.get("fingerprint"):
                    drawings, fingerprint = _latest_sources(store, scope, record, missing)
            record["_gallery_results"] = results
            record["_gallery_fingerprint"] = fingerprint
            return record, drawings

        self._clear("正在读取图片…")
        self._record_task = BackgroundTask(read_record, self)
        self._record_task.record_version = version
        self._record_task.completed.connect(self._record_finished)
        self._record_task.start()

    @pyqtSlot(object, str)
    def _record_finished(self, details, error):
        task = self.sender()
        if task is not self._record_task:
            return
        version = task.record_version
        record, drawings = details if details else (None, {})
        self._record_loaded(version, record, error)
        if drawings and self._selected_record == version:
            # The timeline clears untested cards in its _record_loaded override.
            settings = options(self.controller.config)
            for button in self.buttons:
                if button.name in drawings:
                    source, result, svg = drawings[button.name]
                    self._show_drawing(button, source, result, svg, settings["score_threshold"],
                                       settings["map_score_threshold"], fallback=True)

    def _record_loaded(self, version, record, error):
        self._record_task.deleteLater()
        self._record_task = None
        scope = scope_for(options(self.controller.config), self.controller.config.get("aihub_email", ""))
        if scope != self.scope:
            self.refresh()
            return
        test_id = self.history_combo.currentData()
        if version != self._selection_version(test_id):
            self._show_record()
            return
        if error or not record:
            self._clear("记录无法读取")
            return
        results = record["_gallery_results"]
        earlier_fingerprint = record["_gallery_fingerprint"]
        self._selected_record = version
        names = getattr(self.controller, "status", {}).get("group_names") or {}
        fingerprint_source = earlier_fingerprint or record
        fingerprint = fingerprint_source.get("fingerprint")
        if fingerprint:
            sampled_at = fingerprint.get("sampled_at")
            sampled = isinstance(sampled_at, (int, float)) and sampled_at > 0
            stamp = sampled_at if sampled else fingerprint_source["finished"]
            fallback = earlier_fingerprint is not None or stamp < record["started"]
            caption = _source_caption(stamp, fallback)
            self.fingerprint_label.setText(f"{fingerprint_html(fingerprint_source)} · {caption}")
            requested = fingerprint.get("requested_model") or fingerprint_source["model"]
            time_basis = "采样完成时间" if sampled else "来源轮次完成时间（采样时间未记录）"
            timing = _time_since_start(fingerprint_source, stamp, "采样完成") if sampled else ""
            self.fingerprint_label.setToolTip(
                f"{caption} · {time_basis}{timing}\n"
                f"指纹请求 {requested} · 括号内为 Dubias 参考库内置信度")
            self.fingerprint_label.show()
        fingerprint_caption = f'<span style="color:#94a3b8">{escape(caption)}</span><br>' if fingerprint else ""
        self.routing_summary.setToolTip(
            fingerprint_html(fingerprint_source) + "<br>" + fingerprint_caption + routing_html(record, names))
        self.routing_summary.show()
        self.pin_button.setEnabled(not record.get("payload_archived_at"))
        self._update_pin_button(bool(record.get("pinned")))
        settings = options(self.controller.config)
        threshold, map_threshold = settings["score_threshold"], settings["map_score_threshold"]
        for button in self.buttons:
            if record.get("payload_archived_at"):
                result = (record.get("score_evidence") or {}).get(button.name) or {}
                button.set_result("", self._drawing_context(record, threshold, map_threshold),
                                  "图片已清理 · 历史结论可查", score=result.get("score"),
                                  reason=result.get("reason", ""))
                continue
            result = results.get(button.name, {})
            svg, message = stored_drawing(result)
            if not svg:
                button.set_result("", self._drawing_context(record, threshold, map_threshold), message)
                continue
            self._show_drawing(button, record, result, svg, threshold, map_threshold)

    def _show_drawing(self, button, source, result, svg, threshold, map_threshold, fallback=False):
        context = self._drawing_context(source, threshold, map_threshold)
        caption = _source_caption(source["started"], fallback)
        reason = result.get("reason", "")
        if result.get("original_reason"):
            reason += "\n原复核 · " + str(result["original_reason"]) + " · " + score_text(result.get("original_score"))
        assessed = preview_record(source, threshold, map_threshold)["threshold_tasks"].get(button.name)
        if assessed:
            reason += "\n" + assessed["reason"]
        duration = "单图总耗时未记录"
        timing = _drawing_time_detail(source, result)
        button.set_result(svg, context, score=result.get("score"), caption=f"{caption}\n{duration}",
                          reason=f"{caption} · 来源轮次开始时间\n{duration}{timing}\n{reason}")

    def _drawing_context(self, record, threshold, map_threshold):
        context = f"{self.code} · {_history_time(record['started'])} · {comparison_text(record, threshold, map_threshold)}"
        if record.get("reviewed_at"):
            context += " · 重评 " + _history_time(record["reviewed_at"])
        return context

    def _pin_record(self, pinned):
        test_id = self.history_combo.currentData()
        record_version = self._record_versions.get(test_id)
        if self.controller is None or record_version is None:
            return
        try:
            self.controller.store.pin_record(record_version[0], test_id, pinned)
        except (sqlite3.Error, AutomationError):
            self._update_pin_button(not pinned)
            self.pin_button.setToolTip("保存失败，请刷新后重试")
            self._finish_detection(self.group_id, "保留状态保存失败，请重试")
            return
        self.detect_feedback.hide()
        self._update_pin_button(pinned)
        self.refresh()

    def _update_pin_button(self, pinned):
        self.pin_button.setChecked(pinned)
        self.pin_button.setText("已保留 · 取消" if pinned else "保留此轮")
        self.pin_button.setToolTip("点击取消保留" if pinned else "保留本轮图片和原始回答，清理旧图片时跳过")
