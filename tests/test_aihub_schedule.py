import unittest

from core.aihub_schedule import plan


class PatrolScheduleTests(unittest.TestCase):
    def setUp(self):
        self.now = 10_000_000
        self.settings = {
            "mode": "patrol",
            "patrol_result_ttl_minutes": 30,
            "high_fp_ttl": 15,
            "high_standby_fp_minutes": 10,
            "high_standby_image_minutes": 20,
            "high_image_minutes": 10,
            "high_recent_ttl": 30,
            "high_image_ttl": 60,
            "high_interval_minutes": 5,
            "high_probe_model": "",
            "fingerprint_model": "fingerprint-model",
            "model": "drawing-model",
        }

    @staticmethod
    def row(group_id):
        return {"group_id": group_id, "code": f"group-{group_id}"}

    @staticmethod
    def evidence(fp_at=0, *, valid=True, image_at=0):
        return {
            "fingerprint": {"last_attempt_at": fp_at, "valid": valid},
            "map": {"last_attempt_at": image_at},
            "skeleton": {"last_attempt_at": image_at},
        }

    def schedule(self, evidence):
        rows = [self.row(group_id) for group_id in evidence]
        return plan(rows, {str(key): value for key, value in evidence.items()},
                    "main", self.settings, "high", self.now)[1]

    def test_refreshes_never_sampled_expired_then_soon_to_expire(self):
        ttl = 15 * 60
        evidence = {
            1: self.evidence(),
            2: self.evidence(self.now - ttl - 60),
            3: self.evidence(self.now - ttl + 1),
            4: self.evidence(self.now - int(ttl * 0.8)),
        }

        queue = self.schedule(evidence)

        self.assertEqual([task["group_id"] for task in queue], [1, 2, 3, 4])
        self.assertTrue(all(task["items"] == ["fingerprint"] for task in queue))

    def test_effective_ttl_uses_shorter_patrol_or_band_ttl(self):
        self.settings["patrol_result_ttl_minutes"] = 5
        evidence = {1: self.evidence(self.now - 4 * 60)}

        queue = self.schedule(evidence)

        self.assertEqual([task["group_id"] for task in queue], [1])

    def test_patrol_image_audit_waits_while_fingerprint_work_is_queued(self):
        evidence = {
            1: self.evidence(self.now - 14 * 60, image_at=self.now - 4 * 3600),
            2: self.evidence(self.now - 5 * 60, image_at=self.now - 4 * 3600),
        }

        queue = self.schedule(evidence)

        self.assertEqual([task["group_id"] for task in queue], [1])
        self.assertEqual(queue[0]["items"], ["fingerprint"])

    def test_image_audit_runs_after_fingerprints_are_fresh(self):
        evidence = {1: self.evidence(self.now - 5 * 60, image_at=self.now - 4 * 3600)}

        queue = self.schedule(evidence)

        self.assertEqual([task["group_id"] for task in queue], [1])
        self.assertIn(queue[0]["items"][0], ("map", "skeleton"))
        self.assertEqual(queue[0]["reason"], "巡查抽图")


if __name__ == "__main__":
    unittest.main()
