"""Offline tests for reusable AIHub routing evidence."""

import json
import tempfile
import unittest
from pathlib import Path

from core.aihub_automation import AutomationStore
from core.aihub_evidence import evidence_by_group
from core.aihub_quality import EXPECTED, PROMPT_VERSION
from core.aihub_visual_review import REVIEW_VERSION, SCORE_POLICY_VERSION


class EvidenceHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.store = AutomationStore(Path(self.temporary.name) / "history.sqlite3")
        self.scope = "isolated-scope"
        self.now = 2_000_000_000
        self.settings = {
            "model": "drawing-model", "fingerprint_model": "fingerprint-model",
            "effort": "low", "score_threshold": 80, "map_score_threshold": 75,
        }

    def tearDown(self):
        self.temporary.cleanup()

    def add_record(self, group, at, *, tasks=(), fingerprint=None, status="passed",
                   model="drawing-model", binding=True, expected=None, started=None,
                   source_group=True, run_id=None, fingerprint_only=False):
        answer = {"_review": {"status": "completed", "version": REVIEW_VERSION}}
        if source_group:
            answer["_review"]["source_group_id"] = group if binding else group + 1
        elif not binding:
            answer["_review"]["binding_unconfirmed"] = True
        for name, score, image in tasks:
            answer[name] = {
                "score": score, "status": "passed" if score >= (75 if name == "世界地图" else 80) else "failed",
                "reason": "offline fixture", "svg": image,
            }
        if fingerprint:
            answer["_fingerprint"] = fingerprint
        plan = expected or ({"fingerprint_only": True} if fingerprint_only else {
            **EXPECTED, "prompt_version": PROMPT_VERSION,
            "score_policy": SCORE_POLICY_VERSION, "review_version": REVIEW_VERSION,
            "map_score_threshold": 75, "score_threshold": 80,
        })
        with self.store.connect() as connection:
            cursor = connection.execute(
                "INSERT INTO tests(scope,group_id,model,effort,started,finished,status,reserved,"
                "answer,expected,detail,run_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.scope, group, model, "low", at - 300 if started is None else started,
                 at, status, 0,
                 json.dumps(answer), json.dumps(plan), "fixture", run_id),
            )
            return cursor.lastrowid

    @staticmethod
    def svg(width, height):
        return f'<svg width="{width}" height="{height}"><rect width="1" height="1"/></svg>'

    def add_fingerprint(self, at, outcome="passed", group=7, model=None):
        if outcome == "passed":
            sample = {"status": "scored", "prediction": model or "fingerprint-model",
                      "requested_model": model or "fingerprint-model", "in_reference": True,
                      "confidence": 0.91, "sampled_at": at}
        elif outcome == "failed":
            sample = {"status": "scored", "prediction": "different-model",
                      "requested_model": model or "fingerprint-model", "in_reference": True,
                      "confidence": 0.93, "sampled_at": at}
        else:
            sample = {"status": "timeout", "requested_model": model or "fingerprint-model",
                      "sampled_at": at}
        return self.add_record(group, at, fingerprint=sample)

    def evidence(self, band="normal", settings=None):
        return evidence_by_group(self.store, self.scope, settings or self.settings, band, self.now)

    def test_cross_round_complete_evidence_and_configurable_ttls(self):
        self.add_fingerprint(self.now - 100)
        self.add_record(7, self.now - 90, tasks=[("世界地图", 80, self.svg(800, 400))])
        self.add_record(7, self.now - 80, tasks=[("人体骨架", 85, self.svg(800, 1600))])
        record = self.evidence()["7"]
        self.assertTrue(record["eligible"])
        self.assertFalse(record["temporary"])
        self.assertEqual(record["map"]["score"], 80)
        self.assertTrue(record["recent"])
        self.assertEqual(record["fingerprint"]["confidence"], 0.91)

        short = self.evidence(settings={**self.settings, "normal_fp_ttl": 1})["7"]
        self.assertFalse(short["fingerprint"]["valid"])
        self.assertFalse(short["eligible"])

    def test_unknown_drawing_preserves_pass_and_records_attempt_time(self):
        self.add_fingerprint(self.now - 100)
        self.add_record(7, self.now - 90, tasks=[("世界地图", 88, self.svg(800, 400))])
        self.add_record(7, self.now - 20, tasks=[])
        record = self.evidence()["7"]
        self.assertEqual(record["map"]["status"], "passed")
        self.assertEqual(record["map"]["latest_status"], "unknown")
        self.assertEqual(record["map"]["last_attempt_at"], self.now - 20)
        self.assertEqual(record["map"]["latest_id"], 3)
        self.assertTrue(record["temporary"])

    def test_new_failure_blocks_until_that_item_passes(self):
        self.add_fingerprint(self.now - 100)
        self.add_record(7, self.now - 80, tasks=[("世界地图", 88, self.svg(800, 400))])
        self.add_record(7, self.now - 60, tasks=[("人体骨架", 85, self.svg(800, 1600))])
        self.add_record(7, self.now - 40, tasks=[("人体骨架", 20, self.svg(800, 1600))], status="failed")
        blocked = self.evidence()["7"]
        self.assertTrue(blocked["failed"])
        self.assertFalse(blocked["eligible"])
        self.add_record(7, self.now - 20, tasks=[("人体骨架", 90, self.svg(800, 1600))])
        recovered = self.evidence()["7"]
        self.assertFalse(recovered["failed"])
        self.assertTrue(recovered["eligible"])

    def test_unknown_latest_fingerprint_cannot_qualify_as_backup(self):
        self.add_fingerprint(self.now - 100, "passed")
        self.add_record(7, self.now - 90, tasks=[("世界地图", 88, self.svg(800, 400))])
        self.add_fingerprint(self.now - 20, "unknown")
        record = self.evidence()["7"]
        self.assertEqual(record["fingerprint"]["latest_status"], "unknown")
        self.assertFalse(record["fingerprint"]["valid"])
        self.assertFalse(record["temporary"])

    def test_real_fingerprint_only_record_without_review_metadata_is_read(self):
        sample = {"status": "scored", "prediction": "fingerprint-model",
                  "requested_model": "fingerprint-model", "in_reference": True,
                  "confidence": 0.91, "sampled_at": self.now - 30}
        run_id = self.store.start_run(
            self.scope, {"id": "main", "group_id": 7},
            {"id": "test", "group_id": 7}, self.now - 50,
        )
        self.store.finish_run(self.scope, run_id,
                              [{"id": "main", "group_id": 7}, {"id": "test", "group_id": 7}],
                              "fixture", self.now - 20)
        self.add_record(7, self.now - 20, fingerprint=sample, status="fingerprint",
                        source_group=False, run_id=run_id, fingerprint_only=True)
        record = self.evidence()["7"]["fingerprint"]
        self.assertTrue(record["valid"])
        self.assertEqual(record["latest_status"], "passed")

    def test_fingerprint_only_main_key_binding_is_attributed_to_main_role(self):
        sample = {"status": "scored", "prediction": "fingerprint-model",
                  "requested_model": "fingerprint-model", "in_reference": True,
                  "confidence": 0.91, "sampled_at": self.now - 30}
        before = [{"id": "main", "group_id": 7}, {"id": "test", "group_id": 8}]
        after = [{"id": "main", "group_id": 7}, {"id": "test", "group_id": 8}]
        run_id = self.store.start_run(self.scope, *before, self.now - 50)
        self.store.finish_run(self.scope, run_id, after, "fixture", self.now - 20)
        self.add_record(7, self.now - 20, fingerprint=sample, status="fingerprint",
                        source_group=False, run_id=run_id, fingerprint_only=True)
        self.assertTrue(self.evidence()["7"]["fingerprint"]["valid"])

    def test_late_arriving_old_fingerprint_does_not_replace_newer_sample(self):
        older = {"status": "scored", "prediction": "different-model",
                 "requested_model": "fingerprint-model", "in_reference": True,
                 "confidence": 0.92, "sampled_at": self.now - 100}
        newer = {"status": "scored", "prediction": "fingerprint-model",
                 "requested_model": "fingerprint-model", "in_reference": True,
                 "confidence": 0.88, "sampled_at": self.now - 50}
        self.add_record(7, self.now - 10, fingerprint=older)
        newer_id = self.add_record(7, self.now - 20, fingerprint=newer)
        item = self.evidence()["7"]["fingerprint"]
        self.assertEqual(item["latest_id"], newer_id)
        self.assertEqual(item["last_attempt_at"], self.now - 50)
        self.assertTrue(item["valid"])

    def test_unknown_fingerprint_attempt_does_not_clear_prior_failure(self):
        self.add_fingerprint(self.now - 80, "failed")
        unknown_id = self.add_fingerprint(self.now - 20, "unknown")
        item = self.evidence()["7"]["fingerprint"]
        self.assertEqual(item["latest_status"], "unknown")
        self.assertEqual(item["latest_id"], unknown_id)
        self.assertEqual(item["status"], "failed")
        self.assertTrue(self.evidence()["7"]["failed"])

    def test_one_unknown_image_attempt_does_not_clear_prior_failure(self):
        self.add_record(7, self.now - 60,
                        tasks=[("世界地图", 20, self.svg(800, 400))], status="failed")
        unknown_id = self.add_record(7, self.now - 20, tasks=[("人体骨架", 85, self.svg(800, 1600))])
        item = self.evidence()["7"]["map"]
        self.assertEqual(item["status"], "failed")
        self.assertEqual(item["latest_status"], "unknown")
        self.assertEqual(item["latest_id"], unknown_id)
        self.assertTrue(self.evidence()["7"]["failed"])

    def test_binding_and_model_must_match_and_cancelled_is_ignored(self):
        self.add_fingerprint(self.now - 100)
        self.add_record(7, self.now - 80, tasks=[("世界地图", 88, self.svg(800, 400))],
                        binding=False)
        self.add_record(7, self.now - 70, tasks=[("世界地图", 88, self.svg(800, 400))],
                        model="unrequested-model")
        cancelled = {"status": "cancelled", "requested_model": "fingerprint-model",
                     "sampled_at": self.now - 10}
        self.add_record(7, self.now - 10, fingerprint=cancelled, status="cancelled")
        record = self.evidence()["7"]
        self.assertEqual(record["map"]["status"], "unknown")
        self.assertTrue(record["fingerprint"]["valid"])

    def test_high_probe_model_is_an_additional_accepted_drawing_model(self):
        self.add_fingerprint(self.now - 100)
        self.add_record(7, self.now - 80, tasks=[("世界地图", 88, self.svg(800, 400))],
                        model="high-drawing-model")
        settings = {**self.settings, "high_probe_model": "high-drawing-model"}
        self.assertEqual(self.evidence("high", settings)["7"]["map"]["status"], "passed")
        self.assertEqual(self.evidence("normal", settings)["7"]["map"]["status"], "passed")

    def test_finished_cutoff_includes_runs_started_before_the_window(self):
        self.add_fingerprint(self.now - 100)
        self.add_record(7, self.now - 50, tasks=[("世界地图", 88, self.svg(800, 400))],
                        started=self.now - 7 * 60 * 60)
        self.assertEqual(self.evidence()["7"]["map"]["status"], "passed")

    def test_expired_attempt_still_reports_latest_id_and_time(self):
        self.add_record(7, self.now - 5 * 60 * 60,
                        tasks=[("世界地图", 88, self.svg(800, 400))])
        record = self.evidence()["7"]["map"]
        self.assertFalse(record["valid"])
        self.assertEqual(record["last_attempt_at"], self.now - 5 * 60 * 60)
        self.assertEqual(record["latest_id"], record["id"])

    def test_expired_recovery_does_not_resurface_the_older_failure(self):
        self.add_record(7, self.now - 5 * 60 * 60,
                        tasks=[("世界地图", 20, self.svg(800, 400))], status="failed")
        self.add_record(7, self.now - 4 * 60 * 60,
                        tasks=[("世界地图", 88, self.svg(800, 400))])
        record = self.evidence()["7"]["map"]
        self.assertFalse(record["valid"])
        self.assertEqual(record["status"], "unknown")
        self.assertEqual(record["latest_status"], "passed")
        self.assertFalse(self.evidence()["7"]["failed"])

    def test_high_model_failure_remains_blocking_after_frequency_drops(self):
        settings = {**self.settings, "high_probe_model": "gpt-6.3-astra"}
        self.add_record(7, self.now - 30,
                        tasks=[("世界地图", 20, self.svg(800, 400))],
                        model="gpt-6.3-astra", status="failed")
        record = evidence_by_group(self.store, self.scope, settings, "normal", self.now)["7"]
        self.assertEqual(record["map"]["latest_status"], "failed")
        self.assertTrue(record["failed"])
        self.assertFalse(record["eligible"])

    def test_fingerprint_only_failure_is_kept_for_six_hour_sweep(self):
        self.add_fingerprint(self.now - 5 * 60 * 60, "failed")
        record = self.evidence()["7"]
        self.assertEqual(record["fingerprint"]["latest_status"], "failed")
        self.assertTrue(record["failed"])

    def test_invalid_fingerprint_timestamp_is_ignored(self):
        sample = {"status": "scored", "prediction": "fingerprint-model",
                  "requested_model": "fingerprint-model", "in_reference": True,
                  "confidence": 0.91, "sampled_at": self.now + 30}
        self.add_record(7, self.now - 10, fingerprint=sample)
        record = self.evidence()["7"]["fingerprint"]
        self.assertIsNone(record["latest_id"])
        self.assertEqual(record["latest_status"], "unknown")

    def test_archived_fingerprint_summary_remains_available(self):
        test_id = self.add_fingerprint(self.now - 40)
        with self.store.connect() as connection:
            row = connection.execute("SELECT answer FROM tests WHERE id=?", (test_id,)).fetchone()
            connection.execute(
                "INSERT INTO iq_result_summaries(test_id,version,payload) VALUES(?,?,?)",
                (test_id, 1, row["answer"]),
            )
            connection.execute(
                "UPDATE tests SET answer=NULL,payload_archived_at=? WHERE id=?",
                (self.now - 1, test_id),
            )
        self.assertTrue(self.evidence()["7"]["fingerprint"]["valid"])


if __name__ == "__main__":
    unittest.main()
