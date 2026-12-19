"""Regression coverage for manual-only IQ history, previews, and timeline layout."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import sip
from PyQt5.QtCore import QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, Qt, pyqtSignal
from PyQt5.QtGui import QPalette, QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QPushButton, QTextBrowser, QWidget

from core.aihub_automation import AutomationStore, options, scope_for
from core.aihub_quality import EXPECTED, HISTORY_TASK_NAMES, LEGACY_EXPECTED, TASKS
from core.history_storage import HistoryStorage
from ui.history_timeline_dialog import AIHubHistoryDialog
from ui.iq_image_viewer import DrawingViewer
from ui.manual_iq_gallery import IQDrawingButton, ManualIQGallery, RESULT_COLOR_ROLE


DRAWING = ('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400">'
           '<rect width="800" height="400" fill="#20a060"/></svg>')


class GalleryController(QObject):
    updated = pyqtSignal(dict)
    manual_detection_finished = pyqtSignal(object, str)
    manual_tests_updated = pyqtSignal()
    configuration_changed = pyqtSignal()

    def __init__(self, store):
        super().__init__()
        self.store = store
        self.status = {}
        self.provider_tests = {}
        self.client = None
        self.task = None
        self.management_task = None
        self.review_task = None
        self.manual_group_id = None
        self.manual_position = Mock(return_value=None)
        self._stopped = False
        self.tick_request = None
        self.config = {
            "aihub_email": "example@example.invalid",
            "aihub_automation": {
                "key_id": "10", "cc_provider_id": "test-provider", "model": "gpt-test-model",
                "daily_test_limit": 0, "daily_budget_usd": 0,
            },
        }

    def tick(self, *, manual=False, manual_group_id=None, probe_items=None, probe_model=None):
        self.tick_request = {
            "manual": manual,
            "manual_group_id": manual_group_id,
            "probe_items": probe_items,
            "probe_model": probe_model,
        }
        return True


class ManualIQGalleryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = AutomationStore(Path(self.directory.name) / "automation.db")
        self.controller = GalleryController(self.store)
        self.settings = options(self.controller.config)
        self.scope = scope_for(self.settings, self.controller.config["aihub_email"])
        self.started = 1_790_000_000

    def tearDown(self):
        self.settle()
        for widget in self.app.topLevelWidgets():
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def settle(self):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            QTest.qWait(10)
            galleries = [gallery for widget in self.app.topLevelWidgets()
                         for gallery in ([widget] if isinstance(widget, ManualIQGallery)
                                         else widget.findChildren(ManualIQGallery))]
            if all(gallery._record_task is None for gallery in galleries):
                return
        self.fail("IQ history read did not finish")

    def record(self, seconds=0, manual=True, group_id=1, scope=None,
               finished=True, status="passed", answer=None, run_id=None, *, legacy=False, single_task=None):
        expected = LEGACY_EXPECTED if legacy else EXPECTED
        if single_task:
            expected = {**expected, "single_task": single_task}
        test_id = self.store.reserve(
            self.scope if scope is None else scope, group_id, self.settings,
            "question", expected, self.started + seconds, manual=manual, run_id=run_id,
        )
        if finished:
            if answer is None:
                names = HISTORY_TASK_NAMES if legacy else tuple(name for name, _, _ in TASKS)
                results = {name: {"svg": DRAWING, "number": 21 if name == "综合题" else None,
                                  "score": 40 if status == "failed" or (status == "partial" and name == "世界地图") else 90,
                                  "status": "passed", "reason": "visible evidence"} for name in names}
                results["_review"] = {"status": "completed"}
                answer = json.dumps(results)
            self.store.finish(test_id, status, answer, "result", self.started + seconds + 5)
        return test_id

    def test_results_have_right_dot_metadata_without_leading_icon(self):
        self.record(status='partial')
        gallery = ManualIQGallery(self.controller)
        gallery.set_provider({'group_id': 1, 'code': 'example'})
        self.assertEqual(gallery.history_combo.currentData(RESULT_COLOR_ROLE), '#EF4444')
        self.assertTrue(gallery.history_combo.itemIcon(0).isNull())

    def test_threshold_refresh_updates_preview_and_preserves_original_verdict(self):
        self.record()
        gallery = ManualIQGallery(self.controller)
        gallery.set_provider({'group_id': 1, 'code': 'example'})
        self.settle()
        self.assertIn("通过", gallery.history_combo.currentText())
        self.assertIn("≥ 80", gallery.buttons[0].toolTip())
        self.controller.config["aihub_automation"]["score_threshold"] = 95
        self.controller.configuration_changed.emit()
        self.settle()
        self.assertIn("未通过", gallery.history_combo.currentText())
        self.assertIn("≥ 95", gallery.buttons[0].toolTip())
        self.assertIn("原检测 通过", gallery.buttons[0].toolTip())

    def test_gallery_controls_and_captions_keep_dark_theme_contrast(self):
        self.record()
        gallery = self.gallery()
        for control in (gallery.source_combo, gallery.pin_button):
            self.assertEqual(control.palette().color(QPalette.ButtonText).name(), "#cbd5e1")
        self.assertEqual(
            gallery.buttons[0].score_label.palette().color(QPalette.WindowText).name(),
            "#94a3b8",
        )
        for button in gallery.buttons:
            self.assertIn("本轮 · 来源", button.text())
            self.assertIn("单图总耗时未记录", button.text())
            self.assertIn(button.name, button.score_label.text())

    def test_latest_missing_drawings_and_fingerprint_show_their_historical_sources(self):
        map_result = {
            "svg": DRAWING,
            "score": 90,
            "status": "passed",
            "stream_progress": {
                "first_text_ms": 1000,
                "last_output_at": datetime.fromtimestamp(self.started + 3, timezone.utc).isoformat(),
            },
        }
        fingerprint = {
            "status": "scored", "prediction": "gpt-test-model", "confidence": .9,
            "requested_model": "gpt-test-model", "sampled_at": self.started + 4,
        }
        self.record(answer=json.dumps({
            "世界地图": map_result, "_fingerprint": fingerprint,
        }))
        self.record(10, answer=json.dumps({
            "人体骨架": {"svg": DRAWING, "score": 90, "status": "passed"},
        }))
        self.record(14, answer="{broken")
        self.record(16, scope="other-account")
        self.record(17, group_id=2)
        latest_id = self.record(20, answer="{}", status="inconclusive")
        gallery = self.gallery()

        self.assertEqual(gallery.history_combo.currentData(), latest_id)
        for button in gallery.buttons:
            self.assertTrue(button.drawing)
            self.assertIn("历史补显 · 来源", button.text())
            self.assertIn("单图总耗时未记录", button.text())
        self.assertIn("2026-09-21 22:13:20", gallery.buttons[0].text())
        self.assertIn("2026-09-21 22:13:30", gallery.buttons[1].text())
        self.assertIn("原请求首字延迟 1.0 秒", gallery.buttons[0].toolTip())
        self.assertIn("开轮至该图末次输出 3.0 秒", gallery.buttons[0].toolTip())
        self.assertIn("历史补显 · 来源", gallery.fingerprint_label.text())
        self.assertIn("2026-09-21 22:13:24", gallery.fingerprint_label.text())
        self.assertIn("历史补显 · 来源", gallery.routing_summary.toolTip())
        self.assertIn("北京时间", gallery.routing_summary.toolTip())

    def test_latest_fingerprint_can_come_from_archived_summary(self):
        fingerprint = {
            "status": "scored", "prediction": "gpt-test-model", "confidence": .9,
            "requested_model": "gpt-test-model", "sampled_at": self.started + 4,
        }
        archived_id = self.record(answer=json.dumps({"_fingerprint": fingerprint}))
        with self.store.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO iq_result_summaries(test_id,version,payload) VALUES(?,?,?)",
                (archived_id, 1, json.dumps({"_fingerprint": fingerprint})),
            )
            connection.execute(
                "UPDATE tests SET answer=NULL,payload_archived_at=? WHERE id=?",
                (self.started + 30, archived_id),
            )
        latest_id = self.record(10, answer="{}", status="inconclusive")
        gallery = self.gallery()

        self.assertEqual(gallery.history_combo.currentData(), latest_id)
        self.assertIn("历史补显 · 来源", gallery.fingerprint_label.text())
        self.assertIn("2026-09-21", gallery.fingerprint_label.text())
        self.assertFalse(gallery.buttons[0].drawing)

    def test_selecting_older_round_never_displays_newer_drawings_or_fingerprint(self):
        older_id = self.record(answer="{}", status="inconclusive")
        self.record(10, answer=json.dumps({
            "世界地图": {"svg": DRAWING, "score": 90, "status": "passed"},
            "人体骨架": {"svg": DRAWING, "score": 90, "status": "passed"},
            "_fingerprint": {
                "status": "scored", "prediction": "gpt-test-model", "confidence": .9,
                "requested_model": "gpt-test-model", "sampled_at": self.started + 14,
            },
        }))
        gallery = self.gallery()
        gallery.history_combo.setCurrentIndex(gallery.history_combo.findData(older_id))
        self.settle()

        self.assertEqual(gallery.history_combo.currentData(), older_id)
        self.assertTrue(all(not button.drawing for button in gallery.buttons))
        self.assertTrue(gallery.fingerprint_label.isHidden())

    def test_pin_and_archive_refresh_clear_original_drawings(self):
        test_id = self.record(legacy=True)
        gallery = self.gallery()
        gallery.pin_button.click()
        self.assertEqual(self.store.record(self.scope, test_id)["pinned"], 1)
        self.assertIn("已保留", gallery.history_combo.currentText())
        self.settle()
        gallery.pin_button.click()
        self.settle()
        storage = HistoryStorage(self.store.path, self.store.path, self.store.path)
        preview = storage.preview("iq", 30, self.started + 40 * 86400)
        storage.clean(preview, threading.Event())
        gallery.refresh()
        self.settle()
        self.assertFalse(gallery.pin_button.isEnabled())
        self.assertIn("已归档原结论", gallery.history_combo.currentText())
        self.assertEqual(gallery.history_combo.currentData(RESULT_COLOR_ROLE), "#10B981")
        for button in gallery.buttons:
            self.assertFalse(button.isEnabled())
            self.assertFalse(button.drawing)
            self.assertIn("图片已清理", button.text())
            self.assertFalse(button.score_label.isHidden())
            self.assertIn("90 分", button.score_label.text())
            self.assertIn("当前门槛无法重新核验", button.toolTip())
        self.assertEqual([button.name for button in gallery.buttons], ["世界地图", "人体骨架"])
        self.assertFalse(hasattr(gallery, "legacy_button"))

    def test_busy_work_allows_queueing_and_excluded_group_disables_manual_test(self):
        gallery = ManualIQGallery(self.controller)
        gallery.set_provider({'group_id': 1, 'code': 'example'})
        self.assertTrue(gallery.detect_button.isEnabled())
        self.controller.task = object()
        self.controller.updated.emit({})
        self.assertTrue(gallery.detect_button.isEnabled())
        self.assertEqual(gallery.detect_button.text(), "排队检测")
        gallery.detect_button.click()
        self.assertEqual(self.controller.tick_request["manual_group_id"], 1)

        self.controller.manual_position.return_value = 1
        self.controller.updated.emit({})
        self.controller.manual_position.assert_called_with(1)
        self.assertEqual(gallery.detect_button.text(), "排队第 1 位")
        self.assertFalse(gallery.detect_button.isEnabled())

        self.controller.task = None
        self.controller.manual_position.return_value = None
        gallery.set_provider({'group_id': 1, 'code': 'example', 'is_excluded': True})
        self.assertFalse(gallery.detect_button.isEnabled())
        self.assertEqual(gallery.detect_button.toolTip(), "此供应商已剔除")

        gallery.set_provider({'group_id': 1, 'code': 'example'})
        self.assertTrue(gallery.detect_button.isEnabled())
        self.controller._stopped = True
        self.controller.updated.emit({})
        self.assertFalse(gallery.detect_button.isEnabled())
        self.assertEqual(gallery.detect_button.toolTip(), "程序正在退出")

    def test_manual_detection_feedback_follows_supplier_and_stage(self):
        self.controller.config["aihub_automation"]["model"] = "gpt-6.2-sol"
        self.controller.client = Mock(cached_data={"available_reference_models": ["gpt-6.2-sol"]})
        self.controller.client.get_excluded_providers.return_value = []
        gallery = ManualIQGallery(self.controller)
        gallery.set_provider({'group_id': 1, 'code': 'example'})

        def start(*, manual, manual_group_id, probe_items, probe_model):
            self.assertTrue(manual)
            self.assertEqual(probe_items, ["fingerprint", "map", "skeleton"])
            self.assertEqual(probe_model, "gpt-6.2-sol")
            self.controller.manual_group_id = manual_group_id
            self.controller.task = object()
            self.controller.updated.emit({"message": "正在检测，请稍候"})
            return True

        self.controller.tick = start
        gallery.detect_button.click()
        self.assertEqual(gallery.detect_button.text(), "检测中…")
        self.controller.updated.emit({"message": "正在检测 example · 已返回 2/2 题"})
        self.assertEqual(gallery.detect_button.text(), "检测中 · 2/2 题")
        self.controller.updated.emit({"message": "正在复核 example · 已返回 2/2 题"})
        self.assertEqual(gallery.detect_button.text(), "正在看图复核…")
        gallery.set_provider({'group_id': 2, 'code': 'other'})
        self.assertEqual(gallery.detect_button.text(), "排队检测")
        self.assertTrue(gallery.detect_button.isEnabled())
        self.controller.manual_detection_finished.emit(1, "本轮绘图或答案不完整")
        self.assertTrue(gallery.detect_feedback.isHidden())
        gallery.set_provider({'group_id': 1, 'code': 'example'})
        self.controller.task = None
        self.controller.manual_group_id = None
        self.controller.updated.emit({})
        self.controller.manual_detection_finished.emit(1, "本轮绘图或答案不完整")
        self.assertTrue(gallery.detect_button.isEnabled())
        self.assertEqual(gallery.detect_feedback.text(), "本轮绘图或答案不完整")

    def test_new_result_notice_keeps_previous_selection(self):
        old = self.record()
        self.record(seconds=60)
        gallery = ManualIQGallery(self.controller)
        gallery.set_provider({'group_id': 1, 'code': 'example'})
        gallery.history_combo.setCurrentIndex(1)
        self.record(seconds=120)
        self.controller.manual_tests_updated.emit()
        self.assertEqual(gallery.history_combo.currentData(), old)
        self.assertFalse(gallery.new_results.isHidden())
        gallery.new_results.click()
        self.assertEqual(gallery.history_combo.currentIndex(), 0)
        self.assertTrue(gallery.new_results.isHidden())

    def gallery(self):
        gallery = ManualIQGallery(self.controller)
        gallery.resize(740, 140)
        gallery.set_provider({"group_id": 1, "code": "S001-Example"})
        gallery.show()
        self.settle()
        return gallery

    def test_existing_database_migration_preserves_legacy_records(self):
        legacy = Path(self.directory.name) / "legacy.db"
        with closing(sqlite3.connect(legacy)) as connection, connection:
            connection.execute(
                "CREATE TABLE tests(id INTEGER PRIMARY KEY, scope TEXT, group_id INTEGER,"
                "model TEXT, effort TEXT, started REAL, finished REAL, status TEXT, reserved REAL,"
                "prompt TEXT, answer TEXT, expected TEXT, detail TEXT)"
            )
            connection.execute(
                "INSERT INTO tests VALUES(1,?,1,'model','low',1,2,'passed',0.05,"
                "'question','{}','{}','result')", (self.scope,),
            )
        migrated = AutomationStore(legacy)
        self.assertEqual(migrated.record(self.scope, 1)["manual"], 0)
        self.assertEqual(migrated.manual_history(self.scope, 1), [])
        self.assertEqual(len(migrated.history(self.scope)[0]), 1)
        self.assertEqual(AutomationStore(legacy).record(self.scope, 1)["answer"], "{}")

    def test_history_contains_only_completed_manual_rounds_in_scope_and_group(self):
        old = self.record()
        newest = self.record(10, status="failed")
        self.record(20, manual=False)
        self.record(30, finished=False)
        self.record(40, group_id=2)
        foreign = self.record(50, scope="other-account")
        rows = self.store.manual_history(self.scope, 1)
        self.assertEqual([row["id"] for row in rows], [newest, old])
        self.assertNotIn("answer", rows[0])
        self.assertEqual(len(self.store.manual_history(self.scope, 1, limit=1)), 1)
        self.assertIsNone(self.store.record(self.scope, foreign))

    def test_time_model_and_two_original_drawings_are_displayed(self):
        newest = self.record()
        gallery = self.gallery()
        label = gallery.history_combo.currentText()
        self.assertIn(datetime.fromtimestamp(self.started, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"), label)
        self.assertIn("test-model", label)
        self.assertNotIn("gpt-", label)
        self.assertIn("通过", label)
        self.assertEqual(gallery.history_combo.currentData(), newest)
        self.assertEqual([button.name for button in gallery.buttons], [name for name, _, _ in TASKS])
        for button in gallery.buttons:
            self.assertTrue(button.isEnabled())
            self.assertIn("<svg", button.drawing)
            self.assertIn("S001-Example", button.context)
            self.assertGreaterEqual(button.height(), 144)

    def test_legacy_python_delivery_shows_two_cards_and_the_original_failure(self):
        task_result = {"raw_output": "```python\nprint(1)\n```",
                       "error_code": "drawing_format", "error": "未返回可读取的 PNG 或 SVG 图片"}
        self.record(answer=json.dumps({name: task_result for name in ("综合题", "世界地图", "人体骨架")}),
                    status="inconclusive")
        gallery = self.gallery()
        self.assertIn("无法判断", gallery.history_combo.currentText())
        self.assertEqual([button.name for button in gallery.buttons], ["世界地图", "人体骨架"])
        for button in gallery.buttons:
            self.assertIn("旧版已收到绘图代码", button.text())

    def test_preview_captions_are_above_map_and_skeleton_pixels(self):
        for name, drawing in (("世界地图", DRAWING), ("人体骨架", DRAWING.replace("800", "400").replace('height="400"', 'height="800"'))):
            with self.subTest(task=name):
                button = IQDrawingButton(name)
                button.resize(310, 240)
                button.set_result(drawing, "原图", score=86)
                button.show()
                self.settle()
                preview = button.grab().toImage()
                image_top = next(row for row in range(button.height())
                                 if preview.pixelColor(button.width() // 2, row).name() == "#20a060")
                self.assertLess(button.score_label.geometry().bottom(), image_top)
                self.assertIn("86", button.score_label.text())
                self.assertTrue(button.score_label.testAttribute(Qt.WA_TransparentForMouseEvents))
                button.close()

    def test_preview_rerenders_original_at_available_size_and_pixel_ratio(self):
        self.record()
        gallery = self.gallery()
        gallery.resize(1050, 400)
        self.settle()
        large_sizes = [button.icon().actualSize(button.iconSize()) for button in gallery.buttons]
        self.assertTrue(all(size.width() > 250 for size in large_sizes))
        self.assertTrue(all(button.height() > 300 for button in gallery.buttons))
        gallery.resize(740, 200)
        self.settle()
        for button, large in zip(gallery.buttons, large_sizes):
            with self.subTest(task=button.name):
                small = button.icon().actualSize(button.iconSize())
                self.assertLess(small.width(), large.width())
                self.assertLess(small.height(), large.height())
                self.assertGreaterEqual(button.height(), 144)
                self.assertLessEqual(small.width(), button.width())
                self.assertLessEqual(small.height(), button.height() - 30)
                with patch.object(button, "devicePixelRatioF", return_value=2):
                    button._render_preview()
                pixmap = button.icon().pixmap(button.icon().availableSizes()[0])
                self.assertGreaterEqual(pixmap.width(), small.width() * 2 - 2)

    def test_automatic_updates_do_not_reload_or_replace_manual_pictures(self):
        manual = self.record()
        gallery = self.gallery()
        self.controller.store.record = Mock(wraps=self.store.record)
        self.record(10, manual=False)
        self.controller.updated.emit({"iq": "passed"})
        gallery.set_provider({"group_id": 1, "code": "S001-Example", "success_rate": 95})
        self.settle()
        self.assertEqual(gallery.history_combo.currentData(), manual)
        self.controller.store.record.assert_not_called()

    def test_manual_completion_follows_latest_but_keeps_an_older_selection(self):
        oldest = self.record()
        middle = self.record(10)
        gallery = self.gallery()
        self.assertEqual(gallery.history_combo.currentData(), middle)
        latest = self.record(20)
        self.controller.manual_tests_updated.emit()
        self.assertEqual(gallery.history_combo.currentData(), latest)
        gallery.history_combo.setCurrentIndex(gallery.history_combo.findData(oldest))
        newest = self.record(30)
        self.controller.manual_tests_updated.emit()
        self.assertEqual(gallery.history_combo.currentData(), oldest)
        gallery.history_combo.setCurrentIndex(0)
        self.assertEqual(gallery.history_combo.currentData(), newest)

    def test_provider_and_key_scope_changes_clear_stale_images(self):
        self.record()
        second = self.record(10, group_id=2)
        gallery = self.gallery()
        gallery.set_provider({"group_id": 2, "code": "S002-Example"})
        self.settle()
        self.assertEqual(gallery.history_combo.currentData(), second)
        self.assertIn("S002-Example", gallery.buttons[0].context)
        self.controller.config["aihub_automation"]["key_id"] = "20"
        self.controller.configuration_changed.emit()
        self.assertFalse(gallery.history_combo.isEnabled())
        self.assertTrue(all(not button.drawing for button in gallery.buttons))
        gallery.set_provider({})
        self.assertIsNone(gallery.group_id)

    def test_raw_output_and_missing_or_corrupt_results_are_handled(self):
        answer = json.dumps({
            "综合题": {"raw_output": "21\n" + DRAWING},
            "世界地图": {"svg": "invalid drawing"},
            "人体骨架": {"error": "请求失败"},
        })
        self.record(answer=answer, status="inconclusive")
        gallery = self.gallery()
        self.assertFalse(hasattr(gallery, "legacy_button"))
        self.assertIn("保存的图片无法读取", gallery.buttons[0].text())
        self.assertIn("请求失败", gallery.buttons[1].text())
        self.record(10, answer="{broken")
        self.controller.manual_tests_updated.emit()
        self.settle()
        self.assertTrue(all(not button.isEnabled() for button in gallery.buttons))
        self.assertIn("记录无法读取", gallery.buttons[0].text())

    def test_slow_picture_read_keeps_ui_responsive_and_discards_previous_provider(self):
        self.record()
        self.record(10, group_id=2)
        entered, release = threading.Event(), threading.Event()
        original = self.store.record

        def read(scope, test_id):
            entered.set()
            release.wait(2)
            return original(scope, test_id)

        self.store.record = Mock(side_effect=read)
        gallery = ManualIQGallery(self.controller)
        try:
            gallery.set_provider({"group_id": 1, "code": "First"})
            self.assertTrue(entered.wait(1))
            gallery.set_provider({"group_id": 2, "code": "Second"})
            self.assertTrue(all(not button.drawing for button in gallery.buttons))
            self.assertTrue(gallery.detect_button.isEnabled())
            release.set()
            self.settle()
            self.assertIn("Second", gallery.buttons[0].context)
            self.assertEqual(self.store.record.call_count, 2)
        finally:
            release.set()
            self.settle()

    def test_picture_read_discards_changed_account_without_refresh_signal(self):
        self.record()
        entered, release = threading.Event(), threading.Event()
        original = self.store.record

        def read(scope, test_id):
            entered.set()
            release.wait(2)
            return original(scope, test_id)

        self.store.record = Mock(side_effect=read)
        gallery = ManualIQGallery(self.controller)
        try:
            gallery.set_provider({"group_id": 1, "code": "First"})
            self.assertTrue(entered.wait(1))
            self.controller.config["aihub_automation"]["key_id"] = "other"
            release.set()
            self.settle()
            self.assertFalse(gallery.history_combo.isEnabled())
            self.assertTrue(all(not button.drawing for button in gallery.buttons))
        finally:
            release.set()
            self.settle()

    def test_closed_gallery_disconnects_pending_picture_completion(self):
        self.record()
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        original = self.store.record

        def read(scope, test_id):
            entered.set()
            release.wait(2)
            try:
                return original(scope, test_id)
            finally:
                finished.set()

        self.store.record = Mock(side_effect=read)
        gallery = ManualIQGallery(self.controller)
        try:
            gallery.set_provider({"group_id": 1, "code": "First"})
            self.assertTrue(entered.wait(1))
            gallery.close()
            gallery.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            self.assertTrue(sip.isdeleted(gallery))
        finally:
            release.set()
            self.assertTrue(finished.wait(3))
            QTest.qWait(30)

    def test_each_picture_opens_original_and_plain_wheel_zooms(self):
        self.record()
        gallery = self.gallery()
        for button in gallery.buttons:
            with self.subTest(task=button.name):
                QTest.mouseClick(button, Qt.LeftButton)
                self.settle()
                viewers = gallery.findChildren(DrawingViewer)
                self.assertEqual(len(viewers), 1)
                viewer = viewers[0]
                self.assertTrue(viewer.isVisible())
                self.assertEqual(viewer.native_size.width(), 800)
                self.assertIn(button.context, viewer.windowTitle())
                viewport = viewer.scroll_area.viewport()
                old_zoom = viewer.zoom
                wheel = QWheelEvent(
                    QPointF(40, 40), QPointF(viewport.mapToGlobal(QPoint(40, 40))),
                    QPoint(), QPoint(0, 120), Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
                )
                QApplication.sendEvent(viewport, wheel)
                self.assertGreater(viewer.zoom, old_zoom)
                viewer.close()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                self.assertTrue(sip.isdeleted(viewer))

    def test_timeline_entry_points_and_four_day_layout(self):
        self.record()
        latest_id = self.record(10, single_task="世界地图", answer=json.dumps({
            "世界地图": {"svg": DRAWING, "score": 90, "status": "passed"},
        }))
        provider = {"group_id": 1, "code": "S001-Example", "public_detail": "Example provider"}
        client = Mock()
        client.cached_data = {"all_providers": [provider]}
        client.get_excluded_providers.return_value = []
        client.get_featured_providers.return_value = []
        client.get_provider_timeline_data.return_value = {
            "provider": provider, "slots_per_day": 48,
            "daily_rows": [{"display_label": f"11-{30 - day}", "slots": []} for day in range(7)],
        }
        for explicit in (False, True):
            with self.subTest(explicit_controller=explicit):
                parent = QWidget()
                parent.aihub_automation = self.controller
                dialog = AIHubHistoryDialog(
                    client, initial_code=provider["code"], parent=parent,
                    automation=self.controller if explicit else None,
                )
                dialog.show()
                self.settle()
                self.assertIs(dialog.iq_gallery.controller, self.controller)
                self.assertEqual(dialog.iq_gallery.history_combo.currentData(), latest_id)
                self.assertTrue(all(button.isEnabled() for button in dialog.iq_gallery.buttons))
                self.assertIn("本轮 · 来源", dialog.iq_gallery.buttons[0].text())
                self.assertIn("历史补显 · 来源", dialog.iq_gallery.buttons[1].text())
                dialog.resize(1080, 860)
                self.settle()
                scroll = dialog.timeline_scroll
                four_days = dialog.canvas.header_height + 4 * (
                    dialog.canvas.cell_height_dual + dialog.canvas.row_padding
                )
                self.assertGreaterEqual(scroll.viewport().height(), four_days)
                self.assertGreater(dialog.iq_gallery.height(), 240)
                self.assertLessEqual(dialog.iq_gallery.geometry().bottom(), dialog.height())
                gallery = dialog.iq_gallery
                dialog.close()
                dialog.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                self.assertTrue(sip.isdeleted(gallery))
                self.controller.manual_tests_updated.emit()
                client.fetch_data.assert_not_called()
                client.get_provider_history_images.assert_not_called()

    def test_linked_scan_summary_keeps_details_and_images_without_outer_scroll(self):
        run_id = self.store.start_run(
            self.scope, {"id": 20, "name": "自动", "group_id": 1},
            {"id": 10, "name": "测试", "group_id": 2}, self.started,
        )
        self.record(run_id=run_id)
        for index in range(8):
            self.store.log_switch(
                self.scope, index + 2, index + 3, "confirmed", "按展示排名检测候选",
                self.started + index, key_id="10", run_id=run_id,
                key_role="test", key_name="测试",
            )
        self.store.finish_run(
            self.scope, run_id, [{"id": 20, "group_id": 1}, {"id": 10, "group_id": 10}],
            {"main": "观察模式", "test": "已选择通过分组"}, self.started + 10,
        )
        provider = {"group_id": 1, "code": "S001-Example"}
        client = Mock(cached_data={"all_providers": [provider]})
        client.get_excluded_providers.return_value = []
        client.get_featured_providers.return_value = []
        client.get_provider_timeline_data.return_value = {
            "provider": provider, "daily_rows": [], "slots_per_day": 48,
        }
        with patch("ui.display_geometry.display_work_area", return_value=QRect(0, 0, 1080, 680)):
            dialog = AIHubHistoryDialog(client, provider["code"], automation=self.controller)
            dialog.show()
            self.settle()
            gallery = dialog.iq_gallery
            self.assertTrue(gallery.routing_summary.isVisible())
            self.assertIn("观察模式", gallery.routing_summary.toolTip())
            self.assertTrue(all(button.height() >= 240 for button in gallery.buttons))
            self.assertEqual(dialog.content_scroll.verticalScrollBar().maximum(), 0)
            gallery.routing_summary.click()
            self.settle()
            details = next(widget for widget in self.app.topLevelWidgets()
                           if widget.windowTitle() == "巡检记录" and widget.isVisible())
            self.assertIn("观察模式", details.findChild(QTextBrowser).toPlainText())
            details.close()
            center = gallery.buttons[0].mapTo(
                dialog.content_scroll.viewport(), gallery.buttons[0].rect().center())
            self.assertTrue(dialog.content_scroll.viewport().rect().contains(center))

    def test_history_fits_short_remote_desktop_and_keeps_controls_accessible(self):
        self.record()
        provider = {"group_id": 1, "code": "S001-Example"}
        client = Mock(cached_data={"all_providers": [provider]})
        client.get_excluded_providers.return_value = []
        client.get_featured_providers.return_value = []
        client.get_provider_timeline_data.return_value = {
            "provider": provider, "daily_rows": [], "slots_per_day": 48,
        }
        large_area = QRect(8, 8, 1264, 884)
        with patch("ui.display_geometry.display_work_area", return_value=large_area) as work_area:
            dialog = AIHubHistoryDialog(client, provider["code"], automation=self.controller)
            dialog.show()
            self.settle()
            dialog.resize(1050, 830)
            preferred_size = dialog.size()
            tall_height = dialog.iq_gallery.buttons[0].height()
            self.assertGreater(tall_height, 240)
            self.assertTrue(dialog.isSizeGripEnabled())
            for available in (QRect(8, 8, 1008, 584), QRect(8, 8, 784, 464)):
                with self.subTest(available=available):
                    work_area.return_value = available
                    dialog.move(1800, 1000)
                    dialog.windowHandle().screen().availableGeometryChanged.emit(available)
                    QTest.qWait(300)
                    self.assertTrue(available.contains(dialog.frameGeometry()))
                    self.assertTrue(all(button.height() >= 144 for button in dialog.iq_gallery.buttons))
                    self.assertLess(dialog.iq_gallery.buttons[0].height(), tall_height)
                    scroll = dialog.content_scroll
                    self.assertEqual(scroll.verticalScrollBar().maximum(), 0)
                    self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
                    controls = (*dialog.iq_gallery.buttons, dialog.iq_gallery.detect_button,
                                *dialog.content_scroll.widget().findChildren(QPushButton))
                    for target in controls:
                        scroll.ensureWidgetVisible(target, 0, 0)
                        self.app.processEvents()
                        center = target.mapTo(scroll.viewport(), target.rect().center())
                        self.assertTrue(scroll.viewport().rect().contains(center))
                    self.assertTrue(dialog.iq_gallery.detect_button.isEnabled())
            work_area.return_value = large_area
            dialog.windowHandle().screen().logicalDotsPerInchChanged.emit(120)
            QTest.qWait(300)
            self.assertEqual(dialog.size(), preferred_size)
            self.assertTrue(large_area.contains(dialog.frameGeometry()))
            dialog.close()

    def test_slow_timeline_read_discards_stale_provider_and_closed_window(self):
        providers = [{"code": "First"}, {"code": "Second"}]
        client = Mock()
        client.cached_data = {"all_providers": providers}
        client.get_excluded_providers.return_value = []
        client.get_featured_providers.return_value = []
        entered, release = threading.Event(), threading.Event()

        def read(code, days, granularity):
            if code == "First":
                entered.set()
                release.wait(2)
            return {"provider": {"code": code}, "daily_rows": [], "slots_per_day": 48,
                    "history_warning": "读取异常 <retry>"}

        client.get_provider_timeline_data.side_effect = read
        dialog = AIHubHistoryDialog(client, "First", automation=self.controller)
        try:
            self.assertTrue(entered.wait(1))
            dialog.current_code = "Second"
            dialog.load_data()
            self.assertFalse(dialog.canvas.timeline_data)
            release.set()
            deadline = time.monotonic() + 2
            while dialog._timeline_task is not None and time.monotonic() < deadline:
                QTest.qWait(10)
            self.assertIsNone(dialog._timeline_task)
            self.assertEqual(dialog.canvas.timeline_data.get("provider", {}).get("code"), "Second",
                             (dialog.lbl_banner_info.text(), client.get_provider_timeline_data.call_args_list,
                              dialog._timeline_closed))
            self.assertIn("&lt;retry&gt;", dialog.lbl_banner_info.text())
            dialog.close()
            dialog._timeline_loaded(dialog._timeline_generation, {}, "")
            self.assertEqual(dialog.canvas.timeline_data["provider"]["code"], "Second")
        finally:
            release.set()
            dialog.close()


if __name__ == "__main__":
    unittest.main()
