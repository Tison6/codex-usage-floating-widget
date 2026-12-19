"""Featured selections and candidate pools save through both AIHub dialogs."""

import copy
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QWidget

from core.aihub_client import AIHubClient, DEFAULT_FEATURED_PROVIDERS
from core.config_manager import ConfigManager
from ui.aihub_automation import AutomationSettingsDialog
from ui.square_filter_dialog import AIHubFilterDialog


def provider(code, **changes):
    return {
        "code": code, "has_success_rate": True, "success_rate": 95,
        "success_rate_str": "95.0%", "has_cache_rate": True,
        "cache_hit_val": 90, "cache_hit_rate": "90%",
        "effective_multiplier": 0.1, "rate_multiplier": 0.15,
        "detection_status": "passed", "candy_status": "correct",
        "has_codex_review": True, **changes,
    }


class AIHubFeaturedUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = ConfigManager(self.directory.name)
        self.config.config["aihub_automation"] = {"enabled": False, "mode": "observe"}
        # Reuse production preference methods without constructing network/history clients.
        self.client = AIHubClient.__new__(AIHubClient)
        self.client.config = self.config
        self.client._model_data_cache = {"previous-model": {"stale": True}}
        self.client.last_fetch_time = 123
        self.providers = [provider(code) for code in DEFAULT_FEATURED_PROVIDERS]
        self.providers.extend([provider("S002-Pro"), provider("S003-Pro", has_codex_review=False)])
        self.client.cached_data = {
            "all_providers": self.providers,
            "monitored_providers": self.providers[:2],
            "candidate_providers": self.providers[:1],
        }
        self.client.fetch_data = Mock(return_value=self.client.cached_data)
        self.client.set_selected_providers = Mock(side_effect=AssertionError("Deprecated selection setter"))
        self.client.set_auto_mode = Mock(side_effect=AssertionError("Deprecated mode setter"))
        for target, result in (
            ("requests.sessions.Session.request", AssertionError("Unexpected network request")),
            ("ui.aihub_automation.save_password", AssertionError("Unexpected credential write")),
        ):
            guard = patch(target, side_effect=result)
            guard.start()
            self.addCleanup(guard.stop)
        for target, result in (
            ("ui.aihub_automation.CCUsageSource.providers", []),
            ("ui.aihub_automation.read_password", ""),
        ):
            guard = patch(target, return_value=result)
            guard.start()
            self.addCleanup(guard.stop)

    def tearDown(self):
        for widget in self.app.topLevelWidgets():
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def reload_config(self):
        return ConfigManager(self.directory.name)

    def test_default_featured_names_are_gold_and_old_mode_controls_are_removed(self):
        dialog = AIHubFilterDialog(self.client)
        self.assertEqual(dialog.featured_providers, set(DEFAULT_FEATURED_PROVIDERS))
        self.assertEqual(dialog.candidate_pool.currentData(), "featured")
        for code in DEFAULT_FEATURED_PROVIDERS:
            self.assertTrue(dialog.provider_checkboxes[code].isChecked())
            self.assertIn("#FBBF24", dialog.provider_name_labels[code].styleSheet())
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        buttons = [button.text() for button in dialog.findChildren(QPushButton)]
        self.assertIn("精选", labels)
        self.assertFalse(any("监听" in text for text in labels))
        self.assertFalse(any("手动" in text or "自动模式" in text for text in buttons))
        checkbox = dialog.provider_checkboxes[DEFAULT_FEATURED_PROVIDERS[0]]
        checkbox.setChecked(False)
        self.assertNotIn("#FBBF24", dialog.provider_name_labels[DEFAULT_FEATURED_PROVIDERS[0]].styleSheet())
        checkbox.setChecked(True)
        self.assertIn("#FBBF24", dialog.provider_name_labels[DEFAULT_FEATURED_PROVIDERS[0]].styleSheet())

    def test_empty_and_custom_featured_preferences_come_from_client(self):
        for codes in ([], ["S002-Pro"]):
            with self.subTest(codes=codes):
                self.config.config["aihub_featured_providers"] = codes
                dialog = AIHubFilterDialog(self.client)
                self.assertEqual(dialog.featured_providers, set(codes))
                self.assertEqual({code for code, checkbox in dialog.provider_checkboxes.items()
                                  if checkbox.isChecked()}, set(codes))

    def test_both_pool_controls_read_same_config_and_default_invalid_values(self):
        for saved, expected in ((None, "featured"), ("invalid", "featured"),
                                ("featured", "featured"), ("displayed", "displayed")):
            with self.subTest(saved=saved):
                self.config.config["aihub_candidate_pool"] = saved
                for dialog in (AIHubFilterDialog(self.client), AutomationSettingsDialog(self.config)):
                    self.assertEqual(dialog.candidate_pool.currentData(), expected)
                    self.assertEqual([dialog.candidate_pool.itemText(i) for i in range(2)],
                                     ["当前显示池", "精选池"])

    def test_current_scope_uses_entire_displayed_leaderboard_and_refreshes(self):
        dialog = AIHubFilterDialog(self.client)
        dialog.provider_scope.setCurrentIndex(dialog.provider_scope.findData("current"))
        self.assertFalse(dialog.provider_row_frames[DEFAULT_FEATURED_PROVIDERS[1]].isHidden())
        self.assertTrue(dialog.provider_row_frames["S002-Pro"].isHidden())
        dialog.refresh_provider_list({"monitored_providers": [self.providers[-1]], "candidate_providers": []})
        self.assertEqual(dialog.current_page_set, {"S003-Pro"})
        self.assertFalse(dialog.provider_row_frames["S003-Pro"].isHidden())
        self.assertTrue(dialog.provider_row_frames[DEFAULT_FEATURED_PROVIDERS[0]].isHidden())

    def test_parent_displayed_snapshot_has_precedence_including_empty_list(self):
        for displayed in ([self.providers[-1]], []):
            with self.subTest(displayed=bool(displayed)):
                parent = QWidget()
                parent.relay_view = SimpleNamespace(_aihub_data={"monitored_providers": displayed})
                dialog = AIHubFilterDialog(self.client, parent)
                dialog.provider_scope.setCurrentIndex(dialog.provider_scope.findData("current"))
                self.assertEqual(dialog.current_page_set, {item["code"] for item in displayed})
                self.assertEqual(sum(not row.isHidden() for row in dialog.provider_row_frames.values()),
                                 len(displayed))

    def test_scopes_and_search_limit_bulk_changes_to_visible_rows(self):
        self.config.config["aihub_featured_providers"] = []
        dialog = AIHubFilterDialog(self.client)
        dialog.provider_exclude_checkboxes["S002-Pro"].setChecked(True)
        dialog.provider_scope.setCurrentIndex(dialog.provider_scope.findData("excluded"))
        dialog.toggle_all(True)
        self.assertEqual(dialog.featured_providers, {"S002-Pro"})
        self.assertTrue(dialog.provider_exclude_checkboxes["S002-Pro"].isChecked())
        dialog.provider_scope.setCurrentIndex(dialog.provider_scope.findData("reviewed"))
        self.assertTrue(dialog.provider_row_frames["S003-Pro"].isHidden())
        dialog.search_input.setText("108")
        dialog.toggle_all(True)
        self.assertEqual(dialog.featured_providers, {"S002-Pro", "S108-Mix"})
        dialog.toggle_all(False)
        self.assertEqual(dialog.featured_providers, {"S002-Pro"})

    def test_numeric_filters_keep_thresholds_and_preserve_hidden_selections(self):
        dialog = AIHubFilterDialog(self.client)
        dialog.search_input.setText("S002")
        dialog.apply_numeric_filter()
        self.assertIn("S002-Pro", dialog.featured_providers)
        self.assertTrue(set(DEFAULT_FEATURED_PROVIDERS).issubset(dialog.featured_providers))
        dialog.edit_min_sr.setText("96")
        dialog.apply_numeric_filter()
        self.assertNotIn("S002-Pro", dialog.featured_providers)
        dialog.edit_min_sr.setText("80")
        dialog.provider_data_map["S002-Pro"]["effective_multiplier"] = 0.25
        dialog.apply_numeric_filter()
        self.assertNotIn("S002-Pro", dialog.featured_providers)
        dialog.edit_max_eff.setText("0.30")
        dialog.apply_numeric_filter()
        self.assertIn("S002-Pro", dialog.featured_providers)

    def test_refresh_preserves_unsaved_selections_exclusions_and_new_featured_codes(self):
        self.config.config["aihub_featured_providers"] = ["S777-Pro"]
        dialog = AIHubFilterDialog(self.client)
        dialog.provider_checkboxes["S002-Pro"].setChecked(True)
        dialog.provider_exclude_checkboxes["S002-Pro"].setChecked(True)
        dialog.refresh_provider_list({
            "all_providers": [provider("S777-Pro"), provider("S003-Pro", has_codex_review=True)],
        })
        self.assertEqual(dialog.featured_providers, {"S777-Pro", "S002-Pro"})
        self.assertTrue(dialog.provider_checkboxes["S777-Pro"].isChecked())
        self.assertTrue(dialog.provider_exclude_checkboxes["S002-Pro"].isChecked())
        self.assertTrue(dialog.provider_data_map["S003-Pro"]["has_codex_review"])
        self.assertEqual(list(dialog.provider_checkboxes)[:6], [item["code"] for item in
                         sorted(self.providers, key=lambda item: item["code"].casefold())])

    def test_default_preset_restores_four_featured_without_changing_exclusions(self):
        self.config.config["aihub_featured_providers"] = ["S002-Pro"]
        dialog = AIHubFilterDialog(self.client)
        dialog.provider_exclude_checkboxes["S108-Mix"].setChecked(True)
        dialog.apply_good_preset()
        self.assertEqual(dialog.featured_providers, set(DEFAULT_FEATURED_PROVIDERS))
        self.assertTrue(dialog.provider_exclude_checkboxes["S108-Mix"].isChecked())
        self.assertIn("#FBBF24", dialog.provider_name_labels["S108-Mix"].styleSheet())

    def test_filter_save_commits_preferences_once_invalidates_cache_and_refreshes(self):
        self.config.config.update(aihub_featured_providers=["S777-Pro"],
                                  aihub_excluded_providers=["S888-Pro"],
                                  aihub_auto_mode=False, aihub_selected_providers=["legacy"])
        dialog = AIHubFilterDialog(self.client)
        dialog.provider_checkboxes["S002-Pro"].setChecked(True)
        dialog.provider_exclude_checkboxes["S003-Pro"].setChecked(True)
        dialog.candidate_pool.setCurrentIndex(dialog.candidate_pool.findData("displayed"))
        saved = Mock()
        dialog.filters_changed.connect(saved)
        with patch.object(self.config, "save_config", wraps=self.config.save_config) as commit:
            dialog.save_and_apply()
        commit.assert_called_once_with()
        result = self.reload_config()
        self.assertEqual(result.get("aihub_featured_providers"), ["S002-Pro", "S777-Pro"])
        self.assertEqual(result.get("aihub_excluded_providers"), ["S003-Pro", "S888-Pro"])
        self.assertEqual(result.get("aihub_candidate_pool"), "displayed")
        self.assertEqual(result.get("aihub_selected_providers"), ["legacy"])
        self.assertFalse(result.get("aihub_auto_mode"))
        self.assertEqual(self.client._model_data_cache, {})
        self.assertEqual(self.client.last_fetch_time, 0)
        self.client.fetch_data.assert_not_called()
        saved.assert_called_once_with()
        self.client.set_selected_providers.assert_not_called()
        self.client.set_auto_mode.assert_not_called()

    def test_filter_failed_save_rolls_back_all_preferences_and_allows_retry(self):
        self.config.set("aihub_candidate_pool", "featured")
        before = copy.deepcopy(self.config.config)
        dialog = AIHubFilterDialog(self.client)
        dialog.provider_checkboxes["S002-Pro"].setChecked(True)
        dialog.provider_exclude_checkboxes["S003-Pro"].setChecked(True)
        dialog.candidate_pool.setCurrentIndex(dialog.candidate_pool.findData("displayed"))
        saved = Mock()
        dialog.filters_changed.connect(saved)
        with patch.object(self.config, "save_config", return_value=False), patch.object(dialog, "close") as close:
            dialog.save_and_apply()
        self.assertEqual(self.config.config, before)
        self.assertEqual(self.reload_config().config, before)
        self.assertIn("未能保存", dialog.save_message.text())
        self.assertIn("S002-Pro", dialog.featured_providers)
        self.assertTrue(self.client._model_data_cache)
        saved.assert_not_called()
        close.assert_not_called()
        self.client.fetch_data.assert_not_called()
        dialog.save_and_apply()
        self.assertEqual(dialog.save_message.text(), "")
        self.assertEqual(self.reload_config().get("aihub_candidate_pool"), "displayed")
        saved.assert_called_once_with()

    def test_featured_setter_failure_restores_config_and_preserves_editing(self):
        before = copy.deepcopy(self.config.config)
        dialog = AIHubFilterDialog(self.client)
        dialog.candidate_pool.setCurrentIndex(dialog.candidate_pool.findData("displayed"))
        with patch.object(self.client, "set_featured_providers", return_value=False), \
                patch.object(dialog, "close") as close:
            dialog.save_and_apply()
        self.assertEqual(self.config.config, before)
        self.assertIn("未能保存", dialog.save_message.text())
        self.client.fetch_data.assert_not_called()
        close.assert_not_called()

    def test_filter_cancel_does_not_save_or_refresh(self):
        before = copy.deepcopy(self.config.config)
        dialog = AIHubFilterDialog(self.client)
        dialog.toggle_all(False)
        dialog.candidate_pool.setCurrentIndex(dialog.candidate_pool.findData("displayed"))
        with patch.object(self.config, "save_config") as commit:
            dialog.reject()
        commit.assert_not_called()
        self.client.fetch_data.assert_not_called()
        self.assertEqual(self.config.config, before)

    def test_settings_pool_saves_with_other_settings_and_filter_reads_it(self):
        dialog = AutomationSettingsDialog(self.config)
        dialog.candidate_pool.setCurrentIndex(dialog.candidate_pool.findData("displayed"))
        dialog.spins["high_frequency_count"].setValue(37)
        saved = Mock()
        dialog.saved.connect(saved)
        with patch.object(self.config, "save_config", wraps=self.config.save_config) as commit:
            dialog.save()
        commit.assert_called_once_with()
        saved.assert_called_once_with()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        result = self.reload_config()
        self.assertEqual(result.get("aihub_candidate_pool"), "displayed")
        saved_settings = result.get("aihub_automation")
        self.assertEqual(saved_settings["high_frequency_count"], 37)
        self.assertEqual(saved_settings["high_interval_minutes"], dialog.spins["high_interval_minutes"].value())
        self.assertEqual(AIHubFilterDialog(self.client).candidate_pool.currentData(), "displayed")

    def test_settings_failed_save_restores_pool_and_other_settings_with_or_without_old_key(self):
        for original_pool in (None, "displayed"):
            with self.subTest(original_pool=original_pool):
                self.config.config.pop("aihub_candidate_pool", None)
                if original_pool is not None:
                    self.config.config["aihub_candidate_pool"] = original_pool
                self.config.save_config()
                before = copy.deepcopy(self.config.config)
                dialog = AutomationSettingsDialog(self.config)
                dialog.candidate_pool.setCurrentIndex(dialog.candidate_pool.findData("featured"))
                dialog.spins["high_frequency_count"].setValue(37)
                saved = Mock()
                dialog.saved.connect(saved)
                with patch.object(self.config, "save_config", return_value=False):
                    dialog.save()
                self.assertEqual(self.config.config, before)
                self.assertEqual(self.reload_config().config, before)
                self.assertIn("未能保存", dialog.message.text())
                self.assertNotEqual(dialog.result(), QDialog.Accepted)
                saved.assert_not_called()

    def test_settings_cancel_does_not_save_candidate_pool(self):
        before = copy.deepcopy(self.config.config)
        dialog = AutomationSettingsDialog(self.config)
        dialog.candidate_pool.setCurrentIndex(dialog.candidate_pool.findData("displayed"))
        with patch.object(self.config, "save_config") as commit:
            dialog.reject()
        commit.assert_not_called()
        self.assertEqual(self.config.config, before)


if __name__ == "__main__":
    unittest.main()
