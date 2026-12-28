import json
import os
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog

from core.config_manager import ConfigManager
from core.aihub_automation import options, scope_for
from core.aihub_client import AIHubClient, DEFAULT_WEIGHTS, RANKING_KEY, ranking_score, ranking_settings
from tests import test_aihub_reference_model as reference_model_fixtures
from ui.aihub_ranking import RankingDialog
from ui.aihub_automation import AutomationController
from ui.provider_rating import ProviderRatingButton, RATING_KEY
from ui.relay_view import DetectionStatusGrid, RelayStationView


class ProviderRatingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_provider_popularity_and_stars_map_from_site_reputation_and_survive_snapshot(self):
        fixture = reference_model_fixtures.ReferenceModelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        client = fixture.client
        self.addCleanup(client.session.close)
        client.email = "ratings@example.invalid"
        for rows in fixture.items.values():
            rows[0].pop("popularity", None)
            rows[0].pop("stars", None)
            rows[0]["reputation"] = {"popularity_share": None, "stars": None}
        fixture.items["1h"][0]["reputation"] = {
            "popularity_share": 0.825,
            "popularity_range": "1h",
            "stars": 4.25,
        }
        fixture.items["6h"][0]["reputation"] = {
            "popularity_share": 0.25,
            "popularity_range": "6h",
            "stars": 4.25,
        }
        fixture.items["24h"][0]["reputation"] = {
            "popularity_share": 1.01,
            "stars": 5.5,
        }

        result = client.fetch_data(force=True, model=reference_model_fixtures.ALPHA)
        provider = result["all_providers"][0]
        self.assertEqual((provider["popularity"], provider["stars"]), (82.5, 4.25))

        self.assertTrue(client._snapshot_cache.save(client.snapshot_scope_id(), result))
        cached = AIHubClient(cache_dir=client.cache_dir, email=client.email)
        self.addCleanup(cached.session.close)
        cached_provider = cached.get_local_snapshot(reference_model_fixtures.ALPHA)["all_providers"][0]
        self.assertEqual((cached_provider["popularity"], cached_provider["stars"]), (82.5, 4.25))

    def test_legacy_ttft_weights_merge_per_window_and_remain_canonical(self):
        settings = ranking_settings({RANKING_KEY: {"user_speed": 40, "detection_bonus_percent": 40}})
        self.assertEqual(settings["weights"]["ttft"], dict.fromkeys(("1h", "6h", "24h", "7d"), 40))
        merged = ranking_settings({RANKING_KEY: {"weights": {
            "user_speed": {"1h": 60, "6h": 20, "24h": 10, "7d": 10},
            "ttft": {"1h": 40, "6h": 30, "24h": 20, "7d": 10}}}})
        self.assertEqual(merged["weights"]["ttft"], {"1h": 100, "6h": 50, "24h": 30, "7d": 20})
        self.assertNotIn("user_speed", merged["weights"])
        saved_merged = {RANKING_KEY: {"weights": merged["weights"]}}
        self.assertEqual(ranking_settings(saved_merged)["weights"]["ttft"], merged["weights"]["ttft"])
        full_weight = {RANKING_KEY: {"weights": {"ttft": {"1h": 200}}}}
        self.assertEqual(ranking_settings(full_weight)["weights"]["ttft"]["1h"], 200)
        row = {"rate_multiplier": 0.10, "effective_input_price_by_range": {"1h": 0.15, "7d": 0.05},
               "average_duration_ms_by_range": {"1h": 14000}, "success_rate_by_range": {"1h": 95},
               "tps_by_range": {"1h": 60}, "detection_status": "passed", "reference_model": "gpt-6.3-astra"}
        expected = (19 * 80 + 12 * 80 + 40 * 75 + 3 * 90 + 38 * 100) / 112
        self.assertAlmostEqual(ranking_score(row, settings), expected)
        row.update(detection_status="suspected")
        self.assertAlmostEqual(ranking_score(row, settings), expected)
        row["report_ratio_by_range"] = {"1h": 1.5, "6h": 1.0}
        # The priced windows become 0.1875 and 0.0625, so the price component drops to 70.
        self.assertAlmostEqual(ranking_score(row, settings), expected - 12 * 10 / 112)
        del row["report_ratio_by_range"]
        row.update(tps_by_range={})
        row["effective_input_price_by_range"]["1h"] = None
        expected = (19 * 80 + 12 * 100 + 40 * 75 + 3 * 90)
        self.assertAlmostEqual(ranking_score(row, settings), expected / 112)
        row.update(reference_model="gpt-image-1")
        self.assertAlmostEqual(ranking_score(row, settings), expected / 74)

    def test_each_weight_uses_its_window_and_fills_missing_raw_values_before_clipping(self):
        settings = ranking_settings({})
        row = {"rate_multiplier_by_range": {"7d": 0.05, "1h": 0.30},
               "reference_model": "gpt-6.3-astra", "ttft_ms_by_range": {"6h": 2000, "1h": 50000},
               "average_duration_ms_by_range": {"6h": 50000},
               "tps_by_range": {"1h": 0, "6h": None, "24h": float("nan"), "7d": 60}}
        weights = settings["weights"]
        for cells in weights.values():
            for window in cells:
                cells[window] = 0
        weights["multiplier"]["7d"] = 1
        weights["ttft"]["6h"] = 3
        weights["tps"]["24h"] = 4
        notes = []
        self.assertAlmostEqual(ranking_score(row, settings, notes), (100 + 300 + 4 * 75) / 8)
        self.assertIn("TPS 1d 用 2 窗均值", notes)
        self.assertIsNone(row["tps_by_range"]["6h"])
        weights["tps"]["1h"] = 4
        self.assertAlmostEqual(ranking_score(row, settings), 700 / 12)

    def test_aggregate_ttft_uses_table_mean_when_probe_cells_are_empty(self):
        row = {"ttft_ms_by_range": dict.fromkeys(("1h", "6h", "24h", "7d")),
               "average_duration_ms_by_range": {"1h": 14000}}
        settings = ranking_settings({})
        settings["weights"] = {key: dict.fromkeys(cells, int(key == "ttft"))
                               for key, cells in settings["weights"].items()}
        self.assertAlmostEqual(ranking_score(row, settings), 75)

    def test_weight_dialog_reorders_cached_top_ten_and_persists(self):
        with TemporaryDirectory() as directory:
            config = ConfigManager(directory)
            view = RelayStationView(config=config)
            self.addCleanup(view.close)
            rows = [{"code": f"S{i:03d}", "group_id": i, "rate_multiplier": 0.05 + i * 0.02,
                     "tps_by_range": {"1h": i}, "featured": i == 0} for i in range(12)]
            view.update_aihub_data({"success": True, "monitored_providers": rows,
                                    "candidate_pool": "top10_featured"})
            self.assertEqual(view._aihub_rows[0]["code"], "S000")

            opened_dialogs = []

            def apply_weights(dialog):
                opened_dialogs.append(dialog)
                self.assertEqual(sum(len(row) for row in dialog.inputs.values()), 24)
                for key in DEFAULT_WEIGHTS:
                    for number in dialog.inputs[key].values():
                        number.setValue(0)
                self.assertFalse(dialog.apply_button.isEnabled())
                dialog.inputs["tps"]["7d"].setValue(100)
                self.assertTrue(dialog.apply_button.isEnabled())
                dialog.apply_button.click()
                return QDialog.Accepted

            with patch.object(RankingDialog, "exec_", apply_weights):
                view.btn_aihub_rank.click()

            dialog = opened_dialogs[0]
            self.assertEqual(view._aihub_rows[0]["code"], "S011")
            self.assertIn("排序分", view._aihub_rows[0]["name"].toolTip())
            self.assertEqual(view._aihub_data["candidate_providers"], rows[:1:-1] + rows[:1])
            saved = ConfigManager(directory).get(RANKING_KEY)
            self.assertEqual(saved["weights"]["tps"], {"1h": 0, "6h": 0, "24h": 0, "7d": 100})
            self.assertNotIn("detection_bonus_percent", saved)
            self.assertNotIn("user_speed", saved["weights"])
            self.assertEqual(ranking_settings(ConfigManager(directory))["weights"], saved["weights"])

    def test_supplier_table_ranks_by_corrected_multiplier_and_underlines_all_four_values(self):
        view = RelayStationView()
        self.addCleanup(view.close)
        view.switch_tab(1)
        view.aihub_header_grid_right.itemAtPosition(0, 1).widget().click()
        providers = [
            {"code": "S001-A", "group_id": 1, "effective_multiplier": 0.08,
             "effective_multiplier_by_range": dict.fromkeys(("1h", "6h", "24h", "7d"), 0.08),
             "report_ratio_by_range": {"24h": 2, "7d": 1}},
            {"code": "S002-B", "group_id": 2, "effective_multiplier": 0.119},
        ]
        view.update_aihub_data({"success": True, "monitored_providers": providers})
        first, second = view._aihub_rows
        self.assertEqual((first["code"], second["code"]), ("S002-B", "S001-A"))
        self.assertEqual(second["eff"].text().count("<u>0.12</u>"), 4)
        self.assertIn("上报比均值 1.500×（2/4 窗）", second["eff"].toolTip())
        self.assertEqual(providers[0]["effective_multiplier"], 0.08)
        view.update_provider_tests({"2": {"status": "passed"}})
        self.assertIn("通过", first["statuses"].toolTip())

    def test_list_saves_by_provider_through_refresh_and_restart(self):
        with TemporaryDirectory() as directory:
            config = ConfigManager(directory)
            view = RelayStationView(config=config)
            self.addCleanup(view.close)
            view.resize(700, 400)
            view.switch_tab(1)
            view.show()
            view.activateWindow()
            providers = [{"code": "S001-A"}, {"code": "S002-B"}]

            def refresh(rows):
                view.update_aihub_data({"success": True, "monitored_providers": rows})
                self.app.processEvents()
                return [entry["rating"] for entry in view._aihub_rows]

            first, second = refresh(providers)
            self.assertEqual((first.level, second.level), ("unset", "unset"))
            self.assertEqual(config.get(RATING_KEY, {}), {})
            QTest.mouseClick(second, Qt.LeftButton)
            self.assertTrue(second._menu.isVisible())
            self.assertEqual([action.data() for action in second._actions.actions()],
                             ["unset", "red", "orange", "green"])
            second._menu.close()

            detail = ProviderRatingButton(config)
            self.addCleanup(detail.close)
            detail.bind("S002-B")
            second.set_rating("orange")
            self.assertEqual(detail.level, "orange")
            first, second = refresh(providers[::-1])
            self.assertEqual((first.level, second.level), ("orange", "unset"))
            with patch.object(config, "save_config", return_value=False):
                first.set_rating("green")
            self.assertEqual((first.level, detail.level), ("orange", "orange"))
            detail.set_rating("red")
            self.assertEqual(first.level, "red")
            self.assertEqual(ConfigManager(directory).get(RATING_KEY), {"S002-B": "red"})
            detail.set_rating("unset")
            self.assertEqual((first.level, detail.level), ("unset", "unset"))

            _, inactive = refresh(providers[1:])
            self.assertTrue(inactive.isHidden())


    def test_saved_legacy_scores_map_to_color_levels(self):
        with TemporaryDirectory() as directory:
            config = ConfigManager(directory)
            config.set(RATING_KEY, {str(index): index for index in range(1, 6)})
            button = ProviderRatingButton(config)
            self.addCleanup(button.close)
            for key, expected in zip("12345", ("red", "red", "orange", "green", "green")):
                button.bind(key)
                self.assertEqual(button.level, expected)

    def test_local_grid_keeps_latest_group_result_across_models_after_six_hours(self):
        with TemporaryDirectory() as directory, patch("ui.aihub_automation.BackgroundTask.start"):
            config = ConfigManager(directory)
            drawing, fingerprint = "gpt-6.2-sol", "gpt-6.3-astra"
            settings = {"model": drawing, "fingerprint_model": fingerprint, "score_threshold": 80,
                        "enabled": True, "quality_enabled": True, "mode": "patrol",
                        "patrol_result_ttl_minutes": 30}
            config.config["aihub_automation"] = settings
            controller = AutomationController(config, Mock())
            self.addCleanup(controller.stop)
            grid = DetectionStatusGrid()
            self.addCleanup(grid.close)
            provider = {"group_id": 42, "detection_status": "passed", "candy_status": "passed",
                        "image_verification_status": "failed"}
            controller.provider_tests_updated.connect(lambda records: grid.set_provider(provider, records))
            scope = scope_for(options(config), config.get("aihub_email", ""))
            finished = time.time() - 7200
            svg = '<svg width="800" height="400"><rect width="800" height="400"/></svg>'
            item = {"svg": svg, "status": "failed", "reason": "旧门槛"}
            answer = {"世界地图": dict(item, score=79), "人体骨架": dict(item, score=86),
                      "_review": {"status": "completed"}}
            for account, model, delta in ((scope, drawing, -10), (scope, fingerprint, 0),
                                          ("another", drawing, 10)):
                test_id = controller.store.reserve(account, 42, dict(options(config), model=model),
                                                   "test", {}, finished + delta - 1)
                payload = answer if delta == 0 else {"_fingerprint": {"requested_model": fingerprint}}
                controller.store.finish(test_id, "failed", json.dumps(payload), "", finished + delta)
            task = controller._provider_tests_task
            task.completed.emit(task.work(), "")
            self.assertEqual(grid.statuses, ("passed", "passed", "failed", "passed"))
            self.assertIn(fingerprint, grid.toolTip())
            self.assertIn("北京时间", grid.toolTip())
            latest = controller.store.provider_history(scope, 42)[0]
            self.assertEqual(controller.provider_tests["42"]["id"], latest["id"])
            self.assertEqual(controller.provider_tests["42"]["status"], "failed")
            self.assertTrue(controller._provider_expiry.isActive())
            settings["mode"] = "automatic"
            settings["model"] = "unseen"
            controller.configuration_changed.emit()
            controller._progress({"calls_10m": 30, "last_test": latest})
            self.assertEqual(grid.statuses[-1], "passed")
            task = controller._provider_tests_task
            task.completed.emit(task.work(), "")
            settings["score_threshold"] = 87
            controller.configuration_changed.emit()
            self.assertEqual(grid.statuses[-1], "failed")
            settings.update(score_threshold=80, map_score_threshold=79.5)
            controller.configuration_changed.emit()
            self.assertEqual(grid.statuses[-1], "failed")
            settings["map_score_threshold"] = 79
            controller.configuration_changed.emit()
            self.assertEqual(grid.statuses[-1], "passed")
            with patch("ui.aihub_automation.time.time", return_value=finished + 6 * 3600):
                controller._provider_expiry.timeout.emit()
                self.assertEqual(grid.statuses, ("passed", "passed", "failed", "passed"))
                self.assertIn("已超过复测周期", grid.toolTip())
                settings["score_threshold"] = 87
                controller.configuration_changed.emit()
                self.assertEqual(grid.statuses[-1], "failed")
                controller._provider_records["42"]["payload_archived_at"] = finished + 1
                controller._publish_provider_tests()
                self.assertEqual(grid.statuses[-1], "other")
                self.assertIn("已归档", grid.toolTip())
                self.assertIn("fingerprint_record", controller.provider_tests["42"])
            controller.stop()

    def test_detection_grid_shows_latest_result_independently_of_rating(self):
        with TemporaryDirectory() as directory:
            view = RelayStationView(config=ConfigManager(directory))
            self.addCleanup(view.close)
            view.switch_tab(1)
            view.update_aihub_data({"success": True, "monitored_providers": [{
                "code": "S001-A", "group_id": 1, "detection_status": "passed",
                "candy_status": "wrong", "image_verification_status": "unverified",
            }]})
            row = view._aihub_rows[0]
            grid = row["statuses"]
            offset = (grid.height() + 2) // 4
            self.assertEqual(row["rating"].iconSize().width(), grid._size)
            self.assertLess(view.aihub_left_container.width(), 150)
            for result, color in ((None, "#64748b"), ("passed", "#10b981"),
                                  ("partial", "#f59e0b"), ("unknown", "#f59e0b"),
                                  ("failed", "#ef4444")):
                with self.subTest(result=result):
                    view.update_provider_tests({"1": {"status": result}} if result else {})
                    rendered = grid.grab().toImage()
                    center_x, center_y = grid.width() // 2, grid.height() // 2
                    scale = rendered.devicePixelRatio()
                    expected = ("#10b981", "#ef4444", "#64748b", color)
                    positions = ((-offset, -offset), (offset, -offset),
                                 (-offset, offset), (offset, offset))
                    for (dx, dy), fill in zip(positions, expected):
                        x, y = int((center_x + dx) * scale), int((center_y + dy) * scale)
                        self.assertEqual(rendered.pixelColor(x, y).name(), fill)
                    self.assertEqual(row["rating"].level, "unset")
