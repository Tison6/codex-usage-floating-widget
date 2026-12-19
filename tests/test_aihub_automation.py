"""Regression coverage for routing guards, billing limits, and result attribution."""

import copy
from contextlib import closing
import itertools
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from core.aihub_automation import (
    AccountAPI, AutomationEngine, AutomationError, AutomationStore, CCUsageSource,
    options, quality_expected, run_probe, scope_for, valid_base_url, ProbeError, estimate_accounted, available_models,
)

from core.aihub_quality import EXPECTED, parse_drawing
from core.aihub_quality import LEGACY_EXPECTED, TASKS
from core.site_endpoints import PreferredSiteSession


DRAWING = '<svg width="800" height="400"><rect width="800" height="400"/></svg>'


class FakeAPI:
    def __init__(self):
        self.group = 1
        self.switches = []
        self.concurrency = 0

    def keys(self):
        return [{"id": 10, "key": "example", "status": "active", "group_id": self.group,
                 "group": {"name": str(self.group)}, "current_concurrency": self.concurrency}]

    def groups(self):
        return [{"id": 1}, {"id": 2}]

    def switch(self, key_id, group_id):
        self.switches.append((key_id, group_id))
        self.group = group_id

    def close(self):
        pass


class FakeUsage:
    def __init__(self):
        self.count = 6

    def activity(self, *args):
        return {"count_10m": self.count, "count_30m": self.count, "last_call": time.time()}


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = AutomationStore(Path(self.directory.name) / "automation.db")
        self.api = FakeAPI()
        self.usage = FakeUsage()
        self.probe = Mock(return_value=DRAWING)
        self.grade_by_group = lambda group: 90
        self.engine = AutomationEngine(self.store, self.usage, lambda *args: "example",
                                       lambda *args: self.api, self.probe, reviewer=self.review_current_group)
        self.settings = {**options({}), "enabled": True, "key_id": "10", "cc_provider_id": "aihub",
                         "model": "test-model", "auto_switch": True, "quality_enabled": False}
        self.config = {"aihub_email": "test@example.invalid", "aihub_automation": self.settings,
                       "aihub_candidate_pool": "displayed"}
        self.settings.pop("mode", None)  # Exercise upgrades from legacy auto_switch configuration.
        self.now = time.time()
        self.scope = scope_for(self.settings, self.config["aihub_email"])
        current = {"group_id": 1, "code": "Current", "is_online": True,
                   "detection_status": "passed", "effective_multiplier": 0.1,
                   "success_rate": 99, "cache_hit_val": 95, "models": ["test-model"]}
        target = {**current, "group_id": 2, "code": "Target", "effective_multiplier": 0.05}
        self.snapshot = {"success": True, "fetched_at": self.now, "monitored_providers": [current, target],
                         "all_providers": [current, target]}

    def test_four_runtime_modes_and_legacy_configuration_mapping(self):
        for mode in ("disabled", "patrol", "observe", "automatic"):
            with self.subTest(mode=mode):
                enabled = mode != "disabled"
                effective = options({"aihub_automation": {"mode": mode,
                                              "enabled": enabled, "quality_enabled": enabled}})
                self.assertEqual(effective["mode"], mode)
                self.assertEqual(effective["enabled"], mode != "disabled")
                self.assertEqual(effective["quality_enabled"], mode != "disabled")
                self.assertEqual(effective["auto_switch"], mode == "automatic")
        self.assertEqual(options({})["mode"], "disabled")
        self.assertEqual(options({})["patrol_result_ttl_minutes"], 30)
        self.assertEqual(options({"aihub_automation": {"patrol_result_ttl_minutes": 45}})['patrol_result_ttl_minutes'], 45)
        self.assertEqual(options({"aihub_automation": {
            "mode": "off", "enabled": True, "quality_enabled": True,
        }})["mode"], "patrol")
        self.assertEqual(options({"aihub_automation": {
            "mode": "off", "enabled": True, "quality_enabled": False,
        }})["mode"], "disabled")
        self.assertEqual(options({"aihub_automation": {
            "enabled": True, "quality_enabled": True, "auto_switch": True,
        }})["mode"], "automatic")
        self.assertEqual(options({"aihub_automation": {
            "enabled": True, "quality_enabled": True, "auto_switch": False,
        }})["mode"], "patrol")
        self.assertEqual(options({"aihub_automation": {
            "mode": "observe", "enabled": False, "quality_enabled": True,
        }})["mode"], "disabled")
        self.assertEqual(options({"aihub_automation": {
            "mode": "automatic", "enabled": True, "quality_enabled": False,
        }})["mode"], "disabled")

    def test_real_backend_rejects_legacy_detection_model_without_catalog_fallback(self):
        key = self.api.keys()[0]
        settings = {**self.settings, "model": "gpt-6.1-sol", "fingerprint_model": "gpt-6.1-sol"}
        self.engine.uses_real_backend = True
        self.engine.api = self.api
        with patch.object(self.engine, "probe") as probe, \
                patch("core.aihub_automation.available_models", return_value={"gpt-6.1-sol", "gpt-6.2-sol"}):
            with self.assertRaisesRegex(AutomationError, "仅支持 gpt-6.2-sol"):
                self.engine._probe_settings(settings, key, self.now, False)
            with self.assertRaisesRegex(AutomationError, "仅支持 gpt-6.2-sol"):
                self.engine._run_benchmark(settings, key, lambda: False)
            probe.assert_not_called()

    def test_real_backend_accepts_only_configured_62_and_63_detection_models(self):
        key = self.api.keys()[0]
        self.engine.uses_real_backend = True
        self.engine.api = self.api
        self.api.session = Mock()
        with patch("core.aihub_automation.available_models", return_value={
                    "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-sol"}):
            for model in ("gpt-6.2-sol", "gpt-6.3-astra"):
                with self.subTest(model=model):
                    settings = {**self.settings, "model": model, "fingerprint_model": model}
                    self.assertEqual(self.engine._probe_settings(settings, key, self.now, False), settings)

    def test_legacy_model_detection_history_remains_readable(self):
        old_settings = {**self.settings, "model": "gpt-6.1-sol"}
        test_id = self.store.reserve(self.scope, 1, old_settings, "legacy prompt", EXPECTED,
                                     self.now, manual=True)
        self.store.finish(test_id, "passed", json.dumps({"legacy": True}), "historical result",
                          self.now + 1)

        records, _ = self.store.history(self.scope)

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["model"], "gpt-6.1-sol")
        self.assertEqual(records[0]["id"], test_id)

    def review_current_group(self, settings, key, results):
        score = self.grade_by_group(key["group_id"])
        return {name: {"status": "passed", "score": score, "reason": "fixture reviewed"}
                for name, _, _ in TASKS if results[name].get("svg")}

    def test_price_comparison_uses_one_hour_input_price_at_exact_threshold(self):
        fetched_at = self.now - 30
        current, target = self.snapshot["all_providers"]
        current.update(reference_model="price-model", effective_input_price_by_range={"1h": 0.20},
                       effective_multiplier=0.1, effective_multiplier_by_range={"1h": 0.1},
                       report_ratio_by_range={"1h": 1.2, "6h": 1.2})
        target.update(reference_model="price-model", effective_input_price_by_range={"1h": 0.17},
                      effective_multiplier=0.15, effective_multiplier_by_range={"1h": 0.15},
                      report_ratio_by_range={"1h": 1.2, "6h": 1.2})
        snapshot = {**self.snapshot, "fetched_at": fetched_at,
                    "provenance": {"ranges": ["1h", "6h"]}}
        settings = {**self.settings, "mode": "automatic", "min_improvement_percent": 15}

        evidence = self.engine._price_comparison(snapshot, 1, target, settings)

        self.assertEqual(evidence["window"], "1h")
        self.assertEqual(evidence["observed_at"], fetched_at)
        self.assertEqual(evidence["available_windows"], ["1h", "6h"])
        self.assertEqual(evidence["basis"], "effective_input_price_per_million")
        self.assertEqual(evidence["current"]["raw_multiplier"], 0.1)
        self.assertAlmostEqual(evidence["current"]["corrected_multiplier"], 0.12)
        self.assertEqual(evidence["target"]["raw_multiplier"], 0.15)
        self.assertAlmostEqual(evidence["target"]["corrected_multiplier"], 0.18)
        self.assertEqual(evidence["current"]["raw_input_price_per_million"], 0.20)
        self.assertEqual(evidence["target"]["raw_input_price_per_million"], 0.17)
        self.assertAlmostEqual(evidence["current"]["input_price_per_million"], 0.24)
        self.assertAlmostEqual(evidence["target"]["input_price_per_million"], 0.204)
        self.assertAlmostEqual(evidence["improvement_percent"], 15)
        self.assertEqual(evidence["threshold_percent"], 15)
        self.assertTrue(evidence["eligible"])

        target["report_ratio_by_range"] = {"1h": 1.3}
        self.assertFalse(self.engine._price_comparison(snapshot, 1, target, settings)["eligible"])
        target["report_ratio_by_range"] = {"1h": 1.2, "6h": 1.2}

        settings["min_improvement_percent"] = 15.01
        below_threshold = self.engine._price_comparison(snapshot, 1, target, settings)
        self.assertFalse(below_threshold["eligible"])

        status = {"group_names": {}, "calls_10m": 0}
        self.engine._decision(self.scope, settings, status, 1, 2, "价格门槛测试", self.now,
                              blockers=["价格改善未达到门槛"], action="wait",
                              price_evidence=below_threshold)
        saved = self.store.decisions(self.scope, 1)[0]
        self.assertEqual(saved["price_evidence"], below_threshold)

    def test_price_comparison_skips_missing_window_price_and_supports_legacy_rows(self):
        current, target = self.snapshot["all_providers"]
        current.update(reference_model="price-model",
                       effective_input_price_by_range={"6h": 0.19})
        target.update(reference_model="price-model", effective_input_price=0.17,
                      effective_input_price_by_range={"1h": 0.17})
        settings = {**self.settings, "min_improvement_percent": 15}

        missing_window = self.engine._price_comparison(self.snapshot, 1, target, settings)
        self.assertFalse(missing_window["eligible"])
        self.assertIsNone(missing_window["improvement_percent"])

        current.pop("effective_input_price_by_range")
        current["effective_input_price"] = 0.20
        legacy = self.engine._price_comparison(self.snapshot, 1, target, settings)
        self.assertTrue(legacy["eligible"])
        self.assertEqual(legacy["current"]["input_price_per_million"], 0.20)

        target["effective_input_price_by_range"]["1h"] = None
        target["effective_input_price"] = 0.17
        missing_target = self.engine._price_comparison(self.snapshot, 1, target, settings)
        self.assertFalse(missing_target["eligible"])
        self.assertIsNone(missing_target["improvement_percent"])

    def tick(self, seconds=0, **kwargs):
        self.snapshot["fetched_at"] = self.now + seconds
        return self.engine.tick(self.config, self.snapshot, now=self.now + seconds, **kwargs)

    def test_manual_main_switch_allows_inflight_requests_and_confirms_binding(self):
        self.settings["main_key_id"] = "10"
        self.api.concurrency = 1

        self.engine.manual_switch(self.config, "main", 2)

        self.assertEqual(self.api.switches, [("10", 2)])
        self.assertEqual(self.api.group, 2)

    def test_manual_test_key_switch_still_blocks_inflight_requests(self):
        self.api.concurrency = 1

        with self.assertRaisesRegex(AutomationError, "仍有请求处理中"):
            self.engine.manual_switch(self.config, "test", 2)

        self.assertEqual(self.api.switches, [])
        self.assertEqual(self.api.group, 1)

    def finish_long_cycle(self, manual):
        # Keep the 20-minute test within a single Beijing budget day even at midnight.
        from datetime import datetime, timedelta, timezone
        self.now = datetime(2026, 12, 14, 12, tzinfo=timezone(timedelta(hours=8))).timestamp()
        self.snapshot["monitored_providers"] = self.snapshot["all_providers"][:1]
        with patch("core.aihub_automation.time.time", return_value=self.now - 1200) as clock:
            def finish_request(*args):
                clock.return_value = self.now - 1
                return "21\n" + DRAWING

            self.probe.side_effect = finish_request
            result = self.tick(-1200, manual=manual)
        self.assertEqual(self.probe.call_count, len(TASKS))
        self.assertEqual(result["last_test"]["started"], self.now - 1200)
        self.assertEqual(result["last_test"]["finished"], self.now - 1)
        self.assertEqual(result["last_test"]["status"], "passed")
        self.assertEqual(self.store.state(self.scope)["routing_cycle"]["finished"], self.now - 1)
        self.probe.reset_mock(side_effect=True)
        return result

    def test_storage_error_keeps_configured_mode_and_pool_without_inventing_usage(self):
        self.settings.update(mode="automatic", enabled=True, quality_enabled=True)
        self.config["aihub_candidate_pool"] = "top10_featured"
        with patch.object(self.store, "state", side_effect=sqlite3.OperationalError("busy")):
            result = self.tick()
        self.assertEqual(result["mode"], "automatic")
        self.assertEqual(result["candidate_pool"], "top10_featured")
        self.assertIsNone(result.get("calls_10m"))
        self.assertIn("读写失败", result["message"])
        self.probe.assert_not_called()

    def test_disabled_has_no_network_or_probe(self):
        self.settings["enabled"] = False
        self.engine.api_factory = Mock(side_effect=AssertionError("network"))
        self.tick()
        self.probe.assert_not_called()

    def test_disabled_mode_never_runs_quality_or_switches(self):
        self.settings.update(mode="disabled", enabled=True, quality_enabled=True)
        result = self.tick()
        self.assertEqual(result["mode"], "disabled")
        self.assertEqual(self.api.group, 1)
        self.assertFalse(self.api.switches)
        self.probe.assert_not_called()

    def test_observe_mode_checks_candidates_without_switching_main_group(self):
        self.settings.update(mode="observe", enabled=True, quality_enabled=True, auto_switch=False)
        self.snapshot["monitored_providers"].reverse()
        self.tick()
        self.engine.tick(self.config, self.snapshot, now=self.now + 30)
        result = self.tick(60)
        self.assertEqual(result["mode"], "observe")
        self.assertEqual(self.api.group, 1)
        self.assertFalse(self.api.switches)
        self.probe.assert_called()

    def test_shared_key_with_auto_switch_off_never_moves_during_quality_scan(self):
        self.settings.update(mode="patrol", enabled=True, quality_enabled=True,
                             auto_switch=False, daily_budget_usd=0)

        self.grade_by_group = lambda group: 30 if group == 1 else 90
        def respond(*args):
            number = "52" if self.api.group == 1 else "21"
            return number + "\n" + DRAWING

        self.probe.side_effect = respond
        result = self.tick()
        self.assertEqual(result["mode"], "patrol")
        self.assertEqual(self.api.group, 1)
        self.assertEqual(self.api.switches, [])
        self.assertEqual(self.probe.call_count, len(TASKS))

        self.probe.reset_mock()
        result = self.tick(1, manual=True)
        self.assertEqual(result["mode"], "patrol")
        self.assertEqual(result["iq"], "failed")
        self.assertEqual(self.api.group, 1)
        self.assertEqual(self.api.switches, [])
        self.assertEqual(self.probe.call_count, len(TASKS))

    def test_manual_group_change_starts_cooldown(self):
        self.settings.update(mode="patrol", enabled=True, quality_enabled=True)
        self.tick()
        self.api.group = 2
        self.tick(60)
        state = self.store.state(self.scope)
        self.assertEqual(state["manual_until"], self.now + 660)
        self.assertFalse(self.api.switches)

    def test_concurrent_request_prevents_switch(self):
        self.tick()
        self.api.concurrency = 1
        self.tick(60)
        self.assertFalse(self.api.switches)

    def test_cancelled_never_mutates_remote(self):
        self.tick()
        self.tick(60, cancelled=lambda: True)
        self.assertFalse(self.api.switches)

    def test_stale_snapshot_prevents_switch(self):
        self.tick()
        self.engine.tick(self.config, self.snapshot, now=self.now + 300)
        self.assertFalse(self.api.switches)

    def test_excluded_and_wrong_model_prevent_switch(self):
        self.snapshot["excluded_codes"] = ["Target"]
        self.tick()
        self.tick(60)
        self.assertFalse(self.api.switches)
        self.snapshot["excluded_codes"] = []
        self.snapshot["monitored_providers"][1]["models"] = ["another-model"]
        self.tick(120)
        self.tick(180)
        self.assertFalse(self.api.switches)

    def test_idle_skips_paid_checks(self):
        self.settings["quality_enabled"] = True
        self.usage.count = 0
        self.tick()
        self.probe.assert_not_called()

    def test_probe_error_is_inconclusive_without_retrying_rate_limits(self):
        self.settings.update({"quality_enabled": True, "auto_switch": False})
        self.probe.side_effect = AutomationError("HTTP 429")
        result = self.tick()
        self.assertEqual(result["iq"], "inconclusive")
        self.assertEqual(result["last_test"]["status"], "inconclusive")
        self.tick(30)
        self.assertEqual(self.probe.call_count, len(TASKS))

    def test_switch_during_test_discards_answer(self):
        self.settings.update({"quality_enabled": True, "auto_switch": False})
        def changed(*args):
            self.api.group = 2
            return '{"a":1,"b":2,"c":3}'
        self.probe.side_effect = changed
        result = self.tick()
        self.assertEqual(result["last_test"]["status"], "inconclusive")

    def test_daily_budget_and_count_are_atomic_and_persistent(self):
        self.settings.update({"daily_test_limit": 1, "daily_budget_usd": 1})
        self.store.reserve(self.scope, 1, self.settings, "question", {}, self.now)
        other = AutomationStore(self.store.path)
        with self.assertRaises(AutomationError):
            other.reserve(self.scope, 1, self.settings, "question", {}, self.now)
        self.settings.update({"daily_test_limit": 100, "daily_budget_usd": 0.06})
        with self.assertRaises(AutomationError):
            other.reserve(self.scope, 1, self.settings, "question", {}, self.now)

    def test_quality_scopes_do_not_cross_models_or_efforts(self):
        test_id = self.store.reserve(self.scope, 1, self.settings, "question", {}, self.now)
        self.store.finish(test_id, "passed", "{}", "ok", self.now)
        self.assertIsNone(self.store.latest(self.scope, 1, "another", "low"))
        self.assertIsNone(self.store.latest(self.scope, 1, "test-model", "high"))

    def test_cc_switch_reads_only_proxy_logs_for_selected_profile(self):
        path = Path(self.directory.name) / "cc.db"
        with closing(sqlite3.connect(path)) as c, c:
            c.executescript("CREATE TABLE providers(id,app_type,settings_config);"
                            "CREATE TABLE proxy_request_logs(request_id,created_at,status_code,model,"
                            "app_type,provider_id,data_source);")
            c.execute("INSERT INTO providers VALUES(?,?,?)", ("aihub", "codex", json.dumps({"auth": {"token": "example"}})))
            for source in ("proxy", "codex_session"):
                c.execute("INSERT INTO proxy_request_logs VALUES(?,?,?,?,?,?,?)",
                          (source, self.now, 200, "test-model", "codex", "aihub", source))
            c.execute("INSERT INTO proxy_request_logs VALUES(?,?,?,?,?,?,?)",
                      ("other", self.now, 200, "test-model", "codex", "another", "proxy"))
        usage = CCUsageSource(path)
        self.assertEqual(usage.activity("aihub", "codex", self.now)["count_10m"], 1)
        with self.assertRaises(AutomationError):
            usage.activity("aihub", "claude", self.now)

    def test_benchmark_uses_both_original_low_effort_tasks(self):
        self.settings["quality_enabled"] = True
        result = self.tick(manual=True, manual_group_id=1)
        self.assertEqual(result["iq"], "passed")
        self.assertEqual([call.args[2]["effort"] for call in self.probe.call_args_list],
                         ["low", "low"])
        self.assertCountEqual([call.args[3] for call in self.probe.call_args_list],
                              [prompt for _, _, prompt in TASKS])
        tests, _ = self.store.history(self.scope)
        self.assertEqual(json.loads(tests[0]["expected"]), quality_expected(self.settings))
        self.assertEqual(set(json.loads(tests[0]["answer"])), {"世界地图", "人体骨架", "_review"})
        self.assertAlmostEqual(tests[0]["reserved"], 0.15)

    def test_clear_history_removes_evidence_preserves_costs_and_record_identity(self):
        test_id = self.store.reserve(self.scope, 1, self.settings, "old prompt",
                                     quality_expected(self.settings), self.now, manual=True)
        self.store.finish(test_id, "passed", json.dumps({"综合题": {"number": 21, "svg": DRAWING}}),
                          "old verdict", self.now + 1)
        self.store.log_switch(self.scope, 1, 2, "confirmed", "completed", self.now, test_id=test_id)
        self.store.save_state(self.scope, {"main_last_switch": 123, "main_manual_until": 456,
                                          "main_health": {"id": test_id}, "candidate": 2,
                                          "last_attempt": self.now})
        before = self.store.budget(self.scope, self.settings, self.now)
        backup = Path(self.directory.name) / "before-reset.sqlite3"
        self.assertEqual(self.store.clear_quality_history(backup)["cleared"], 1)
        self.assertEqual(self.store.budget(self.scope, self.settings, self.now), before)
        self.assertEqual(self.store.history(self.scope)[0], [])
        self.assertEqual(self.store.provider_history(self.scope, 1), [])
        self.assertEqual(self.store.manual_history(self.scope, 1), [])
        self.assertIsNone(self.store.record(self.scope, test_id))
        self.assertIsNone(self.store.latest(self.scope, 1, self.settings["model"], self.settings["effort"]))
        self.assertEqual(self.store.state(self.scope), {"main_last_switch": 123, "main_manual_until": 456})
        self.assertEqual(self.store.history(self.scope)[1][0]["test_id"], test_id)
        with self.store.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM iq_assets").fetchone()[0], 0)
            self.assertIsNone(connection.execute("SELECT answer FROM tests WHERE id=?", (test_id,)).fetchone()[0])
        with closing(sqlite3.connect(backup)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM tests WHERE id=?", (test_id,)).fetchone()[0], "passed")
        new_id = self.store.reserve(self.scope, 1, self.settings, "new", quality_expected(self.settings), self.now + 2)
        self.assertGreater(new_id, test_id)

    def test_clear_history_refuses_an_active_test(self):
        test_id = self.store.reserve(self.scope, 1, self.settings, "pending", EXPECTED, self.now)
        with self.assertRaises(AutomationError):
            self.store.clear_quality_history(Path(self.directory.name) / "pending.sqlite3")
        self.assertEqual(self.store.record(self.scope, test_id)["status"], "running")

    def test_low_visual_score_is_failed_and_old_results_do_not_count(self):
        self.settings.update(quality_enabled=True, auto_switch=False)
        self.snapshot["monitored_providers"] = self.snapshot["all_providers"][:1]
        test_id = self.store.reserve(self.scope, 1, self.settings, "old", {"a": 52}, self.now - 10)
        self.store.finish(test_id, "passed", "{}", "ok", self.now - 5)
        self.grade_by_group = lambda group: 30
        result = self.tick()
        self.assertEqual(result["iq"], "failed")
        self.assertEqual(self.probe.call_count, len(TASKS))
        self.assertEqual(result["main_health"]["status"], "failed")
        self.assertNotEqual(result["last_test"]["id"], test_id)
        self.assertEqual(json.loads(result["last_test"]["expected"]), quality_expected(self.settings))
        self.assertEqual(self.api.switches, [])

    def test_svg_preview_refuses_external_content(self):
        for drawing in (
            '<svg><script>alert(1)</script></svg>',
            '<svg><image href="https://example.invalid/foo.png"/></svg>',
            '<svg><rect fill="url(https://example.invalid/foo.svg)"/></svg>',
        ):
            with self.assertRaises(ValueError):
                parse_drawing(drawing, False)

    def test_svg_drawing_comments_are_accepted(self):
        number, svg = parse_drawing('21\n' + DRAWING.replace('<rect', '<!-- background --><rect'), True)
        self.assertEqual(number, 21)
        self.assertNotIn('<!--', svg)
        with self.assertRaises(ValueError):
            parse_drawing('<svg><!DOCTYPE svg><rect/></svg>', False)

    def test_accessibility_metadata_does_not_invalidate_drawing(self):
        number, svg = parse_drawing('21\n' + DRAWING.replace('<svg ', '<svg role="img" aria-label="绘图" '), True)
        self.assertEqual(number, 21)
        self.assertIn('role="img"', svg)

    def test_repair_retains_original_time_and_accounted_cost(self):
        test_id = self.store.reserve(self.scope, 1, self.settings, "q", LEGACY_EXPECTED, self.now - 1200, 3)
        results = {name: {"number": None, "svg": DRAWING, "billing": "received"} for name in ("世界地图", "人体骨架")}
        results["综合题"] = {"raw_output": '21\n' + DRAWING, "error": "格式不兼容", "billing": "received"}
        self.store.finish(test_id, "inconclusive", json.dumps(results), "format", self.now - 1)
        self.assertEqual(self.store.repair_visual_results(), 1)
        row = self.store.latest(self.scope, 1, self.settings["model"], self.settings["effort"])
        self.assertEqual(row["status"], "inconclusive")
        self.assertEqual(row["finished"], self.now - 1)
        self.assertAlmostEqual(row["accounted"], .15)

    def test_safe_inline_styles_are_converted_and_external_urls_rejected(self):
        _, svg = parse_drawing('<svg><rect style="fill:red;stroke-width:2"/></svg>', False)
        self.assertIn('fill="red"', svg)
        self.assertNotIn('style=', svg)
        with self.assertRaises(ValueError):
            parse_drawing('<svg><rect style="fill:url(https://example.invalid/a)"/></svg>', False)

    def test_svg_internal_references_are_safe_and_acyclic(self):
        parse_drawing('<svg><defs><g id="bone"><rect/></g></defs><use href="#bone"/></svg>', False)
        for svg in (
            '<svg><rect/><use href="https://example.invalid/a"/></svg>',
            '<svg><rect/><g id="loop"><use href="#loop"/></g></svg>',
        ):
            with self.assertRaises(ValueError):
                parse_drawing(svg, False)

    def test_candy_answer_by_exhaustive_allocations(self):
        square = [(a, b, c) for a, b, c in itertools.product(range(8), range(10), range(9))]
        triangle = [(a, b, c) for a, b, c in itertools.product(range(8), range(7), range(5))]
        bad = {(sum(s), sum(t)) for s, t in itertools.product(square, triangle)
               if not ((s[0] and t[1]) or (s[1] and t[0]))}
        good = {(s, t) for s, t in itertools.product(range(25), range(18)) if (s, t) not in bad}
        self.assertEqual(min(s + t for s, t in good), 21)
        self.assertIn((9, 12), good)

    def test_probe_uses_bounded_output_and_no_redirects(self):
        response = Mock(status_code=200, headers={"Content-Type": "application/json"})
        response.iter_content.return_value = [json.dumps({"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]}).encode()]
        session = Mock()
        session.post.return_value = response
        self.assertEqual(run_probe("https://aihub.dog", "example", self.settings, "question", session), "{}")
        kwargs = session.post.call_args.kwargs
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["json"]["max_output_tokens"], 16384)
        self.assertFalse(kwargs["json"]["store"])

    def test_streaming_completion_and_truncation(self):
        response = Mock(status_code=200, headers={"Content-Type": "text/event-stream"})
        response.iter_lines.return_value = [
            b": ping", b"", b"data: " + json.dumps({"type": "response.completed",
                "response": {"status": "completed", "output": [{"type": "message",
                    "content": [{"type": "output_text", "text": "21"}]}]}}).encode(), b""]
        session = Mock()
        session.post.return_value = response
        self.assertEqual(run_probe("https://aihub.dog", "example", self.settings, "question", session), "21")
        self.assertTrue(session.post.call_args.kwargs["stream"])
        response.close.assert_called_once()
        response.iter_lines.return_value = [b"data: " + b'{"type":"response.output_text.delta","delta":"21"}', b""]
        with self.assertRaises(ProbeError):
            run_probe("https://aihub.dog", "example", self.settings, "question", session)

    def test_stream_progress_excludes_keepalives_and_reasoning_and_survives_timeout(self):
        for protocol in ("responses", "chat"):
            for with_text in (False, True):
                with self.subTest(protocol=protocol, with_text=with_text):
                    stats = {}
                    clock = [100.0]
                    def events():
                        yield b": ping"
                        yield b""
                        yield b'data: {"type":"response.reasoning.delta","delta":"hidden"}'
                        yield b""
                        if with_text:
                            for value in ("绘图", "abc"):
                                clock[0] += 1.5
                                event = ({"type": "response.output_text.delta", "delta": value} if protocol == "responses"
                                         else {"choices": [{"delta": {"content": value}}]})
                                yield b"data: " + json.dumps(event).encode()
                                yield b""
                        clock[0] += 481
                        yield b": ping"
                    response = Mock(status_code=200, headers={"Content-Type": "text/event-stream"})
                    response.iter_lines.return_value = events()
                    session = Mock()
                    session.post.return_value = response
                    with patch("core.aihub_automation.time.monotonic", side_effect=lambda: clock[0]), \
                            self.assertRaises(ProbeError) as caught, self.assertLogs("widget", level="WARNING") as logs:
                        run_probe("https://aihub.dog", "example", {**self.settings, "protocol": protocol}, "q",
                                  session, stream_progress=stats)
                    self.assertEqual(caught.exception.code, "request_timeout")
                    self.assertEqual(stats["first_text_ms"], 1500 if with_text else None)
                    self.assertEqual(stats["output_chars"], 5 if with_text else 0)
                    self.assertEqual(bool(stats["last_output_at"]), with_text)
                    self.assertIn("output_chars=" + str(stats["output_chars"]), logs.output[-1])
                    self.assertNotIn("hidden", logs.output[-1])

    def test_live_drawing_extends_estimate_only_for_body_until_absolute_limit(self):
        for last, succeeds in ((130, True), (175, False), (480, False)):
            with self.subTest(last=last):
                clock = [0]
                def events():
                    for at in ([110] if last != 480 else range(110, 471, 40)):
                        clock[0] = at
                        yield b'data: {"type":"response.output_text.delta","delta":"body"}'
                        yield b""
                    clock[0] = 160 if last == 175 else last - 1
                    yield b": ping"
                    clock[0] = last
                    yield b'data: {"type":"response.completed","response":{"output":[{"type":"message","content":[{"type":"output_text","text":"ok"}]}]}}'
                    yield b""
                session = Mock()
                response = session.post.return_value
                response.status_code = 200
                response.headers = {"Content-Type": "text/event-stream"}
                response.iter_lines.return_value = events()
                with patch("core.aihub_automation.time.monotonic", side_effect=lambda: clock[0]):
                    def draw():
                        return run_probe("https://aihub.dog", "example", self.settings, "q",
                                         session, stage="世界地图", timeout_seconds=120)
                    if succeeds:
                        self.assertEqual(draw(), "ok")
                    else:
                        with self.assertRaises(ProbeError) as caught:
                            draw()
                        self.assertEqual(caught.exception.code, "request_timeout")

    def test_completed_response_does_not_repeat_deltas_in_progress(self):
        response = Mock(status_code=200, headers={"Content-Type": "text/event-stream"})
        session = Mock()
        session.post.return_value = response
        completed = {"type": "response.completed", "response": {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ABC"}]}]}}
        for prefix in ([], [b'data: {"type":"response.output_text.delta","delta":"ABC"}', b""]):
            stats = {}
            response.iter_lines.return_value = prefix + [b"data: " + json.dumps(completed).encode(), b""]
            self.assertEqual(run_probe("https://aihub.dog", "example", self.settings, "q", session,
                                       stream_progress=stats), "ABC")
            self.assertEqual(stats["output_chars"], 3)
            self.assertIsNotNone(stats["first_text_ms"])

    def test_stream_metadata_does_not_count_as_drawing_size(self):
        response = Mock(status_code=200, headers={"Content-Type": "text/event-stream"})
        metadata = b'data: {"type":"response.reasoning.delta","delta":"' + b'x' * 5000 + b'"}'
        completed = b'data: ' + json.dumps({"type": "response.completed", "response": {
            "status": "completed", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "21"}]}]}}).encode()
        response.iter_lines.return_value = iter([metadata, b""] * 450 + [completed, b""])
        session = Mock()
        session.post.return_value = response
        self.assertEqual(run_probe("https://aihub.dog", "example", self.settings, "q", session), "21")

    def test_api_failure_codes_survive_stream_and_json_responses(self):
        cases = (
            ({"status": "failed", "error": {"code": "upstream_error", "message": "Upstream request failed"}},
             "upstream_error", "上游请求失败"),
            ({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
             "max_output_tokens", "输出长度限制"),
            ({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
             "content_filter", "过滤"),
            ({"status": "failed", "error": {"code": "rate_limit_exceeded"}},
             "rate_limit_exceeded", "限流"),
            ({"status": "failed", "error": {"code": "sk-private-secret", "message": "Bearer private-secret"}},
             "response_failed", "未提供具体错误类型"),
        )
        for payload, code, label in cases:
            for streaming in (True, False):
                with self.subTest(code=code, streaming=streaming):
                    response = Mock(status_code=200, headers={"Content-Type":
                        "text/event-stream" if streaming else "application/json"})
                    event = {"type": "response." + payload["status"], "response": payload}
                    response.iter_lines.return_value = [b"data: " + json.dumps(event).encode(), b""]
                    response.iter_content.return_value = [json.dumps(payload).encode()]
                    session = Mock(post=Mock(return_value=response))
                    with self.assertRaises(ProbeError) as caught:
                        run_probe("https://aihub.dog", "example", self.settings, "q", session)
                    self.assertEqual(caught.exception.code, code)
                    self.assertIn(label, str(caught.exception))
                    self.assertNotIn("private-secret", str(caught.exception))
                    self.assertFalse(caught.exception.rejected)
                    session.post.assert_called_once()
                    response.close.assert_called_once()

    def test_stream_error_event_keeps_known_code_without_server_message(self):
        response = Mock(status_code=200, headers={"Content-Type": "text/event-stream",
                                                 "X-Request-ID": "req-fixture-001"})
        response.iter_lines.return_value = [b'data: {"type":"error","code":"upstream_error",'
                                            b'"message":"Bearer private-secret"}', b""]
        session = Mock(post=Mock(return_value=response))
        with self.assertLogs("widget.core.aihub_automation", "WARNING") as log:
            with self.assertRaises(ProbeError) as caught:
                run_probe("https://aihub.dog", "example", self.settings, "fixture prompt", session,
                          stage="人体骨架")
        self.assertEqual(caught.exception.code, "upstream_error")
        self.assertNotIn("private-secret", str(caught.exception))
        self.assertEqual(len(log.output), 1)
        self.assertIn("stage=人体骨架", log.output[0])
        self.assertIn("http_status=200 code=upstream_error", log.output[0])
        self.assertIn("request_id=req-fixture-001", log.output[0])
        self.assertNotIn("private-secret", log.output[0])
        self.assertNotIn("fixture prompt", log.output[0])

    def test_http_failure_logs_status_and_omits_invalid_request_id(self):
        response = Mock(status_code=502, headers={"X-Request-ID": "invalid\nheader"})
        session = Mock(post=Mock(return_value=response))
        with self.assertLogs("widget.core.aihub_automation", "WARNING") as log:
            with self.assertRaises(ProbeError) as caught:
                run_probe("https://aihub.dog", "example", self.settings, "fixture prompt", session,
                          stage="世界地图")
        self.assertEqual(caught.exception.code, "http_502")
        self.assertIn("stage=世界地图", log.output[0])
        self.assertIn("http_status=502 code=http_502", log.output[0])
        self.assertIn("request_id=-", log.output[0])
        self.assertNotIn("invalid\nheader", log.output[0])
        session.post.assert_called_once()
        response.close.assert_called_once()

    def test_refusal_and_chat_finish_reasons_are_not_reported_as_length_limits(self):
        cases = (
            ("responses", {"status": "completed", "output": [{"type": "message", "content": [
                {"type": "refusal", "refusal": "private-secret"}]}]}, "refusal"),
            ("chat", {"choices": [{"finish_reason": "content_filter", "message": {}}]}, "content_filter"),
            ("chat", {"choices": [{"finish_reason": "length", "message": {}}]}, "length"),
            ("chat", {"choices": [{"finish_reason": "stop", "message": {"refusal": "private-secret"}}]}, "refusal"),
        )
        for protocol, payload, code in cases:
            with self.subTest(protocol=protocol, code=code):
                response = Mock(status_code=200, headers={"Content-Type": "application/json"})
                response.iter_content.return_value = [json.dumps(payload).encode()]
                session = Mock(post=Mock(return_value=response))
                with self.assertRaises(ProbeError) as caught:
                    run_probe("https://aihub.dog", "example", {**self.settings, "protocol": protocol}, "q", session)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn("private-secret", str(caught.exception))

    def test_malformed_response_is_attributed_to_one_task(self):
        for payload in ([], {"output": [None]}, {"choices": [None]}):
            with self.subTest(payload=payload):
                response = Mock(status_code=200, headers={"Content-Type": "application/json"})
                response.iter_content.return_value = [json.dumps(payload).encode()]
                session = Mock(post=Mock(return_value=response))
                protocol = "chat" if isinstance(payload, dict) and "choices" in payload else "responses"
                with self.assertRaises(ProbeError) as caught:
                    run_probe("https://aihub.dog", "example", {**self.settings, "protocol": protocol}, "q", session)
                self.assertEqual(caught.exception.code, "invalid_response")

    def test_upstream_failure_names_failed_task_and_retains_other_drawings(self):
        self.engine.api = self.api
        self.engine.reviewer = Mock(return_value={
            name: {"score": 80, "status": "passed", "reason": "visible evidence"}
            for name in ("世界地图",)})

        def respond(base, secret, settings, prompt):
            if "人体解剖学" in prompt:
                raise ProbeError("上游请求失败（upstream_error），本题未完成", code="upstream_error")
            return "21\n" + DRAWING

        self.probe.side_effect = respond
        results, outcome, detail = self.engine._run_benchmark(self.settings, self.api.keys()[0], lambda: False)
        self.assertEqual(outcome, "partial")
        self.assertIn("人体骨架", detail)
        self.assertIn("upstream_error", detail)
        self.assertEqual(results["人体骨架"]["error_code"], "upstream_error")
        self.assertEqual(results["人体骨架"]["billing"], "unknown")
        self.assertTrue(results["世界地图"]["svg"])
        self.assertEqual(self.probe.call_count, len(TASKS))
        self.engine.reviewer.assert_called_once()
        self.assertEqual(results["世界地图"]["score"], 80)

    def test_visual_review_failure_keeps_its_error_code(self):
        self.engine.api = self.api
        self.engine.reviewer = Mock(side_effect=ProbeError("网络等待超时，费用待确认", code="network_timeout"))
        results, outcome, detail = self.engine._run_benchmark(self.settings, self.api.keys()[0], lambda: False)
        self.assertEqual(outcome, "inconclusive")
        self.assertIn("独立看图复核未完成", detail)
        self.assertEqual(results["_review"]["error_code"], "network_timeout")
        self.assertTrue(all(results[name]["svg"] for name, _, _ in TASKS))

    def test_cancel_before_probe_does_not_send_or_reserve_cost(self):
        session = Mock()
        with self.assertRaises(ProbeError) as caught:
            run_probe("https://aihub.dog", "example", self.settings, "q", session,
                      cancelled=lambda: True)
        self.assertTrue(caught.exception.rejected)
        session.post.assert_not_called()

    def test_cancel_while_receiving_closes_response_and_keeps_uncertain_cost(self):
        for content_type in ("text/event-stream", "application/json"):
            with self.subTest(content_type=content_type):
                response = Mock(status_code=200, headers={"Content-Type": content_type})
                response.iter_lines.return_value = [b": ping", b""]
                response.iter_content.return_value = [b"{}"]
                session = Mock(post=Mock(return_value=response))
                cancelled = Mock(side_effect=[False, False, True])
                with self.assertRaises(ProbeError) as caught:
                    run_probe("https://aihub.dog", "example", self.settings, "q", session,
                              cancelled=cancelled)
                self.assertFalse(caught.exception.rejected)
                self.assertIn("取消", str(caught.exception))
                response.close.assert_called_once()

    def test_non_streaming_trickle_obeys_whole_request_deadline(self):
        response = Mock(status_code=200, headers={"Content-Type": "application/json"})
        response.iter_content.return_value = [b"{}"]
        session = Mock(post=Mock(return_value=response))
        with patch("core.aihub_automation.time.monotonic", side_effect=[10, 491, 491]):
            with self.assertRaisesRegex(ProbeError, "等待上限"):
                run_probe("https://aihub.dog", "example", self.settings, "q", session)
        response.close.assert_called_once()

    def test_model_catalog_response_is_closed_on_all_outcomes(self):
        for status, payload in ((200, {"data": [{"id": "example-model"}]}),
                                (403, {}), (200, None)):
            with self.subTest(status=status, payload=payload):
                response = Mock(status_code=status)
                response.json.return_value = payload
                session = Mock(get=Mock(return_value=response))
                with patch("core.aihub_automation.PreferredSiteSession", return_value=session):
                    if payload is None:
                        with self.assertRaises(ValueError):
                            available_models("https://aihub.dog", "example")
                    else:
                        self.assertEqual(available_models("https://aihub.dog", "example"),
                                         {"example-model"} if status == 200 else set())
                response.close.assert_called_once()

    def test_benchmark_uses_the_account_reachable_site_for_each_drawing(self):
        self.api.session = PreferredSiteSession("aihub")
        self.api.session.active_host = "aihub.top"
        self.addCleanup(self.api.session.close)
        self.engine.api = self.api
        with patch("core.aihub_automation.run_probe", return_value="21\n" + DRAWING) as probe:
            self.engine.probe = probe
            results, outcome, detail = self.engine._run_benchmark(
                self.settings, self.api.keys()[0], lambda: False)
        self.assertEqual(outcome, "passed")
        self.assertEqual(probe.call_count, len(TASKS))
        sessions = [call.kwargs["session"] for call in probe.call_args_list]
        self.assertEqual(len({id(session) for session in sessions}), len(TASKS))
        for session in sessions:
            self.assertIsNot(session, self.api.session)
            self.assertEqual(session.active_host, "aihub.top")

    def test_parallel_drawings_and_review_hold_binding_until_all_complete(self):
        self.engine.api = self.api
        started = threading.Barrier(len(TASKS))
        release_last = threading.Event()
        first_returned = threading.Event()
        reviewing = threading.Event()
        release_review = threading.Event()
        switch_started = threading.Event()
        switch_done = threading.Event()
        errors, outcome = [], []

        def draw(base, secret, settings, prompt):
            started.wait(timeout=5)
            if prompt.startswith(TASKS[1][2]):
                if not release_last.wait(5):
                    raise AssertionError("last drawing was not released")
            return "21\n" + DRAWING

        def partial(results):
            if sum(name in results for name, _, _ in TASKS) == 1:
                first_returned.set()

        def review(settings, key, results):
            self.assertTrue(all(name in results for name, _, _ in TASKS))
            reviewing.set()
            if not release_review.wait(5):
                raise AssertionError("review was not released")
            return {name: {"status": "passed", "score": 90, "reason": "reviewed"}
                    for name, _, _ in TASKS}

        def benchmark():
            try:
                outcome.append(self.engine._run_benchmark(self.settings, self.api.keys()[0],
                                                         lambda: False, partial))
            except Exception as error:
                errors.append(error)

        def switch():
            try:
                switch_started.set()
                self.engine._switch_and_readback(10, 2)
                switch_done.set()
            except Exception as error:
                errors.append(error)

        self.engine.probe = draw
        self.engine.reviewer = review
        runner = threading.Thread(target=benchmark)
        writer = threading.Thread(target=switch)
        runner.start()
        try:
            self.assertTrue(first_returned.wait(5), "both requests must start concurrently")
            self.assertFalse(reviewing.is_set())
            writer.start()
            self.assertTrue(switch_started.wait(2))
            self.assertFalse(switch_done.wait(0.1))
            self.assertEqual(self.api.group, 1)
            release_last.set()
            self.assertTrue(reviewing.wait(5))
            self.assertFalse(switch_done.wait(0.1))
            self.assertEqual(self.api.group, 1)
        finally:
            release_last.set()
            release_review.set()
            runner.join(6)
            if writer.ident:
                writer.join(6)
        self.assertFalse(runner.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(outcome[0][1], "passed")
        self.assertEqual(self.api.group, 2)

    def test_one_failed_request_preserves_other_parallel_drawings(self):
        self.engine.api = self.api
        def draw(base, secret, settings, prompt):
            if prompt.startswith(TASKS[0][2]):
                raise ProbeError("网络等待超时，费用待确认")
            return "21\n" + DRAWING
        self.engine.probe = draw
        results, outcome, _ = self.engine._run_benchmark(self.settings, self.api.keys()[0], lambda: False)
        self.assertEqual(outcome, "partial")
        self.assertIn("svg", results["人体骨架"])
        self.assertEqual(results["世界地图"]["billing"], "unknown")

    def test_waiting_switch_rechecks_server_requests_after_round_releases_lock(self):
        self.engine.api = self.api
        waiting = threading.Event()
        acquired = threading.Event()
        errors = []
        acquire = self.engine._probe_lock(10)
        self.assertIsNot(acquire, self.engine._probe_lock(20))

        class ObservedLock:
            def acquire(self, blocking=True):
                result = acquire.acquire(blocking)
                if not result:
                    waiting.set()
                return result

            def release(self):
                acquire.release()

        self.engine._key_locks["10"] = ObservedLock()
        def switch():
            try:
                self.engine._switch_and_readback(10, 2)
                acquired.set()
            except AutomationError as error:
                errors.append(str(error))

        acquire.acquire()
        writer = threading.Thread(target=switch)
        writer.start()
        try:
            self.assertTrue(waiting.wait(3))
            self.api.concurrency = 1
        finally:
            acquire.release()
            writer.join(5)
        self.assertFalse(writer.is_alive())
        self.assertFalse(acquired.is_set())
        self.assertFalse(self.api.switches)
        self.assertEqual(len(errors), 1)
        self.assertIn("等待服务器确认", errors[0])

    def test_metric_refresh_keeps_completed_round_and_images(self):
        self.settings.update(quality_enabled=True, auto_switch=False)
        live = copy.deepcopy(self.snapshot)
        def draw(*args):
            live["monitored_providers"] = []
            live["candidate_providers"] = []
            return "21\n" + DRAWING
        self.probe.side_effect = draw
        result = self.tick(manual=True, snapshot_reader=lambda: live)
        self.assertEqual(result["last_test"]["status"], "passed")
        self.assertEqual(self.probe.call_count, len(TASKS))

    def test_rejections_release_estimate_but_timeouts_remain_reserved(self):
        answer = json.dumps({"a": {"billing": "rejected"}, "b": {"billing": "unknown"},
                             "c": {"billing": "received"}})
        self.assertAlmostEqual(estimate_accounted(0.15, answer), 0.1)
        self.assertEqual(estimate_accounted(0.15, '{"a":{"error":"HTTP 404"}}'), 0)
        self.assertEqual(estimate_accounted(0.15, '{"a":{"error":"network error"}}'), 0.15)
        test_id = self.store.reserve(self.scope, 1, self.settings, "p", {}, self.now, 3)
        self.store.finish(test_id, "inconclusive", answer, "partial", self.now)
        self.assertAlmostEqual(self.store.budget(self.scope, self.settings, self.now)["estimated"], 0.1)

    def test_parallel_http_rejections_release_budget_after_all_requests(self):
        self.settings.update(quality_enabled=True, auto_switch=False)
        self.probe.side_effect = ProbeError("HTTP 400", rejected=True)
        result = self.tick(manual=True, manual_group_id=1)
        self.assertEqual(result["iq"], "inconclusive")
        self.assertEqual(self.probe.call_count, len(TASKS))
        self.assertEqual(result["budget"]["estimated"], 0)

    def test_account_api_paginates_keys(self):
        api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
        api.request = Mock(side_effect=[{"items": [{"id": 1}], "pages": 2},
                                       {"items": [{"id": 2}], "pages": 2}])
        self.assertEqual([key["id"] for key in api.keys()], [1,2])
        api.close()

    def test_account_read_refreshes_expired_login_once(self):
        api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
        self.addCleanup(api.close)
        api.token_until = time.time() + 600
        api.session.headers["Authorization"] = "Bearer expired"
        api.session.request = Mock(side_effect=[
            Mock(status_code=401),
            Mock(status_code=200, json=Mock(return_value={"data": {"access_token": "example"}})),
            Mock(status_code=200, json=Mock(return_value={"data": {"items": []}})),
        ])
        self.assertEqual(api.request("GET", "/keys"), {"items": []})
        self.assertEqual(api.session.request.call_count, 3)
        self.assertEqual(api.session.headers["Authorization"], "Bearer example")

    def test_account_refresh_does_not_loop_or_replay_switch(self):
        for method in ("GET", "PUT"):
            with self.subTest(method=method):
                api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
                self.addCleanup(api.close)
                api.login = Mock()
                api.session.request = Mock(return_value=Mock(status_code=401))
                with self.assertRaises(AutomationError):
                    api.request(method, "/keys/10")
                self.assertEqual(api.session.request.call_count, 2 if method == "GET" else 1)

    def test_usage_evidence_filters_key_group_model_time_and_output(self):
        from datetime import datetime, timezone
        now = time.time()
        row = {"api_key_id": 20, "group_id": 2, "model": "example-model",
               "created_at": datetime.fromtimestamp(now - 10, timezone.utc).isoformat(),
               "output_tokens": 12, "api_key": {"key": "must-not-persist"}}
        invalid = [{**row, **change} for change in (
            {"api_key_id": 10}, {"group_id": 3}, {"model": "other"},
            {"created_at": datetime.fromtimestamp(now - 120, timezone.utc).isoformat()},
            {"created_at": datetime.fromtimestamp(now + 120, timezone.utc).isoformat()},
            {"created_at": "2026-12-01T00:00:00"}, {"created_at": "broken"},
            {"output_tokens": 0}, {"output_tokens": "invalid"})]
        api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
        self.addCleanup(api.close)
        api.request = Mock(return_value={"items": [None, *invalid, row]})
        evidence = api.usage_outputs("20", 2, "example-model", now - 60)
        self.assertEqual(len(evidence), 1)
        self.assertEqual(set(evidence[0]), {"at"})
        self.assertAlmostEqual(evidence[0]["at"], now - 10, places=4)
        api.request.return_value = {"items": "invalid"}
        with self.assertRaises(AutomationError):
            api.usage_outputs(20, 2, "example-model", now - 60)

    def test_explicitly_failed_usage_with_output_is_not_confirmation(self):
        from datetime import datetime, timezone
        now = time.time()
        row = {"api_key_id": 20, "group_id": 2, "model": "example-model",
               "created_at": datetime.fromtimestamp(now - 10, timezone.utc).isoformat(),
               "output_tokens": 12, "image_count": 1}
        for failure in ({"status_code": 503}, {"http_status": "400"}, {"status": 429},
                        {"status": "failed"}, {"status": "incomplete"}, {"status": "cancelled"},
                        {"success": False}, {"is_error": True}, {"error": {"code": "upstream_error"}}):
            with self.subTest(failure=failure):
                self.assertEqual(AccountAPI._usage_page_outputs(
                    {"items": [{**row, **failure}]}, 20, 2, "example-model", now - 60), [])
        for success in ({}, {"status_code": 200}, {"status": "completed"},
                        {"success": True, "is_error": False, "error": None}):
            with self.subTest(success=success):
                evidence = AccountAPI._usage_page_outputs(
                    {"items": [{**row, **success}]}, 20, 2, "example-model", now - 60)
                self.assertEqual(len(evidence), 1)
                self.assertEqual(set(evidence[0]), {"at"})

    def test_usage_evidence_can_be_found_after_first_page(self):
        from datetime import datetime, timezone
        now = time.time()
        row = {"api_key_id": 20, "group_id": 2, "model": "example-model",
               "created_at": datetime.fromtimestamp(now - 10, timezone.utc).isoformat(),
               "output_tokens": 12}
        api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
        self.addCleanup(api.close)
        api.request = Mock(side_effect=[
            {"items": [{**row, "group_id": 1}], "pages": 3},
            {"items": [row], "pages": 3},
        ])
        evidence = api.usage_outputs(20, 2, "example-model", now - 60)
        self.assertEqual(len(evidence), 1)
        self.assertEqual([call.kwargs["params"]["page"] for call in api.request.call_args_list], [1, 2])

    def test_usage_evidence_does_not_hide_incomplete_or_invalid_pages(self):
        api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
        self.addCleanup(api.close)
        api.request = Mock(side_effect=[{"items": [], "pages": 2}, AutomationError("读取失败")])
        with self.assertRaises(AutomationError):
            api.usage_outputs(20, 2, "example-model", time.time() - 60)
        for pages in ("invalid", -1, float("inf")):
            api.request = Mock(return_value={"items": [], "pages": pages})
            with self.subTest(pages=pages), self.assertRaises(AutomationError):
                api.usage_outputs(20, 2, "example-model", time.time() - 60)

    def test_cancelled_usage_lookup_sends_no_requests(self):
        api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
        self.addCleanup(api.close)
        api.request = Mock()
        with self.assertRaisesRegex(AutomationError, "已停止"):
            api.usage_outputs(20, 2, "example-model", time.time() - 60, cancelled=lambda: True)
        api.request.assert_not_called()

    def test_usage_lookup_discards_late_evidence_after_cancellation(self):
        from datetime import datetime, timezone
        now = time.time()
        row = {"api_key_id": 20, "group_id": 2, "model": "example-model",
               "created_at": datetime.fromtimestamp(now - 10, timezone.utc).isoformat(),
               "output_tokens": 12}
        for items in ([], [row]):
            with self.subTest(has_evidence=bool(items)):
                api = AccountAPI("https://aihub.dog", "test@example.invalid", "example")
                self.addCleanup(api.close)
                cancelled = Mock(side_effect=[False, True])
                api.request = Mock(return_value={"items": items, "pages": 3})
                with self.assertRaisesRegex(AutomationError, "已停止"):
                    api.usage_outputs(20, 2, "example-model", now - 60, cancelled=cancelled)
                self.assertEqual(api.request.call_count, 1)

    def test_zero_budget_and_round_limits_are_unlimited(self):
        self.settings.update(daily_budget_usd=0, daily_test_limit=0)
        for _ in range(3):
            self.store.reserve(self.scope, 1, self.settings, "q", EXPECTED, self.now, 3)
        self.assertEqual(self.store.budget(self.scope, self.settings, self.now)["rounds"], 3)
        self.settings["daily_test_limit"] = 3
        with self.assertRaises(AutomationError):
            self.store.reserve(self.scope, 1, self.settings, "q", EXPECTED, self.now, 3)

    def test_manual_current_detection_ignores_missing_market_range(self):
        self.settings.update(quality_enabled=True, daily_budget_usd=0)
        self.snapshot.update(missing_ranges=["24h"], warning="部分指标暂缺，等待刷新")
        self.snapshot["all_providers"] = [self.snapshot["all_providers"][1]]

        result = self.tick(manual=True, manual_current=True)

        self.assertEqual(result["iq"], "passed")
        self.assertEqual(result["last_test"]["group_id"], 1)
        self.assertEqual(self.api.switches, [])
        self.assertEqual(self.probe.call_count, 2)

    def test_ranked_scan_uses_display_order_and_advances_after_wrong_answer(self):
        self.settings.update(quality_enabled=True, daily_budget_usd=0)
        self.grade_by_group = lambda group: 30 if group == 1 else 90
        self.probe.side_effect = ['52\n' + DRAWING, DRAWING, DRAWING,
                                 '21\n' + DRAWING, DRAWING, DRAWING]
        updates = []
        result = self.tick(manual=True, progress=updates.append)
        self.assertEqual(result["current_group"], "Target")
        self.assertEqual(result["iq"], "passed")
        self.assertEqual(self.api.switches, [(10, 2)])
        records, _ = self.store.history(self.scope)
        self.assertEqual([(r["group_id"], r["status"]) for r in reversed(records)], [(1, "failed"), (2, "passed")])
        self.assertTrue(any(item.get("testing_group") == "Target" for item in updates))

    def test_ranked_scan_stops_at_first_pass_even_if_second_is_cheaper(self):
        self.settings["quality_enabled"] = True
        result = self.tick(manual=True)
        self.assertEqual(result["group_id"], 1)
        self.assertEqual(result["iq"], "passed")
        self.assertEqual(self.probe.call_count, len(TASKS))
        self.assertEqual(self.api.switches, [])

    def test_ranked_scan_advances_after_unknown_without_calling_it_failed(self):
        self.settings["quality_enabled"] = True
        self.probe.side_effect = [ProbeError("Temporary connection failure"), ProbeError("Temporary connection failure"), DRAWING,
                                 '21\n' + DRAWING, DRAWING, DRAWING]
        result = self.tick(manual=True)
        self.assertEqual(result["iq"], "passed")
        records, _ = self.store.history(self.scope)
        self.assertEqual([r["status"] for r in reversed(records)], ["inconclusive", "passed"])

    def test_all_failed_restores_original_group(self):
        self.grade_by_group = lambda group: 30
        self.settings["quality_enabled"] = True
        self.probe.return_value = '52\n' + DRAWING
        result = self.tick(manual=True)
        self.assertEqual(self.api.group, 1)
        self.assertEqual(result["group_id"], 1)
        self.assertIn("均未获得通过", result["message"])
        self.assertEqual(self.api.switches, [(10, 2), (10, 1)])

    def test_ranked_scan_continues_when_usage_becomes_high(self):
        self.grade_by_group = lambda group: 30
        self.settings["quality_enabled"] = True
        def respond(*args):
            self.usage.count = 20
            return '52\n' + DRAWING
        self.probe.side_effect = respond
        result = self.tick(manual=True)
        self.assertEqual(self.api.switches, [(10, 2), (10, 1)])
        self.assertIn("均未获得通过", result["message"])

    def test_expired_persisted_main_health_is_not_hydrated_as_current(self):
        settings = options({"aihub_automation": {
            "mode": "patrol", "enabled": True, "quality_enabled": True,
            "key_id": "10", "model": "test-model",
        }})
        main = {"id": "10", "group_id": 1}
        identity = self.engine._routing_identity(settings, main, main)
        stale_health = {
            "id": 7, "group_id": 1, "identity": identity,
            "status": "passed", "model": "test-model",
            "finished": self.now - 3600,
            "expected": json.dumps(quality_expected(settings)),
        }
        state = {"main_health": stale_health, "probe_models": {}}
        status = {"calls_10m": 0}

        self.engine._hydrate_routing(self.scope, state, settings, main, main, status, self.now)

        self.assertNotIn("main_health", status)
        self.assertNotIn("main_health_group_id", status)
        self.assertNotIn("main_health_test_id", status)

    def test_completed_long_test_does_not_trigger_immediate_repeat(self):
        self.settings.update(mode="observe", quality_enabled=True, auto_switch=False)
        completed = self.finish_long_cycle(manual=False)
        with patch("core.aihub_automation.time.time", return_value=self.now):
            result = self.tick()
        self.probe.assert_not_called()
        self.assertEqual(result["main_health"]["status"], "passed")
        self.assertEqual(result["main_health"]["id"], completed["last_test"]["id"])
        self.assertEqual(result["next_test"], self.now - 1 + self.settings["normal_interval_minutes"] * 60)
        self.assertEqual(result["budget"]["rounds"], 1)

    def test_ranked_scan_reuses_recent_pass_after_long_test(self):
        self.settings["quality_enabled"] = True
        completed = self.finish_long_cycle(manual=True)
        with patch("core.aihub_automation.time.time", return_value=self.now):
            result = self.tick()
        self.probe.assert_not_called()
        self.assertEqual(result["iq"], "passed")
        self.assertEqual(result["last_test"]["id"], completed["last_test"]["id"])
        self.assertEqual(result["next_test"], self.now - 1 + self.settings["normal_interval_minutes"] * 60)
        self.assertEqual(result["budget"]["rounds"], 1)

    def test_recent_explicit_group_pass_does_not_replace_routing_cycle(self):
        self.settings.update(mode="observe", quality_enabled=True, auto_switch=False)
        self.snapshot["monitored_providers"] = self.snapshot["all_providers"][:1]
        with patch("core.aihub_automation.time.time", return_value=self.now):
            completed = self.tick(manual=True, manual_group_id=1)
        self.assertEqual(completed["last_test"]["status"], "passed")
        self.assertFalse(self.store.state(self.scope).get("routing_cycle"))
        self.probe.reset_mock()

        with patch("core.aihub_automation.time.time", return_value=self.now + 1):
            result = self.tick(1)
        self.assertEqual(self.probe.call_count, len(TASKS))
        self.assertEqual(result["main_health"]["status"], "passed")
        self.assertNotEqual(result["main_health"]["id"], completed["last_test"]["id"])
        self.assertTrue(self.store.state(self.scope).get("routing_cycle"))
        self.assertEqual(result["budget"]["rounds"], 2)

    def test_budget_exhaustion_restores_original_after_failed_candidate(self):
        self.grade_by_group = lambda group: 30
        self.settings.update(quality_enabled=True, daily_budget_usd=0.20, cooldown_minutes=0)
        self.snapshot["monitored_providers"].reverse()
        self.probe.return_value = '52\n' + DRAWING
        result = self.tick(manual=True)
        self.assertEqual(self.api.group, 1)
        self.assertEqual(self.api.switches, [(10, 2), (10, 1)])
        self.assertIn("今日估算已用", result["message"])
        self.assertAlmostEqual(result["budget"]["estimated"], 0.15)
        self.assertEqual(result["budget"]["rounds"], 1)
        self.assertEqual(self.probe.call_count, len(TASKS))
        record = self.store.latest(self.scope, 2, self.settings["model"], self.settings["effort"])
        self.assertAlmostEqual(record["reserved"], 0.15)
        self.assertAlmostEqual(record["accounted"], 0.15)

    def test_cancelled_scan_restores_confirmed_temporary_binding(self):
        self.settings["quality_enabled"] = True
        self.snapshot["monitored_providers"].reverse()
        cancelled = False

        def respond(*args):
            nonlocal cancelled
            cancelled = True
            return '52\n' + DRAWING

        self.probe.side_effect = respond
        self.tick(manual=True, cancelled=lambda: cancelled)
        self.assertEqual(self.api.switches, [(10, 2), (10, 1)])

    def test_scan_does_not_restore_while_requests_are_in_flight(self):
        self.grade_by_group = lambda group: 30
        self.settings["quality_enabled"] = True
        self.snapshot["monitored_providers"].reverse()

        def respond(*args):
            self.api.concurrency = 1
            return '52\n' + DRAWING

        self.probe.side_effect = respond
        result = self.tick(manual=True)
        self.assertEqual(self.api.switches, [(10, 2)])
        self.assertEqual(result["group_id"], 2)
        self.assertIn("请求处理中", result["message"])

    def test_external_change_during_scan_is_not_overwritten(self):
        self.settings["quality_enabled"] = True
        self.snapshot["monitored_providers"].reverse()
        def respond(*args):
            self.api.group = 1
            return '21\n' + DRAWING
        self.probe.side_effect = respond
        result = self.tick(manual=True)
        self.assertEqual(self.api.group, 1)
        self.assertEqual(self.api.switches, [(10, 2)])
        self.assertNotEqual(result["iq"], "passed")

    def test_excluded_first_candidate_is_skipped(self):
        self.settings["quality_enabled"] = True
        self.snapshot["excluded_codes"] = ["Current"]
        result = self.tick(manual=True)
        self.assertEqual(result["group_id"], 2)
        self.assertEqual(self.probe.call_count, len(TASKS))

    def test_excluded_current_group_is_not_tested_during_switch_guards(self):
        for guard in ("cooldown", "concurrent", "switch_disabled"):
            with self.subTest(guard=guard):
                self.settings.update(quality_enabled=True, auto_switch=guard != "switch_disabled",
                                     mode="off" if guard == "switch_disabled" else "automatic")
                self.usage.count = 6
                self.api.concurrency = int(guard == "concurrent")
                self.store.save_state(self.scope, {
                    "group_id": 1, "last_switch": self.now if guard == "cooldown" else 0,
                })
                self.snapshot["excluded_codes"] = ["Current"]
                result = self.tick(manual=guard != "switch_disabled")
                expected_reason = "冷却" if guard == "cooldown" else "剔除"
                self.assertIn(expected_reason, result["message"] + " " + result["routing"])
                self.assertEqual(result["iq"], "unknown")
                self.assertIsNone(result.get("last_test"))
                self.probe.assert_not_called()
                self.assertFalse(self.api.switches)
                self.assertEqual(self.api.group, 1)
                self.assertIsNone(self.store.latest(self.scope, 1, self.settings["model"], self.settings["effort"]))

    def test_live_exclusion_retains_all_returned_drawings_and_cannot_pass(self):
        for ranked in (False, True):
            with self.subTest(ranked=ranked):
                self.settings.update(quality_enabled=True, auto_switch=ranked)
                live = copy.deepcopy(self.snapshot)
                self.snapshot["monitored_providers"] = self.snapshot["all_providers"][:1]
                live["monitored_providers"] = live["all_providers"][:1]
                self.store.save_state(self.scope, {"group_id": 1})
                def respond(*args):
                    live["excluded_codes"] = ["Current"]
                    return '21\n' + DRAWING
                self.probe.reset_mock()
                self.probe.side_effect = respond
                result = self.tick(manual=True, snapshot_reader=lambda: live)
                self.assertEqual(self.probe.call_count, len(TASKS))
                self.assertNotEqual(result["iq"], "passed")
                record = self.store.latest(self.scope, 1, self.settings["model"], self.settings["effort"])
                self.assertEqual(record["status"], "inconclusive")
                self.assertIn("已剔除", record["detail"])
                results = json.loads(record["answer"])
                self.assertEqual(results["人体骨架"]["billing"], "received")
                self.assertEqual(results["世界地图"]["billing"], "received")

    def test_live_exclusion_of_current_candidate_is_checked_without_switch(self):
        self.settings["quality_enabled"] = True
        self.snapshot["monitored_providers"] = self.snapshot["all_providers"][:1]
        live = copy.deepcopy(self.snapshot)
        live["excluded_codes"] = ["Current"]
        result = self.tick(manual=True, snapshot_reader=lambda: live)
        self.probe.assert_not_called()
        self.assertFalse(self.api.switches)
        self.assertNotEqual(result["iq"], "passed")

    def test_interrupted_round_retains_partial_results_and_estimate(self):
        test_id = self.store.reserve(self.scope, 1, self.settings, "q", EXPECTED, self.now, 3)
        results = {"composite": {"svg": DRAWING, "billing": "received"}}
        self.store.save_partial(test_id, results)
        self.store.recover_interrupted()
        row = self.store.latest(self.scope, 1, self.settings["model"], self.settings["effort"])
        self.assertEqual(row["status"], "inconclusive")
        self.assertEqual(json.loads(row["answer"]), results)
        self.assertAlmostEqual(row["accounted"], 0.15)

    def test_invalid_site_cannot_receive_credentials(self):
        for site in ("https://example.invalid", "http://aihub.dog", "https://aihub.dog@evil.invalid", "https://aihub.dog/path"):
            with self.assertRaises(AutomationError):
                valid_base_url(site)


if __name__ == "__main__":
    unittest.main()
