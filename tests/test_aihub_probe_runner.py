"""Offline contract tests for the scheduled probe runner."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from core.aihub_automation import AutomationEngine, AutomationStore, options, quality_expected
from core.aihub_probe_runner import execute_probe, finish_pending
from core.aihub_quality import TASKS


MODEL = "runner-fixture"
SVG = '<svg width="800" height="400"><rect width="800" height="400"/></svg>'


class ProbeRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AutomationStore(Path(directory.name) / "runner.db")
        self.engine = AutomationEngine(self.store, probe=lambda *args, **kwargs: SVG)
        self.engine.api = Mock()
        self.engine._pending_reviews = {}
        self.settings = {**options({}), "model": MODEL, "effort": "low",
                         "test_reserve_usd": 0.01, "daily_budget_usd": 1.0}
        self.key = {"id": "test-key", "key": "offline-key", "group_id": 4}
        self.engine.api.keys.return_value = [self.key]
        self.task = {"group_id": 4, "items": ["fingerprint", "map"], "model": MODEL}

    def test_execute_uses_one_benchmark_and_selected_task_reservations(self):
        image_name = TASKS[0][0]
        results = {
            "_fingerprint": {"status": "scored", "requested_model": MODEL,
                             "prediction": "other-model", "confidence": 0.99},
            image_name: {"svg": SVG, "billing": "received", "score": 90,
                         "status": "passed", "effort": "low"},
            "_review": {"billing": "received", "drawing_model": MODEL},
        }

        def benchmark(probe_settings, key, cancelled, **kwargs):
            self.assertEqual(probe_settings["probe_items"], ["fingerprint", "map"])
            self.assertFalse(probe_settings["fingerprint_only"])
            self.assertTrue(callable(probe_settings["_reserve_extra"]))
            self.assertTrue(callable(probe_settings["_on_mismatch"]))
            probe_settings["_reserve_extra"](1)
            probe_settings["_on_mismatch"]()
            return results, "passed", "fixture pass"

        self.engine._run_benchmark = Mock(side_effect=benchmark)
        mismatch = Mock()
        summary = execute_probe(self.engine, self.settings, self.key, self.task, "scope", 10,
                                lambda: False, lambda: True, False, Mock(), mismatch)

        self.engine._run_benchmark.assert_called_once()
        mismatch.assert_called_once_with()
        self.assertEqual(summary["status"], "failed")
        record = self.store.record("scope", summary["id"])
        self.assertEqual(record["status"], "failed")
        self.assertAlmostEqual(record["reserved"], 0.06)
        saved = json.loads(record["answer"])
        self.assertEqual(saved["_review"]["source_group_id"], 4)
        self.assertEqual(saved["_review"]["source_key_id"], "test-key")
        self.assertTrue(saved["_review"]["fingerprint_mismatch_confirmed"])

    def test_fingerprint_only_reserves_three_requests_and_skips_other_items(self):
        self.settings["fingerprint_model"] = "fingerprint-only-model"
        self.engine._run_benchmark = Mock(return_value=(
            {"_fingerprint": {"status": "passed"}, "_review": {}}, "fingerprint", "sampled"))
        task = {"group_id": 4, "items": ["fingerprint"], "model": MODEL}

        summary = execute_probe(self.engine, self.settings, self.key, task, "scope", 10,
                                lambda: False, lambda: True, False, Mock(), Mock())

        probe_settings = self.engine._run_benchmark.call_args.args[0]
        self.assertEqual(probe_settings["probe_items"], ["fingerprint"])
        self.assertTrue(probe_settings["fingerprint_only"])
        self.assertEqual(probe_settings["model"], "fingerprint-only-model")
        record = self.store.record("scope", summary["id"])
        self.assertEqual(record["model"], "fingerprint-only-model")
        self.assertEqual(record["reserved"], 0.03)
        self.assertEqual(record["status"], "fingerprint")

    def test_map_task_runs_real_benchmark_with_mocked_renderer_and_reviewer(self):
        image_name = TASKS[0][0]
        self.engine.reviewer = lambda settings, key, results: {
            image_name: {"status": "passed", "score": 88, "reason": "fixture"}}

        with patch("core.aihub_automation.benchmark_image", return_value=SVG):
            summary = execute_probe(
                self.engine, self.settings, self.key,
                {"group_id": 4, "items": ["map"], "model": MODEL},
                "scope", 10, lambda: False, lambda: True, False, Mock(), Mock())

        self.assertEqual(summary["status"], "passed")
        record = self.store.record("scope", summary["id"])
        self.assertEqual(record["reserved"], 0.02)
        saved = json.loads(record["answer"])
        self.assertEqual(saved["_review"]["source_group_id"], 4)
        self.assertEqual(saved["_review"]["source_key_id"], "test-key")

    def test_cancelled_unscored_image_is_retained_for_later_review(self):
        image_name = TASKS[0][0]
        calls = {"count": 0}

        def cancelled():
            calls["count"] += 1
            return calls["count"] > 1

        self.engine._run_benchmark = Mock(return_value=(
            {image_name: {"svg": SVG, "billing": "received", "effort": "low"},
             "_review": {"billing": "unknown"}}, "inconclusive", "cancelled"))

        summary = execute_probe(self.engine, self.settings, self.key,
                                {"group_id": 4, "items": ["map"], "model": MODEL},
                                "scope", 10, cancelled, lambda: True, False, Mock(), Mock())

        self.assertEqual(summary["status"], "running")
        self.assertEqual(len(self.engine._pending_reviews), 1)
        self.assertTrue(self.store.record("scope", summary["id"])["answer"])

    def test_pending_review_uses_new_test_key_and_preserves_original_source(self):
        image_name = TASKS[0][0]
        task = {"group_id": 4, "items": ["map"], "model": MODEL}
        expected = {**quality_expected(self.settings), "single_task": image_name}
        test_id = self.store.reserve("scope", 4, self.settings, "map", expected, 100,
                                     request_count=1)
        saved_results = {
            image_name: {"svg": SVG, "billing": "received", "effort": "low"},
            "_review": {"source_group_id": 4, "source_key_id": "original-key"},
        }
        self.store.save_partial(test_id, saved_results)
        self.engine._pending_reviews[("scope", test_id)] = (task, saved_results)
        switched_test_key = {"id": "new-test-key", "key": "new-offline-key", "group_id": 9}

        def review(probe_settings, key, cancelled, **kwargs):
            self.assertIs(key, switched_test_key)
            self.assertEqual(key["group_id"], 9)
            self.assertEqual(probe_settings["probe_items"], [])
            self.assertEqual(probe_settings["review_only"][image_name]["svg"], SVG)
            return ({image_name: {"svg": SVG, "billing": "received", "effort": "low",
                                 "status": "passed", "score": 91},
                     "_review": {"billing": "received", "status": "completed"}},
                    "passed", "reviewed")

        self.engine._run_benchmark = Mock(side_effect=review)

        summaries = finish_pending(self.engine, "scope", self.settings, switched_test_key,
                                   lambda: False, Mock())

        self.engine._run_benchmark.assert_called_once()
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["id"], test_id)
        self.assertEqual(summaries[0]["status"], "passed")
        self.assertNotIn(("scope", test_id), self.engine._pending_reviews)
        record = self.store.record("scope", test_id)
        saved = json.loads(record["answer"])
        self.assertEqual(saved["_review"]["source_group_id"], 4)
        self.assertEqual(saved["_review"]["source_key_id"], "original-key")

    def test_benchmark_exception_closes_reservation_with_saved_evidence(self):
        image_name = TASKS[0][0]
        partial = {image_name: {"svg": SVG, "billing": "received"},
                   "_fingerprint": {"status": "mismatch", "billings": ["received"] * 3},
                   "_review": {"fingerprint_mismatch_confirmed": True}}

        def benchmark(probe_settings, key, cancelled, save_partial, **kwargs):
            save_partial(partial)
            probe_settings["_reserve_extra"](1)
            raise RuntimeError("fixture interruption")

        self.engine._run_benchmark = Mock(side_effect=benchmark)
        with self.assertRaisesRegex(RuntimeError, "fixture interruption"):
            execute_probe(self.engine, self.settings, self.key,
                           {"group_id": 4, "items": ["fingerprint", "map"], "model": MODEL},
                           "scope", 10, lambda: False, lambda: True, False, Mock(), Mock())

        with self.store.connect() as connection:
            row = connection.execute("SELECT id,status,reserved,accounted FROM tests").fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertAlmostEqual(row["reserved"], 0.06)
        self.assertAlmostEqual(row["accounted"], 0.06)
        record = self.store.record("scope", row["id"])
        saved = json.loads(record["answer"])
        self.assertEqual(saved[image_name]["svg"], SVG)
        self.assertEqual(saved["_review"]["source_key_id"], "test-key")
        self.assertTrue(saved["_review"]["fingerprint_mismatch_confirmed"])

    def test_pending_partial_survives_finish_run_and_next_test(self):
        image_name = TASKS[0][0]
        calls = {"count": 0}

        def cancelled_after_benchmark():
            calls["count"] += 1
            return calls["count"] > 1

        self.engine._run_benchmark = Mock(return_value=(
            {image_name: {"svg": SVG, "billing": "received", "effort": "low"},
             "_review": {"billing": "unknown"}}, "inconclusive", "cancelled"))
        summary = execute_probe(self.engine, self.settings, self.key,
                                {"group_id": 4, "items": ["map"], "model": MODEL},
                                "scope", 10, cancelled_after_benchmark, lambda: True,
                                False, Mock(), Mock())
        test_id = summary["id"]
        original = self.store.record("scope", test_id)

        run_id = self.store.start_run("scope", {"id": "main", "group_id": 1},
                                      {"id": "test-key", "group_id": 4}, 100)
        self.store.finish_run("scope", run_id, [], {"test": "finished"}, 101)
        self.assertEqual(self.store.record("scope", test_id)["status"], "running")
        self.assertIn(("scope", test_id), self.engine._pending_reviews)

        self.engine._run_benchmark = Mock(return_value=(
            {image_name: {"svg": SVG, "billing": "received", "effort": "low",
                          "status": "passed", "score": 90},
             "_review": {"billing": "received"}}, "passed", "next scheduled probe"))
        next_summary = execute_probe(self.engine, self.settings, self.key,
                                     {"group_id": 5, "items": ["map"], "model": MODEL},
                                     "scope", 11, lambda: False, lambda: True,
                                     False, Mock(), Mock())
        self.assertNotEqual(next_summary["id"], test_id)
        self.assertEqual(self.store.record("scope", test_id)["status"], "running")
        self.assertEqual(json.loads(self.store.record("scope", test_id)["answer"])
                         [image_name]["svg"], SVG)
        self.assertIn(("scope", test_id), self.engine._pending_reviews)

        self.engine._run_benchmark = Mock(return_value=(
            {image_name: {"svg": SVG, "billing": "received", "effort": "low",
                          "status": "passed", "score": 90},
             "_review": {"billing": "received"}}, "passed", "reviewed"))
        summaries = finish_pending(self.engine, "scope", self.settings, self.key,
                                   lambda: False, Mock())
        self.assertEqual(summaries[0]["id"], test_id)
        self.assertEqual(self.store.record("scope", test_id)["status"], "passed")
        self.assertEqual(original["reserved"], self.store.record("scope", test_id)["reserved"])

    def test_interrupted_pending_review_keeps_source_mismatch_image_and_cost(self):
        image_name = TASKS[0][0]
        task = {"group_id": 4, "items": ["map"], "model": MODEL}
        expected = {**quality_expected(self.settings), "single_task": image_name}
        test_id = self.store.reserve("scope", 4, self.settings, "map", expected, 100,
                                     request_count=1)
        saved_results = {
            image_name: {"svg": SVG, "billing": "received", "effort": "low"},
            "_fingerprint": {"status": "mismatch", "billings": ["received"] * 3},
            "_review": {"source_group_id": 4, "source_key_id": "original-key",
                        "fingerprint_mismatch_confirmed": True},
        }
        self.store.save_partial(test_id, saved_results)
        self.engine._pending_reviews[("scope", test_id)] = (task, saved_results)

        def review(probe_settings, key, cancelled, save_partial, **kwargs):
            self.assertEqual(probe_settings["probe_items"], [])
            self.assertEqual(probe_settings["review_only"][image_name]["svg"], SVG)
            probe_settings["_reserve_extra"](1)
            save_partial({image_name: {"svg": SVG, "billing": "received"},
                          "_review": {"billing": "received", "source_key_id": "new-key"}})
            raise RuntimeError("review interrupted")

        self.engine._run_benchmark = Mock(side_effect=review)
        with self.assertRaisesRegex(RuntimeError, "review interrupted"):
            finish_pending(self.engine, "scope", self.settings,
                           {"id": "new-key", "key": "offline", "group_id": 9},
                           lambda: False, Mock())

        record = self.store.record("scope", test_id)
        saved = json.loads(record["answer"])
        self.assertEqual(record["status"], "failed")
        self.assertAlmostEqual(record["reserved"], 0.02)
        self.assertAlmostEqual(record["accounted"], 0.02)
        self.assertEqual(saved[image_name]["svg"], SVG)
        self.assertEqual(saved["_review"]["source_group_id"], 4)
        self.assertEqual(saved["_review"]["source_key_id"], "original-key")
        self.assertTrue(saved["_review"]["fingerprint_mismatch_confirmed"])
        self.assertNotIn(("scope", test_id), self.engine._pending_reviews)

    def test_completed_review_is_not_retried_when_cancellation_arrives_after_response(self):
        image_name = TASKS[0][0]
        task = {"group_id": 4, "items": ["map"], "model": MODEL}
        expected = {**quality_expected(self.settings), "single_task": image_name}
        test_id = self.store.reserve("scope", 4, self.settings, "map", expected, 100,
                                     request_count=2)
        saved_results = {
            image_name: {"svg": SVG, "billing": "received", "effort": "low"},
            "_review": {"source_group_id": 4, "source_key_id": "original-key"},
        }
        self.store.save_partial(test_id, saved_results)
        self.engine._pending_reviews[("scope", test_id)] = (task, saved_results)
        calls = {"count": 0}

        def cancelled_after_response():
            calls["count"] += 1
            return calls["count"] > 1

        self.engine._run_benchmark = Mock(return_value=(
            {image_name: {"svg": SVG, "billing": "received", "effort": "low",
                          "status": "passed", "score": 90},
             "_review": {"billing": "received"}}, "passed", "reviewed"))
        summaries = finish_pending(self.engine, "scope", self.settings, self.key,
                                   cancelled_after_response, Mock())

        self.assertEqual(self.engine._run_benchmark.call_count, 1)
        self.assertEqual(len(summaries), 1)
        record = self.store.record("scope", test_id)
        self.assertEqual(record["status"], "passed")
        self.assertEqual(record["reserved"], 0.02)
        self.assertNotIn(("scope", test_id), self.engine._pending_reviews)


if __name__ == "__main__":
    unittest.main()
