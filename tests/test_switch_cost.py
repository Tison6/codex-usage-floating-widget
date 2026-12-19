"""Validate observational cost arithmetic and attribution without account mutations."""

import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.aihub_automation import AutomationStore
from core.aihub_switch_cost import analyze_cost, attributed_bills, break_even, load_observation


NOW = 1796200000


def bill(identifier, cached=0, written=0, inclusive=True):
    uncached = 1000 - cached - written
    result = dict(id=identifier, api_key_id=20, group_id=3, model="gpt-6.2-sol",
                  created_at=datetime.fromtimestamp(NOW - 60, timezone.utc).isoformat(),
                  billing_mode="token", long_context_billing_applied=False,
                  input_tokens=1000 if inclusive else uncached, output_tokens=10,
                  cache_read_tokens=cached, cache_creation_tokens=written,
                  input_cost=uncached * 2e-6, output_cost=10 * 10e-6,
                  cache_read_cost=cached * 0.1e-6, cache_creation_cost=written * 2.5e-6,
                  rate_multiplier=0.1)
    result["total_cost"] = sum(result[field] for field in (
        "input_cost", "output_cost", "cache_read_cost", "cache_creation_cost"))
    result["actual_cost"] = result["total_cost"] * 0.1
    return result


class CostObservationTests(unittest.TestCase):
    def setUp(self):
        self.rows = [bill(1), bill(2, cached=900), bill(3, written=1000)]
        self.candidate = dict(code="S002-Pro", group_id=2, rate_multiplier=0.05,
                              reference_model="gpt-6.2-sol", has_cache_rate=True, cache_hit_val=90)

    def analyze(self, rows=None):
        return analyze_cost(self.rows if rows is None else rows, 20, 3, "gpt-6.2-sol", self.candidate, NOW)

    def test_inclusive_and_exclusive_tokens_yield_same_comparison(self):
        inclusive = self.analyze()
        exclusive = self.analyze([bill(1), bill(2, cached=900, inclusive=False),
                                  bill(3, written=1000, inclusive=False)])
        self.assertEqual(inclusive, exclusive)
        self.assertEqual(inclusive["missing"], [])
        self.assertEqual(inclusive["average_input_tokens"], 1000)
        self.assertAlmostEqual(inclusive["new_steady_cost"], 0.0000195)
        self.assertAlmostEqual(inclusive["scenarios"][0]["cold_cost"], 0.000105)
        self.assertAlmostEqual(inclusive["scenarios"][1]["cold_cost"], 0.00013)

    def test_missing_main_bills_never_uses_another_key_or_model(self):
        for field, value in (("api_key_id", 10), ("group_id", 2), ("model", "other")):
            with self.subTest(field=field):
                rows = [{**row, field: value} for row in self.rows]
                report = self.analyze(rows)
                self.assertEqual(report["sample_count"], 0)
                self.assertNotIn("new_steady_cost", report)
                self.assertTrue(report["missing"])

    def test_recent_window_requires_an_explicit_timezone(self):
        for timestamp in ("2026-01-01T00:00:00+00:00", "2026-12-02T00:00:00", "bad",
                          datetime.fromtimestamp(NOW + 1, timezone.utc).isoformat()):
            self.assertEqual(self.analyze([{**self.rows[0], "created_at": timestamp}])["sample_count"], 0)

    def test_duplicate_bills_count_once_conflicts_stay_excluded(self):
        self.assertEqual(self.analyze(self.rows * 2)["sample_count"], 3)
        conflict = {**self.rows[0], "input_tokens": 2000}
        report = self.analyze([self.rows[0], conflict, self.rows[0]])
        self.assertEqual(report["sample_count"], 0)

    def test_invalid_or_unverifiable_billing_is_excluded(self):
        variants = (("total_cost", 123), ("actual_cost", 123), ("cache_read_cost", float("nan")),
                    ("input_tokens", 1000.5), ("output_cost", -1), ("input_cost", None),
                    ("billing_mode", "image"), ("image_count", 1), ("image_input_cost", 0.2),
                    ("long_context_billing_applied", True), ("long_context_billing_applied", None))
        for field, value in variants:
            with self.subTest(field=field):
                report = self.analyze([{**self.rows[0], field: value}])
                self.assertEqual(report["sample_count"], 0)
                self.assertEqual(report["excluded_count"], 1)

    def test_aggregate_or_wrong_model_cache_rate_cannot_be_substituted(self):
        for model in ("", "gpt-6.1-sol"):
            self.candidate["reference_model"] = model
            self.assertNotIn("new_steady_cost", self.analyze())

    def test_missing_cache_price_stays_unknown(self):
        report = self.analyze([self.rows[0]])
        self.assertNotIn("new_steady_cost", report)
        self.assertIn("同模型账单的稳定缓存读取单价", report["missing"])

    def test_uncached_target_needs_no_cache_price(self):
        self.candidate["cache_hit_val"] = 0
        report = self.analyze([self.rows[0]])
        self.assertAlmostEqual(report["new_steady_cost"], 0.000105)
        self.assertEqual(len(report["scenarios"]), 1)
        self.assertTrue(report["missing"])

    def test_unverifiable_token_semantics_cannot_produce_a_cost(self):
        self.rows[1]["input_tokens"] = 800
        report = self.analyze()
        self.assertNotIn("new_steady_cost", report)
        self.assertIn("输入 token 是否包含缓存的可核对账单口径", report["missing"])

    def test_mixed_multipliers_require_separate_samples(self):
        self.rows[1].update(rate_multiplier=0.2, actual_cost=self.rows[1]["total_cost"] * 0.2)
        self.assertNotIn("new_steady_cost", self.analyze())

    def test_break_even_is_total_post_switch_rounds(self):
        self.assertEqual(break_even(10, 2, 4), 4)
        self.assertEqual(break_even(10.01, 2, 4), 5)
        self.assertEqual(break_even(1, 2, 4), 1)
        self.assertIsNone(break_even(10, 4, 4))
        self.assertIsNone(break_even(10, 5, 4))

    def test_saved_observation_has_no_raw_key_or_request_content(self):
        self.rows[0].update(key="placeholder", prompt="placeholder", api_key="placeholder")
        report = self.analyze()
        self.assertNotIn("placeholder", json.dumps(report))
        with tempfile.TemporaryDirectory() as directory:
            store = AutomationStore(Path(directory) / "history.sqlite3")
            store.record_cost_observation("scope", report)
            with store.connect() as connection:
                payload = connection.execute("SELECT payload FROM cost_observations").fetchone()[0]
            self.assertEqual(json.loads(payload), report)

    def test_live_loader_reads_binding_twice_and_saves_no_secrets(self):
        config = {"aihub_email": "local@example.test", "aihub_automation": {
            "main_key_id": "20", "key_id": "10", "model": "gpt-6.2-sol"}}
        rows = copy.deepcopy(self.rows)
        class FakeAPI:
            def __init__(self, *args):
                self.reads = 0
            def keys(self):
                self.reads += 1
                return [{"id": 20, "group_id": 3, "key": "never-save"}]
            def request(self, method, path, **kwargs):
                self.assert_request = (method, path, kwargs)
                return {"items": rows}
            def close(self):
                pass
        with tempfile.TemporaryDirectory() as directory:
            store = AutomationStore(Path(directory) / "history.sqlite3")
            with patch("core.aihub_automation.AccountAPI", FakeAPI), patch(
                    "core.credential_store.read_password", return_value="never-save"), patch(
                    "core.aihub_switch_cost.time.time", return_value=NOW):
                report = load_observation(config, {}, self.candidate, store)
            self.assertEqual(report["sample_count"], 3)
            self.assertNotIn("never-save", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
