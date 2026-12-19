"""Candidate pools preserve the displayed ranking and explicit user choices."""

from copy import deepcopy
import unittest
from unittest.mock import Mock

from core.aihub_client import DEFAULT_FEATURED_PROVIDERS
from tests import test_aihub_reference_model as fixtures


class FeaturedClientTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ReferenceModelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.client = fixture.client
        self.items = fixture.items
        self.settings = {}
        self.config = Mock()
        self.config.get.side_effect = self.settings.get

        def save(key, value):
            self.settings[key] = value
            return True

        self.config.set.side_effect = save
        self.client.config = self.config
        for rows in fixture.items.values():
            template = deepcopy(rows[0])
            rows.clear()
            for index, code in enumerate(("S001-Pro", "S045-Pro", "S108-Mix")):
                provider = deepcopy(template)
                provider.update(code=code, group_id=index + 1)
                provider["summary_models"][fixtures.ALPHA]["effective_multiplier"] = 0.05 + index * 0.01
                rows.append(provider)

    def fetch(self):
        return self.client.fetch_data(force=True, model=fixtures.ALPHA)

    def test_defaults_are_exact_user_selection_and_featured_pool(self):
        self.assertEqual(self.client.get_featured_providers(),
                         ["S108-Mix", "S100-Plus-2", "S064-Plus-3", "S045-Pro"])
        self.assertEqual(self.client.get_candidate_pool(), "featured")
        result = self.fetch()
        self.assertEqual([row["code"] for row in result["monitored_providers"]],
                         ["S001-Pro", "S045-Pro", "S108-Mix"])
        self.assertEqual([row["code"] for row in result["candidate_providers"]],
                         ["S045-Pro", "S108-Mix"])
        self.assertEqual([row["featured"] for row in result["monitored_providers"]],
                         [False, True, True])

    def test_explicit_empty_selection_remains_empty(self):
        self.settings["aihub_featured_providers"] = []
        result = self.fetch()
        self.assertEqual(self.client.get_featured_providers(), [])
        self.assertEqual(result["candidate_providers"], [])
        self.assertEqual(len(result["monitored_providers"]), 3)

    def test_excluded_featured_group_is_not_a_candidate(self):
        self.settings["aihub_excluded_providers"] = ["S108-Mix"]
        result = self.fetch()
        self.assertEqual([row["code"] for row in result["candidate_providers"]], ["S045-Pro"])
        self.assertIn("S108-Mix", [row["code"] for row in result["all_providers"]])

    def test_displayed_pool_includes_every_displayed_group_in_order(self):
        self.settings.update(aihub_candidate_pool="displayed", aihub_featured_providers=[])
        result = self.fetch()
        self.assertEqual(result["candidate_providers"], result["monitored_providers"])

    def test_old_manual_mode_does_not_limit_displayed_ranking(self):
        self.settings.update(aihub_auto_mode=False, aihub_selected_providers=["S045-Pro"])
        result = self.fetch()
        self.assertEqual(len(result["monitored_providers"]), 3)

    def test_featured_groups_bypass_each_automatic_metric_threshold(self):
        self.settings["aihub_featured_providers"] = ["S108-Mix"]
        changes = (
            {"success_rate": 0.25},
            {"range_cache": {"ready": True, "cache_hit_rate": 0.25}},
            {"effective_multiplier": 0.5},
            {"rate_multiplier": 0.5},
        )
        for change in changes:
            with self.subTest(change=change):
                original = deepcopy(self.items)
                for rows in self.items.values():
                    for row in rows:
                        if row["code"] == "S001-Pro":
                            continue
                        if "rate_multiplier" in change:
                            row.update(change)
                        else:
                            row["summary_models"][fixtures.ALPHA].update(change)
                result = self.fetch()
                self.assertEqual({row["code"] for row in result["monitored_providers"]},
                                 {"S001-Pro", "S108-Mix"})
                self.assertEqual([row["code"] for row in result["candidate_providers"]], ["S108-Mix"])
                self.items.clear()
                self.items.update(original)

    def test_featured_group_without_selected_model_is_not_released_into_ranking(self):
        for rows in self.items.values():
            for row in rows:
                row["summary_models"].pop(fixtures.ALPHA)
        result = self.fetch()
        self.assertEqual(result["monitored_providers"], [])
        self.assertEqual(result["candidate_providers"], [])
        self.assertEqual(result["pending_metric_codes"], [])
        self.assertEqual(self.client.get_featured_providers(), DEFAULT_FEATURED_PROVIDERS)

    def test_selected_model_published_in_any_one_window_is_available_and_keeps_featured_row(self):
        self.settings["aihub_featured_providers"] = ["S108-Mix"]
        for range_key, rows in self.items.items():
            for row in rows:
                row["summary_models"].pop(fixtures.BETA, None)
            if range_key == "7d":
                for row in rows:
                    row["summary_models"][fixtures.BETA] = deepcopy(
                        row["summary_models"][fixtures.ALPHA])

        result = self.client.fetch_data(force=True, model=fixtures.BETA)

        self.assertTrue(result["success"])
        self.assertEqual(result["available_reference_models"], [fixtures.ALPHA, fixtures.BETA])
        self.assertEqual([row["code"] for row in result["all_providers"]],
                         ["S001-Pro", "S045-Pro", "S108-Mix"])
        featured = next(row for row in result["monitored_providers"] if row["code"] == "S108-Mix")
        self.assertEqual(featured["published_models"], [fixtures.ALPHA, fixtures.BETA])
        self.assertTrue(featured["featured"])
        self.assertEqual(self.client.get_featured_providers(), ["S108-Mix"])

    def test_published_models_union_all_four_windows_and_round_trip_in_snapshot_projection(self):
        for index, (range_key, rows) in enumerate(self.items.items()):
            for row in rows:
                row["summary_models"].pop(fixtures.BETA, None)
            rows[index % len(rows)]["summary_models"][fixtures.BETA] = deepcopy(
                rows[index % len(rows)]["summary_models"][fixtures.ALPHA])

        result = self.fetch()
        row = next(item for item in result["all_providers"] if item["code"] == "S001-Pro")
        scope = self.client.snapshot_scope_id()
        self.assertTrue(self.client._snapshot_cache.save(scope, result))
        projected = self.client._snapshot_cache.get(scope, fixtures.ALPHA)

        self.assertEqual(row["published_models"], [fixtures.ALPHA, fixtures.BETA])
        self.assertEqual(
            next(item for item in projected["all_providers"] if item["code"] == "S001-Pro")["published_models"],
            [fixtures.ALPHA, fixtures.BETA],
        )

    def test_top10_featured_pool_is_top_ten_plus_saved_featured(self):
        self.settings.update(aihub_candidate_pool="top10_featured", aihub_featured_providers=["S012-Pro"])
        for rows in self.items.values():
            template = deepcopy(rows[0])
            rows.clear()
            for index in range(12):
                provider = deepcopy(template)
                code = f"S{index + 1:03d}-Pro"
                provider.update(code=code, group_id=index + 1)
                provider["summary_models"][fixtures.ALPHA]["effective_multiplier"] = 0.01 + index * 0.01
                rows.append(provider)

        result = self.fetch()

        displayed = [row["code"] for row in result["monitored_providers"]]
        expected = displayed[:10] + ["S012-Pro"]
        self.assertEqual([row["code"] for row in result["candidate_providers"]], expected)
        self.assertEqual(self.client.get_featured_providers(), ["S012-Pro"])

    def test_old_cached_data_for_another_model_does_not_keep_rows_in_decision_projection(self):
        self.client.cached_data = {
            "success": True,
            "reference_model": fixtures.BETA,
            "monitored_providers": [{"code": "S999-Old", "reference_model": fixtures.BETA}],
        }
        self.settings["aihub_featured_providers"] = []
        for rows in self.items.values():
            for row in rows:
                row["summary_models"].pop(fixtures.ALPHA)

        result = self.fetch()

        self.assertEqual(result["reference_model"], fixtures.ALPHA)
        self.assertEqual(result["monitored_providers"], [])
        self.assertEqual(result["candidate_providers"], [])
        self.assertNotIn("S999-Old", result["pending_metric_codes"])

    def test_featured_offline_group_keeps_its_real_availability_and_exclusion(self):
        for rows in self.items.values():
            rows[2]["available"] = False
        result = self.fetch()
        featured = next(row for row in result["monitored_providers"] if row["code"] == "S108-Mix")
        self.assertFalse(featured["is_online"])
        self.assertEqual(featured["availability_status"], "failed")
        self.settings["aihub_excluded_providers"] = ["S108-Mix"]
        result = self.fetch()
        self.assertNotIn("S108-Mix", [row["code"] for row in result["monitored_providers"]])

    def test_featured_rows_share_sort_order_without_duplicates(self):
        for rows in self.items.values():
            rows[1]["summary_models"][fixtures.ALPHA]["success_rate"] = 0.2
        result = self.fetch()
        self.assertEqual([row["code"] for row in result["monitored_providers"]],
                         ["S001-Pro", "S108-Mix", "S045-Pro"])
        self.assertEqual([row["code"] for row in result["candidate_providers"]], ["S108-Mix", "S045-Pro"])
        self.settings["aihub_ranking"] = {"mode": "multiplier"}
        result = self.client.fetch_data(model=fixtures.ALPHA)
        self.assertEqual([row["code"] for row in result["monitored_providers"]],
                         ["S001-Pro", "S045-Pro", "S108-Mix"])
        self.assertEqual([row["code"] for row in result["candidate_providers"]], ["S045-Pro", "S108-Mix"])

    def test_save_invalidates_model_cache_and_preserves_explicit_choices(self):
        self.fetch()
        self.assertTrue(self.client._model_data_cache)
        self.assertTrue(self.client.set_featured_providers(["S045-Pro", "S045-Pro"]))
        self.assertEqual(self.client.get_featured_providers(), ["S045-Pro"])
        self.assertEqual(self.client._model_data_cache, {})
        self.assertEqual(self.client.last_fetch_time, 0)
        self.assertEqual(DEFAULT_FEATURED_PROVIDERS[0], "S108-Mix")

    def test_failed_save_keeps_existing_selection_and_cache(self):
        self.fetch()
        self.config.set.side_effect = None
        self.config.set.return_value = False
        self.assertFalse(self.client.set_featured_providers([]))
        self.assertEqual(self.client.get_featured_providers(), DEFAULT_FEATURED_PROVIDERS)
        self.assertTrue(self.client._model_data_cache)


if __name__ == "__main__":
    unittest.main()
