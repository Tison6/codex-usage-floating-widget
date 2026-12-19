"""Numeric calibration follows real benchmark and history entry points offline."""

import copy
import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from core.aihub_automation import AutomationEngine, ProbeError, options, quality_expected
from core.aihub_quality import HISTORY_TASK_NAMES, TASKS
from core.aihub_visual_review import REVIEW_VERSION, SCORE_POLICY_VERSION, score_assessment
from core.config_manager import ConfigManager
from core.history_storage import HistoryStorage
from core.iq_history_review import preview_record
from tests import test_key_roles
from ui.iq_scores import comparison_text, record_status, score_color
from ui.aihub_automation import AutomationController, AutomationSettingsDialog, AutomationStatusDialog


class ScoreThresholdTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        test_key_roles.KeyRoleTests.setUp(self)
        self.addCleanup(self.engine.close)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network request"))
        network.start()
        self.addCleanup(network.stop)
        self.probe.side_effect = None
        self.probe.return_value = "21\n" + test_key_roles.SVG
        self.settings["score_threshold"] = 75
        self.scores = {name: 75 for name, _, _ in TASKS}
        self.statuses = {name: "passed" for name, _, _ in TASKS}
        self.engine.reviewer = self.review

    def review(self, settings, key, results):
        return {name: {"score": self.scores[name], "status": self.statuses[name], "reason": "visible evidence"}
                for name, _, _ in TASKS}

    def benchmark(self):
        self.engine._account(self.config, options(self.config))
        key = self.api.keys()[0]
        return self.engine._run_benchmark(options(self.config), key, lambda: False)

    def saved_benchmark(self):
        results, outcome, detail = self.benchmark()
        now = time.time()
        test_id = self.store.reserve(self.scope, 1, self.settings, "questions",
                                     quality_expected(self.settings), now, manual=True)
        self.store.finish(test_id, outcome, json.dumps(results), detail, now + 1)
        return test_id

    def test_initial_suggestion_and_configurable_threshold(self):
        self.assertEqual(options({})["score_threshold"], 80)
        self.assertEqual(options({})["map_score_threshold"], 75)
        self.settings["score_threshold"] = 82.5
        self.assertEqual(options(self.config)["score_threshold"], 82.5)
        for invalid in (True, None, "75", -1, 101, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                options({"aihub_automation": {"map_score_threshold": invalid}})
            with self.subTest(value=str(invalid)), self.assertRaises(ValueError):
                options({"aihub_automation": {"score_threshold": invalid}})

    def test_boundary_includes_75_and_every_task_must_reach_it(self):
        self.assertEqual(self.benchmark()[1], "passed")
        for name, _, _ in TASKS:
            with self.subTest(task=name):
                self.scores[name] = 74.999
                self.assertEqual(self.benchmark()[1], "failed")
                self.scores[name] = 75
        self.settings["score_threshold"] = 75.1
        self.assertEqual(self.benchmark()[1], "failed")

    def test_numeric_result_preserves_independent_text_verdict(self):
        self.statuses = {name: "partial" for name, _, _ in TASKS}
        results, outcome, _ = self.benchmark()
        self.assertEqual(outcome, "passed")
        self.assertEqual(results["_review"]["text_outcome"], "partial")
        self.assertEqual(results["世界地图"]["status"], "partial")
        self.assertEqual(results["世界地图"]["score"], 75)

    def test_legacy_wrong_answer_always_fails_even_at_zero_threshold(self):
        legacy = {"综合题": {"number": 20, "image_available": True}}
        self.assertEqual(score_assessment(legacy, 0, False)["status"], "failed")

    def test_no_readable_images_never_pass(self):
        for response in ("21", "21\n<svg/>"):
            with self.subTest(response=response):
                self.probe.return_value = response
                self.assertEqual(self.benchmark()[1], "inconclusive")

    def test_injected_reviewer_cannot_omit_numeric_scores(self):
        self.engine.reviewer = lambda *args: {
            name: {"status": "passed", "reason": "visible evidence"} for name, _, _ in TASKS}
        results, outcome, _ = self.benchmark()
        self.assertEqual(outcome, "inconclusive")
        self.assertIn("缺少分数", results["_review"]["error"])

    def test_uncertain_review_cannot_pass(self):
        self.engine.reviewer = Mock(side_effect=ValueError("review failed"))
        self.assertEqual(self.benchmark()[1], "inconclusive")
        self.engine.reviewer = self.review
        self.statuses["世界地图"] = "inconclusive"
        self.assertEqual(self.benchmark()[1], "partial")
        self.scores["人体骨架"] = 74
        self.assertEqual(self.benchmark()[1], "failed")

    def test_network_response_parser_uses_the_same_threshold(self):
        self.engine.reviewer = None
        self.scores["人体骨架"] = 74
        payload = json.dumps(self.review(None, None, None))
        self.probe.side_effect = [test_key_roles.SVG] * len(TASKS) + [payload]
        results, outcome, _ = self.benchmark()
        self.assertEqual(outcome, "failed")
        self.assertEqual(results["人体骨架"]["score"], 74)
        self.assertEqual(self.probe.call_count, len(TASKS) + 1)
        self.assertIsInstance(self.probe.call_args.args[3], list)

    def test_history_previews_are_read_only_and_preserve_original_fields(self):
        test_id = self.saved_benchmark()
        with self.store.connect() as connection:
            before = tuple(connection.execute("SELECT * FROM tests WHERE id=?", (test_id,)).fetchone())
        full = self.store.record(self.scope, test_id)
        summaries = self.store.provider_history(self.scope, 1)
        for record in (full, summaries[0]):
            self.assertEqual(record_status(record, 75), "passed")
            self.assertEqual(record_status(record, 75.1), "failed")
            self.assertEqual(preview_record(record, 75.1)["status"], "passed")
            self.assertIn("原检测 通过", comparison_text(record, 75.1))
        with self.store.connect() as connection:
            after = tuple(connection.execute("SELECT * FROM tests WHERE id=?", (test_id,)).fetchone())
        self.assertEqual(before, after)
        self.assertEqual(json.loads(full["answer"])["世界地图"]["reason"], "visible evidence")
        self.assertNotIn("answer", summaries[0])

    def test_rereview_keeps_original_and_scored_text_and_times(self):
        test_id = self.saved_benchmark()
        now = time.time()
        verdicts = {name: {"status": "partial", "score": 80, "reason": "new visible evidence"}
                    for name, _, _ in TASKS}
        with self.store.connect() as connection:
            connection.execute(
                "INSERT INTO iq_reviews(test_id,scope,version,started,finished,state,verdicts,outcome,detail,model,reserved) "
                "VALUES(?,?,?,?,?,'completed',?,?,?,'fixture',0)",
                (test_id, self.scope, REVIEW_VERSION, now, now + 1, json.dumps(verdicts), "partial", "review detail"))
        full = self.store.record(self.scope, test_id)
        self.assertEqual(full["review_status"], "partial")
        self.assertEqual(full["status"], "passed")
        self.assertEqual(full["reviewed_at"], now + 1)
        self.assertEqual(record_status(full, 80), "passed")
        self.assertEqual(record_status(full, 81), "failed")
        item = json.loads(full["answer"])["世界地图"]
        self.assertEqual((item["original_status"], item["original_score"], item["original_reason"]),
                         ("passed", 75, "visible evidence"))
        self.assertEqual((item["status"], item["score"], item["reason"]),
                         ("partial", 80, "new visible evidence"))

    def test_two_scored_tasks_can_pass_when_the_third_lacks_evidence(self):
        for omit in ("score", "number", "svg"):
            results, _, _ = self.benchmark()
            results["综合题"] = {**results["世界地图"], "number": 21}
            results["综合题"].pop(omit)
            now = time.time()
            test_id = self.store.reserve(self.scope, 1, self.settings, "q", {}, now)
            self.store.finish(test_id, "passed", json.dumps(results), "legacy", now)
            record = self.store.record(self.scope, test_id)
            self.assertEqual(record_status(record, 0), "passed")

    def test_map_and_skeleton_use_separate_inclusive_thresholds(self):
        self.settings["score_threshold"] = 80
        self.scores = {"世界地图": 75, "人体骨架": 80}
        self.assertEqual(self.benchmark()[1], "passed")
        for name, boundary in self.scores.items():
            with self.subTest(task=name):
                self.scores[name] = boundary - 0.001
                self.assertEqual(self.benchmark()[1], "failed")
                self.scores[name] = boundary

    def test_map_threshold_controls_live_grading_and_rejects_old_routing_evidence(self):
        original = options(self.config)
        expected = json.dumps(quality_expected(original))
        self.assertIn('"map_score_threshold": 75,', expected)
        evidence = {"finished": time.time(), "expected": expected}
        self.settings["map_score_threshold"] = 75.5
        changed = options(self.config)
        results, outcome, _ = self.benchmark()
        self.assertEqual(results["_review"]["map_score_threshold"], 75.5)
        self.assertEqual(outcome, "failed")
        self.assertFalse(self.engine._fresh_standby(evidence, changed, time.time()))
        self.assertFalse(self.engine._fresh_evidence(evidence, changed, 6, time.time()))
        self.scores["世界地图"] = 75.5
        self.assertEqual(self.benchmark()[1], "passed")
        self.settings["map_score_threshold"] = 70
        self.scores["世界地图"] = 70
        self.assertEqual(self.benchmark()[1], "passed")

    def test_one_returned_task_is_reviewed_and_partially_passes(self):
        self.settings["score_threshold"] = 80
        self.engine.reviewer = None
        for missing, _, missing_prompt in TASKS:
            with self.subTest(missing=missing):
                requested = []

                def respond(base, secret, settings, prompt):
                    if isinstance(prompt, list):
                        requested.extend(json.loads(prompt[-1]["text"].split("\n")[-1]))
                        return json.dumps({name: {"score": 80, "status": "passed", "reason": "visible evidence"}
                                           for name in requested})
                    if prompt.startswith(missing_prompt):
                        raise ProbeError("upstream_error", code="upstream_error")
                    return "21\n" + test_key_roles.SVG

                self.probe.side_effect = respond
                results, outcome, _ = self.benchmark()
                self.assertEqual(outcome, "partial")
                self.assertEqual(requested, [name for name, _, _ in TASKS if name != missing])
                self.assertEqual(results["_review"]["tasks"], requested)
                self.assertEqual(results["_review"]["status"], "completed")
                self.assertEqual(results[missing]["error_code"], "upstream_error")
                self.assertTrue(all(results[name]["score"] == 80 for name in requested))

    def test_failure_veto_precedes_missing_task_and_minimum_two_rule(self):
        evidence = {name: {"number": 21 if name == "综合题" else None,
                           "image_available": True, "score": 80, "status": "passed", "reason": "evidence"}
                    for name in HISTORY_TASK_NAMES}
        evidence.pop("人体骨架")
        self.assertEqual(score_assessment(evidence, 80, True)["status"], "passed")
        evidence["世界地图"]["score"] = 74
        self.assertEqual(score_assessment(evidence, 80, True)["status"], "failed")
        evidence.pop("世界地图")
        self.assertEqual(score_assessment(evidence, 80, True)["status"], "inconclusive")
        evidence["综合题"]["score"] = 79
        self.assertEqual(score_assessment(evidence, 80, True)["status"], "failed")
        evidence["综合题"]["number"] = 20
        self.assertEqual(score_assessment(evidence, 0, False)["status"], "failed")

    def test_single_returned_image_is_scored_and_failure_is_preserved(self):
        self.settings["score_threshold"] = 80
        self.engine.reviewer = lambda settings, key, results: {
            "世界地图": {"score": self.scores["世界地图"], "status": "passed", "reason": "evidence"}}

        def respond(base, secret, settings, prompt):
            if prompt.startswith(TASKS[0][2]):
                return test_key_roles.SVG
            raise ProbeError("上游请求失败", code="upstream_error")

        self.probe.side_effect = respond
        self.scores["世界地图"] = 90
        results, outcome, _ = self.benchmark()
        self.assertEqual((outcome, results["世界地图"]["score"]), ("partial", 90))
        self.scores["世界地图"] = 60
        results, outcome, _ = self.benchmark()
        self.assertEqual((outcome, results["世界地图"]["score"]), ("failed", 60))

    def test_new_round_missing_visual_review_never_becomes_passed(self):
        self.engine.reviewer = Mock(side_effect=ProbeError("review unavailable"))
        results, outcome, _ = self.benchmark()
        self.assertEqual(outcome, "inconclusive")
        self.assertNotIn("综合题", results)
        self.engine.reviewer.assert_called_once()

    def test_old_aggregation_policy_cannot_supply_fresh_routing_evidence(self):
        expected = quality_expected(self.settings)
        self.assertEqual(expected["score_policy"], SCORE_POLICY_VERSION)
        expected["score_policy"] = "numeric-threshold-v1"
        self.assertFalse(self.engine._fresh_evidence(
            {"finished": time.time(), "expected": json.dumps(expected)}, self.settings, 6, time.time()))

    def test_shared_asset_summaries_and_missing_assets_fail_closed(self):
        self.probe.return_value = "21\n" + test_key_roles.SVG.replace("</svg>", "<text>" + "x" * 600 + "</text></svg>")
        test_id = self.saved_benchmark()
        summary = self.store.provider_history(self.scope, 1)[0]
        self.assertEqual(record_status(summary, 75), "passed")
        with self.store.connect() as connection:
            connection.execute("DELETE FROM iq_assets")
        summary = self.store.provider_history(self.scope, 1)[0]
        self.assertEqual(record_status(summary, 0), "inconclusive")

    def test_threshold_changes_cache_routing_and_decision_identity(self):
        settings = options(self.config)
        keys = self.api.keys()
        identity = self.engine._routing_identity(settings, keys[1], keys[0])
        changed = {**settings, "score_threshold": 80}
        self.assertNotEqual(identity, self.engine._routing_identity(changed, keys[1], keys[0]))
        self.assertNotEqual(quality_expected(settings), quality_expected(changed))
        self.assertNotEqual(self.engine._observation_configuration(settings),
                            self.engine._observation_configuration(changed))
        evidence = {"finished": time.time(), "expected": json.dumps(quality_expected(settings))}
        self.assertFalse(self.engine._fresh_evidence(evidence, changed, 6, time.time()))

    def test_threshold_change_retests_pending_candidate_before_switching(self):
        self.settings.update(mode="automatic", score_threshold=75)

        def review(settings, key, results):
            score = 40 if key["group_id"] == 3 else 80
            return {name: {"score": score, "status": "passed", "reason": "visible evidence"}
                    for name, _, _ in TASKS}

        self.engine.reviewer = review
        self.snapshot["fetched_at"] = time.time()
        paused = False

        def pause_before_write(status):
            nonlocal paused
            if (status.get("decision") or {}).get("action") == "switch":
                paused = True

        first = self.engine.tick(self.config, self.snapshot, manual=True,
                                 progress=pause_before_write, cancelled=lambda: paused)
        candidate = copy.deepcopy(self.store.state(self.scope)["routing_candidate"])
        self.assertEqual(first["decision"]["score_threshold"], 75)
        self.settings["score_threshold"] = 85
        self.probe.reset_mock()
        second = test_key_roles.KeyRoleTests.tick(self)
        self.assertGreater(self.probe.call_count, 0)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))
        tests, _ = self.store.history(self.scope, summary=True)
        self.assertNotEqual(tests[0]["id"], candidate["evidence"]["id"])
        self.assertEqual(json.loads(tests[0]["expected"])["score_threshold"], 85)
        self.assertEqual(second["decision"]["score_threshold"], 85)

    def test_threshold_change_during_benchmark_stops_promotion(self):
        self.settings["mode"] = "automatic"
        review = self.engine.reviewer

        def change_threshold(*args):
            self.settings["score_threshold"] = 95
            return review(*args)

        self.engine.reviewer = change_threshold
        result = test_key_roles.KeyRoleTests.tick(self)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotEqual(result["iq"], "passed")

    def test_score_colors_progress_from_red_to_green(self):
        self.assertEqual(score_color(0), "#f87171")
        self.assertEqual(score_color(100), "#4ade80")
        self.assertEqual(score_color(None), "#94a3b8")
        self.assertNotEqual(score_color(74), score_color(75))

    def test_settings_save_adjustable_suggestion_to_temporary_config(self):
        config = ConfigManager(str(self.store.path.parent))
        config.config["aihub_automation"] = {"enabled": False, "score_threshold": 75}
        with patch("ui.aihub_automation.CCUsageSource.providers", return_value=[]), \
                patch("ui.aihub_automation.read_password", return_value=""), \
                patch("ui.aihub_automation.save_password", side_effect=AssertionError("Unexpected credential write")):
            dialog = AutomationSettingsDialog(config)
            self.addCleanup(dialog.deleteLater)
            self.assertIn("初始建议80分，可调整", dialog.score_threshold.toolTip())
            self.assertEqual(dialog.map_score_threshold.value(), 75)
            dialog.map_score_threshold.setValue(71.5)
            dialog.score_threshold.setValue(82.5)
            dialog.save()
            self.assertEqual(config.get("aihub_automation")["score_threshold"], 82.5)
            reloaded = ConfigManager(str(self.store.path.parent))
            self.assertEqual(options(reloaded)["score_threshold"], 82.5)
            self.assertEqual(options(reloaded)["map_score_threshold"], 71.5)

    def test_history_control_previews_without_saving_detection_threshold(self):
        self.saved_benchmark()
        config = ConfigManager(str(self.store.path.parent))
        config.config.update(copy.deepcopy(self.config))
        controller = AutomationController(config, Mock())
        controller.stop()
        controller.store = self.store
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            self.addCleanup(dialog.deleteLater)
            self.addCleanup(dialog.close)
            task = dialog.task
            task.completed.emit(task.work(), "")
            record_task = dialog.record_task
            record_task.completed.emit(record_task.work(), "")
            self.assertIn("地图 ≥ 75 分 · 骨架 ≥ 75 分", dialog.threshold_summary.text())
            self.assertIn("通过 1 轮", dialog.threshold_summary.text())
            self.assertIn("原检测 通过", dialog.record_details.toPlainText())
            dialog.preview_map_threshold.setValue(75.5)
            self.assertIn("通过 0 轮", dialog.threshold_summary.text())
            self.assertIn("地图 ≥ 75.5 分", dialog.record_details.toPlainText())
            self.assertEqual(options(config)["map_score_threshold"], 75)
            dialog.preview_map_threshold.setValue(75)
            dialog.preview_threshold.setValue(76)
            self.assertIn("通过 0 轮", dialog.threshold_summary.text())
            self.assertIn("未通过", dialog.rounds.currentText())
            self.assertIn("原检测 通过", dialog.record_details.toPlainText())
            self.assertEqual(options(config)["score_threshold"], 75)
            self.assertIn("<svg", dialog.previews["世界地图"].drawing)

    def test_archived_verdict_and_scores_remain_visible_without_routing_evidence(self):
        self.statuses = {name: "partial" for name, _, _ in TASKS}
        test_id = self.saved_benchmark()
        future = time.time() + 100 * 86400
        storage = HistoryStorage(self.store.path, self.store.path, self.store.path)
        storage.clean(storage.preview("iq", 30, future), threading.Event())
        summaries, _ = self.store.history(self.scope, summary=True)
        records = [self.store.record(self.scope, test_id), summaries[0],
                   self.store.latest(self.scope, 1, self.settings["model"], self.settings["effort"], summary=True)]
        for record in records:
            self.assertTrue(record["manual"])
            self.assertIsNotNone(record["payload_archived_at"])
            self.assertEqual(record_status(record, 95), "passed")
            self.assertEqual(preview_record(record, 0)["threshold_status"], "inconclusive")
            self.assertTrue(all(not item["image_available"] for item in record["score_evidence"].values()))
            self.assertIn("历史结论 通过", comparison_text(record, 95))

        config = ConfigManager(str(self.store.path.parent))
        config.config.update(copy.deepcopy(self.config))
        controller = AutomationController(config, Mock())
        controller.stop()
        controller.store = self.store
        with patch("ui.aihub_automation.BackgroundTask.start"):
            dialog = AutomationStatusDialog(controller)
            self.addCleanup(dialog.deleteLater)
            self.addCleanup(dialog.close)
            task = dialog.task
            task.completed.emit(task.work(), "")
            record_task = dialog.record_task
            record_task.completed.emit(record_task.work(), "")
            dialog.preview_threshold.setValue(95)
            self.assertIn("通过（已归档原结论）", dialog.rounds.currentText())
            self.assertIn("历史结论 通过", dialog.record_details.toPlainText())
            for name, _, _ in TASKS:
                preview = dialog.previews[name]
                self.assertIn("75 分", preview.toPlainText())
                self.assertIn("图片已清理", preview.toPlainText())
                self.assertFalse(preview.drawing)


if __name__ == "__main__":
    unittest.main()
