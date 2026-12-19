"""Dialog for the high frequency probe model and per-frequency timings."""

from PyQt5.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel,
    QPushButton, QVBoxLayout, QWidget,
)

from ui.aihub_model_selector import allowed_probe_models, is_allowed_probe_model


TIMING_CHOICES = {
    "image_minutes": (10, 30, 60),
    "standby_fp_minutes": (10, 20, 40),
    "standby_image_minutes": (20, 40, 90),
    "fp_ttl": (15, 30, 60),
    "recent_ttl": (30, 60, 120),
    "image_ttl": (60, 120, 240),
}

TIMING_LABELS = {
    "image_minutes": "主组大题间隔（分钟）",
    "standby_fp_minutes": "备用组指纹间隔（分钟）",
    "standby_image_minutes": "备用组大题间隔（分钟）",
    "fp_ttl": "指纹有效期（分钟）",
    "recent_ttl": "近期结果有效期（分钟）",
    "image_ttl": "大题结果有效期（分钟）",
}

GROUP_PREFIXES = {"high": "高频", "normal": "普通", "low": "低频"}
PREFIX_DEFAULT_INDEX = {"high": 0, "normal": 1, "low": 2}
FOLLOW_FINGERPRINT_MODEL = "跟随指纹模型"


class ProbeSettingsDialog(QDialog):
    """Edit frequency-specific probe timings without saving the app config."""

    def __init__(self, settings, fingerprint_models=(), parent=None):
        super().__init__(parent)
        self.setWindowTitle("检测间隔与有效期")
        self.resize(900, 390)
        self.settings = {"high_probe_model": "", **settings}
        self.fields = {}
        layout = QVBoxLayout(self)
        model_form = QFormLayout()
        self.image_model = QComboBox()
        self.image_model.setEditable(False)
        self.image_model.setInsertPolicy(QComboBox.NoInsert)
        self.image_model.addItem(FOLLOW_FINGERPRINT_MODEL, "")
        for model in allowed_probe_models(fingerprint_models):
            self.image_model.addItem(model.removeprefix("gpt-"), model)
        configured_model = str(settings.get("high_probe_model", "") or "").strip()
        configured_index = self.image_model.findData(configured_model)
        self.image_model.setCurrentIndex(configured_index if configured_index >= 0 else 0)
        self.image_model.setToolTip("选择“跟随指纹模型”或允许的检测模型。")
        model_form.addRow("高频主组图片模型", self.image_model)
        layout.addLayout(model_form)

        self.frequency_grid = QGridLayout()
        for column, prefix in enumerate(("low", "normal", "high")):
            group_label = GROUP_PREFIXES[prefix]
            group = QWidget(self)
            group_layout = QVBoxLayout(group)
            group_layout.setContentsMargins(0, 0, 0, 0)
            heading = QLabel(f"<b>{group_label}</b>")
            group_layout.addWidget(heading)
            form = QFormLayout()
            for suffix, choices in TIMING_CHOICES.items():
                field = QComboBox()
                field.addItems([str(choice) for choice in choices])
                key = f"{prefix}_{suffix}"
                try:
                    default = choices[PREFIX_DEFAULT_INDEX[prefix]]
                    value = int(settings.get(key, default))
                except (ValueError, TypeError, OverflowError):
                    value = choices[PREFIX_DEFAULT_INDEX[prefix]]
                default = choices[PREFIX_DEFAULT_INDEX[prefix]]
                field.setCurrentText(str(value) if value in choices else str(default))
                self.fields[key] = field
                form.addRow(TIMING_LABELS[suffix], field)
            interval = QComboBox()
            interval.addItems(["5", "30"])
            key = f"{prefix}_monitor_seconds"
            defaults = {"high": 5, "normal": 5, "low": 30}
            try:
                value = int(settings.get(key, defaults[prefix]))
            except (ValueError, TypeError, OverflowError):
                value = defaults[prefix]
            interval.setCurrentText(str(value) if value in (5, 30) else str(defaults[prefix]))
            self.fields[key] = interval
            form.addRow("自动监测周期（秒）", interval)
            group_layout.addLayout(form)
            self.frequency_grid.addWidget(group, 0, column)

        layout.addLayout(self.frequency_grid)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        save = QPushButton("应用")
        save.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        layout.addLayout(buttons)

    def values(self):
        settings = dict(self.settings)
        model = self.image_model.currentData() or ""
        settings["high_probe_model"] = model if is_allowed_probe_model(model) else ""
        settings.update({key: int(field.currentText()) for key, field in self.fields.items()})
        return settings
