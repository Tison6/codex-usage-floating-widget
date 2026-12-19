"""Offline tests for strict attribution of read-only AIHub probe costs."""

import json
from collections import OrderedDict
from datetime import datetime, timezone
import ast
from pathlib import Path
import unittest
from unittest.mock import patch

from core.aihub_probe_cost import _assign, _phases, build_report, cached_report


NOW = 1_800_000_000


def run_payload(main_id="101", test_id="202"):
    return json.dumps({"roles": {
        "main": {"key_id": main_id, "before_group_id": 7, "after_group_id": 7},
        "test": {"key_id": test_id, "before_group_id": 8, "after_group_id": 8}}})


def bill(key_id, group_id, model, created_at, cost=0.01):
    return {"id": f"bill-{key_id}-{group_id}-{model}", "api_key_id": key_id,
            "group_id": group_id, "model": model, "created_at": created_at,
            "actual_cost": cost}


class ProbeCostAttributionTests(unittest.TestCase):
    def test_pure_fingerprint_on_temporarily_bound_test_key_and_cost_dialog(self):
        import tempfile
        from PyQt5.QtWidgets import QApplication
        from core.aihub_automation import AutomationStore, options, scope_for
        from ui.aihub_probe_cost import ProbeCostDialog

        config = {"aihub_automation": {"main_key_id": "101", "key_id": "202",
                                        "model": "finger-model", "test_reserve_usd": 0.01},
                  "aihub_email": "fixture@example.invalid"}
        settings = options(config)
        scope = scope_for(settings, config["aihub_email"])
        with tempfile.TemporaryDirectory() as directory:
            store = AutomationStore(Path(directory) / "cost.db")
            run = store.start_run(scope, {"id": 101, "group_id": 7}, {"id": 303, "group_id": 8}, NOW - 61)
            identifier = store.reserve(scope, 9, settings, "", {"fingerprint_only": True},
                                       NOW - 60, request_count=4, run_id=run)
            answer = {"_fingerprint": {"requested_model": "finger-model",
                                       "billings": ["received", "received", "rejected"],
                                       "extra_billings": ["received"]},
                      "_review": {"source_key_id": 303, "source_group_id": 9, "billing": "rejected"}}
            store.finish(identifier, "fingerprint", json.dumps(answer), "", NOW - 1)
            with patch("core.credential_store.read_password", return_value="fixture"), \
                    patch("core.aihub_automation.AccountAPI") as client:
                api = client.return_value
                api.keys.return_value = [{"id": i} for i in (101, 202, 303)]
                api.request.return_value = {"items": [], "pages": 1}
                report = build_report(config, store, now=NOW)
                self.assertEqual([call.kwargs["params"]["api_key_id"]
                                  for call in api.request.call_args_list], [101, 202, 303])
        self.assertEqual(report["estimated_samples"]["24 小时"]["指纹"], 2)
        self.assertEqual(report["estimated_samples"]["今日"]["评分"], 0)
        self.assertAlmostEqual(report["estimated"]["7 天"]["重试"], 0.01)
        app = QApplication.instance() or QApplication([])
        with patch.object(ProbeCostDialog, "refresh"):
            dialog = ProbeCostDialog(None, config, None)
            dialog._loaded(report, "")
            self.assertEqual(dialog.table.item(0, 4).text(), "$0.020000")
            dialog.close()
            app.processEvents()

    def test_reused_fingerprint_correction_retry_and_resumed_review(self):
        answer = {"_fingerprint": {"reused": True, "billings": ["received"] * 3},
                  "世界地图": {"billing": "unknown", "extra_billings": ["received"],
                               "correction_billing": "received"},
                  "_review": {"billing": "unknown", "extra_billings": ["received"],
                              "model": "review-model", "source_key_id": 101, "source_group_id": 7,
                              "review_key_id": 202, "review_group_id": 8}}
        record = {"id": 1, "run_id": 5, "group_id": 7, "model": "map-model",
                  "started": NOW - 60, "finished": NOW - 1, "accounted": 0.05,
                  "answer": json.dumps(answer)}
        created = datetime.fromtimestamp(NOW - 30, timezone.utc).isoformat()
        rows = [bill(202, 8, "review-model", created)]
        windows, estimate, _ = _assign(rows, [record], {5: run_payload()}, [], NOW - 86400, NOW)
        self.assertEqual(estimate["7 天"]["指纹"], 0)
        self.assertAlmostEqual(estimate["7 天"]["重试"], 0.03)
        self.assertEqual(windows["7 天"]["未归属"]["count"], 1)

    def test_fingerprint_and_scoring_models_are_separated(self):
        record = {"id": 1, "run_id": 5, "group_id": 7, "model": "draw-model",
                  "started": NOW - 60, "finished": NOW - 10, "status": "passed",
                  "reserved": 0.2, "accounted": 0.1,
                  "answer": json.dumps({"_fingerprint": {"requested_model": "finger-model",
                                                               "billings": ["received"]},
                                        "世界地图": {"billing": "received"},
                                        "人体骨架": {"billing": "received"},
                                        "_review": {"model": "review-model", "billing": "received"}}),
                  "expected": "{}"}
        phases = list(_phases(record))
        self.assertEqual({phase[0] for phase in phases}, {"指纹", "地图", "骨架", "评分"})
        self.assertEqual(next(phase[1] for phase in phases if phase[0] == "指纹"), "finger-model")
        self.assertEqual(next(phase[1] for phase in phases if phase[0] == "评分"), "review-model")

    def test_shared_key_business_and_ambiguous_parallel_drawings_stay_unattributed(self):
        created = datetime.fromtimestamp(NOW - 30, timezone.utc).isoformat()
        record = {"id": 1, "run_id": 5, "group_id": 7, "model": "same-model",
                  "started": NOW - 60, "finished": NOW - 1, "status": "passed",
                  "reserved": 0.1, "accounted": 0.05,
                  "answer": json.dumps({"世界地图": {"billing": "received"},
                                        "人体骨架": {"billing": "received"}}), "expected": "{}"}
        rows = [bill(101, 7, "same-model", created),
                bill(101, 7, "ordinary-model", created), bill(999, 7, "same-model", created)]
        windows, estimated, estimated_samples = _assign(
            rows, [record], {5: run_payload()}, [], NOW - 86400, NOW)
        self.assertEqual(windows["24 小时"]["未归属"]["count"], 1)
        self.assertEqual(windows["24 小时"]["地图"]["count"], 0)
        self.assertEqual(estimated["24 小时"]["未归属"], 0)
        self.assertEqual(estimated_samples["24 小时"]["未归属"], 0)

    def test_main_key_bills_are_not_claimed_as_probe_cost_without_request_ids(self):
        created = datetime.fromtimestamp(NOW - 30, timezone.utc).isoformat()
        record = {"id": 1, "run_id": 5, "group_id": 7, "model": "map-model",
                  "started": NOW - 60, "finished": NOW - 1, "status": "passed",
                  "reserved": 0.1, "accounted": 0.05,
                  "answer": json.dumps({"世界地图": {"billing": "received"}}),
                  "expected": json.dumps({"single_task": "世界地图"})}
        windows, _, _ = _assign([bill(101, 7, "map-model", created)], [record],
                                {5: run_payload()}, [], NOW - 86400, NOW)
        self.assertEqual(windows["24 小时"]["地图"]["count"], 0)
        self.assertEqual(windows["24 小时"]["未归属"]["count"], 1)

    def test_single_task_history_can_be_attributed_to_its_task(self):
        record = {"id": 1, "run_id": 5, "group_id": 8, "model": "map-model",
                  "started": NOW - 60, "finished": NOW - 1, "status": "passed",
                  "reserved": 0.1, "accounted": 0.05,
                  "answer": json.dumps({"世界地图": {"billing": "received"}}),
                  "expected": json.dumps({"single_task": "世界地图"})}
        created = datetime.fromtimestamp(NOW - 30, timezone.utc).isoformat()
        windows, _, _ = _assign([bill(303, 8, "map-model", created)], [record],
                                {5: run_payload("404", "303")}, [], NOW - 86400, NOW)
        self.assertEqual(windows["24 小时"]["地图"]["count"], 1)
        self.assertEqual(windows["24 小时"]["未归属"]["count"], 0)

    def test_usage_reads_are_date_filtered_and_stop_at_page_bound(self):
        from core.aihub_probe_cost import _fetch_bills

        class FakeAPI:
            def __init__(self):
                self.calls = []

            def request(self, method, path, params):
                self.calls.append((method, path, params))
                return {"items": [], "pages": 2}

        api = FakeAPI()
        with patch("core.aihub_probe_cost._MAX_PAGES", 2):
            self.assertEqual(_fetch_bills(api, [101], NOW, NOW - 86400, lambda: False), [])
        self.assertEqual(len(api.calls), 2)
        self.assertTrue(all(call[2]["start_date"] and call[2]["end_date"] for call in api.calls))
        self.assertTrue(all(call[2]["api_key_id"] == 101 for call in api.calls))

    def test_interface_entry_accepts_parent_config_dict_and_store(self):
        path = Path(__file__).parents[1] / "ui" / "aihub_probe_cost.py"
        module = ast.parse(path.read_text(encoding="utf-8"))
        entry = next(node for node in module.body
                     if isinstance(node, ast.FunctionDef) and node.name == "show_probe_cost")
        self.assertEqual([argument.arg for argument in entry.args.args], ["parent", "config", "store"])

    def test_cache_is_bounded_by_identity_and_returns_cached_snapshot(self):
        from core import aihub_probe_cost

        config = {"aihub_automation": {"base_url": "https://aihub.dog", "main_key_id": "101",
                                       "key_id": "202"}, "aihub_email": "fixture@example.invalid"}
        store = object()
        report = {"as_of": NOW}
        with patch.object(aihub_probe_cost, "_CACHE", OrderedDict()), \
                patch.object(aihub_probe_cost, "build_report", return_value=report) as build:
            self.assertIs(cached_report(config, store), report)
            self.assertIs(cached_report(config, store), report)
            build.assert_called_once()


if __name__ == "__main__":
    unittest.main()
