"""Model-scoped public metrics selection shared by AIHub settings panels."""

from pathlib import Path

from PyQt5.QtCore import QSignalBlocker
from PyQt5.QtWidgets import QComboBox

from core.aihub_automation import options


def is_allowed_probe_model(model):
    model = str(model or "").strip().lower().rsplit("/", 1)[-1]
    return model == "gpt-6.2-sol" or model.startswith("gpt-6.3-")


def allowed_probe_models(models):
    return sorted({model for model in (models or ())
                   if isinstance(model, str) and model and is_allowed_probe_model(model)})


def model_combo_style(scale=1):
    arrow = (Path(__file__).parent / "assets" / "chevron_down.svg").as_posix()
    return f"""
        QComboBox {{
            color: #E2E8F0; background: #1D2533; border: 1px solid #3B4A5D;
            border-radius: 4px; padding: 1px 20px 1px 5px;
            font-size: {max(9, round(10 * scale))}px;
            combobox-popup: 0;
        }}
        QComboBox:hover {{ border-color: #697D96; }}
        QComboBox:focus, QComboBox:on {{ border-color: #38BDF8; }}
        QComboBox:disabled {{ color: #94A3B8; background: #171C25; }}
        QComboBox::drop-down {{ width: 18px; border: none; }}
        QComboBox::down-arrow {{ image: url("{arrow}"); width: 9px; height: 6px; }}
        QComboBox QLineEdit {{
            color: #E2E8F0; background: transparent; border: none; padding: 0;
            selection-color: #F8FAFC; selection-background-color: #245376;
        }}
        QComboBox QAbstractItemView {{
            color: #E2E8F0; background: #1D2533; border: 1px solid #3B4A5D;
            selection-color: #F8FAFC; selection-background-color: #245376;
        }}
    """



class ReferenceModelCombo(QComboBox):
    def __init__(self, config, parent=None, *, leaderboard=False):
        super().__init__(parent)
        self.setEditable(False)
        if leaderboard:
            self.set_leaderboard_scale(1)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setMinimumContentsLength(14 if leaderboard else 16)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.addItem("全模型" if leaderboard else "聚合（不筛选模型）", "")
        self.set_model(options(config if config is not None else {})["reference_model"])
        self.load_models()
        owner = self.parent()
        while owner is not None:
            if hasattr(owner, "aihub_snapshot_updated"):
                owner.aihub_snapshot_updated.connect(self.load_models)
                break
            owner = owner.parent()
        self.currentTextChanged.connect(self.update_tooltip)
        self.update_tooltip()

    def set_leaderboard_scale(self, scale):
        self.setStyleSheet(model_combo_style(scale))

    def selected_model(self):
        if not self.isEditable():
            return self.currentData() or ""
        text = self.currentText().strip()
        if not text or text == self.itemText(0):
            return ""
        index = self.findText(text)
        return self.itemData(index) if index >= 0 else text

    def set_model(self, model):
        model = (model or "").strip()
        if model and not is_allowed_probe_model(model):
            model = ""
        index = self.findData(model)
        if index < 0:
            self.addItem(model.removeprefix("gpt-"), model)
            index = self.count() - 1
        self.setCurrentIndex(index)
        self.update_tooltip()

    def load_models(self, snapshot=None):
        models = list((snapshot or {}).get("available_reference_models", []))
        owner = self.parent()
        while owner is not None:
            controller = getattr(owner, "controller", None) or getattr(owner, "aihub_automation", None)
            for client in (getattr(owner, "aihub_client", None), getattr(controller, "client", None)):
                cached = getattr(client, "cached_data", None)
                if isinstance(cached, dict):
                    models.extend(cached.get("available_reference_models", []))
            owner = owner.parent()
        selected_model = self.currentData() or ""
        with QSignalBlocker(self):
            for model in allowed_probe_models(models):
                if self.findData(model) < 0:
                    self.addItem(model.removeprefix("gpt-"), model)
            index = self.findData(selected_model)
            self.setCurrentIndex(index if index >= 0 else 0)

    def update_tooltip(self):
        reference = self.selected_model().removeprefix("gpt-") or "聚合（不筛选模型）"
        action = "选择后立即保存。" if not self.isEditable() else "可选择或填写完整模型名称。"
        self.setToolTip(
            f"当前参考模型 {reference}。{action}\n"
            "默认 gpt-6.3-astra。「全模型」按站点汇总口径展示。\n"
            "榜单与自动管理候选池共用此参考模型，IQ 请求使用单独配置的检测模型。")
