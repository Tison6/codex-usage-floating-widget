"""Mirror routing preserves safe fallback and avoids repeating uncertain writes."""

import unittest
from unittest.mock import Mock, patch

import requests

from core.site_endpoints import PreferredSiteSession
from core.aihub_automation import available_models, run_probe


class PreferredSiteSessionTests(unittest.TestCase):
    def session(self, site="square"):
        session = PreferredSiteSession(site)
        self.addCleanup(session.close)
        return session

    def test_primary_stays_first_and_returns_without_duplicate_call(self):
        session = self.session()
        response = Mock(status_code=200)
        with patch("requests.Session.request", return_value=response) as request:
            result = session.get("https://api.squarefaceicon.org/api/pricing?x=1", timeout=3)
        self.assertIs(result, response)
        request.assert_called_once_with(
            "GET", "https://api.sqface.sbs/api/pricing?x=1", timeout=3, allow_redirects=True)

    def test_read_fails_over_and_closes_unavailable_response(self):
        session = self.session()
        unavailable, success = Mock(status_code=503), Mock(status_code=200)
        with patch("requests.Session.request", side_effect=[unavailable, success]) as request:
            self.assertIs(session.get("https://api.sqface.sbs/api/pricing"), success)
        self.assertEqual(request.call_args_list[1].args[1], "https://api.squarefaceicon.org/api/pricing")
        unavailable.close.assert_called_once_with()
        self.assertEqual(session.active_host, "api.squarefaceicon.org")

    def test_timeout_fallback_and_next_read_try_primary_again(self):
        session = self.session("aihub")
        response = Mock(status_code=200)
        with patch("requests.Session.request", side_effect=[requests.Timeout(), response, response]) as request:
            session.get("https://aihub.dog/api/v1/providers")
            session.get("https://aihub.top/api/v1/providers")
        self.assertEqual([call.args[1] for call in request.call_args_list], [
            "https://aihub.dog/api/v1/providers", "https://aihub.top/api/v1/providers",
            "https://aihub.dog/api/v1/providers"])

    def test_authentication_failure_does_not_retry_as_network_outage(self):
        session = self.session("aihub")
        with patch("requests.Session.request", return_value=Mock(status_code=401)) as request:
            session.get("https://aihub.dog/api/v1/providers")
        self.assertEqual(request.call_count, 1)

    def test_incomplete_successful_read_falls_back_without_forwarding_validator(self):
        session = self.session("aihub")
        incomplete, valid = Mock(status_code=200), Mock(status_code=200)
        validate = lambda response: response is valid
        with patch("requests.Session.request", side_effect=[incomplete, valid]) as request:
            self.assertIs(session.get("https://aihub.dog/api/v2/public/providers",
                                      response_validator=validate), valid)
        incomplete.close.assert_called_once_with()
        self.assertEqual(session.active_host, "aihub.top")
        self.assertNotIn("response_validator", request.call_args.kwargs)

    def test_both_invalid_payloads_close_and_fail_without_accepting_host(self):
        session = self.session("aihub")
        responses = [Mock(status_code=200), Mock(status_code=200)]
        with patch("requests.Session.request", side_effect=responses):
            with self.assertRaises(requests.RequestException):
                session.get("https://aihub.dog/api/v2/public/providers", response_validator=lambda response: False)
        for response in responses:
            response.close.assert_called_once_with()

    def test_write_uses_reachable_host_once_when_outcome_uncertain(self):
        session = self.session("aihub")
        session.active_host = "aihub.top"
        with patch("requests.Session.request", side_effect=requests.Timeout()) as request:
            with self.assertRaises(requests.Timeout):
                session.put("https://aihub.dog/api/v1/keys/1", json={"group_id": 2})
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[1], "https://aihub.top/api/v1/keys/1")

    def test_login_can_use_fallback_but_other_hosts_are_unchanged(self):
        session = self.session("aihub")
        response = Mock(status_code=200)
        with patch("requests.Session.request", side_effect=[requests.ConnectionError(), response, response]) as request:
            session.post("https://aihub.dog/api/v1/auth/login", json={"email": "test@example.invalid"})
            session.get("https://example.invalid/resource")
        self.assertEqual(request.call_args_list[1].args[1], "https://aihub.top/api/v1/auth/login")
        self.assertEqual(request.call_args_list[2].args[1], "https://example.invalid/resource")

    def test_model_catalog_selects_fallback_for_the_following_paid_probe(self):
        session = self.session("aihub")
        catalog = Mock(status_code=200)
        catalog.json.return_value = {"data": [{"id": "test-model"}]}
        probe = Mock(status_code=200, headers={"Content-Type": "application/json"})
        probe.iter_content.return_value = [
            b'{"status":"completed","output":[{"type":"message","content":[{"type":"output_text","text":"21"}]}]}'
        ]
        with patch("requests.Session.request", side_effect=[requests.Timeout(), catalog, probe]) as request:
            self.assertEqual(available_models("https://aihub.top", "example", session), {"test-model"})
            self.assertEqual(run_probe("https://aihub.dog", "example", {
                "model": "test-model", "protocol": "responses", "effort": "low"
            }, "question", session), "21")
        self.assertEqual([call.args[1] for call in request.call_args_list], [
            "https://aihub.dog/v1/models", "https://aihub.top/v1/models", "https://aihub.top/v1/responses"])
        self.assertEqual(request.call_args.kwargs["headers"]["Authorization"], "Bearer example")
        catalog.close.assert_called_once_with()
        probe.close.assert_called_once_with()

    def test_model_catalog_closes_owned_session_when_request_fails(self):
        session = Mock(get=Mock(side_effect=requests.Timeout()))
        with patch("core.aihub_automation.PreferredSiteSession", return_value=session):
            with self.assertRaises(requests.Timeout):
                available_models("https://aihub.dog", "example")
        session.close.assert_called_once_with()
