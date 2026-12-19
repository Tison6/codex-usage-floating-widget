"""Observation runs candidate evaluation without automatically moving the main key."""

import json
import time
import unittest

from tests import test_key_roles
from core.aihub_visual_review import aggregate_results, parse_review
from core.aihub_quality import HISTORY_TASK_NAMES, TASKS


class ObservationTests(unittest.TestCase):
    setUp = test_key_roles.KeyRoleTests.setUp
    tick = test_key_roles.KeyRoleTests.tick
    def test_observation_tests_candidates_and_records_without_main_mutation(self):
        self.settings["mode"] = "observe"
        result = self.tick()
        self.assertEqual(self.api.bindings[20], 3)
        self.assertEqual(self.api.bindings[10], 2)
        self.assertTrue(all(key == 10 for key, _ in self.api.switches))
        self.assertEqual(result["decision"]["target_group_id"], 2)
        self.assertEqual(result["decision"]["main_group_id"], 3)
        self.assertEqual(self.store.decisions(self.scope)[0]["mode"], "observe")
        state = self.store.state(self.scope)
        self.assertNotIn("main_last_switch", state)
        self.assertTrue(state.get("routing_candidate"))
        self.settings["mode"] = "automatic"
        self.tick(manual=False)
        self.assertEqual(self.api.bindings[20], 2)

    def test_shared_observation_never_changes_shared_binding(self):
        self.settings.update(mode="observe", main_key_id="10")
        result = self.tick()
        self.assertEqual(self.api.bindings[10], 1)
        self.assertEqual(self.api.switches, [])
        self.assertIn("observation_notice", result)

    def test_observation_to_automatic_rechecks_exclusion(self):
        self.settings["mode"] = "observe"
        self.tick()
        self.settings["mode"] = "automatic"
        self.snapshot["excluded_codes"] = ["S002-Pro"]
        self.tick(manual=False)
        self.assertEqual(self.api.bindings[20], 3)

    def test_explicit_manual_switch_in_observation_is_allowed(self):
        self.settings["mode"] = "observe"
        self.engine.manual_switch(self.config, "main", 2)
        self.assertEqual(self.api.bindings[20], 2)

    def test_repeated_recommendation_does_not_create_refresh_duplicates(self):
        self.settings["mode"] = "observe"
        self.tick()
        before = len(self.store.decisions(self.scope))
        self.tick(manual=False)
        self.assertEqual(len(self.store.decisions(self.scope)), before)

    def test_first_automatic_cycle_is_counted_in_observation(self):
        self.settings["mode"] = "observe"
        result = self.tick(manual=False)
        self.assertGreater(result["observation"]["completed_tests"], 0)
        self.assertEqual(result["observation"]["switches"], 1)
        self.assertEqual(self.api.bindings[20], 3)

    def test_refresh_does_not_repeat_simulated_switch(self):
        self.settings["mode"] = "observe"
        self.tick()
        result = self.tick(manual=False)
        self.assertEqual(result["observation"]["switches"], 1)
        self.assertEqual(result["observation"]["reversals"], 0)

    def test_model_change_restarts_observation_session(self):
        self.settings["mode"] = "observe"
        self.tick()
        previous = self.store.state(self.scope)["observation"]["started"]
        self.settings["model"] = "another-model"
        result = self.tick()
        session = self.store.state(self.scope)["observation"]
        self.assertGreater(session["started"], previous)
        self.assertEqual(session["configuration"]["model"], "another-model")
        self.assertEqual(result["observation"]["switches"], 1)
        self.assertEqual(self.api.bindings[20], 3)

    def test_model_change_archives_previous_session(self):
        self.settings['mode'] = 'observe'
        self.tick(manual=False)
        previous = self.store.state(self.scope)['observation']
        self.settings['model'] = 'another-model'
        self.tick()
        archives = self.store.observation_sessions(self.scope)
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0]['started'], previous['started'])
        self.assertGreater(archives[0]['completed_tests'], 0)
        self.assertEqual(archives[0]['switches'], 1)
        self.assertEqual(archives[0]['end_reason'], '观察配置已变化')

    def test_mode_change_archives_session_once(self):
        self.settings['mode'] = 'observe'
        self.tick()
        self.settings['mode'] = 'automatic'
        self.tick(manual=False)
        self.tick(manual=False)
        archives = self.store.observation_sessions(self.scope)
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0]['end_reason'], '运行模式已变化')

    def test_external_binding_change_archives_virtual_history(self):
        self.settings['mode'] = 'observe'
        self.tick()
        self.api.bindings[20] = 1
        self.tick(manual=False)
        archives = self.store.observation_sessions(self.scope)
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0]['actual_group_id'], 3)
        self.assertEqual(archives[0]['group_id'], 2)
        self.assertEqual(self.api.bindings[20], 1)

    def test_external_main_switch_resets_virtual_binding_and_waits_cooldown(self):
        self.settings["mode"] = "observe"
        self.tick()
        self.api.bindings[20] = 1
        self.grade_by_group = lambda group: 90
        result = self.tick(manual=False)
        session = result["observation"]
        self.assertEqual(session["actual_group_id"], 1)
        self.assertEqual(session["group_id"], 1)
        self.assertEqual(session["switches"], 0)
        self.assertIn("冷却中", result["decision"]["blockers"])
        self.assertEqual(self.api.bindings[20], 1)

    def test_inflight_main_request_does_not_block_simulated_switch(self):
        self.settings["mode"] = "observe"
        self.api.concurrency[20] = 1
        result = self.tick()
        self.assertEqual(result["observation"]["switches"], 1)
        self.assertNotIn("等待主 key 在途请求完成", result["decision"]["blockers"])

    def test_mode_exit_invalidates_observation_recommendation(self):
        self.settings["mode"] = "observe"
        self.tick()
        self.settings["mode"] = "off"
        self.tick(manual=False)
        decisions = self.store.decisions(self.scope)
        self.assertTrue(all(row["state"] != "active" for row in decisions if row["mode"] == "observe"))
        self.assertNotIn("observation", self.store.state(self.scope))


class VisualVerdictTests(unittest.TestCase):
    def results(self, statuses):
        return {name: {"status": status, "number": 21 if name == "综合题" else None}
                for name, status in zip(HISTORY_TASK_NAMES, statuses)}

    def test_two_passed_tasks_allow_an_unknown_third(self):
        self.assertEqual(aggregate_results(self.results(["passed", "inconclusive", "passed"])), "passed")
        self.assertEqual(aggregate_results(self.results(["passed", "inconclusive", "inconclusive"])), "inconclusive")

    def test_wrong_answer_overrides_visual_votes(self):
        results = self.results(["passed"] * 3)
        results["综合题"]["number"] = 52
        self.assertEqual(aggregate_results(results), "failed")

    def test_partial_and_failed_are_distinct(self):
        self.assertEqual(aggregate_results(self.results(["passed", "failed", "passed"])), "failed")
        self.assertEqual(aggregate_results(self.results(["failed", "inconclusive", "passed"])), "failed")
        self.assertEqual(aggregate_results(self.results(["passed", "partial", "passed"])), "partial")
        self.assertEqual(aggregate_results(self.results(["failed"] * 3)), "failed")

    def test_review_requires_visible_evidence_for_every_task(self):
        with self.assertRaises(ValueError):
            parse_review(json.dumps({name: {"status": "passed", "reason": ""} for name, _, _ in TASKS}))

    def test_single_image_title_maps_to_the_only_requested_task(self):
        verdict = {"score": 96, "status": "passed", "reason": "答案为21，主要场景完整可辨"}
        result = parse_review(json.dumps({"飞天机上的糖果题": verdict}), ["综合题"], require_scores=True)
        self.assertEqual(result, {"综合题": verdict})
        for invalid in ({**verdict, "score": 101}, {**verdict, "reason": ""},
                        {**verdict, "status": "approved"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_review(json.dumps({"图内标题": invalid}), ["综合题"], require_scores=True)

    def test_single_image_title_normalization_rejects_ambiguous_reviews(self):
        verdict = {"score": 96, "status": "passed", "reason": "可见证据完整"}
        for payload, names in (({"图内标题": verdict}, None),
                               ({"图内标题": verdict}, ["综合题", "世界地图"]),
                               ({"标题一": verdict, "标题二": verdict}, ["综合题"])):
            with self.subTest(names=names), self.assertRaises(ValueError):
                parse_review(json.dumps(payload), names, require_scores=True)
