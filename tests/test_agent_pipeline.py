from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import EXAMPLES  # noqa: F401  (ensures src is on sys.path)

from touchlearn.agent.agent import TouchLearnAgent
from touchlearn.agent.router import RouteDecision
from touchlearn.agent.scene import SceneGeneration
from touchlearn.agent.vision import VisionResult
from touchlearn.layout import build_layout
from touchlearn.model import diagram_from_dict
from touchlearn.paper import PAPER_ORDER
from touchlearn.schema import has_errors, validate_payload

SELECTION_ENV = {
    "TOUCHLEARN_LLM_PROVIDER": "tokenhub",
    "TOUCHLEARN_LLM_URL": "",
    "TOUCHLEARN_LLM_KEY": "sk-test",
    "TOUCHLEARN_LLM_MODEL": "deepseek-v4.1-flash",
    "TOUCHLEARN_VLM_PROVIDER": "",
    "TOUCHLEARN_VLM_URL": "",
    "TOUCHLEARN_VLM_KEY": "",
    "TOUCHLEARN_VLM_MODEL": "",
    "TOUCHLEARN_LLM_EFFORT": "",
    "TOUCHLEARN_SCENE_MODEL": "",
    "TOUCHLEARN_SCENE_EFFORT": "",
}


class AgentPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.agent = TouchLearnAgent(output_root=Path(self.temp.name))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_auto_route_to_scene_with_offline_template(self) -> None:
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "text": "画一个串联电路示意图：电池、开关、电阻和灯泡依次连接成回路。",
            }
        )
        self.assertEqual(draft["subject"], "scene")
        self.assertTrue(draft["ready"])
        self.assertEqual(draft["fields"]["template"], "circuit")
        self.assertEqual(draft["fields"]["summary"]["block_count"], 5)
        self.assertTrue(draft["fields"]["scene"]["blocks"])
        self.assertEqual(draft["fields"]["routing"]["subject"], "scene")

    def test_scene_build_writes_printable_bundle(self) -> None:
        draft = self.agent.analyze({"subject": "auto", "text": "画一个水循环流程图：蒸发、凝结、降水、收集。"})
        self.assertEqual(draft["subject"], "scene")
        with patch("touchlearn.agent.agent.synthesize_speech", return_value=(False, "test environment", None)):
            result = self.agent.build(draft["id"], public_base_url="http://127.0.0.1:8765")
        job_dir = Path(self.temp.name) / "jobs" / result["job_id"]
        self.assertTrue((job_dir / "model.stl").is_file())
        self.assertTrue((job_dir / "preview.svg").is_file())
        self.assertTrue((job_dir / "diagram.json").is_file())
        self.assertTrue((job_dir / "audio_script.txt").is_file())
        self.assertTrue((job_dir / "braille_map.md").is_file())
        map_text = (job_dir / "braille_map.md").read_text(encoding="utf-8")
        self.assertIn("GF 0019-2018", map_text)
        report = json.loads((job_dir / "compliance.json").read_text(encoding="utf-8"))
        self.assertTrue(report["printable"])
        self.assertEqual(report["counts"].get("FAIL", 0), 0)
        manifest = json.loads((job_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["subject"], "scene")
        self.assertEqual(manifest["mode"], "tactile_plate")
        self.assertIn("scene_summary", manifest["geometry"])
        script = (job_dir / "audio_script.txt").read_text(encoding="utf-8")
        self.assertIn("编号 1", script)
        diagram = json.loads((job_dir / "diagram.json").read_text(encoding="utf-8"))
        issues = validate_payload(diagram)
        self.assertFalse(has_errors(issues), msg=[issue.to_dict() for issue in issues])

    def test_chinese_plate_reports_cell_pitch_within_standard(self) -> None:
        draft = self.agent.analyze({"subject": "function", "expression": "x^2-2x-3", "paper": "A4"})
        with patch(
            "touchlearn.agent.agent.synthesize_speech", return_value=(False, "test environment", None)
        ):
            result = self.agent.build(draft["id"], public_base_url="http://127.0.0.1:8765")
        job_dir = Path(self.temp.name) / "jobs" / result["job_id"]
        report = json.loads((job_dir / "compliance.json").read_text(encoding="utf-8"))
        rules = {check["rule_id"]: check for check in report["checks"]}
        self.assertIn("braille.cell_pitch", rules)
        self.assertEqual(rules["braille.cell_pitch"]["status"], "PASS")
        self.assertIn("6.80", rules["braille.cell_pitch"]["measured"])
        self.assertIn("5.1–6.8", rules["braille.cell_pitch"]["message"])
        self.assertTrue(report["printable"])

    def test_robot_volume_nameplate_uses_chinese_braille(self) -> None:
        draft = self.agent.analyze(
            {
                "subject": "robot",
                "dof": 6,
                "link_length_mm": 90,
                "end_effector": "gripper",
                "output_mode": "volume",
                "target_height_mm": 150,
            }
        )
        self.assertTrue(draft["ready"], msg=draft.get("questions"))
        with patch(
            "touchlearn.agent.agent.synthesize_speech", return_value=(False, "test environment", None)
        ):
            result = self.agent.build(draft["id"], public_base_url="http://127.0.0.1:8765")
        job_dir = Path(self.temp.name) / "jobs" / result["job_id"]
        manifest = json.loads((job_dir / "manifest.json").read_text(encoding="utf-8"))
        nameplate = manifest["geometry"]["meta"]["nameplate"]
        self.assertEqual(nameplate["braille"], "机械臂")
        # A raised Latin nameplate cannot be read by touch, so the model no
        # longer carries an English "print" variant.
        self.assertNotIn("print", nameplate)

    def test_explicit_paper_reaches_every_plate_builder(self) -> None:
        cases = [
            ({"subject": "function", "expression": "x^2-2x-3", "paper": "A4"}, "A4"),
            ({"subject": "scene", "template": "triangle", "paper": "B4"}, "B4"),
            (
                {
                    "subject": "robot",
                    "dof": 6,
                    "end_effector": "gripper",
                    "output_mode": "relief",
                    "paper": "B4",
                },
                "B4",
            ),
        ]
        for payload, expected in cases:
            with self.subTest(subject=payload["subject"]):
                draft = self.agent.analyze(payload)
                self.assertTrue(draft["ready"], msg=draft.get("questions"))
                self.assertEqual(draft["fields"].get("paper"), expected)
                with patch(
                    "touchlearn.agent.agent.synthesize_speech",
                    return_value=(False, "test environment", None),
                ):
                    result = self.agent.build(draft["id"], public_base_url="http://127.0.0.1:8765")
                job_dir = Path(self.temp.name) / "jobs" / result["job_id"]
                diagram = json.loads((job_dir / "diagram.json").read_text(encoding="utf-8"))
                self.assertEqual(diagram["canvas"]["size"], expected)
                report = json.loads((job_dir / "compliance.json").read_text(encoding="utf-8"))
                self.assertTrue(report["printable"])

    def test_self_labelled_flowchart_fits_a5_without_duplicate_labels(self) -> None:
        draft = self.agent.analyze({"subject": "scene", "template": "flowchart"})
        self.assertTrue(draft["ready"])
        self.assertEqual(draft["fields"].get("paper"), "")
        with patch(
            "touchlearn.agent.agent.synthesize_speech",
            return_value=(False, "test environment", None),
        ):
            result = self.agent.build(draft["id"], public_base_url="http://127.0.0.1:8765")
        job_dir = Path(self.temp.name) / "jobs" / result["job_id"]
        diagram = json.loads((job_dir / "diagram.json").read_text(encoding="utf-8"))
        paper = diagram["canvas"]["size"]
        self.assertIn(paper, PAPER_ORDER)
        # Each flowchart block already draws its name as a braille primitive.
        # The old full-page pass ignored show_label=False and added a second
        # marker label, which crowded A5 and forced the sheet up to A4.  With
        # the duplicate suppressed, the same scene fits A5 on its real ink.
        self.assertEqual(paper, "A5")
        report = json.loads((job_dir / "compliance.json").read_text(encoding="utf-8"))
        self.assertTrue(report["printable"])
        self.assertEqual(report["counts"].get("FAIL", 0), 0)

    def test_edge_audio_is_recorded_and_wired_into_the_page(self) -> None:
        draft = self.agent.analyze({"subject": "auto", "text": "请画函数 y=x^2-2x-3 的图像"})

        def fake_speech(text: str, job_dir: object) -> tuple[bool, str, str]:
            (Path(job_dir) / "narration.mp3").write_bytes(b"ID3" + b"\x00" * 2048)
            return True, "edge ok", "narration.mp3"

        with patch("touchlearn.agent.agent.synthesize_speech", side_effect=fake_speech):
            result = self.agent.build(draft["id"], public_base_url="http://127.0.0.1:8765")
        job_dir = Path(self.temp.name) / "jobs" / result["job_id"]
        manifest = json.loads((job_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["audio"]["audio_file"], "narration.mp3")
        self.assertEqual(manifest["audio"]["audio_format"], "mp3")
        self.assertEqual(manifest["audio"]["engine"], "edge-tts")
        self.assertTrue(manifest["audio"]["wav_ready"])
        page = (job_dir / "audio.html").read_text(encoding="utf-8")
        self.assertIn('src="narration.mp3"', page)
        self.assertIn("下载音频", page)
        report = json.loads((job_dir / "compliance.json").read_text(encoding="utf-8"))
        check = next(item for item in report["checks"] if item["rule_id"] == "audio.script")
        self.assertEqual(check["status"], "PASS")

    def test_auto_function_from_text(self) -> None:
        draft = self.agent.analyze({"subject": "auto", "text": "请画函数 y=x^2-2x-3 的图像"})
        self.assertEqual(draft["subject"], "function")
        self.assertTrue(draft["ready"])
        self.assertIn("X^2-2X-3", draft["fields"]["expression"])

    def test_uploaded_text_document_drives_function_draft(self) -> None:
        content = "课堂练习：请画出函数 y=x^2-2x-3 的图像，并标出零点。".encode("utf-8")
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "files": [{"name": "worksheet.txt", "data": base64.b64encode(content).decode("ascii")}],
            }
        )
        self.assertEqual(draft["subject"], "function")
        self.assertTrue(draft["ready"])
        self.assertIn("X^2-2X-3", draft["fields"]["expression"])
        self.assertEqual(draft["files"][0]["document"]["ok"], True)

    def test_document_upload_prints_the_file_body_not_the_instruction(self) -> None:
        content = (
            "物理练习\n"
            "1、如图，质量 m 的物体沿倾角 alpha 的斜面匀速上滑。\n"
            "A、30 N\n"
            "B、40 N"
        ).encode("utf-8")
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "text": "把这份试卷完整打印成盲文",
                "files": [{"name": "sheet.txt", "data": base64.b64encode(content).decode("ascii")}],
            }
        )
        self.assertEqual(draft["subject"], "document")
        fields = draft["fields"]
        self.assertIn("沿倾角", fields["document_text"])
        self.assertNotIn("把这份试卷", fields["document_text"])
        self.assertEqual(
            [block["type"] for block in fields["document"]["blocks"] if block["type"] == "option"],
            ["option", "option"],
        )

    def test_function_worksheet_with_options_is_printed_as_a_page(self) -> None:
        content = (
            "课堂练习\n"
            "1、画出函数 y=x^2-2x-3 的图像，并标出零点。\n"
            "2、判断函数图象的开口方向。\n"
            "A、向上\n"
            "B、向下"
        ).encode("utf-8")
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "text": "打印整页",
                "files": [{"name": "worksheet.txt", "data": base64.b64encode(content).decode("ascii")}],
            }
        )
        self.assertEqual(draft["subject"], "document")
        self.assertIn("开口方向", draft["fields"]["document_text"])

    def test_uploaded_file_with_chinese_name_keeps_extension(self) -> None:
        content = "课堂练习：请画出函数 y=x^2-2x-3 的图像。".encode("utf-8")
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "files": [{"name": "路线图.txt", "data": base64.b64encode(content).decode("ascii")}],
            }
        )
        uploaded = draft["files"][0]
        self.assertEqual(uploaded["extension"], ".txt")
        self.assertEqual(uploaded["name"], "路线图.txt")
        self.assertEqual(uploaded["document"]["ok"], True)

    def test_uploaded_image_with_chinese_name_is_accepted(self) -> None:
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "files": [{"name": "尾翼图.png", "data": base64.b64encode(b"not-a-real-png").decode("ascii")}],
            }
        )
        uploaded = draft["files"][0]
        self.assertEqual(uploaded["extension"], ".png")
        self.assertEqual(uploaded["name"], "尾翼图.png")

    def test_uploaded_scene_json_is_used_directly(self) -> None:
        scene = {
            "title": "CUSTOM SCENE",
            "blocks": [
                {
                    "id": "circle",
                    "label": "CIRCLE",
                    "label_zh": "圆",
                    "primitives": [{"type": "circle", "cx": 50, "cy": 50, "r": 20}],
                }
            ],
        }
        content = json.dumps(scene, ensure_ascii=False).encode("utf-8")
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "files": [{"name": "scene.json", "data": base64.b64encode(content).decode("ascii")}],
            }
        )
        self.assertEqual(draft["subject"], "scene")
        self.assertTrue(draft["ready"])
        self.assertEqual(draft["fields"]["summary"]["block_count"], 1)
        self.assertTrue(any("scene.json" in note for note in draft["notes"]))

    def test_unsupported_request_is_refused(self) -> None:
        draft = self.agent.analyze({"subject": "auto", "text": "帮我写一篇关于春天的作文"})
        self.assertEqual(draft["subject"], "unsupported")
        self.assertFalse(draft["ready"])
        self.assertTrue(draft["questions"])

    def test_explicit_template_without_text(self) -> None:
        draft = self.agent.analyze({"subject": "auto", "template": "pythagorean"})
        self.assertEqual(draft["subject"], "scene")
        self.assertTrue(draft["ready"])
        self.assertEqual(draft["fields"]["template"], "pythagorean")

    def test_scene_title_override_reaches_build(self) -> None:
        draft = self.agent.analyze({"subject": "auto", "template": "triangle"})
        scene = dict(draft["fields"]["scene"])
        scene["title"] = "RIGHT TRIANGLE"
        with patch("touchlearn.agent.agent.synthesize_speech", return_value=(False, "test environment", None)):
            result = self.agent.build(
                draft["id"],
                overrides={"fields": {"scene": scene}},
                public_base_url="http://127.0.0.1:8765",
            )
        manifest = json.loads(
            (Path(self.temp.name) / "jobs" / result["job_id"] / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["title"], "RIGHT TRIANGLE")

    def test_analyze_threads_selection_and_records_llm(self) -> None:
        decision = RouteDecision("function", 0.95, "test route")
        candidate = {
            "ok": True,
            "expression": "X^2-2X-3",
            "provider": "llm:tokenhub",
            "model": "glm-5.3",
            "confidence": 0.9,
        }
        with (
            patch.dict(os.environ, SELECTION_ENV, clear=False),
            patch("touchlearn.agent.agent.classify_request", return_value=decision) as classify,
            patch("touchlearn.agent.agent.extract_function", return_value=candidate) as extract,
        ):
            draft = self.agent.analyze(
                {
                    "subject": "auto",
                    "text": "画一个二次函数",
                    "model": "glm-5.3",
                    "effort": "high",
                }
            )
        classify_kwargs = classify.call_args.kwargs
        self.assertEqual(classify_kwargs["model"], "glm-5.3")
        self.assertEqual(classify_kwargs["effort"], "high")
        self.assertEqual(classify_kwargs["vision_model"], "deepseek/deepseek-flash")
        extract_kwargs = extract.call_args.kwargs
        self.assertEqual(extract_kwargs["model"], "glm-5.3")
        self.assertEqual(extract_kwargs["effort"], "high")
        self.assertEqual(draft["subject"], "function")
        self.assertEqual(draft["fields"]["llm"]["model"], "glm-5.3")
        self.assertEqual(draft["fields"]["llm"]["effort"], "high")
        self.assertTrue(draft["fields"]["llm"]["requested"])

    def test_analyze_records_the_initial_default(self) -> None:
        decision = RouteDecision("function", 0.95, "test route")
        candidate = {
            "ok": True,
            "expression": "sin(x)",
            "provider": "llm:tokenhub",
            "model": "deepseek-v4.1-flash",
            "confidence": 0.8,
        }
        with (
            patch.dict(os.environ, SELECTION_ENV, clear=False),
            patch("touchlearn.agent.agent.classify_request", return_value=decision),
            patch("touchlearn.agent.agent.extract_function", return_value=candidate),
        ):
            draft = self.agent.analyze({"subject": "auto", "text": "画一个正弦曲线"})
        self.assertEqual(draft["fields"]["llm"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(draft["fields"]["llm"]["effort"], "low")
        self.assertFalse(draft["fields"]["llm"]["requested"])

    def test_analyze_rejects_an_unknown_model_before_calling_llm(self) -> None:
        with patch.dict(os.environ, SELECTION_ENV, clear=False):
            with self.assertRaisesRegex(ValueError, "不支持所选模型"):
                self.agent.analyze(
                    {
                        "subject": "auto",
                        "text": "画一个串联电路示意图",
                        "model": "not-offered",
                    }
                )

    def test_image_scene_uses_the_vision_model_from_the_selection(self) -> None:
        decision = RouteDecision("scene", 0.9, "test route")
        with (
            patch.dict(os.environ, SELECTION_ENV, clear=False),
            patch("touchlearn.agent.agent.classify_request", return_value=decision),
            patch(
                "touchlearn.agent.agent.generate_scene",
                return_value=SceneGeneration(False, message="stop"),
            ) as generate,
        ):
            self.agent.analyze(
                {
                    "subject": "auto",
                    "text": "把这张图简化成触觉示意图",
                    "files": [{"name": "drawing.png", "data": base64.b64encode(b"not-a-real-png").decode("ascii")}],
                    "model": "glm-5.3",
                    "effort": "medium",
                }
            )
        kwargs = generate.call_args.kwargs
        self.assertEqual(kwargs["model"], "deepseek/deepseek-flash")
        self.assertEqual(kwargs["effort"], "medium")

    def test_photo_of_a_worksheet_is_transcribed_as_a_page(self) -> None:
        """A photo plus “打印这页” is typesetting, not a redraw.

        The page reader returns the printed body and a figure; both must reach
        the document draft, and the user's instruction must never become the
        body.
        """
        page = VisionResult(
            True,
            True,
            data={
                "title": "斜面练习",
                "body": "如图，物体沿斜面匀速上滑。\n[[图]]\nA、30 N\nB、40 N",
                "has_figure": True,
                "figure_kind": "scene",
                "figure": {
                    "title": "slope",
                    "title_zh": "斜面",
                    "blocks": [
                        {
                            "id": "b1",
                            "primitives": [{"type": "line", "points": [[10, 80], [90, 80]]}],
                        }
                    ],
                },
                "caption": "图1 斜面",
                "notes": [],
                "questions": [],
                "confidence": 0.9,
            },
            confidence=0.9,
            provider="test",
        )
        with patch("touchlearn.agent.agent.interpret_page", return_value=page) as reader:
            draft = self.agent.analyze(
                {
                    "subject": "auto",
                    "text": "打印这页试卷",
                    "files": [
                        {"name": "page.png", "data": base64.b64encode(b"not-a-real-png").decode("ascii")}
                    ],
                }
            )
        reader.assert_called_once()
        self.assertEqual(draft["subject"], "document")
        fields = draft["fields"]
        self.assertIn("沿斜面匀速上滑", fields["document_text"])
        self.assertNotIn("打印这页试卷", fields["document_text"])
        figure_blocks = [
            block for block in fields["document"]["blocks"] if block["type"] == "figure"
        ]
        self.assertEqual(len(figure_blocks), 1)
        self.assertIn("scene", figure_blocks[0])

    def test_standalone_problem_image_defaults_to_page_transcription(self) -> None:
        """A text-free prompt must still transcribe the uploaded question page.

        The composer box is empty and the image has no instruction attached, so
        the old path let the classifier call it a scene and printed only the
        figure.  In tactile-textbook mode the image itself is the page: the
        vision reader transcribes its body, keeps the figure, and the document
        engine typesets both.
        """
        page = VisionResult(
            True,
            True,
            data={
                "title": "负折射率材料双棱镜光路",
                "body": "1、如图，单色光射入负折射率材料制成的双棱镜。\\n[[图]]\\nA、向左偏折\\nB、向右偏折",
                "has_figure": True,
                "figure_kind": "scene",
                "figure": {
                    "title": "prism",
                    "title_zh": "双棱镜",
                    "blocks": [
                        {
                            "id": "b1",
                            "primitives": [{"type": "line", "points": [[10, 80], [90, 80]]}],
                        }
                    ],
                },
                "caption": "图1 双棱镜光路",
                "notes": [],
                "questions": [],
                "confidence": 0.9,
            },
            confidence=0.9,
            provider="test",
        )
        decision = RouteDecision("scene", 0.8, "image only")
        with (
            patch("touchlearn.agent.agent.classify_request", return_value=decision),
            patch("touchlearn.agent.agent.interpret_page", return_value=page) as reader,
        ):
            draft = self.agent.analyze(
                {
                    "subject": "auto",
                    "text": "",
                    "generation_modes": ["tactile"],
                    "files": [
                        {"name": "物理题目示例.png", "data": base64.b64encode(b"not-a-real-png").decode("ascii")}
                    ],
                }
            )
        reader.assert_called_once()
        self.assertEqual(draft["subject"], "document")
        fields = draft["fields"]
        self.assertIn("单色光射入", fields["document_text"])
        self.assertIn("向左偏折", fields["document_text"])
        figure_blocks = [
            block for block in fields["document"]["blocks"] if block["type"] == "figure"
        ]
        self.assertEqual(len(figure_blocks), 1)
        self.assertEqual(fields["routing"]["subject"], "document")
        # The editable figure list must round-trip: the frontend renders this
        # JSON and sends it back on preview/build.  An empty list dropped the
        # page's diagram and produced three text-only pages.
        self.assertEqual(len(fields["figures"]), 1)
        figure = fields["figures"][0]
        self.assertEqual(figure["text"], "图1 双棱镜光路")
        self.assertIn("scene", figure)
        preview = self.agent.preview_document(
            {
                "document_text": fields["document_text"],
                "title": fields.get("title") or "",
                "subtitle": fields.get("subtitle") or "",
                "paper": fields.get("paper") or "",
                "figures": fields["figures"],
            }
        )
        self.assertEqual(int(preview["stats"].get("figures") or 0), 1)

    def test_custom_paper_keeps_figure_by_shrinking_it(self) -> None:
        """A custom 150x160 sheet must not turn a full question into "no body".

        Repro of the reported bug: the default 80 mm figure plus its caption is
        about 95 mm tall, but this sheet leaves roughly 91 mm for the body, so
        the whole draft used to fail instead of placing a slightly smaller
        figure.
        """
        draft = self.agent.analyze(
            {
                "subject": "document",
                "text": "一、题目\n[[图]]\n10、隐身技术中要用到一种负折射率材料。",
                "paper": "自定义150×160",
                "figures": [
                    {"template": "circuit", "text": "负折射率直角三棱镜", "height_mm": 80}
                ],
            }
        )
        self.assertEqual(draft["subject"], "document")
        fields = draft["fields"]
        self.assertIsNotNone(fields.get("document"))
        self.assertIn("隐身技术", fields.get("document_text", ""))
        self.assertEqual(int(fields["document_stats"].get("figures") or 0), 1)
        figures = [
            line
            for page in fields["document_pages"]
            for line in page["lines"]
            if line["kind"] == "figure"
        ]
        self.assertEqual(len(figures), 1)
        self.assertLess(figures[0]["height_mm"], 80.0)
        self.assertGreaterEqual(figures[0]["height_mm"], 40.0)
        self.assertTrue(
            any("已缩到" in note for note in draft["notes"]), draft["notes"]
        )

    def test_only_figure_instruction_skips_page_transcription(self) -> None:
        """The "只打印图形" choice must not transcribe the page text.

        That wording contains document words ("打印", "文字"), so classification
        still says document.  The explicit figure-only intent has to win,
        otherwise the option silently builds the full page again.
        """
        decision = RouteDecision("document", 0.8, "wording contains 打印/文字")
        with (
            patch("touchlearn.agent.agent.classify_request", return_value=decision),
            patch("touchlearn.agent.agent.interpret_page") as reader,
            patch(
                "touchlearn.agent.agent.generate_scene",
                return_value=SceneGeneration(ok=False, message="offline test"),
            ),
        ):
            draft = self.agent.analyze(
                {
                    "subject": "auto",
                    "text": "只保留图形和图中标注，不要排版题干文字。",
                    "generation_modes": ["tactile"],
                    "files": [
                        {"name": "物理题目示例.png", "data": base64.b64encode(b"not-a-real-png").decode("ascii")}
                    ],
                }
            )
        reader.assert_not_called()
        self.assertEqual(draft["subject"], "scene")
        self.assertEqual(draft["fields"]["routing"]["subject"], "scene")
        self.assertNotIn("document", draft["fields"])

    def test_malformed_page_figure_does_not_drop_the_text(self) -> None:
        page = VisionResult(
            True,
            True,
            data={
                "title": "斜面练习",
                "body": "如图，物体沿斜面匀速上滑。\n[[图]]",
                "has_figure": True,
                "figure_kind": "scene",
                "figure": {"title": "broken", "blocks": []},
                "caption": "",
                "notes": [],
                "questions": [],
                "confidence": 0.8,
            },
            confidence=0.8,
            provider="test",
        )
        with patch("touchlearn.agent.agent.interpret_page", return_value=page):
            draft = self.agent.analyze(
                {
                    "subject": "auto",
                    "text": "打印这页试卷",
                    "files": [
                        {"name": "page.png", "data": base64.b64encode(b"not-a-real-png").decode("ascii")}
                    ],
                }
            )
        self.assertEqual(draft["subject"], "document")
        self.assertIn("沿斜面匀速上滑", draft["fields"]["document_text"])
        self.assertFalse(
            [block for block in draft["fields"]["document"]["blocks"] if block["type"] == "figure"]
        )
        self.assertTrue(
            any("无法排版" in note for note in draft["notes"]),
            draft["notes"],
        )

    def test_plates_use_braille_only_for_chinese_text_and_maths(self) -> None:
        """Chinese prose and the GB/T 18028 maths line are the only braille.

        A Latin title or a key-point coordinate must stay in standard raised
        print; if one leaked into the dot layer this would catch it.
        """
        cases = [
            {"subject": "function", "expression": "x^2-2x-3", "paper": "A5"},
            {"subject": "scene", "template": "triangle", "paper": "A5"},
        ]
        for payload in cases:
            with self.subTest(subject=payload["subject"]):
                draft = self.agent.analyze(payload)
                self.assertTrue(draft["ready"], msg=draft.get("questions"))
                with patch(
                    "touchlearn.agent.agent.synthesize_speech",
                    return_value=(False, "test environment", None),
                ):
                    result = self.agent.build(
                        draft["id"], public_base_url="http://127.0.0.1:8765"
                    )
                job_dir = Path(self.temp.name) / "jobs" / result["job_id"]
                diagram = json.loads((job_dir / "diagram.json").read_text(encoding="utf-8"))
                layout = build_layout(diagram_from_dict(diagram))
                raised = [
                    primitive.text
                    for feature in layout.features
                    for primitive in feature.primitives
                    if primitive.kind == "text"
                ]
                braille_texts = [
                    primitive.text
                    for feature in layout.features
                    for primitive in feature.primitives
                    if primitive.kind == "braille"
                ]
                self.assertTrue(raised, "plate should carry standard raised notation")
                self.assertTrue(braille_texts, "plate should carry Chinese braille")
                for value in braille_texts:
                    if any("\u4e00" <= character <= "\u9fff" for character in value):
                        continue
                    # The one allowed non-Chinese braille line is the equation in
                    # GB/T 18028 code.  It is lowercase because the variables are
                    # lowercase; the printed form keeps the uppercase convention.
                    self.assertEqual(
                        value,
                        "y=x·x-2x-3",
                        msg=f"only the GB/T 18028 equation may be non-Chinese braille, found {value!r}",
                    )
                if payload["subject"] == "function":
                    self.assertIn("y=x·x-2x-3", braille_texts)
                    # The expression and each key-point coordinate stay in
                    # standard print instead of turning into dot patterns.
                    self.assertTrue(
                        any(value.startswith("Y=") for value in raised),
                        msg=f"equation should be standard raised text: {raised!r}",
                    )
                    self.assertTrue(
                        any(value.startswith("(") and value.endswith(")") for value in raised),
                        msg=f"key points should carry standard coordinates: {raised!r}",
                    )


if __name__ == "__main__":
    unittest.main()
