"""Exact user prompts and image-only replies follow the normal benchmark paths."""

import base64
import json
import os
import struct
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import QApplication

from core.aihub_automation import ProbeError, options, quality_expected, response_text, run_probe, stream_text
from core.aihub_quality import HISTORY_TASK_NAMES, IMAGE_ONLY_SUFFIX, LEGACY_EXPECTED, PROMPT_VERSION, TASKS, parse_drawing, png_size
from core.aihub_visual_review import (
    REVIEW_VERSION, apply_review_verdict, parse_review, review_input, score_assessment,
)
from core.iq_history_review import preview_record
from tests import test_key_roles


ORIGINALS = (
    "不要联网，不要调用外部数据，仅凭你已有的地理知识，用代码生成PNG（画布 `800x400`，纯黑背景，纯白填充）画一张世界地图。",
    "不要联网，不要调用外部数据，仅凭你已有的人体解剖学知识，用代码生成一张 PNG（画布 800x1600 像素，纯黑背景），"
    "完整地绘制一具正面直立的 adult 人体骨架。\n\n"
    "- 绝不能使用单一颜色。你必须自主为不同的骨骼系统与邻接骨骼设计一套高对比度的多色方案。\n"
    "- 要求：通过不同的颜色来清晰展示骨骼之间的上下、左右、前后的衔接、重叠与层级关系。",
)


class ImageOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        image = QImage(30, 20, QImage.Format_ARGB32)
        image.fill(Qt.red)
        buffer = QBuffer()
        buffer.open(QIODevice.WriteOnly)
        image.save(buffer, "PNG")
        cls.png = bytes(buffer.data())
        cls.encoded = base64.b64encode(cls.png).decode("ascii")
        cls.source = "data:image/png;base64," + cls.encoded

    def setUp(self):
        test_key_roles.KeyRoleTests.setUp(self)
        self.addCleanup(self.engine.close)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected network request"))
        network.start()
        self.addCleanup(network.stop)

    def benchmark(self, answer):
        self.probe.side_effect = None
        self.probe.return_value = self.source
        self.engine.reviewer = lambda settings, key, results: {
            name: {"score": 90, "status": "passed", "reason": "visible image evidence",
                   **({"number": answer} if name == "综合题" else {})}
            for name, _, _ in TASKS}
        self.engine._account(self.config, options(self.config))
        return self.engine._run_benchmark(options(self.config), self.api.keys()[0], lambda: False)

    def test_generation_sends_only_verbatim_originals_and_one_suffix(self):
        self.benchmark(21)
        sent = [call.args[3] for call in self.probe.call_args_list]
        self.assertCountEqual(sent, [text + "\n" + IMAGE_ONLY_SUFFIX for text in ORIGINALS])
        self.assertTrue(all(text.count(IMAGE_ONLY_SUFFIX) == 1 for text in sent))
        self.assertEqual(quality_expected(self.settings)["prompt_version"], PROMPT_VERSION)

    def test_python_output_reaches_review_and_only_images_are_retained(self):
        code = 'from PIL import Image\nImage.new("RGB", (800, 400)).save("result.png")'
        self.probe.side_effect = None
        self.probe.return_value = "```python\n" + code + "\n```"
        self.engine._account(self.config, options(self.config))
        seen = []

        def draw(source, size, cancelled):
            self.assertEqual(source, code)
            self.assertFalse(cancelled())
            seen.append(size)
            return self.png

        self.engine.reviewer = lambda settings, key, results: {
            name: {"score": 90, "status": "passed", "reason": "visible image evidence"}
            for name, _, _ in TASKS if results[name].get("svg")}
        with patch("core.aihub_quality.render_python", side_effect=draw):
            results, outcome, _ = self.engine._run_benchmark(options(self.config), self.api.keys()[0], lambda: False)
        self.assertCountEqual(seen, [(800, 400), (800, 1600)])
        self.assertEqual(outcome, "passed")
        self.assertTrue(all(results[name].get("svg") and "raw_output" not in results[name] for name, _, _ in TASKS))

    def test_invalid_python_is_classified_before_local_launch(self):
        from core.aihub_quality import benchmark_image
        from core.iq_python_runner import RenderError

        with patch("core.aihub_quality.render_python") as renderer:
            with self.assertRaises(RenderError) as rejected:
                benchmark_image("```python\npass)\n```", "世界地图")
        self.assertEqual(rejected.exception.code, "render_syntax")
        renderer.assert_not_called()

    def test_png_renders_in_existing_svg_preview_and_visual_review(self):
        number, svg = parse_drawing(self.source, True)
        self.assertIsNone(number)
        # Reparse saved drawings as both the gallery and the reviewer do.
        _, svg = parse_drawing(svg, False)
        renderer = QSvgRenderer(QByteArray(svg.encode()))
        target = QImage(30, 20, QImage.Format_ARGB32)
        target.fill(Qt.black)
        painter = QPainter(target)
        renderer.render(painter)
        painter.end()
        self.assertEqual(target.pixelColor(10, 10).name(), "#ff0000")
        content = review_input({"综合题": {"svg": svg}}, ("综合题",))
        reviewed = next(part["image_url"] for part in content if part["type"] == "input_image")
        raster = QImage.fromData(base64.b64decode(reviewed.split(",", 1)[1]))
        self.assertEqual(raster.pixelColor(raster.width() // 2, raster.height() // 2).name(), "#ff0000")
        contract = json.loads(content[-1]["text"].split("\n", 1)[1])
        self.assertIsNone(contract["综合题"]["number"])

    def test_inline_image_response_shapes_and_streaming_keep_image_payload(self):
        shapes = (
            {"type": "output_image", "image_url": self.source},
            {"type": "image_url", "image_url": {"url": self.source}},
            {"type": "output_image", "b64_json": self.encoded},
        )
        for part in shapes:
            response = {"status": "completed", "output": [{"type": "message", "content": [part]}]}
            self.assertEqual(response_text(response, "responses"), self.source)
            lines = [b"data: " + json.dumps({"type": "response.completed", "response": response}).encode(), b""]
            self.assertEqual(stream_text(Mock(iter_lines=Mock(return_value=lines)), "responses"), self.source)
            chat = {"choices": [{"finish_reason": "stop", "message": {"content": [part]}}]}
            self.assertEqual(response_text(chat, "chat"), self.source)
        response = {"output": [{"type": "image_generation_call", "result": self.encoded}]}
        self.assertEqual(response_text(response, "responses"), self.source)
        event = {"choices": [{"delta": {"content": [shapes[1]]}, "finish_reason": "stop"}]}
        response = Mock(iter_lines=Mock(return_value=[b"data: " + json.dumps(event).encode(), b""]))
        self.assertEqual(stream_text(response, "chat"), self.source)

    def test_raw_png_http_response_is_read_without_executing_code(self):
        response = Mock(status_code=200, headers={"Content-Type": "image/png"})
        response.iter_content.return_value = [self.png]
        session = Mock(post=Mock(return_value=response))
        result = run_probe("https://aihub.dog", "fixture", self.settings, TASKS[1][2], session=session)
        self.assertEqual(result, self.source)
        self.assertEqual(session.post.call_args.kwargs["json"]["input"][0]["content"][0]["text"], TASKS[1][2])
        self.assertNotIn("tools", session.post.call_args.kwargs["json"])

    def test_invalid_oversized_and_external_images_are_rejected(self):
        for source in ("data:image/png;base64,notPNG", "data:image/png;base64,%%%"):
            with self.assertRaises(ValueError):
                png_size(source)
        oversized = self.png[:16] + struct.pack(">II", 100000, 100000) + self.png[24:]
        with self.assertRaisesRegex(ValueError, "尺寸"):
            png_size("data:image/png;base64," + base64.b64encode(oversized).decode())
        with self.assertRaises(ProbeError):
            response_text({"output": [{"type": "message", "content": [
                {"type": "output_image", "image_url": "https://example.invalid/image.png"}]}]}, "responses")

    def test_inline_png_runs_both_tasks_and_is_visible_in_history(self):
        results, outcome, _ = self.benchmark(None)
        self.assertEqual(outcome, "passed")
        self.assertEqual(set(results), {"世界地图", "人体骨架", "_review"})
        now = time.time()
        test_id = self.store.reserve(self.scope, 1, self.settings, "questions",
                                     quality_expected(self.settings), now, manual=True)
        self.store.finish(test_id, outcome, json.dumps(results), "fixture", now + 1)
        record = self.store.record(self.scope, test_id)
        self.assertEqual(preview_record(record, 80)["status"], "passed")
        self.assertTrue(all(item["image_available"] for item in record["score_evidence"].values()))

    def test_review_never_overwrites_a_known_wrong_answer_with_21(self):
        for number, verdict_number, expected in ((22, 21, 22), (21, 22, 22), (None, 21, 21), (21, None, 21)):
            item = {"number": number}
            apply_review_verdict(item, {"number": verdict_number})
            self.assertEqual(item["number"], expected)
        for invalid in (True, "21", 21.0):
            with self.assertRaises(ValueError):
                parse_review(json.dumps({"综合题": {"score": 90, "status": "passed", "reason": "visible",
                                                     "number": invalid}}), ("综合题",), require_scores=True)

    def test_historical_review_answer_merging_preserves_wrong_original(self):
        results, _, _ = self.benchmark(None)
        results["综合题"] = {**results["世界地图"], "number": 22}
        now = time.time()
        test_id = self.store.reserve(self.scope, 1, self.settings, "questions",
                                     LEGACY_EXPECTED, now, manual=True)
        self.store.finish(test_id, "failed", json.dumps(results), "fixture", now + 1)
        verdicts = {name: {"score": 95, "status": "passed", "reason": "recheck",
                          **({"number": 21} if name == "综合题" else {})} for name in HISTORY_TASK_NAMES}
        with self.store.connect() as connection:
            connection.execute(
                "INSERT INTO iq_reviews(test_id,scope,version,started,finished,state,verdicts,outcome,detail,model,reserved) "
                "VALUES(?,?,?,?,?,'completed',?,'passed','fixture','fixture',0)",
                (test_id, self.scope, REVIEW_VERSION, now, now + 2, json.dumps(verdicts)))
        record = self.store.record(self.scope, test_id)
        self.assertEqual(json.loads(record["answer"])["综合题"]["number"], 22)
        self.assertEqual(preview_record(record, 80)["status"], "failed")


if __name__ == "__main__":
    unittest.main()
