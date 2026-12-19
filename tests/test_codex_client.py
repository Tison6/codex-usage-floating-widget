"""Quota request cleanup and honest cached-data behavior during failures."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from core.codex_client import CodexUsageClient


class CodexClientTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.auth = Path(self.directory.name) / "auth.json"
        self.auth.write_text(json.dumps({"tokens": {"refresh_token": "placeholder"}}), encoding="utf-8")
        self.client = CodexUsageClient(str(self.auth))
        self.addCleanup(self.client.session.close)
        self.client.session = Mock()
        self.client.reload_auth_if_needed = Mock(return_value=True)
        self.client._credential_identity = (None, None)

    def response(self, status=200, payload=None):
        response = Mock(status_code=status)
        response.json.return_value = {} if payload is None else payload
        response.headers = {}
        return response

    def test_success_and_http_errors_close_the_response(self):
        for status in (200, 429, 503):
            with self.subTest(status=status):
                self.client._retry_at = 0
                response = self.response(status)
                self.client.session.get.return_value = response
                result = self.client.fetch_usage(force=True)
                self.assertEqual(result.get("stale", False), status != 200)
                response.close.assert_called_once()

    def test_http_error_keeps_original_sample_time_and_marks_cached_data_stale(self):
        self.client.cached_data = {"success": True, "fetch_time": "10:00:00", "weekly_window": {"remaining_percent": 41}}
        for status in (429, 503):
            self.client._retry_at = 0
            self.client.session.get.return_value = self.response(status)
            result = self.client.fetch_usage(force=True)
            self.assertTrue(result["stale"])
            self.assertIn(str(status), result["error"])
            self.assertEqual(result["fetch_time"], "10:00:00")
            self.assertNotIn("stale", self.client.cached_data)

    def test_malformed_response_is_reported_and_closed(self):
        response = self.response(payload=[])
        self.client.session.get.return_value = response
        result = self.client.fetch_usage(force=True)
        self.assertFalse(result["success"])
        self.assertIn("格式异常", result["error"])
        response.close.assert_called_once()

    def test_unauthorized_response_is_closed_before_token_refresh(self):
        rejected, accepted = self.response(401), self.response()
        self.client.session.get.side_effect = [rejected, accepted]
        def refresh():
            rejected.close.assert_called_once()
            return True
        self.client.refresh_access_token = refresh
        self.assertTrue(self.client.fetch_usage(force=True)["success"])
        rejected.close.assert_called_once()
        accepted.close.assert_called_once()

    def test_transient_network_failure_closes_retry_response(self):
        accepted = self.response()
        self.client.session.get.side_effect = [requests.Timeout(), accepted]
        with patch("core.codex_client.time.sleep"):
            self.assertTrue(self.client.fetch_usage(force=True)["success"])
        accepted.close.assert_called_once()

    def test_refresh_response_is_closed_on_success_rejection_and_bad_json(self):
        for status, payload in ((200, {"access_token": "placeholder"}), (403, {}), (200, [])):
            with self.subTest(status=status, payload=payload):
                response = self.response(status, payload)
                self.client.session.post.return_value = response
                self.assertEqual(self.client.refresh_access_token(), status == 200 and isinstance(payload, dict))
                response.close.assert_called_once()

    def test_failed_cc_switch_query_closes_database(self):
        path = Path(self.directory.name) / "cc-switch.db"
        connection = sqlite3.connect(path)
        with patch("core.codex_client.os.path.expanduser", return_value=str(path)), \
                patch("sqlite3.connect", return_value=connection):
            self.assertIsNone(self.client._get_fallback_tokens_from_cc_switch())
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_missing_or_invalid_auth_cannot_reuse_previous_account(self):
        self.client._get_fallback_tokens_from_cc_switch = Mock(return_value=None)
        self.client._access_token = "example"
        self.client._account_id = "old-account"
        self.auth.unlink()
        self.assertFalse(CodexUsageClient.reload_auth_if_needed(self.client))
        self.assertIsNone(self.client._access_token)
        self.assertIsNone(self.client._account_id)
        self.auth.write_text('[]', encoding="utf-8")
        self.assertFalse(CodexUsageClient.reload_auth_if_needed(self.client))

    def test_refresh_replace_failure_preserves_original_and_removes_temporary(self):
        original = self.auth.read_bytes()
        self.client._access_token = "example"
        response = self.response(payload={"access_token": "placeholder"})
        self.client.session.post.return_value = response
        with patch("core.codex_client.os.replace", side_effect=PermissionError("private-detail")):
            self.assertFalse(self.client.refresh_access_token())
        self.assertEqual(self.auth.read_bytes(), original)
        self.assertEqual(list(self.auth.parent.glob('.widget-auth-*.tmp')), [])
        self.assertEqual(self.client._access_token, "example")
        self.assertNotIn("private-detail", self.client.last_error)
        response.close.assert_called_once()

    def test_login_during_refresh_is_preserved_and_used_without_second_refresh(self):
        self.client.reload_auth_if_needed = lambda: CodexUsageClient.reload_auth_if_needed(self.client)
        self.client._get_fallback_tokens_from_cc_switch = Mock(return_value=None)
        new_login = {"tokens": {"access_token": "changeme", "account_id": "other-account"}}
        def respond(*args, **kwargs):
            self.auth.write_text(json.dumps(new_login), encoding="utf-8")
            return self.response(payload={"access_token": "your-api-key"})
        self.client.session.post.side_effect = respond
        self.assertTrue(self.client.refresh_access_token())
        self.assertEqual(json.loads(self.auth.read_text(encoding="utf-8")), new_login)
        self.assertEqual(self.client._account_id, "other-account")
        self.assertEqual(self.client._access_token, "changeme")
        self.assertEqual(list(self.auth.parent.glob('.widget-auth-*.tmp')), [])

    def test_refresh_lock_prevents_a_second_request(self):
        lock = Mock()
        lock.tryLock.return_value = False
        with patch("PyQt5.QtCore.QLockFile", return_value=lock):
            self.assertFalse(self.client.refresh_access_token())
        self.client.session.post.assert_not_called()

    def test_refresh_retry_uses_new_account_header_and_drops_old_cache(self):
        self.client._account_id = "old-account"
        self.client._access_token = "example"
        self.client._credential_identity = ("old-account", "example")
        self.client.cached_data = {"success": True, "plan_type": "OLD"}
        captured = []
        def get(url, headers, timeout):
            captured.append(dict(headers))
            return self.response(401 if len(captured) == 1 else 503)
        def refresh():
            self.client._account_id = "new-account"
            self.client._access_token = "placeholder"
            return True
        self.client.session.get.side_effect = get
        self.client.refresh_access_token = refresh
        result = self.client.fetch_usage(force=True)
        self.assertEqual(captured[1]["ChatGPT-Account-Id"], "new-account")
        self.assertEqual(captured[1]["Authorization"], "Bearer placeholder")
        self.assertFalse(result["success"])
        self.assertIsNone(self.client.cached_data)

    def test_account_change_bypasses_recent_cache_and_clears_old_cooldown(self):
        self.client.cached_data = {"success": True, "plan_type": "OLD"}
        self.client.last_fetch_time = 100
        self.client._retry_at = 999
        self.client._account_id = "new-account"
        self.client.session.get.return_value = self.response(payload={"plan_type": "pro"})
        with patch("core.codex_client.time.time", return_value=101):
            result = self.client.fetch_usage()
        self.assertEqual(result["plan_type"], "PRO")
        self.assertEqual(result["fetched_at"], 101)
        self.assertNotIn("new-account", result["account_key"])
        self.client.session.get.assert_called_once()

    def test_rate_limit_blocks_even_forced_requests_until_server_deadline(self):
        limited = self.response(429)
        limited.headers = {"Retry-After": "120"}
        self.client.session.get.side_effect = [limited, self.response()]
        with patch("core.codex_client.time.time", return_value=100):
            self.assertEqual(self.client.fetch_usage(force=True)["retry_at"], 220)
        with patch("core.codex_client.time.time", return_value=219):
            self.assertEqual(self.client.fetch_usage(force=True)["retry_at"], 220)
        self.assertEqual(self.client.session.get.call_count, 1)
        with patch("core.codex_client.time.time", return_value=220):
            self.assertTrue(self.client.fetch_usage(force=True)["success"])
        self.assertEqual(self.client.session.get.call_count, 2)

    def test_retry_after_accepts_http_date_and_rejects_nonfinite_values(self):
        limited = self.response(429)
        with patch("core.codex_client.time.time", return_value=0):
            limited.headers = {"Retry-After": "Thu, 01 Jan 1970 00:02:00 GMT"}
            self.assertEqual(self.client._retry_delay(limited), 120)
            for value in ("nan", "inf", "invalid", None):
                limited.headers = {"Retry-After": value}
                self.assertEqual(self.client._retry_delay(limited), 60)

    def test_refresh_followed_by_limit_or_server_error_keeps_valid_token(self):
        for status in (429, 503):
            with self.subTest(status=status):
                self.client._retry_at = 0
                self.client._access_token = "placeholder"
                self.client.session.get.side_effect = [self.response(401), self.response(status)]
                self.client.refresh_access_token = Mock(return_value=True)
                result = self.client.fetch_usage(force=True)
                self.assertIn(str(status), result["error"])
                self.assertEqual(self.client._access_token, "placeholder")
                self.client.refresh_access_token.assert_called_once()

    def test_network_retry_rate_limit_is_preserved(self):
        limited = self.response(429)
        limited.headers = {"Retry-After": "90"}
        self.client.session.get.side_effect = [requests.Timeout(), limited]
        with patch("core.codex_client.time.sleep"), patch("core.codex_client.time.time", return_value=100):
            result = self.client.fetch_usage(force=True)
        self.assertEqual(result["retry_at"], 190)
        self.assertIn("429", result["error"])
        limited.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
