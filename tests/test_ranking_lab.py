import json
from pathlib import Path
import tempfile
import unittest

from core.ranking_lab import project_snapshot, export_page


class RankingExportTests(unittest.TestCase):
    def snapshot(self):
        return {"success": True, "reference_model": "model-a", "fetched_at": 10,
                "access_token": "MUST_NOT_EXPORT", "all_providers": [{
                    "code": "group</script><script>bad()</script>",
                    "rate_multiplier": .05, "availability_status": "healthy",
                    "cache_hit_rate_by_range": {"1h": 0, "6h": 90},
                    "success_rate_by_range": {"1h": 99},
                    "effective_multiplier_by_range": {"1h": .07},
                    "effective_input_price": .08,
                    "average_duration_ms_by_range": {"1h": 2530},
                    "password": "MUST_NOT_EXPORT"}]}

    def test_whitelist_units_missing_and_real_zero(self):
        result = project_snapshot(self.snapshot())
        row = result["rows"][0]
        self.assertEqual(row["windows"]["1h"]["cache"], 0)
        self.assertEqual(row["windows"]["1h"]["latency"], 2.53)
        self.assertEqual(row["windows"]["1h"]["price"], .08)
        self.assertIsNone(row["windows"]["6h"]["price"])
        self.assertIsNone(row["windows"]["7d"]["success"])
        self.assertIsNone(row["windows"]["1h"]["report_ratio"])
        self.assertNotIn("MUST_NOT_EXPORT", json.dumps(result))

    def test_export_script_injection_and_offline_assets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "ranking-lab.html").write_text(
                '<script id="ranking-data" type="application/json">__RANKING_DATA__</script>'
                '<script>__RANKING_SCRIPT__</script>', encoding="utf-8")
            (root / "ranking-lab.js").write_text("void 0;", encoding="utf-8")
            output = export_page([self.snapshot()], root / "out.html", asset_dir=root)
            text = output.read_text(encoding="utf-8")
            self.assertEqual(text.count("</script>"), 2)
            self.assertNotIn("MUST_NOT_EXPORT", text)
            self.assertIn("\\u003c/script", text)
            self.assertNotIn("__RANKING_", text)


if __name__ == "__main__":
    unittest.main()
