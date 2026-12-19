import sqlite3
import unittest

from core.aihub_usage import cc_switch_health, monitor_interval


class CCSwitchHealthTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.execute(
            "CREATE TABLE proxy_request_logs ("
            "request_id, created_at, status_code, model, app_type, provider_id, data_source)"
        )
        self.now = 1_000.0
        self.since = 900.0
        self.addCleanup(self.connection.close)

    def add_log(self, created_at, status_code, provider_id="p1", app_type="codex",
                data_source="proxy"):
        self.connection.execute(
            "INSERT INTO proxy_request_logs "
            "(request_id,created_at,status_code,model,app_type,provider_id,data_source) "
            "VALUES (?,?,?,?,?,?,?)",
            (str(created_at), created_at, status_code, "model", app_type, provider_id, data_source),
        )

    def test_reads_current_proxy_logs_without_group_id_and_excludes_old_binding(self):
        self.add_log(949.0, 200)
        self.add_log(950.0, 500)       # Same second as the switch, excluded.
        self.add_log(951.0, 200)
        self.add_log(952.0, 500)
        self.add_log(991.0, 401)
        self.add_log(995.0, 201)
        self.add_log(980.0, 200, data_source="codex_session")
        self.add_log(996.0, 200, provider_id="other")
        self.add_log(997.0, 200, app_type="claude")
        self.add_log(1_001.0, 200)

        result = cc_switch_health(self.connection, "p1", "codex", 950.0, self.now)

        self.assertEqual(result["count_60s"], 3)
        self.assertEqual(result["count_10s"], 1)
        self.assertAlmostEqual(result["success_60s"], 2 / 3)
        self.assertAlmostEqual(result["success_10s"], 1.0)
        self.assertFalse(result["unstable"])
        self.assertEqual(result["failed_streak"], 0)
        self.assertEqual(result["error_type"], "server")

    def test_initial_read_limits_sql_to_the_last_sixty_seconds(self):
        self.add_log(100.0, 500)
        self.add_log(939.0, 500)
        self.add_log(940.0, 200)
        self.add_log(990.0, 502)
        self.add_log(self.now, 204)
        statements = []
        self.connection.set_trace_callback(statements.append)

        result = cc_switch_health(self.connection, "p1", "codex", 0, self.now)

        query = next(statement for statement in statements if "SELECT rowid" in statement)
        self.assertIn("created_at>=940.0", query)
        self.assertEqual((result["count_60s"], result["count_10s"]), (3, 2))
        self.assertAlmostEqual(result["success_60s"], 2 / 3)
        self.assertEqual(result["success_10s"], 0.5)

    def test_success_is_any_2xx_and_empty_windows_are_unknown(self):
        self.add_log(950.0, 201)
        self.add_log(951.0, 204)
        self.add_log(952.0, 299)
        self.add_log(953.0, 401)

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertEqual(result["count_60s"], 3)
        self.assertEqual(result["count_10s"], 0)
        self.assertAlmostEqual(result["success_60s"], 1.0)
        self.assertIsNone(result["success_10s"])
        self.assertFalse(result["unstable"])

    def test_thresholds_are_strict_and_both_windows_are_required(self):
        for index in range(10):
            self.add_log(950 + index, 200 if index < 7 else 500)
        for index in range(10):
            self.add_log(990 + index, 200 if index < 9 else 500)

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertEqual(result["count_60s"], 20)
        self.assertEqual(result["count_10s"], 10)
        self.assertAlmostEqual(result["success_60s"], 0.8)
        self.assertAlmostEqual(result["success_10s"], 0.9)
        self.assertFalse(result["unstable"])

    def test_a_trigger_requires_window_rates_failure_counts_span_and_latest_failure(self):
        for at, status in ((941, 200), (942, 500), (946, 200), (950, 500),
                           (970, 500), (980, 500), (995, 500), (999, 500)):
            self.add_log(at, status)

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertTrue(result["unstable"])
        self.assertEqual(result["failed_streak"], 5)

    def test_b_trigger_requires_six_consecutive_failures_and_ten_second_span(self):
        for at in (985, 987, 989, 991, 993, 995):
            self.add_log(at, 503)

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertTrue(result["unstable"])
        self.assertEqual(result["failed_streak"], 6)
        self.assertEqual(result["error_type"], "server")

    def test_ignored_http_statuses_do_not_break_failure_streak_or_count_as_samples(self):
        self.connection.execute("ALTER TABLE proxy_request_logs ADD COLUMN error_message")
        for at in (985, 987, 989, 991, 993, 995):
            self.add_log(at, 502)
        for request_id, at, status in (("rate", 996, 429), ("auth", 997, 401)):
            self.connection.execute(
                "INSERT INTO proxy_request_logs "
                "(request_id,created_at,status_code,model,app_type,provider_id,data_source) "
                "VALUES (?,?,?,?,?,?,?)",
                (request_id, at, status, "model", "codex", "p1", "proxy"))

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertEqual(result["count_60s"], 6)
        self.assertEqual(result["failed_streak"], 6)
        self.assertTrue(result["unstable"])

    def test_same_second_failures_have_deterministic_latest_streak_order(self):
        for at in (990, 992, 994):
            self.add_log(at, 500)
        self.add_log(995, 200)
        for at in (996, 997, 998, 999):
            self.add_log(at, 500)

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertEqual(result["failed_streak"], 4)
        self.assertFalse(result["unstable"])

    def test_a_trigger_requires_both_rates_below_the_strict_thresholds(self):
        for index in range(20):
            self.add_log(940 + index, 200)
        for index in range(6):
            self.add_log(950 + index, 500)
        for index in range(9):
            self.add_log(990 + index, 200)
        self.add_log(999, 500)

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertGreaterEqual(result["success_60s"], 0.8)
        self.assertFalse(result["unstable"])

    def test_table_without_request_id_uses_rowid_for_same_second_order(self):
        self.connection.execute("DROP TABLE proxy_request_logs")
        self.connection.execute(
            "CREATE TABLE proxy_request_logs (created_at, status_code, model, app_type, "
            "provider_id, data_source, error_message)"
        )
        for status in (500, 500, 200, 500, 500, 500, 500):
            self.connection.execute(
                "INSERT INTO proxy_request_logs VALUES (999, ?, 'model', 'codex', 'p1', 'proxy', '')",
                (status,))

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertEqual(result["failed_streak"], 4)
        self.assertFalse(result["unstable"])

    def test_clear_network_error_text_counts_as_network_failure(self):
        self.connection.execute("ALTER TABLE proxy_request_logs ADD COLUMN error_message")
        self.connection.execute(
            "INSERT INTO proxy_request_logs "
            "(request_id,created_at,status_code,model,app_type,provider_id,data_source,error_message) "
            "VALUES ('network', 999, 0, 'model', 'codex', 'p1', 'proxy', 'connection refused')"
        )

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertEqual(result["failed_streak"], 1)
        self.assertEqual(result["error_type"], "network")

    def test_b_requires_latest_six_failure_span_instead_of_longer_streak_span(self):
        for at in (985, 987, 989, 991, 993, 994, 995, 996, 997):
            self.add_log(at, 503)

        result = cc_switch_health(self.connection, "p1", "codex", self.since, self.now)

        self.assertEqual(result["failed_streak"], 9)
        self.assertFalse(result["unstable"])


class MonitorIntervalTests(unittest.TestCase):
    def test_active_and_idle_intervals(self):
        self.assertEqual(monitor_interval({}, True, None, 100), 5)
        self.assertEqual(monitor_interval({}, False, None, 100), 30)

    def test_failures_poll_every_two_seconds_during_thirty_second_recovery(self):
        health = {"unstable": True, "failed_streak": 6}
        self.assertEqual(monitor_interval(health, False, 80, 100), 2)
        self.assertEqual(monitor_interval(health, True, 80, 111), 5)
        self.assertEqual(monitor_interval(health, False, 80, 111), 30)

    def test_recent_failure_streak_uses_active_or_idle_cadence_after_recovery(self):
        health = {"failed_streak": 2}
        self.assertEqual(monitor_interval(health, True, 60, 100), 5)
        self.assertEqual(monitor_interval(health, False, 60, 100), 30)

    def test_just_recovered_health_uses_two_second_cadence_even_when_stable(self):
        self.assertEqual(monitor_interval({"failed_streak": 0}, False, 71, 100), 2)


if __name__ == "__main__":
    unittest.main()
