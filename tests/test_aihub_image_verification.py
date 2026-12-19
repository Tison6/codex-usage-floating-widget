"""Official image review results keep their own identity and publication time."""

from datetime import datetime
import unittest
from unittest.mock import Mock, patch

from core.aihub_client import parse_iso_timestamp
from tests import test_aihub_reference_model as fixtures


class ImageVerificationTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ReferenceModelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.client = fixture.client
        self.items = fixture.items
        for rows in self.items.values():
            rows[0]["detections_enabled"] = True
        self.media = {"id": "image-1", "published_at": "2026-12-02T00:15:00Z",
                      "verification": "degraded", "presentation": {"image": {"url": "/image.svg"}}}
        self.media_response = Mock(status_code=200)
        self.media_response.json.side_effect = lambda: {"data": {
            "items": [{"group_id": 1, "media": self.media}],
            "verification": [{"group_id": 1, "cells": "ppd"}],
        }}

        def get(url, **kwargs):
            if url.endswith("/media"):
                return self.media_response
            return fixture.get(url, **kwargs)

        self.client.session.get.side_effect = get

    def test_generation_success_does_not_override_degraded_image_review(self):
        result = self.client.fetch_data(model=fixtures.ALPHA)
        provider = result["all_providers"][0]
        self.assertEqual(provider["detection_status"], "passed")
        self.assertEqual(provider["candy_status"], "correct")
        self.assertEqual(provider["image_verification_status"], "degraded")
        self.assertEqual(provider["image_verification_color"], "#EF4444")
        self.assertEqual(provider["image_url"], self.client.BASE_URL + "/image.svg")
        self.media_response.close.assert_called_once()

    def test_untimed_cells_never_create_historical_events(self):
        self.media.pop("published_at")
        self.media["verification"] = "passed"
        self.client.fetch_data(model=fixtures.ALPHA)
        records = self.client._history_load("S001-Pro")
        self.assertFalse(any("image_verification" in row for row in records))

    def test_official_verification_is_written_at_its_own_real_timestamp(self):
        self.client.fetch_data(model=fixtures.ALPHA)
        records = self.client._history_load("S001-Pro")
        image = next(row for row in records if "image_verification" in row)
        self.assertEqual(image["t"], parse_iso_timestamp(self.media["published_at"]))
        self.assertEqual(image["image_result_id"], "image-1")
        self.assertNotIn("det", image)

    def test_optional_media_failure_keeps_ranked_metrics_and_explains_unknown(self):
        self.media_response.status_code = 503
        result = self.client.fetch_data(model=fixtures.ALPHA)
        self.assertTrue(result["success"])
        self.assertTrue(result["verification_warning"])
        self.assertEqual(result["all_providers"][0]["image_verification_status"], "unverified")
        self.media_response.close.assert_called_once()

    def test_third_timeline_layer_counts_only_known_verdicts(self):
        now = datetime.now().replace(hour=23, minute=50, second=0, microsecond=0).timestamp()
        today = datetime.fromtimestamp(now).replace(hour=0, minute=0).timestamp()
        for hour, state in ((1, "passed"), (2, "degraded"), (3, "unverified")):
            self.client._history_upsert("S001-Pro", {
                "t": today + hour * 3600, "image_verification": state,
                "image_result_id": str(hour),
            })
        self.client._save_metrics_history()
        with patch("core.aihub_client.time.time", return_value=now):
            timeline = self.client.get_provider_timeline_data("S001-Pro", days=1)
        day = timeline["daily_rows"][0]
        self.assertEqual((day["image_passed"], day["image_total"], day["image_rate_str"]), (1, 2, "50.0%"))
        self.assertEqual(day["slots"][2]["image_status"], "passed")
        self.assertEqual(day["slots"][4]["image_status"], "degraded")
        self.assertEqual(day["slots"][6]["image_status"], "unverified")
        self.assertEqual(day["slots"][2]["image_result_id"], "1")
        self.assertNotEqual(day["slots"][2]["det_status"], "passed")

    def test_image_metadata_pagination_repeated_cursor_stops_and_closes(self):
        response = Mock(status_code=200)
        response.json.return_value = {"data": {"items": [self.media], "next_cursor": "same"}}
        self.client.session.get = Mock(return_value=response)
        images = self.client.get_provider_history_images(1)
        self.assertLessEqual(self.client.session.get.call_count, 2)
        self.assertEqual(response.close.call_count, self.client.session.get.call_count)
        self.assertTrue(images)
        self.assertEqual(images[0]["verification"], "degraded")


if __name__ == "__main__":
    unittest.main()
