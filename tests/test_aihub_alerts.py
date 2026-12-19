"""AIHub notice identity, persistence and priority regressions."""

import copy
import json
import unittest

from core.aihub_alerts import (
    DEFAULT_ALERT_COLORS, acknowledge_alerts, alert_scope, border_alert,
    colors_for, current_main_health, iq_role_colors, iq_role_states, pending_alerts, track_alerts,
)


def health_status(test_id=10, group_id=1, health="failed"):
    return {"main_group_id": group_id, "main_health": health,
            "main_health_group_id": group_id, "main_health_test_id": test_id,
            "main_message": "主分组检测未通过"}


def recommendation(test_id=20, source=1, target=2):
    return {"main_group_id": source, "decision": {
        "id": 1, "main_group_id": source, "target_group_id": target,
        "test_id": test_id, "reason": "候选通过", "blockers": ["冷却中"],
        "action": "switch", "state": "active"}}


class AIHubAlertTests(unittest.TestCase):
    def test_direct_main_key_detection_runs_main_while_test_group_keeps_its_result(self):
        status = {
            **health_status(health="passed"),
            "main_group_id": 1,
            "test_group_id": 3,
            "testing_group_id": 1,
            "testing_main": True,
            "recent_tests": [{"group_id": 3, "model": "fixture-model", "status": "failed"}],
            "model": "fixture-model",
        }

        self.assertEqual(iq_role_states(status), ("running", "failed"))
        self.assertEqual(iq_role_colors(status), ("#67D6FF", "#EF4444"))

    def test_shared_key_direct_result_does_not_override_current_main_health(self):
        status = {
            **health_status(health="inconclusive"),
            "shared_key": True,
            "model": "fixture-model",
            "direct_main_result": {"group_id": 1, "model": "fixture-model", "status": "passed"},
        }
        self.assertEqual(iq_role_colors(status), ("#F59E0B", "#F59E0B"))
        self.assertEqual(iq_role_colors({**status, "main_health": "unknown"}), ("#10B981", "#10B981"))

    def test_new_inconclusive_verdict_clears_previous_flash_without_new_alert(self):
        state = track_alerts({}, health_status(), 100)
        current = {**health_status(11), "main_health": {"status": "inconclusive", "retry_exhausted": False}}
        updated = track_alerts(state, current, 200)
        self.assertEqual(border_alert(updated), "")
        self.assertEqual(pending_alerts(updated), pending_alerts(state))

    def test_scope_normalizes_account_and_isolates_main_key(self):
        settings = {"base_url": "https://aihub.dog/", "main_key_id": 20, "key_id": 10}
        original = alert_scope(settings, " USER@example.invalid ")
        self.assertEqual(original, alert_scope({**settings, "main_key_id": "20"}, "user@example.invalid"))
        self.assertNotEqual(original, alert_scope(settings, "other@example.invalid"))
        self.assertNotEqual(original, alert_scope({**settings, "main_key_id": 21}, "user@example.invalid"))
        self.assertEqual(alert_scope({**settings, "main_key_id": ""}, "user@example.invalid"),
                         alert_scope({**settings, "main_key_id": 10}, "user@example.invalid"))
        self.assertNotIn("user", original)

    def test_only_final_main_failure_or_exhausted_unknown_creates_degradation(self):
        unknown = {**health_status(), "main_health": {"status": "inconclusive", "retry_exhausted": False}}
        for status in ({"iq": "failed"}, health_status(health="unknown"), health_status(health="passed"),
                       health_status(health="partial"), {**health_status(), "main_group_id": 2}, unknown):
            self.assertEqual(track_alerts({}, status, 100), {})
        exhausted = {**unknown, "main_health": {"status": "inconclusive", "retry_exhausted": True}}
        for status in (health_status(), exhausted):
            state = track_alerts({}, status, 100)
            self.assertEqual(border_alert(state), "degradation")


    def test_main_health_requires_matching_group_and_explicit_verdict(self):
        for health in ("passed", "failed", "partial", "unknown"):
            with self.subTest(health=health):
                status = {**health_status(health=health), "main_group_id": "1"}
                self.assertEqual(current_main_health(status), health)
                self.assertEqual(current_main_health({**status, "main_group_id": 2}), "unknown")
                self.assertEqual(current_main_health({**status, "main_health_group_id": None}), "unknown")
        self.assertEqual(current_main_health({}), "unknown")
        self.assertEqual(current_main_health(health_status(health="inconclusive")), "inconclusive")

    def test_dictionary_main_health_uses_verdict_and_companion_group_identity(self):
        for health in ("passed", "failed", "partial", "unknown"):
            with self.subTest(health=health):
                status = {**health_status(), "main_health": {"status": health}}
                self.assertEqual(current_main_health(status), health)
                self.assertEqual(current_main_health({**status, "main_group_id": 2}), "unknown")
                self.assertEqual(current_main_health({**status, "main_health_group_id": None}), "unknown")
                events = pending_alerts(track_alerts({}, status, 100))
                self.assertEqual(len(events), int(health == "failed"))
                if events:
                    self.assertEqual(events[0]["health"], health)
                    self.assertEqual(events[0]["group_id"], status["main_health_group_id"])
                    self.assertEqual(events[0]["test_id"], status["main_health_test_id"])
        for health in ({}, {"status": None}):
            with self.subTest(payload=health):
                self.assertEqual(current_main_health({**health_status(), "main_health": health}), "unknown")

    def test_dictionary_health_keeps_scalar_evidence_acknowledged_across_restart(self):
        status = health_status()
        state = track_alerts({}, status, 100)
        state = acknowledge_alerts(state, {event["id"] for event in pending_alerts(state)})
        state = json.loads(json.dumps(state))
        dictionary_status = {**status, "main_health": {"status": "failed", "checked_at": 200}}
        self.assertEqual(track_alerts(state, dictionary_status, 200), state)
        self.assertFalse(pending_alerts(state))
        refreshed = {**dictionary_status, "main_health_test_id": 11}
        events = pending_alerts(track_alerts(state, refreshed, 300))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["test_id"], 11)

    def test_acknowledgement_survives_restart_and_repeated_status(self):
        status = health_status()
        state = track_alerts({}, status, 100)
        state = acknowledge_alerts(state, {event["id"] for event in pending_alerts(state)})
        state = json.loads(json.dumps(state))
        self.assertEqual(track_alerts(state, {**status, "main_message": "更新提示"}, 200), state)
        self.assertFalse(pending_alerts(state))
        next_state = track_alerts(state, health_status(11), 300)
        self.assertEqual(len(pending_alerts(next_state)), 1)
        other_group = track_alerts(next_state, health_status(11, 2), 400)
        self.assertEqual(len(pending_alerts(other_group)), 2)

    def test_recovery_or_confirmed_switch_stops_flash_and_preserves_history(self):
        state = track_alerts({}, health_status(), 100)
        for progress in ({"main_group_id": 1, "iq": "passed"}, recommendation()):
            self.assertEqual(border_alert(track_alerts(state, progress, 200)), "degradation")
        for current in (health_status(health="passed"), health_status(health="partial"), {"main_group_id": 2}):
            updated = track_alerts(state, current, 300)
            self.assertEqual(border_alert(updated), "")
            self.assertEqual(pending_alerts(updated), pending_alerts(state))


    def test_recommendation_identity_ignores_mode_blockers_and_repeated_decision_ids(self):
        status = recommendation()
        state = track_alerts({}, status, 100)
        confirmed = acknowledge_alerts(state, {event["id"] for event in pending_alerts(state)})
        for mode in ("off", "observe", "automatic"):
            updated = copy.deepcopy(status)
            updated["decision"].update(mode=mode, id=99, blockers=[], reason="可以切换", at=300)
            self.assertEqual(track_alerts(confirmed, updated, 300), confirmed)
        self.assertEqual(len(pending_alerts(track_alerts(confirmed, recommendation(21), 400))), 1)
        self.assertEqual(len(pending_alerts(track_alerts(confirmed, recommendation(target=3), 400))), 1)

    def test_recommendation_rejects_keep_wait_invalid_expired_and_wrong_main_group(self):
        status = recommendation()
        decisions = [{"action": "keep"}, {"action": "wait"}, {"state": "superseded"},
                     {"state": "executed"}, {"expires": 99}, {"target_group_id": 1},
                     {"target_group_id": None}, {"main_group_id": 3}]
        for changes in decisions:
            with self.subTest(changes=changes):
                self.assertEqual(track_alerts({}, {**status, "decision": {**status["decision"], **changes}}, 100), {})

    def test_decision_id_is_used_when_test_identity_is_unavailable(self):
        status = recommendation(None)
        state = track_alerts({}, status, 100)
        self.assertEqual(track_alerts(state, status, 200), state)
        status["decision"]["id"] = 2
        self.assertEqual(len(pending_alerts(track_alerts(state, status, 300))), 2)

    def test_priority_and_snapshot_acknowledgement_preserve_new_notices(self):
        state = track_alerts({}, recommendation(), 100)
        shown = {event["id"] for event in pending_alerts(state)}
        self.assertEqual(border_alert(state, True), "square")
        state = track_alerts(state, health_status(), 200)
        self.assertEqual(border_alert(state, True), "degradation")
        state = acknowledge_alerts(state, shown)
        self.assertEqual(border_alert(state, True), "degradation")
        state = acknowledge_alerts(state, {event["id"] for event in pending_alerts(state)})
        self.assertEqual(border_alert(state, True), "square")
        self.assertEqual(border_alert(state), "")

    def test_each_color_pair_validates_independently(self):
        settings = {"degradation_alert_colors": ["#ab12cd", "invalid"],
                    "recommendation_alert_colors": ["#123456", "#654321"]}
        self.assertEqual(colors_for({}, "degradation"), DEFAULT_ALERT_COLORS)
        self.assertEqual(colors_for(settings, "degradation"), ("#AB12CD", DEFAULT_ALERT_COLORS[1]))
        self.assertEqual(colors_for(settings, "recommendation"), ("#123456", "#654321"))
