import json
import unittest

from core.square_alerts import confirm_changes, observed_ratios, track_ratio_changes


class SquareAlertTests(unittest.TestCase):
    def test_baseline_survives_stale_data_restart_and_rename(self):
        initial = observed_ratios({"group": {"id": 5, "ratio": "0.10"},
                                  "unfollowed": {"id": 6, "ratio": 2}})
        state = track_ratio_changes({}, initial, ["group"], 1)
        self.assertEqual(state["events"], [])
        self.assertEqual(len(state["baseline"]), 1)
        missing = observed_ratios({"group": {"id": 5}, "invalid": {"ratio": "NaN"}})
        self.assertEqual(track_ratio_changes(state, missing, ["group"], 2), state)
        state = json.loads(json.dumps(state))
        renamed = observed_ratios({"renamed": {"id": 5, "ratio": "0.1001"}})
        state = track_ratio_changes(state, renamed, ["group"], 3)
        self.assertEqual(state["events"][0]["name"], "renamed")
        self.assertEqual(state["events"][0]["before"], "0.10")
        self.assertEqual(track_ratio_changes(state, renamed, ["group"], 4), state)
        state = confirm_changes(state, {1})
        state = track_ratio_changes(state, initial, ["group"], 5)
        self.assertEqual([entry["confirmed"] for entry in state["events"]], [True, False])

    def test_unfollow_then_refollow_creates_a_fresh_baseline(self):
        state = track_ratio_changes({}, observed_ratios({"group": {"ratio": 1}}), ["group"], 1)
        state = track_ratio_changes(state, {}, [], 2)
        state = track_ratio_changes(state, observed_ratios({"group": {"ratio": 2}}), ["group"], 3)
        self.assertEqual(state["events"], [])
