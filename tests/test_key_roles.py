"""Keep daily traffic on its own key while candidates are tested and selected."""

import copy
import json
from pathlib import Path
import tempfile
import time
import sqlite3
import unittest
from unittest.mock import Mock, patch

from core.aihub_automation import AutomationEngine, AutomationStore, options, scope_for, AutomationError


SVG = '<svg width="800" height="400"><rect width="800" height="400"/></svg>'


class Account:
    def __init__(self):
        self.bindings = {10: 1, 20: 3, 30: 3}
        self.switches = []
        self.concurrency = {}
        self.usage_outputs = Mock(return_value=[])

    def keys(self):
        return [{"id": key, "name": {10: "测试", 20: "自动", 30: "GPT"}[key],
                 "key": f"private-test-secret-{key}", "group_id": group,
                 "status": "active", "group": {"public_code": f"S00{group}-Pro"},
                 "current_concurrency": self.concurrency.get(key, 0)}
                for key, group in self.bindings.items()]

    def groups(self):
        return [{"id": group, "public_code": f"S00{group}-Pro"} for group in (1, 2, 3)]

    def switch(self, key, group):
        self.switches.append((int(key), int(group)))
        self.bindings[int(key)] = int(group)

    def close(self):
        pass


class KeyRoleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AutomationStore(Path(directory.name) / "automation.db")
        self.api = Account()
        self.usage = Mock()
        self.usage.activity.return_value = {"count_10m": 6, "count_30m": 6}
        self.settings = {**options({}), "enabled": True, "auto_switch": True, "quality_enabled": True,
                         "key_id": "10", "main_key_id": "20", "cc_provider_id": "source",
                         "model": "example-model", "daily_budget_usd": 0, "daily_test_limit": 0}
        self.config = {"aihub_automation": self.settings, "aihub_email": "example@example.invalid",
                       "aihub_candidate_pool": "displayed"}
        self.settings.pop("mode", None)
        rows = [{"group_id": group, "code": f"S00{group}-Pro", "is_online": True,
                 "effective_multiplier": multiplier, "reference_model": self.settings["reference_model"],
                 "effective_input_price_by_range": {"1h": price}}
                for group, multiplier, price in ((1, 0.1, 0.50), (2, 0.08, 0.40), (3, 0.2, 1.00))]
        self.snapshot = {"success": True, "fetched_at": time.time(), "all_providers": rows,
                         "monitored_providers": rows[:]}
        self.probe = Mock(return_value=SVG)
        self.grade_by_group = lambda group: 30 if group == 1 else 90
        self.engine = AutomationEngine(
            self.store, self.usage, lambda *args: "password", lambda *args: self.api, self.probe,
            reviewer=lambda *args: KeyRoleTests.review_current_group(self, *args),
        )
        self.scope = scope_for(self.settings, self.config["aihub_email"])

    def review_current_group(self, settings, key, results):
        score = self.grade_by_group(self.api.bindings[10])
        names = (settings["single_task"],) if settings.get("single_task") in (
            "世界地图", "人体骨架") else ("世界地图", "人体骨架")
        return {name: {"status": "passed", "score": score, "reason": "fixture reviewed"}
                for name in names if results.get(name, {}).get("svg")}

    def test_review_current_group_supports_selected_single_task(self):
        self.settings["single_task"] = "人体骨架"
        verdicts = self.review_current_group(
            self.settings, self.api.keys()[0], {"人体骨架": {"svg": SVG}})

        self.assertEqual(list(verdicts), ["人体骨架"])

    def tick(self, manual=True):
        self.snapshot["fetched_at"] = time.time()
        return self.engine.tick(self.config, self.snapshot, manual=manual)

    def test_candidates_only_move_test_key_until_pass(self):
        daily_groups = []
        probe = lambda *args: SVG
        self.probe.side_effect = lambda *args: (daily_groups.append(self.api.bindings[20]) or probe(*args))
        result = self.tick()
        self.assertEqual(daily_groups, [3] * 4)
        self.assertEqual(self.api.switches, [(10, 2), (20, 2)])
        self.assertEqual(result["main_group_id"], 2)
        self.assertEqual(result["test_group_id"], 2)
        self.assertEqual(result["main_key_name"], "自动")
        self.assertEqual(result["test_key_name"], "测试")

    def test_statistics_failure_preserves_completed_result(self):
        self.settings["mode"] = "observe"
        with patch.object(self.store, "observation_stats", side_effect=sqlite3.OperationalError("locked")):
            result = self.tick()
        self.assertEqual(result["last_test"]["status"], "passed")
        self.assertIn("统计读取失败", result["history_error"])
        self.assertEqual(self.api.bindings[20], 3)

    def test_confirmed_switch_waits_for_attributed_usage(self):
        result = self.tick()
        self.assertEqual(result["use_observation"]["state"], "awaiting_usage")
        result = self.tick(manual=False)
        self.assertEqual(result["use_observation"]["group_id"], 2)
        self.api.bindings[20] = 3
        result = self.tick(manual=False)
        self.assertNotIn("use_observation", result)
        self.assertNotIn("use_observation", self.store.state(self.scope))

    def test_output_observation_retries_errors_and_requires_attributed_evidence(self):
        self.tick()
        self.api.usage_outputs.side_effect = AutomationError("调用记录暂时不可用")
        result = self.tick(manual=False)
        self.assertEqual(result["use_observation"]["state"], "awaiting_usage")
        self.assertIn("暂时不可用", result["use_observation"]["error"])
        self.tick(manual=False)
        self.assertEqual(self.api.usage_outputs.call_count, 1)
        state = self.store.state(self.scope)
        state["use_observation"]["last_checked"] -= 61
        self.store.save_state(self.scope, state)
        self.api.usage_outputs.side_effect = None
        self.api.usage_outputs.return_value = [{"at": time.time()}]
        result = self.tick(manual=False)
        observation = result["use_observation"]
        self.assertEqual(observation["state"], "output_observed")
        self.assertNotIn("error", observation)
        args, kwargs = self.api.usage_outputs.call_args
        self.assertEqual(args, ("20", 2, "example-model", observation["started"]))
        self.assertFalse(kwargs["cancelled"]())

    def test_legacy_observation_keeps_unknown_model_unverified(self):
        self.tick()
        state = self.store.state(self.scope)
        state["use_observation"].pop("model")
        self.store.save_state(self.scope, state)
        result = self.tick(manual=False)
        self.assertEqual(result["use_observation"]["state"], "awaiting_usage")
        self.api.usage_outputs.assert_not_called()

    def test_high_usage_rechecks_healthy_main_and_keeps_standby_after_cooldown(self):
        self.usage.activity.return_value = {"count_10m": 60, "count_30m": 60}
        self.store.save_state(self.scope, {"main_key_id": "20", "main_group_id": 3,
                                         "main_last_switch": time.time()})
        result = self.tick()
        self.assertEqual(self.probe.call_count, 4)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertIn("冷却", result["main_message"])
        state = self.store.state(self.scope)
        state["main_last_switch"] = time.time() - 601
        self.store.save_state(self.scope, state)
        result = self.tick(manual=False)
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 2)
        self.assertEqual(result["standby_group"], "S002-Pro")
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))

    def test_all_failures_preserve_daily_key(self):
        self.probe.side_effect = None
        self.grade_by_group = lambda group: 30
        self.tick()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertTrue(all(key == 10 for key, group in self.api.switches))

    def test_main_inflight_request_keeps_quality_monitoring_active(self):
        self.usage.activity.return_value = {"count_10m": 0, "count_30m": 0}
        self.api.concurrency[20] = 1
        result = self.tick(manual=False)
        self.assertEqual(self.probe.call_count, 6)
        self.assertEqual(result["activity"], "低频")
        self.assertEqual(self.api.bindings[20], 2)
        self.assertIn("已确认", result["main_message"])

    def test_busy_test_key_does_not_make_idle_main_key_active(self):
        self.usage.activity.return_value = {"count_10m": 0, "count_30m": 0}
        self.api.concurrency[10] = 1
        result = self.tick(manual=False)
        self.assertEqual(result["activity"], "空闲")
        self.probe.assert_not_called()

    def test_ranked_scan_stops_when_usage_becomes_idle_and_restores_test_key(self):
        self.api.bindings[10] = 3
        probe = lambda *args: SVG
        def become_idle(*args):
            result = probe(*args)
            if self.api.bindings[10] == 1:
                self.usage.activity.return_value = {"count_10m": 0, "count_30m": 0}
            return result
        self.probe.side_effect = become_idle
        result = self.tick(manual=False)
        self.assertEqual(self.probe.call_count, 4)
        self.assertEqual(self.api.switches, [(10, 1), (10, 3)])
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(result["activity"], "空闲")
        self.assertIn("无调用", result["message"])

    def test_manual_switch_targets_selected_role_and_records_names_without_secrets(self):
        result = self.engine.manual_switch(self.config, "main", 2)
        self.assertEqual(self.api.bindings, {10: 1, 20: 2, 30: 3})
        self.assertNotIn("private-test-secret", json.dumps(result))
        state = self.store.state(self.scope)
        self.assertGreater(state["main_manual_until"], time.time())
        self.assertEqual(state["main_key_id"], "20")
        self.engine.manual_switch(self.config, "test", 3)
        self.assertEqual(self.api.bindings[10], 3)

    def test_changing_primary_key_does_not_touch_previous_daily_key(self):
        self.settings["main_key_id"] = "30"
        self.tick()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[30], 2)

    def test_manual_primary_cooldown_is_respected_by_automatic_promotion(self):
        self.engine.manual_switch(self.config, "main", 1)
        result = self.tick()
        self.assertEqual(self.api.bindings[20], 1)
        self.assertEqual(self.api.bindings[10], 2)
        self.assertIn("冷却", result["main_message"])

    def test_running_request_allows_manual_main_switch(self):
        self.api.concurrency[20] = 1
        self.engine.manual_switch(self.config, "main", 2)
        self.assertEqual(self.api.switches, [(20, 2)])

    def test_running_request_still_prevents_manual_test_key_switch(self):
        self.api.concurrency[10] = 1
        with self.assertRaisesRegex(AutomationError, "仍有请求处理中"):
            self.engine.manual_switch(self.config, "test", 2)
        self.assertEqual(self.api.switches, [])

    def test_lost_write_reply_is_confirmed_without_sending_again(self):
        switch = self.api.switch
        def lose_reply(key, group):
            switch(key, group)
            raise AutomationError("AIHub 网络请求失败或返回格式异常")
        self.api.switch = lose_reply
        result = self.tick()
        self.assertEqual(self.api.switches, [(10, 2), (20, 2)])
        self.assertEqual(result["main_group_id"], 2)
        self.assertEqual(result["last_test"]["status"], "passed")
        self.assertIn("已确认", result["main_message"])

    def test_manual_switch_reads_binding_after_lost_write_reply(self):
        switch = self.api.switch
        def lose_reply(key, group):
            switch(key, group)
            raise AutomationError("AIHub 网络请求失败或返回格式异常")
        self.api.switch = lose_reply
        result = self.engine.manual_switch(self.config, "main", 2)
        self.assertEqual(self.api.switches, [(20, 2)])
        self.assertEqual(next(row for row in result["keys"] if row["id"] == "20")["group_id"], 2)

    def test_manual_attempt_recovers_after_readback_failure_without_resending(self):
        keys = self.api.keys
        self.api.keys = Mock(side_effect=[keys(), AutomationError("network")])
        with self.assertRaisesRegex(AutomationError, "尚未确认"):
            self.engine.manual_switch(self.config, "main", 2)
        rows = self.store.history(self.scope, 0, 10)[1]
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(rows[0]["key_id"], "20")
        self.api.keys = keys
        self.engine.key_choices(self.config)
        rows = self.store.history(self.scope, 0, 10)[1]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "confirmed")
        self.assertEqual(self.api.switches, [(20, 2)])

    def test_failed_write_with_unchanged_binding_is_not_confirmed(self):
        self.engine._account(self.config, self.settings)
        self.api.switch = Mock(side_effect=AutomationError("AIHub 接口返回 HTTP 403"))
        with self.assertRaisesRegex(AutomationError, "403"):
            self.engine._switch_and_readback(20, 2)
        self.api.switch.assert_called_once_with(20, 2)
        self.assertEqual(self.api.bindings[20], 3)

    def test_failed_readback_stays_unconfirmed_and_never_retries_write(self):
        self.engine._account(self.config, self.settings)
        switch = self.api.switch
        self.api.switch = Mock(side_effect=switch)
        self.api.keys = Mock(side_effect=AutomationError("网络请求失败"))
        with self.assertRaisesRegex(AutomationError, "尚未确认"):
            self.engine._switch_and_readback(20, 2)
        self.api.switch.assert_called_once_with(20, 2)

    def test_live_exclusion_prevents_main_promotion(self):
        result = self.tick()
        self.api.bindings[20] = 3
        self.snapshot["excluded_codes"] = ["S002-Pro"]
        before = copy.deepcopy(self.api.switches)
        self.engine._sync_main_key(self.config, self.settings, self.snapshot, result, lambda: False, time.time())
        self.assertEqual(self.api.switches, before)

    def test_passing_group_removed_from_display_cannot_be_promoted(self):
        result = self.tick()
        self.api.bindings[20] = 3
        self.snapshot["monitored_providers"] = self.snapshot["monitored_providers"][:1]
        before = copy.deepcopy(self.api.switches)
        self.engine._sync_main_key(self.config, self.settings, self.snapshot, result, lambda: False, time.time())
        self.assertEqual(self.api.switches, before)

    def test_main_promotion_rejects_mismatched_or_future_quality_result(self):
        result = self.tick()
        self.api.bindings[20] = 3
        state = self.store.state(self.scope)
        state.update(main_group_id=3, main_last_switch=0, main_manual_until=0)
        state.pop("use_observation", None)
        self.store.save_state(self.scope, state)
        for change in ({"model": "other-model"}, {"effort": "other-effort"},
                       {"finished": time.time() + 3600}):
            with self.subTest(change=change):
                changed = copy.deepcopy(result)
                changed["last_test"].update(change)
                before = copy.deepcopy(self.api.switches)
                self.engine._sync_main_key(self.config, self.settings, self.snapshot,
                                           changed, lambda: False, time.time())
                self.assertEqual(self.api.switches, before)
                self.assertIn("有效通过", changed["main_message"])


if __name__ == "__main__":
    unittest.main()
