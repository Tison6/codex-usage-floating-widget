"""Shared drawings survive partial writes, retention and legacy migration."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from core.aihub_automation import AutomationStore, options
from core.history_storage import HistoryStorage, StorageError


class IQAssetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.path = root / "iq.db"
        self.store = AutomationStore(self.path)
        self.storage = HistoryStorage(root / "metrics.db", root / "gpu.db", self.path)
        self.now = 1800000000
        self.old = self.now - 40 * 86400
        self.settings = options({"aihub_automation": {"daily_test_limit": 0, "daily_budget_usd": 0}})
        self.drawing = "<svg>" + "drawing" * 200 + "</svg>"
        self.answer = {"task": {"svg": self.drawing, "raw_output": self.drawing}}

    def record(self, answer=None):
        test_id = self.store.reserve("scope", 1, self.settings, "question", {}, self.old)
        self.store.finish(test_id, "passed", json.dumps(answer or self.answer), "verdict", self.old + 1)
        return test_id

    def asset_counts(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return tuple(connection.execute("SELECT count(*) FROM " + table).fetchone()[0]
                         for table in ("iq_assets", "iq_asset_refs"))

    def test_deduplicates_across_fields_records_and_full_reads(self):
        first, second = self.record(), self.record()
        self.assertEqual(self.asset_counts(), (1, 4))
        for test_id in (first, second):
            self.assertEqual(json.loads(self.store.record("scope", test_id)["answer"]), self.answer)
        with closing(sqlite3.connect(self.path)) as connection:
            compact = connection.execute("SELECT answer FROM tests WHERE id=?", (first,)).fetchone()[0]
        self.assertNotIn(self.drawing, compact)

    def test_partial_then_finish_replaces_refs_and_removes_old_asset(self):
        test_id = self.store.reserve("scope", 1, self.settings, "question", {}, self.old)
        self.store.save_partial(test_id, self.answer)
        self.assertEqual(self.asset_counts(), (1, 2))
        final = {"task": {"svg": self.drawing + "changed"}}
        self.store.finish(test_id, "passed", json.dumps(final), "verdict", self.old + 1)
        self.assertEqual(self.asset_counts(), (1, 1))
        self.store.save_partial(test_id, self.answer)
        self.assertEqual(json.loads(self.store.record("scope", test_id)["answer"]), final)

    def test_retention_preserves_shared_pinned_asset_then_reclaims_once(self):
        old, pinned = self.record(), self.record()
        self.store.pin_record("scope", pinned, True)
        preview = self.storage.preview("iq", 30, self.now)
        self.storage.clean(preview, threading.Event())
        self.assertEqual(self.asset_counts(), (1, 2))
        self.assertIsNone(self.store.record("scope", old)["answer"])
        self.assertEqual(json.loads(self.store.record("scope", pinned)["answer"]), self.answer)
        self.store.pin_record("scope", pinned, False)
        preview = self.storage.preview("iq", 30, self.now)
        self.assertGreaterEqual(preview["payload_bytes"], len(self.drawing.encode()))
        self.storage.clean(preview, threading.Event())
        self.assertEqual(self.asset_counts(), (0, 0))

    def test_automatic_retention_keeps_manual_record_and_shared_drawing(self):
        automatic = self.record()
        manual = self.store.reserve("scope", 1, self.settings, "question", {}, self.old, manual=True)
        self.store.finish(manual, "passed", json.dumps(self.answer), "verdict", self.old + 1)
        preview = self.storage.preview("iq_auto", 30, self.now)
        self.assertEqual(preview["count"], 1)
        self.storage.clean(preview, threading.Event())
        self.assertIsNone(self.store.record("scope", automatic)["answer"])
        self.assertEqual(json.loads(self.store.record("scope", manual)["answer"]), self.answer)
        self.assertEqual(self.asset_counts(), (1, 2))
        self.assertEqual(self.storage.preview("iq_manual", 90, self.now)["count"], 0)
        preview = self.storage.preview("iq_manual", 30, self.now)
        self.assertEqual(preview["count"], 1)
        self.storage.clean(preview, threading.Event())
        self.assertEqual(self.asset_counts(), (0, 0))

    def test_switching_record_source_invalidates_cleanup_preview(self):
        record = self.record()
        preview = self.storage.preview("iq_auto", 30, self.now)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE tests SET manual=1 WHERE id=?", (record,))
        with self.assertRaisesRegex(StorageError, "已变化"):
            self.storage.clean(preview, threading.Event())
        self.assertEqual(self.asset_counts(), (1, 2))

    def test_new_shared_reference_invalidates_reclaim_preview(self):
        self.record()
        preview = self.storage.preview("iq", 30, self.now)
        pinned = self.record()
        self.store.pin_record("scope", pinned, True)
        with self.assertRaisesRegex(StorageError, "已变化"):
            self.storage.clean(preview, threading.Event())
        self.assertEqual(self.asset_counts(), (1, 4))

    def test_cancelled_retention_restores_assets_and_refs(self):
        test_id = self.record()
        preview = self.storage.preview("iq", 30, self.now)
        cancelled = threading.Event()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TRIGGER cancel_archive AFTER UPDATE OF answer ON tests "
                               "BEGIN SELECT cancel_archive(); END")
        connect = self.storage._connect

        def with_cancellation(path, write=False):
            connection = connect(path, write)
            connection.create_function("cancel_archive", 0, cancelled.set)
            return connection

        self.storage._connect = with_cancellation
        with self.assertRaises(StorageError):
            self.storage.clean(preview, cancelled)
        self.assertEqual(self.asset_counts(), (1, 2))
        self.assertEqual(json.loads(self.store.record("scope", test_id)["answer"]), self.answer)

    def test_legacy_payload_migrates_without_changing_public_answer(self):
        test_id = self.record()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE tests SET answer=?,payload_storage_version=0 WHERE id=?",
                               (json.dumps(self.answer), test_id))
            connection.execute("DELETE FROM iq_asset_refs")
            connection.execute("DELETE FROM iq_assets")
        store = AutomationStore(self.path)
        self.assertEqual(json.loads(store.record("scope", test_id)["answer"]), self.answer)
        self.assertEqual(self.asset_counts(), (1, 2))

    def test_missing_asset_reports_data_fault(self):
        test_id = self.record()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("DELETE FROM iq_assets")
        with self.assertRaisesRegex(ValueError, "图片数据缺失"):
            self.store.record("scope", test_id)


if __name__ == "__main__":
    unittest.main()
