"""Shared presentation helpers for AIHub group evidence and manual probes."""

from datetime import datetime, timezone, timedelta
from pathlib import Path
import time

from PyQt5.QtCore import QSignalBlocker, Qt
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QLayout, QPushButton, QScrollArea,
    QSizePolicy, QVBoxLayout, QWidget,
)


from ui.aihub_model_selector import allowed_probe_models, model_combo_style


PROBE_LABELS = {"fingerprint": "指纹", "map": "地图", "skeleton": "骨架"}
BEIJING = timezone(timedelta(hours=8))


def probe_item_is_current(item, now=None):
    """Whether evidence is passed, valid, and still within its expiry time."""
    if not isinstance(item, dict) or item.get("status") != "passed" or not item.get("valid"):
        return False
    expires = item.get("expires")
    return not isinstance(expires, (int, float)) or expires > (now if now is not None else time.time())


def suggested_probe_items(evidence, now=None):
    evidence = evidence if isinstance(evidence, dict) else {}
    return [name for name in PROBE_LABELS if not probe_item_is_current(evidence.get(name), now)]


def confidence_color(confidence):
    """Map 0.5–1.0 confidence to a red–yellow–green HTML color."""
    try:
        value = max(0.5, min(1.0, float(confidence)))
    except (TypeError, ValueError):
        return "#F59E0B"
    red = (239, 68, 68)
    yellow = (245, 158, 11)
    green = (16, 185, 129)
    if value <= 0.75:
        start, end = red, yellow
        ratio = (value - 0.5) / 0.25
    else:
        start, end = yellow, green
        ratio = (value - 0.75) / 0.25
    channels = tuple(round(first + (last - first) * ratio) for first, last in zip(start, end))
    return "#" + "".join(f"{channel:02X}" for channel in channels)


def group_role(group_id, status, provider_record=None):
    """Choose the supplier underline role from current eligibility and identity."""
    status = status if isinstance(status, dict) else {}
    row = provider_record if isinstance(provider_record, dict) else {}
    key = str(group_id)
    main_id = status.get("main_group_id")
    if row.get("is_main") or (main_id is not None and str(main_id) == key):
        return "main"
    evidence = (status.get("group_evidence") or {}).get(key)
    if not isinstance(evidence, dict):
        evidence = row.get("evidence") or {}
    if not isinstance(evidence, dict):
        evidence = {}
    if evidence.get("expires") and time.time() >= evidence["expires"]:
        return ""
    if evidence.get("eligible"):
        return "standby"
    if evidence.get("temporary"):
        return "temporary"
    return ""


def evidence_marker(item):
    if not isinstance(item, dict):
        return "?", "#F59E0B", "证据未知"
    state = item.get("status")
    if state == "passed" and item.get("valid"):
        confidence = item.get("confidence")
        if isinstance(confidence, (int, float)):
            color = confidence_color(confidence)
            marker = f"✓ {confidence:.0%}"
        else:
            color, marker = "#10B981", "✓"
    elif state == "failed":
        color, marker = "#EF4444", "×"
    else:
        color, marker = "#F59E0B", "?"
    details = [marker]
    if isinstance(item.get("at"), (int, float)):
        details.append(datetime.fromtimestamp(item["at"], BEIJING).strftime("%Y-%m-%d %H:%M:%S 北京时间"))
    if isinstance(item.get("confidence"), (int, float)):
        details.append(f"置信度 {item['confidence']:.0%}")
    if item.get("model"):
        details.append(f"模型 {item['model']}")
    if item.get("expires"):
        details.append(f"有效期至 {datetime.fromtimestamp(item['expires'], BEIJING):%Y-%m-%d %H:%M:%S}")
    if item.get("id") is not None:
        details.append(f"证据 ID {item['id']}")
    return marker, color, " · ".join(details)


class ManualProbeControls(QWidget):
    """Manual probe item and model controls with an evidence-based default."""

    def __init__(self, parent=None):
        super().__init__(parent)
        checked = (Path(__file__).parent / "assets" / "check_mark.svg").as_posix()
        self.setStyleSheet("""
            QCheckBox, QLabel { color: #E3EBF5; font-size: 12px; }
            QCheckBox { background: transparent; spacing: 5px; }
            QCheckBox::indicator {
                width: 12px; height: 12px; border: 1px solid #64748B;
                border-radius: 3px; background: #1D2533;
            }
            QCheckBox::indicator:checked {
                background: #2C67C5; border-color: #60A5FA; image: url("CHECK_MARK");
            }
            QCheckBox::indicator:hover, QCheckBox::indicator:focus { border-color: #BFDBFE; }
            QCheckBox:disabled { color: #8295AB; }
            QCheckBox::indicator:disabled { border-color: #475569; }
            QPushButton {
                color: #E3EBF5; background: #27364B; border: 1px solid #36475B;
                border-radius: 4px; padding: 3px 6px;
            }
            QPushButton:hover:enabled, QPushButton:focus { border-color: #60A5FA; }
            QPushButton:disabled { color: #8295AB; }
        """.replace("CHECK_MARK", checked))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.checkboxes = {}
        for key, label in PROBE_LABELS.items():
            checkbox = QCheckBox(label)
            checkbox.setChecked(key != "fingerprint")
            self.checkboxes[key] = checkbox
            layout.addWidget(checkbox)
        self.force = QCheckBox("强制重测")
        layout.addWidget(self.force)
        layout.addWidget(QLabel("检测模型"))
        self.model = QComboBox()
        self.model.setEditable(False)
        self.model.setStyleSheet(model_combo_style(1.2))
        self.model.setInsertPolicy(QComboBox.NoInsert)
        self.model.setCompleter(None)
        self.model.addItem("默认模型", "")
        self.model.setMinimumContentsLength(14)
        self._models = ()
        self._model_modified = False
        self.model.currentIndexChanged.connect(self._mark_model_modified)
        self.model.editTextChanged.connect(self._mark_model_modified)
        self.model.activated.connect(self._mark_model_modified)
        layout.addWidget(self.model, 1)
        self.apply_suggestion = QPushButton("按证据选择")
        layout.addWidget(self.apply_suggestion)
        self.apply_suggestion.clicked.connect(self.refresh_suggestion)
        self._user_modified = False
        for checkbox in (*self.checkboxes.values(), self.force):
            checkbox.toggled.connect(self._mark_modified)
        self._evidence = {}

    def _mark_modified(self, _checked):
        if not getattr(self, "_updating_suggestion", False):
            self._user_modified = True

    def _mark_model_modified(self, _value):
        self._model_modified = True

    def set_models(self, models, current=""):
        models = tuple(allowed_probe_models(models))
        previous = self._selected_model()
        selected = previous if self._model_modified else (current or "")
        if models == self._models and selected == previous:
            return
        with QSignalBlocker(self.model):
            if models != self._models:
                self.model.clear()
                self.model.addItem("默认模型", "")
                for value in models:
                    self.model.addItem(value.removeprefix("gpt-"), value)
                self._models = models
            index = self.model.findData(selected)
            self.model.setCurrentIndex(index)
            if index < 0:
                self.model.setCurrentIndex(0)

    def set_evidence(self, evidence):
        self._evidence = evidence if isinstance(evidence, dict) else {}
        if not self._user_modified:
            self.refresh_suggestion()

    def refresh_suggestion(self):
        selected = set(suggested_probe_items(self._evidence))
        self._updating_suggestion = True
        try:
            for key, checkbox in self.checkboxes.items():
                checkbox.setChecked(key in selected)
            self.force.setChecked(False)
            self._user_modified = False
        finally:
            self._updating_suggestion = False

    def request_values(self):
        items = list(PROBE_LABELS) if self.force.isChecked() else [
            name for name, checkbox in self.checkboxes.items() if checkbox.isChecked()]
        return items, self._selected_model()

    def _selected_model(self):
        return self.model.currentData() or ""


class ProbeQueueView(QScrollArea):
    """Compact read-only view of the backend-owned manual probe queue."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ManualProbeQueue")
        self.viewport().setObjectName("ManualProbeQueueViewport")
        contents = QWidget()
        contents.setObjectName("ManualProbeQueueContents")
        self.setStyleSheet("""
            QScrollArea#ManualProbeQueue, QWidget#ManualProbeQueueViewport,
            QWidget#ManualProbeQueueContents { background: #1D2533; }
            QLabel { color: #CBD5E1; background: transparent; }
            QScrollBar:vertical { background: #1D2533; width: 8px; margin: 0; }
            QScrollBar::handle:vertical { background: #64748B; min-height: 14px; border-radius: 4px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
        """)
        self.setWidgetResizable(True)
        self.setFrameShape(QScrollArea.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.layout = QVBoxLayout(contents)
        self.layout.setContentsMargins(6, 3, 6, 3)
        self.layout.setSpacing(3)
        self.layout.setSizeConstraint(QLayout.SetMinAndMaxSize)
        self.setWidget(contents)
        self.hide()

    def set_queue(self, queue):
        while self.layout.count():
            child = self.layout.takeAt(0)
            if child.widget():
                child.widget().hide()
                child.widget().deleteLater()
        for row in queue or []:
            if not isinstance(row, dict):
                continue
            items = "、".join(PROBE_LABELS.get(value, str(value)) for value in row.get("items", []))
            eta = row.get("eta")
            eta_text = f" · 预计 {int(eta)} 秒" if isinstance(eta, (int, float)) and eta > 0 else ""
            state = row.get("state")
            reason = row.get("reason") or state or "排队中"
            if state and state != reason and state != "排队中":
                reason = f"{state} · {reason}"
            label = QLabel(f"{row.get('group', '未知分组')} · {items or '未指定题目'} · "
                           f"{row.get('model') or '默认模型'} · {reason}{eta_text}")
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            policy = label.sizePolicy()
            policy.setHorizontalPolicy(QSizePolicy.Ignored)
            label.setSizePolicy(policy)
            label.setToolTip(label.text())
            self.layout.addWidget(label)
        self._fit_rows()
        self.setVisible(self.layout.count() > 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_rows()

    def _fit_rows(self):
        labels = [self.layout.itemAt(i).widget() for i in range(self.layout.count())]
        visible = labels[:3]
        if not visible:
            return
        for label in labels:
            label.ensurePolished()
            # QLabel includes the previous minimum height in heightForWidth().
            label.setMinimumHeight(0)
        margins = self.layout.contentsMargins()
        width = self.maximumViewportSize().width() - margins.left() - margins.right()
        spacing = self.layout.spacing() * (len(visible) - 1)
        # Keep even an unusually long queue entry from crowding out the rest of the dialog.
        max_text_height = 6 * max(label.fontMetrics().lineSpacing() for label in visible)
        text_height = sum(label.heightForWidth(max(1, width)) for label in visible)
        if len(labels) > len(visible) or text_height > max_text_height:
            width -= self.verticalScrollBar().sizeHint().width()
        for label in labels:
            label.setFixedHeight(label.heightForWidth(max(1, width)))
        text_height = min(max_text_height, sum(label.height() for label in visible))
        self.setFixedHeight(text_height + spacing + margins.top() + margins.bottom() + 2 * self.frameWidth())
