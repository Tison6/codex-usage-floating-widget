"""Offscreen coverage for official three-layer history and featured providers."""

import copy
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt, pyqtSignal
from PyQt5.QtGui import QTextDocument
from PyQt5.QtTest import QSignalSpy, QTest
from PyQt5.QtWidgets import QApplication, QComboBox, QLabel

from core.aihub_client import AIHubClient
from core.aihub_automation import AutomationStore
from core.config_manager import ConfigManager
from tests.test_manual_iq_gallery import GalleryController
from ui.aihub_automation import BackgroundTask
from ui.history_timeline_dialog import (
    AIHubHistoryDialog, COLOR_EMPTY, COLOR_NO_DATA, COLOR_PASSED, COLOR_WRONG,
    TimelineCanvas,
)


PROVIDER = {
    "code": "S108-Mix", "group_id": 108,
    "detection_dot": "🟢", "detection_label": "通过",
    "candy_dot": "🔴", "candy_label": "未通过",
    "image_verification_status": "degraded", "image_verification_label": "降质",
    "public_detail": "Example provider",
}
SLOT = {
    "time_range": "00:00~00:30", "is_future": False,
    "det_status": "passed", "det_label": "通过",
    "candy_status": "wrong", "candy_label": "未通过", "candy_ans": "20",
    "image_status": "degraded", "image_label": "降质",
    "image_sample_time": "2026-12-02 00:17:43", "image_result_id": "media-207",
    "sample_time": "12-02 00:01:02", "has_sample": True,
    "model": "reference<model>", "reason": "说明 <site>",
    "eff": 0.12, "cache": 99.0, "sr": 98.0,
}


def timeline():
    return {
        "provider": copy.deepcopy(PROVIDER), "slots_per_day": 48,
        "daily_rows": [
            {"display_label": "12-02 今天", "date_str": "2026-12-02", "is_today": True,
             "slots": [copy.deepcopy(SLOT)],
             "det_passed": 3, "det_total": 4, "det_rate_str": "75.0%",
             "candy_correct": 4, "candy_total": 5, "candy_rate_str": "80.0%",
             "image_passed": 1, "image_total": 2, "image_rate_str": "50.0%"},
            {"display_label": "12-01 昨天", "slots": [],
             "image_passed": 2, "image_total": 3, "image_rate_str": "66.7%"},
        ],
    }


def plain_text(html):
    document = QTextDocument()
    document.setHtml(html)
    return document.toPlainText()


class AIHubTimelineUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        network = patch("requests.sessions.Session.request",
                        side_effect=AssertionError("Unexpected network request"))
        network.start()
        self.addCleanup(network.stop)
        self.client = Mock(cached_data={"all_providers": [copy.deepcopy(PROVIDER)]})
        self.excluded = []
        self.featured = []
        self.client.get_excluded_providers.side_effect = lambda: list(self.excluded)
        self.client.get_featured_providers.side_effect = lambda: list(self.featured)
        self.client.set_excluded_providers.side_effect = lambda codes: self.excluded.__setitem__(slice(None), codes)
        self.client.set_featured_providers.side_effect = lambda codes: self.featured.__setitem__(slice(None), codes)
        self.client.get_provider_timeline_data.return_value = timeline()

    def tearDown(self):
        for _ in range(3):
            for widget in self.app.topLevelWidgets():
                for task in widget.findChildren(BackgroundTask):
                    worker = task._worker_thread
                    if worker is not None and worker.is_alive():
                        worker.join(timeout=5)
            self.app.processEvents()
        for widget in self.app.topLevelWidgets():
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def canvas(self, data=None):
        canvas = TimelineCanvas()
        canvas.resize(1080, 300)
        canvas.set_data(data or timeline())
        canvas.show()
        self.app.processEvents()
        return canvas

    def dialog(self, automation=None, synchronous_timeline=False):
        if synchronous_timeline:
            with patch("ui.history_timeline_dialog.BackgroundTask.start", autospec=True) as start:
                start.side_effect = lambda task: task.completed.emit(task.work(), "")
                dialog = AIHubHistoryDialog(self.client, PROVIDER["code"], automation=automation)
        else:
            dialog = AIHubHistoryDialog(self.client, PROVIDER["code"], automation=automation)
        dialog.show()
        if not synchronous_timeline:
            for _ in range(100):
                QTest.qWait(5)
                if dialog._timeline_task is None:
                    break
        self.assertIsNone(dialog._timeline_task)
        return dialog

    def slot_point(self, canvas, layer, slot=0):
        left, _, _, width = canvas._get_grid_metrics()
        layer_height = (canvas.cell_height_dual - 2) / 3
        return QPoint(round(left + slot * (width + canvas.cell_gap) + width / 2),
                      round(canvas.header_height + layer * (layer_height + 1) + layer_height / 2))

    def test_three_layers_render_independent_statuses_in_order(self):
        canvas = self.canvas()
        image = canvas.grab().toImage()
        for layer, expected in enumerate((COLOR_PASSED, COLOR_WRONG, COLOR_WRONG)):
            self.assertEqual(image.pixelColor(self.slot_point(canvas, layer)).name(), expected.name())
        for status, expected in (("passed", COLOR_PASSED), ("degraded", COLOR_WRONG),
                                 ("unverified", COLOR_NO_DATA), ("no_data", COLOR_NO_DATA),
                                 (None, COLOR_NO_DATA), ("unavailable", COLOR_NO_DATA),
                                 ("unobserved", COLOR_NO_DATA)):
            with self.subTest(status=status):
                data = timeline()
                data["daily_rows"][0]["slots"][0]["image_status"] = status
                canvas.set_data(data)
                image = canvas.grab().toImage()
                self.assertEqual(image.pixelColor(self.slot_point(canvas, 2)).name(), expected.name())
                self.assertEqual(image.pixelColor(self.slot_point(canvas, 0)).name(), COLOR_PASSED.name())
        data["daily_rows"][0]["slots"][0]["is_future"] = True
        canvas.set_data(data)
        image = canvas.grab().toImage()
        for layer in range(3):
            self.assertEqual(image.pixelColor(self.slot_point(canvas, layer)).name(), COLOR_EMPTY.name())

    def test_daily_summary_draws_three_lines_using_client_counts_and_rates(self):
        canvas = self.canvas()
        with patch("ui.history_timeline_dialog.QPainter") as painter:
            canvas.paintEvent(QEvent(QEvent.Paint))
        texts = [call.args[-1] for call in painter.return_value.drawText.call_args_list]
        for expected in ("当日概览 (检测/糖果/图片)", "🎯 75.0% (3/4)", "🍬 80.0% (4/5)",
                         "🖼 50.0% (1/2)", "🖼 66.7% (2/3)"):
            self.assertIn(expected, texts)

    def test_lower_layer_click_preserves_published_time_and_result_identity(self):
        canvas = self.canvas()
        clicked = QSignalSpy(canvas.slot_clicked)
        point = self.slot_point(canvas, 2)
        QTest.mouseClick(canvas, Qt.LeftButton, pos=point)
        self.assertEqual(len(clicked), 1)
        slot = clicked[0][0]
        self.assertEqual(slot["image_status"], "degraded")
        self.assertEqual(slot["image_label"], "降质")
        self.assertEqual(slot["image_sample_time"], SLOT["image_sample_time"])
        self.assertEqual(slot["image_result_id"], "media-207")
        self.assertEqual(slot["sample_time"], SLOT["sample_time"])
        self.assertEqual(canvas.selected_slot_key, "0_0")
        canvas._show_slot_tooltip(slot, QPoint())
        tooltip = plain_text(canvas.toolTip())
        for expected in ("模型真实性检测", "糖果题实测结果", "官网图片审核", "降质",
                         "published_at", SLOT["image_sample_time"], "media-207", SLOT["sample_time"], "说明 <site>"):
            self.assertIn(expected, tooltip)
        self.assertIn("&lt;site&gt;", canvas.toolTip())

    def test_gaps_do_not_select_slots_and_new_data_clear_old_selection(self):
        canvas = self.canvas()
        point = self.slot_point(canvas, 2)
        QTest.mouseClick(canvas, Qt.LeftButton, pos=point)
        canvas._show_slot_tooltip(canvas._get_slot_at_pos(point)[1], QPoint())
        left, _, _, width = canvas._get_grid_metrics()
        for gap in (QPoint(round(left + width + 1), point.y()),
                    QPoint(point.x(), canvas.header_height + canvas.cell_height_dual + 2)):
            self.assertEqual(canvas._get_slot_at_pos(gap), (None, None))
        canvas.set_data(timeline(), mode="image")
        self.assertEqual(canvas.mode, "dual")
        self.assertIsNone(canvas.selected_slot_key)
        self.assertIsNone(canvas.hovered_slot_key)
        self.assertEqual(canvas.toolTip(), "")

    def test_image_only_sample_and_missing_time_never_inherit_other_sample_time(self):
        dialog = self.dialog()
        slot = {**SLOT, "display_label": "12-02 今天", "has_sample": False,
                "det_status": "no_data", "det_label": "本时段无新检测结果",
                "candy_status": "no_data", "candy_label": "本时段无新检测结果"}
        dialog._display_slot_details(slot, is_pinned=True)
        self.assertIn("官网图片审核", dialog.lbl_inspect_title.text())
        self.assertIn("#ef4444", dialog.lbl_inspect_title.text())
        self.assertIn("已选定", dialog.lbl_inspect_title.text())
        self.assertIn(SLOT["image_sample_time"], dialog.lbl_inspect_desc.text())
        self.assertIn("media-207", dialog.lbl_inspect_desc.text())
        slot.update(image_status="unverified", image_label="未验证", image_sample_time="", image_result_id=None)
        dialog._display_slot_details(slot)
        self.assertIn("#64748b", dialog.lbl_inspect_title.text())
        self.assertIn("官网图片发布时间（published_at） 无可用时间", dialog.lbl_inspect_desc.text())
        self.assertNotIn("时段内聚合", dialog.lbl_inspect_desc.text())
        self.assertIn("时段记录采样时间 · " + SLOT["sample_time"], dialog.lbl_inspect_desc.text())
        dialog.canvas._show_slot_tooltip(slot, QPoint())
        self.assertIn("published_at） 无可用时间", plain_text(dialog.canvas.toolTip()))

    def test_missing_failed_read_and_future_states_keep_clear_details(self):
        dialog = self.dialog()
        slot = {"display_label": "12-02", "time_range": "01:00~01:30", "was_queried": True}
        dialog._display_slot_details(slot)
        self.assertIn("官网图片审核", dialog.lbl_inspect_title.text())
        self.assertIn("没有本时段的新检测结果", dialog.lbl_inspect_desc.text())
        slot["history_read_error"] = True
        dialog._display_slot_details(slot)
        self.assertIn("历史读取失败", dialog.lbl_inspect_desc.text())
        dialog.canvas._show_slot_tooltip(slot, QPoint())
        self.assertIn("历史读取失败", plain_text(dialog.canvas.toolTip()))
        slot["is_future"] = True
        dialog._display_slot_details(slot)
        self.assertIn("未到时间", dialog.lbl_inspect_title.text())
        self.assertNotIn("media-207", dialog.lbl_inspect_desc.text())

    def test_timeline_keeps_weekly_half_hour_query_without_time_selectors(self):
        dialog = self.dialog()
        self.client.get_provider_timeline_data.assert_called_once_with("S108-Mix", 7, 30)
        for combo in dialog.findChildren(QComboBox):
            self.assertFalse({"30 分钟", "近 7 天"}.intersection(
                combo.itemText(i) for i in range(combo.count())))
        self.assertEqual(dialog.use_group.text(), "使用该分组")
        self.assertFalse(dialog.use_group.isEnabled())

    def test_use_group_sends_selected_id_once_and_reports_original_target(self):
        class Controller(GalleryController):
            main_switch_finished = pyqtSignal(object, str)
            main_switch_target = None

            def manage_keys(self, role, target):
                self.sent.append((role, target))
                self.main_switch_target = target
                self.updated.emit(self.status)

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        controller = Controller(AutomationStore(Path(directory.name) / "automation.db"))
        controller.sent = []
        self.client.cached_data["all_providers"].append({"code": "S023-Pro-3", "group_id": "23"})
        dialog = self.dialog(controller)
        dialog.combo_provider.setCurrentIndex(1)
        dialog.cb_exclude.click()
        self.assertFalse(dialog.use_group.isEnabled())
        dialog.cb_exclude.click()
        dialog.use_group.click()
        dialog.use_group.click()
        self.assertEqual(controller.sent, [("main", 23)])
        dialog.combo_provider.setCurrentIndex(0)
        controller.main_switch_target = None
        controller.status.update(main_group_id=23)
        controller.main_switch_finished.emit(23, "")
        self.assertIn("已切换至 S023-Pro-3", dialog.switch_note.text())
        self.assertTrue(dialog.use_group.isEnabled())
        dialog.combo_provider.setCurrentIndex(1)
        self.assertFalse(dialog.use_group.isEnabled())
        dialog.combo_provider.setCurrentIndex(0)
        dialog.use_group.click()
        controller.main_switch_target = None
        controller.main_switch_finished.emit(108, "尚未确认")
        self.assertIn("尚未确认", dialog.switch_note.text())
        self.assertTrue(dialog.use_group.isEnabled())
        QTest.qWait(50)

    def test_banner_dropdown_title_and_legend_include_official_images(self):
        dialog = self.dialog(synchronous_timeline=True)
        self.assertEqual(dialog.combo_provider.currentText(), "🟢🔴🔴 S108-Mix")
        self.assertIn("官网图片审核 · 降质", dialog.combo_provider.currentData(Qt.ToolTipRole))
        banner = plain_text(dialog.lbl_banner_info.text())
        for expected in ("官网图片审核", "降质", "官网图片审核通过率", "60.0%", "(3/5)"):
            self.assertIn(expected, banner)
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        self.assertFalse(any("三维时序" in text for text in labels))
        title = next(label for label in dialog.findChildren(QLabel) if "AIHub 质量历史" in label.text())
        for layer in ("上层为模型检测", "中层为糖果题", "下层为官网图片审核"):
            self.assertIn(layer, title.toolTip())
        self.assertTrue(any("图片降质" in text for text in labels))
        self.assertTrue(any("未验证 / 未知" in text for text in labels))
        data = timeline()
        data["provider"].update(image_verification_status="passed", image_verification_label="通过")
        dialog._display_timeline(data)
        self.assertEqual(dialog.combo_provider.currentText(), "🟢🔴🟢 S108-Mix")
        data["provider"].update(image_verification_status="unverified", image_verification_label="未验证")
        dialog._display_timeline(data)
        self.assertEqual(dialog.combo_provider.currentText(), "🟢🔴⚪ S108-Mix")

    def test_history_and_previews_fit_without_outer_scroll_after_resize(self):
        data = timeline()
        data["daily_rows"] += [{"display_label": f"11-{30-i}", "slots": []} for i in range(5)]
        self.client.get_provider_timeline_data.return_value = data
        with patch("ui.display_geometry.display_work_area", return_value=QRect(8, 8, 1264, 884)):
            dialog = self.dialog()
            preview = '<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100"><rect width="200" height="100"/></svg>'
            dialog.iq_gallery.buttons[0].set_result(preview, "世界地图")
            self.assertFalse(dialog.iq_gallery.buttons[0].icon().isNull())
            full_height = dialog.iq_gallery.buttons[0].height()
            self.assertGreater(full_height, 240)
            self.assertEqual(dialog.timeline_scroll.verticalScrollBar().maximum(), 0)
            for available in (QRect(8, 8, 1080, 680), QRect(8, 8, 1008, 584), QRect(8, 8, 784, 464)):
                with self.subTest(available=available), patch(
                        "ui.display_geometry.display_work_area", return_value=available):
                    dialog._display_fit.fit()
                    self.app.processEvents()
                    self.assertTrue(available.contains(dialog.frameGeometry()))
                    self.assertEqual(dialog.content_scroll.verticalScrollBar().maximum(), 0)
                    self.assertEqual(dialog.content_scroll.horizontalScrollBar().maximum(), 0)
                    if available.height() >= 680:
                        self.assertEqual(dialog.timeline_scroll.verticalScrollBar().maximum(), 0)
                    self.assertGreaterEqual(dialog.iq_gallery.buttons[0].iconSize().height(), 120)
                    self.assertLess(dialog.iq_gallery.buttons[0].height(), full_height)
                    viewport = dialog.content_scroll.viewport()
                    for target in (*dialog.iq_gallery.buttons, dialog.use_group, dialog.combo_provider, dialog.cb_featured):
                        self.assertTrue(viewport.rect().contains(target.mapTo(viewport, target.rect().topLeft())))
                        self.assertTrue(viewport.rect().contains(target.mapTo(viewport, target.rect().bottomRight())))

    def test_featured_toggle_saves_immediately_colors_names_and_preserves_empty_list(self):
        dialog = self.dialog()
        self.assertFalse(dialog.cb_featured.isChecked())
        self.assertEqual(dialog.combo_provider.currentData(Qt.ForegroundRole).name(), "#38bdf8")
        QTest.mouseClick(dialog.canvas, Qt.LeftButton, pos=self.slot_point(dialog.canvas, 2))
        self.assertEqual(dialog.canvas.selected_slot_key, "0_0")
        changed = QSignalSpy(dialog.filters_changed)
        dialog.cb_featured.click()
        self.client.set_featured_providers.assert_called_once_with(["S108-Mix"])
        self.assertEqual(len(changed), 1)
        self.assertTrue(dialog.combo_provider.property("featured"))
        self.assertEqual(dialog.combo_provider.currentData(Qt.ForegroundRole).name(), "#fbbf24")
        self.assertIn("color: #fbbf24", dialog.lbl_banner_info.text())
        self.assertEqual(dialog.canvas.selected_slot_key, "0_0")
        dialog.cb_featured.click()
        self.client.set_featured_providers.assert_called_with([])
        dialog.refresh_history(self.client.cached_data)
        self.assertFalse(dialog.cb_featured.isChecked())
        self.assertEqual(dialog.featured_codes, set())
        self.assertEqual(dialog.combo_provider.currentData(Qt.ForegroundRole).name(), "#38bdf8")
        self.client.set_excluded_providers.assert_not_called()

    def test_featured_respects_exclusion_and_keeps_other_saved_codes(self):
        self.featured[:] = ["S100-Plus-2"]
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        controller = GalleryController(AutomationStore(Path(directory.name) / "automation.db"))
        dialog = self.dialog(automation=controller)
        self.assertTrue(dialog.iq_gallery.detect_button.isEnabled())
        dialog.cb_featured.click()
        self.assertEqual(set(self.featured), {"S100-Plus-2", "S108-Mix"})
        dialog.cb_exclude.click()
        self.assertEqual(self.excluded, ["S108-Mix"])
        self.assertTrue(dialog.iq_gallery.excluded)
        self.assertFalse(dialog.iq_gallery.detect_button.isEnabled())
        self.assertTrue(dialog.cb_featured.isChecked())
        self.assertTrue(dialog.combo_provider.property("excluded"))
        self.assertEqual(dialog.combo_provider.currentData(Qt.ForegroundRole).name(), "#94a3b8")
        dialog.cb_exclude.click()
        self.assertEqual(self.excluded, [])
        self.assertEqual(dialog.combo_provider.currentData(Qt.ForegroundRole).name(), "#fbbf24")
        self.assertFalse(dialog.iq_gallery.excluded)
        self.assertTrue(dialog.iq_gallery.detect_button.isEnabled())

    def test_featured_save_failure_restores_checkbox_and_previous_name_color(self):
        dialog = self.dialog()
        for failure in (OSError("private detail"), False):
            with self.subTest(failure=type(failure).__name__):
                self.client.set_featured_providers.side_effect = (
                    failure if isinstance(failure, Exception) else lambda codes: False)
                dialog.cb_featured.click()
                self.assertFalse(dialog.cb_featured.isChecked())
                self.assertEqual(dialog.featured_codes, set())
                self.assertEqual(dialog.combo_provider.currentData(Qt.ForegroundRole).name(), "#38bdf8")
                self.assertIn("保存失败", dialog.cb_featured.toolTip())
                self.assertNotIn("private detail", dialog.cb_featured.toolTip())

    def test_local_history_displays_while_remote_images_are_still_loading(self):
        release = threading.Event()
        entered = threading.Event()
        self.addCleanup(release.set)
        self.client.cached_data["all_providers"][0]["detections_enabled"] = True

        def delayed_images(code):
            entered.set()
            release.wait(3)

        self.client.refresh_provider_image_history.side_effect = delayed_images
        dialog = self.dialog()
        for _ in range(50):
            if entered.is_set():
                break
            QTest.qWait(5)
        self.assertTrue(entered.is_set())
        self.assertTrue(dialog.canvas.timeline_data["daily_rows"])
        self.assertNotIn("正在读取历史", dialog.lbl_banner_info.text())
        self.assertIsNotNone(dialog._image_history_task)
        with patch.object(dialog.iq_gallery, "set_provider") as reset_gallery:
            release.set()
            for _ in range(100):
                QTest.qWait(5)
                if dialog._image_history_task is None:
                    break
            self.assertIsNone(dialog._image_history_task)
            reset_gallery.assert_not_called()

    def test_stale_remote_backfill_does_not_replace_new_provider_or_closed_dialog(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.client.cached_data["all_providers"][0]["detections_enabled"] = True
        second = {**PROVIDER, "code": "S100-Plus-2", "group_id": 100, "detections_enabled": False}
        self.client.cached_data["all_providers"].append(second)
        self.client.refresh_provider_image_history.side_effect = lambda code: release.wait(3)
        dialog = self.dialog()
        dialog.combo_provider.setCurrentIndex(dialog.combo_provider.findData(second["code"]))
        for _ in range(100):
            QTest.qWait(5)
            if dialog._timeline_task is None:
                break
        self.assertEqual(dialog.current_code, second["code"])
        with patch.object(dialog, "_display_timeline") as display:
            release.set()
            for _ in range(100):
                QTest.qWait(5)
                if dialog._image_history_task is None:
                    break
            display.assert_not_called()
        self.assertIn(second["code"], dialog.lbl_banner_info.text())

    def test_featured_client_defaults_and_saved_empty_list_survive_dialog_recreation(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = ConfigManager(directory.name)
        self.client = AIHubClient(config=config, cache_dir=str(Path(directory.name) / "cache"))
        self.addCleanup(self.client.session.close)
        self.client.cached_data = {"all_providers": [copy.deepcopy(PROVIDER)]}
        self.client.get_provider_timeline_data = Mock(return_value=timeline())
        dialog = self.dialog()
        self.assertTrue(dialog.cb_featured.isChecked())
        self.assertEqual(dialog.combo_provider.currentData(Qt.ForegroundRole).name(), "#fbbf24")
        dialog.cb_featured.click()
        reloaded = ConfigManager(directory.name)
        self.assertEqual(set(reloaded.get("aihub_featured_providers")),
                         {"S100-Plus-2", "S064-Plus-3", "S045-Pro"})
        self.assertTrue(self.client.set_featured_providers([]))
        dialog.close()
        self.client = AIHubClient(config=ConfigManager(directory.name),
                                  cache_dir=str(Path(directory.name) / "cache"))
        self.addCleanup(self.client.session.close)
        self.client.cached_data = {"all_providers": [copy.deepcopy(PROVIDER)]}
        self.client.get_provider_timeline_data = Mock(return_value=timeline())
        reopened = self.dialog()
        self.assertEqual(self.client.get_featured_providers(), [])
        self.assertFalse(reopened.cb_featured.isChecked())
        self.assertEqual(reopened.combo_provider.currentData(Qt.ForegroundRole).name(), "#38bdf8")


if __name__ == "__main__":
    unittest.main()
