"""Concurrent expired reads share the refreshed account login."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from core.aihub_client import AIHubClient
from core.aihub_automation import AccountAPI, AutomationError


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = AIHubClient(cache_dir=str(Path(directory.name) / "cache"),
                                  email="example@example.invalid", password="example")
        self.addCleanup(self.client.session.close)
        self.client.access_token = "placeholder"
        self.client.token_expiry = time.time() + 3600

    def test_concurrent_rejected_reads_login_once(self):
        barrier = threading.Barrier(4)
        self.client.session.post = Mock(return_value=Mock(status_code=200, json=lambda: {
            "code": 0, "data": {"access_token": "example", "expires_in": 3600}}))

        def refresh(_):
            barrier.wait(timeout=5)
            return self.client.ensure_authenticated(force=True, rejected_token="placeholder")

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(list(executor.map(refresh, range(4))), [True] * 4)
        self.client.session.post.assert_called_once()
        self.client.session.post.return_value.close.assert_called_once()
        self.assertEqual(self.client.access_token, "example")

    def test_same_rejected_token_still_forces_login(self):
        self.client.session.post = Mock(return_value=Mock(status_code=200, json=lambda: {
            "code": 0, "data": {"access_token": "example", "expires_in": 3600}}))
        self.assertTrue(self.client.ensure_authenticated(force=True, rejected_token="placeholder"))
        self.client.session.post.assert_called_once()

    def test_failed_login_does_not_expose_upstream_message(self):
        self.client.session.post = Mock(return_value=Mock(status_code=200, json=lambda: {
            "code": 1, "message": "private upstream response"}))
        self.assertFalse(self.client.ensure_authenticated(force=True))
        self.assertNotIn("private", self.client.last_error)

    def test_failed_refresh_discards_token_and_throttles_retries(self):
        self.client.session.headers["Authorization"] = "Bearer expired"
        self.client.session.post = Mock(return_value=Mock(status_code=503))
        with patch("core.aihub_client.time.monotonic", return_value=100):
            self.assertFalse(self.client.ensure_authenticated(force=True, rejected_token="placeholder"))
            self.assertFalse(self.client.ensure_authenticated())
        self.assertEqual(self.client.session.post.call_count, 2)
        self.assertIsNone(self.client.access_token)
        self.assertNotIn("Authorization", self.client.session.headers)
        with patch("core.aihub_client.time.monotonic", return_value=116):
            self.assertFalse(self.client.ensure_authenticated())
        self.assertEqual(self.client.session.post.call_count, 4)

    def test_corrected_credentials_bypass_failure_cooldown(self):
        self.client.session.post = Mock(return_value=Mock(status_code=401))
        self.assertFalse(self.client.ensure_authenticated(force=True))
        self.client.password = "placeholder"
        self.client.session.post = Mock(return_value=Mock(status_code=200, json=lambda: {
            "code": 0, "data": {"access_token": "example", "expires_in": 3600}}))
        self.assertTrue(self.client.ensure_authenticated())
        self.client.session.post.assert_called_once()

    def test_failed_provider_ranges_release_every_response(self):
        responses = []

        def unavailable(*args, **kwargs):
            response = Mock(status_code=503)
            responses.append(response)
            return response

        self.client.session.get = unavailable
        self.assertFalse(self.client.fetch_data(force=True)["success"])
        self.assertEqual(len(responses), 4)
        for response in responses:
            response.close.assert_called_once()


class AccountResponseTests(unittest.TestCase):
    def setUp(self):
        self.api = AccountAPI("https://aihub.dog", "example@example.invalid", "example")
        self.addCleanup(self.api.close)
        self.api.token_until = time.time() + 3600

    def test_account_responses_close_on_success_http_error_and_invalid_json(self):
        for status in (200, 400, 401, 403, 429, 503):
            with self.subTest(status=status):
                response = Mock(status_code=status)
                response.json.return_value = {"code": 0, "data": {"items": []}}
                self.api.session.request = Mock(return_value=response)
                if status == 200:
                    self.assertEqual(self.api.request("GET", "/usage", login=False), {"items": []})
                else:
                    with self.assertRaises(AutomationError):
                        self.api.request("GET", "/usage", login=False)
                response.close.assert_called_once()
        response = Mock(status_code=200)
        response.json.side_effect = ValueError("invalid account payload")
        self.api.session.request = Mock(return_value=response)
        with self.assertRaises(AutomationError):
            self.api.request("GET", "/usage", login=False)
        response.close.assert_called_once()

    def test_expired_read_closes_old_response_before_logging_in_again(self):
        expired = Mock(status_code=401)
        refreshed = Mock(status_code=200)
        refreshed.json.return_value = {"code": 0, "data": {"items": []}}
        self.api.session.request = Mock(side_effect=[expired, refreshed])

        def login():
            if self.api.token_until == 0:
                expired.close.assert_called_once()
                self.api.token_until = time.time() + 3600

        with patch.object(self.api, "login", side_effect=login):
            self.assertEqual(self.api.request("GET", "/usage"), {"items": []})
        expired.close.assert_called_once()
        refreshed.close.assert_called_once()
