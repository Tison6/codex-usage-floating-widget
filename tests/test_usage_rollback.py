"""Cover attribution, one-time rollback, restarts and routing entry points."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import copy
import unittest
from unittest.mock import Mock

from core.aihub_automation import AccountAPI, AutomationEngine, AutomationError, AutomationStore, options
from core.aihub_usage import failure_streak, usage_events
from core.aihub_alerts import track_alerts, acknowledge_alerts, current_main_health, pending_alerts
from tests import test_routing_cycles


class UsageEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 1800000000
        self.row = {"request_id": "fixture-request", "api_key_id": 20, "group_id": 1,
                    "model": "fixture-model", "created_at": datetime.fromtimestamp(
                        self.now - 1, timezone.utc).isoformat(), "status_code": 503}

    def events(self, **changes):
        return usage_events([{**self.row, **changes}], 20, 1, "fixture-model", self.now - 60, self.now)

    def test_identity_time_and_sensitive_text_are_filtered(self):
        event = self.events(error="private upstream diagnostic")[0]
        self.assertEqual(event["outcome"], "failed")
        self.assertEqual(event["error_type"], "server")
        self.assertNotIn("private", str(event))
        self.assertNotIn("fixture-request", str(event))
        for changes in ({"api_key_id": 10}, {"group_id": 2}, {"model": "other"},
                        {"created_at": "2020-01-01T00:00:00Z"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.events(**changes), [])
        with self.assertRaises(ValueError):
            self.events(created_at="2026-01-01")

    def test_missing_output_or_error_status_never_proves_failure(self):
        self.assertEqual(self.events(status_code=None)[0]["outcome"], "unknown")
        self.assertEqual(self.events(request_id=None)[0]["outcome"], "unknown")
        self.assertEqual(self.events(status_code=None, output_tokens=5)[0]["outcome"], "success")
        self.assertEqual(self.events(output_tokens=5)[0]["outcome"], "failed")
        self.assertEqual(self.events(status="cancelled")[0]["outcome"], "unknown")

    def test_error_classes_and_duplicate_requests(self):
        self.assertEqual(self.events(status_code=408)[0]["error_type"], "network")
        self.assertEqual(self.events(status_code=429)[0]["error_type"], "rate_limit")
        self.assertEqual(self.events(status_code=401)[0]["error_type"], "rejected")
        events = self.events() * 4
        self.assertEqual(failure_streak(events, ["server"]), 1)
        self.assertEqual(failure_streak(events, ["network"]), 0)
        events.append({**events[0], "outcome": "success"})
        self.assertEqual(failure_streak(events, ["server"]), 0)

    def test_success_unknown_and_equal_timestamps_interrupt_streak(self):
        events = [{"id": str(index), "at": index, "outcome": "failed", "error_type": "server"}
                  for index in range(4)]
        events[2]["outcome"] = "success"
        self.assertEqual(failure_streak(events, ["server"]), 1)
        events[2]["outcome"] = "unknown"
        self.assertEqual(failure_streak(events, ["server"]), 1)
        events[2].update(at=3, outcome="success")
        self.assertEqual(failure_streak(events, ["server"]), 0)

    def test_page_failure_and_cancellation_cannot_return_partial_evidence(self):
        api = AccountAPI("https://aihub.dog", "fixture@example.invalid", "fixture-password")
        self.addCleanup(api.close)
        api.request = Mock(side_effect=[{"items": [self.row], "pages": 2}, AutomationError("unavailable")])
        with self.assertRaises(AutomationError):
            api.usage_events(20, 1, "fixture-model", self.now - 60)
        api.request = Mock(return_value={"items": [self.row], "pages": 101})
        with self.assertRaises(AutomationError):
            api.usage_events(20, 1, "fixture-model", self.now - 60)
        api.request = Mock(return_value={"items": [], "pages": 1})
        with self.assertRaises(AutomationError):
            api.usage_events(20, 1, "fixture-model", self.now - 60, cancelled=Mock(side_effect=[False, True]))


class UsageRollbackTests(unittest.TestCase):
    benchmark = test_routing_cycles.RoutingCycleTests.benchmark
    cycle = test_routing_cycles.RoutingCycleTests.cycle

    def setUp(self):
        test_routing_cycles.RoutingCycleTests.setUp(self)
        self.api.usage_events = Mock(return_value=[])
        self.cycle()
        self.assertEqual(self.api.bindings[20], 1)
        self.api.switches.clear()
        self.checked_groups.clear()
        self.now += 61

    def failures(self):
        self.api.usage_events.return_value = [
            {"id": str(index), "at": self.now - 3 + index, "outcome": "failed", "error_type": "server"}
            for index in range(3)]

    def test_three_attributed_failures_roll_back_once_before_quality_scan(self):
        self.failures()
        result = self.cycle()
        self.assertEqual(self.api.switches, [(20, 3)])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.checked_groups, [])
        self.assertEqual(result["use_observation"]["rollback"]["status"], "confirmed")
        self.assertEqual(result["main_group_id"], 3)
        self.assertEqual(current_main_health(result), "passed")
        self.assertEqual(result["main_health_group_id"], 3)
        fallback = result["use_observation"]["fallback"]
        self.assertEqual(result["main_health_test_id"], fallback["id"])
        self.assertEqual(result["test_group_id"], 1)
        self.assertEqual(result["recent_test"]["group_id"], 1)
        self.assertEqual(self.store.state(self.scope)["main_health"]["id"], fallback["id"])
        main = next(key for key in result["keys"] if key["id"] == "20")
        self.assertEqual(main["group_id"], 3)
        self.assertGreater(self.store.quarantine(self.scope, 1), self.now)
        self.now += 1
        self.cycle()
        self.assertEqual([entry for entry in self.api.switches if entry[0] == 20], [(20, 3)])

    def test_restart_rehydrates_generation_and_fallback(self):
        self.failures()
        self.store = AutomationStore(self.store.path)
        self.engine.store = self.store
        state = self.store.state(self.scope)
        state.pop("use_observation", None)
        self.store.save_state(self.scope, state)
        self.cycle()
        self.assertEqual(self.api.switches, [(20, 3)])

    def test_uncertain_submission_is_only_read_back_after_restart(self):
        self.failures()
        self.api.switch = Mock(side_effect=AutomationError("response lost"))
        result = self.cycle()
        self.assertEqual(self.api.switch.call_count, 1)
        self.assertEqual(result["use_observation"]["rollback"]["status"], "pending")
        self.engine.store = AutomationStore(self.store.path)
        self.now += 61
        self.cycle()
        self.assertEqual(self.api.switch.call_count, 1)
        self.api.bindings[20] = 3
        self.now += 61
        result = self.cycle()
        self.assertEqual(result["use_observation"]["state"], "rollback_confirmed")
        self.assertEqual(current_main_health(result), "passed")
        self.assertEqual(result["main_health_group_id"], 3)
        self.assertEqual(sum(str(call.args[0]) == "20" for call in self.api.switch.call_args_list), 1)

    def test_confirmed_rollback_does_not_restore_expired_health_after_restart(self):
        self.failures()
        self.api.switch = Mock(side_effect=AutomationError("response lost"))
        self.cycle()
        self.api.bindings[20] = 3
        self.now += 1801
        self.engine.store = AutomationStore(self.store.path)
        self.usage.activity.return_value = {"count_10m": 0, "count_30m": 0}
        result = self.cycle()
        self.assertEqual(result["use_observation"]["state"], "rollback_confirmed")
        self.assertEqual(current_main_health(result), "unknown")
        self.assertFalse(self.store.state(self.scope).get("main_health"))
        self.assertEqual(self.api.switch.call_count, 1)

    def test_duplicate_claims_are_atomic(self):
        observation = self.store.usage_observation(self.scope, 20)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: self.store.claim_rollback(
                self.scope, observation, 3, "fixture rollback", self.now), range(2)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_rollback_respects_mode_and_proceeds_with_inflight_main_requests(self):
        for changes in ({"mode": "off"}, {"mode": "observe"}, {"rollback_enabled": False},
                        {"quality_enabled": False}):
            with self.subTest(changes=changes):
                previous = copy.deepcopy(self.settings)
                self.settings.update(changes)
                self.failures()
                result = self.cycle()
                self.assertEqual(self.api.switches, [])
                if changes.get("quality_enabled") is False:
                    self.assertEqual(result["mode"], "disabled")
                    self.assertNotIn("use_observation", result)
                else:
                    self.assertEqual(result["use_observation"]["state"], "rollback_recommended")
                self.settings.clear()
                self.settings.update(previous)
        self.api.concurrency[20] = 1
        result = self.cycle()
        self.assertEqual(result["use_observation"]["state"], "rollback_confirmed")
        self.assertEqual(self.api.switches, [(20, 3)])

    def test_fallback_excluded_outside_pool_expired_or_no_longer_passed_is_blocked(self):
        self.failures()
        self.snapshot["excluded_codes"] = [self.rows[3]["code"]]
        result = self.cycle()
        self.assertEqual(self.api.switches, [])
        self.assertIn("允许池", result["main_message"])
        self.snapshot["excluded_codes"] = []
        self.snapshot["monitored_providers"] = [self.rows[1], self.rows[2]]
        self.cycle()
        self.assertEqual(self.api.switches, [])
        self.snapshot["monitored_providers"].append(self.rows[3])
        fallback = self.store.usage_observation(self.scope, 20)["fallback"]
        with self.store.connect() as connection:
            connection.execute("UPDATE tests SET status='failed' WHERE id=?", (fallback["id"],))
        result = self.cycle()
        self.assertIn("有效通过", result["main_message"])
        self.assertEqual(self.api.switches, [])

    def test_no_fallback_to_degraded_original_group(self):
        observation = self.store.usage_observation(self.scope, 20)
        observation["fallback"] = None
        self.store.save_usage_observation(self.scope, observation)
        self.failures()
        result = self.cycle()
        self.assertIn("备用分组缺失", result["main_message"])
        self.assertEqual(self.api.switches, [])

    def test_missing_fallback_does_not_stop_due_main_quality_inspection(self):
        observation = self.store.usage_observation(self.scope, 20)
        observation["fallback"] = None
        self.store.save_usage_observation(self.scope, observation)
        self.usage.activity.return_value = {"count_10m": 60, "count_30m": 60}
        self.now += 250
        self.failures()
        result = self.cycle()
        self.assertEqual(self.checked_groups, [1, 2])
        self.assertEqual(self.checked_keys[-2:], ["20", "10"])
        self.assertEqual(self.api.switches, [(10, 2)])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertIn("备用分组缺失", result["main_message"])

    def test_unchanged_rollback_recommendation_reuses_its_decision(self):
        self.settings["mode"] = "observe"
        self.failures()
        first = self.cycle()["decision"]
        self.now += 1
        second = self.cycle()["decision"]
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["switch_id"], second["switch_id"])
        self.assertEqual(first["test_id"], second["test_id"])
        self.assertGreater(second["repeats"], first.get("repeats", 1))

    def test_missing_fallback_recommendation_keeps_a_fixed_deadline(self):
        observation = self.store.usage_observation(self.scope, 20)
        observation["fallback"] = None
        self.store.save_usage_observation(self.scope, observation)
        self.settings["mode"] = "observe"
        self.failures()
        first = self.cycle()["decision"]
        self.now += 1
        second = self.cycle()["decision"]
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["expires"], second["expires"])

    def test_expired_window_missing_failures_and_query_errors_do_not_roll_back(self):
        self.cycle()
        self.assertEqual(self.api.switches, [])
        self.assertIn("未读到明确失败", self.store.usage_observation(self.scope, 20)["message"])
        self.api.usage_events.side_effect = AutomationError("unavailable")
        self.now += 61
        result = self.cycle()
        self.assertIn("unavailable", result["use_observation"]["error"])
        self.assertEqual(self.api.switches, [])
        self.api.usage_events.side_effect = None
        self.failures()
        self.settings["quality_enabled"] = False
        self.now += 600
        self.cycle()
        self.assertEqual(self.api.switches, [])

    def test_manual_switch_to_same_group_supersedes_observation(self):
        self.store.log_switch(self.scope, 1, 1, "confirmed", "manual", self.now, key_id=20)
        self.failures()
        result = self.cycle()
        self.assertNotIn("use_observation", result)
        self.assertEqual(self.api.switches, [])

    def test_cancellation_or_live_permission_change_cannot_write_main(self):
        self.failures()
        result = self.cycle(config_reader=lambda: {**self.config, "aihub_automation": {
            **self.settings, "mode": "observe"}})
        self.assertEqual(self.api.switches, [])
        self.assertIn("规则已变化", result["main_message"])
        self.cycle(cancelled=lambda: True)
        self.assertEqual(self.api.switches, [])

    def test_quarantine_blocks_auto_candidate_but_allows_explicit_manual_test(self):
        self.store.quarantine(self.scope, 2, self.now + 1800)
        self.cycle(manual=True, manual_group_id=2)
        self.assertEqual(self.checked_groups, [2])
        self.assertEqual(self.api.bindings[20], 1)

    def test_option_bounds_do_not_allow_invalid_limits(self):
        settings = options({"aihub_automation": {"rollback_failures": 0, "rollback_window_minutes": "bad",
                                                "unstable_minutes": float("inf"), "rollback_error_types": "server"}})
        self.assertEqual(settings["rollback_failures"], 1)
        self.assertEqual(settings["rollback_window_minutes"], 10)
        self.assertEqual(settings["unstable_minutes"], 30)
        self.assertEqual(settings["rollback_error_types"], [])

    def test_candidate_quarantine_preserves_normal_main_inspection(self):
        self.store.quarantine(self.scope, 2, self.now + 1800)
        self.now += 600
        self.cycle()
        self.assertEqual(self.checked_groups, [1])
        self.assertEqual(self.api.bindings[20], 1)

    def test_expired_fallback_is_blocked_inside_observation_window(self):
        self.usage.activity.return_value = {"count_10m": 60, "count_30m": 60}
        self.now += 250
        self.failures()
        result = self.cycle()
        self.assertEqual(self.api.switches, [(10, 2)])
        self.assertEqual(self.api.bindings[20], 1)
        self.assertEqual(result["standby_group"], self.rows[2]["code"])
        self.assertIn("有效通过", result["main_message"])

    def test_failure_policy_change_recounts_instead_of_reusing_stale_streak(self):
        self.settings["mode"] = "observe"
        self.failures()
        self.cycle()
        before = self.api.usage_events.call_count
        self.settings.update(mode="automatic", rollback_error_types=["rejected"])
        self.cycle()
        self.assertGreater(self.api.usage_events.call_count, before)
        self.assertEqual(self.store.usage_observation(self.scope, 20)["failure_count"], 0)
        self.assertEqual(self.api.switches, [])

    def test_live_disable_after_account_read_stops_write(self):
        self.failures()
        original = self.api.groups

        def groups():
            self.settings["quality_enabled"] = False
            return original()

        self.api.groups = groups
        result = self.cycle()
        self.assertEqual(self.api.switches, [])
        self.assertIn("规则已变化", result["main_message"])

    def test_cancellation_after_atomic_claim_does_not_send(self):
        self.failures()
        cancelled = False
        claim = self.store.claim_rollback

        def cancel_after_claim(*args):
            nonlocal cancelled
            result = claim(*args)
            cancelled = True
            return result

        self.store.claim_rollback = cancel_after_claim
        self.cycle(cancelled=lambda: cancelled)
        self.assertEqual(self.api.switches, [])
        self.assertEqual(self.store.usage_observation(self.scope, 20)["rollback"]["status"], "cancelled")

    def test_rollback_notice_identity_is_per_switch_and_preserves_acknowledgement(self):
        self.settings["mode"] = "observe"
        self.failures()
        result = self.cycle()
        state = track_alerts({}, result, self.now)
        self.assertEqual(len(pending_alerts(state)), 1)
        state = acknowledge_alerts(state, [state["events"][0]["id"]])
        self.assertEqual(pending_alerts(track_alerts(state, result, self.now + 1)), [])
        result["decision"]["switch_id"] += 1
        self.assertEqual(len(pending_alerts(track_alerts(state, result, self.now + 1))), 1)
