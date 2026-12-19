import json
import os
import unittest
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.aihub_quality import single_task_name
from core.aihub_quality import TASKS
from core.aihub_automation import options
from core.aihub_visual_review import aggregate_results, score_assessment
from core.iq_result_summary import result_summary
from tests import test_key_roles
from ui.iq_scores import comparison_text, scores_html


class SingleTaskCompatibilityTests(unittest.TestCase):
    def evidence(self, task="世界地图", score=75, status="passed", reason="可见证据"):
        return {
            "_review": {"single_task": task},
            task: {
                "image_available": True,
                "score": score,
                "status": status,
                "reason": reason,
            },
        }

    def test_single_task_name_accepts_only_supported_task_names(self):
        self.assertEqual(single_task_name({"single_task": "世界地图"}), "世界地图")
        self.assertEqual(single_task_name({"single_task": "人体骨架"}), "人体骨架")
        self.assertIsNone(single_task_name({"single_task": "综合题"}))
        self.assertIsNone(single_task_name({"single_task": ""}))

    def test_single_map_uses_map_threshold_and_marks_other_task_unmeasured(self):
        assessment = score_assessment(self.evidence(score=75), 80, True)
        self.assertEqual(score_assessment(self.evidence(score=75), 80, True, map_threshold=75.1)["status"], "failed")

        self.assertEqual(assessment["status"], "passed")
        self.assertEqual(assessment["tasks"]["世界地图"]["status"], "passed")
        self.assertEqual(assessment["tasks"]["人体骨架"],
                         {"status": "not_tested", "reason": "本轮未测"})

        below = score_assessment(self.evidence(score=74.999), 80, True)
        self.assertEqual(below["status"], "failed")

    def test_single_skeleton_uses_configured_threshold(self):
        evidence = self.evidence("人体骨架", score=80)
        self.assertEqual(score_assessment(evidence, 80, True)["status"], "passed")
        self.assertEqual(score_assessment(evidence, 80.001, True)["status"], "failed")

    def test_single_task_without_valid_evidence_is_inconclusive(self):
        evidence = self.evidence(score=None, status="inconclusive", reason="缺少评分")
        evidence["世界地图"]["image_available"] = False
        assessment = score_assessment(evidence, 80, True)

        self.assertEqual(assessment["status"], "inconclusive")
        self.assertEqual(aggregate_results(evidence), "inconclusive")

    def test_dual_task_legacy_logic_is_unchanged(self):
        results = {
            "世界地图": {"image_available": True, "score": 75,
                       "status": "passed", "reason": "证据"},
            "人体骨架": {"image_available": True, "score": 80,
                       "status": "passed", "reason": "证据"},
        }
        self.assertEqual(score_assessment(results, 80, True)["status"], "passed")
        self.assertEqual(aggregate_results(results), "passed")

    def test_summary_preserves_single_task_for_archived_records(self):
        answer = json.dumps({
            "世界地图": {"score": 75, "status": "passed", "reason": "证据"},
            "_review": {"status": "completed", "single_task": "世界地图"},
        }, ensure_ascii=False)

        summary = result_summary(answer)
        self.assertEqual(summary["_review"]["single_task"], "世界地图")
        self.assertNotIn("single_task", result_summary("{}"))

    def test_history_display_explains_unmeasured_task(self):
        record = {
            "expected": json.dumps({"single_task": "世界地图"}, ensure_ascii=False),
            "status": "passed",
            "score_evidence": {
                "世界地图": {"score": 75, "image_available": True,
                           "status": "passed", "reason": "证据"},
                "人体骨架": {"image_available": False},
            },
            "scores": {"世界地图": 75},
            "score_review_completed": True,
        }

        self.assertIn("人体骨架 本轮未测", scores_html(record))
        self.assertIn("世界地图 ≥ 75 分即通过", comparison_text(record, 80))
        self.assertIn("人体骨架 本轮未测", comparison_text(record, 80))


class SingleTaskBenchmarkInvocationTests(unittest.TestCase):
    def setUp(self):
        test_key_roles.KeyRoleTests.setUp(self)
        self.addCleanup(self.engine.close)

    def test_benchmark_generates_reviews_and_reports_only_selected_task(self):
        self.engine._account(self.config, options(self.config))
        for task in ("世界地图", "人体骨架"):
            with self.subTest(task=task):
                self.settings["single_task"] = task
                self.probe.reset_mock()
                self.probe.return_value = test_key_roles.SVG
                reviewed = []
                partial = []

                def review(settings, key, results):
                    reviewed.append(results)
                    return {task: {"score": 90, "status": "passed", "reason": "fixture reviewed"}}

                self.engine.reviewer = review
                results, outcome, _ = self.engine._run_benchmark(
                    options({"aihub_automation": self.settings}), self.api.keys()[0],
                    lambda: False, lambda value: partial.append(json.loads(json.dumps(value))))

                self.assertEqual(self.probe.call_count, 1)
                self.assertEqual(set(results), {"_review", task})
                self.assertEqual(results["_review"]["single_task"], task)
                self.assertEqual(outcome, "passed")
                self.assertEqual(set(reviewed[0]), {"_review", task})
                self.assertTrue(partial)
                self.assertEqual(set(partial[-1]), {"_review", task})


if __name__ == "__main__":
    unittest.main()
