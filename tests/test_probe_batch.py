"""Offline checks for batched IQ probes and saved-image review."""

import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests

from core.aihub_automation import (
    AutomationEngine, AutomationStore, ProbeError, estimate_accounted, options,
)
from core.aihub_fingerprint import run_fingerprint
from core.aihub_quality import TASKS
from core.iq_python_runner import RenderError


MODEL = "fixture-model"
DRAWING = '<svg width="800" height="400"><rect width="800" height="400"/></svg>'


class ProbeBatchTests(unittest.TestCase):
    def test_fingerprint_samples_concurrently_and_retries_missing_slots_first(self):
        sdk = Mock()
        sdk.generate_challenges.return_value = [
            {"prompt": f"challenge-{index}", "expected_count": 20} for index in range(3)]
        detector = sdk.load.return_value
        detector.built_at = "fixture"
        def analyze(outputs, strict=False):
            return {
                "decision": "scored" if len(outputs) == 3 else "partial",
                "prediction": MODEL, "used_outputs": len(outputs),
                "probability": 0.9, "probability_status": "reference_calibrated",
                "results": [{"model": MODEL}], "model_version": {},
            }
        detector.analyze.side_effect = analyze
        active = 0
        peak = 0
        lock = threading.Lock()
        calls = []
        initial_barrier = threading.Barrier(3)

        def request(prompt, index, remaining):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                calls.append(index)
            if calls.count(index) == 1:
                initial_barrier.wait(timeout=2)
            try:
                if index == 2 and calls.count(2) == 1:
                    raise RuntimeError("offline transient")
                return f"reply-{index}"
            finally:
                with lock:
                    active -= 1

        reserve = Mock(return_value=None)
        result = run_fingerprint(request, lambda: False, model=MODEL, sdk=sdk,
                                 parallel=True, reserve_extra=reserve)
        self.assertGreaterEqual(peak, 2)
        self.assertEqual(result["used_outputs"], 3)
        self.assertEqual(calls.count(2), 2)
        reserve.assert_called_once_with(1)
        self.assertEqual(result["extra_billings"], ["received"])
        self.assertEqual(result["billings"], ["received", "unknown", "received"])

    def setUp(self):
        self.store = AutomationStore(":memory:")
        self.engine = AutomationEngine(self.store, probe=lambda *args, **kwargs: DRAWING)
        self.key = {"id": 7, "key": "offline-fixture", "group_id": 4}
        self.engine.api = Mock()
        self.engine.api.keys.return_value = [self.key]
        self.settings = {
            **options({}), "base_url": "https://fixture.invalid", "model": MODEL,
            "protocol": "responses", "effort": "low", "map_score_threshold": 75,
            "score_threshold": 80, "test_reserve_usd": 0.01,
        }

    def test_probe_items_runs_selected_drawing_and_uses_per_key_lock(self):
        selected = TASKS[0]
        self.engine.reviewer = lambda settings, key, results: {
            selected[0]: {"status": "passed", "score": 90, "reason": "fixture"}
        }
        saved = []
        with patch("core.aihub_automation.benchmark_image", return_value=DRAWING):
            result, _, _ = self.engine._run_benchmark(
                {**self.settings, "probe_items": ["map"]}, self.key, lambda: False,
                save_partial=lambda value: saved.append(dict(value)))
        self.assertIn(selected[0], result)
        self.assertNotIn(TASKS[1][0], result)
        self.assertEqual(len(saved), 1)
        self.assertIs(self.engine._probe_lock(7), self.engine._probe_lock("7"))
        self.assertIsNot(self.engine._probe_lock(7), self.engine._probe_lock(8))

    def test_fingerprint_sampling_overlaps_with_image_generation(self):
        overlap = threading.Barrier(2)

        def fingerprint(request_sample, cancelled, *, model=None):
            overlap.wait(timeout=2)
            return {"status": "unscorable", "billings": ["received"] * 3}

        def probe(*args, **kwargs):
            overlap.wait(timeout=2)
            return DRAWING

        selected = TASKS[0]
        self.engine.fingerprint = fingerprint
        self.engine.probe = probe
        self.engine.reviewer = lambda settings, key, results: {
            selected[0]: {"status": "passed", "score": 90, "reason": "fixture"}
        }
        with patch("core.aihub_automation.benchmark_image", return_value=DRAWING):
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "probe_items": ["fingerprint", "map"]},
                self.key, lambda: False)
        self.assertEqual(result["_fingerprint"]["status"], "unscorable")
        self.assertIn(selected[0], result)
        self.assertEqual(outcome, "passed")

    def test_fingerprint_timestamp_is_captured_before_slow_drawing_finishes(self):
        fingerprint_finished = threading.Event()
        drawing_finished_at = []

        def fingerprint(request_sample, cancelled, *, model=None):
            evidence = {"status": "unscorable", "billings": ["received"] * 3}
            fingerprint_finished.set()
            return evidence

        def probe(*args, **kwargs):
            self.assertTrue(fingerprint_finished.wait(timeout=2))
            time.sleep(0.1)
            drawing_finished_at.append(time.time())
            return DRAWING

        task = TASKS[0]
        self.engine.fingerprint = fingerprint
        self.engine.probe = probe
        self.engine.reviewer = lambda settings, key, results: {
            task[0]: {"status": "passed", "score": 90, "reason": "fixture"}
        }
        with patch("core.aihub_automation.benchmark_image", return_value=DRAWING):
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "probe_items": ["fingerprint", "map"]},
                self.key, lambda: False)
        self.assertLess(result["_fingerprint"]["sampled_at"], drawing_finished_at[0])
        self.assertEqual(outcome, "passed")

    def test_mismatch_cancellation_preserves_fingerprint_and_original_draw_model(self):
        cancelled = threading.Event()
        requested_models = []

        def fingerprint(request_sample, stop, *, model=None):
            return {
                "status": "scored", "prediction": "different-model", "requested_model": model,
                "confidence": 0.9, "used_outputs": 3, "billings": ["received"] * 3,
            }

        def probe(base, secret, settings, prompt):
            requested_models.append(settings["model"])
            return DRAWING

        task = TASKS[0]
        self.engine.fingerprint = fingerprint
        self.engine.probe = probe
        self.engine.reviewer = lambda *args: {task[0]: {"status": "passed", "score": 90, "reason": "ok"}}
        mismatch = Mock(side_effect=cancelled.set)
        result, outcome, _ = self.engine._run_benchmark(
            {**self.settings, "probe_items": ["fingerprint", "map"], "_on_mismatch": mismatch},
            self.key, cancelled.is_set)
        self.assertEqual(requested_models, [MODEL])
        mismatch.assert_called_once_with()
        self.assertEqual(result["_fingerprint"]["prediction"], "different-model")
        self.assertFalse(result["_review"].get("binding_unconfirmed", False))
        self.assertEqual(outcome, "inconclusive")

    def test_mismatch_keeps_model_used_by_concurrent_drawings(self):
        drawing_models = []

        def fingerprint(request_sample, stop, *, model=None):
            return {
                "status": "scored", "prediction": "different-model", "requested_model": model,
                "confidence": 0.9, "used_outputs": 3, "billings": ["received"] * 3,
            }

        def probe(base, secret, settings, prompt):
            drawing_models.append(settings["model"])
            return DRAWING

        task = TASKS[0]
        self.engine.fingerprint = fingerprint
        self.engine.probe = probe
        self.engine.reviewer = lambda *args: {
            task[0]: {"status": "passed", "score": 90, "reason": "fixture"}
        }
        settings = {**self.settings, "model": "drawing-model", "fingerprint_model": MODEL,
                    "probe_items": ["fingerprint", "map"]}
        with patch("core.aihub_automation.benchmark_image", return_value=DRAWING):
            result, outcome, _ = self.engine._run_benchmark(settings, self.key, lambda: False)
        self.assertEqual(drawing_models, ["drawing-model"])
        self.assertEqual(result["_review"]["drawing_model"], "drawing-model")
        self.assertEqual(outcome, "passed")

    def test_transient_drawing_error_retries_once_and_accounts_both_requests(self):
        task = TASKS[0]
        probe = Mock(side_effect=[ProbeError("temporary", code="network_timeout"), DRAWING])
        self.engine.probe = probe
        self.engine.reviewer = lambda *args: {task[0]: {"status": "passed", "score": 90, "reason": "ok"}}
        reserved = []

        def reserve(count):
            reserved.append(count)

        with patch("core.aihub_automation.benchmark_image", return_value=DRAWING):
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "probe_items": ["map"], "_reserve_extra": reserve},
                self.key, lambda: False)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(reserved, [1])
        self.assertEqual(result[task[0]]["billing"], "unknown")
        self.assertEqual(result[task[0]]["extra_billings"], ["received"])
        self.assertEqual(estimate_accounted(3, json.dumps(result)), 3)
        self.assertEqual(outcome, "passed")

    def test_requests_timeout_is_retried_once_with_reserved_budget(self):
        task = TASKS[0]
        probe = Mock(side_effect=[requests.Timeout("offline"), DRAWING])
        self.engine.probe = probe
        self.engine.reviewer = lambda *args: {
            task[0]: {"status": "passed", "score": 90, "reason": "fixture"}
        }
        reserved = Mock()
        with patch("core.aihub_automation.benchmark_image", return_value=DRAWING):
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "probe_items": ["map"], "_reserve_extra": reserved},
                self.key, lambda: False)
        self.assertEqual(probe.call_count, 2)
        reserved.assert_called_once_with(1)
        self.assertEqual(result[task[0]]["extra_billings"], ["received"])
        self.assertEqual(estimate_accounted(3, json.dumps(result)), 3)
        self.assertEqual(outcome, "passed")

    def test_render_execution_correction_is_single_and_counted(self):
        task = TASKS[0]
        probe = Mock(return_value="output")
        self.engine.probe = probe
        self.engine.reviewer = lambda *args: {task[0]: {"status": "passed", "score": 90, "reason": "ok"}}
        reserved = []

        def reserve(count):
            reserved.append(count)

        with patch("core.aihub_automation.benchmark_image",
                   side_effect=[RenderError("render_execution", "offline render failure"), DRAWING]):
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "probe_items": ["map"], "_reserve_extra": reserve},
                self.key, lambda: False)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(reserved, [1])
        self.assertEqual(result[task[0]]["correction_billing"], "received")
        self.assertEqual(estimate_accounted(3, json.dumps(result)), 3)
        self.assertEqual(outcome, "passed")

    def test_review_only_reuses_existing_svg_without_drawing(self):
        task = TASKS[1]
        image = {task[0]: {"svg": DRAWING, "billing": "received", "effort": "low"}}
        self.engine.reviewer = lambda settings, key, results: {
            task[0]: {"status": "passed", "score": 90, "reason": "fixture"}
        }
        with patch("core.aihub_automation.benchmark_image", side_effect=AssertionError("redrawn")):
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "review_only": image}, self.key, lambda: False)
        self.assertEqual(result[task[0]]["svg"], DRAWING)
        self.assertNotIn(TASKS[0][0], result)
        self.assertEqual(outcome, "passed")

    def test_review_retries_twice_with_reserved_budget_and_keeps_image(self):
        task = TASKS[1]
        image = {task[0]: {"svg": DRAWING, "billing": "received", "effort": "low"}}
        attempts = []

        def reviewer(settings, key, results):
            attempts.append(results[task[0]]["svg"])
            if len(attempts) < 3:
                return {task[0]: {"status": "passed", "score": 90, "reason": ""}}
            return {task[0]: {"status": "passed", "score": 90, "reason": "fixture"}}

        self.engine.reviewer = reviewer
        reserved = []
        def reserve(count):
            reserved.append(count)
        result, outcome, _ = self.engine._run_benchmark(
            {**self.settings, "review_only": image, "_reserve_extra": reserve},
            self.key, lambda: False)
        self.assertEqual(attempts, [DRAWING] * 3)
        self.assertEqual(reserved, [1, 1])
        self.assertEqual(result["_review"]["extra_billings"], ["received", "received"])
        self.assertEqual(result[task[0]]["svg"], DRAWING)
        self.assertEqual(outcome, "passed")
        self.assertEqual(estimate_accounted(4, json.dumps(result)), 4)


if __name__ == "__main__":
    unittest.main()
