"""GPU history retries preserve minute samples across transaction failures."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.gpu_monitor import GPUCollectorWorker, GPUHistoryWorker, GPULiveWorker


class GPUPersistenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "history.db")
        self.worker = GPUCollectorWorker(self.path, servers=[])
        self.assertTrue(self.worker._init_db())

    def point(self, second=0):
        return dict(ip="server", gpu_index="0", gpu_name="GPU", memory_used=1,
                    memory_total=10, utilization=10, power_draw="2", power_limit="5",
                    top_user="Idle", update_time=f"2026-12-01 12:00:{second:02d}")

    def count(self):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute("SELECT COUNT(*) FROM gpu_history").fetchone()[0]

    def test_failed_transaction_retries_original_sample_without_duplicate(self):
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("CREATE TRIGGER fail_history BEFORE INSERT ON gpu_history "
                         "BEGIN SELECT RAISE(ABORT, 'fixture'); END")
            conn.commit()
        with patch("core.gpu_monitor.time.time", return_value=100):
            self.assertFalse(self.worker._write_points([self.point()]))
        self.assertEqual(self.worker._last_history_time, 0)
        self.assertEqual(len(self.worker._pending_history), 1)
        self.assertTrue(self.worker.persistence_status["failed"])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gpu_status_latest").fetchone()[0], 0)
            conn.execute("DROP TRIGGER fail_history")
            conn.commit()
        with patch("core.gpu_monitor.time.time", return_value=104):
            self.assertTrue(self.worker._write_points([self.point(4)]))
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.worker._last_history_time, 100)
        self.assertFalse(self.worker.persistence_status["failed"])
        self.assertEqual(self.worker._pending_history, [])
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT timestamp FROM gpu_history").fetchone()[0], self.point()["update_time"])
            self.assertEqual(conn.execute("SELECT update_time FROM gpu_status_latest").fetchone()[0], self.point(4)["update_time"])

    def test_retry_continues_without_new_server_data(self):
        with patch("core.gpu_monitor.time.time", return_value=100), \
                patch("core.gpu_monitor.sqlite3.connect", side_effect=sqlite3.OperationalError):
            self.assertFalse(self.worker._write_points([self.point()]))
        with patch("core.gpu_monitor.time.time", return_value=104):
            self.assertTrue(self.worker._write_points([]))
        self.assertEqual(self.count(), 1)

    def test_pending_history_is_bounded_and_overflow_reported(self):
        with patch("core.gpu_monitor.sqlite3.connect", side_effect=sqlite3.OperationalError):
            for minute in range(52):
                with patch("core.gpu_monitor.time.time", return_value=100 + minute * 60):
                    self.worker._write_points([self.point()] * 100)
        self.assertEqual(len(self.worker._pending_history), 5000)
        self.assertEqual(self.worker.persistence_status["dropped"], 200)
        self.assertEqual(self.worker.persistence_status["pending"], 5000)

    def test_commit_failure_closes_connection_and_keeps_sample(self):
        connection = sqlite3.connect(self.path)
        class FailedCommit:
            def __getattr__(self, name):
                return getattr(connection, name)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                connection.rollback()
                raise sqlite3.OperationalError("commit fixture")
        with patch("core.gpu_monitor.sqlite3.connect", return_value=FailedCommit()), \
                patch("core.gpu_monitor.time.time", return_value=100):
            self.assertFalse(self.worker._write_points([self.point()]))
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.worker._last_history_time, 0)
        self.assertEqual(len(self.worker._pending_history), 1)
        with patch("core.gpu_monitor.time.time", return_value=104):
            self.assertTrue(self.worker._write_points([]))
        self.assertEqual(self.count(), 1)

    def test_snapshot_and_history_reads_close_database_connections(self):
        for reader in (GPULiveWorker(self.path)._query_latest,
                       GPUHistoryWorker(db_path=self.path)._compute_intervals):
            with self.subTest(reader=reader.__name__):
                connection = sqlite3.connect(self.path)
                self.addCleanup(connection.close)
                with patch("core.gpu_monitor.sqlite3.connect", return_value=connection):
                    reader()
                with self.assertRaises(sqlite3.ProgrammingError):
                    connection.execute("SELECT 1")

    def test_failed_reads_close_database_connections(self):
        for table, reader in (("gpu_status_latest", GPULiveWorker(self.path)._query_latest),
                              ("gpu_history", GPUHistoryWorker(db_path=self.path)._compute_intervals)):
            with self.subTest(table=table):
                connection = sqlite3.connect(self.path)
                self.addCleanup(connection.close)
                connection.execute("DROP TABLE " + table)
                connection.commit()
                with patch("core.gpu_monitor.sqlite3.connect", return_value=connection):
                    reader()
                with self.assertRaises(sqlite3.ProgrammingError):
                    connection.execute("SELECT 1")


if __name__ == "__main__":
    unittest.main()
