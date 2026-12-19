"""Square public status, metric isolation, and relay layout regressions."""

import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QTextDocument, QFontMetrics

from ui.floating_widget import FloatingWidget
from ui.relay_view import ProviderNameLabel, RelayStationView, get_metric_color, main_group_health_color


class SquareRelayViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.network = patch("requests.sessions.Session.request",
                             side_effect=AssertionError("Unexpected network request"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.view = RelayStationView()
        self.addCleanup(self.view.deleteLater)

    @staticmethod
    def plain_text(label):
        document = QTextDocument()
        document.setHtml(label.text())
        return document.toPlainText()

    def test_primary_group_underline_uses_group_health_and_explicit_failures(self):
        cases = (
            ("passed", {"fingerprint": {"status": "passed", "valid": True,
                                         "confidence": 0.51}}, "#10B981"),
            ("partial", {"map": {"status": "passed", "at": 10}}, "#F59E0B"),
            ("unknown", {"fingerprint": {"status": "unknown", "last_attempt_at": 10}},
             "#F59E0B"),
            ("unknown", {}, "#64748B"),
            ("failed", {"fingerprint": {"status": "failed"}}, "#EF4444"),
            ("passed", {"map": {"status": "failed"}}, "#EF4444"),
            ("passed", {"expires": 1, "fingerprint": {"status": "passed"}}, "#64748B"),
        )
        for health, evidence, expected in cases:
            with self.subTest(health=health, evidence=evidence):
                self.assertEqual(main_group_health_color(health, evidence), expected)

    def test_role_underline_styles_remain_independent_of_health_color(self):
        label = ProviderNameLabel("Primary")
        label.main_group_health = "passed"
        label.set_group_evidence("main", {"fingerprint": {"status": "failed"}})
        self.assertEqual(label.group_health_color, "#EF4444")
        self.assertEqual(label.group_role, "main")
        label.set_group_evidence("standby", {})
        self.assertEqual(label.group_role, "standby")
        label.set_group_evidence("temporary", {})
        self.assertEqual(label.group_role, "temporary")

    def test_automation_settings_button_is_below_iq_and_emits_request(self):
        requested = Mock()
        self.view.automation_settings_requested.connect(requested)
        self.view.resize(800, 500)
        self.view.show()
        self.app.processEvents()

        iq_button = self.view.automation_history_button
        settings_button = self.view.automation_settings_button
        self.assertEqual(iq_button.geometry().center().x(), settings_button.geometry().center().x())
        self.assertLess(iq_button.geometry().bottom(), settings_button.geometry().top())
        self.assertEqual(settings_button.accessibleName(), "AIHub 质量检测设置")

        settings_button.click()
        requested.assert_called_once_with()

    def test_automation_mode_starts_the_second_summary_line(self):
        self.view.update_automation_status({
            "main_group": "Main Group",
            "test_group": "Test Group",
            "mode": "automatic",
            "candidate_pool": "top10_featured",
            "activity": "空闲",
            "calls_10m": 4,
        })

        lines = self.plain_text(self.view.automation_live).splitlines()
        self.assertIn("主：Main Group", lines[0])
        self.assertIn("测试：Test Group", lines[0])
        self.assertTrue(lines[1].startswith("正式切换"), lines[1])
        self.assertIn("候选池 前10 + 精选", lines[1])

    def test_automation_summary_distinguishes_unknown_usage_from_measured_zero(self):
        status = {"mode": "automatic", "candidate_pool": "top10_featured", "message": "读取失败"}
        self.view.update_automation_status(status)
        label = self.view.automation_live
        self.assertIn("正式切换 · 候选池 前10 + 精选", self.plain_text(label))
        self.assertIn("调用数未知", self.plain_text(label))
        self.assertNotIn("空闲", self.plain_text(label))
        self.assertNotIn("0 次/10m", self.plain_text(label))
        self.assertIn("近 10 分钟调用数未知", label.toolTip())
        self.assertIn("读取失败", label.toolTip())

        self.view.update_automation_status({**status, "activity": "空闲", "calls_10m": 0})
        self.assertIn("空闲 · 0 次/10m", self.plain_text(label))
        self.assertIn("近 10 分钟 0 次", label.toolTip())





    def test_failed_refresh_preserves_rows_for_later_rescaling(self):
        rows = [{"group_name": "followed", "short_name": "followed", "color": "#10B981"}]
        self.view.update_square_data({"success": True, "monitored_rows": rows})
        self.view.update_square_data({"success": False, "error": "Public Square unavailable",
                                      "balance": {"has_key": False}})
        self.assertEqual(self.view._square_data["monitored_rows"], rows)
        self.assertIn("Public Square unavailable", self.view.sq_status_lbl.text())
        self.view.set_scale(1.2)
        self.assertEqual(len(self.view._sq_rows), 1)

    def test_aihub_failure_empty_filter_and_recovery_are_distinct(self):
        self.view.update_aihub_data({"success": False, "error": "需要重新登录"})
        self.assertIn("读取失败", self.view.aihub_empty_lbl.text())
        self.assertIn("需要重新登录", self.view.aihub_empty_lbl.text())
        self.assertNotIn("筛选无匹配", self.view.aihub_empty_lbl.text())
        self.view.resize(560, 660)
        self.view.show()
        self.app.processEvents()
        self.assertGreater(self.view.aihub_empty_lbl.width(), 100)
        self.assertGreater(self.view.aihub_empty_lbl.height(), 20)
        self.view.update_aihub_data({"success": False, "error": "暂时断网"})
        self.assertIn("暂时断网", self.view.aihub_empty_lbl.text())
        self.view.update_aihub_data({"success": True, "monitored_providers": []})
        self.assertIn("筛选无匹配", self.view.aihub_empty_lbl.text())
        self.view.update_aihub_data({"success": False, "error": "刷新中断"})
        self.assertIn("刷新中断", self.view.aihub_empty_lbl.text())
        self.view.update_aihub_data({"success": True, "monitored_providers": [{"code": "S108-Mix"}]})
        self.assertTrue(self.view.aihub_empty_lbl.isHidden())
        self.assertFalse(self.view._aihub_rows[0]["name"].isHidden())
        self.view.update_aihub_data({"success": False, "error": "暂时断网"})
        self.assertFalse(self.view._aihub_rows[0]["name"].isHidden())
        self.assertIn("暂时断网", self.view.aihub_status_lbl.toolTip())
        self.assertIn("旧数据", self.view.aihub_status_lbl.text())
        self.assertIn("重试中", self.view.aihub_status_lbl.text())
        self.view.set_scale(1.5)
        self.assertFalse(self.view._aihub_rows[0]["name"].isHidden())
        self.assertIn("旧数据", self.view.aihub_status_lbl.text())
        self.assertIn("暂时断网", self.view.aihub_status_lbl.toolTip())
        self.view.update_aihub_data({"success": True, "updated_at": "12:34:56",
                                     "monitored_providers": [{"code": "S108-Mix"}]})
        self.assertNotIn("重试中", self.view.aihub_status_lbl.text())
        self.assertNotIn("旧数据", self.view.aihub_status_lbl.text())

    def test_unknown_model_state_is_distinct_from_confirmed_unavailability(self):
        data = {"success": True, "monitored_providers": [],
                "unknown_availability_codes": ["S108-Mix"],
                "filter_summary": {"total": 20, "online": 0, "missing_metrics": 0, "matched": 0}}
        self.view.update_aihub_data(data)
        self.assertIn("模型状态待更新", self.view.aihub_empty_lbl.text())
        self.assertNotIn("没有可用分组", self.view.aihub_empty_lbl.text())
        self.view.update_aihub_data({**data, "unknown_availability_codes": []})
        self.assertIn("没有可用分组", self.view.aihub_empty_lbl.text())

    def test_aihub_tps_has_independent_header_and_updates_existing_cell(self):
        provider = {"code": "First", "tps_multi_str": "30/45/60/--"}
        data = {"success": True, "reference_model": "test-model", "monitored_providers": [provider]}
        self.view.update_aihub_data(data)
        header = self.view.aihub_header_grid_right.itemAtPosition(0, 5).widget()
        cell = self.view._aihub_rows[0]["tps"]
        self.assertEqual(header.text(), "TPS")
        self.assertIs(self.view.aihub_grid_right.itemAtPosition(0, 5).widget(), cell)
        self.assertIs(self.view.aihub_grid_right.itemAtPosition(0, 6).widget(),
                      self.view._aihub_rows[0]["review"])
        self.assertEqual(cell.width(), header.width())
        self.assertEqual(self.plain_text(cell), "30/45/60/--")
        for color in ("#EF4444", "#F59E0B", "#10B981", "#64748B"):
            self.assertIn(color, cell.text())
        self.assertIn("test-model", cell.toolTip())
        self.assertIn("1h", cell.toolTip())
        self.assertIn("6h / 24h / 7d", cell.toolTip())
        provider["tps_multi_str"] = "53/52/54/55"
        self.view.update_aihub_data(data)
        self.assertIs(self.view._aihub_rows[0]["tps"], cell)
        self.assertEqual(self.plain_text(cell), "53/52/54/55")
        provider.pop("tps_multi_str")
        data["reference_model"] = ""
        self.view.update_aihub_data(data)
        self.assertEqual(self.plain_text(cell), "--/--/--/--")
        self.assertIn("全模型汇总", cell.toolTip())

    def test_missing_metrics_are_distinguished_from_filter_mismatch(self):
        data = {"success": True, "monitored_providers": [],
                "filter_summary": {"total": 20, "online": 10, "missing_metrics": 3, "matched": 0}}
        self.view.update_aihub_data(data)
        self.assertIn("等待供应商指标", self.view.aihub_empty_lbl.text())
        self.assertIn("3 个", self.view.aihub_empty_lbl.text())
        self.assertNotIn("筛选无匹配", self.view.aihub_empty_lbl.text())
        self.view.update_aihub_data({**data, "missing_ranges": ["7d"]})
        self.assertIn("7d 暂缺", self.view.aihub_empty_lbl.text())
        data["filter_summary"]["missing_metrics"] = 0
        self.view.update_aihub_data(data)
        self.assertIn("筛选无匹配", self.view.aihub_empty_lbl.text())
        self.view.set_scale(2)
        self.assertIn("筛选无匹配", self.view.aihub_empty_lbl.text())

    def test_aihub_tps_alignment_survives_rescaling_and_surplus_rows_hide(self):
        data = {"success": True, "monitored_providers": [
            {"code": "First", "tps_str": "52.0 t/s"}, {"code": "Second", "tps_str": "32.0 t/s"},
        ]}
        self.view.update_aihub_data(data)
        second = self.view._aihub_rows[1]["tps"]
        self.view.update_aihub_data({**data, "monitored_providers": data["monitored_providers"][:1]})
        self.assertTrue(second.isHidden())
        self.view.update_aihub_data(data)
        self.assertFalse(second.isHidden())
        self.view.set_scale(1.5)
        header = self.view.aihub_header_grid_right.itemAtPosition(0, 5).widget()
        cell = self.view._aihub_rows[0]["tps"]
        self.assertEqual(cell.width(), header.width())
        self.assertLessEqual(cell.width(), QFontMetrics(cell.font()).horizontalAdvance("52/--/--/--") + 6)
        self.assertEqual(self.plain_text(cell), "52/--/--/--")
        self.view.update_aihub_data({"success": True, "monitored_providers": []})
        self.assertTrue(all(entry["tps"].isHidden() for entry in self.view._aihub_rows))

    def test_compact_headers_reference_cache_is_last_and_rates_omit_percent_signs(self):
        provider = {
            "code": "First", "cache_hit_multi_str": "100.0%/96%/93%/99.9%",
            "success_rate_multi_str": "100%/100%/100%/79%",
            "reference_cache_hit_rate": "100%", "reference_cache_val": 100,
            "tps_multi_str": "100/99/101/--",
        }
        data = {"success": True, "monitored_providers": [provider]}
        self.view.update_aihub_data(data)
        expected = ["倍率", "真实价格\n(1/6h|1/7d)", "缓存率",
                    "成功率", "TTFT", "TPS", "审阅", "热度", "评分", "参考\n缓存率"]
        headers = self.view.aihub_header_grid_right
        self.assertEqual([headers.itemAtPosition(0, i).widget().text() for i in range(10)], expected)
        row = self.view._aihub_rows[0]
        self.assertEqual(self.plain_text(row["hit"]), "H/96/93/99.9")
        self.assertEqual(self.plain_text(row["sr"]), "H/H/H/79")
        self.assertEqual(self.plain_text(row["ref"]), "H")
        self.assertEqual(self.plain_text(row["tps"]), "100/99/101/--")
        self.assertIn("#10B981", row["hit"].text())
        self.assertIn("100%/100%/100%/79%", row["sr"].toolTip())
        self.assertEqual(provider["success_rate_multi_str"], "100%/100%/100%/79%")
        self.assertIn("H 表示 100%", headers.itemAtPosition(0, 3).widget().toolTip())
        self.assertIs(self.view.aihub_grid_right.itemAtPosition(0, 9).widget(), row["ref"])
        self.assertEqual(row["ref"].width(), headers.itemAtPosition(0, 9).widget().width())
        provider.update(cache_hit_multi_str="0%/--/85%/99%", success_rate_multi_str="0%/--/95%/99%",
                        reference_cache_hit_rate="0%", reference_cache_val=0)
        self.view.update_aihub_data(data)
        self.assertEqual(self.plain_text(row["hit"]), "0/--/85/99")
        self.assertEqual(self.plain_text(row["sr"]), "0/--/95/99")
        self.assertEqual(self.plain_text(row["ref"]), "0")
        self.view.set_scale(1.5)
        self.assertEqual([headers.itemAtPosition(0, i).widget().text() for i in range(10)], expected)
        for column, key in enumerate(("nom", "eff", "hit", "sr", "average", "tps", "review", "heat", "stars", "ref")):
            cell = self.view._aihub_rows[0][key]
            self.assertIs(self.view.aihub_grid_right.itemAtPosition(0, column).widget(), cell)
            self.assertEqual(cell.width(), headers.itemAtPosition(0, column).widget().width())

    def test_price_header_toggles_and_survives_scaling(self):
        provider = {"code": "First", "reference_model": "gpt-6.3-astra",
                    "effective_multiplier_by_range": {"1h": 0.1},
                    "report_ratio_by_range": {"6h": 0.8},
                    "effective_input_price_by_range": {"1h": 0.123, "24h": 0, "7d": 0.15}}
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        headers = self.view.aihub_header_grid_right
        self.assertTrue(headers.itemAtPosition(0, 1).widget().text().startswith("真实价格"))
        self.view.set_scale(1.5)
        header = headers.itemAtPosition(0, 1).widget()
        self.assertTrue(header.text().startswith("真实价格"))
        self.assertTrue(header.font().underline())
        self.assertIn("#4B82E8", header.styleSheet())
        cell = self.view._aihub_rows[0]["eff"]
        self.assertEqual(self.plain_text(cell), "0.098/--/0.00/0.12")
        self.assertNotIn("<u>", cell.text())
        self.assertEqual(header.width(), cell.width())
        self.view.set_metric_color_ranges({"price": {"green": 0.05, "red": 0.10}})
        self.assertIn(get_metric_color(0.123 * 0.8, 0.05, 0.10, False), cell.text())
        self.assertIn("≥0.1", header.toolTip())
        provider["effective_input_price_by_range"] = {"1h": 0.053, "6h": 0.0562, "24h": 0.0677, "7d": 0.0766}
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        self.assertEqual(self.plain_text(cell), "0.042/0.04/0.05/0.06")
        self.assertIn(get_metric_color(0.0562 * 0.8, 0.05, 0.10, False), cell.text())
        header.click()
        self.assertTrue(header.text().startswith("真实倍率"))
        self.assertTrue(header.font().underline())
        self.assertEqual(self.plain_text(cell), "0.08/--/--/--")
        self.assertNotIn("<u>", cell.text())

        provider["report_ratio_by_range"] = {"6h": 1.2}
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        self.assertEqual(self.plain_text(cell), "0.12/--/--/--")
        self.assertEqual(cell.text().count("<u>"), 1)
        header.click()
        self.assertTrue(header.text().startswith("真实价格"))
        self.assertEqual(self.plain_text(cell), "0.064/0.07/0.08/0.09")
        self.assertEqual(cell.text().count("<u>"), 4)
        self.assertIn(get_metric_color(0.0562 * 1.2, 0.05, 0.10, False), cell.text())

        provider["report_ratio_by_range"] = {"6h": 1.0}
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        self.assertEqual(self.plain_text(cell), "0.053/0.06/0.07/0.08")
        self.assertNotIn("<u>", cell.text())
        header.click()
        self.assertNotIn("<u>", cell.text())

    def test_site_popularity_and_stars_are_scaled_colored_and_clear_when_missing(self):
        provider = {"code": "Site-Rated", "popularity": 100, "stars": 5}
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        row = self.view._aihub_rows[0]
        self.assertEqual(self.plain_text(row["heat"]), "5")
        self.assertEqual(self.plain_text(row["stars"]), "5")
        self.assertIn("#10B981", row["heat"].text())
        self.assertIn("#10B981", row["stars"].text())
        self.assertIn("popularity", row["heat"].toolTip())
        self.assertIn("100", row["heat"].toolTip())
        self.assertIn("100 ÷ 20 = 5 / 5", row["heat"].toolTip())
        self.assertIn("stars", row["stars"].toolTip())
        self.assertIn("5", row["stars"].toolTip())

        provider.update(popularity=80, stars=4)
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        self.assertEqual(self.plain_text(row["heat"]), "4")
        self.assertIn("80 ÷ 20 = 4 / 5", row["heat"].toolTip())

        provider.update(popularity=50, stars=2.5)
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        self.assertEqual(self.plain_text(row["heat"]), "2.5")
        self.assertEqual(self.plain_text(row["stars"]), "2.5")
        self.assertIn("#F59E0B", row["heat"].text())
        self.assertIn("#F59E0B", row["stars"].text())

        provider.update(popularity=0, stars=0)
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        self.assertEqual(self.plain_text(row["heat"]), "0")
        self.assertEqual(self.plain_text(row["stars"]), "0")
        self.assertIn("#EF4444", row["heat"].text())
        self.assertIn("#EF4444", row["stars"].text())

        provider.update(popularity=None, stars=6)
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
        self.assertEqual(self.plain_text(row["heat"]), "—")
        self.assertEqual(self.plain_text(row["stars"]), "—")
        self.assertIn("#64748B", row["heat"].text())
        self.assertIn("原始值无效", row["stars"].toolTip())
        self.assertIn("原始值：缺失", row["heat"].toolTip())

    def test_average_duration_column_preserves_precision_on_refresh_and_scaling(self):
        provider = {"code": "First", "average_duration_multi_str": "8.6/11/9.0/10",
                    "average_sample_percent_by_range": dict.fromkeys(("1h", "6h", "24h", "7d"), 100)}
        data = {"success": True, "reference_model": "test-model", "monitored_providers": [provider]}
        self.view.update_aihub_data(data)
        cell = self.view._aihub_rows[0]["average"]
        self.assertEqual(self.plain_text(cell), "8.6/11/9.0/10")
        self.assertIn("全部样本", cell.toolTip())
        self.assertIn("秒", cell.toolTip())
        self.assertIn("test-model", cell.toolTip())
        self.assertIn(get_metric_color(8.6, 5, 15, False), cell.text())
        for scale in (0.8, 1.5):
            self.view.set_scale(scale)
            cell = self.view._aihub_rows[0]["average"]
            header = self.view.aihub_header_grid_right.itemAtPosition(0, 4).widget()
            self.assertEqual(header.text(), "TTFT")
            self.assertEqual(cell.width(), header.width())
            self.assertEqual(self.plain_text(cell), "8.6/11/9.0/10")
        provider["average_duration_multi_str"] = "--/11/--/10"
        self.view.update_aihub_data(data)
        self.assertIs(cell, self.view._aihub_rows[0]["average"])
        self.assertEqual(self.plain_text(cell), "--/11/--/10")
        self.view.update_aihub_data({"success": True, "monitored_providers": []})
        self.assertTrue(cell.isHidden())

    def test_aihub_tooltips_show_price_provenance_and_separate_probe_from_model(self):
        self.view.aihub_header_grid_right.itemAtPosition(0, 1).widget().click()
        model = "gpt-6.2-sol"
        provider = {"code": "First", "reference_model": model,
                    "success_rate_multi_str": "97%/92%/96%/93%",
                    "group_probe_success_rate_6h": 88.25,
                    "average_duration_multi_str": "8.6/11/9.0/10",
                    "effective_input_price_by_range": {"1h": 0.12, "7d": 0},
                    "cache_hit_rate_by_range": {"6h": 90},
                    "rate_multiplier_by_range": {"6h": 0.2}}
        data = {"success": True, "reference_model": model, "monitored_providers": [provider]}
        self.view.update_aihub_data(data)
        row = self.view._aihub_rows[0]
        self.assertIn("站点输入实价（7d）：0 上游币种/百万输入 Token", row["eff"].toolTip())
        self.assertIn("模型请求成功率", row["sr"].toolTip())
        self.assertIn("97%/92%/96%/93%", row["sr"].toolTip())
        self.assertIn("分组 6h 端到端探测可用率：88.25%", row["sr"].toolTip())
        self.assertIn(model, row["name"].toolTip())
        self.assertIn("6h 全样本平均总耗时：未知", row["average"].toolTip())
        self.assertEqual(self.plain_text(row["average"]), "8.6/11/9.0/10")

        provider["effective_input_price_by_range"] = {}
        self.view.update_aihub_data(data)
        self.assertIn("站点输入实价：未知", row["eff"].toolTip())
        self.assertIn("速查表估算（6h）：", row["eff"].toolTip())
        self.assertIn("美元/百万输入 Token", row["eff"].toolTip())

    def test_average_duration_gradient_is_greener_for_faster_values_and_missing_is_gray(self):
        self.view.update_aihub_data({"success": True, "monitored_providers": [{
            "code": "First", "average_duration_multi_str": "0/5/10/15/20/--",
        }]})
        cell = self.view._aihub_rows[0]["average"]
        self.assertEqual(self.plain_text(cell), "0/5/10/15/20/--")
        self.assertEqual(cell.text().count("#10B981"), 2)
        self.assertEqual(cell.text().count("#F59E0B"), 1)
        self.assertEqual(cell.text().count("#EF4444"), 2)
        self.assertEqual(cell.text().count("#64748B"), 1)
        header = self.view.aihub_header_grid_right.itemAtPosition(0, 4).widget()
        for label in (cell, header):
            self.assertIn("≤5 秒 为绿色", label.toolTip())
            self.assertIn("≥15 秒 为红色", label.toolTip())

    def test_tps_colors_clamp_at_30_and_60(self):
        for value, color in ((0, "#EF4444"), (30, "#EF4444"), (45, "#F59E0B"),
                             (60, "#10B981"), (100, "#10B981"), (None, "#64748B"),
                             (float("nan"), "#64748B"), (float("inf"), "#64748B")):
            with self.subTest(value=value):
                self.assertEqual(get_metric_color(value, 30, 60), color)

    def test_metric_range_changes_recolor_existing_cells_and_tooltips_immediately(self):
        self.view.aihub_header_grid_right.itemAtPosition(0, 1).widget().click()
        self.view.update_aihub_data({"success": True, "monitored_providers": [{
            "code": "S108-Mix", "effective_multiplier_multi_str": "0.20/0.30/0.40/--",
            "cache_hit_multi_str": "20/50/80/--", "success_rate_multi_str": "20/50/80/--",
            "tps_multi_str": "20/50/80/--", "reference_cache_val": 80,
            "average_duration_multi_str": "2/6/10/--",
        }]})
        row = self.view._aihub_rows[0]
        original_cell = row["tps"]
        original_average = row["average"]
        ranges = {"multiplier": {"red": 0.40, "green": 0.20},
                  "cache": {"red": 20, "green": 80}, "success": {"red": 20, "green": 80},
                  "average": {"red": 10, "green": 2}, "tps": {"red": 20, "green": 80}}
        self.view.set_metric_color_ranges(ranges)
        self.assertIs(self.view._aihub_rows[0]["tps"], original_cell)
        self.assertIs(self.view._aihub_rows[0]["average"], original_average)
        for key in ("eff", "hit", "sr", "average", "tps"):
            colors = ("#EF4444", "#F59E0B", "#10B981", "#64748B")
            if key in ("eff", "average"):
                colors = ("#10B981", "#F59E0B", "#EF4444", "#64748B")
            text = row[key].text()
            self.assertEqual(sorted(colors, key=text.index), list(colors))
        self.assertIn("#10B981", row["ref"].text())
        self.assertIn("≤20", row["tps"].toolTip())
        self.assertIn("≥80", self.view.aihub_header_grid_right.itemAtPosition(0, 5).widget().toolTip())
        self.assertIn("≥10 秒 为红色", row["average"].toolTip())
        self.view.set_scale(1.5)
        self.assertIn("≥80", self.view._aihub_rows[0]["tps"].toolTip())
        self.assertIn("≥10 秒 为红色", self.view.aihub_header_grid_right.itemAtPosition(0, 4).widget().toolTip())
        self.view.set_metric_color_ranges(None)
        self.assertIn("≤30", self.view._aihub_rows[0]["tps"].toolTip())
        self.assertIn("≥60", self.view.aihub_header_grid_right.itemAtPosition(0, 5).widget().toolTip())
        self.assertIn("≥15 秒 为红色", self.view._aihub_rows[0]["average"].toolTip())

    def test_compact_columns_resize_for_full_values_without_clipping(self):
        provider = {"code": "S108-Mix", "multiplier_str": "0.05x",
                    "effective_multiplier_multi_str": "0.04/0.04/0.04/0.05",
                    "cache_hit_multi_str": "93/94/94/92", "success_rate_multi_str": "97/98/99/97",
                    "tps_multi_str": "53/52/54/55"}
        self.view.resize(1100, 400)
        self.view.show()
        for scale in (1.0, 1.2, 2.0):
            self.view.set_scale(scale)
            self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
            compact = self.view._aihub_rows[0]["sr"].width()
            provider["success_rate_multi_str"] = "100/100/100/100"
            self.view.update_aihub_data({"success": True, "monitored_providers": [provider]})
            self.app.processEvents()
            row = self.view._aihub_rows[0]
            self.assertEqual(self.plain_text(row["sr"]), "H/H/H/H")
            self.assertLess(row["sr"].width(), compact)
            for column, key in enumerate(("nom", "eff", "hit", "sr", "average", "tps", "review", "heat", "stars", "ref")):
                cell = row[key]
                header = self.view.aihub_header_grid_right.itemAtPosition(0, column).widget()
                self.assertEqual(header.x(), cell.x(), key)
                self.assertEqual(header.width(), cell.width(), key)
                if key != "review":
                    document = QTextDocument()
                    document.setDefaultFont(cell.font())
                    document.setDocumentMargin(0)
                    document.setHtml(cell.text())
                    self.assertLessEqual(document.idealWidth(), cell.width(), key)
            provider["success_rate_multi_str"] = "97/98/99/97"

    def test_expanded_table_headers_stay_above_their_data_cells(self):
        self.view.resize(1200, 400)
        self.view.update_aihub_data({"success": True, "monitored_providers": [
            {"code": "First", "tps_multi_str": "53/52/54/55"}]})
        self.view.show()
        self.app.processEvents()
        self.app.processEvents()
        for column, key in enumerate(("nom", "eff", "hit", "sr", "average", "tps", "review", "heat", "stars", "ref")):
            header = self.view.aihub_header_grid_right.itemAtPosition(0, column).widget()
            cell = self.view._aihub_rows[0][key]
            self.assertEqual(header.x(), cell.x(), key)

    def test_narrow_table_shows_complete_tps_with_vertical_scrollbar(self):
        if self.app.platformName() != "windows":
            self.skipTest("Fixed Windows pixel width requires native Segoe UI metrics")
        provider = {"code": "S108-Mix", "multiplier_str": "0.05x",
                    "effective_multiplier_multi_str": "0.04/0.04/0.04/0.05",
                    "cache_hit_multi_str": "93/94/94/92", "success_rate_multi_str": "100/100/100/100",
                    "tps_multi_str": "53/52/54/55"}
        self.view.set_scale(1.2)
        self.view.update_aihub_data({"success": True, "monitored_providers": [provider] * 20})
        # Include the duration column now displayed before TPS in the compact viewport.
        self.view.resize(530 + self.view._aihub_column_widths()[4] + 1, 400)
        self.view.show()
        for _ in range(4):
            self.app.processEvents()
        viewport = self.view.aihub_scroll_right.viewport()
        cell = self.view._aihub_rows[0]["tps"]
        self.assertTrue(self.view.aihub_scroll_right.verticalScrollBar().isVisible())
        self.assertLess(cell.mapTo(viewport, cell.rect().topRight()).x(), viewport.width())
        self.assertEqual(self.plain_text(cell), "53/52/54/55")

    def test_scrolled_headers_align_when_vertical_scrollbar_appears_and_disappears(self):
        data = {"success": True, "monitored_providers": [
            {"code": f"Provider-{index}", "tps_multi_str": "53/52/54/55"}
            for index in range(25)]}
        self.view.resize(550, 310)
        self.view.show()
        for count in (25, 1, 25):
            self.view.update_aihub_data({**data, "monitored_providers": data["monitored_providers"][:count]})
            for _ in range(3):
                self.app.processEvents()
            scrollbar = self.view.aihub_scroll_right.horizontalScrollBar()
            for position in (0, scrollbar.maximum()):
                scrollbar.setValue(position)
                self.app.processEvents()
                header_scroll = self.view.aihub_header_scroll_right.horizontalScrollBar()
                self.assertEqual(header_scroll.value(), position)
                for column, key in enumerate(("nom", "eff", "hit", "sr", "average", "tps", "review", "heat", "stars", "ref")):
                    header = self.view.aihub_header_grid_right.itemAtPosition(0, column).widget()
                    cell = self.view._aihub_rows[0][key]
                    self.assertEqual(header.mapToGlobal(header.rect().topLeft()).x(),
                                     cell.mapToGlobal(cell.rect().topLeft()).x(), key)

    def test_legacy_tps_zero_and_invalid_values_leave_other_windows_unknown(self):
        for value, expected in (("0.0 t/s", "0/--/--/--"), ("123.4 t/s", "123/--/--/--"),
                                ("NaN t/s", "--/--/--/--"), ("-1 t/s", "--/--/--/--")):
            with self.subTest(value=value):
                self.view.update_aihub_data({"success": True, "monitored_providers": [
                    {"code": "First", "tps_str": value}]})
                self.assertEqual(self.plain_text(self.view._aihub_rows[0]["tps"]), expected)


if __name__ == "__main__":
    unittest.main()
