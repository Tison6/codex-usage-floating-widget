"""Batch commits merge events and retain a bounded retry queue on write failure."""

from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from core.aihub_client import AIHubClient


class HistoryBatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = AIHubClient(cache_dir=str(Path(directory.name) / "cache"))
        self.addCleanup(self.client.session.close)

    def test_one_commit_merges_model_and_candy_for_same_event(self):
        self.client._history_upsert("Example", {"t": 123, "det": "passed"})
        self.client._history_upsert("Example", {"t": 123, "candy": "correct"})
        self.client._save_metrics_history()
        rows = self.client._history_load("Example")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["det"], "passed")
        self.assertEqual(rows[0]["candy"], "correct")
        self.assertFalse(self.client._pending_history)

    def test_locked_database_retries_without_falling_back_to_old_json(self):
        self.client._history_upsert("Example", {"t": 123, "det": "passed"})
        with patch("core.aihub_client.sqlite3.connect", side_effect=sqlite3.OperationalError("locked")):
            self.client._save_metrics_history()
        self.assertTrue(self.client._history_db_enabled)
        self.assertEqual(len(self.client._pending_history), 1)
        self.client._save_metrics_history()
        self.assertFalse(self.client._pending_history)
        self.assertEqual(len(self.client._history_load("Example")), 1)

    def test_deleted_history_is_not_restored_from_legacy_json(self):
        with closing(sqlite3.connect(self.client.metrics_history_db)) as connection, connection:
            connection.execute("DELETE FROM history_metadata")
        Path(self.client.metrics_history_file).write_text(
            json.dumps({"Example": [{"t": 123, "det": "passed"}]}), encoding="utf-8")
        self.assertTrue(self.client._init_history_db())
        self.assertEqual(len(self.client._history_load("Example")), 1)
        with closing(sqlite3.connect(self.client.metrics_history_db)) as connection, connection:
            connection.execute("DELETE FROM metrics_history")
        self.assertTrue(self.client._init_history_db())
        self.assertEqual(self.client._history_load("Example"), [])

    def test_failed_import_can_be_retried(self):
        with closing(sqlite3.connect(self.client.metrics_history_db)) as connection, connection:
            connection.execute("DELETE FROM history_metadata")
        Path(self.client.metrics_history_file).write_text(
            json.dumps({"Example": [{"t": "invalid"}]}), encoding="utf-8")
        self.assertFalse(self.client._init_history_db())
        with closing(sqlite3.connect(self.client.metrics_history_db)) as connection, connection:
            self.assertFalse(connection.execute("SELECT 1 FROM history_metadata").fetchone())
        Path(self.client.metrics_history_file).write_text(
            json.dumps({"Example": [{"t": 123}]}), encoding="utf-8")
        self.assertTrue(self.client._init_history_db())
        self.assertEqual(len(self.client._history_load("Example")), 1)

    def test_failed_query_save_remains_readable_and_retries(self):
        stamp = int(time.time()) // 300 * 300
        with patch("core.aihub_client.sqlite3.connect", side_effect=sqlite3.OperationalError("locked")):
            self.client._record_query_observations(["Example"], stamp)
            self.assertEqual(self.client._load_query_observations("Example", stamp), [stamp])
        self.assertIn("待保存查询记录 1 条", self.client.history_warning)
        self.client._save_metrics_history()
        self.assertIn("查询记录暂未保存", self.client.history_warning)
        self.client._record_query_observations([], stamp + 1)
        self.assertFalse(self.client._pending_observations)
        self.assertEqual(self.client.history_warning, "")
        self.assertEqual(self.client._load_query_observations("Example", stamp), [stamp])

    def test_query_retry_queue_is_bounded_and_reports_overflow(self):
        stamp = int(time.time())
        with patch("core.aihub_client.sqlite3.connect", side_effect=sqlite3.OperationalError("locked")):
            self.client._record_query_observations([f"Provider{i}" for i in range(5010)], stamp)
        self.assertEqual(len(self.client._pending_observations), 5000)
        self.assertIn("部分旧查询记录未保存", self.client.history_warning)
        self.client._record_query_observations([], stamp + 1)
        self.assertIn("部分旧查询记录未保存", self.client.history_warning)

    def test_read_failure_is_distinct_from_no_sample_and_recovers(self):
        stamp = int(time.time())
        self.client._record_query_observations(["Example"], stamp)
        with patch("core.aihub_client.sqlite3.connect", side_effect=sqlite3.OperationalError("locked")):
            failed = self.client.get_provider_timeline_data("Example", days=1)
        past = [s for s in failed["daily_rows"][0]["slots"] if not s["is_future"]]
        self.assertTrue(past)
        self.assertTrue(all(s["det_status"] == "unavailable" for s in past))
        self.assertTrue(failed["history_warning"])
        recovered = self.client.get_provider_timeline_data("Example", days=1)
        self.assertFalse(recovered["history_warning"])
        self.assertTrue(any(s["was_queried"] for s in recovered["daily_rows"][0]["slots"]))

    def test_local_timeline_does_not_wait_for_remote_images_or_metric_refresh(self):
        self.client.cached_data = {"all_providers": [{"code": "Example", "group_id": 1,
                                                    "detections_enabled": True}]}
        with patch.object(self.client, "_load_image_verification_history", side_effect=AssertionError("network")):
            with self.client._fetch_lock:
                self.client.get_provider_timeline_data("Example", days=1)

    def test_new_samples_added_during_commit_remain_readable_and_queued(self):
        self.client._history_upsert("Example", {"t": 123, "det": "passed"})
        original = self.client._encode_history_payload
        injected = False

        def encode(record):
            nonlocal injected
            if not injected:
                injected = True
                self.client._history_upsert("Example", {"t": 123, "candy": "correct"})
                self.client._history_upsert("Other", {"t": 456, "det": "passed"})
            return original(record)

        with patch.object(self.client, "_encode_history_payload", side_effect=encode):
            self.client._save_metrics_history()
        self.assertEqual(len(self.client._pending_history), 2)
        self.assertEqual(self.client._history_load("Example")[0]["candy"], "correct")
        self.client._save_metrics_history()
        self.assertFalse(self.client._pending_history)
        self.assertEqual(self.client._history_load("Example")[0]["det"], "passed")
        self.assertEqual(len(self.client._history_load("Other")), 1)
