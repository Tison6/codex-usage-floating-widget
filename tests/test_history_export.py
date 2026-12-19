"""Retiring images retains scores and portable exports use one read-only snapshot."""

from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from core.aihub_automation import AutomationStore, options
from core.aihub_quality import HISTORY_TASK_NAMES
from core.aihub_visual_review import REVIEW_VERSION
from core.history_export import export_iq_history, history_rows
from core.history_storage import HistoryStorage, StorageError


class HistoryExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "iq.db"
        self.store = AutomationStore(self.path)
        self.storage = HistoryStorage(self.root / "metrics.db", self.root / "gpu.db", self.path)
        self.settings = options({"aihub_automation": {"daily_test_limit": 0, "daily_budget_usd": 0}})
        self.now = datetime(2026, 12, 2, 12).timestamp()
        self.old = self.now - 100 * 86400
        self.destination = self.root / "history.zip"
        self.cancelled = threading.Event()
        self.results = {name: {"number": 21 if name == "综合题" else None, "score": 91,
                               "status": "passed", "reason": "结构完整", "svg": "<svg>" + "x" * 600 + "</svg>"}
                        for name in HISTORY_TASK_NAMES}
        self.results["_review"] = {"status": "completed", "version": "original-review"}

    def record(self, scope="scope", manual=False, finished=True):
        identifier = self.store.reserve(scope, 1, self.settings, "original prompt", {}, self.old, manual=manual)
        if finished:
            self.store.finish(identifier, "passed", json.dumps(self.results), "original verdict", self.old + 1)
        return identifier

    def export(self):
        return self.storage.export_iq(self.destination, self.cancelled)

    def archive_rows(self, entry):
        with zipfile.ZipFile(self.destination) as archive:
            return [json.loads(line) for line in archive.read(entry).decode("utf-8").splitlines()]

    def test_cleaned_new_results_retain_scores_answer_and_review_metadata(self):
        identifier = self.record()
        before = self.store.record("scope", identifier)
        self.storage.clean(self.storage.preview("iq_auto", 30, self.now), self.cancelled)
        after = self.store.record("scope", identifier)
        self.assertIsNone(after["answer"])
        self.assertIsNone(after["prompt"])
        self.assertEqual(after["scores"], before["scores"])
        self.assertEqual(after["score_evidence"]["综合题"]["number"], 21)
        self.assertTrue(after["score_review_completed"])
        self.assertTrue(all(not item["image_available"] for item in after["score_evidence"].values()))
        with self.store.connect() as connection:
            payload = connection.execute("SELECT payload FROM iq_result_summaries").fetchone()[0]
            self.assertNotIn("svg", payload)
            self.assertEqual(connection.execute("SELECT count(*) FROM iq_assets").fetchone()[0], 0)
        # The normal history entry point keeps showing the saved scores.
        self.assertEqual(self.store.provider_history("scope", 1)[0]["scores"], before["scores"])

    def test_cleanup_preserves_all_review_versions_and_is_transactional(self):
        identifier = self.record()
        with self.store.connect() as connection:
            connection.execute(
                "INSERT INTO iq_reviews(test_id,scope,version,started,finished,state,verdicts,outcome,reserved) "
                "VALUES(?,?,?,?,?,'completed',?,'passed',0)",
                (identifier, "scope", REVIEW_VERSION, self.old, self.old + 2, json.dumps(self.results)))
        before = self.store.record("scope", identifier)
        self.storage.clean(self.storage.preview("iq", 30, self.now), self.cancelled)
        after = self.store.record("scope", identifier)
        self.assertEqual(after["review_version"], before["review_version"])
        self.assertEqual(after["scores"], before["scores"])
        self.export()
        self.assertEqual(self.archive_rows("iq_reviews.jsonl")[0]["version"], REVIEW_VERSION)

    def test_archive_cancellation_rolls_back_summary_with_original_payload(self):
        identifier = self.record()
        with self.store.connect() as connection:
            connection.execute("CREATE TRIGGER cancelled_summary AFTER INSERT ON iq_result_summaries "
                               "BEGIN SELECT cancel_summary(); END")
        connect = self.storage._connect

        def cancellable_connection(path, write=False):
            connection = connect(path, write)
            connection.create_function("cancel_summary", 0, self.cancelled.set)
            return connection

        with patch.object(self.storage, "_connect", side_effect=cancellable_connection):
            with self.assertRaisesRegex(StorageError, "取消"):
                self.storage.clean(self.storage.preview("iq", 30, self.now), self.cancelled)
        self.assertIsNotNone(self.store.record("scope", identifier)["answer"])
        with self.store.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM iq_result_summaries").fetchone()[0], 0)

    def test_export_preserves_source_roles_scores_names_and_sha256_manifest(self):
        automatic = self.record()
        self.record("other-scope", manual=True)
        self.record(finished=False)
        with self.store.connect() as connection:
            connection.execute("INSERT INTO group_names VALUES ('scope','1','S108-Mix')")
            connection.execute("INSERT INTO state VALUES ('scope',?)", (json.dumps({"password": "placeholder"}),))
        self.store.log_switch("scope", 2, 1, "confirmed", "测试 key 候选检测", self.old, key_id="example-key-id")
        self.store.record_decision("scope", {"at": self.old, "mode": "observe", "reason": "候选通过",
                                            "password": "placeholder", "target_group_id": 1})
        result = self.export()
        records = self.archive_rows("tests.jsonl")
        self.assertEqual(len(records), 3)
        record = next(item for item in records if item["id"] == automatic)
        self.assertEqual(record["group_name"], "S108-Mix")
        self.assertEqual(record["results"]["综合题"]["score"], 91)
        self.assertEqual(sum(item["manual"] for item in records), 1)
        self.assertTrue(any(item["status"] == "running" for item in records))
        self.assertEqual(self.archive_rows("switches.jsonl")[0]["new_group_name"], "S108-Mix")
        with zipfile.ZipFile(self.destination) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            for filename, entry in manifest["entries"].items():
                content = archive.read(filename)
                self.assertEqual(hashlib.sha256(content).hexdigest(), entry["sha256"])
                self.assertEqual(len(content.splitlines()), entry["count"])
                for sensitive in (b"placeholder", b"example-key-id", b"original prompt", b'"svg"'):
                    self.assertNotIn(sensitive, content)
        self.assertEqual(result["bytes"], self.destination.stat().st_size)

    def test_export_reads_archived_summary_without_creating_evidence(self):
        identifier = self.record()
        self.storage.clean(self.storage.preview("iq", 30, self.now), self.cancelled)
        self.export()
        row = self.archive_rows("tests.jsonl")[0]
        self.assertTrue(row["summary_available"])
        self.assertIsNotNone(row["payload_archived_at"])
        self.assertEqual(row["results"]["综合题"]["number"], 21)
        self.assertIsNone(self.store.record("scope", identifier)["answer"])

    def test_old_minimal_schema_exports_available_fields_and_marks_missing_tables(self):
        legacy = self.root / "legacy.db"
        with closing(sqlite3.connect(legacy)) as connection, connection:
            connection.executescript("CREATE TABLE tests(id INTEGER, scope TEXT, status TEXT, answer TEXT);"
                                     "INSERT INTO tests VALUES(1,'legacy','inconclusive',NULL)")
        original = legacy.read_bytes()
        result = export_iq_history(legacy, self.destination, self.cancelled)
        self.assertIn("iq_reviews", result["missing_tables"])
        self.assertFalse(self.archive_rows("tests.jsonl")[0]["summary_available"])
        self.assertEqual(legacy.read_bytes(), original)

    def test_export_includes_linked_run_roles_with_anonymous_key_references(self):
        run_id = self.store.start_run("scope", {"id": "example-key-id", "name": "自动", "group_id": 2},
                                      {"id": "test-key-id", "name": "测试", "group_id": 1}, self.old)
        test_id = self.store.reserve("scope", 1, self.settings, "question", {}, self.old, run_id=run_id)
        self.store.finish(test_id, "passed", json.dumps(self.results), "completed", self.old + 1)
        self.store.log_switch("scope", 2, 1, "confirmed", "candidate passed", self.old + 2,
                              key_id="example-key-id", key_role="main", key_name="自动", run_id=run_id, test_id=test_id)
        self.store.finish_run("scope", run_id, [{"id": "example-key-id", "group_id": 1}],
                              {"main": "切组已确认"}, self.old + 3)
        self.export()
        run = self.archive_rows("routing_runs.jsonl")[0]
        switch = self.archive_rows("switches.jsonl")[0]
        self.assertEqual(run["roles"]["main"]["key_ref"], switch["key_ref"])
        self.assertEqual(run["id"], switch["run_id"])
        self.assertEqual(self.archive_rows("tests.jsonl")[0]["run_id"], run_id)
        self.assertNotIn("example-key-id", json.dumps(run))

    def test_export_uses_one_snapshot_during_concurrent_updates(self):
        self.record()
        with self.store.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
        changed = False

        def rows(connection, tables, table, cancelled):
            nonlocal changed
            for row in history_rows(connection, tables, table, cancelled):
                yield row
                if not changed:
                    changed = True
                    self.record()
                    self.store.log_switch("scope", 1, 2, "confirmed", "later switch", self.now)

        with patch("core.history_export.history_rows", side_effect=rows):
            self.export()
        self.assertTrue(changed)
        self.assertEqual(len(self.archive_rows("tests.jsonl")), 1)
        self.assertEqual(self.archive_rows("switches.jsonl"), [])
        self.assertEqual(len(self.store.provider_history("scope", 1)), 2)

    def test_cancelled_export_and_failed_atomic_replace_keep_existing_destination(self):
        self.record()
        self.destination.write_bytes(b"existing archive")

        def rows(connection, tables, table, cancelled):
            yield from history_rows(connection, tables, table, cancelled)
            cancelled.set()

        with patch("core.history_export.history_rows", side_effect=rows):
            with self.assertRaisesRegex(StorageError, "取消"):
                self.export()
        self.assertEqual(self.destination.read_bytes(), b"existing archive")
        self.assertEqual(list(self.root.glob(".widget-history-*")), [])
        self.cancelled.clear()
        with patch("core.history_export.os.replace", side_effect=PermissionError):
            with self.assertRaises(StorageError):
                self.export()
        self.assertEqual(self.destination.read_bytes(), b"existing archive")
        self.assertEqual(list(self.root.glob(".widget-history-*")), [])

    def test_database_and_log_destinations_are_rejected_before_writing(self):
        self.record()
        for suffix in ("", "-wal", "-shm", "-journal"):
            for path in (self.path, self.root / "metrics.db", self.root / "gpu.db"):
                with self.subTest(path=path, suffix=suffix):
                    with self.assertRaisesRegex(StorageError, "冲突"):
                        self.storage.export_iq(Path(str(path) + suffix), self.cancelled)

    def test_precancelled_and_missing_database_leave_no_output(self):
        self.cancelled.set()
        with self.assertRaisesRegex(StorageError, "取消"):
            self.export()
        self.cancelled.clear()
        with self.assertRaisesRegex(StorageError, "尚未创建"):
            export_iq_history(self.root / "absent.db", self.destination, self.cancelled)
        self.assertFalse(self.destination.exists())

    def test_database_hardlink_destination_is_rejected(self):
        self.record()
        self.destination.hardlink_to(self.path)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(StorageError, "冲突"):
            self.export()
        self.assertEqual(self.path.read_bytes(), before)

    def test_export_redacts_credentials_from_saved_error_text(self):
        self.record()
        credential = "example-sensitive-value"
        self.store.log_switch("scope", 1, 2, "failed", "password=" + credential, self.old)
        self.export()
        reason = self.archive_rows("switches.jsonl")[0]["reason"]
        self.assertNotIn(credential, reason)
        self.assertIn("REDACTED", reason)


if __name__ == "__main__":
    unittest.main()
