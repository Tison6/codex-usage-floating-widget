"""Isolated Dubias sampling, routing, archival and rendering checks."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication

from core.aihub_automation import AutomationEngine, AutomationStore, ProbeError, estimate_accounted, options, run_probe
from core.aihub_fingerprint import REFERENCE_TTL_SECONDS, run_fingerprint
from core.aihub_quality import EXPECTED, TASKS
from core.config_manager import ConfigManager
from core.iq_result_summary import result_summary
from ui.iq_scores import fingerprint_display, fingerprint_html
from ui.relay_view import RelayStationView

MODEL = "gpt-6.3-astra"


class HighFrequencyTests(unittest.TestCase):
    def setUp(self):
        from tests.test_key_roles import KeyRoleTests
        KeyRoleTests.setUp(self)
        self.settings.update(mode="automatic", fingerprint_model=MODEL, high_frequency_count=2)
        self.now = time.time()
        self.samples = []
        self.draws = []
        self.responses = []
        self.grades = []
        self.engine.fingerprint = self.fingerprint
        self.engine.reviewer = self.review
        self.engine.probe = Mock(return_value="drawing")
        self.api.concurrency[20] = 3

    def fingerprint(self, request, cancelled, model):
        self.samples.append(model)
        prediction = self.responses.pop(0) if self.responses else model
        return {"status": "scored" if prediction else "timeout", "prediction": prediction,
                "confidence": 0.83, "used_outputs": 3, "billings": ["received"] * 3}

    def review(self, settings, key, results):
        names = [name for name, _, _ in TASKS if name in results]
        self.draws.append((key["group_id"], settings["model"], names))
        score = self.grades.pop(0) if self.grades else 90
        return {name: {"status": "passed" if score >= 80 else "failed", "score": score,
                       "reason": "fixture review"} for name in names}

    def cycle(self, minutes=0, **kwargs):
        self.now += minutes * 60
        self.snapshot["fetched_at"] = self.now
        with patch("core.aihub_automation.time.time", return_value=self.now), \
                patch("core.aihub_automation.benchmark_image",
                      return_value='<svg width="800" height="400"><rect width="800" height="400"/></svg>'):
            return self.engine.tick(self.config, self.snapshot, now=self.now, **kwargs)

    def test_fingerprint_only_preserves_drawing_and_main_alternates(self):
        self.settings["min_improvement_percent"] = 99
        result = self.cycle()
        self.assertTrue(result["group_evidence"]["1"]["eligible"])
        self.assertTrue(result["group_evidence"]["3"]["temporary"])
        first = next(item for item in self.draws if item[0] == 3)
        self.assertEqual(first[1], MODEL)
        self.assertEqual(len(first[2]), 1)
        original = self.store.latest_provider_tests(self.scope, MODEL)
        self.cycle(5)
        current = self.store.latest_provider_tests(self.scope, MODEL)
        self.assertEqual(current["3"]["id"], original["3"]["id"])
        self.assertEqual(current["3"]["fingerprint_record"]["finished"], self.now)
        self.assertEqual(current["1"]["fingerprint"]["sampled_at"], self.now - 300)
        with self.store.connect() as db:
            amounts = db.execute("SELECT accounted FROM tests WHERE status='fingerprint'").fetchall()
            self.assertTrue(amounts)
            for row in amounts:
                self.assertAlmostEqual(row["accounted"], 3 * self.settings["test_reserve_usd"])
        self.cycle(5)
        main = [item[2][0] for item in self.draws if item[0] == 3]
        self.assertCountEqual(main, ["世界地图", "人体骨架"])

    def test_busy_main_switches_on_first_low_image_score(self):
        self.settings["min_improvement_percent"] = 99
        self.cycle()
        self.engine.reviewer = lambda settings, key, results: {
            name: {"status": "failed", "score": 40, "reason": "fixture"}
            for name, _, _ in TASKS if name in results}
        result = self.cycle(10)
        self.assertEqual(self.api.bindings[20], 1)
        self.assertEqual(len([row for row in self.draws if row[0] == 3]), 1)
        self.assertTrue(result["group_evidence"]["3"]["failed"])
        self.assertEqual(result["main_health"], "passed")

    def test_manual_can_select_one_drawing_without_fingerprint(self):
        self.cycle(manual=True, manual_group_id=1, probe_items=["skeleton"])
        self.assertEqual(self.draws, [(1, self.settings["model"], ["人体骨架"])])
        self.assertEqual(self.samples, [])
        self.assertEqual(self.api.bindings[20], 3)

    def test_first_mismatch_switches_and_valid_sibling_scores_are_reused(self):
        self.settings["min_improvement_percent"] = 99
        self.cycle()
        self.snapshot["monitored_providers"] = [self.snapshot["all_providers"][0]]
        self.responses = ["different"]
        result = self.cycle(5)
        self.assertEqual(self.api.bindings[20], 1)
        self.assertEqual(len(self.samples), 3)
        self.assertTrue(result["group_evidence"]["3"]["failed"])
        self.assertEqual(result["main_health_group_id"], 1)

    def test_unknown_fingerprint_keeps_main_with_valid_picture(self):
        self.settings["min_improvement_percent"] = 99
        self.cycle()
        self.snapshot["monitored_providers"] = [self.snapshot["all_providers"][0]]
        self.responses = [None]
        result = self.cycle(5)
        self.assertFalse(result["group_evidence"]["3"]["fingerprint"]["valid"])
        self.assertEqual(self.api.bindings[20], 3)

    def test_monitor_can_promote_without_waiting_for_probe_lock(self):
        self.cycle()
        self.usage.health.return_value = {"unstable": True}
        prior = self.engine._main_cancel
        with self.engine._probe_lock(20):
            result = self.engine.emergency_check(self.config, self.snapshot, lambda: False)
        self.assertTrue(prior.is_set())
        self.assertEqual(result["main_group_id"], 1)
        self.assertEqual(self.api.bindings[20], 1)

    def test_observation_never_promotes_on_unstable_connection(self):
        self.settings["mode"] = "observe"
        self.cycle()
        self.usage.health.return_value = {"unstable": True}
        result = self.engine.emergency_check(self.config, self.snapshot, lambda: False)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(result["decision"]["target_group_id"], 1)

    def test_patrol_samples_entire_pool_before_drawing(self):
        self.settings["mode"] = "patrol"
        self.cycle()
        self.cycle(1)
        self.assertEqual(len(self.samples), 2)
        self.assertFalse(self.draws)
        self.cycle(1)
        self.assertEqual(len(self.draws), 1)
        self.assertEqual(len(self.draws[0][2]), 1)
        self.assertEqual(self.api.bindings[20], 3)

    def test_cheapest_qualified_standby_matches_urgent_route_and_queue(self):
        from core.aihub_schedule import best_standby, plan

        self.settings["min_improvement_percent"] = 99
        self.cycle()
        self.cycle(1, manual=True, manual_group_id=2)
        status = self.cycle(1)
        rows = self.snapshot["monitored_providers"]
        data = status["group_evidence"]
        self.assertTrue(data["1"]["eligible"])
        self.assertTrue(data["2"]["eligible"])
        self.assertEqual(best_standby(rows[:2], data)["group_id"], 2)
        self.assertEqual(status["standby_group"], rows[1]["code"])
        standby, queue = plan(rows, data, 3, self.settings, "high", self.now)
        self.assertEqual(standby["group_id"], 2)
        self.assertFalse(queue)
        self.responses = ["different"]
        self.cycle(3)
        self.assertEqual(self.api.bindings[20], 2)

    def test_patrol_fingerprint_without_picture_is_visible_outside_gallery(self):
        self.settings["mode"] = "patrol"
        self.responses = ["different"]
        result = self.cycle()
        record = self.store.latest_provider_tests(self.scope, MODEL)["1"]
        self.assertEqual(record["fingerprint_record"]["fingerprint"]["prediction"], "different")
        self.assertNotIn("finished", record)
        self.assertTrue(result["group_evidence"]["1"]["failed"])
        self.assertEqual(self.store.provider_history(self.scope, 1), [])

    def test_main_without_standby_recovers_only_failed_item_after_ten_minutes(self):
        self.snapshot["monitored_providers"] = []
        self.grades = [40]
        result = self.cycle()
        self.assertEqual(result["main_health"], "failed")
        self.cycle(9)
        self.assertEqual(len(self.draws), 1)
        result = self.cycle(1)
        self.assertEqual(self.draws, [self.draws[0]] * 2)
        self.assertEqual(len(self.samples), 1)
        self.assertEqual(result["main_health"], "partial")

    def test_failed_fingerprint_only_keeps_the_last_drawing(self):
        self.snapshot["monitored_providers"] = []
        self.cycle()
        original = self.store.latest_provider_tests(self.scope, MODEL)["3"]
        self.responses = ["different"]
        result = self.cycle(5)
        self.assertEqual(result["main_health"], "failed")
        latest = self.store.latest_provider_tests(self.scope, MODEL)["3"]
        self.assertEqual(latest["id"], original["id"])
        self.assertEqual(latest["fingerprint_record"]["fingerprint"]["prediction"], "different")

    def test_interrupted_sampling_never_replaces_drawing_or_creates_empty_history(self):
        self.cycle()
        original = self.store.history(self.scope)[0]
        self.store.reserve(self.scope, 3, self.settings, "{}", {"fingerprint_only": True},
                           self.now + 60, request_count=3)
        for recovered in (False, True):
            if recovered:
                self.store.recover_interrupted()
            self.assertEqual(self.store.history(self.scope)[0], original)
            latest = self.store.latest(self.scope, 3, MODEL, self.settings["effort"])
            self.assertEqual(latest["status"], "passed")

    def test_manual_always_runs_both_drawings(self):
        self.cycle()
        self.cycle(1, manual=True, manual_group_id=1)
        self.assertEqual(self.draws[-1][2], ["世界地图", "人体骨架"])


class FingerprintTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sdk = Mock()
        self.sdk.generate_challenges.return_value = [
            {"prompt": f"challenge-{i}", "expected_count": 280 + i} for i in range(3)]
        self.detector = self.sdk.load.return_value
        self.detector.built_at = "2026-12-11T19:13:40Z"
        self.analysis = dict(decision="scored", prediction=MODEL, probability=0.794,
                             probability_status="reference_calibrated", used_outputs=3,
                             results=[{"model": MODEL}], model_version={"base_sha256": "test"})
        self.detector.analyze.return_value = self.analysis
        self.settings = {**options({}), "model": MODEL}
        self.key = {"id": 12, "key": "fixture", "group_id": 42}
        self.store = AutomationStore(self.root / "test.sqlite3")
        self.engine = AutomationEngine(self.store)
        self.engine.api = Mock()
        self.engine.api.keys.return_value = [self.key]
        self.engine.fingerprint = self.sample

    def sample(self, request, cancelled=lambda: False, **kwargs):
        return run_fingerprint(request, cancelled, sdk=self.sdk, cache_path=self.root / "bank", **kwargs)

    def test_three_samples_and_calibrated_probability_only(self):
        request = Mock(return_value="private reply")
        evidence = self.sample(request, model=MODEL)
        self.sdk.load.assert_called_once_with(cache=str(self.root / "bank"), ttl=REFERENCE_TTL_SECONDS)
        self.assertEqual([call.args[1] for call in request.call_args_list], [1, 2, 3])
        self.assertEqual([item["expected_count"] for item in self.detector.analyze.call_args.args[0]], [280, 281, 282])
        self.assertEqual(evidence["confidence"], 0.794)
        self.assertNotIn("private reply", json.dumps(evidence))
        self.assertNotIn("challenge-", json.dumps(evidence))
        for decision in ("partial", "not_model", "unscorable"):
            self.analysis.update(decision=decision, used_outputs=1)
            self.assertNotIn("confidence", self.sample(request))
        self.analysis.update(decision="scored", used_outputs=3, probability_status="unavailable")
        self.assertNotIn("confidence", self.sample(request))

    def test_timeout_retains_partial_identification_without_confidence(self):
        self.detector.analyze.return_value = dict(decision="partial", prediction="candidate-model",
                                                 probability=None, probability_status="unavailable",
                                                 used_outputs=2, results=[{"model": "candidate-model"}],
                                                 model_version={"base_sha256": "test"})
        calls = 0
        def request(*args):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise ProbeError("timeout", code="request_timeout")
            return "reply"
        result = self.sample(request)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["used_outputs"], 2)
        self.assertEqual(result["prediction"], "candidate-model")
        self.assertEqual(result["billings"], ["received", "received", "unknown"])
        self.assertEqual(result["error_code"], "request_timeout")
        self.assertNotIn("confidence", result)

        icon, _, detail = fingerprint_display({"fingerprint": result})
        self.assertEqual(icon, "?")
        self.assertIn("candidate-model", detail)
        self.assertNotIn("%", detail)

    def test_parallel_retry_reserves_once_for_missing_samples(self):
        self.analysis["used_outputs"] = 3
        active = 0
        peak = 0
        lock = threading.Lock()
        initial_barrier = threading.Barrier(3)
        retry_barrier = threading.Barrier(2)
        calls = []

        def request(prompt, index, remaining):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                calls.append(index)
                attempt = calls.count(index)
            try:
                if attempt == 1:
                    initial_barrier.wait(timeout=2)
                elif attempt == 2:
                    retry_barrier.wait(timeout=2)
                if index in (2, 3) and attempt == 1:
                    raise ProbeError("temporary timeout", code="network_timeout")
                return f"reply-{index}"
            finally:
                with lock:
                    active -= 1

        reserve = Mock()
        result = self.sample(request, model=MODEL, parallel=True, reserve_extra=reserve)
        self.assertEqual(peak, 3)
        self.assertEqual(sorted(calls), [1, 2, 2, 3, 3])
        reserve.assert_called_once_with(2)
        self.assertEqual(result["extra_billings"], ["received", "received"])
        self.assertEqual(result["used_outputs"], 3)
        self.assertEqual(result["billings"], ["received", "unknown", "unknown"])

    def test_mismatch_callback_is_reported_before_later_cancellation(self):
        self.analysis["prediction"] = "different-model"
        cancelled = threading.Event()
        notified = []

        def notify():
            notified.append(True)
            cancelled.set()

        result = self.sample(Mock(return_value="reply"), cancelled.is_set, model=MODEL,
                             parallel=True, on_mismatch=notify)
        self.assertEqual(notified, [True])
        self.assertTrue(result["mismatch_notified"])
        self.assertEqual(result["prediction"], "different-model")
        self.assertTrue(cancelled.is_set())

    def test_engine_keeps_confirmed_mismatch_when_callback_cancels_run(self):
        cancelled = threading.Event()
        mismatch = Mock(side_effect=cancelled.set)

        def sample(request, stop, **kwargs):
            kwargs["on_mismatch"]()
            return {"status": "scored", "prediction": "different-model", "confidence": 0.9,
                    "used_outputs": 3, "billings": ["received"] * 3,
                    "mismatch_notified": True}

        with patch("core.aihub_automation.run_fingerprint", side_effect=sample) as fingerprint:
            self.engine.fingerprint = fingerprint
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "probe_items": ["fingerprint"], "_on_mismatch": mismatch},
                self.key, cancelled.is_set)
        mismatch.assert_called_once_with()
        self.assertTrue(cancelled.is_set())
        self.assertEqual(result["_fingerprint"]["prediction"], "different-model")
        self.assertTrue(result["_fingerprint"].get("mismatch_notified"))
        self.assertFalse(result["_review"].get("binding_unconfirmed", False))
        self.assertEqual(outcome, "inconclusive")

    def test_estimated_accounting_includes_fingerprint_review_and_correction_retries(self):
        answer = {
            "世界地图": {"billing": "received", "correction_billing": "received"},
            "人体骨架": {"billing": "received"},
            "_review": {"billing": "received", "extra_billings": ["rejected"]},
            "_fingerprint": {
                "billings": ["received", "rejected", "received"],
                "extra_billings": ["received"],
            },
        }
        self.assertEqual(estimate_accounted(9, json.dumps(answer)), 7)

    def test_fingerprint_timeout_does_not_skip_drawings(self):
        self.engine.fingerprint = lambda *args, **kwargs: {
            "status": "timeout", "error_code": "network_timeout",
            "used_outputs": 0, "billings": ["unknown", "rejected", "rejected"],
        }
        self.engine.probe = Mock(side_effect=["map", "skeleton"])
        self.engine.reviewer = lambda *args: {name: {"status": "passed", "reason": "good", "score": 90}
                                             for name, _, _ in TASKS}
        with patch("core.aihub_automation.benchmark_image", return_value='<svg width="800" height="400"><rect width="800" height="400"/></svg>'):
            result, outcome, _ = self.engine._run_benchmark(self.settings, self.key, lambda: False)
        self.assertEqual(result["_fingerprint"]["status"], "timeout")
        self.assertEqual(self.engine.probe.call_count, 2)
        self.assertEqual(outcome, "passed")
        self.assertEqual(estimate_accounted(6, json.dumps(result)), 4)

    def test_cancel_unavailable_and_timeout(self):
        request = Mock()
        self.assertEqual(self.sample(request, lambda: True)["status"], "cancelled")
        self.sdk.load.side_effect = OSError("private error")
        result = self.sample(request)
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("private", json.dumps(result))
        request.assert_not_called()
        self.sdk.load.side_effect = None
        request.side_effect = ProbeError("private", code="network_timeout")
        result = self.sample(request)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["billings"], ["unknown", "rejected", "rejected"])

    def test_single_and_double_rounds_parallel_sampling_and_preserve_billing(self):
        for tasks in (TASKS, TASKS[:1], TASKS[1:]):
            settings = dict(self.settings)
            if len(tasks) == 1:
                settings["single_task"] = tasks[0][0]
            calls = []
            def request(base, key, request_settings, prompt, **context):
                calls.append(context.get("stage", "drawing"))
                return "private reply"
            self.engine.probe = request
            self.engine.reviewer = lambda *args: {name: {"status": "passed", "reason": "good", "score": 90}
                                                 for name, _, _ in tasks}
            partials = []
            with patch("core.aihub_automation.benchmark_image", return_value='<svg width="800" height="400"><rect width="800" height="400"/></svg>'):
                result, outcome, _ = self.engine._run_benchmark(
                    settings, self.key, lambda: False, lambda value: partials.append(set(value)))
            self.assertEqual(sorted(calls), sorted(["指纹 1/3", "指纹 2/3", "指纹 3/3"]
                                                   + ["drawing"] * len(tasks)))
            self.assertTrue(any("_fingerprint" in partial for partial in partials))
            self.assertEqual(outcome, "passed")
            self.assertEqual(self.engine._request_count(tasks), 4 + len(tasks))
            self.assertEqual(estimate_accounted(6, json.dumps(result)), 6)

    def test_independent_model_drives_requests_verdict_and_archived_age(self):
        settings = {**self.settings, "model": "gpt-6.2-sol", "fingerprint_model": MODEL}
        self.engine.probe = Mock(return_value="reply")
        self.engine.reviewer = lambda *args: {name: {"status": "passed", "score": 90, "reason": "ok"}
                                              for name, _, _ in TASKS}
        with patch("core.aihub_automation.benchmark_image", return_value='<svg width="800" height="400"><rect width="800" height="400"/></svg>'):
            result, outcome, _ = self.engine._run_benchmark(settings, self.key, lambda: False)
        self.assertEqual(outcome, "passed")
        self.assertCountEqual([call.args[2]["model"] for call in self.engine.probe.call_args_list],
                              [MODEL] * 3 + ["gpt-6.2-sol"] * 2)
        evidence = result_summary(json.dumps(result))["_fingerprint"]
        self.assertEqual(evidence["requested_model"], MODEL)
        self.assertGreater(evidence["sampled_at"], 0)
        record = {"model": settings["model"], "fingerprint": evidence}
        self.assertEqual(fingerprint_display(record)[0], "✓")
        self.assertIn("6.3-astra", fingerprint_html(record))
        restricted = {**self.key, "model_restrictions": [settings["model"]]}
        self.engine.probe.reset_mock()
        denied, _, _ = self.engine._run_benchmark(settings, restricted, lambda: False)
        self.assertEqual(denied["_fingerprint"]["status"], "restricted")
        self.assertEqual(self.engine.probe.call_count, 2)

    def test_blocked_fingerprint_stops_review_after_parallel_drawings_and_binding_guard(self):
        for code in ("http_401", "http_403", "http_429"):
            self.engine.fingerprint = lambda *args, _code=code, **kwargs: {
                "status": "request_failed", "error_code": _code,
                "billings": ["rejected"] * 3, "used_outputs": 0,
            }
            self.engine.probe = Mock(return_value="reply")
            self.engine.reviewer = Mock()
            with patch("core.aihub_automation.benchmark_image",
                       return_value='<svg width="800" height="400"><rect width="800" height="400"/></svg>'):
                result, outcome, _ = self.engine._run_benchmark(self.settings, self.key, lambda: False)
            self.assertEqual(outcome, "inconclusive")
            self.assertEqual(self.engine.probe.call_count, 2)
            self.engine.reviewer.assert_not_called()
            self.assertEqual(estimate_accounted(6, json.dumps(result)), 2)
            self.assertNotIn("private", json.dumps(result))
        self.engine.fingerprint = lambda *args, **kwargs: {
            "status": "scored", "prediction": "different-model", "confidence": 0.9,
            "used_outputs": 3, "billings": ["received"] * 3,
        }
        self.engine.api.keys.side_effect = [[self.key], [self.key], [{**self.key, "group_id": 99}]]
        self.engine.probe = Mock(return_value="reply")
        mismatch = Mock()
        with patch("core.aihub_automation.benchmark_image",
                   return_value='<svg width="800" height="400"><rect width="800" height="400"/></svg>'):
            result, outcome, _ = self.engine._run_benchmark(
                {**self.settings, "_on_mismatch": mismatch}, self.key, lambda: False)
        self.assertEqual(self.engine.probe.call_count, 2)
        mismatch.assert_not_called()
        self.assertEqual(result["_fingerprint"]["status"], "unconfirmed")
        self.assertEqual(estimate_accounted(6, json.dumps(result)), 5)

    def test_transport_bounded_for_both_protocols(self):
        for protocol, limit in (("responses", "max_output_tokens"), ("chat", "max_completion_tokens")):
            session = Mock()
            session.post.return_value.status_code = 429
            with self.assertRaises(ProbeError):
                run_probe(self.settings["base_url"], "fixture", {**self.settings, "protocol": protocol},
                          "prompt", session=session, fingerprint_timeout=12)
            args = session.post.call_args.kwargs
            self.assertEqual(args["timeout"], (8, 12))
            self.assertEqual(args["json"][limit], 4096)
            self.assertFalse(args["allow_redirects"])

    def test_record_and_archived_summary(self):
        now = time.time()
        test_id = self.store.reserve("scope", 42, self.settings, "prompts", EXPECTED, now, request_count=6)
        result = {"_fingerprint": self.sample(Mock(return_value="private reply"), model=MODEL)}
        self.store.save_partial(test_id, result)
        recent = self.store.history("scope", summary=True)[0][0]
        self.assertEqual(recent["fingerprint"]["confidence"], 0.794)
        answer = json.dumps(result)
        self.store.finish(test_id, "inconclusive", answer, "test", now + 10)
        self.assertEqual(self.store.latest_provider_tests("scope")["42"]["fingerprint"]["prediction"], MODEL)
        summary = result_summary(answer)
        self.assertNotIn("billings", summary["_fingerprint"])
        with self.store.connect() as connection:
            connection.execute("INSERT INTO iq_result_summaries VALUES(?,1,?)", (test_id, json.dumps(summary)))
            connection.execute("UPDATE tests SET answer=NULL,payload_archived_at=? WHERE id=?", (now + 20, test_id))
        self.assertEqual(self.store.record("scope", test_id)["fingerprint"], summary["_fingerprint"])
        newer = self.store.reserve("scope", 42, self.settings, "prompts", EXPECTED, now + 30, request_count=6)
        self.store.finish(newer, "failed", json.dumps({"_fingerprint": {"requested_model": "other"}}),
                          "test", now + 40)
        record = self.store.latest_provider_tests("scope", MODEL)["42"]
        self.assertEqual(record["id"], newer)
        self.assertEqual(record["fingerprint_record"]["id"], test_id)

    def test_elapsed_time_tracks_selected_fingerprint_independently_of_market(self):
        self.app = QApplication.instance() or QApplication([])
        config = ConfigManager(str(self.root))
        config.config["aihub_automation"] = {"fingerprint_model": MODEL, "model": "gpt-6.2-sol"}
        view = RelayStationView(config=config)
        self.addCleanup(view.close)
        view.switch_tab(1)
        view.update_aihub_data({"success": True, "reference_model": "other",
                                "monitored_providers": [{"group_id": 42, "code": "Test"}]})
        evidence = self.sample(Mock(return_value="reply"), model=MODEL)
        evidence.update(requested_model=MODEL, sampled_at=time.time() - 1800)
        record = {"id": 5, "model": "gpt-6.2-sol", "fingerprint": evidence, "finished": time.time()}
        view.update_provider_tests({"42": record})
        label = view._aihub_rows[0]["name"]
        self.assertEqual(label.fingerprint_marker(), "✓0.5h")
        with patch("ui.relay_view.time.time", return_value=evidence["sampled_at"] + 7200):
            self.assertEqual(label.fingerprint_marker(), "✓2.0h")
        evidence["prediction"] = "other"
        view.update_provider_tests({"42": record})
        self.assertEqual(label.fingerprint_marker(), "×0.5h")
        evidence["status"] = "timeout"
        view.update_provider_tests({"42": record})
        self.assertEqual(label.fingerprint_marker(), "?0.5h")
        view.update_provider_tests({})
        self.assertEqual(label.fingerprint_marker(), "–")

    def test_table_live_result_model_switch_and_reused_row(self):
        self.app = QApplication.instance() or QApplication([])
        view = RelayStationView()
        self.addCleanup(view.close)
        view.switch_tab(1)
        record = {"id": 4, "model": MODEL, "group_id": 42, "status": "running", "started": time.time(),
                  "fingerprint": self.sample(Mock(return_value="reply"), model=MODEL)}
        data = {"success": True, "reference_model": MODEL, "monitored_providers": [{"group_id": 42, "code": "Test"}]}
        view.update_aihub_data(data)
        label = view._aihub_rows[0]["name"]
        self.assertEqual(label.fingerprint_icon, "–")
        view.update_automation_status({"recent_tests": [record]})
        self.assertEqual(label.fingerprint_icon, "✓")
        self.assertIn(MODEL + "（79.4%）", label.toolTip())
        self.assertIn("79.4%", fingerprint_html(record))
        view.update_aihub_data({**data, "reference_model": "other"})
        self.assertEqual(label.fingerprint_icon, "–")
        view.update_aihub_data({**data, "monitored_providers": [{"group_id": 43, "code": "Other"}]})
        self.assertEqual(view._aihub_rows[0]["name"].fingerprint_icon, "–")
        self.assertEqual(fingerprint_display({**record, "model": "other"})[0], "×")
        record["fingerprint"]["in_reference"] = False
        self.assertEqual(fingerprint_display(record)[0], "?")
        self.assertEqual(fingerprint_display({})[0], "–")
        self.app.processEvents()
