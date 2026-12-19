"""Isolated tests for Antigravity quota parsing and local task state."""

import tempfile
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

    def test_fetch_parses_known_weekly_pools_and_skips_unknown_pool(self):
        self.client._post = Mock(return_value={
            "response": {
                "groups": [{
                    "buckets": [
                        {
                            "bucketId": "gemini-weekly",
                            "remainingFraction": 0.72,
                            "resetTime": "2026-12-20T12:00:00Z",
                        },
                        {
                            "bucketId": "3p-weekly",
                            "remainingFraction": 0.35,
                            "resetTime": "2026-12-21T12:00:00Z",
                        },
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
        self.assertEqual(result["gemini"]["remaining_percent"], 72.0)
        self.assertEqual(result["claude_gpt"]["remaining_percent"], 35.0)
        self.assertNotIn("unrecognized-weekly", result)
        self.assertTrue(self.client.history_path.is_file())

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

    def test_fetch_keeps_live_quota_when_history_write_fails(self):
        self.client._post = Mock(return_value={
            "response": {
                "groups": [{
                    "buckets": [
                        {"bucketId": "gemini-weekly", "remainingFraction": 0.81},
                        {"bucketId": "3p-weekly", "remainingFraction": 0.64},
                    ],
                }],
            },
        })
        self.client._save_history = Mock(side_effect=OSError("temporary disk failure"))

        result = self.client.fetch()

        self.assertTrue(result["success"])
        self.assertEqual(result["source"], "Antigravity 本地 Language Server")
        self.assertEqual(result["gemini"]["remaining_percent"], 81.0)
        self.assertEqual(result["claude_gpt"]["remaining_percent"], 64.0)
        self.assertNotIn("stale", result)
        self.assertNotIn("error", result)
        self.client._post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
