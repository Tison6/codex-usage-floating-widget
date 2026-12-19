"""Isolated public market cache tests. Every HTTP operation is mocked."""

from copy import deepcopy
import json
import time
import unittest
from unittest.mock import Mock, patch

from core.aihub_client import AIHubClient, select_input_price
from core.aihub_snapshot_cache import MAX_SNAPSHOTS
from tests import test_aihub_reference_model as fixtures


class SnapshotCacheTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ReferenceModelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.client = fixture.client
        self.client.email = "cache-account@example.invalid"

    def fetch(self, model=fixtures.ALPHA, **kwargs):
        return self.client.fetch_data(force=True, model=model, **kwargs)

    def restart(self, email="cache-account@example.invalid"):
        client = AIHubClient(cache_dir=self.client.cache_dir, email=email)
        self.addCleanup(client.session.close)
        client.ensure_authenticated = Mock(return_value=False)
        client.session.request = Mock(side_effect=AssertionError("real networking prohibited"))
        client.session.get = Mock(side_effect=ConnectionError("offline"))
        return client

    def test_restart_first_failed_read_restores_last_good_with_original_time(self):
        good = self.fetch()
        path = self.client._snapshot_cache.path_for(self.client.snapshot_scope_id())
        before = path.read_bytes()
        restarted = self.restart()
        result = restarted.fetch_data(model=fixtures.ALPHA)
        self.assertFalse(result["success"])
        self.assertTrue(result["stale"])
        self.assertEqual(result["fetched_at"], good["fetched_at"])
        self.assertEqual(result["updated_at"], good["updated_at"])
        self.assertEqual(result["all_providers"], good["all_providers"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(restarted.last_fetch_time, good["fetched_at"])
        restarted.session.request.assert_not_called()

    def test_incomplete_and_failed_reads_never_replace_good_file(self):
        good = self.fetch()
        path = self.client._snapshot_cache.path_for(self.client.snapshot_scope_id())
        before = path.read_bytes()
        for failed in ({"6h"}, set(fixtures.RANGES)):
            self.fixture.failed_ranges = failed
            result = self.fetch()
            self.assertFalse(result["success"])
            self.assertTrue(result["stale"])
            self.assertEqual(result["fetched_at"], good["fetched_at"])
            self.assertEqual(path.read_bytes(), before)

    def test_first_incomplete_response_does_not_create_last_good(self):
        self.fixture.failed_ranges = {"7d"}
        result = self.fetch()
        self.assertTrue(result["success"])
        self.assertEqual(result["missing_ranges"], ["7d"])
        self.assertIsNone(self.client.get_local_snapshot(fixtures.ALPHA))
        self.assertFalse(self.client._snapshot_cache.path_for(self.client.snapshot_scope_id()).exists())

    def test_successful_complete_response_atomically_replaces_sample(self):
        self.fetch()
        self.fixture.items["1h"][0]["summary_models"][fixtures.ALPHA]["tps"] = 42.123456789
        fresh = self.fetch()
        restarted = self.restart()
        self.assertEqual(restarted.get_local_snapshot(fixtures.ALPHA)["all_providers"][0]["tps_by_range"]["1h"],
                         42.123456789)
        self.assertEqual(restarted.get_local_snapshot(fixtures.ALPHA)["fetched_at"], fresh["fetched_at"])

    def test_read_interfaces_are_detached_stale_and_never_authenticate(self):
        good = self.fetch()
        self.fetch(fixtures.BETA)
        restarted = self.restart()
        before_files = {p.name: p.read_bytes() for p in restarted._snapshot_cache.directory.glob("*")}
        local = restarted.get_local_snapshot(" " + fixtures.ALPHA + " ")
        self.assertFalse(local["success"])
        self.assertTrue(local["stale"])
        self.assertEqual(local["fetched_at"], good["fetched_at"])
        local["all_providers"][0]["tps_by_range"]["1h"] = -1
        self.assertEqual(restarted.get_local_snapshot(fixtures.ALPHA)["all_providers"][0]["tps_by_range"]["1h"], 10)
        snapshots = restarted.list_local_snapshots()
        self.assertEqual({item["reference_model"] for item in snapshots}, {fixtures.ALPHA, fixtures.BETA})
        self.assertTrue(all(item["stale"] and not item["success"] for item in snapshots))
        self.assertIsNone(restarted.get_local_snapshot())
        self.assertIsNone(restarted.cached_data)
        restarted.ensure_authenticated.assert_not_called()
        restarted.session.get.assert_not_called()
        restarted.session.request.assert_not_called()
        self.assertEqual(before_files, {p.name: p.read_bytes() for p in restarted._snapshot_cache.directory.glob("*")})

    def test_accounts_models_and_services_are_isolated_and_mirrors_unified(self):
        alpha = self.fetch()
        self.fetch(fixtures.BETA)
        original_scope = self.client.snapshot_scope_id()
        self.assertRegex(original_scope, r"^[0-9a-f]{64}$")
        self.client.BASE_URL = "https://aihub.top"
        self.client.PROVIDERS_URL = "https://aihub.top/api/v2/public/providers"
        self.assertEqual(self.client.snapshot_scope_id(), original_scope)
        self.assertIsNotNone(self.client.get_local_snapshot(fixtures.BETA))
        self.client.email = "another@example.invalid"
        self.assertNotEqual(self.client.snapshot_scope_id(), original_scope)
        self.assertEqual(self.client.list_local_snapshots(), [])
        self.assertIsNone(self.client.get_local_snapshot(fixtures.ALPHA))
        self.fixture.failed_ranges = set(fixtures.RANGES)
        failed = self.client.fetch_data(model=fixtures.ALPHA)
        self.assertFalse(failed["stale"])
        self.assertEqual(failed["all_providers"], [])
        self.client.email = "cache-account@example.invalid"
        self.assertEqual(self.client.get_local_snapshot(fixtures.ALPHA)["fetched_at"], alpha["fetched_at"])
        self.client.PROVIDERS_URL = "https://another.example.invalid/api/v2/public/providers"
        self.assertEqual(self.client.list_local_snapshots(), [])

    def test_memory_ttl_does_not_reuse_old_account_or_old_login_token(self):
        self.fetch()
        self.client.access_token = "placeholder"
        self.client.token_expiry = 10**12
        self.client.session.headers["Authorization"] = "Bearer old-account-token"
        self.client.email = "new-account@example.invalid"
        self.fixture.failed_ranges = set(fixtures.RANGES)
        result = self.client.fetch_data(model=fixtures.ALPHA)
        self.assertFalse(result["success"])
        self.assertFalse(result["stale"])
        self.assertIsNone(self.client.access_token)
        self.assertNotIn("Authorization", self.client.session.headers)
        self.assertEqual(result["all_providers"], [])

    def test_late_identity_change_is_discarded_before_persist_or_history(self):
        self.client._sync_snapshot_scope()
        old_scope = self.client.snapshot_scope_id()
        get = self.fixture.get

        def change_identity(url, **kwargs):
            self.client.email = "changed-midflight@example.invalid"
            return get(url, **kwargs)

        self.client.session.get.side_effect = change_identity
        with patch.object(self.client, "_history_upsert") as history, patch.object(self.client, "_record_query_observations") as observations:
            result = self.fetch()
        self.assertFalse(result["success"])
        self.assertEqual(result["all_providers"], [])
        self.assertIn("身份已变化", result["error"])
        history.assert_not_called()
        observations.assert_not_called()
        self.assertFalse(self.client._snapshot_cache.path_for(old_scope).exists())
        self.assertFalse(self.client._snapshot_cache.path_for(self.client.snapshot_scope_id()).exists())

    def test_corrupt_oversize_wrong_version_and_wrong_scope_are_observable(self):
        self.fetch()
        restarted = self.restart()
        path = restarted._snapshot_cache.path_for(restarted.snapshot_scope_id())
        valid = json.loads(path.read_text(encoding="utf-8"))
        mutations = [b"broken JSON", b"[1]", b"{" * (restarted._snapshot_cache.max_bytes + 1)]
        for key, value in (("schema_version", 999), ("scope", "0" * 64), ("snapshots", ["invalid"])):
            mutation = deepcopy(valid)
            mutation[key] = value
            mutations.append(json.dumps(mutation).encode("utf-8"))
        for raw in mutations:
            with self.subTest(size=len(raw)):
                path.write_bytes(raw)
                self.assertIsNone(restarted.get_local_snapshot(fixtures.ALPHA))
                self.assertIn("读取失败", restarted.snapshot_warning)
        result = restarted.fetch_data(model=fixtures.ALPHA)
        self.assertFalse(result["success"])
        self.assertIn("读取失败", result["snapshot_warning"])

    def test_public_allowlist_drops_credentials_and_url_secrets(self):
        good = self.fetch()
        injected = deepcopy(good)
        injected.update(email="PRIVATE_EMAIL", access_token="placeholder", config={"password": "placeholder"})
        for name in ("all_providers", "monitored_providers", "top_groups", "candidate_providers"):
            for row in injected[name]:
                row.update(password="placeholder", account={"email": "PRIVATE_EMAIL"},
                           image_url="https://aihub.dog/image.png?token=PRIVATE_TOKEN")
                row["metric_semantics"]["access_token"] = "PRIVATE_TOKEN"
        self.assertTrue(self.client._snapshot_cache.save(self.client.snapshot_scope_id(), injected))
        raw = self.client._snapshot_cache.path_for(self.client.snapshot_scope_id()).read_text(encoding="utf-8")
        for secret in ("PRIVATE_EMAIL", "PRIVATE_TOKEN", "placeholder", self.client.email):
            self.assertNotIn(secret, raw)
        self.assertIn("https://aihub.dog/image.png", raw)

    def test_atomic_write_failure_keeps_previous_bytes_and_refresh_succeeds(self):
        self.fetch()
        path = self.client._snapshot_cache.path_for(self.client.snapshot_scope_id())
        before = path.read_bytes()
        with patch("core.aihub_snapshot_cache.os.replace", side_effect=OSError("private OS details")):
            result = self.fetch()
        self.assertTrue(result["success"])
        self.assertIn("保存失败", result["snapshot_warning"])
        self.assertNotIn("private OS details", result["snapshot_warning"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_collection_is_limited_to_32_models(self):
        sample = self.fetch()
        for index in range(35):
            model = f"model-{index}"
            result = deepcopy(sample)
            result["reference_model"] = model
            result["provenance"]["reference_model"] = model
            result["fetched_at"] += index + 1
            for name in ("all_providers", "monitored_providers", "top_groups", "candidate_providers"):
                for row in result[name]:
                    row["reference_model"] = model
            self.assertTrue(self.client._snapshot_cache.save(self.client.snapshot_scope_id(), result))
        restarted = self.restart()
        self.assertEqual(len(restarted.list_local_snapshots()), MAX_SNAPSHOTS)
        self.assertIsNone(restarted.get_local_snapshot("model-0"))
        self.assertIsNotNone(restarted.get_local_snapshot("model-34"))

    def test_local_and_incomplete_snapshots_are_rejected_by_existing_automation_guard(self):
        from core.aihub_automation import AutomationEngine
        self.fetch()
        local = self.client.get_local_snapshot(fixtures.ALPHA)
        self.assertEqual(AutomationEngine._snapshot_issue(local, time.time()), "供应商列表读取失败")
        self.fixture.failed_ranges = {"7d"}
        partial = self.fetch(fixtures.BETA)
        self.assertTrue(partial["success"])
        self.assertIn("指标暂缺", AutomationEngine._snapshot_issue(partial, time.time()))

    def test_valid_refresh_repairs_corruption_without_hiding_read_warning(self):
        self.fetch()
        path = self.client._snapshot_cache.path_for(self.client.snapshot_scope_id())
        path.write_bytes(b"broken")
        result = self.fetch()
        self.assertTrue(result["success"])
        self.assertIn("读取失败", result["snapshot_warning"])
        self.assertIsNotNone(self.restart().get_local_snapshot(fixtures.ALPHA))

    def test_oversize_write_does_not_destroy_existing_snapshot(self):
        self.fetch()
        path = self.client._snapshot_cache.path_for(self.client.snapshot_scope_id())
        before = path.read_bytes()
        self.client._snapshot_cache.max_bytes = len(before) + 100
        self.fixture.items["1h"][0]["public_detail"] = "large public detail " * 500
        result = self.fetch()
        self.assertTrue(result["success"])
        self.assertIn("保存失败", result["snapshot_warning"])
        self.assertEqual(path.read_bytes(), before)

    def test_token_only_identity_is_hashed_and_not_shared_between_tokens(self):
        self.client.email = None
        self.client.access_token = "example"
        self.client.token_expiry = time.time() + 3600
        self.fetch()
        scope = self.client.snapshot_scope_id()
        self.client.access_token = "placeholder"
        self.assertNotEqual(scope, self.client.snapshot_scope_id())
        self.assertEqual(self.client.list_local_snapshots(), [])
        self.fixture.failed_ranges = set(fixtures.RANGES)
        self.assertFalse(self.client.fetch_data(model=fixtures.ALPHA)["stale"])

    def test_logout_drops_previous_account_token_and_snapshot(self):
        self.fetch()
        self.client.access_token = "placeholder"
        self.client.token_expiry = time.time() + 3600
        self.client.email = None
        self.fixture.failed_ranges = set(fixtures.RANGES)
        result = self.client.fetch_data(model=fixtures.ALPHA)
        self.assertIsNone(self.client.access_token)
        self.assertFalse(result["stale"])
        self.assertEqual(result["all_providers"], [])

    def test_identity_change_during_save_never_publishes_late_result(self):
        save = self.client._snapshot_cache.save

        def change_after_save(scope, result):
            saved = save(scope, result)
            self.client.email = "late-account@example.invalid"
            return saved

        with patch.object(self.client._snapshot_cache, "save", side_effect=change_after_save):
            result = self.fetch()
        self.assertFalse(result["success"])
        self.assertIn("身份已变化", result["error"])
        self.assertIsNone(self.client.cached_data)
        self.assertEqual(self.client.list_local_snapshots(), [])

    def test_research_metrics_preserve_precision_unknowns_and_honest_sources(self):
        for index, key in enumerate(fixtures.RANGES):
            summary = self.fixture.items[key][0]["summary_models"][fixtures.ALPHA]
            summary.update(success_rate=0.987654321 - index / 1000,
                           effective_multiplier=0.123456789 + index,
                           effective_input_price_per_million=0.234567891 + index,
                           sample_count=37 + index, user_latency_ms=123.456789 + index)
            summary["range_cache"]["cache_hit_rate"] = 0.876543219 - index / 1000
        row = self.fetch()["all_providers"][0]
        for index, key in enumerate(fixtures.RANGES):
            self.assertEqual(row["cache_hit_rate_by_range"][key], (0.876543219 - index / 1000) * 100)
            self.assertEqual(row["success_rate_by_range"][key], (0.987654321 - index / 1000) * 100)
            self.assertEqual(row["effective_multiplier_by_range"][key], 0.123456789 + index)
            self.assertEqual(row["effective_input_price_by_range"][key], 0.234567891 + index)
            self.assertEqual(row["sample_count_by_range"][key], 37 + index)
            self.assertEqual(row["ttft_ms_by_range"][key], 123.456789 + index)
            self.assertEqual(row["ttft_ms_by_range"][key], row["average_duration_ms_by_range"][key])
            self.assertIsNone(row["report_ratio_by_range"][key])
        self.assertIsNone(row["metric_semantics"]["effective_input_price_by_range"]["currency"])
        self.assertEqual(row, self.restart().get_local_snapshot(fixtures.ALPHA)["all_providers"][0])

    def test_probe_and_window_multipliers_round_trip_and_legacy_snapshot_still_loads(self):
        self.fixture.items["6h"][0].update(probe_success_rate_6h=0, rate_multiplier=0.23)
        result = self.fetch()
        row = self.restart().get_local_snapshot(fixtures.ALPHA)["all_providers"][0]
        self.assertEqual(row["group_probe_success_rate_6h"], 0)
        self.assertFalse(row["success_rate_6h_uses_group_probe"])
        self.assertEqual(row["rate_multiplier_by_range"]["6h"], 0.23)

        for name in ("all_providers", "monitored_providers", "top_groups", "candidate_providers"):
            for item in result.get(name, []):
                for field in ("group_probe_success_rate_6h", "success_rate_6h_uses_group_probe",
                              "rate_multiplier_by_range", "effective_input_price_by_range"):
                    item.pop(field, None)
        self.assertTrue(self.client._snapshot_cache.save(self.client.snapshot_scope_id(), result))
        old_row = self.restart().get_local_snapshot(fixtures.ALPHA)["all_providers"][0]
        self.assertNotIn("group_probe_success_rate_6h", old_row)
        self.assertEqual(select_input_price(old_row), (0.30, "1h", "site"))

    def test_missing_samples_and_zero_values_remain_distinct(self):
        self.fixture.items["1h"][0]["summary_models"][fixtures.ALPHA] = {}
        self.fixture.items["6h"][0]["summary_models"][fixtures.ALPHA].update(
            sample_count=0, user_latency_ms=0, effective_input_price_per_million=0)
        row = self.fetch()["all_providers"][0]
        self.assertIsNone(row["sample_count_by_range"]["1h"])
        self.assertIsNone(row["ttft_ms_by_range"]["1h"])
        self.assertEqual(row["sample_count_by_range"]["6h"], 0)
        self.assertEqual(row["ttft_ms_by_range"]["6h"], 0)
        self.assertEqual(row["effective_input_price_by_range"]["6h"], 0)


if __name__ == "__main__":
    unittest.main()
