"""Persisted switching attempts are reconciled using key identity and fresh bindings."""

from pathlib import Path
from contextlib import closing
import sqlite3
import tempfile
import unittest

from core.aihub_automation import AutomationStore
from core.aihub_automation import options
from ui.iq_scores import routing_html, record_version


class SwitchRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "history.db"
        self.store = AutomationStore(self.path)

    def switches(self, scope="account"):
        return self.store.history(scope, 0, 100)[1]

    def test_confirmation_updates_original_attempt_once(self):
        identifier = self.store.log_switch("account", 1, 2, "pending", "manual", 100, key_id="20")
        self.store.confirm_switch("account", identifier, 101)
        self.store.confirm_switch("account", identifier, 102)
        rows = self.switches()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["at"], rows[0]["resolved_at"], rows[0]["status"]), (100, 101, "confirmed"))

    def test_restart_recovers_delayed_binding_without_changing_unrelated_key(self):
        self.store.log_switch("account", 1, 2, "pending", "manual", 100, key_id="20")
        self.store.log_switch("account", 1, 2, "pending", "test", 101, key_id="10")
        restarted = AutomationStore(self.path)
        restarted.reconcile_switches("account", [{"id": 20, "group_id": 2}, {"id": 10, "group_id": 1}], 200)
        rows = {row["key_id"]: row for row in self.switches()}
        self.assertEqual(rows["20"]["status"], "confirmed")
        self.assertEqual(rows["10"]["status"], "pending")
        self.assertEqual(rows["20"]["resolved_at"], 200)

    def test_newer_attempt_supersedes_old_attempt_even_if_old_target_is_now_bound(self):
        self.store.log_switch("account", 1, 2, "pending", "first", 100, key_id="20")
        self.store.log_switch("account", 2, 3, "pending", "second", 101, key_id="20")
        self.store.reconcile_switches("account", [{"id": 20, "group_id": 2}], 200)
        rows = self.switches()
        self.assertEqual([row["status"] for row in rows], ["pending", "superseded"])

    def test_missing_key_and_different_scope_do_not_confirm(self):
        self.store.log_switch("account", 1, 2, "pending", "first", 100, key_id="20")
        self.store.log_switch("other-account", 1, 2, "pending", "other", 100, key_id="20")
        self.store.reconcile_switches("account", [], 200)
        self.assertEqual(self.switches()[0]["status"], "pending")
        self.store.reconcile_switches("account", [{"id": 20, "group_id": 2}], 201)
        self.assertEqual(self.switches("other-account")[0]["status"], "pending")

    def test_legacy_records_keep_unknown_key_identity(self):
        legacy = Path(self.directory.name) / "legacy.db"
        with closing(sqlite3.connect(legacy)) as connection, connection:
            connection.execute("CREATE TABLE switches (id INTEGER PRIMARY KEY,scope TEXT,at REAL,"
                               "old_group INTEGER,new_group INTEGER,status TEXT,reason TEXT)")
            connection.execute("INSERT INTO switches VALUES (1,'account',100,1,2,'pending','legacy')")
        migrated = AutomationStore(legacy)
        migrated.reconcile_switches("account", [{"id": 20, "group_id": 2}], 200)
        row = migrated.history("account", 0, 10)[1][0]
        self.assertIsNone(row["key_id"])
        self.assertEqual(row["status"], "pending")

    def round_with_run(self):
        run_id = self.store.start_run("account", {"id": 20, "name": "自动", "group_id": 1},
                                      {"id": 10, "name": "测试", "group_id": 2}, 100)
        test_id = self.store.reserve("account", 2, options({}), "question", {}, 100, run_id=run_id)
        self.store.finish(test_id, "passed", "{}", "complete", 101)
        return run_id, test_id

    def test_round_switch_reconciliation_invalidates_history_version(self):
        run_id, test_id = self.round_with_run()
        self.store.log_switch("account", 1, 2, "pending", "quality passed", 102, key_id="20",
                              run_id=run_id, test_id=test_id, key_role="main", key_name="自动")
        self.store.finish_run("account", run_id, [], {"main": "等待读取"}, 103)
        before = record_version("account", self.store.history("account", summary=True)[0][0])
        self.store.reconcile_switches("account", [{"id": 20, "group_id": 2}], 110)
        after = record_version("account", self.store.history("account", summary=True)[0][0])
        self.assertNotEqual(before, after)
        self.assertEqual(self.store.record("account", test_id)["routing_run"]["switches"][0]["status"], "confirmed")

    def test_interrupted_run_preserves_identity_and_unknown_final_binding(self):
        run_id, test_id = self.round_with_run()
        self.store.recover_interrupted()
        run = self.store.record("account", test_id)["routing_run"]
        self.assertIsNotNone(run["finished"])
        self.assertNotIn("after_group_id", run["roles"]["main"])
        self.assertIn("程序退出中断", run["detail"])

    def test_ui_uses_only_linked_operations_and_marks_legacy_unknown(self):
        run_id, test_id = self.round_with_run()
        self.store.log_switch("account", 8, 9, "confirmed", "unrelated", 102, key_id="20")
        self.store.finish_run("account", run_id, [{"id": 20, "group_id": 1}, {"id": 10, "group_id": 2}],
                              {"main": "冷却中", "test": "当前绑定无需调整"}, 103)
        rendered = routing_html(self.store.record("account", test_id), {"1": "S108-Mix", "2": "S045-Pro"})
        self.assertIn("未切换", rendered)
        self.assertIn("冷却中", rendered)
        self.assertIn("S108-Mix", rendered)
        self.assertNotIn("unrelated", rendered)
        self.assertIn("无法核对", routing_html({}, {}))

    def test_ui_labels_pending_and_escapes_saved_names(self):
        run_id, test_id = self.round_with_run()
        self.store.log_switch("account", 1, 2, "pending", "<reason>", 102, key_id="20",
                              run_id=run_id, key_role="main", key_name="自动")
        rendered = routing_html(self.store.record("account", test_id), {"1": "<group>"})
        self.assertIn("已提交，待确认", rendered)
        self.assertIn("&lt;group&gt;", rendered)
        self.assertIn("&lt;reason&gt;", rendered)
