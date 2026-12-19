"""Square partial results and unknown metrics render through normal UI entries."""

import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

import requests

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QLabel

from core.square_client import SquareAPIClient
from core.config_manager import ConfigManager
from ui.relay_view import RelayStationView, SuccessRateBarWidget
from ui.square_filter_dialog import SquareFilterDialog


class SquareDataViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        network = patch("requests.sessions.Session.request",
                        side_effect=AssertionError("Unexpected network request"))
        network.start()
        self.addCleanup(network.stop)
        self.view = RelayStationView()
        self.addCleanup(self.view.deleteLater)
        self.row = {
            "group_name": "followed", "short_name": "followed", "color": "#10B981",
            "focus_model": "example-model", "ratio_str": "0.10x", "output_price": "$1.2",
            "success_rate": None, "has_success_rate": False, "series": [],
            "tps": "12.5 t/s", "ttft": "200ms", "latency": "3.00s",
            "perf_available": True, "perf_model": "example-model", "perf_hours": 24,
            "perf_source": SquareAPIClient.PERF_URL, "perf_fetched_at": 1000,
            "perf_cached": False, "perf_stale": False,
            "price_source": SquareAPIClient.PRICING_URL, "price_fetched_at": 1000,
        }
        self.data = {
            "success": True, "partial": False, "stale": False, "error": "",
            "monitored_rows": [self.row],
            "balance": {"has_key": True, "remaining": 3.5, "account_revision": 1},
            "sources": {
                "groups": {"source": SquareAPIClient.GROUPS_URL, "success": True,
                           "fetched_at": 1000, "stale": False},
                "pricing": {"source": SquareAPIClient.PRICING_URL, "success": True,
                            "fetched_at": 1000, "stale": False},
            },
        }

    def test_unknown_success_rate_renders_and_paints_without_losing_other_metrics(self):
        self.view.update_square_data(self.data)
        row = self.view._sq_rows[0]
        self.assertIn("12.5 t/s", row["tps"].text())
        self.assertEqual(row["bar"].rate_text, "—")
        self.assertIsNone(row["bar"].rate)
        self.assertEqual(row["bar"].accessibleDescription(), "—")
        self.assertFalse(row["bar"].grab().isNull())
        self.assertIn("公开行情", self.view.sq_status_lbl.text())

    def test_zero_unknown_and_recovered_rates_update_the_existing_widget(self):
        self.view.update_square_data(self.data)
        bar = self.view._sq_rows[0]["bar"]
        for rate, text in ((0, "0.0%"), (None, "—"), (100, "100.0%")):
            with self.subTest(rate=rate):
                self.row.update(success_rate=rate, has_success_rate=rate is not None)
                self.view.update_square_data(self.data)
                self.assertIs(self.view._sq_rows[0]["bar"], bar)
                self.assertEqual(bar.rate_text, text)
                self.assertIn(text, bar.toolTip())
                self.assertFalse(bar.grab().isNull())

    def test_series_without_average_keeps_valid_zero_samples_and_unknown_average(self):
        bar = SuccessRateBarWidget(success_rate=None,
                                   series=[None, {}, {"success_rate": None},
                                           {"success_rate": 0}, {"success_rate": "99.5"}])
        self.addCleanup(bar.deleteLater)
        self.assertEqual(bar.rate_text, "—")
        self.assertEqual([point["success_rate"] for point in bar.series], [0, 99.5])
        self.assertFalse(bar.grab().isNull())
        bar.set_data(float("nan"), [{"success_rate": float("inf")}])
        self.assertEqual(bar.rate_text, "—")
        self.assertEqual(bar.series, [])
        self.assertFalse(bar.grab().isNull())

    def test_partial_first_response_displays_usable_rows_and_balance_with_warning(self):
        self.data.update(success=False, partial=True, error="Square 定价更新失败")
        self.data["sources"]["pricing"].update(success=False, fetched_at=None)
        self.row.update(output_price="—", price_fetched_at=None, perf_available=False)
        self.view.update_square_data(self.data)
        self.assertEqual(len(self.view._sq_rows), 1)
        self.assertIn("0.10x", self.view._sq_rows[0]["mult"].text())
        self.assertIn("部分更新", self.view.sq_status_lbl.text())
        self.assertIn("公开行情", self.view.sq_status_lbl.text())
        self.assertIn("Square 定价更新失败", self.view.sq_status_lbl.toolTip())
        self.assertIn("读取时间 未知", self.view._sq_rows[0]["out_price"].toolTip())

    def test_stale_price_and_performance_show_original_times_and_exact_sources(self):
        self.data.update(success=False, partial=True, stale=True, error="性能更新失败")
        self.data["sources"]["groups"]["fetched_at"] = 2000
        self.data["sources"]["pricing"].update(success=False, stale=True)
        self.row.update(price_stale=True, perf_cached=True, perf_stale=True)
        self.view.update_square_data(self.data)
        row = self.view._sq_rows[0]
        old_time = datetime.fromtimestamp(1000).strftime("%Y-%m-%d %H:%M:%S")
        new_time = datetime.fromtimestamp(2000).strftime("%Y-%m-%d %H:%M:%S")
        for key in ("tps", "ttft", "lat", "bar"):
            tip = row[key].toolTip()
            self.assertIn("example-model", tip)
            self.assertIn("24 小时", tip)
            self.assertIn(SquareAPIClient.PERF_URL, tip)
            self.assertIn(old_time, tip)
            self.assertIn("过期缓存", tip)
            self.assertNotIn(new_time, tip)
        price_tip = row["out_price"].toolTip()
        self.assertIn(SquareAPIClient.PRICING_URL, price_tip)
        self.assertIn(SquareAPIClient.GROUPS_URL, price_tip)
        self.assertIn(old_time, price_tip)
        self.assertIn(new_time, price_tip)
        self.assertIn("含过期数据", self.view.sq_status_lbl.text())

    def test_recent_performance_cache_is_identified_without_being_marked_expired(self):
        self.row["perf_cached"] = True
        self.view.update_square_data(self.data)
        self.assertIn("缓存样本", self.view._sq_rows[0]["tps"].toolTip())
        self.assertNotIn("过期", self.view.sq_status_lbl.text())

    def test_full_failure_preserves_rows_and_warning_through_balance_refresh_and_scale(self):
        self.view.update_square_data(self.data)
        self.view.update_square_data({"success": False, "error": "Square unavailable",
                                      "balance": self.data["balance"]})
        self.assertIn("Square unavailable", self.view.sq_status_lbl.text())
        self.assertIn("公开行情", self.view.sq_status_lbl.text())
        self.view.set_scale(1.2)
        self.assertEqual(self.view._square_data["monitored_rows"], [self.row])
        self.assertIn("Square unavailable", self.view.sq_status_lbl.text())
        self.assertIn("过期缓存", self.view._sq_rows[0]["tps"].toolTip())
        self.view.update_square_data(self.data)
        self.assertNotIn("Square unavailable", self.view.sq_status_lbl.text())
        self.assertNotIn("过期缓存", self.view._sq_rows[0]["tps"].toolTip())

    def test_partial_empty_rows_hide_old_rows_and_keep_failure_state_after_scaling(self):
        self.view.update_square_data(self.data)
        self.view.update_square_data({**self.data, "success": False, "partial": True,
                                      "monitored_rows": [], "error": "关注分组暂无数据"})
        self.assertTrue(self.view._sq_rows[0]["g_box"].isHidden())
        self.assertIn("暂无可用数据", self.view.sq_empty_lbl.text())
        self.view.set_scale(0.8)
        self.assertIn("部分更新", self.view.sq_status_lbl.text())
        self.assertIn("暂无可用数据", self.view.sq_empty_lbl.text())


    def test_filter_save_is_atomic_reports_failure_and_leaves_network_to_parent(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = ConfigManager(directory.name)
        config.config.update(square_selected_groups=["followed"], square_selected_models=["example-model"])
        self.assertTrue(config.save_config())
        client = SquareAPIClient(config=config)
        self.addCleanup(client.session.close)
        client.cached_data = {
            "all_groups": [{"name": "followed"}],
            "all_models": [{"name": "example-model"}],
        }
        dialog = SquareFilterDialog(client)
        self.addCleanup(dialog.deleteLater)
        dialog.toggle_all_groups(False)
        dialog.toggle_all_models(False)
        saved = Mock()
        dialog.filters_changed.connect(saved)
        with patch.object(client, "fetch_data") as fetch, patch.object(dialog, "close") as close:
            with patch.object(config, "save_config", return_value=False):
                dialog.save_and_apply()
            self.assertEqual(config.get("square_selected_groups"), ["followed"])
            self.assertEqual(config.get("square_selected_models"), ["example-model"])
            self.assertIn("未能保存", dialog.save_message.text())
            saved.assert_not_called()
            close.assert_not_called()
            with patch.object(config, "save_config", wraps=config.save_config) as commit:
                dialog.save_and_apply()
            commit.assert_called_once_with()
            self.assertEqual(ConfigManager(directory.name).get("square_selected_groups"), [])
            self.assertEqual(ConfigManager(directory.name).get("square_selected_models"), [])
            self.assertEqual(dialog.save_message.text(), "")
            saved.assert_called_once_with()
            close.assert_called_once_with()
            fetch.assert_not_called()

    def test_real_client_partial_response_renders_and_square_filter_opens_with_unknown_rates(self):
        client = SquareAPIClient(config={"square_selected_groups": ["followed"],
                                         "square_selected_models": ["example-model"]})
        self.addCleanup(client.session.close)

        def public_get(url, **kwargs):
            if url == client.PRICING_URL:
                raise requests.ConnectionError("example failure")
            return Mock(status_code=200, json=lambda: {"success": True,
                                                       "data": {"followed": {"ratio": 0.1}}})

        client.session.get = Mock(side_effect=public_get)
        result = client.fetch_data(force=True)
        self.view.update_square_data(result)
        self.assertTrue(result["partial"])
        self.assertEqual(self.view._sq_rows, [])
        dialog = SquareFilterDialog(client)
        self.addCleanup(dialog.deleteLater)
        self.assertTrue(dialog.group_checkboxes["followed"].isChecked())
        self.assertIn("—", [label.text() for label in dialog.findChildren(QLabel)])
        self.assertNotIn("100.0%", [label.text() for label in dialog.findChildren(QLabel)])


if __name__ == "__main__":
    unittest.main()
