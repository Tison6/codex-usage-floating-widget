import os
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QLabel, QStyle, QStyleOptionButton, QVBoxLayout
from PyQt5.QtCore import Qt

from ui.aihub_probe_controls import (
    ManualProbeControls,
    confidence_color,
    evidence_marker,
    group_role,
    ProbeQueueView,
    probe_item_is_current,
    suggested_probe_items,
)
from ui.relay_view import ProviderNameLabel


class ProbeEvidenceTests(unittest.TestCase):
    def test_only_fresh_passed_valid_evidence_is_skipped(self):
        evidence = {
            "fingerprint": {"status": "passed", "valid": True, "expires": 200},
            "map": {"status": "passed", "valid": True, "expires": 100},
            "skeleton": {"status": "failed", "valid": True, "expires": 300},
        }
        self.assertTrue(probe_item_is_current(evidence["fingerprint"], 150))
        self.assertFalse(probe_item_is_current(evidence["map"], 150))
        self.assertEqual(suggested_probe_items(evidence, 150), ["map", "skeleton"])

    def test_marker_and_confidence_colors(self):
        marker, color, details = evidence_marker({
            "status": "passed", "valid": True, "confidence": 0.75,
            "at": 1_800_000_000, "model": "gpt-6.2-sol", "id": "ev-1",
        })
        self.assertEqual(marker, "✓ 75%")
        self.assertEqual(color, confidence_color(0.75))
        self.assertIn("gpt-6.2-sol", details)
        self.assertEqual(evidence_marker({"status": "failed"})[:2], ("×", "#EF4444"))
        self.assertEqual(evidence_marker({"status": "unknown"})[:2], ("?", "#F59E0B"))
        self.assertEqual(confidence_color(0.5), "#EF4444")
        self.assertEqual(confidence_color(0.75), "#F59E0B")
        self.assertEqual(confidence_color(1), "#10B981")

    def test_manual_selection_survives_evidence_refresh_until_user_requests_suggestion(self):
        app = QApplication.instance() or QApplication([])
        controls = ManualProbeControls()
        controls.set_evidence({"map": {"status": "passed", "valid": True}})
        self.assertFalse(controls.checkboxes["map"].isChecked())
        controls.checkboxes["map"].setChecked(True)
        controls.set_evidence({"map": {"status": "passed", "valid": True}})
        self.assertTrue(controls.checkboxes["map"].isChecked())
        controls.refresh_suggestion()
        self.assertFalse(controls.checkboxes["map"].isChecked())
        controls.force.setChecked(True)
        self.assertEqual(controls.request_values()[0], ["fingerprint", "map", "skeleton"])
        controls.close()
        del app

    def test_model_selection_preserves_the_complete_model_identifier(self):
        app = QApplication.instance() or QApplication([])
        controls = ManualProbeControls()
        controls.set_models(["gpt-5.6-luna", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-sol"], "gpt-6.2-sol")
        self.assertEqual(controls.model.currentText(), "6.2-sol")
        self.assertEqual(controls.request_values()[1], "gpt-6.2-sol")
        controls.model.setCurrentIndex(controls.model.findData("gpt-6.3-astra"))
        self.assertEqual(controls.request_values()[1], "gpt-6.3-astra")
        self.assertEqual(controls.model.itemData(3), "gpt-6.3-sol")
        controls.set_models(["gpt-5.6-luna", "gpt-6.2-sol", "gpt-6.3-astra"], "gpt-6.2-sol")
        self.assertNotIn("gpt-5.6-luna", [controls.model.itemData(i) for i in range(controls.model.count())])
        controls.close()
        del app

    def test_waiting_for_default_does_not_select_the_first_model(self):
        app = QApplication.instance() or QApplication([])
        controls = ManualProbeControls()
        models = ["gpt-5.6-luna", "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.3-sol"]
        controls.set_models(models)
        self.assertEqual(controls.model.currentIndex(), 0)
        self.assertEqual(controls.request_values()[1], "")
        controls.set_models(models, "gpt-6.2-sol")
        self.assertEqual(controls.request_values()[1], "gpt-6.2-sol")
        controls.set_models(models, "gpt-6.3-astra")
        self.assertEqual(controls.request_values()[1], "gpt-6.3-astra")
        controls.model.setCurrentIndex(0)
        controls.set_models(list(reversed(models)), "gpt-6.2-sol")
        self.assertEqual(controls.request_values()[1], "")
        controls.close()
        del app

    def test_manual_model_picker_only_offers_allowed_families(self):
        app = QApplication.instance() or QApplication([])
        controls = ManualProbeControls()
        models = ["gpt-5.6-luna", "gpt-6.2-sol", "vendor/gpt-6.3-sol"]
        controls.set_models(models, "gpt-6.2-sol")
        self.assertFalse(controls.model.isEditable())
        self.assertEqual([controls.model.itemData(i) for i in range(controls.model.count())],
                         ["", "gpt-6.2-sol", "vendor/gpt-6.3-sol"])
        controls.close()
        del app

    def test_checkboxes_render_dark_indicators_and_light_text_inside_parent(self):
        app = QApplication.instance() or QApplication([])
        parent = QDialog()
        parent.setStyleSheet("QDialog { background: #151923; } QCheckBox { color: black; }")
        controls = ManualProbeControls(parent)
        QVBoxLayout(parent).addWidget(controls)
        parent.show()
        app.processEvents()
        for checkbox in (*controls.checkboxes.values(), controls.force):
            self.assertEqual(checkbox.palette().windowText().color().name(), "#e3ebf5")
            option = QStyleOptionButton()
            checkbox.initStyleOption(option)
            center = checkbox.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, checkbox).center()
            checkbox.setChecked(False)
            unchecked = checkbox.grab().toImage().pixelColor(center)
            checkbox.setChecked(True)
            checked = checkbox.grab().toImage().pixelColor(center)
            self.assertEqual(unchecked.name(), "#1d2533")
            self.assertEqual(checked.name(), "#2c67c5")
        parent.close()
        del app

    def test_group_eligibility_and_main_identity_choose_the_expected_underline(self):
        status = {
            "main_group_id": 10,
            "group_evidence": {
                "10": {"eligible": False, "failed": True},
                "20": {"eligible": True, "temporary": True},
                "30": {"eligible": False, "temporary": True},
                "40": {"eligible": False, "failed": True},
            },
        }
        self.assertEqual(group_role(10, status), "main")
        self.assertEqual(group_role(20, status), "standby")
        self.assertEqual(group_role(30, status), "temporary")
        self.assertEqual(group_role(40, status), "")
        self.assertEqual(group_role(50, {}, {"is_main": True}), "main")

    def test_supplier_label_renders_main_double_line_and_confidence_color(self):
        app = QApplication.instance() or QApplication([])
        label = ProviderNameLabel("Qualified group")
        label.set_data("Qualified group")
        label.main_group_health = "passed"
        label.set_group_evidence("main", {
            "fingerprint": {"status": "passed", "valid": True, "confidence": 0.75,
                            "at": time.time() - 6 * 60},
        })
        label.resize(220, 32)
        label.show()
        app.processEvents()
        self.assertEqual(label.group_fingerprint_marker, "✓")
        self.assertEqual(label.fingerprint_marker(), "✓0.1h")
        self.assertEqual(label.group_fingerprint_color, confidence_color(0.75))
        self.assertEqual(label.group_health_color, "#10B981")
        self.assertIn("置信度 75%", label.toolTip())
        label.close()
        del app

    def test_queue_rows_show_manual_items_model_state_and_eta(self):
        app = QApplication.instance() or QApplication([])
        queue = ProbeQueueView()
        queue.set_queue([{
            "group": "Group 20", "items": ["fingerprint", "skeleton"],
            "model": "gpt-6.2-sol", "reason": "手动检测", "state": "排队中", "eta": 12.8,
        }])
        label = queue.findChildren(QLabel)[0]
        self.assertEqual(label.text(), "Group 20 · 指纹、骨架 · gpt-6.2-sol · 手动检测 · 预计 12 秒")
        queue.set_queue([])
        self.assertEqual(queue.layout.count(), 0)
        queue.close()
        del app


    def test_queue_wraps_a_long_first_row_and_scrolls_extra_rows(self):
        app = QApplication.instance() or QApplication([])
        parent = QDialog()
        parent.setStyleSheet("QDialog { background: #151923; } QLabel { color: black; font-size: 16px; }")
        layout = QVBoxLayout(parent)
        queue = ProbeQueueView(parent)
        layout.addWidget(queue)
        layout.addStretch()
        parent.resize(345, 400)
        row = {"group": "Long provider group name with several words", "items": ["map"],
               "model": "gpt-6.2-sol", "state": "pending", "eta": 12}
        queue.set_queue([row])
        parent.show()
        app.processEvents()

        label = queue.layout.itemAt(0).widget()
        self.assertGreater(label.heightForWidth(label.width()), label.fontMetrics().height())
        self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()))
        self.assertTrue(queue.viewport().rect().contains(label.geometry()))
        self.assertEqual(queue.horizontalScrollBar().maximum(), 0)
        self.assertEqual(queue.verticalScrollBar().maximum(), 0)
        self.assertEqual(label.palette().windowText().color().name(), "#cbd5e1")
        self.assertEqual(queue.grab().toImage().pixelColor(1, 1).name(), "#1d2533")
        narrow_height = queue.height()
        parent.resize(700, 400)
        app.processEvents()
        self.assertLess(queue.height(), narrow_height)

        queue.set_queue([row] * 4)
        app.processEvents()
        scroll = queue.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        last = queue.layout.itemAt(3).widget()
        scroll.setValue(scroll.maximum())
        self.assertTrue(queue.viewport().rect().contains(last.geometry().translated(queue.widget().pos())))
        queue.set_queue([])
        self.assertTrue(queue.isHidden())
        parent.close()
        del app


if __name__ == "__main__":
    unittest.main()
