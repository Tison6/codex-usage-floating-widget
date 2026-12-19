"""Exercise automatic routing cycles through tick with local account fixtures."""

import copy
import json
import time
import unittest
from collections import Counter
from unittest.mock import Mock, patch

from core.aihub_automation import AutomationEngine, AutomationStore, options, quality_expected, scope_for
from core.aihub_quality import TASKS
from core.aihub_alerts import iq_role_states
from core.aihub_visual_review import SCORE_POLICY_VERSION
from tests import test_key_roles


class RoutingCycleTests(unittest.TestCase):
    def setUp(self):
        test_key_roles.KeyRoleTests.setUp(self)
        self.settings["mode"] = "automatic"
        self.now = time.time()
        self.rows = {row["group_id"]: row for row in self.snapshot["all_providers"]}
        for group, price in ((1, 0.50), (2, 0.40), (3, 1.00)):
            self.rows[group].update(reference_model=self.settings["reference_model"],
                                    effective_input_price_by_range={"1h": price})
        self.api.groups = Mock(return_value=[
            {"id": group, "public_code": f"S00{group}-Pro"} for group in range(1, 5)
        ])
        self.outcomes = {}
        self.attempts = Counter()
        self.checked_groups = []
        self.checked_keys = []
        self.checked_tasks = []
        self.main_bindings_during_checks = []
        self.engine._run_benchmark = Mock(side_effect=self.benchmark)

    def benchmark(self, settings, key, cancelled, *args, **kwargs):
        group = int(key["group_id"])
        self.checked_groups.append(group)
        self.checked_keys.append(str(key["id"]))
        self.checked_tasks.append(settings.get("single_task"))
        self.main_bindings_during_checks.append(self.api.bindings[20])
        outcomes = self.outcomes.get(group, ["passed"])
        outcome = outcomes[min(self.attempts[group], len(outcomes) - 1)]
        self.attempts[group] += 1
        task_statuses = {
            "passed": ("passed", "passed", "passed"),
            "partial": ("passed", "inconclusive"),
            "failed": ("failed", "failed", "failed"),
            "inconclusive": ("inconclusive", "inconclusive", "inconclusive"),
        }[outcome]
        verdicts = {
            name: {"status": status, "score": 90 if status == "passed" else None if status == "inconclusive" else 40,
                   "reason": "fixture verdict"}
            for (name, _, _), status in zip(TASKS, task_statuses)
        }
        selected_task = settings.get("single_task")
        if selected_task:
            verdicts = {selected_task: verdicts[selected_task]}
        # Exercise drawing parsing, reviewer validation and numeric aggregation.
        with patch.object(self.engine, "probe", Mock(return_value="21\n" + test_key_roles.SVG)), \
                patch.object(self.engine, "reviewer", lambda *args: verdicts):
            return AutomationEngine._run_benchmark(self.engine, settings, key, cancelled, *args, **kwargs)

    def cycle(self, manual=False, manual_group_id=None, cancelled=lambda: False,
              progress=None, snapshot_reader=None, config_reader=None):
        self.snapshot["fetched_at"] = self.now
        with patch("core.aihub_automation.time.time", return_value=self.now):
            return self.engine.tick(self.config, self.snapshot, manual=manual, now=self.now,
                                    manual_group_id=manual_group_id, cancelled=cancelled,
                                    progress=progress, snapshot_reader=snapshot_reader,
                                    config_reader=config_reader)

    def cooldown(self):
        state = self.store.state(self.scope)
        state.update(main_key_id="20", main_group_id=3, main_last_switch=self.now - 60)
        self.store.save_state(self.scope, state)

    def pending_winner(self):
        cancelled = False

        def defer_after_decision(status):
            nonlocal cancelled
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                cancelled = True

        result = self.cycle(cancelled=lambda: cancelled, progress=defer_after_decision)
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        state = self.store.state(self.scope)
        self.assertTrue(state.get("routing_candidate"))
        self.assertTrue(state.get("main_health"))
        self.assertTrue(state.get("routing_cycle"))
        return result, state

    def record_patrol_result(self, group_id, finished, outcome="failed"):
        keys = {str(key["id"]): key for key in self.api.keys()}
        run_id = self.store.start_run(self.scope, keys["20"], keys["10"], finished - 1)
        settings = options(self.config)
        test_id = self.store.reserve(
            self.scope, group_id, settings, "patrol fixture",
            quality_expected(settings), finished - 1, request_count=1, run_id=run_id)
        self.store.finish(test_id, outcome, "{}", "patrol fixture", finished)
        self.store.finish_run(self.scope, run_id, list(keys.values()), "patrol fixture", finished)

    def test_actual_main_binding_is_checked_before_displayed_candidates(self):
        self.assertIn(3, [row["group_id"] for row in self.snapshot["monitored_providers"]])
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.checked_keys, ["10", "10"])
        self.assertEqual(self.main_bindings_during_checks, [3, 3])
        self.assertEqual(self.api.switches, [(10, 3), (10, 1), (20, 1)])
        self.assertEqual(result["main_group_id"], 1)

    def test_first_healthy_main_check_also_establishes_a_tested_backup(self):
        self.settings["high_frequency_count"] = 2
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.rows[1]["effective_multiplier"] = 0.18
        self.rows[2]["effective_multiplier"] = 0.24
        self.api.concurrency[10] = 1
        self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.api.concurrency[10] = 0
        self.now += 1
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.checked_keys, ["20", "10"])
        self.assertEqual(result["standby_group"], self.rows[1]["code"])
        self.assertEqual(self.api.bindings[20], 3)
        self.now += 1
        status = self.cycle()
        self.assertEqual(self.checked_groups, [3, 1, 2])
        self.assertEqual(status["coverage_group"], self.rows[2]["code"])

    def test_high_frequency_standby_uses_configured_patrol_validity(self):
        self.settings["high_frequency_count"] = 2
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.usage.health.return_value = dict(
            unstable=False, success_60s=1.0, success_10s=1.0,
            count_60s=40, count_10s=20)
        self.rows[1]["effective_multiplier"] = 0.18
        self.api.concurrency[10] = 1
        self.cycle()
        self.api.concurrency[10] = 0
        self.now += 1
        self.cycle()
        self.now += self.settings["high_interval_minutes"] * 60 + 1

        result = self.cycle()

        self.assertEqual(self.checked_groups, [3, 1, 3, 1])
        self.assertEqual(result["standby_group"], self.rows[1]["code"])
        self.assertLess(self.now - result["last_test"]["finished"],
                        self.settings["patrol_result_ttl_minutes"] * 60)
        first_standby_task = self.checked_tasks[1]
        second_standby_task = self.checked_tasks[3]
        self.assertNotEqual(first_standby_task, second_standby_task)
        self.assertEqual(second_standby_task, TASKS[1][0])

        self.checked_groups.clear()
        self.checked_tasks.clear()
        self.now += self.settings["high_interval_minutes"] * 60 + 1
        self.cycle()

        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.checked_tasks[1], first_standby_task)

    def test_high_frequency_inconclusive_retry_alternates_task(self):
        self.settings["high_frequency_count"] = 2
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.outcomes[3] = ["inconclusive", "inconclusive", "inconclusive"]
        self.rows[1]["effective_multiplier"] = 0.18
        self.cycle()

        self.assertEqual(self.checked_groups[:3], [3, 3, 3])
        self.assertEqual(self.checked_tasks[:3], [TASKS[0][0], TASKS[1][0], TASKS[0][0]])

    def test_high_frequency_failure_uses_fresh_standby_before_another_candidate_probe(self):
        self.settings["high_frequency_count"] = 2
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.outcomes[3] = ["passed", "failed"]
        self.api.concurrency[10] = 1
        self.cycle()
        self.api.concurrency[10] = 0
        self.now += 30
        self.cycle()
        self.now += self.settings["high_interval_minutes"] * 60 - 30
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1, 3, 1, 2])
        self.assertEqual(self.checked_keys, ["20", "10", "20", "20", "10"])
        self.assertEqual(self.main_bindings_during_checks, [3, 3, 3, 1, 1])
        self.assertEqual(self.api.bindings[20], 1)

    def test_busy_high_frequency_main_switches_without_waiting_and_rechecks_after_switch(self):
        self.settings.update(high_frequency_count=2, high_interval_minutes=5, patrol_result_ttl_minutes=30)
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.outcomes[3] = ["passed", "failed"]
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.now += 301
        self.api.concurrency[20] = 1
        switched = self.cycle()
        self.assertEqual(switched["main_group_id"], 1)
        self.assertEqual(self.api.bindings[20], 1)
        self.assertEqual(self.checked_groups, [3, 1, 3, 1, 2])
        self.now += 320
        self.api.concurrency[20] = 0
        self.cycle()
        self.assertEqual(self.checked_groups[:4], [3, 1, 3, 1])
        self.assertEqual(self.checked_keys[3], "20")
        self.assertEqual(self.api.switches.count((20, 1)), 1)

    def test_queued_standby_expiring_during_final_readback_is_not_promoted(self):
        self.settings.update(high_frequency_count=2, high_interval_minutes=5, patrol_result_ttl_minutes=30)
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.outcomes[3] = ["passed", "failed"]
        self.cycle()
        expiry = self.now + 30 * 60
        self.now = expiry - 1
        self.api.concurrency[20] = 1
        self.snapshot["fetched_at"] = self.now
        with patch("core.aihub_automation.time.time", return_value=self.now) as clock:
            def expire(status):
                if (status.get("decision") or {}).get("action") == "switch":
                    clock.return_value = expiry

            result = self.engine.tick(self.config, self.snapshot, progress=expire)
        self.assertIn("过期", result["main_message"])
        self.assertNotIn((20, 1), self.api.switches)

    def test_main_request_does_not_defer_backup_promotion_until_recheck(self):
        self.settings.update(high_frequency_count=2, high_interval_minutes=5, patrol_result_ttl_minutes=30)
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.outcomes[3] = ["passed", "failed"]
        self.cycle()
        self.now += 301
        self.api.concurrency[20] = 1
        result = self.cycle()
        self.assertEqual(result["main_group_id"], 1)
        self.assertEqual(self.api.bindings[20], 1)
        self.assertIn((20, 1), self.api.switches)
        self.assertNotIn("switch_waiting", result)

    def test_metrics_recovery_retries_without_a_fictitious_completed_cycle(self):
        self.snapshot["warning"] = "部分指标暂缺，等待刷新"
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertFalse(self.store.state(self.scope).get("routing_cycle"))
        self.snapshot["warning"] = ""
        self.now += 30
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertTrue(self.store.state(self.scope).get("routing_cycle"))

    def test_another_rows_pending_metrics_do_not_block_ready_candidates(self):
        self.rows[2]["metrics_pending"] = True
        self.snapshot.update(warning="部分指标暂缺，等待刷新",
                             provenance={"ranges": ["1h", "6h", "24h", "7d"]},
                             missing_ranges=[], pending_metric_codes=[self.rows[2]["code"]])
        self.cycle(snapshot_reader=lambda: self.snapshot)
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.switches, [(10, 3), (10, 1), (20, 1)])

    def test_pending_first_candidate_is_skipped_despite_full_range_coverage(self):
        self.rows[1]["metrics_pending"] = True
        self.snapshot.update(warning="部分指标暂缺，等待刷新",
                             provenance={"ranges": ["1h", "6h", "24h", "7d"]},
                             missing_ranges=[], pending_metric_codes=[self.rows[1]["code"]])
        self.cycle(snapshot_reader=lambda: self.snapshot)
        self.assertEqual(self.checked_groups, [3, 2])
        self.assertEqual(self.api.bindings[20], 2)

    def test_provider_attributed_missing_range_only_skips_that_provider(self):
        self.rows[2]["metrics_pending"] = True
        self.snapshot.update(warning="部分指标暂缺，等待刷新",
                             provenance={"ranges": ["1h", "6h", "24h"]},
                             missing_ranges=["7d"], pending_metric_codes=[self.rows[2]["code"]])
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertNotIn("等待刷新后继续扫描", result["message"])
        self.assertTrue(self.store.state(self.scope).get("routing_cycle"))

    def test_unattributed_missing_range_blocks_scan_until_recovery(self):
        self.snapshot.update(warning="", provenance={"ranges": ["1h", "6h", "24h"]},
                             missing_ranges=["7d"], pending_metric_codes=[])
        result = self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertIn("7d", result["message"])
        self.assertFalse(self.store.state(self.scope).get("routing_cycle"))
        self.snapshot.update(missing_ranges=[],
                             provenance={"ranges": ["1h", "6h", "24h", "7d"]})
        self.now += 30
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])

    def test_six_hour_coverage_forces_top10_plus_featured_and_prioritizes_missing(self):
        providers = [
            {**self.rows[1], "group_id": group, "code": f"G{group:02d}",
             "is_online": True, "metrics_pending": False}
            for group in range(1, 13)
        ]
        self.api.groups = Mock(return_value=[{"id": group} for group in range(1, 13)])
        self.engine.api = self.api
        settings = {**options(self.config), "candidate_pool": "featured",
                    "featured_providers": ["G12"]}
        identity = "coverage-identity"
        latest = {
            str(group): {"finished": self.now - 60 * 60, "identity": identity, "status": "passed"}
            for group in range(1, 11)
        }
        self.store.latest_automatic_tests = Mock(return_value=latest)
        snapshot = {"monitored_providers": providers, "candidate_providers": providers}

        candidate, total, pending, _standby = self.engine._coverage_candidate(
            snapshot, settings, self.scope, identity, self.now)

        self.assertEqual(candidate["code"], "G12")
        self.assertEqual((total, pending), (11, 1))

        latest["12"] = {"finished": self.now - 60 * 60, "identity": identity, "status": "passed"}
        latest["7"] = {"finished": self.now - 7 * 60 * 60, "identity": identity, "status": "failed"}
        candidate, total, pending, _standby = self.engine._coverage_candidate(
            snapshot, settings, self.scope, identity, self.now)

        self.assertEqual(candidate["code"], "G07")
        self.assertEqual((total, pending), (11, 1))

    def test_six_hour_coverage_prefers_cheapest_due_group_below_valid_standby(self):
        providers = [
            {**self.rows[1], "group_id": group, "code": f"G{group:02d}",
             "is_online": True, "metrics_pending": False}
            for group in range(1, 13)
        ]
        self.api.groups = Mock(return_value=[{"id": group} for group in range(1, 13)])
        self.engine.api = self.api
        settings = {**options(self.config), "candidate_pool": "featured",
                    "featured_providers": ["G12"]}
        identity = "coverage-identity"
        expected = json.dumps(quality_expected(settings))
        latest = {
            str(group): {"finished": self.now - 60 * 60, "identity": identity, "status": "passed"}
            for group in range(1, 11)
        }
        latest["1"] = {
            "finished": self.now - 60, "identity": identity, "status": "passed",
            "expected": expected, "score_review_current": True,
            "score_review_completed": True, "review_status": "passed",
        }
        latest["7"] = {"finished": self.now - 7 * 60 * 60,
                        "identity": identity, "status": "failed"}
        providers[0]["effective_multiplier"] = 0.08
        providers[6]["effective_multiplier"] = 0.09
        providers[11]["effective_multiplier"] = 0.04
        self.store.latest_automatic_tests = Mock(return_value=latest)
        snapshot = {"monitored_providers": providers, "candidate_providers": providers}

        candidate, total, pending, standby = self.engine._coverage_candidate(
            snapshot, settings, self.scope, identity, self.now, main_group_id=2)

        self.assertEqual(candidate["code"], "G12")
        self.assertEqual((total, pending), (11, 2))
        self.assertEqual(standby[0], "G01")

    def test_six_hour_coverage_runs_during_high_frequency_when_keys_are_idle(self):
        self.usage.activity.return_value = {"count_10m": 1, "count_30m": 1}
        main_price = self.rows[3]["effective_input_price_by_range"]["1h"]
        for row in self.rows.values():
            row["effective_multiplier"] = self.rows[3]["effective_multiplier"]
            row["effective_input_price_by_range"]["1h"] = main_price

        first_status = self.cycle()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(first_status["main_health"]["status"], "passed")
        self.checked_groups.clear()
        self.settings["high_frequency_count"] = 1
        self.usage.activity.return_value = {"count_10m": 1, "count_30m": 1}
        self.snapshot["monitored_providers"] = self.snapshot["all_providers"]
        self.snapshot["candidate_providers"] = self.snapshot["all_providers"]
        self.now += 1

        status = self.cycle()

        self.assertEqual(self.checked_groups, [1])
        self.assertTrue(status["high_monitor"])
        self.assertEqual(status["standby_group"], self.rows[1]["code"])
        self.checked_groups.clear()
        self.now += 1

        status = self.cycle()

        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(status["coverage_group"], self.rows[2]["code"])
        self.assertEqual(status["coverage_total"], 3)
        self.assertEqual(status["coverage_pending"], 1)
        self.assertEqual(status["main_health"]["group_id"], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.store.state(self.scope)["routing_cycle"]["identity"],
                         self.store.state(self.scope)["main_health"]["identity"])

    def test_six_hour_coverage_checks_one_candidate_and_restores_test_key(self):
        self.settings.update(mode="automatic", candidate_pool="featured", featured_providers=["S002-Pro"])
        self.config["aihub_candidate_pool"] = "featured"
        self.config["aihub_featured_providers"] = ["S002-Pro"]
        self.api.bindings[10] = 2
        self.engine.api = self.api
        settings = options(self.config)
        keys = {str(item["id"]): item for item in self.api.keys()}
        identity = self.engine._routing_identity(settings, keys["20"], keys["10"])
        state = self.store.state(self.scope)
        state.update(main_key_id=20, main_group_id=3, group_id=2,
                     routing_cycle={"identity": identity, "finished": self.now - 30,
                                    "expected": json.dumps(quality_expected(settings))})
        status = {"calls_10m": 6, "high_monitor": False, "unstable": False,
                  "main_health": {"id": 9001, "status": "passed"}}

        self.engine._ranked_quality(
            settings, self.snapshot, status, state, keys["10"], self.scope, self.now,
            lambda: False, False, None, None, coverage_scan=True, coverage_group_id=1)

        self.assertEqual(self.checked_groups, [1])
        self.assertEqual(self.checked_keys, ["10"])
        self.assertEqual(self.api.bindings[10], 2)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(status["coverage_group"], self.rows[1]["code"])
        self.assertEqual(status["main_health"]["id"], 9001)
        self.assertEqual(state["routing_cycle"]["identity"], identity)
        self.assertNotIn("routing_candidate", state)

    def test_top10_plus_featured_pool_keeps_display_order_and_deduplicates(self):
        providers = [
            {**self.rows[1], "group_id": group, "code": f"G{group:02d}"}
            for group in range(1, 13)
        ]
        self.config.update(aihub_candidate_pool="top10_featured",
                           aihub_featured_providers=["G03", "G12"])
        snapshot = {"monitored_providers": providers, "candidate_providers": providers}
        settings = options(self.config)
        self.assertEqual(settings["candidate_pool"], "top10_featured")
        selected = AutomationEngine._candidate_rows(snapshot, settings)
        self.assertEqual([row["code"] for row in selected],
                         [f"G{group:02d}" for group in range(1, 11)] + ["G12"])

    def test_candidate_becoming_pending_before_switch_cannot_receive_test_traffic(self):
        reads = []
        completed = []
        benchmark = self.engine._run_benchmark.side_effect

        def finish_benchmark(settings, key, *args, **kwargs):
            result = benchmark(settings, key, *args, **kwargs)
            completed.append(int(key["group_id"]))
            return result

        self.engine._run_benchmark.side_effect = finish_benchmark

        def read_snapshot():
            if completed == [3]:
                reads.append(True)
                if len(reads) >= 2:
                    self.rows[1]["metrics_pending"] = True
                    self.snapshot.update(warning="部分指标暂缺，等待刷新",
                                         provenance={"ranges": ["1h", "6h", "24h", "7d"]},
                                         pending_metric_codes=[self.rows[1]["code"]])
            return self.snapshot

        self.cycle(snapshot_reader=read_snapshot)
        self.assertGreaterEqual(len(reads), 2)
        self.assertNotIn(1, self.checked_groups)
        self.assertNotIn((20, 1), self.api.switches)

    def test_stale_and_invalid_snapshot_times_cannot_move_keys(self):
        for value in (None, "bad", float("nan"), float("inf"), self.now + 1, self.now - 181):
            with self.subTest(value=value):
                live = {**self.snapshot, "fetched_at": value}
                self.cycle(snapshot_reader=lambda: live)
                self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))
                self.assertEqual(self.checked_groups, [])

    def test_streamed_authentication_or_rate_limit_stops_repeated_paid_rounds(self):
        from core.aihub_automation import ProbeError

        self.engine._run_benchmark = Mock(side_effect=lambda *args, **kwargs:
            AutomationEngine._run_benchmark(self.engine, *args, **kwargs))
        self.engine.probe = Mock(side_effect=ProbeError("上游限流（rate_limit_exceeded）",
                                                       code="rate_limit_exceeded"))
        self.cycle()
        self.assertEqual(self.engine._run_benchmark.call_count, 1)
        self.assertEqual(self.engine.probe.call_count, len(TASKS))
        self.assertEqual(self.api.bindings[20], 3)

    def test_run_links_each_round_to_frozen_key_roles_and_confirmed_operations(self):
        result = self.cycle()
        rounds, _ = self.store.history(self.scope)
        self.assertEqual(len(rounds), 2)
        self.assertEqual({row["run_id"] for row in rounds}, {result["run_id"]})
        run = rounds[0]["routing_run"]
        self.assertEqual(run["roles"]["main"], {
            "key_id": "20", "name": "自动", "before_group_id": 3, "after_group_id": 1})
        self.assertEqual(run["roles"]["test"]["name"], "测试")
        self.assertEqual([row["key_role"] for row in run["switches"]], ["test", "test", "main"])
        self.assertTrue(all(row["status"] == "confirmed" for row in run["switches"]))
        self.assertEqual(run["switches"][-1]["test_id"], rounds[0]["id"])
        self.settings["main_key_id"] = "30"
        saved = self.store.record(self.scope, rounds[0]["id"])["routing_run"]
        self.assertEqual(saved["roles"]["main"]["key_id"], "20")
        self.assertNotIn("private-test-secret", json.dumps(saved))

    def test_run_records_main_unchanged_reason_in_observation_mode(self):
        self.settings["mode"] = "observe"
        self.cycle()
        row = self.store.history(self.scope)[0][0]
        run = row["routing_run"]
        self.assertEqual(run["roles"]["main"]["after_group_id"], 3)
        self.assertIn("观察模式", run["detail"]["main"])
        self.assertTrue(all(event["key_role"] == "test" for event in run["switches"]))

    def test_explicit_manual_round_records_restoration_and_preserves_main(self):
        self.outcomes[2] = ["failed"]
        self.cycle(manual=True, manual_group_id=2)
        row = self.store.history(self.scope)[0][0]
        run = row["routing_run"]
        self.assertTrue(run["manual"])
        self.assertEqual(run["roles"]["main"]["after_group_id"], 3)
        self.assertIn("手动检测指定分组", run["detail"]["main"])
        self.assertEqual([(item["old_group"], item["new_group"]) for item in run["switches"]], [(1, 2), (2, 1)])

    def test_default_featured_pool_scans_four_defaults_in_displayed_order(self):
        self.config.pop("aihub_candidate_pool")
        featured = {2: "S108-Mix", 4: "S100-Plus-2", 5: "S064-Plus-3", 6: "S045-Pro"}
        for group, code in featured.items():
            self.rows[group] = {**self.rows[1], "group_id": group, "code": code,
                                "effective_multiplier": 0.08}
        self.snapshot["all_providers"] = list(self.rows.values())
        self.snapshot["monitored_providers"] = [self.rows[group] for group in (1, 5, 2, 6, 4)]
        self.api.groups.return_value = [{"id": group} for group in range(1, 7)]
        self.outcomes.update({5: ["failed"], 2: ["failed"], 6: ["failed"]})

        self.assertEqual(options(self.config)["candidate_pool"], "featured")
        self.assertEqual(set(options(self.config)["featured_providers"]), set(featured.values()))
        self.cycle()
        self.assertEqual(self.checked_groups, [5, 2, 6, 4])
        self.assertEqual(self.api.bindings[20], 4)
        self.assertEqual([row["group_id"] for row in self.snapshot["monitored_providers"]],
                         [1, 5, 2, 6, 4])

    def test_default_pool_skips_outside_main_and_requires_displayed_featured(self):
        self.config.pop("aihub_candidate_pool")
        self.rows[1]["code"] = "S108-Mix"
        self.snapshot["monitored_providers"] = [self.rows[2]]
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_empty_featured_pool_never_automatically_checks_main(self):
        self.config.update(aihub_candidate_pool="featured", aihub_featured_providers=[])
        result = self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))
        self.assertEqual(result["main_scope"], "outside_pool")
        self.assertIn("所选池外", result["main_message"])

    def test_outside_main_waits_for_cooldown_before_scanning_pool(self):
        self.config.update(aihub_candidate_pool="featured",
                           aihub_featured_providers=[self.rows[1]["code"], self.rows[2]["code"]])
        self.cooldown()
        result = self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))
        self.assertIn("冷却", result["main_message"])

    def test_outside_main_does_not_bypass_normal_cost_gate(self):
        self.config.update(aihub_candidate_pool="featured",
                           aihub_featured_providers=[self.rows[1]["code"], self.rows[2]["code"]])
        self.rows[1]["effective_input_price_by_range"]["1h"] = 0.95
        self.rows[2]["effective_input_price_by_range"]["1h"] = 0.90
        self.outcomes[3] = ["failed"]
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))

    def test_main_removed_from_live_pool_is_never_temporarily_bound(self):
        def read_snapshot():
            self.snapshot["monitored_providers"] = [self.rows[1], self.rows[2]]
            return self.snapshot

        self.cycle(snapshot_reader=read_snapshot)
        self.assertEqual(self.checked_groups, [1])
        self.assertNotIn((10, 3), self.api.switches)
        self.assertEqual(self.api.bindings[20], 1)

    def test_empty_candidate_providers_does_not_fall_back_to_displayed(self):
        self.snapshot["candidate_providers"] = []
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(self.api.bindings[20], 3)

    def test_candidate_providers_controls_scan_without_hiding_displayed_rows(self):
        self.snapshot["candidate_providers"] = [self.rows[3], self.rows[2]]
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 2])
        self.assertEqual(self.api.bindings[20], 2)
        self.assertEqual([row["group_id"] for row in self.snapshot["monitored_providers"]], [1, 2, 3])

    def test_candidate_providers_is_filtered_against_current_featured_configuration(self):
        self.config.pop("aihub_candidate_pool")
        self.rows[2]["code"] = "S108-Mix"
        self.snapshot["candidate_providers"] = self.snapshot["monitored_providers"][:]
        self.cycle()
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(self.api.bindings[20], 2)

    def test_explicit_manual_group_can_test_outside_default_pool_and_display(self):
        self.config.pop("aihub_candidate_pool")
        self.snapshot.update(monitored_providers=[], candidate_providers=[])
        self.cycle(manual=True, manual_group_id=2, snapshot_reader=lambda: self.snapshot)
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(self.api.bindings[10], 2)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))
        self.assertFalse(self.store.state(self.scope).get("routing_cycle"))

    def test_explicit_manual_group_outside_pool_still_respects_exclusion(self):
        self.config.pop("aihub_candidate_pool")
        self.snapshot.update(monitored_providers=[], candidate_providers=[],
                             excluded_codes=[self.rows[2]["code"]])
        self.cycle(manual=True, manual_group_id=2)
        self.assertEqual(self.checked_groups, [])
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))

    def test_pending_winner_is_invalidated_by_pool_change_even_if_still_eligible(self):
        _, before = self.pending_winner()
        self.api.concurrency[20] = 0
        self.config.update(aihub_candidate_pool="featured",
                           aihub_featured_providers=[self.rows[1]["code"], self.rows[3]["code"]])
        self.outcomes[1] = ["failed"]
        self.checked_groups.clear()
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        after = self.store.state(self.scope)
        self.assertNotEqual(after["main_health"]["identity"], before["main_health"]["identity"])
        self.assertFalse(after.get("routing_candidate"))

    def test_pending_winner_is_invalidated_by_featured_change_even_if_still_eligible(self):
        self.config.update(aihub_candidate_pool="featured",
                           aihub_featured_providers=[self.rows[1]["code"], self.rows[2]["code"], self.rows[3]["code"]])
        _, before = self.pending_winner()
        self.api.concurrency[20] = 0
        self.config["aihub_featured_providers"] = [self.rows[1]["code"], self.rows[3]["code"]]
        self.outcomes[1] = ["failed"]
        self.checked_groups.clear()
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        after = self.store.state(self.scope)
        self.assertNotEqual(after["main_health"]["identity"], before["main_health"]["identity"])
        self.assertFalse(after.get("routing_candidate"))

    def test_pool_change_during_main_inspection_stops_candidate_scan(self):
        def change_pool(*args, **kwargs):
            result = self.benchmark(*args, **kwargs)
            self.config["aihub_candidate_pool"] = "featured"
            return result

        self.engine._run_benchmark.side_effect = change_pool
        self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def assert_pool_change_at_candidate_switch_stops_temporary_binding(self, updated_config):
        self.snapshot["candidate_providers"] = [self.rows[3], self.rows[2]]
        activity = self.usage.activity.return_value
        candidate_switch_started = False
        configuration_changed = False

        def read_activity(*args):
            nonlocal candidate_switch_started
            if self.checked_groups == [3]:
                candidate_switch_started = True
            return activity

        def read_snapshot():
            nonlocal configuration_changed
            if candidate_switch_started and not configuration_changed:
                self.config.update(updated_config)
                configuration_changed = True
            return self.snapshot

        self.usage.activity.side_effect = read_activity
        self.cycle(snapshot_reader=read_snapshot)
        self.assertTrue(configuration_changed)
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.api.switches, [(10, 3), (10, 1)])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_pool_change_in_snapshot_reader_stops_temporary_candidate_binding(self):
        self.assert_pool_change_at_candidate_switch_stops_temporary_binding({
            "aihub_candidate_pool": "featured",
            "aihub_featured_providers": [self.rows[2]["code"]],
        })

    def test_featured_change_in_snapshot_reader_stops_temporary_candidate_binding(self):
        self.config.update(aihub_candidate_pool="featured",
                           aihub_featured_providers=[self.rows[1]["code"], self.rows[2]["code"], self.rows[3]["code"]])
        self.assert_pool_change_at_candidate_switch_stops_temporary_binding({
            "aihub_featured_providers": [self.rows[2]["code"]],
        })

    def test_featured_change_during_candidate_check_prevents_promotion(self):
        self.config.update(aihub_candidate_pool="featured",
                           aihub_featured_providers=[self.rows[1]["code"], self.rows[2]["code"], self.rows[3]["code"]])

        def change_featured(settings, key, cancelled, *args, **kwargs):
            result = self.benchmark(settings, key, cancelled, *args, **kwargs)
            if int(key["group_id"]) == 1:
                self.config["aihub_featured_providers"] = [self.rows[2]["code"]]
            return result

        self.engine._run_benchmark.side_effect = change_featured
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_replaced_live_pool_config_at_final_recheck_blocks_promotion(self):
        live_config = copy.deepcopy(self.config)

        def change_pool(status):
            nonlocal live_config
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                live_config = {**live_config, "aihub_candidate_pool": "featured",
                               "aihub_featured_providers": [self.rows[1]["code"]]}

        self.cycle(progress=change_pool, config_reader=lambda: live_config)
        self.assertEqual(live_config["aihub_candidate_pool"], "featured")
        self.assertEqual(self.config["aihub_candidate_pool"], "displayed")
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_replaced_live_featured_config_at_final_recheck_blocks_promotion(self):
        self.config.update(aihub_candidate_pool="featured",
                           aihub_featured_providers=[self.rows[1]["code"], self.rows[2]["code"], self.rows[3]["code"]])
        live_config = copy.deepcopy(self.config)

        def change_featured(status):
            nonlocal live_config
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                live_config = {**live_config, "aihub_featured_providers": [self.rows[1]["code"]]}

        self.cycle(progress=change_featured, config_reader=lambda: live_config)
        self.assertEqual(live_config["aihub_featured_providers"], [self.rows[1]["code"]])
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_latest_config_reader_blocks_stale_pool_before_first_probe(self):
        live_config = {**self.config, "aihub_candidate_pool": "featured"}
        self.cycle(config_reader=lambda: live_config)
        self.assertEqual(self.checked_groups, [])
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))

    def test_candidate_removed_at_final_recheck_blocks_promotion(self):
        live_snapshot = self.snapshot

        def remove_candidate(status):
            nonlocal live_snapshot
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                live_snapshot = {**self.snapshot, "candidate_providers": []}

        self.cycle(progress=remove_candidate, snapshot_reader=lambda: live_snapshot)
        self.assertIsNot(live_snapshot, self.snapshot)
        self.assertEqual(live_snapshot["candidate_providers"], [])
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_successful_promotion_reuses_candidate_main_baseline_until_due(self):
        self.rows[2]["effective_input_price_by_range"]["1h"] = 0.50
        main_checks = []

        def capture_main_health(status):
            health = status.get("main_health") or {}
            if health.get("group_id") == 3:
                main_checks.append(copy.deepcopy(health))

        result = self.cycle(progress=capture_main_health)
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertTrue(main_checks)
        evidence = copy.deepcopy(result["last_test"])
        previous_identity = main_checks[0]["identity"]
        due_at = evidence["finished"] + self.settings["normal_interval_minutes"] * 60
        switches = self.api.switches[:]
        rounds = self.store.budget(self.scope, self.settings, self.now)["rounds"]
        self.checked_groups.clear()

        for at in (self.now + 1, due_at - 1):
            with self.subTest(at=at):
                self.now = at
                status = self.cycle()
                self.assertEqual(self.checked_groups, [])
                self.assertEqual(self.api.switches, switches)
                self.assertEqual(self.api.bindings[20], 1)
                self.assertEqual(self.store.budget(self.scope, self.settings, self.now)["rounds"], rounds)
                state = self.store.state(self.scope)
                health = state["main_health"]
                self.assertEqual(health["group_id"], 1)
                self.assertEqual(health["status"], "passed")
                self.assertEqual(health["id"], evidence["id"])
                self.assertEqual(health["finished"], evidence["finished"])
                self.assertNotEqual(health["identity"], previous_identity)
                self.assertEqual(state["routing_cycle"]["identity"], health["identity"])
                self.assertEqual(status["main_health"], health)
                self.assertEqual(status["next_test"], due_at)
                self.assertFalse(state.get("routing_candidate"))

        self.now = due_at
        self.cycle()
        self.assertEqual(self.checked_groups, [1])
        self.assertEqual(self.api.switches, switches)
        self.assertEqual(self.api.bindings[20], 1)

    def test_delayed_promotion_preserves_candidate_expiry_across_restart(self):
        self.rows[2]["effective_input_price_by_range"]["1h"] = 0.50
        result, _ = self.pending_winner()
        evidence = copy.deepcopy(result["last_test"])
        interval = self.settings["normal_interval_minutes"] * 60
        due_at = evidence["finished"] + interval
        self.checked_groups.clear()
        self.api.concurrency[20] = 0
        self.now += interval / 2
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(self.api.bindings[20], 1)
        switches = self.api.switches[:]

        self.engine.close()
        self.store = AutomationStore(self.store.path)
        self.engine = AutomationEngine(self.store, self.usage, lambda *args: "placeholder",
                                       lambda *args: self.api, self.probe)
        self.engine._run_benchmark = Mock(side_effect=self.benchmark)
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        state = self.store.state(self.scope)
        self.assertEqual(state["main_health"]["id"], evidence["id"])
        self.assertEqual(state["main_health"]["finished"], evidence["finished"])
        self.assertEqual(state["main_health"]["group_id"], 1)

        self.now = due_at - 1
        status = self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(status["next_test"], due_at)
        self.now = due_at
        self.cycle()
        self.assertEqual(self.checked_groups, [1])
        self.assertEqual(self.api.switches, switches)

    def test_main_binding_missing_from_display_is_outside_automatic_scope(self):
        self.snapshot["monitored_providers"] = [self.rows[1], self.rows[2]]
        self.outcomes[3] = ["failed"]
        self.cycle()
        self.assertEqual(self.checked_groups, [1])
        self.assertEqual(self.api.bindings[20], 1)

    def test_actual_binding_overrides_persisted_main_group(self):
        self.store.save_state(self.scope, {"main_key_id": "20", "main_group_id": 3})
        self.api.bindings[20] = 2
        result = self.cycle()
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(result["main_group_id"], 2)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))

    def test_unknown_main_retries_until_third_attempt_passes(self):
        self.outcomes[3] = ["inconclusive", "inconclusive", "passed"]
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 3, 3, 1])
        self.assertEqual(self.api.bindings[20], 1)

    def test_main_retry_stops_as_soon_as_it_passes(self):
        self.outcomes[3] = ["inconclusive", "passed", "failed"]
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 3, 1])

    def test_main_stops_at_three_unknown_attempts_and_switches_after_candidate_pass(self):
        self.outcomes[3] = ["inconclusive"]
        entries = []
        result = self.cycle(progress=entries.append)
        self.assertEqual(self.checked_groups, [3, 3, 3, 1])
        checks = [entry for entry in entries if "第 " in entry.get("message", "") and "次完成" in entry["message"]]
        self.assertEqual([bool(entry.get("main_health")) for entry in checks], [False, False, False, True])
        self.assertTrue(checks[-1]["main_health"]["retry_exhausted"])
        self.assertEqual(result["main_group_id"], 1)
        self.assertEqual(result["main_health"]["status"], "passed")

    def test_main_retries_stop_when_daily_round_limit_is_reached(self):
        self.settings["daily_test_limit"] = 2
        self.outcomes[3] = ["inconclusive"]
        result = self.cycle()
        self.assertNotIn("main_health", result)
        self.assertEqual(self.checked_groups, [3, 3])
        self.assertEqual(self.store.budget(self.scope, self.settings, self.now)["rounds"], 2)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_main_retries_stop_when_daily_budget_is_exhausted(self):
        self.settings["daily_budget_usd"] = 0.4
        self.outcomes[3] = ["inconclusive"]
        original = self.benchmark

        def billed_benchmark(*args, **kwargs):
            results, outcome, detail = original(*args, **kwargs)
            for value in results.values():
                value["billing"] = "received"
            return results, outcome, detail

        self.engine._run_benchmark.side_effect = billed_benchmark
        result = self.cycle()
        self.assertNotIn("main_health", result)
        self.assertEqual(self.checked_groups, [3, 3])
        budget = self.store.budget(self.scope, self.settings, self.now)
        self.assertEqual(budget["rounds"], 2)
        self.assertAlmostEqual(budget["estimated"], 0.3)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_cancellation_after_main_check_stops_candidates_and_restores_test_key(self):
        cancelled = False

        def cancel_after_main(*args, **kwargs):
            nonlocal cancelled
            result = self.benchmark(*args, **kwargs)
            cancelled = True
            return result

        self.engine._run_benchmark.side_effect = cancel_after_main
        self.cycle(cancelled=lambda: cancelled)
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_exhausted_main_holds_when_no_candidate_passes(self):
        self.outcomes.update({3: ["inconclusive"], 1: ["partial"], 2: ["failed"]})
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 3, 3, 1, 2])
        self.assertEqual(result["main_health"]["status"], "inconclusive")
        self.assertTrue(result["main_health"]["retry_exhausted"])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertEqual(result["decision"]["action"], "wait")
        self.assertEqual(result["decision"]["target_group_id"], 3)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_passing_main_during_cooldown_skips_all_candidates(self):
        self.cooldown()
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertTrue(result.get("main_health"))

    def test_main_recovery_during_cooldown_uses_healthy_cost_policy(self):
        self.cooldown()
        self.outcomes[3] = ["inconclusive", "partial", "failed"]
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 3])
        self.assertEqual(result["main_health"]["status"], "partial")
        self.assertEqual(self.api.bindings[20], 3)

    def test_cost_gate_includes_exact_minimum_improvement(self):
        self.rows[1]["effective_input_price_by_range"]["1h"] = 0.85001
        self.rows[2]["effective_input_price_by_range"]["1h"] = 0.85
        self.settings["min_improvement_percent"] = 15
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 2])
        self.assertEqual(self.api.bindings[20], 2)

    def test_cost_gate_uses_report_adjusted_real_price(self):
        self.rows[1].update(effective_multiplier=0.01,
                            effective_input_price_by_range={"1h": 0.8},
                            report_ratio_by_range={"1h": 1.2})
        self.rows[2].update(effective_multiplier=0.3,
                            effective_input_price_by_range={"1h": 1.0},
                            report_ratio_by_range={"1h": 0.8})
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 2])
        self.assertEqual(self.api.bindings[20], 2)
        evidence = result["use_observation"]["price_evidence"]
        self.assertEqual(evidence["window"], "1h")
        self.assertAlmostEqual(evidence["target"]["input_price_per_million"], 0.8)
        self.assertAlmostEqual(evidence["improvement_percent"], 20)

    def test_eligible_candidates_keep_display_order(self):
        self.snapshot["monitored_providers"] = [self.rows[2], self.rows[1], self.rows[3]]
        self.outcomes[2] = ["failed"]
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 2, 1])
        self.assertEqual(self.api.bindings[20], 1)

    def test_unknown_candidate_is_skipped_for_next_passing_candidate(self):
        self.outcomes[1] = ["inconclusive"]
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 1, 1, 2])
        self.assertEqual(self.api.bindings[20], 2)
        self.assertNotIn((20, 1), self.api.switches)
        self.assertEqual(result["last_test"]["group_id"], 2)
        self.assertEqual(result["last_test"]["status"], "passed")

    def test_passing_main_holds_when_no_candidate_meets_cost_gate(self):
        self.rows[1]["effective_input_price_by_range"]["1h"] = 0.90
        self.rows[2]["effective_input_price_by_range"]["1h"] = 1.20
        self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def assert_automatic_cycle_interval(self, calls_10m, interval_minutes):
        self.usage.activity.return_value = {"count_10m": calls_10m, "count_30m": calls_10m}
        self.rows[1]["effective_input_price_by_range"]["1h"] = 0.90
        self.rows[2]["effective_input_price_by_range"]["1h"] = 1.20
        self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.checked_groups.clear()
        self.now += interval_minutes * 60 - 1
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.api.bindings[20], 3)

    def test_normal_activity_checks_main_once_per_normal_interval(self):
        self.assert_automatic_cycle_interval(6, self.settings["normal_interval_minutes"])

    def test_high_frequency_main_direct_probe_switches_retests_and_replenishes_backup(self):
        self.settings["high_frequency_count"] = 2
        self.usage.activity.return_value = {"count_10m": 2, "count_30m": 2}
        self.rows[1]["effective_multiplier"] = 0.18
        self.usage.health.return_value = dict(
            unstable=False, success_60s=1.0, success_10s=1.0,
            count_60s=40, count_10s=20)
        self.cycle()

        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.checked_keys, ["20", "10"])
        self.assertEqual(len(self.checked_tasks), 2)
        self.assertTrue(all(task in {"世界地图", "人体骨架"} for task in self.checked_tasks))
        self.assertEqual(self.api.bindings[20], 3)
        first_main_task = self.checked_tasks[0]
        initial_backup = self.store.latest(
            self.scope, 1, self.settings["model"], self.settings["effort"], summary=True)
        self.assertEqual(initial_backup["status"], "passed")

        self.checked_groups.clear()
        self.checked_keys.clear()
        self.checked_tasks.clear()
        self.main_bindings_during_checks.clear()
        self.usage.health.return_value = dict(
            unstable=True, success_60s=0.75, success_10s=0.85,
            count_60s=40, count_10s=20)
        self.now += 1

        self.cycle()

        self.assertEqual(self.checked_groups, [1, 2])
        self.assertEqual(self.checked_keys, ["20", "10"])
        self.assertEqual(self.main_bindings_during_checks, [1, 1])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertEqual(self.api.bindings[10], 2)
        self.assertIn((20, 1), self.api.switches)
        self.assertIn((10, 2), self.api.switches)
        self.assertEqual(len(self.checked_tasks), 2)
        self.assertTrue(all(task in {"世界地图", "人体骨架"} for task in self.checked_tasks))
        self.assertNotEqual(self.checked_tasks[0], first_main_task)
        replenished_backup = self.store.latest(
            self.scope, 2, self.settings["model"], self.settings["effort"], summary=True)
        self.assertEqual(replenished_backup["status"], "passed")

    def test_low_activity_checks_main_once_per_low_interval(self):
        self.assert_automatic_cycle_interval(1, self.settings["low_interval_minutes"])

    def assert_emergency_route(self, outcomes):
        self.cooldown()
        self.rows[1]["effective_input_price_by_range"]["1h"] = 2.0
        self.rows[2]["effective_input_price_by_range"]["1h"] = 3.0
        self.outcomes[3] = outcomes
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.main_bindings_during_checks, [3, 3])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertIn((20, 1), self.api.switches)

    def test_failed_main_bypasses_cooldown_and_cost_gate(self):
        self.assert_emergency_route(["failed"])

    def test_partial_main_stays_healthy_during_cooldown(self):
        self.cooldown()
        self.outcomes[3] = ["partial"]
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(result["main_health"]["status"], "partial")
        self.assertEqual(self.api.bindings[20], 3)

    def test_main_failure_does_not_retry_even_if_later_attempts_would_be_unknown(self):
        self.assert_emergency_route(["failed", "inconclusive", "inconclusive"])

    def test_emergency_without_passing_candidate_preserves_bindings(self):
        self.cooldown()
        self.outcomes.update({1: ["failed"], 2: ["failed"], 3: ["failed"]})
        self.rows[1]["effective_multiplier"] = 0.4
        self.rows[2]["effective_multiplier"] = 0.6
        self.cycle()
        self.assertEqual(self.checked_groups, [3, 1, 2])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_emergency_winner_promotes_while_main_request_is_in_flight(self):
        self.cooldown()
        self.rows[1]["effective_multiplier"] = 0.4
        self.rows[2]["effective_multiplier"] = 0.6
        self.outcomes[3] = ["failed"]
        self.api.concurrency[20] = 1
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertIn((20, 1), self.api.switches)
        self.assertEqual(result["decision"]["target_group_id"], 1)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))
        self.checked_groups.clear()
        self.api.concurrency[20] = 0
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertIn((20, 1), self.api.switches)

    def assert_recommendation_only(self, mode):
        self.settings["mode"] = mode
        result = self.cycle()
        self.assertEqual(self.checked_groups, [1, 2] if mode == "patrol" else [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertEqual(result["decision"]["mode"], mode)
        self.assertEqual(result["decision"]["target_group_id"], 1)
        self.assertTrue(self.store.state(self.scope).get("routing_candidate"))
        return result

    def test_progress_status_keeps_current_mode_during_candidate_checks(self):
        self.settings["mode"] = "patrol"
        progress_updates = []

        self.cycle(progress=progress_updates.append)

        self.assertTrue(progress_updates)
        self.assertTrue(all(update.get("mode") == "patrol" for update in progress_updates))

    def test_patrol_mode_checks_candidates_without_main_switch_or_recommendation(self):
        self.settings["mode"] = "patrol"

        result = self.cycle()

        self.assertEqual(self.checked_groups, [1, 2])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 1)
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))
        self.assertEqual(result["decision"]["action"], "wait")
        self.assertEqual(result["patrol_pending"], 0)
        self.assertIsNone(self.store.state(self.scope).get("routing_cycle"))
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_patrol_prioritizes_unchecked_then_oldest_candidate(self):
        self.settings["mode"] = "patrol"
        self.record_patrol_result(3, self.now - 5400)
        self.record_patrol_result(1, self.now - 3600)
        self.outcomes.update({1: ["failed"], 2: ["failed"], 3: ["failed"]})

        result = self.cycle()

        self.assertEqual(self.checked_groups, [2, 1])
        self.assertEqual(self.checked_keys, ["10", "10"])
        self.assertNotIn(3, self.checked_groups)
        self.assertEqual(result["patrol_pending"], 0)

    def test_patrol_checks_expired_candidates_from_oldest_result_to_newest(self):
        self.settings.update(mode="patrol", patrol_result_ttl_minutes=30)
        self.record_patrol_result(1, self.now - 90 * 60)
        self.record_patrol_result(2, self.now - 60 * 60)

        result = self.cycle()

        self.assertEqual(self.checked_groups, [1, 2])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))
        self.assertEqual(result["patrol_pending"], 0)
        self.assertEqual(self.store.state(self.scope).get("routing_cycle"), None)

    def test_patrol_yields_after_a_complete_group_and_resumes_with_next(self):
        self.settings["mode"] = "patrol"
        self.snapshot["fetched_at"] = self.now
        result = self.engine.tick(self.config, self.snapshot, now=self.now,
                                  manual_waiting=lambda: bool(self.checked_groups))
        self.assertTrue(result["yielded"])
        self.assertEqual(self.checked_groups, [1])
        self.assertEqual(self.api.bindings[10], 1)
        self.assertEqual(self.store.history(self.scope, summary=True)[0][0]["status"], "passed")
        self.now = time.time() + 1
        self.cycle()
        self.assertEqual(self.checked_groups, [1, 2])

    def test_settings_retire_scheduler_without_cancelling_paid_round(self):
        self.settings["mode"] = "patrol"
        self.snapshot["fetched_at"] = self.now
        self.engine.tick(self.config, self.snapshot, now=self.now, superseded=lambda: bool(self.checked_groups))
        self.assertEqual(self.checked_groups, [1])
        self.assertEqual(self.store.history(self.scope, summary=True)[0][0]["status"], "passed")
        with self.store.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM routing_runs WHERE finished IS NULL").fetchone()[0], 0)

    def test_patrol_checks_every_stale_candidate_even_after_a_pass(self):
        self.settings["mode"] = "patrol"
        self.outcomes.update({1: ["passed"], 2: ["passed"], 3: ["failed"]})

        result = self.cycle()

        self.assertEqual(self.checked_groups, [1, 2])
        self.assertEqual(self.api.bindings[10], 1)
        self.assertEqual(result["patrol_pending"], 0)
        self.assertEqual(self.store.state(self.scope).get("routing_cycle"), None)

    def test_patrol_reuses_results_until_configured_ttl_expires(self):
        self.settings["mode"] = "patrol"
        self.settings["patrol_result_ttl_minutes"] = 30
        self.record_patrol_result(1, self.now - 29 * 60)
        self.record_patrol_result(2, self.now - 31 * 60)
        self.outcomes.update({1: ["failed"], 2: ["passed"], 3: ["failed"]})

        result = self.cycle()

        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(result["patrol_pending"], 0)

    def test_patrol_does_not_block_when_24h_metrics_are_missing(self):
        self.settings["mode"] = "patrol"
        self.snapshot.update(
            warning="",
            provenance={"ranges": ["1h", "6h", "7d"]},
            missing_ranges=["24h"],
            pending_metric_codes=[],
        )

        result = self.cycle()

        self.assertEqual(self.checked_groups, [1, 2])
        self.assertEqual(result["patrol_pending"], 0)
        self.assertEqual(self.store.state(self.scope).get("routing_cycle"), None)
        self.assertNotIn("24h", result.get("message", ""))

    def test_patrol_skips_main_group_even_when_it_is_unchecked(self):
        self.settings["mode"] = "patrol"
        self.outcomes.update({1: ["failed"], 2: ["failed"], 3: ["failed"]})

        result = self.cycle()

        self.assertNotIn(3, self.checked_groups)
        self.assertEqual(self.checked_groups, [1, 2])
        self.assertEqual(result["patrol_pending"], 0)

    def test_shared_key_observation_reads_cc_switch_short_window_health(self):
        self.settings.update(mode="observe", main_key_id="20", key_id="20")
        self.usage.health.return_value = dict(
            unstable=True, success_60s=0.75, success_10s=0.85,
            count_60s=40, count_10s=20)

        result = self.cycle()

        self.usage.health.assert_called_once()
        self.assertTrue(result["unstable"])
        self.assertEqual(result["usage_health"]["success_60s"], 0.75)
        self.assertEqual(self.api.bindings[20], 3)

    def test_shared_key_patrol_only_checks_current_main_group(self):
        self.settings.update(mode="patrol", main_key_id="20", key_id="20")
        self.api.concurrency[20] = 0

        result = self.cycle()

        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.checked_keys, ["20"])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertFalse(any(key_id == 20 for key_id, _ in self.api.switches))
        self.assertEqual(result["main_group_id"], 3)

    def test_observe_mode_simulates_recommendation_without_main_switch(self):
        result = self.assert_recommendation_only("observe")
        self.assertEqual(result["observation"]["group_id"], 1)
        self.assertEqual(result["observation"]["switches"], 1)

    def test_observe_mode_can_temporarily_switch_test_key_without_writing_main_key(self):
        self.settings["mode"] = "observe"
        self.outcomes[1] = ["failed"]

        self.cycle()

        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.checked_groups, [3, 1, 2])
        self.assertEqual(self.api.bindings[10], 2)
        self.assertEqual(self.api.switches, [(10, 3), (10, 1), (10, 2)])
        rounds, _ = self.store.history(self.scope)
        run = self.store.record(self.scope, rounds[0]["id"])["routing_run"]
        self.assertTrue(all(row["key_role"] == "test" for row in run["switches"]))

    def test_manual_scan_preserves_legacy_order_and_ignores_cost_gate(self):
        self.snapshot["monitored_providers"] = [self.rows[2], self.rows[1]]
        self.rows[1]["effective_input_price_by_range"]["1h"] = 2.0
        self.rows[2]["effective_input_price_by_range"]["1h"] = 3.0
        self.outcomes[2] = ["failed"]
        self.cycle(manual=True)
        self.assertEqual(self.checked_groups, [2, 1])
        self.assertEqual(self.api.bindings[20], 1)

    def test_shared_key_manual_scan_continues_after_its_own_binding_change(self):
        self.settings.update(main_key_id="10", cooldown_minutes=0)
        self.snapshot["monitored_providers"] = [self.rows[2], self.rows[1]]
        self.outcomes[2] = ["failed"]
        result = self.cycle(manual=True)
        self.assertEqual(self.checked_groups, [2, 1])
        self.assertEqual(self.api.switches, [(10, 2), (10, 1)])
        self.assertEqual(self.api.bindings[10], 1)
        self.assertEqual(result["last_test"]["group_id"], 1)
        self.assertEqual(result["last_test"]["status"], "passed")

    def test_shared_key_external_binding_change_still_stops_manual_scan(self):
        self.settings.update(main_key_id="10", cooldown_minutes=0)
        self.snapshot["monitored_providers"] = [self.rows[2], self.rows[1]]
        self.outcomes[2] = ["failed"]

        def change_shared_binding(settings, key, cancelled, *args, **kwargs):
            result = self.benchmark(settings, key, cancelled, *args, **kwargs)
            if int(key["group_id"]) == 2:
                self.api.bindings[10] = 3
            return result

        self.engine._run_benchmark.side_effect = change_shared_binding
        self.cycle(manual=True)
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(self.api.bindings[10], 3)
        self.assertEqual(self.api.switches, [(10, 2)])

    def test_shared_key_secret_rotation_still_stops_scan_and_restoration(self):
        self.settings.update(main_key_id="10", cooldown_minutes=0)
        self.snapshot["monitored_providers"] = [self.rows[2], self.rows[1]]
        self.outcomes[2] = ["failed"]
        original_keys = self.api.keys
        rotated = False

        def keys():
            account_keys = original_keys()
            if rotated:
                for key in account_keys:
                    if str(key["id"]) == "10":
                        key["key"] = "placeholder-rotated-credential"
            return account_keys

        def rotate_shared_secret(settings, key, cancelled, *args, **kwargs):
            nonlocal rotated
            result = self.benchmark(settings, key, cancelled, *args, **kwargs)
            if int(key["group_id"]) == 2:
                rotated = True
            return result

        self.api.keys = keys
        self.engine._run_benchmark.side_effect = rotate_shared_secret
        self.cycle(manual=True)
        self.assertTrue(rotated)
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(self.api.bindings[10], 2)
        self.assertEqual(self.api.switches, [(10, 2)])

    def test_explicit_manual_group_is_isolated_from_routing_state(self):
        _, before = self.pending_winner()
        decisions = copy.deepcopy(self.store.decisions(self.scope))
        self.settings["model"] = "manual-review-model"
        self.checked_groups.clear()
        self.cycle(manual=True, manual_group_id=2)
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(self.api.bindings[10], 2)
        self.assertEqual(self.api.bindings[20], 3)
        after = self.store.state(self.scope)
        self.assertEqual(after["routing_candidate"], before["routing_candidate"])
        self.assertEqual(after["main_health"], before["main_health"])
        self.assertEqual(after["routing_cycle"], before["routing_cycle"])
        self.assertEqual(self.store.decisions(self.scope), decisions)
        self.assertEqual(self.store.latest(self.scope, 2, "manual-review-model",
                                           self.settings["effort"], quality_expected(self.settings),
                                           summary=True)["group_id"], 2)

    def test_manual_group_result_cannot_replace_pending_automatic_winner(self):
        self.pending_winner()
        self.cycle(manual=True, manual_group_id=2)
        self.api.concurrency[20] = 0
        self.checked_groups.clear()
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertIn((20, 1), self.api.switches)
        self.assertNotIn((20, 2), self.api.switches)

    def test_pending_winner_and_main_health_survive_engine_restart(self):
        result, before = self.pending_winner()
        self.assertEqual(result["main_health"], before["main_health"])
        self.engine.close()
        self.store = AutomationStore(self.store.path)
        self.assertEqual(self.store.state(self.scope)["routing_candidate"], before["routing_candidate"])
        self.assertEqual(self.store.state(self.scope)["main_health"], before["main_health"])
        self.engine = AutomationEngine(self.store, self.usage, lambda *args: "placeholder",
                                       lambda *args: self.api, self.probe)
        self.engine._run_benchmark = Mock(side_effect=self.benchmark)
        self.api.concurrency[20] = 0
        self.checked_groups.clear()
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(self.api.bindings[20], 1)

    def test_main_health_expires_even_when_testing_is_idle(self):
        _, state = self.pending_winner()
        self.usage.activity.return_value = {"count_10m": 0, "count_30m": 0}
        self.api.concurrency[20] = 0
        self.checked_groups.clear()
        due = state["main_health"]["finished"] + self.settings["low_interval_minutes"] * 60
        self.now = due - 1
        self.assertEqual(iq_role_states(self.cycle())[0], "passed")
        self.now = due
        self.assertEqual(iq_role_states(self.cycle())[0], "unknown")
        self.assertEqual(self.checked_groups, [])

    def test_new_interrupted_main_round_replaces_old_health_display_on_restart(self):
        self.outcomes[3] = ["partial"]
        _, state = self.pending_winner()
        previous = state["main_health"]
        self.assertEqual(previous["status"], "partial")
        settings = options(self.config)
        main = next(key for key in self.api.keys() if key["id"] == 20)
        test = next(key for key in self.api.keys() if key["id"] == 10)
        self.now += self.settings["normal_interval_minutes"] * 60 + 1
        # Reproduce an interrupted run written by the earlier release.
        run = self.store.start_run(self.scope, main, test, self.now)
        test_id = self.store.reserve(self.scope, 3, settings, "fixture",
                                     json.loads(previous["expected"]), self.now, run_id=run)
        self.engine.close()
        self.store = AutomationStore(self.store.path)
        with patch("core.aihub_automation.time.time", return_value=self.now + 1):
            self.store.recover_interrupted()
        self.engine = AutomationEngine(self.store, self.usage, lambda *args: "placeholder",
                                       lambda *args: self.api, self.probe)
        self.engine._run_benchmark = Mock(side_effect=self.benchmark)
        self.checked_groups.clear()
        self.api.concurrency[20] = 0
        self.api.concurrency[10] = 1
        self.now += 2

        result = self.cycle()

        self.assertEqual(iq_role_states(result)[0], "inconclusive")
        self.assertEqual(result["main_health_test_id"], test_id)
        self.assertFalse(result["main_health"]["retry_exhausted"])
        self.assertEqual(result["decision"]["action"], "wait")
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.checked_groups, [])

    def test_new_unattributed_rounds_cannot_replace_fresh_main_health(self):
        _, state = self.pending_winner()
        previous = state["main_health"]
        settings = options(self.config)
        main = next(key for key in self.api.keys() if key["id"] == 20)
        test = next(key for key in self.api.keys() if key["id"] == 10)
        self.now += 1
        for run_main, run_test, probe, manual, run_identity in (
            (main, test, settings, True, None),
            (main, test, settings, False, "other-routing-identity"),
            (main, test, {**settings, "model": "other-model"}, False, previous["identity"]),
            ({**main, "group_id": 2}, test, settings, False, None),
            (main, {**test, "id": 11}, settings, False, None),
        ):
            with self.subTest(manual=manual, identity=run_identity, main=run_main["group_id"]):
                run = self.store.start_run(self.scope, run_main, run_test, self.now, manual,
                                           main_health_identity=run_identity)
                test_id = self.store.reserve(self.scope, 3, probe, "fixture",
                                             json.loads(previous["expected"]), self.now,
                                             manual=manual, run_id=run)
                self.store.finish(test_id, "inconclusive", "{}", "fixture", self.now)
                result = {"calls_10m": 6}
                self.engine._hydrate_routing(self.scope, state, settings, main, test, result, self.now)
                self.assertEqual(result["main_health"]["id"], previous["id"])

    def test_interrupted_main_does_not_promote_previous_pending_winner(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.checked_groups.clear()
        self.now += self.settings["normal_interval_minutes"] * 60 + 1
        self.outcomes[3] = ["inconclusive"]

        def unconfirmed(*args, **kwargs):
            results, outcome, detail = self.benchmark(*args, **kwargs)
            results["_review"]["binding_unconfirmed"] = True
            return results, outcome, detail

        self.engine._run_benchmark.side_effect = unconfirmed
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(iq_role_states(result)[0], "unknown")
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))


    def test_due_cycle_rechecks_main_after_recent_explicit_manual_pass(self):
        self.pending_winner()
        self.now += self.settings["normal_interval_minutes"] * 60 - 1
        self.cycle(manual=True, manual_group_id=3)
        self.api.concurrency[20] = 0
        self.outcomes.update({3: ["inconclusive"], 1: ["failed"], 2: ["failed"]})
        self.checked_groups.clear()
        self.now += 2
        result = self.cycle()
        self.assertEqual(self.checked_groups, [3, 3, 3, 1, 2])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)
        self.assertEqual(result["decision"]["action"], "wait")
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_pending_winner_is_revalidated_against_live_exclusions(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.snapshot["excluded_codes"] = [self.rows[1]["code"]]
        self.now += 1
        self.cycle()
        self.assertNotEqual(self.api.bindings[20], 1)
        self.assertNotIn((20, 1), self.api.switches)

    def test_pending_winner_cannot_promote_after_going_offline(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.rows[1]["is_online"] = False
        self.now += 1
        self.cycle()
        self.assertNotEqual(self.api.bindings[20], 1)
        self.assertNotIn((20, 1), self.api.switches)

    def test_pending_winner_cannot_promote_with_pending_metrics(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.rows[1]["metrics_pending"] = True
        self.now += 1
        self.cycle()
        self.assertNotEqual(self.api.bindings[20], 1)
        self.assertNotIn((20, 1), self.api.switches)

    def test_pending_winner_cannot_promote_after_leaving_displayed_list(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.snapshot["monitored_providers"] = [self.rows[2]]
        self.now += 1
        self.cycle()
        self.assertNotEqual(self.api.bindings[20], 1)
        self.assertNotIn((20, 1), self.api.switches)

    def test_pending_winner_rechecks_cost_after_real_price_increases(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.rows[1]["effective_input_price_by_range"]["1h"] = 0.95
        self.now += 1
        self.cycle()
        self.assertNotEqual(self.api.bindings[20], 1)
        self.assertNotIn((20, 1), self.api.switches)

    def test_pending_winner_rechecks_increased_minimum_improvement(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.settings["min_improvement_percent"] = 55
        self.now += 1
        self.cycle()
        self.assertNotEqual(self.api.bindings[20], 1)
        self.assertNotIn((20, 1), self.api.switches)

    def assert_pending_configuration_isolated(self, field, value):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.settings[field] = value
        self.outcomes.update({1: ["failed"], 2: ["failed"]})
        self.checked_groups.clear()
        self.now += 1
        self.cycle()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_pending_winner_is_scoped_to_model(self):
        self.assert_pending_configuration_isolated("model", "another-model")

    def test_pending_winner_is_scoped_to_effort(self):
        self.assert_pending_configuration_isolated("effort", "high")

    def test_pending_winner_is_scoped_to_protocol(self):
        self.assert_pending_configuration_isolated("protocol", "chat_completions")

    def test_pending_winner_is_scoped_to_reference_model(self):
        self.assert_pending_configuration_isolated("reference_model", "another-reference-model")

    def assert_pending_secret_rotation_isolated(self, key_id):
        self.pending_winner()
        original_keys = self.api.keys

        def rotated_keys():
            keys = original_keys()
            for key in keys:
                if str(key["id"]) == key_id:
                    key["key"] = "placeholder-rotated-credential"
            return keys

        self.api.keys = rotated_keys
        self.api.concurrency[20] = 0
        self.outcomes.update({1: ["failed"], 2: ["failed"]})
        self.now += 1
        self.cycle()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_pending_winner_is_invalidated_when_main_secret_rotates(self):
        self.assert_pending_secret_rotation_isolated("20")

    def test_pending_winner_is_invalidated_when_test_secret_rotates(self):
        self.assert_pending_secret_rotation_isolated("10")

    def test_pending_winner_is_scoped_to_review_version(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.outcomes.update({1: ["failed"], 2: ["failed"]})
        self.now += 1
        with patch("core.aihub_automation.REVIEW_VERSION", "fixture-review-version"):
            self.cycle()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_external_main_binding_change_invalidates_pending_winner(self):
        self.pending_winner()
        self.api.concurrency[20] = 0
        self.api.bindings[20] = 2
        self.checked_groups.clear()
        self.now += 1
        self.cycle()
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(self.api.bindings[20], 2)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_main_binding_change_during_candidate_check_blocks_stale_promotion(self):
        def change_main_binding(settings, key, cancelled, *args, **kwargs):
            result = self.benchmark(settings, key, cancelled, *args, **kwargs)
            if int(key["group_id"]) == 1:
                self.api.bindings[20] = 2
            return result

        self.engine._run_benchmark.side_effect = change_main_binding
        self.cycle()
        self.assertEqual(self.checked_groups[0], 3)
        self.assertIn(1, self.checked_groups)
        self.assertEqual(self.api.bindings[20], 2)
        self.assertNotIn((20, 1), self.api.switches)

    def test_main_secret_rotation_during_candidate_check_blocks_stale_promotion(self):
        original_keys = self.api.keys
        rotated = False

        def keys():
            account_keys = original_keys()
            if rotated:
                for key in account_keys:
                    if str(key["id"]) == "20":
                        key["key"] = "placeholder-rotated-credential"
            return account_keys

        def rotate_main_secret(settings, key, cancelled, *args, **kwargs):
            nonlocal rotated
            result = self.benchmark(settings, key, cancelled, *args, **kwargs)
            if int(key["group_id"]) == 1:
                rotated = True
            return result

        self.api.keys = keys
        self.engine._run_benchmark.side_effect = rotate_main_secret
        self.cycle()
        self.assertTrue(rotated)
        self.assertEqual(self.checked_groups[0], 3)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_main_inflight_request_starting_at_final_recheck_does_not_block_promotion(self):
        def start_main_request(status):
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                self.api.concurrency[20] = 1

        self.cycle(progress=start_main_request)
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.concurrency[20], 1)
        self.assertEqual(self.api.bindings[20], 1)
        self.assertIn((20, 1), self.api.switches)
        self.assertFalse(self.store.state(self.scope).get("routing_candidate"))

    def test_main_disabled_at_final_recheck_blocks_promotion(self):
        original_keys = self.api.keys
        disabled = False

        def keys():
            account_keys = original_keys()
            if disabled:
                for key in account_keys:
                    if str(key["id"]) == "20":
                        key["status"] = "disabled"
            return account_keys

        def disable_main(status):
            nonlocal disabled
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                disabled = True

        self.api.keys = keys
        self.cycle(progress=disable_main)
        self.assertTrue(disabled)
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_main_model_permission_revoked_at_final_recheck_blocks_promotion(self):
        original_keys = self.api.keys
        restricted = False

        def keys():
            account_keys = original_keys()
            if restricted:
                for key in account_keys:
                    if str(key["id"]) == "20":
                        key["model_restrictions"] = ["another-model"]
            return account_keys

        def restrict_main(status):
            nonlocal restricted
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                restricted = True

        self.api.keys = keys
        self.cycle(progress=restrict_main)
        self.assertTrue(restricted)
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_live_exclusion_added_before_final_recheck_blocks_promotion(self):
        live_snapshot = self.snapshot

        def exclude_candidate(status):
            nonlocal live_snapshot
            decision = status.get("decision") or {}
            if decision.get("target_group_id") == 1 and decision.get("action") == "switch":
                live_snapshot = copy.deepcopy(self.snapshot)
                live_snapshot["excluded_codes"] = [self.rows[1]["code"]]

        self.cycle(progress=exclude_candidate, snapshot_reader=lambda: live_snapshot)
        self.assertIsNot(live_snapshot, self.snapshot)
        self.assertEqual(live_snapshot["excluded_codes"], [self.rows[1]["code"]])
        self.assertEqual(self.checked_groups, [3, 1])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertNotIn((20, 1), self.api.switches)

    def test_persisted_routing_metadata_contains_no_account_secrets(self):
        result, state = self.pending_winner()
        payload = json.dumps({"result": result, "state": state})
        for key in self.api.keys():
            self.assertNotIn(key["key"], payload)

    def test_pending_winner_is_scoped_to_main_key(self):
        self.pending_winner()
        self.settings["main_key_id"] = "30"
        self.api.concurrency[20] = 0
        self.outcomes.update({1: ["failed"], 2: ["failed"]})
        self.now += 1
        self.cycle()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[30], 3)
        self.assertNotIn((30, 1), self.api.switches)

    def test_pending_winner_cannot_leak_to_another_test_key_scope(self):
        _, before = self.pending_winner()
        self.api.concurrency[20] = 0
        self.settings["key_id"] = "30"
        other_scope = scope_for(self.settings, self.config["aihub_email"])
        self.assertNotEqual(other_scope, self.scope)
        self.assertEqual(self.store.state(other_scope), {})
        self.outcomes.update({1: ["failed"], 2: ["failed"]})
        self.now += 1
        self.cycle()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertFalse(self.store.state(other_scope).get("routing_candidate"))
        self.assertEqual(self.store.state(self.scope)["routing_candidate"], before["routing_candidate"])


if __name__ == "__main__":
    unittest.main()
