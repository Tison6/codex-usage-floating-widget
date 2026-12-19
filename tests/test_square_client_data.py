"""Square public failures, model provenance, cache freshness, and resource cleanup."""

import copy
import unittest
from unittest.mock import Mock, patch

import requests

from core.square_client import SquareAPIClient, parse_output_price


class SquarePublicDataTests(unittest.TestCase):
    def setUp(self):
        network = patch("requests.sessions.Session.request",
                        side_effect=AssertionError("Unexpected network request"))
        network.start()
        self.addCleanup(network.stop)
        clock = patch("core.square_client.time.time", return_value=1000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.group = "混池优惠"
        self.model = "example-model-a"
        self.config = {"square_selected_groups": [self.group],
                       "square_selected_models": [self.model],
                       "square_group_models": {self.group: self.model}}
        self.client = SquareAPIClient(config=self.config)
        self.addCleanup(self.client.session.close)
        self.responses = []
        self.failed_urls = set()
        self.payloads = {
            self.client.GROUPS_URL: {"success": True, "data": {self.group: {"ratio": "0.1"}}},
            self.client.PRICING_URL: {"success": True, "data": [
                {"model_name": self.model, "model_ratio": 2, "completion_ratio": 3,
                 "enable_groups": [self.group]}]},
            self.model: {"success": True, "data": {"groups": [
                {"group": self.group, "avg_tps": 12.5, "avg_ttft_ms": 200,
                 "avg_latency_ms": 3000, "success_rate": 92,
                 "series": [{"timestamp": 900, "success_rate": 90}]}]}},
        }
        self.client.session.get = Mock(side_effect=self.get)
        self.fallback = Mock()
        self.fallback.headers = {}
        self.fallback.get.side_effect = self.get
        self.sessions = patch("core.square_client.PreferredSiteSession", return_value=self.fallback)
        self.sessions.start()
        self.addCleanup(self.sessions.stop)

    def response(self, payload, status=200):
        response = Mock(status_code=status)
        if isinstance(payload, Exception):
            response.json.side_effect = payload
        else:
            response.json.return_value = copy.deepcopy(payload)
        self.responses.append(response)
        return response

    def get(self, url, *, params=None, **kwargs):
        if url in self.failed_urls:
            raise requests.ConnectionError("example-private-error")
        key = params["model"] if url == self.client.PERF_URL else url
        return self.response(self.payloads[key])

    def assert_responses_closed(self):
        for response in self.responses:
            response.close.assert_called_once_with()

    def test_complete_data_keeps_exact_model_source_and_window(self):
        data = self.client.fetch_data(force=True)
        self.assertTrue(data["success"])
        row = data["monitored_rows"][0]
        self.assertEqual(row["tps"], "12.5 t/s")
        self.assertEqual(row["success_rate"], 92)
        self.assertEqual(row["perf_model"], self.model)
        self.assertEqual(row["perf_hours"], 24)
        self.assertEqual(row["perf_source"], self.client.PERF_URL)
        self.assertEqual(row["perf_fetched_at"], 1000)
        self.assertFalse(row["perf_stale"])
        self.assertEqual(row["output_price"], "$1.2")
        self.assert_responses_closed()

    def test_pricing_failure_is_partial_and_keeps_fresh_ratio_evidence(self):
        self.failed_urls.add(self.client.PRICING_URL)
        data = self.client.fetch_data(force=True)
        self.assertFalse(data["success"])
        self.assertTrue(data["partial"])
        self.assertFalse(data["sources"]["pricing"]["success"])
        self.assertIsNone(data["sources"]["pricing"]["fetched_at"])
        self.assertIn("ratio_observations", data)
        self.assertNotIn("example-private-error", str(data))
        self.assertEqual(data["monitored_rows"], [])
        self.assertEqual(data["all_models"], [])
        self.assertEqual(data["all_groups"][0]["name"], self.group)

    def test_failed_pricing_uses_old_prices_with_original_time_and_stale_status(self):
        first = self.client.fetch_data(force=True)
        self.clock.return_value = 1100
        self.failed_urls.add(self.client.PRICING_URL)
        data = self.client.fetch_data(force=True)
        self.assertFalse(data["success"])
        self.assertTrue(data["stale"])
        self.assertEqual(data["updated_at"], first["updated_at"])
        self.assertEqual(data["monitored_rows"][0]["output_price"], "$1.2")
        self.assertEqual(data["monitored_rows"][0]["price_fetched_at"], 1000)
        self.assertTrue(data["monitored_rows"][0]["price_stale"])
        self.assertEqual(data["sources"]["groups"]["fetched_at"], 1100)
        self.assert_responses_closed()

    def test_group_failure_does_not_replay_ratio_observations(self):
        self.client.fetch_data(force=True)
        self.failed_urls.add(self.client.GROUPS_URL)
        data = self.client.fetch_data(force=True)
        self.assertFalse(data["success"])
        self.assertTrue(data["sources"]["groups"]["stale"])
        self.assertNotIn("ratio_observations", data)
        self.assertNotIn("ratio_scope", data)

    def test_malformed_catalogs_and_explicit_rejections_never_report_success(self):
        cases = [None, [], {"success": False, "data": []},
                 {"success": True, "data": {}},
                 {"success": True, "data": [None]},
                 {"success": True, "data": [{"model_name": None}]}]
        for payload in cases:
            with self.subTest(payload=payload):
                self.payloads[self.client.PRICING_URL] = payload
                data = self.client.fetch_data(force=True)
                self.assertFalse(data["success"])
                self.assertFalse(data["sources"]["pricing"]["success"])
                self.assertEqual(data["all_models"], [])
        self.assert_responses_closed()

    def test_invalid_model_group_lists_are_reported_as_pricing_failures(self):
        raw_model = self.payloads[self.client.PRICING_URL]["data"][0]
        for invalid in (7, self.group, {self.group: True}, [None]):
            with self.subTest(invalid=invalid):
                raw_model["enable_groups"] = invalid
                data = self.client.fetch_data(force=True)
                self.assertFalse(data["success"])
                self.assertFalse(data["sources"]["pricing"]["success"])
                self.assertEqual(data["all_models"], [])
        self.assert_responses_closed()

    def test_missing_model_never_borrows_a_static_or_default_model(self):
        self.payloads[self.client.PRICING_URL]["data"] = []
        data = self.client.fetch_data(force=True)
        self.assertTrue(data["success"])
        self.assertEqual(data["monitored_rows"], [])
        self.assertEqual(data["all_groups"][0]["tps"], "—")
        self.assertFalse(any(call.args[0] == self.client.PERF_URL
                             for call in self.client.session.get.call_args_list))

    def test_performance_is_not_borrowed_from_another_selected_model(self):
        other = "example-model-b"
        self.config["square_selected_models"].append(other)
        self.payloads[self.client.PRICING_URL]["data"].append(
            {"model_name": other, "model_ratio": 3, "enable_groups": [self.group]})
        self.payloads[other] = copy.deepcopy(self.payloads[self.model])
        self.payloads[self.model]["data"]["groups"] = []
        data = self.client.fetch_data(force=True)
        first, second = data["monitored_rows"]
        self.assertTrue(data["success"])
        self.assertEqual(first["tps"], "—")
        self.assertFalse(first["perf_available"])
        self.assertEqual(first["perf_model"], self.model)
        self.assertEqual(second["tps"], "12.5 t/s")
        self.assertEqual(second["perf_model"], other)

    def test_unsupported_model_has_no_group_price_or_performance(self):
        self.payloads[self.client.PRICING_URL]["data"][0]["enable_groups"] = ["another-group"]
        data = self.client.fetch_data(force=True)
        self.assertEqual(data["monitored_rows"], [])
        self.assertTrue(data["success"])
        self.assertEqual(len(data["all_models"]), 1)

    def test_failed_performance_is_distinct_from_successful_empty_samples(self):
        self.failed_urls.add(self.client.PERF_URL)
        failed = self.client.fetch_data(force=True)
        self.assertFalse(failed["success"])
        self.assertTrue(failed["partial"])
        self.assertTrue(failed["monitored_rows"][0]["perf_failed"])
        self.assertIn("性能更新失败", failed["error"])
        self.failed_urls.clear()
        self.payloads[self.model]["data"]["groups"] = []
        recovered = self.client.fetch_data(force=True)
        self.assertTrue(recovered["success"])
        self.assertFalse(recovered["monitored_rows"][0]["perf_failed"])
        self.assertIn("暂无", recovered["monitored_rows"][0]["perf_error"])

    def test_performance_cache_isolated_by_model_and_hours(self):
        first = self.client.fetch_model_perf(self.model, hours=1)
        self.payloads[self.model]["data"]["groups"][0]["avg_tps"] = 30
        second = self.client.fetch_model_perf(self.model, hours=24)
        cached = self.client.fetch_model_perf(self.model, hours=1)
        self.assertEqual(first[self.group]["tps"], "12.5 t/s")
        self.assertEqual(second[self.group]["tps"], "30.0 t/s")
        self.assertEqual(cached[self.group]["tps"], "12.5 t/s")
        self.assertEqual(cached[self.group]["perf_hours"], 1)
        self.assertTrue(cached[self.group]["perf_cached"])
        self.assertEqual(self.client.session.get.call_count, 2)

    def test_failed_performance_refresh_keeps_old_time_and_closes_fallback(self):
        first = self.client.fetch_model_perf(self.model)
        self.clock.return_value = 1100
        self.failed_urls.add(self.client.PERF_URL)
        stale = self.client.fetch_model_perf(self.model)
        self.assertEqual(stale[self.group]["perf_fetched_at"], first[self.group]["perf_fetched_at"])
        self.assertTrue(stale[self.group]["perf_stale"])
        self.assertTrue(stale[self.group]["perf_cached"])
        self.assertEqual(self.client.perf_cache[(self.model, 24)][0], 1000)
        self.fallback.close.assert_called_once_with()
        self.assert_responses_closed()

    def test_successful_fallback_closes_both_responses_and_session(self):
        rejected = self.response({}, status=503)
        self.client.session.get.side_effect = None
        self.client.session.get.return_value = rejected
        data = self.client.fetch_model_perf(self.model)
        self.assertEqual(data[self.group]["tps"], "12.5 t/s")
        self.fallback.close.assert_called_once_with()
        self.assert_responses_closed()

    def test_invalid_json_and_invalid_performance_shape_release_all_resources(self):
        for invalid in (ValueError("example bad JSON"), [], {"success": False},
                        {"data": {"groups": None}}, {"data": {"groups": [None]}}):
            with self.subTest(invalid=invalid):
                self.payloads[self.model] = invalid
                self.assertEqual(self.client.fetch_model_perf(self.model), {})
        self.assertEqual(self.fallback.close.call_count, 5)
        self.assert_responses_closed()

    def test_missing_and_invalid_metrics_stay_unknown(self):
        for invalid in (None, "invalid", -1, float("nan"), float("inf"), True):
            with self.subTest(invalid=invalid):
                self.client.perf_cache.clear()
                self.payloads[self.model]["data"]["groups"] = [{
                    "group": self.group, "avg_tps": invalid, "avg_ttft_ms": invalid,
                    "avg_latency_ms": invalid, "success_rate": invalid,
                    "series": [None, {}, {"success_rate": invalid}],
                }]
                metrics = self.client.fetch_model_perf(self.model)[self.group]
                self.assertIsNone(metrics["success_rate"])
                self.assertFalse(metrics["has_success_rate"])
                self.assertEqual(metrics["tps"], "—")
                self.assertEqual(metrics["series"], [])
                self.assertFalse(metrics["perf_available"])

    def test_zero_success_rate_and_valid_series_are_preserved(self):
        self.payloads[self.model]["data"]["groups"][0].update(
            success_rate=0, series=[{}, {"success_rate": 101},
                                    {"success_rate": 0}, {"success_rate": "99.5"}])
        metrics = self.client.fetch_model_perf(self.model)[self.group]
        self.assertEqual(metrics["success_rate"], 0)
        self.assertTrue(metrics["has_success_rate"])
        self.assertEqual([point["success_rate"] for point in metrics["series"]], [0, 99.5])

    def test_missing_ratios_do_not_invent_prices_or_alert_evidence(self):
        self.payloads[self.client.GROUPS_URL]["data"][self.group] = {}
        data = self.client.fetch_data(force=True)
        row = data["monitored_rows"][0]
        self.assertIsNone(row["ratio"])
        self.assertEqual(row["ratio_str"], "—")
        self.assertIsNone(row["effective_ratio"])
        self.assertEqual(row["output_price"], "—")
        self.assertEqual(data["ratio_observations"], {})

    def test_missing_model_ratio_stays_unknown_and_zero_group_ratio_is_preserved(self):
        raw_model = self.payloads[self.client.PRICING_URL]["data"][0]
        raw_model.pop("model_ratio")
        missing = self.client.fetch_data(force=True)["monitored_rows"][0]
        self.assertIsNone(missing["effective_ratio"])
        self.assertEqual(missing["output_price"], "—")
        raw_model["model_ratio"] = 2
        self.payloads[self.client.GROUPS_URL]["data"][self.group]["ratio"] = 0
        zero = self.client.fetch_data(force=True)["monitored_rows"][0]
        self.assertEqual(zero["effective_ratio"], 0)
        self.assertEqual(zero["output_price"], "$0")
        self.assertEqual(parse_output_price({"model_ratio": "invalid"}), ("—", "输出价格未知"))

    def test_recent_catalog_cache_does_not_hide_expired_performance(self):
        self.client.fetch_data(force=True)
        self.clock.return_value = 1050
        self.client.fetch_data(force=True)
        self.clock.return_value = 1061
        self.payloads[self.model]["data"]["groups"][0]["avg_tps"] = 40
        data = self.client.fetch_data()
        self.assertEqual(data["monitored_rows"][0]["tps"], "40.0 t/s")
        self.assertEqual(data["monitored_rows"][0]["perf_fetched_at"], 1061)



    def test_valid_empty_catalogs_with_no_followed_groups_are_successful(self):
        self.config["square_selected_groups"] = []
        self.payloads[self.client.GROUPS_URL]["data"] = {}
        self.payloads[self.client.PRICING_URL]["data"] = []
        data = self.client.fetch_data(force=True)
        self.assertTrue(data["success"])
        self.assertEqual(data["all_groups"], [])
        self.assertEqual(data["monitored_rows"], [])
        self.assert_responses_closed()


if __name__ == "__main__":
    unittest.main()
