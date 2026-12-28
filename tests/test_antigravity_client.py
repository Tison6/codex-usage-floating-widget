"""Isolated tests for Antigravity quota parsing and local task state."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from core.antigravity_client import AntigravityQuotaClient


class AntigravityQuotaClientTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.data_directory = Path(self.temporary_directory.name)
        self.client = AntigravityQuotaClient(
            daemon_dir=self.data_directory / "daemon",
            history_path=self.data_directory / "history" / "quota.json",
        )

    def test_fetch_parses_all_four_windows_and_restores_them_from_cache(self):
        self.client._post = Mock(return_value={
            "response": {
                "groups": [{
                    "buckets": [
                        {
                            "bucketId": "gemini-5h",
                            "remainingFraction": 0.73,
                            "resetTime": "2026-12-14T17:00:00Z",
                        },
                        {
                            "bucketId": "gemini-weekly",
                            "remainingFraction": 0.72,
                            "resetTime": "2026-12-20T12:00:00Z",
                        },
                        {"bucketId": "3p-5h", "remainingFraction": 0, "resetTime": 1797274800},
                        {"bucketId": "3p-weekly", "remainingFraction": 0.35, "resetTime": 1797796800},
                        {
                            "bucketId": "unrecognized-weekly",
                            "remainingFraction": "not-a-number",
                            "resetTime": "invalid",
                        },
                    ],
                }],
            },
        })

        result = self.client.fetch()

        self.assertTrue(result["success"])
        self.assertEqual(result["gemini_5h"]["remaining_percent"], 73.0)
        self.assertEqual(result["gemini_weekly"]["remaining_percent"], 72.0)
        self.assertEqual(result["claude_gpt_5h"]["remaining_percent"], 0.0)
        self.assertEqual(result["claude_gpt_5h"]["reset_at"], 1797274800)
        self.assertEqual(result["claude_gpt_weekly"]["remaining_percent"], 35.0)
        self.assertEqual(result["claude_gpt_weekly"]["reset_at"], 1797796800)
        self.assertNotIn("unrecognized-weekly", result)
        self.assertTrue(self.client.history_path.is_file())

        self.client._post.side_effect = OSError("local service offline")
        cached = self.client.fetch()
        self.assertTrue(cached["stale"])
        self.assertEqual(cached["claude_gpt_5h"], result["claude_gpt_5h"])
        self.assertEqual(cached["claude_gpt_weekly"], result["claude_gpt_weekly"])

    def test_old_cache_retains_both_weekly_quotas_without_guessing_reset_dates(self):
        self.client._save_history([{"timestamp": int(time.time()), "gemini": 72, "claude_gpt": 0}])
        self.client._post = Mock(side_effect=OSError("local service offline"))

        result = self.client.fetch()

        self.assertTrue(result["stale"])
        self.assertIsNone(result["gemini_5h"])
        self.assertIsNone(result["claude_gpt_5h"])
        for key, expected in (("gemini_weekly", 72), ("claude_gpt_weekly", 0)):
            self.assertEqual(result[key]["remaining_percent"], expected)
            self.assertIsNone(result[key]["reset_at"])
            self.assertEqual(result[key]["curve_points"], [])

    def test_check_task_running_distinguishes_idle_active_and_unknown(self):
        responses = (
            ({"response": {}}, False),
            ({"response": {"trajectory-1": {"status": "RUNNING"}}}, True),
            ({"response": {"trajectory-1": {"title": "task without status"}}}, None),
        )

        for payload, expected in responses:
            with self.subTest(expected=expected):
                self.client._post = Mock(return_value=payload)
                self.assertIs(self.client.check_task_running(), expected)

    def test_only_weekly_curves_use_each_pools_current_reset_cycle(self):
        now = int(time.time())
        week = 7 * 86400
        gemini_reset = now + 86400
        claude_reset = now + 5 * 86400
        history = [
            {
                "timestamp": now - 3 * 86400,
                "gemini_weekly": 92.0,
                "gemini_weekly_reset_at": gemini_reset,
                "claude_gpt_weekly": 3.0,
                "claude_gpt_weekly_reset_at": claude_reset - week,
            },
            {
                "timestamp": now,
                "gemini_weekly": 71.0,
                "gemini_weekly_reset_at": gemini_reset,
                "claude_gpt_weekly": 54.0,
                "claude_gpt_weekly_reset_at": claude_reset,
                "gemini_5h": 58.0,
                "gemini_5h_reset_at": now + 900,
            },
        ]
        pools = {
            "gemini_5h": {"remaining_percent": 58.0, "reset_at": now + 900},
            "gemini_weekly": {"remaining_percent": 71.0, "reset_at": gemini_reset},
            "claude_gpt_5h": {"remaining_percent": 0.0, "reset_at": now + 1200},
            "claude_gpt_weekly": {"remaining_percent": 54.0, "reset_at": claude_reset},
        }

        result = self.client._display_pools(pools, history, now)

        self.assertEqual(result["gemini_weekly"]["curve_points"], [(3 / 7, 92.0), (6 / 7, 71.0)])
        self.assertEqual(result["claude_gpt_weekly"]["curve_points"], [(2 / 7, 54.0)])
        self.assertEqual(result["gemini_5h"], pools["gemini_5h"])
        self.assertEqual(result["claude_gpt_5h"], pools["claude_gpt_5h"])

    def test_fetch_keeps_live_quota_when_history_write_fails(self):
        self.client._post = Mock(return_value={
            "response": {
                "groups": [{
                    "buckets": [
                        {"bucketId": "gemini-5h", "remainingFraction": 0.81},
                        {"bucketId": "gemini-weekly", "remainingFraction": 0.64},
                    ],
                }],
            },
        })
        self.client._save_history = Mock(side_effect=OSError("temporary disk failure"))

        result = self.client.fetch()

        self.assertTrue(result["success"])
        self.assertEqual(result["source"], "Antigravity 本地 Language Server")
        self.assertEqual(result["gemini_5h"]["remaining_percent"], 81.0)
        self.assertEqual(result["gemini_weekly"]["remaining_percent"], 64.0)
        self.assertNotIn("stale", result)
        self.assertNotIn("error", result)
        self.client._post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
