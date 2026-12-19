"""AIHub supplier reference summaries stay independent of IQ model selection.

Public evidence inspected anonymously on 2026-12-01
https://aihub.dog/assets/ProviderHall-CFsloWKd.js
SHA-256 6439ccc848711bc74e7d0cf75a249ceb6a33d112e8b7f54b872507a01ee45879
Lr requests /api/v2/public/providers with range. Mf enumerates summary_models
keys. Hf projects one model's summary and checks range_cache.ready/stale.
The hall-summary-model-filter filters suppliers by summary key membership.
Anonymous provider and usage-stats endpoint probes returned HTTP 401.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import tempfile
import time
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from core.aihub_client import (AIHubClient, effective_multiplier_display, report_comparison_display,
                               select_input_price)


RANGES = ("1h", "6h", "24h", "7d")
ALPHA = "reference-alpha"
BETA = "reference-beta"


class ReferenceModelTests(unittest.TestCase):
    def test_openai_market_uses_catalogue_and_falls_back_to_last_good(self):
        self.client.openai_market_only = True
        model = "gpt-6.2-sol"
        seen = []
        broken = set()

        def get(url, **kwargs):
            query = parse_qs(urlsplit(url).query)
            seen.append(query)
            current = query["range"][0]
            original = deepcopy(self.items[current][0])
            summary = original.pop("summary_models")[ALPHA]
            code = original.pop("code")
            original.pop("platform")
            response = Mock(status_code=200)
            data = {
                "catalogue_version": 1,
                "catalogue_values": [code, "openai", "anthropic", summary, "Claude-Test"],
                "items": [
                    {**original, "catalogue_refs": {"code": 0, "platform": 1}, "catalogue_models": {model: 3}},
                    {**original, "group_id": 2, "catalogue_refs": {"code": 4, "platform": 2}, "catalogue_models": {model: 3}},
                ],
            }
            if current in broken:
                data["items"][0]["catalogue_refs"]["code"] = 999
            response.json.return_value = {"code": 0, "data": data}
            return response

        self.client.session.get = Mock(side_effect=get)
        result = self.client.fetch_data(force=True, model=model)
        self.assertTrue(result["success"])
        self.assertEqual(result["market_platform"], "OpenAI")
        self.assertEqual([row["code"] for row in result["all_providers"]], ["S001-Pro"])
        self.assertEqual(result["available_reference_models"], [model])
        self.assertTrue(all(query.get("view") == ["catalogue"] and query.get("include_media") == ["false"] for query in seen))
        broken.add("7d")
        stale = self.client.fetch_data(force=True, model=model)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["fetched_at"], result["fetched_at"])
        self.assertIn("7d 返回格式无法识别", stale["error"])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = AIHubClient(cache_dir=str(Path(directory.name) / "cache"))
        self.addCleanup(self.client.session.close)
        self.client.ensure_authenticated = Mock(return_value=True)
        self.responses = []
        self.failed_ranges = set()
        self.items = {}
        for index, range_key in enumerate(RANGES):
            summaries = {}
            for model, offset in ((ALPHA, 0), (BETA, 1)):
                summaries[model] = {
                    "user_latency_ms": 100 + index + offset * 1000,
                    "success_rate": 0.95 - index * 0.01 - offset * 0.1,
                    "tps": 10 + index + offset * 100,
                    "sample_count": 12,
                    "range_cache": {
                        "ready": True,
                        "stale": False,
                        "cache_hit_rate": 0.90 - index * 0.01 - offset * 0.1,
                        "reference_cache_hit_rate": 0.80 + offset * 0.1,
                    },
                    "effective_input_price_per_million": 0.30 + index + offset * 10,
                    "effective_multiplier": 0.10 + index * 0.01 + offset * 0.3,
                    "effective_multiplier_ready": True,
                }
            self.items[range_key] = [{
                "code": "S001-Pro",
                "group_id": 1,
                "platform": "openai",
                "visible_in_hall": True,
                "available": True,
                "rate_multiplier": 0.15,
                "cache_hit_rate": 0.99,
                "success_rates": {key: 0.99 for key in RANGES},
                "probe_success_rate_6h": 1.0,
                "effective_multiplier": 0.05,
                "effective_multiplier_ready": True,
                "avg_ttft_ms": 9000,
                "user_avg_ttft_ms": 8000,
                "summary_tps": 88,
                "output_tps": 77,
                "effective_input_price_per_million_1h": 9.0,
                "runtime_cache_1h": {"reference_cache_hit_rate": 0.99},
                "summary_models": summaries,
                "group_models": [{"model": "advertised-only"}],
                "model_detection": {
                    "status": "passed",
                    "model": "independent-detection-model",
                    "detected_at": "2026-12-01T10:00:00Z",
                    "presentation": {"text": {"answer": "21", "result": True}},
                },
            }]
        self.client.session.get = Mock(side_effect=self.get)

    def get(self, url, **kwargs):
        parsed = urlsplit(url)
        if parsed.path.endswith("/usage-stats"):
            payload = {"data": {"items": [{"code": "S001-Pro", "avg_ttft_ms": 7000}]}}
            response = Mock(status_code=200)
        else:
            query = parse_qs(parsed.query)
            self.assertEqual(set(query), {"range"})
            range_key = query["range"][0]
            payload = {"data": {"items": deepcopy(self.items[range_key])}}
            response = Mock(status_code=503 if range_key in self.failed_ranges else 200)
        response.json.return_value = payload
        self.responses.append(response)
        return response

    def fetch(self, model=ALPHA, **kwargs):
        return self.client.fetch_data(model=model, **kwargs)

    def test_report_comparisons_preserve_source_window_and_model_through_snapshot(self):
        for key, ratio in zip(RANGES, (1.62, 0.90, 0, None)):
            item = self.items[key][0]
            item["input_comparison"] = {"multiplier": 1.41}
            item["input_warning_comparison"] = {"multiplier": 1.75}
            item["summary_models"][ALPHA].update(
                input_comparison={"multiplier": ratio},
                input_warning_comparison={"multiplier": 1.68},
            )

        def response_with_threshold(url, **kwargs):
            response = self.get(url, **kwargs)
            payload = response.json()
            if "range=" in url:
                payload["data"].update(input_warning_window="7d", input_warning_threshold=1.8,
                                       input_warning_thresholds={"openai": 1.68})
                response.json.return_value = payload
            return response

        self.client.session.get.side_effect = response_with_threshold
        alpha = self.fetch()["all_providers"][0]
        aggregate = self.fetch(None)["all_providers"][0]
        beta = self.fetch(BETA)["all_providers"][0]
        self.assertEqual(alpha["report_ratio_by_range"], dict(zip(RANGES, (1.62, 0.90, 0, None))))
        self.assertEqual(aggregate["report_ratio_by_range"], dict.fromkeys(RANGES, 1.41))
        self.assertEqual(beta["report_ratio_by_range"], dict.fromkeys(RANGES))
        self.assertIsNone(beta["report_warning_ratio"])
        self.assertEqual(aggregate["report_warning_ratio"], 1.75)
        self.assertEqual(alpha["report_warning_window"], "7d")
        self.assertEqual(alpha["report_warning_threshold"], 1.68)
        badge, details = report_comparison_display(alpha)
        self.assertEqual(badge, "7d 上报偏高 +68.0%")
        self.assertIn("6h 0.90×（-10.0%）", details)
        self.assertIn("24h 0.00×（-100.0%）", details)
        self.assertIn("7d 暂无可比数据", details)
        self.assertIn("上报比均值 0.840×（3/4 窗）", details)
        values, corrections = effective_multiplier_display(alpha)
        self.assertEqual(values, ["0.08", "0.09", "0.10", "0.11"])
        self.assertEqual(list(corrections), list(RANGES))
        self.assertEqual(self.client.get_local_snapshot(ALPHA)["all_providers"][0], alpha)

    def test_report_ratio_mean_corrects_each_known_multiplier_even_when_its_comparison_is_missing(self):
        row = {
            "effective_multiplier_by_range": dict(zip(RANGES, (0.06, 0.08, None, 0.10))),
            "report_ratio_by_range": {"6h": 0.9, "24h": 1.5, "7d": float("nan")},
        }
        values, corrections = effective_multiplier_display(row)
        self.assertEqual(values, ["0.07", "0.10", "--", "0.12"])
        self.assertEqual(list(corrections), ["1h", "6h", "7d"])
        self.assertTrue(all("× 1.2 =" in note for note in corrections.values()))
        self.assertIn("上报比均值 1.200×（2/4 窗）", report_comparison_display(row)[1])

        row["report_ratio_by_range"] = {"24h": 1.5}
        self.assertEqual(effective_multiplier_display(row)[0], ["0.09", "0.12", "--", "0.15"])
        row["report_ratio_by_range"] = {"6h": 0.5, "24h": 1.5}
        self.assertEqual(effective_multiplier_display(row), (["0.06", "0.08", "--", "0.10"], {}))
        row.pop("report_ratio_by_range")
        self.assertEqual(effective_multiplier_display(row), (["0.06", "0.08", "--", "0.10"], {}))

    def test_live_snapshot_and_candidate_pool_share_corrected_ranking(self):
        for window, items in self.items.items():
            first = items[0]["summary_models"][ALPHA]
            first["effective_multiplier"] = 0.08
            second = deepcopy(items[0])
            second.update(code="S002-Pro", group_id=2)
            second["summary_models"][ALPHA]["effective_multiplier"] = 0.119
            if window in ("24h", "7d"):
                first["input_comparison"] = {"multiplier": 1.5}
            items.append(second)
        with patch.object(self.client, "get_candidate_pool", return_value="displayed"):
            result = self.fetch()
        for key in ("monitored_providers", "top_groups", "candidate_providers"):
            self.assertEqual([row["code"] for row in result[key]], ["S002-Pro", "S001-Pro"])
        self.assertEqual(result["all_providers"][0]["effective_multiplier"], 0.08)

    def test_upstream_stale_window_does_not_hide_available_comparisons(self):
        self.fetch()

        def stale_window(url, **kwargs):
            response = self.get(url, **kwargs)
            if "range=24h" in url:
                payload = response.json()
                payload["data"]["stale"] = True
                response.json.return_value = payload
                if not kwargs["response_validator"](response):
                    from requests import RequestException
                    raise RequestException("Site returned incomplete data")
            return response

        self.items["1h"][0]["summary_models"][ALPHA]["input_comparison"] = {"multiplier": 1.42}
        self.client.session.get.side_effect = stale_window
        result = self.fetch(force=True)
        self.assertTrue(result["success"])
        self.assertEqual(result["missing_ranges"], ["24h"])
        self.assertIn("24h 站点行情暂未就绪", result["warning"])
        self.assertEqual(result["all_providers"][0]["report_ratio_by_range"]["1h"], 1.42)
        self.assertIsNone(result["all_providers"][0]["report_ratio_by_range"]["24h"])
        self.assertIsNone(self.client.get_local_snapshot(ALPHA)["all_providers"][0]["report_ratio_by_range"]["1h"])

    def test_selected_summary_controls_every_metric_and_range(self):
        result = self.fetch()
        self.assertTrue(result["success"])
        provider = result["all_providers"][0]
        self.assertEqual(provider["effective_multiplier_multi_str"], "0.10/0.11/0.12/0.13")
        self.assertEqual(provider["cache_hit_multi_str"], "90%/89%/88%/87%")
        self.assertEqual(provider["success_rate_multi_str"], "95%/94%/93%/92%")
        self.assertEqual(provider["ttft_ms"], 100)
        self.assertEqual(provider["tps_str"], "10.0 t/s")
        self.assertEqual(provider["tps_multi_str"], "10/11/12/13")
        self.assertEqual(provider["tps_by_range"], dict(zip(RANGES, (10, 11, 12, 13))))
        self.assertEqual(provider["effective_input_price"], 0.30)
        self.assertEqual(provider["reference_cache_val"], 80)
        self.assertEqual(provider["detection_model"], "independent-detection-model")
        self.assertEqual(provider["candy_status"], "correct")
        self.assertEqual(result["monitored_providers"], [provider])
        self.assertEqual(self.client.session.get.call_count, 4)
        for response in self.responses:
            response.close.assert_called_once()

    def test_group_probe_is_independent_of_model_success_and_keeps_aggregate_fallback(self):
        item = self.items["6h"][0]
        item["probe_success_rate_6h"] = "0.5%"
        model_row = self.fetch()["all_providers"][0]
        self.assertEqual(model_row["success_rate_by_range"]["6h"], 94)
        self.assertEqual(model_row["group_probe_success_rate_6h"], 0.5)
        self.assertFalse(model_row["success_rate_6h_uses_group_probe"])

        del item["summary_models"][ALPHA]
        missing = self.fetch(force=True)["all_providers"][0]
        self.assertIsNone(missing["success_rate_by_range"]["6h"])
        self.assertEqual(missing["group_probe_success_rate_6h"], 0.5)

        del item["success_rates"]["6h"]
        item["probe_success_rate_6h"] = 0
        aggregate = self.fetch(None)["all_providers"][0]
        self.assertEqual(aggregate["success_rate_by_range"]["6h"], 0)
        self.assertEqual(aggregate["group_probe_success_rate_6h"], 0)
        self.assertTrue(aggregate["success_rate_6h_uses_group_probe"])

    def test_input_price_uses_longest_model_window_and_valid_zero(self):
        self.items["7d"][0]["summary_models"][ALPHA]["effective_input_price_per_million"] = 0
        provider = self.fetch()["all_providers"][0]
        self.assertEqual(select_input_price(provider), (0, "7d", "site"))
        self.assertEqual(provider["effective_input_price"], 0.30)
        del self.items["7d"][0]["summary_models"][ALPHA]
        self.items["24h"][0]["summary_models"][ALPHA]["effective_input_price_per_million"] = "bad"
        provider = self.fetch(force=True)["all_providers"][0]
        self.assertEqual(select_input_price(provider), (1.3, "6h", "site"))
        self.assertEqual(select_input_price(self.fetch(None)["all_providers"][0]), (9.0, "1h", "site"))

    def test_sol_worksheet_uses_same_window_multiplier_and_cache_only(self):
        model = "openai/gpt-6.2-sol"
        for range_key in RANGES:
            item = self.items[range_key][0]
            summary = deepcopy(item["summary_models"][ALPHA])
            summary["effective_input_price_per_million"] = None
            item["summary_models"][model] = summary
        self.items["7d"][0]["summary_models"][model]["range_cache"]["stale"] = True
        self.items["24h"][0].pop("rate_multiplier")
        self.items["6h"][0]["rate_multiplier"] = 0.20
        row = self.fetch(model)["all_providers"][0]
        price, window, basis = select_input_price(row)
        self.assertAlmostEqual(price, 0.0701013106)
        self.assertEqual((window, basis), ("6h", "worksheet"))
        self.assertIsNone(select_input_price({**row, "reference_model": ALPHA}))
        self.items["1h"][0]["summary_models"][model]["effective_input_price_per_million"] = 0
        row = self.fetch(model, force=True)["all_providers"][0]
        self.assertEqual(select_input_price(row), (0, "1h", "site"))

    def test_average_duration_uses_selected_model_and_four_independent_ranges(self):
        for range_key, value in zip(RANGES, (8600, 11000, 9000, 10000)):
            self.items[range_key][0]["summary_models"][ALPHA]["user_latency_ms"] = value
        provider = self.fetch()["all_providers"][0]
        self.assertEqual(provider["average_duration_multi_str"], "8.6/11/9.0/10")
        self.assertEqual(provider["average_duration_ms_by_range"], dict(zip(RANGES, (8600, 11000, 9000, 10000))))
        beta = self.fetch(BETA)["all_providers"][0]
        self.assertEqual(beta["average_duration_multi_str"], "1.1/1.1/1.1/1.1")

    def test_average_duration_aggregate_uses_website_all_sample_field(self):
        for range_key, value in zip(RANGES, (8600, 11000, 9000, 10000)):
            self.items[range_key][0].update(runtime_trimmed_avg_ttft_ms=value,
                runtime_trimmed_avg_has_data=True, runtime_trimmed_avg_sample_count=20)
        provider = self.fetch(None)["all_providers"][0]
        self.assertEqual(provider["average_duration_multi_str"], "8.6/11/9.0/10")
        self.assertEqual(provider["ttft_ms"], 9000)

    def test_average_duration_missing_invalid_or_unsampled_window_stays_unknown(self):
        for invalid in (None, "NaN", float("inf"), -1, 0, True):
            with self.subTest(value=invalid):
                self.items["6h"][0]["summary_models"][ALPHA]["user_latency_ms"] = invalid
                self.items["7d"][0]["summary_models"][ALPHA]["sample_count"] = 0
                provider = self.fetch(force=True)["all_providers"][0]
                self.assertEqual(provider["average_duration_multi_str"], "0.10/--/0.10/--")

    def test_duration_formatting_rounds_to_two_significant_digits_without_exponents(self):
        from core.aihub_client import format_duration_seconds
        for value, expected in ((8600, "8.6"), (11000, "11"), (9000, "9.0"), (10000, "10"),
                                (9990, "10"), (99, "0.099"), (123456, "120"), (None, "--")):
            self.assertEqual(format_duration_seconds(value), expected)

    def test_provenance_and_model_choices_are_explicit(self):
        result = self.fetch()
        self.assertEqual(result["reference_model"], ALPHA)
        self.assertEqual(result["all_providers"][0]["reference_model"], ALPHA)
        self.assertEqual(result["available_reference_models"], [ALPHA, BETA])
        self.assertEqual(result["provenance"], {
            "reference_model": ALPHA,
            "selection": "summary_models",
            "providers_url": self.client.PROVIDERS_URL,
            "usage_stats_url": None,
            "ranges": list(RANGES),
        })

    def test_tps_ranges_follow_selected_model_and_round_only_display_values(self):
        measurements = (53.4, 52.2, 54.4, 55.2)
        for range_key, value in zip(RANGES, measurements):
            self.items[range_key][0]["summary_models"][ALPHA]["tps"] = value
        provider = self.fetch()["all_providers"][0]
        self.assertEqual(provider["tps_multi_str"], "53/52/54/55")
        self.assertEqual(provider["tps_by_range"], dict(zip(RANGES, measurements)))
        self.assertEqual(provider["tps_str"], "53.4 t/s")
        beta = self.fetch(BETA)["all_providers"][0]
        self.assertEqual(beta["tps_multi_str"], "110/111/112/113")

    def test_aggregate_tps_uses_each_ranges_own_summary_or_output(self):
        for range_key, value in zip(RANGES, (53, 52, 54, 55)):
            self.items[range_key][0].update(summary_tps=value, output_tps=999)
        self.items["6h"][0].update(summary_tps=None, output_tps=52)
        self.items["24h"][0].update(summary_tps=0)
        self.items["7d"][0].update(summary_tps=None, output_tps=None)
        provider = self.fetch(None)["all_providers"][0]
        self.assertEqual(provider["tps_multi_str"], "53/52/0/--")
        self.assertEqual(provider["tps_by_range"], dict(zip(RANGES, (53, 52, 0, None))))

    def test_invalid_tps_stays_unknown_without_borrowing_other_metrics(self):
        for raw in (None, "", "NaN", float("inf"), -1, True, {}, [], "invalid"):
            with self.subTest(raw=raw):
                self.items["6h"][0]["summary_models"][ALPHA]["tps"] = raw
                self.items["7d"][0]["summary_models"][ALPHA]["tps"] = "55.2"
                provider = self.fetch(force=True)["all_providers"][0]
                self.assertEqual(provider["tps_multi_str"], "10/--/12/55")
                self.assertIsNone(provider["tps_by_range"]["6h"])

    def test_absent_one_hour_aggregate_tps_stays_unknown(self):
        self.items["1h"] = []
        provider = self.fetch(None)["all_providers"][0]
        self.assertEqual(provider["tps_multi_str"], "--/88/88/88")
        self.assertEqual(provider["tps_str"], "--")

    def test_legacy_positional_call_preserves_aggregate_metrics(self):
        result = self.client.fetch_data(True, 3)
        provider = result["all_providers"][0]
        self.assertIsNone(result["reference_model"])
        self.assertEqual(provider["ttft_ms"], 9000)
        self.assertEqual(provider["cache_hit_val"], 99)
        self.assertEqual(provider["effective_multiplier"], 0.05)
        self.assertEqual(provider["tps_str"], "88.0 t/s")
        self.assertEqual(result["provenance"]["selection"], "aggregate")
        self.assertEqual(result["provenance"]["usage_stats_url"], self.client.USAGE_STATS_URL)
        self.assertEqual(self.client.session.get.call_count, 5)
        for call in self.client.session.get.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 3)

    def test_zero_aggregate_latency_and_tps_are_not_replaced_by_fallback_metrics(self):
        for items in self.items.values():
            items[0].update(avg_ttft_ms=0, summary_tps=0)
        provider = self.fetch(None)["all_providers"][0]
        self.assertEqual(provider["ttft_ms"], 0)
        self.assertEqual(provider["ttft_str"], "0.0s")
        self.assertEqual(provider["tps_str"], "0.0 t/s")

    def test_absent_aggregate_latency_and_tps_still_use_available_fallback_metrics(self):
        for items in self.items.values():
            items[0].update(avg_ttft_ms=None, summary_tps=None)
        provider = self.fetch(None)["all_providers"][0]
        self.assertEqual(provider["ttft_ms"], 8000)
        self.assertEqual(provider["tps_str"], "77.0 t/s")

    def test_reference_selection_does_not_read_iq_model_configuration(self):
        settings = {
            "aihub_automation": {"model": "iq-only-model"},
            "aihub_auto_mode": True,
        }
        self.client.config = Mock()
        self.client.config.get.side_effect = settings.get
        selected = self.fetch()
        aggregate = self.client.fetch_data()
        self.assertEqual(selected["reference_model"], ALPHA)
        self.assertIsNone(aggregate["reference_model"])
        self.assertNotIn("aihub_automation", [call.args[0] for call in self.client.config.get.call_args_list])

    def test_model_support_uses_summary_membership(self):
        for items in self.items.values():
            unsupported = deepcopy(items[0])
            unsupported.update(code="S002-Pro", group_id=2, summary_models={})
            unsupported["group_models"] = [{"model": ALPHA}]
            items.append(unsupported)
        result = self.fetch()
        self.assertEqual([row["code"] for row in result["all_providers"]], ["S001-Pro"])
        unsupported = self.fetch("advertised-only")
        self.assertTrue(unsupported["success"])
        self.assertEqual(unsupported["all_providers"], [])
        self.assertEqual(unsupported["monitored_providers"], [])

    def test_model_choices_cover_all_ranges_and_exclude_banned_suppliers(self):
        self.items["7d"][0]["summary_models"]["seven-day-only"] = {}
        for items in self.items.values():
            banned = deepcopy(items[0])
            banned.update(code="S002-Pro", group_id=2, visible_in_hall=False,
                          summary_models={"banned-only": {}})
            items.append(banned)
        result = self.fetch()
        self.assertEqual(result["available_reference_models"], [ALPHA, BETA, "seven-day-only"])

    def test_authoritative_empty_range_clears_metrics_without_using_cached_values(self):
        self.fetch()
        self.items["1h"] = []
        result = self.fetch(force=True)
        self.assertTrue(result["success"])
        self.assertEqual(result["all_providers"][0]["cache_hit_multi_str"], "-/89%/88%/87%")
        self.assertEqual(result["all_providers"][0]["tps_multi_str"], "--/11/12/13")
        self.assertEqual(result["provenance"]["ranges"], list(RANGES))

    def test_legacy_populated_compatibility_snapshot_is_still_accepted(self):
        self.client.cached_data = {"success": True, "all_providers": []}
        self.client.last_fetch_time = 100
        with patch("core.aihub_client.time.time", return_value=110):
            self.assertIs(self.fetch(None), self.client.cached_data)
        self.client.session.get.assert_not_called()

    def test_explicit_model_never_reuses_legacy_unscoped_snapshot(self):
        legacy = {"success": True, "all_providers": [{"code": "legacy"}]}
        self.client.cached_data = legacy
        self.client.last_fetch_time = 100
        with patch("core.aihub_client.time.time", return_value=110):
            selected = self.fetch()
        self.assertEqual(selected["reference_model"], ALPHA)
        self.assertEqual(self.client.session.get.call_count, 4)
        self.assertEqual(legacy["all_providers"], [{"code": "legacy"}])

    def test_missing_selected_values_do_not_fall_back_to_aggregate_or_probes(self):
        for items in self.items.values():
            items[0]["summary_models"][ALPHA] = {}
        result = self.fetch()
        provider = result["all_providers"][0]
        self.assertFalse(provider["has_cache_rate"])
        self.assertFalse(provider["has_success_rate"])
        self.assertIsNone(provider["effective_multiplier"])
        self.assertIsNone(provider["effective_input_price"])
        self.assertIsNone(provider["reference_cache_val"])
        self.assertEqual(provider["ttft_str"], "--")
        self.assertEqual(provider["tps_str"], "--")
        self.assertEqual(provider["tps_multi_str"], "--/--/--/--")
        self.assertEqual(result["monitored_providers"], [])

    def test_null_selected_summary_keeps_supplier_with_missing_metrics(self):
        for items in self.items.values():
            items[0]["summary_models"][ALPHA] = None
        provider = self.fetch()["all_providers"][0]
        self.assertFalse(provider["has_cache_rate"])
        self.assertIsNone(provider["success_rate"])

    def test_unready_or_stale_cache_is_unavailable(self):
        for cache_state in ({"ready": False}, {"stale": True}):
            with self.subTest(cache_state=cache_state):
                for items in self.items.values():
                    cache = items[0]["summary_models"][ALPHA]["range_cache"]
                    cache.update(ready=True, stale=False)
                    cache.update(cache_state)
                provider = self.fetch(force=True)["all_providers"][0]
                self.assertFalse(provider["has_cache_rate"])
                self.assertEqual(provider["cache_hit_multi_str"], "-/-/-/-")

    def test_zero_measurements_are_preserved(self):
        for items in self.items.values():
            summary = items[0]["summary_models"][ALPHA]
            summary.update(user_latency_ms=0, success_rate=0, tps=0,
                           effective_multiplier=0, effective_input_price_per_million=0)
            summary["range_cache"].update(cache_hit_rate=0, reference_cache_hit_rate=0)
        provider = self.fetch()["all_providers"][0]
        self.assertEqual(provider["ttft_ms"], 0)
        self.assertEqual(provider["ttft_str"], "0.0s")
        self.assertEqual(provider["tps_str"], "0.0 t/s")
        self.assertEqual(provider["tps_multi_str"], "0/0/0/0")
        self.assertEqual(provider["effective_input_price"], 0)
        self.assertEqual(provider["effective_multiplier"], 0)
        self.assertEqual(provider["success_rate"], 0)
        self.assertTrue(provider["has_cache_rate"])
        self.assertEqual(provider["cache_hit_val"], 0)

    def test_missing_one_hour_model_does_not_borrow_other_range_latency(self):
        del self.items["1h"][0]["summary_models"][ALPHA]
        provider = self.fetch()["all_providers"][0]
        self.assertEqual(provider["ttft_str"], "--")
        self.assertEqual(provider["tps_str"], "--")
        self.assertEqual(provider["tps_multi_str"], "--/11/12/13")
        self.assertEqual(provider["success_rate"], 94)
        self.assertEqual(provider["cache_hit_multi_str"], "-/89%/88%/87%")

    def test_switching_model_reuses_only_its_own_snapshot(self):
        alpha = self.fetch()
        beta = self.fetch(BETA)
        aggregate = self.fetch(None)
        self.assertIs(self.fetch("  " + ALPHA + "  "), alpha)
        self.assertIs(self.client.cached_data, alpha)
        self.assertIs(self.fetch(BETA), beta)
        self.assertIs(self.fetch("  "), aggregate)
        self.assertEqual(self.client.session.get.call_count, 13)
        self.assertEqual(alpha["all_providers"][0]["ttft_ms"], 100)
        self.assertEqual(beta["all_providers"][0]["ttft_ms"], 1100)

    def test_force_refresh_and_ttl_are_per_model(self):
        with patch("core.aihub_client.time.time", return_value=100):
            alpha = self.fetch()
        with patch("core.aihub_client.time.time", return_value=120):
            beta = self.fetch(BETA)
        with patch("core.aihub_client.time.time", return_value=131):
            refreshed = self.fetch()
            self.assertIsNot(refreshed, alpha)
            self.assertIs(self.fetch(BETA), beta)
            self.assertIsNot(self.fetch(BETA, force=True), beta)
        self.assertEqual(self.client.session.get.call_count, 16)

    def test_failure_fallback_never_returns_another_model(self):
        alpha = self.fetch()
        self.failed_ranges.update(RANGES)
        unknown = self.fetch(BETA, force=True)
        self.assertFalse(unknown["success"])
        self.assertFalse(unknown["stale"])
        self.assertEqual(unknown["reference_model"], BETA)
        self.assertEqual(unknown["all_providers"], [])
        self.assertFalse(self.client.cached_data["success"])
        failed_alpha = self.fetch(force=True)
        self.assertFalse(failed_alpha["success"])
        self.assertTrue(failed_alpha["stale"])
        self.assertEqual(failed_alpha["reference_model"], ALPHA)
        self.assertEqual(failed_alpha["all_providers"], alpha["all_providers"])
        self.assertFalse(self.fetch()["success"])
        self.assertFalse(self.client.cached_data["success"])
        self.failed_ranges.clear()
        self.assertTrue(self.fetch()["success"])

    def test_partial_failure_preserves_only_matching_cached_metrics(self):
        alpha = self.fetch()
        beta = self.fetch(BETA)
        self.failed_ranges.add("7d")
        failed_alpha = self.fetch(force=True)
        self.assertFalse(failed_alpha["success"])
        self.assertTrue(failed_alpha["stale"])
        self.assertEqual(failed_alpha["all_providers"], alpha["all_providers"])
        self.assertNotEqual(failed_alpha["all_providers"], beta["all_providers"])
        self.assertIs(self.fetch(BETA), beta)

    def install_model_cards(self, health="healthy", expiry=None, **changes):
        self.client._fetch_verification_media = Mock(return_value=({}, ""))
        card = {"model": ALPHA, "health": health, "probe_state": "enabled",
                "health_expires_at": datetime.fromtimestamp(
                    expiry or time.time() + 3600, timezone.utc).isoformat()}
        card.update(changes)
        for items in self.items.values():
            items[0].update(available=False, last_probed_at=None, detections_enabled=True,
                            probe_state="enabled", probe_expires_at="2026-01-01T00:00:00Z",
                            hall_metrics={"probe": {"model": ALPHA}}, model_cards=[deepcopy(card)])

    def test_live_hall_cards_override_expired_aggregate_probe(self):
        self.install_model_cards()
        result = self.fetch()
        self.assertEqual(result["filter_summary"]["online"], 1)
        self.assertEqual(result["filter_summary"]["matched"], 1)
        provider = result["monitored_providers"][0]
        self.assertTrue(provider["is_online"])
        self.assertEqual(provider["availability_source"], "model_cards")
        self.assertEqual(provider["availability_status"], "healthy")

    def test_newer_same_target_health_replaces_older_range_state_without_mixing_metrics(self):
        self.install_model_cards("failed", health_target="same-upstream", health_read_us=100)
        self.items["6h"][0]["model_cards"][0].update(health="healthy", health_read_us="200")
        result = self.fetch()
        provider = result["monitored_providers"][0]
        self.assertTrue(provider["is_online"])
        self.assertEqual(provider["effective_multiplier_multi_str"], "0.10/0.11/0.12/0.13")
        self.assertEqual(provider["tps_multi_str"], "10/11/12/13")
        self.items["7d"][0]["model_cards"][0].update(health="failed", health_read_us=300)
        self.assertFalse(self.fetch(force=True)["all_providers"][0]["is_online"])

    def test_health_merge_rejects_other_targets_and_disabled_or_image_cards(self):
        for change in ({"health_target": "different"}, {"probe_state": "disabled"}, {"image": True}):
            with self.subTest(change=change):
                self.install_model_cards("failed", health_target="same-upstream", health_read_us=100)
                self.items["6h"][0]["model_cards"][0].update(health="healthy", health_read_us=200, **change)
                self.assertFalse(self.fetch(force=True)["all_providers"][0]["is_online"])

    def test_failed_snapshot_stays_failed_while_retry_is_in_flight_and_across_model_switch(self):
        good = self.fetch()
        self.failed_ranges.update(RANGES)
        self.assertFalse(self.fetch(force=True)["success"])
        self.failed_ranges.clear()
        self.fetch(BETA)
        original = self.get

        def check_retry(url, **kwargs):
            self.assertEqual(self.client.cached_data["reference_model"], ALPHA)
            self.assertFalse(self.client.cached_data["success"])
            self.assertEqual(self.client.cached_data["monitored_providers"], good["monitored_providers"])
            return original(url, **kwargs)

        self.client.session.get.side_effect = check_retry
        self.assertTrue(self.fetch()["success"])

    def test_confirmed_failure_clears_display_after_unknown_and_transport_failure(self):
        self.install_model_cards()
        self.fetch()
        self.failed_ranges.update(RANGES)
        self.assertTrue(self.fetch(force=True)["monitored_providers"])
        self.failed_ranges.clear()
        self.install_model_cards(expiry=time.time() - 10)
        self.assertTrue(self.fetch()["monitored_providers"][0]["metrics_pending"])
        self.install_model_cards("failed")
        result = self.fetch(force=True)
        self.assertTrue(result["success"])
        self.assertEqual(result["monitored_providers"], [])

    def test_failure_model_cache_remains_bounded(self):
        self.client._model_data_cache_max = 2
        self.failed_ranges.update(RANGES)
        for model in (ALPHA, BETA, None):
            self.assertFalse(self.fetch(model, force=True)["success"])
        self.assertEqual(len(self.client._model_data_cache), 2)
        self.assertNotIn(ALPHA, self.client._model_data_cache)

    def test_failed_cards_override_successful_legacy_probe(self):
        self.install_model_cards("failed")
        for items in self.items.values():
            items[0]["available"] = True
        result = self.fetch()
        self.assertFalse(result["all_providers"][0]["is_online"])
        self.assertEqual(result["all_providers"][0]["availability_status"], "failed")
        self.assertEqual(result["monitored_providers"], [])
        self.assertEqual(result["unknown_availability_codes"], [])

    def test_expired_cards_stay_visible_as_pending_but_cannot_be_candidates(self):
        self.install_model_cards(expiry=time.time() - 10)
        result = self.fetch()
        provider = result["monitored_providers"][0]
        self.assertFalse(provider["is_online"])
        self.assertTrue(provider["metrics_pending"])
        self.assertEqual(result["unknown_availability_codes"], ["S001-Pro"])
        self.assertEqual(result["pending_metric_codes"], ["S001-Pro"])
        self.assertTrue(result["availability_warning"])

    def test_model_health_timeline_applies_elapsed_transitions(self):
        now = time.time()
        timeline = [{"at": datetime.fromtimestamp(at, timezone.utc).isoformat(), "health": health}
                    for at, health in ((now - 20, "failed"), (now + 100, "insufficient"))]
        self.install_model_cards(expiry=now - 20, health_timeline=timeline)
        self.assertEqual(self.fetch()["all_providers"][0]["availability_status"], "failed")

    def test_healthy_card_wins_over_failed_sibling_as_on_hall(self):
        self.install_model_cards("failed")
        for items in self.items.values():
            healthy = {**items[0]["model_cards"][0], "model": BETA, "health": "healthy"}
            items[0]["model_cards"].append(healthy)
        self.assertTrue(self.fetch()["all_providers"][0]["is_online"])

    def test_disabled_or_missing_health_never_reuses_legacy_available(self):
        for change in ({"probe_state": "disabled"}, {"health_expires_at": None}, {"health": "insufficient"}):
            with self.subTest(change=change):
                self.install_model_cards(**change)
                for items in self.items.values():
                    items[0]["available"] = True
                self.assertEqual(self.fetch(force=True)["all_providers"][0]["availability_status"], "unknown")
        self.install_model_cards()
        for items in self.items.values():
            items[0]["detections_enabled"] = False
        self.assertEqual(self.fetch(force=True)["all_providers"][0]["availability_status"], "unknown")

    def test_pending_health_respects_exclusion_and_actual_unlisting(self):
        self.install_model_cards(expiry=time.time() - 10)
        self.client.get_excluded_providers = lambda: ["S001-Pro"]
        self.assertEqual(self.fetch()["monitored_providers"], [])
        self.client.get_excluded_providers = lambda: []
        for items in self.items.values():
            items[0]["visible_in_hall"] = False
        self.assertEqual(self.fetch(force=True)["all_providers"], [])

    def test_legacy_probe_compatibility_and_unknown_values(self):
        for available, expected in ((True, "healthy"), (False, "failed"), (None, "unknown"), ("false", "unknown")):
            with self.subTest(available=available):
                for items in self.items.values():
                    items[0]["available"] = available
                self.assertEqual(self.fetch(force=True)["all_providers"][0]["availability_status"], expected)

    def test_stale_or_error_payload_does_not_replace_last_good_snapshot(self):
        good = self.fetch()
        original = self.get
        for extra in ({"stale": True}, {"metrics_unavailable": True}):
            def stale(url, **kwargs):
                response = original(url, **kwargs)
                payload = response.json()
                payload["data"].update(extra)
                response.json.return_value = payload
                return response
            self.client.session.get.side_effect = stale
            failed = self.fetch(force=True)
            self.assertFalse(failed["success"])
            self.assertEqual(failed["monitored_providers"], good["monitored_providers"])
            self.assertFalse(self.client.cached_data["success"])
        self.client.session.get.side_effect = original
        self.assertTrue(self.fetch()["success"])

    def test_partial_initial_fetch_reports_its_actual_range_coverage(self):
        self.fetch(BETA)
        self.failed_ranges.add("7d")
        result = self.fetch()
        self.assertTrue(result["success"])
        self.assertEqual(result["reference_model"], ALPHA)
        self.assertEqual(result["provenance"]["ranges"], ["1h", "6h", "24h"])
        self.assertTrue(result["warning"])
        self.assertEqual(result["missing_ranges"], ["7d"])
        self.assertEqual(result["all_providers"][0]["cache_hit_multi_str"], "90%/89%/88%/-")
        self.assertEqual(result["all_providers"][0]["tps_multi_str"], "10/11/12/--")

    def test_pending_rows_do_not_leak_across_models(self):
        self.fetch()
        for items in self.items.values():
            items[0]["summary_models"][BETA] = {}
        result = self.fetch(BETA)
        self.assertEqual(result["monitored_providers"], [])
        self.assertEqual(result["filter_summary"]["missing_metrics"], 1)
        self.assertEqual(result["filter_summary"]["matched"], 0)
        self.assertNotIn("metrics_pending", result["all_providers"][0])
        for items in self.items.values():
            items[0]["summary_models"][ALPHA] = {}
        result = self.fetch(force=True)
        self.assertTrue(result["monitored_providers"][0]["metrics_pending"])
        self.assertEqual(result["pending_metric_codes"], ["S001-Pro"])

    def test_ready_rows_and_pending_rows_have_separate_scan_eligibility(self):
        for items in self.items.values():
            second = deepcopy(items[0])
            second.update(code="S002-Pro", group_id=2)
            items.append(second)
        self.fetch()
        for items in self.items.values():
            items[1]["summary_models"][ALPHA] = {}
        result = self.fetch(force=True)
        self.assertEqual(result["missing_ranges"], [])
        self.assertEqual(result["pending_metric_codes"], ["S002-Pro"])
        self.assertEqual(result["filter_summary"], {"total": 2, "online": 2, "matched": 1, "missing_metrics": 1})
        self.assertFalse(result["monitored_providers"][0].get("metrics_pending"))
        self.assertTrue(result["monitored_providers"][1]["metrics_pending"])

    def test_concurrent_model_fetches_keep_snapshots_separate(self):
        models = [ALPHA, BETA] * 4
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(self.fetch, models))
        for model, result in zip(models, results):
            self.assertEqual(result["reference_model"], model)
            expected_latency = 100 if model == ALPHA else 1100
            self.assertEqual(result["all_providers"][0]["ttft_ms"], expected_latency)
        self.assertEqual(self.client.session.get.call_count, 8)

    def test_model_cache_is_bounded(self):
        self.client._model_data_cache_max = 2
        self.fetch()
        self.fetch(BETA)
        self.fetch(None)
        self.assertNotIn(ALPHA, self.client._model_data_cache)
        self.fetch()
        self.assertEqual(len(self.client._model_data_cache), 2)
        self.assertEqual(self.client.session.get.call_count, 17)

    def test_reference_metrics_do_not_overwrite_unscoped_detection_history(self):
        self.fetch(None)
        before = self.client._history_load("S001-Pro")
        self.fetch()
        after = self.client._history_load("S001-Pro")
        self.assertEqual(after, before)
        self.assertEqual(after[0]["eff"], 0.05)
        self.assertEqual(after[0]["det_m"], "independent-detection-model")

    def test_selected_model_still_records_detection_evidence(self):
        self.fetch()
        history = self.client._history_load("S001-Pro")
        self.assertEqual(history[0]["det"], "passed")
        self.assertEqual(history[0]["candy"], "correct")
        self.assertNotIn("eff", history[0])
        self.assertNotIn("cache", history[0])
        self.assertNotIn("sr", history[0])


class SitePopularitySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.history_init = patch.object(AIHubClient, "_init_history_db", return_value=False)
        self.history_init.start()
        self.addCleanup(self.history_init.stop)

        self.fixture = ReferenceModelTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client = self.fixture.client
        self.client._history_upsert = Mock()
        self.client._record_query_observations = Mock()
        self.client._save_metrics_history = Mock()

    def test_popularity_and_stars_survive_provider_projection_and_disk_snapshot(self):
        for window in RANGES:
            self.fixture.items[window][0].update(popularity=None, stars=None)
        self.fixture.items["1h"][0].update(popularity=101, stars=True)
        self.fixture.items["6h"][0].update(popularity="82.5", stars=4.25)
        self.fixture.items["24h"][0].update(popularity=0, stars=5)

        result = self.client.fetch_data(force=True, model=ALPHA)
        row = result["all_providers"][0]
        self.assertEqual(row["popularity"], 82.5)
        self.assertEqual(row["stars"], 4.25)

        reloaded = AIHubClient(cache_dir=self.client.cache_dir)
        self.addCleanup(reloaded.session.close)
        reloaded.session.request = Mock(side_effect=AssertionError("network prohibited"))
        cached = reloaded.get_local_snapshot(ALPHA)
        cached_row = cached["all_providers"][0]
        self.assertEqual(cached_row["popularity"], 82.5)
        self.assertEqual(cached_row["stars"], 4.25)
        reloaded.session.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
