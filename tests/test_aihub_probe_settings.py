"""Offline checks for the probe settings dialog and its save integration."""

import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

# Import only the requested UI modules. The repository's ui package initializer
# imports unrelated screens that may be locked by a concurrent local editor.
ui_package = types.ModuleType("ui")
ui_package.__path__ = [os.path.abspath("ui")]
sys.modules.setdefault("ui", ui_package)

from core.config_manager import ConfigManager
from ui.aihub_automation import AutomationSettingsDialog, schedule_description
from ui.aihub_probe_settings import (
    FOLLOW_FINGERPRINT_MODEL, GROUP_PREFIXES, TIMING_CHOICES, ProbeSettingsDialog,
)


class ProbeSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        for widget in self.app.topLevelWidgets():
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_dialog_offers_only_allowed_models_and_round_trips_values(self):
        models = ["gpt-5.6-luna", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-sol", "gpt-6.3-sol"]
        dialog = ProbeSettingsDialog({"high_probe_model": ""}, models)
        self.assertFalse(dialog.image_model.isEditable())
        self.assertEqual(dialog.image_model.itemData(0), "")
        self.assertEqual([dialog.image_model.itemData(i) for i in range(dialog.image_model.count())],
                         ["", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-sol"])
        for prefix in GROUP_PREFIXES:
            for suffix, expected in TIMING_CHOICES.items():
                field = dialog.fields[f"{prefix}_{suffix}"]
                self.assertEqual([int(field.itemText(i)) for i in range(field.count())], list(expected))
            self.assertEqual(
                [int(dialog.fields[f"{prefix}_monitor_seconds"].itemText(i))
                 for i in range(dialog.fields[f"{prefix}_monitor_seconds"].count())],
                [5, 30],
            )
        dialog.fields["high_image_minutes"].setCurrentText("60")
        dialog.image_model.setCurrentIndex(dialog.image_model.findData("gpt-6.3-sol"))
        values = dialog.values()
        self.assertEqual(values["high_image_minutes"], 60)
        self.assertEqual(values["high_probe_model"], "gpt-6.3-sol")

    def test_unsupported_legacy_model_falls_back_to_follow_fingerprint(self):
        dialog = ProbeSettingsDialog({"high_probe_model": "custom-model"},
                                     ["gpt-6.2-sol", "gpt-6.3-astra"])
        self.assertEqual(dialog.image_model.currentIndex(), 0)
        self.assertEqual(dialog.values()["high_probe_model"], "")

    def test_cancel_does_not_change_the_settings_snapshot(self):
        original = {"high_image_minutes": 10, "high_probe_model": ""}
        dialog = ProbeSettingsDialog(original)
        dialog.fields["high_image_minutes"].setCurrentText("60")
        dialog.reject()
        self.assertEqual(original, {"high_image_minutes": 10, "high_probe_model": ""})

    def test_follow_fingerprint_selection_saves_empty_model_and_layout_is_three_columns(self):
        dialog = ProbeSettingsDialog({"high_probe_model": FOLLOW_FINGERPRINT_MODEL})
        self.assertEqual(dialog.image_model.currentIndex(), 0)
        self.assertEqual(dialog.values()["high_probe_model"], "")
        self.assertEqual(
            [dialog.frequency_grid.getItemPosition(index)[1]
             for index in range(dialog.frequency_grid.count())],
            [0, 1, 2],
        )
        self.assertEqual(
            [dialog.frequency_grid.itemAt(index).widget().layout().itemAt(0).widget().text()
             for index in range(dialog.frequency_grid.count())],
            ["<b>低频</b>", "<b>普通</b>", "<b>高频</b>"],
        )

    def test_main_settings_collect_values_and_save_without_remote_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            config = ConfigManager(directory)
            config.config["aihub_automation"] = {
                "mode": "disabled", "high_probe_model": "",
                "high_image_minutes": 10, "high_monitor_seconds": 5,
            }
            dialog = AutomationSettingsDialog(config)
            dialog.probe_settings.update({
                "high_probe_model": "gpt-6.3-sol",
                "high_image_minutes": 60,
                "high_monitor_seconds": 2,
                "normal_fp_ttl": 60,
                "low_image_ttl": 240,
            })
            with patch("ui.aihub_automation.save_password") as save_password, \
                    patch("ui.aihub_automation.CCUsageSource.activity",
                          side_effect=AssertionError("disabled settings must not query CC Switch")):
                dialog.save()
            self.assertEqual(dialog.result(), dialog.Accepted, dialog.message.text())
            save_password.assert_not_called()
            saved = ConfigManager(directory).config["aihub_automation"]
            for key, expected in dialog.probe_settings.items():
                self.assertEqual(saved[key], expected, key)
            self.assertEqual(saved["unstable_minutes"], 30)

    def test_description_reports_requested_failure_and_monitoring_rules(self):
        description = schedule_description({
            "high_frequency_count": 20, "high_interval_minutes": 5,
            "normal_interval_minutes": 10, "low_interval_minutes": 30,
            "high_image_minutes": 10, "normal_image_minutes": 30, "low_image_minutes": 60,
            "high_probe_model": "", "cooldown_minutes": 10,
            "min_improvement_percent": 15, "daily_test_limit": 1,
            "daily_budget_usd": 1, "test_reserve_usd": 0.05,
        })
        for phrase in ("一次明确指纹不匹配即判定降智", "缺失样本最多补采一轮",
                       "任一大题明确失败即判定降智", "执行出错可纠错一次",
                       "评分异常最多重新评分两次", "5 / 5 / 30 秒"):
            self.assertIn(phrase, description)


if __name__ == "__main__":
    unittest.main()
