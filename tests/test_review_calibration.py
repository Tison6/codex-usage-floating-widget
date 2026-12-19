"""Keep calibrated references, legacy scores and targeted reviews consistent."""

import json
import os
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtWidgets import QApplication

from core.aihub_automation import options, quality_expected
from core.aihub_quality import TASKS
from core.iq_assets import store_answer
from core.iq_result_summary import result_summary
from core.aihub_visual_review import CRITERIA, REVIEW_VERSION, review_input
from core.iq_history_review import preview_record, review_history, reviewed_record
from tests import test_key_roles
from ui.iq_scores import comparison_text


class ReviewCalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        test_key_roles.KeyRoleTests.setUp(self)
        self.addCleanup(self.engine.close)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network request"))
        network.start()
        self.addCleanup(network.stop)
        self.results = {name: {"svg": test_key_roles.SVG, "number": 21 if name == "综合题" else None,
                               "score": 90, "status": "passed", "reason": "old evidence"}
                        for name, _, _ in TASKS}
        self.results["_review"] = {"version": "calibrated-score-v1", "status": "completed"}

    def record(self, expected=None):
        now = time.time()
        identifier = self.store.reserve(self.scope, 1, self.settings, "q", expected or {}, now)
        self.store.finish(identifier, "passed", json.dumps(self.results), "original", now)
        return identifier

    def test_map_request_includes_user_score_anchors_and_geography_checks(self):
        content = review_input(self.results, ["世界地图"])
        self.assertEqual(sum(item["type"] == "input_image" for item in content), 7)
        texts = " ".join(item["text"] for item in content if item["type"] == "input_text")
        for expected in ("约95分参考", "用户约90分参考", "用户约87分参考", "用户约85分参考",
                         "用户约80分参考", "用户约42分参考", "里海", "五大湖", "72至80分", "最高59分",
                         "硬上限", "近似评分", "本次待评分"):
            self.assertIn(expected, texts)
        self.assertIn("本题JSON结果键固定为“世界地图”", content[-3]["text"])
        self.assertEqual(list(json.loads(content[-1]["text"].split("\n")[-1])), ["世界地图"])
        self.assertEqual(len(review_input(self.results, ())), 1)

    def test_skeleton_request_includes_structural_score_anchors(self):
        content = review_input(self.results, ["人体骨架"])
        self.assertEqual(sum(item["type"] == "input_image" for item in content), 6)
        texts = " ".join(item["text"] for item in content if item["type"] == "input_text")
        for expected in ("用户约91分参考", "用户约87分参考", "用户约80分参考",
                         "用户约42分参考", "用户约40分参考", "手与手臂明显错位",
                         "最高49分", "最高39分", "核心结构错误"):
            self.assertIn(expected, texts)
        self.assertIn("骨段和关节的连续衔接20分", CRITERIA["人体骨架"])
        self.assertIn("75至80分", CRITERIA["人体骨架"])
        self.assertIn("最高59分", CRITERIA["人体骨架"])
        self.assertIn("一项明显结构错误最高79分", CRITERIA["人体骨架"])

    def test_missing_reference_stops_review_with_actionable_error(self):
        with patch("core.aihub_visual_review.Path.read_bytes", side_effect=OSError("missing")):
            with self.assertRaisesRegex(ValueError, "参考图缺失"):
                review_input(self.results, ["世界地图"])

    def test_versioned_scores_remain_visible_during_calibration_upgrade(self):
        identifier = self.record()
        now = time.time()
        verdicts = {name: {"score": 88, "status": "passed", "reason": "previous review"}
                    for name, _, _ in TASKS}
        with self.store.connect() as connection:
            connection.execute(
                "INSERT INTO iq_reviews(test_id,scope,version,started,finished,state,verdicts,outcome,reserved) "
                "VALUES(?,?,'calibrated-score-v1',?,?,'completed',?,'passed',0)",
                (identifier, self.scope, now, now, json.dumps(verdicts)))
        record = self.store.record(self.scope, identifier)
        self.assertEqual(record["scores"]["世界地图"], 88)
        self.assertFalse(record["score_review_current"])
        self.assertIn("旧版评分", comparison_text(record, 75))
        self.assertEqual(record["status"], "passed")

    def test_targeted_history_review_uses_current_version_and_preserves_originals(self):
        identifiers = [self.record(), self.record()]
        verdicts = {name: {"score": 85, "status": "passed", "reason": "new visible evidence"}
                    for name, _, _ in TASKS}
        self.engine.probe = lambda *args: json.dumps(verdicts)
        self.engine._probe_settings = lambda settings, *args: settings
        summary = review_history(self.engine, self.config, test_ids=[identifiers[1]])
        self.assertEqual((summary["total"], summary["completed"]), (1, 1))
        record = self.store.record(self.scope, identifiers[1])
        self.assertEqual(record["review_version"], REVIEW_VERSION)
        self.assertTrue(record["score_review_current"])
        self.assertEqual(record["scores"]["世界地图"], 85)
        self.assertEqual(json.loads(record["answer"])["世界地图"]["original_score"], 90)
        self.assertEqual(self.store.record(self.scope, identifiers[0])["scores"]["世界地图"], 90)
        with self.store.connect() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM iq_reviews").fetchone()[0], 1)

    def test_manual_priority_yields_only_after_current_history_record(self):
        first, second = self.record(), self.record()
        verdicts = {name: {"score": 85, "status": "passed", "reason": "ok"} for name, _, _ in TASKS}
        self.engine.probe = Mock(return_value=json.dumps(verdicts))
        self.engine._probe_settings = lambda settings, *args: settings
        paused = review_history(self.engine, self.config, pause_requested=lambda: self.engine.probe.called)
        self.assertEqual(paused["completed"], 1)
        self.assertEqual(paused["remaining_ids"], {second})
        self.assertEqual(self.store.record(self.scope, first)["review_version"], REVIEW_VERSION)
        resumed = review_history(self.engine, self.config, test_ids=paused["remaining_ids"])
        self.assertEqual(resumed["completed"], 1)
        self.assertEqual(self.engine.probe.call_count, 2)

    def test_resume_only_missing_score_and_keep_scored_drawing(self):
        identifier = self.record()
        first = {
            "世界地图": {"score": 78, "status": "passed", "reason": "clear outline"},
            "人体骨架": {"score": None, "status": "inconclusive", "reason": "image unavailable"},
        }
        second = {"人体骨架": {"score": 76, "status": "passed", "reason": "complete"}}
        self.engine.probe = Mock(side_effect=[json.dumps(first), json.dumps(second)])
        for _ in range(2):
            self.assertEqual(review_history(self.engine, self.config, test_ids=[identifier])["completed"], 1)
        contract = self.engine.probe.call_args.args[3][-1]["text"]
        self.assertNotIn("世界地图", contract)
        self.assertIn("人体骨架", contract)
        with self.store.connect() as connection:
            record = reviewed_record(connection, self.store.record(self.scope, identifier))
        self.assertEqual(record["scores"]["世界地图"], 78)
        self.assertEqual(record["scores"]["人体骨架"], 76)
        self.assertEqual(review_history(self.engine, self.config, test_ids=[identifier])["skipped"], 1)

    def test_manual_final_scores_remain_authoritative_after_versioned_review(self):
        identifier = self.record()
        now = time.time()
        manual_verdicts = {
            "世界地图": {"score": 74, "status": "partial", "reason": "manual final score"},
            "人体骨架": {"score": 86, "status": "passed", "reason": "manual final score"},
            "综合题": {"score": 90, "status": "passed", "reason": "manual final score", "number": 21},
        }
        automatic_verdicts = {
            name: {"score": 95, "status": "passed", "reason": "automatic review"}
            for name, _, _ in TASKS
        }
        with self.store.connect() as connection:
            cursor = connection.execute(
                "INSERT INTO iq_reviews(test_id,scope,version,started,finished,state,verdicts,outcome,model,reserved) "
                "VALUES(?,?,'manual-final-v1',?,?,'completed',?,'failed','manual',0)",
                (identifier, self.scope, now, now, json.dumps(manual_verdicts)))
            manual_review_id = cursor.lastrowid
            manual_before = tuple(connection.execute(
                "SELECT version,started,finished,state,verdicts,outcome,model FROM iq_reviews WHERE id=?",
                (manual_review_id,)).fetchone())

        self.engine.probe = Mock(return_value=json.dumps(automatic_verdicts))
        self.engine._probe_settings = lambda settings, *args: settings
        summary = review_history(self.engine, self.config, test_ids=[identifier])
        self.assertEqual(summary["completed"], 1)
        self.assertEqual(self.engine.probe.call_count, 1)
        review_settings = self.engine.probe.call_args.args[2]
        self.assertEqual((review_settings["model"], review_settings["effort"]), ("gpt-6.2-sol", "low"))

        with self.store.connect() as connection:
            record = reviewed_record(connection, self.store.record(self.scope, identifier))
            reviews = connection.execute(
                "SELECT model,version FROM iq_reviews WHERE test_id=? ORDER BY id", (identifier,)
            ).fetchall()
            manual_after = tuple(connection.execute(
                "SELECT version,started,finished,state,verdicts,outcome,model FROM iq_reviews WHERE id=?",
                (manual_review_id,)).fetchone())
        self.assertEqual([(row["model"], row["version"]) for row in reviews], [
            ("manual", "manual-final-v1"), ("gpt-6.2-sol", REVIEW_VERSION),
        ])
        self.assertEqual(manual_after, manual_before)
        self.assertEqual(record["scores"]["世界地图"], 74)
        self.assertEqual(record["score_evidence"]["世界地图"]["score"], 74)
        preview = preview_record(record, 80, map_threshold=75)
        self.assertEqual(preview["threshold_status"], "failed")
        self.engine.probe.reset_mock()
        repeated = review_history(self.engine, self.config, test_ids=[identifier])
        self.assertEqual(repeated["completed"], 0)
        self.assertEqual(repeated["skipped"], 1)
        self.engine.probe.assert_not_called()

    def test_archived_record_with_retained_asset_refs_is_re_reviewable(self):
        identifier = self.record()
        large_svg = self.results["世界地图"]["svg"].replace("</svg>", "<!--" + "x" * 600 + "--></svg>")
        archived_results = {
            **self.results,
            "世界地图": {**self.results["世界地图"], "svg": "", "raw_output": large_svg},
            "人体骨架": {**self.results["人体骨架"], "svg": large_svg},
        }
        now = time.time()
        manual_verdicts = {
            name: {"score": 78, "status": "partial", "reason": "manual final"} for name, _, _ in TASKS
        }
        with self.store.connect() as connection:
            compressed = store_answer(connection, identifier, json.dumps(archived_results, ensure_ascii=False))
            connection.execute("UPDATE tests SET answer=? WHERE id=?", (compressed, identifier))
            connection.execute(
                "INSERT OR REPLACE INTO iq_result_summaries(test_id,version,payload) VALUES(?,1,?)",
                (identifier, json.dumps(result_summary(compressed), ensure_ascii=False)))
            connection.execute(
                "UPDATE tests SET answer=NULL,payload_archived_at=? WHERE id=?", (now, identifier))
            connection.execute(
                "INSERT INTO iq_reviews(test_id,scope,version,started,finished,state,verdicts,outcome,model,reserved) "
                "VALUES(?,?,'manual-final-v1',?,?,'completed',?,'failed','manual',0)",
                (identifier, self.scope, now, now, json.dumps(manual_verdicts)))

        verdicts = {
            name: {"score": 84, "status": "passed", "reason": "restored from retained asset reference"}
            for name, _, _ in TASKS
        }
        self.engine.probe = Mock(return_value=json.dumps(verdicts))
        self.engine._probe_settings = lambda settings, *args: settings
        summary = review_history(self.engine, self.config, test_ids=[identifier])

        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["completed"], 1)
        sent_content = self.engine.probe.call_args.args[3]
        self.assertEqual(sum(item["type"] == "input_image" for item in sent_content), 13)
        record = self.store.record(self.scope, identifier)
        self.assertEqual(record["scores"], {name: 78 for name, _, _ in TASKS})
        self.assertTrue(all(record["score_evidence"][name]["image_available"] for name, _, _ in TASKS))
        with self.store.connect() as connection:
            self.assertEqual(tuple(connection.execute(
                "SELECT answer,payload_archived_at FROM tests WHERE id=?", (identifier,)).fetchone()), (None, now))
            self.assertEqual(connection.execute(
                "SELECT count(*) FROM iq_asset_refs WHERE test_id=?", (identifier,)).fetchone()[0], 2)

    def test_invalid_archived_raw_output_does_not_supply_image_evidence(self):
        identifier = self.record()
        with self.store.connect() as connection:
            store_answer(connection, identifier, json.dumps({"世界地图": {"raw_output": "no drawing " * 60}}))
            connection.execute("UPDATE tests SET answer=NULL,payload_archived_at=? WHERE id=?",
                               (time.time(), identifier))
        self.engine.probe = Mock(side_effect=AssertionError("Archived record has no readable image"))

        summary = review_history(self.engine, self.config, test_ids=[identifier])
        self.assertEqual(summary["skipped"], 1)
        self.engine.probe.assert_not_called()
        record = self.store.record(self.scope, identifier)
        self.assertFalse(record["score_evidence"]["世界地图"]["image_available"])

    def test_archived_record_without_retained_assets_is_not_reviewed(self):
        identifier = self.record()
        with self.store.connect() as connection:
            connection.execute("UPDATE tests SET answer=NULL,payload_archived_at=? WHERE id=?",
                               (time.time(), identifier))
        self.engine.probe = Mock(side_effect=AssertionError("Archived record has no retained image"))

        summary = review_history(self.engine, self.config, test_ids=[identifier])

        self.assertEqual(summary["total"], 0)
        self.engine.probe.assert_not_called()

    def test_review_upgrade_invalidates_routing_evidence(self):
        settings = options(self.config)
        expected = quality_expected(settings)
        self.assertEqual(expected["review_version"], REVIEW_VERSION)
        old = {**expected, "review_version": "calibrated-score-v1"}
        self.assertFalse(self.engine._fresh_evidence(
            {"finished": time.time(), "expected": json.dumps(old)}, settings, 6, time.time()))

    def test_partial_history_request_requires_all_and_only_readable_tasks(self):
        self.results.pop("人体骨架")
        identifier = self.record()
        requested = []

        def probe(base_url, secret, settings, content):
            requested.extend(json.loads(content[-1]["text"].split("\n")[-1]))
            return json.dumps({name: {"score": 85, "status": "passed", "reason": "visible evidence"}
                               for name in requested})

        self.engine.probe = probe
        summary = review_history(self.engine, self.config, test_ids=[identifier])
        self.assertEqual(requested, ["世界地图"])
        self.assertEqual(summary["completed"], 1)
        record = self.store.record(self.scope, identifier)
        self.assertIsNone(record["scores"]["人体骨架"])
        self.assertEqual(record["review_status"], "partial")
        self.assertEqual(record["scores"]["世界地图"], 85)

    def test_single_task_history_uses_saved_plan_for_request_and_preview(self):
        identifier = self.record({"single_task": "世界地图"})
        history = self.store.provider_history(self.scope, 1)[0]
        self.assertEqual(preview_record(history, 80)["threshold_status"], "passed")
        requested = []

        def probe(base_url, secret, settings, content):
            requested.extend(json.loads(content[-1]["text"].split("\n")[-1]))
            return json.dumps({"世界地图": {"score": 75, "status": "passed", "reason": "visible evidence"}})

        with self.store.connect() as connection:
            original = tuple(connection.execute("SELECT answer,expected FROM tests WHERE id=?", (identifier,)).fetchone())
        self.engine.probe = probe
        summary = review_history(self.engine, self.config, test_ids=[identifier])

        self.assertEqual(requested, ["世界地图"])
        self.assertEqual(summary["completed"], 1)
        record = self.store.record(self.scope, identifier)
        self.assertEqual(record["review_status"], "passed")
        self.assertEqual(record["scores"], {"世界地图": 75})
        preview = preview_record(record, 80)
        self.assertEqual(preview["threshold_status"], "passed")
        self.assertEqual(preview["threshold_tasks"]["人体骨架"],
                         {"status": "not_tested", "reason": "本轮未测"})
        with self.store.connect() as connection:
            self.assertEqual(original, tuple(connection.execute(
                "SELECT answer,expected FROM tests WHERE id=?", (identifier,)).fetchone()))

    def test_single_task_history_falls_back_to_answer_metadata(self):
        self.results["_review"]["single_task"] = "人体骨架"
        identifier = self.record()
        requested = []

        def probe(base_url, secret, settings, content):
            requested.extend(json.loads(content[-1]["text"].split("\n")[-1]))
            return json.dumps({"人体骨架": {"score": 79, "status": "passed", "reason": "visible evidence"}})

        self.engine.probe = probe
        summary = review_history(self.engine, self.config, test_ids=[identifier])

        self.assertEqual(requested, ["人体骨架"])
        self.assertEqual(summary["completed"], 1)
        record = self.store.record(self.scope, identifier)
        self.assertEqual(record["review_status"], "failed")
        preview = preview_record(record, 80)
        self.assertEqual(preview["threshold_status"], "failed")
        self.assertEqual(preview["threshold_tasks"]["世界地图"]["status"], "not_tested")

    def test_partial_history_uses_numeric_failure_veto_and_keeps_original(self):
        self.settings["score_threshold"] = 80
        self.results["人体骨架"] = {"error": "upstream_error", "billing": "unknown"}
        identifier = self.record()
        with self.store.connect() as connection:
            original = tuple(connection.execute("SELECT * FROM tests WHERE id=?", (identifier,)).fetchone())
        self.engine.probe = lambda *args: json.dumps({
            "综合题": {"score": 99, "status": "passed", "reason": "complete"},
            "世界地图": {"score": 74, "status": "passed", "reason": "simplified"}})
        summary = review_history(self.engine, self.config, test_ids=[identifier])
        self.assertEqual(summary["completed"], 1)
        record = self.store.record(self.scope, identifier)
        self.assertEqual(record["review_status"], "failed")
        self.assertEqual(record["scores"]["世界地图"], 74)
        self.assertIn("error", json.loads(record["answer"])["人体骨架"])
        with self.store.connect() as connection:
            self.assertEqual(original, tuple(connection.execute("SELECT * FROM tests WHERE id=?", (identifier,)).fetchone()))

    def test_completed_live_subset_is_not_sent_for_paid_review_again(self):
        self.results.pop("人体骨架")
        self.results["_review"] = {"version": REVIEW_VERSION, "status": "completed",
                                   "tasks": ["综合题", "世界地图"]}
        identifier = self.record()
        self.engine.probe = lambda *args: self.fail("Completed subset must not be sent again")
        summary = review_history(self.engine, self.config, test_ids=[identifier])
        self.assertEqual((summary["completed"], summary["skipped"]), (0, 1))
