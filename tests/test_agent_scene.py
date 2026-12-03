from __future__ import annotations

import unittest
from unittest.mock import patch

from tests import EXAMPLES  # noqa: F401  (ensures src is on sys.path)

from touchlearn.agent.llm import LLMResult
from touchlearn.agent.scene import (
    SceneError,
    build_scene_figure,
    fit_scene_page,
    generate_scene,
    match_template,
    min_braille_pitch_mm,
    normalize_roadmap,
    normalize_scene,
    placeholder_marker,
    scene_narration,
    scene_summary,
    scene_templates,
)
from touchlearn.agent.standards import STATUS_FAIL, check_plate
from touchlearn.geometry import build_mesh
from touchlearn.layout import _Builder, build_layout
from touchlearn.model import diagram_from_dict
from touchlearn.paper import canvas_for

CONSTRAINTS = {
    "base_thickness_mm": 3.0,
    "relief_height_mm": 0.8,
    "braille_height_mm": 0.6,
    "min_line_width_mm": 1.0,
}


def diagram_for(scene: dict, paper: str | None = None) -> dict:
    # Chinese braille labels are taller than the printed line, so the product
    # picks the smallest sheet that still holds them instead of pinning A5.
    elements = []
    relations = []
    previous = None
    for index, block in enumerate(scene["blocks"], start=1):
        element_id = block["id"]
        elements.append(
            {
                "id": element_id,
                "kind": block.get("kind") or "scene",
                "label": block.get("label") or element_id.upper(),
                "label_zh": block.get("label_zh") or element_id,
                "order": index,
                "semantics": {},
            }
        )
        if previous is not None:
            relations.append({"from": previous, "to": element_id, "kind": "reading_order", "order": index})
        previous = element_id

    def payload_for(size: str) -> dict:
        return {
            "schema_version": "0.2.0",
            "id": "scene-test",
            "title": scene["title"],
            "title_zh": scene["title_zh"],
            "domain": "scene",
            "canvas": canvas_for(size),
            "source": {"kind": "scene", "ref": "test"},
            "elements": elements,
            "relations": relations,
            "layout": {"engine": "scene", "options": {"scene": scene}},
            "constraints": CONSTRAINTS,
            "audio": scene_narration(scene),
        }

    if paper:
        return payload_for(paper)
    _, payload, _ = fit_scene_page(scene, payload_for)
    return payload


class SceneNormalizationTests(unittest.TestCase):
    def test_latin_only_title_and_label_fall_back_to_chinese(self) -> None:
        scene, warnings = normalize_scene(
            {
                "title": "ROUTE MAP",
                "title_zh": "ROUTE MAP",
                "blocks": [
                    {
                        "id": "home",
                        "label": "HOME",
                        "label_zh": "HOME",
                        "primitives": [{"type": "line", "points": [[10, 10], [20, 20]]}],
                    }
                ],
            }
        )
        # The English string is web metadata only; the plate heading must be
        # Chinese so cnbraille never receives a Latin word.
        self.assertEqual(scene["title_zh"], "触觉示意图")
        self.assertEqual(scene["blocks"][0]["label_zh"], "")
        self.assertEqual(scene["blocks"][0]["label"], "HOME")
        self.assertTrue(any("中文标题" in item for item in warnings), warnings)
        self.assertTrue(any("中文标签" in item for item in warnings), warnings)

    def test_chinese_title_and_label_are_preserved(self) -> None:
        scene, warnings = normalize_scene(
            {
                "title": "ROUTE MAP",
                "title_zh": "路线示意图",
                "subtitle": "方向示意",
                "blocks": [
                    {
                        "id": "home",
                        "label": "HOME",
                        "label_zh": "家",
                        "primitives": [{"type": "line", "points": [[10, 10], [20, 20]]}],
                    }
                ],
            }
        )
        self.assertEqual(scene["title_zh"], "路线示意图")
        self.assertEqual(scene["subtitle"], "方向示意")
        self.assertEqual(scene["blocks"][0]["label_zh"], "家")
        self.assertFalse(any("中文标签" in item for item in warnings), warnings)

    def test_narration_does_not_read_latin_labels_aloud(self) -> None:
        scene, _ = normalize_scene(
            {
                "title_zh": "路线示意图",
                "blocks": [
                    {
                        "id": "home",
                        "label": "HOME",
                        "label_zh": "",
                        "primitives": [{"type": "line", "points": [[10, 10], [20, 20]]}],
                    }
                ],
            }
        )
        narration = scene_narration(scene)
        self.assertIn("未命名图块", narration["steps"][1])
        self.assertNotIn("HOME", " ".join(narration["steps"]))


class SceneTemplateTests(unittest.TestCase):
    def test_every_template_compiles_without_fail(self) -> None:
        templates = scene_templates()
        self.assertEqual(
            {"triangle", "pythagorean", "circuit", "flowchart", "coordinate"},
            {entry["id"] for entry in templates},
        )
        for entry in templates:
            with self.subTest(template=entry["id"]):
                diagram = diagram_from_dict(diagram_for(entry["scene"]))
                layout = build_layout(diagram)
                mesh = build_mesh(layout)
                report = check_plate(layout, mesh, audio_ready=False)
                failures = [check for check in report.checks if check.status == STATUS_FAIL]
                self.assertEqual(failures, [], msg=f"{entry['id']}: {[check.rule_id for check in failures]}")
                self.assertTrue(report.printable)
                self.assertTrue(mesh.stats()["watertight"])
                # Every block that asks for a marker label gets one, plus the
                # subtitle.  Blocks whose own primitives already spell the name
                # in braille set show_label=False and must not be doubled.
                expected = sum(
                    1
                    for block in entry["scene"]["blocks"]
                    if block.get("show_label", True)
                ) + 1
                self.assertEqual(len(layout.labels()), expected, entry["id"])

    def test_figure_labels_stay_inside_embedded_rectangle(self) -> None:
        # Chinese braille runs three to six cells per word, so a label authored
        # at the right edge of a 0-100 scene can reach past a narrow figure
        # rectangle.  The compiler must slide the name, never the geometry.
        entry = next(item for item in scene_templates() if item["id"] == "coordinate")
        diagram = diagram_from_dict(diagram_for(entry["scene"], "A5"))
        for rect in ((10.0, 40.0, 120.0, 90.0), (10.0, 40.0, 40.0, 70.0), (10.0, 40.0, 34.0, 70.0)):
            with self.subTest(width=rect[2]):
                builder = _Builder(diagram)
                build_scene_figure(builder, entry["scene"], rect, id_prefix="figX")
                for feature in builder.features:
                    if feature.kind == "label":
                        continue
                    left, top, fw, fh = feature.bbox()
                    self.assertGreaterEqual(left, rect[0] - 1e-6, feature.id)
                    self.assertGreaterEqual(top, rect[1] - 1e-6, feature.id)
                    self.assertLessEqual(left + fw, rect[0] + rect[2] + 1e-6, feature.id)
                    self.assertLessEqual(top + fh, rect[1] + rect[3] + 1e-6, feature.id)

    def test_over_wide_label_is_reported_instead_of_silently_clipped(self) -> None:
        entry = next(item for item in scene_templates() if item["id"] == "coordinate")
        diagram = diagram_from_dict(diagram_for(entry["scene"], "A5"))
        builder = _Builder(diagram)
        build_scene_figure(builder, entry["scene"], (10.0, 40.0, 30.0, 70.0), id_prefix="figX")
        self.assertTrue(any("放不下盲文标签" in note for note in builder.warnings), builder.warnings)

    def test_auto_fit_removes_crowded_labels(self) -> None:
        for entry in scene_templates():
            with self.subTest(template=entry["id"]):
                paper, payload, layout = fit_scene_page(entry["scene"], lambda size: diagram_for(entry["scene"], size))
                self.assertIn(paper, {"A5", "B5", "16K", "A4", "B4", "A3"})
                self.assertEqual(payload["canvas"]["size"], paper)
                crowded = [item for item in layout.warnings if "could not keep" in item]
                self.assertEqual(crowded, [])

    def test_explicit_paper_is_never_overridden(self) -> None:
        entry = next(item for item in scene_templates() if item["id"] == "flowchart")
        for requested in ("A5", "A3"):
            with self.subTest(paper=requested):
                paper, payload, _ = fit_scene_page(
                    entry["scene"],
                    lambda size: diagram_for(entry["scene"], size),
                    requested=requested,
                )
                self.assertEqual(paper, requested)
                self.assertEqual(payload["canvas"]["size"], requested)

    def test_summary_and_narration_follow_reading_order(self) -> None:
        entry = next(item for item in scene_templates() if item["id"] == "circuit")
        scene = entry["scene"]
        summary = scene_summary(scene)
        self.assertEqual(summary["block_count"], len(scene["blocks"]))
        self.assertEqual([item["index"] for item in summary["reading_order"]], list(range(1, len(scene["blocks"]) + 1)))
        narration = scene_narration(scene)
        self.assertIn("编号 1", " ".join(narration["steps"]))
        self.assertTrue(narration["outro"])

    def test_match_template(self) -> None:
        matched = match_template("画一个串联电路，电池、开关和电阻")
        self.assertIsNotNone(matched)
        assert matched is not None
        self.assertEqual(matched[0], "circuit")

    def test_normalize_rejects_empty_scene(self) -> None:
        with self.assertRaises(SceneError):
            normalize_scene({"title": "EMPTY", "blocks": []})

    def test_normalize_clamps_and_warns(self) -> None:
        scene, warnings = normalize_scene(
            {
                "title": "Test Scene",
                "blocks": [
                    {
                        "id": "block one",
                        "label": "A",
                        "primitives": [
                            {"type": "line", "points": [[-20, 120], [140, 50]], "width": 9},
                            {"type": "text", "x": 10, "y": 20, "text": "中文", "height": 20},
                        ],
                    }
                ],
            },
            fallback_title="fallback",
        )
        self.assertEqual(scene["blocks"][0]["id"], "blockone")
        self.assertEqual(len(scene["blocks"]), 1)
        self.assertTrue(warnings)

    def test_generate_scene_honours_explicit_selection(self) -> None:
        with patch(
            "touchlearn.agent.scene.chat_json",
            return_value=LLMResult(False, message="stop"),
        ) as fake:
            generate_scene("画一个串联电路", model="glm-5.3", effort="high")
        kwargs = fake.call_args.kwargs
        self.assertEqual(kwargs["model"], "glm-5.3")
        self.assertEqual(kwargs["effort"], "high")

    def test_generate_scene_retries_without_reasoning_on_truncation(self) -> None:
        first = LLMResult(False, finish_reason="length", message="truncated")
        second = LLMResult(False, message="stop")
        with patch(
            "touchlearn.agent.scene.chat_json",
            side_effect=[first, second],
        ) as fake:
            generate_scene("画一个串联电路", model="glm-5.3", effort="high")
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(fake.call_args_list[0].kwargs["effort"], "high")
        self.assertEqual(fake.call_args_list[1].kwargs["effort"], "off")
        self.assertEqual(fake.call_args_list[1].kwargs["model"], "glm-5.3")

    def test_roadmap_keeps_chinese_and_compiles(self) -> None:
        scene, warnings = normalize_roadmap(
            {
                "title": "TECH ROADMAP",
                "title_zh": "技术路线图",
                "stages": [
                    {"heading": "仿生尾翼设计", "items": ["尾翼材料选型", "扑动频率测试"]},
                    {
                        "heading": "创新点",
                        "items": ["轻量化结构设计", "机翼蒙皮材料研发与疲劳测试"],
                    },
                ],
            },
            fallback_title="技术路线图",
        )
        self.assertEqual(len(scene["blocks"]), 2)
        self.assertEqual(scene["blocks"][0]["label_zh"], "仿生尾翼设计")
        self.assertIn("扑动频率测试", scene["blocks"][0]["note"])
        braille = [
            primitive["text"]
            for block in scene["blocks"]
            for primitive in block["primitives"]
            if primitive["type"] == "braille"
        ]
        self.assertIn("仿生尾翼设计", braille)
        self.assertIn("扑动频率测试", braille)
        self.assertFalse(any("省略" in item for item in warnings))

        # A wrapped item may occupy two rows, but only its first row gets a
        # bullet; otherwise continuation rows look like extra items.
        bullets = [
            primitive
            for block in scene["blocks"]
            for primitive in block["primitives"]
            if primitive["type"] == "point" and primitive.get("r") == 1.0
        ]
        item_count = sum(len(block["note"].split("；")) for block in scene["blocks"])
        self.assertEqual(len(bullets), item_count)

        paper = scene.get("paper_hint") or "A5"
        diagram = diagram_from_dict(diagram_for(scene, paper))
        layout = build_layout(diagram)
        mesh = build_mesh(layout)
        report = check_plate(layout, mesh, audio_ready=False)
        failures = [check.rule_id for check in report.checks if check.status == STATUS_FAIL]
        self.assertEqual(failures, [])
        self.assertTrue(report.printable)

    def test_roadmap_keeps_the_ten_mm_line_pitch(self) -> None:
        scene, _ = normalize_roadmap(
            {
                "title": "TECH ROADMAP",
                "title_zh": "技术路线图",
                "stages": [
                    {"heading": "需求分析", "items": ["明确目标", "梳理场景"]},
                    {"heading": "总体架构", "items": ["模块划分", "接口定义"]},
                    {"heading": "详细设计", "items": ["结构设计", "算法选型"]},
                    {"heading": "原型验证", "items": ["制作样机", "测试迭代"]},
                ],
            },
            fallback_title="技术路线图",
        )
        paper = scene.get("paper_hint") or "A5"
        layout = build_layout(diagram_from_dict(diagram_for(scene, paper)))
        self.assertGreaterEqual(min_braille_pitch_mm(layout), 10.0 - 1e-6)

        # An explicit A5 cannot hold twelve roadmap rows at the standard
        # pitch.  The plate must step up instead of compressing the rows.
        warnings: list[str] = []
        chosen, _, forced = fit_scene_page(
            scene,
            lambda size: diagram_for(scene, size),
            requested="A5",
            warnings=warnings,
        )
        self.assertNotEqual(chosen, "A5")
        self.assertGreaterEqual(min_braille_pitch_mm(forced), 10.0 - 1e-6)
        self.assertTrue(any("10 mm" in item for item in warnings), warnings)

    def test_roadmap_drops_latin_so_the_plate_is_chinese_only(self) -> None:
        scene, warnings = normalize_roadmap(
            {
                "title": "TECH ROADMAP",
                "title_zh": "技术路线图",
                "stages": [
                    {"heading": "STAGE 1 需求分析", "items": ["pH 值测试", "第 2 轮迭代"]},
                ],
            },
            fallback_title="技术路线图",
        )
        braille = [
            primitive["text"]
            for block in scene["blocks"]
            for primitive in block["primitives"]
            if primitive["type"] == "braille"
        ]
        joined = "".join(braille)
        self.assertNotRegex(joined, "[A-Za-z]")
        self.assertIn("需求分析", joined)
        self.assertIn("值测试", joined)
        self.assertTrue(any("拉丁字母" in item for item in warnings), warnings)

    def test_roadmap_rejects_empty_stages(self) -> None:
        with self.assertRaises(SceneError):
            normalize_roadmap({"title": "EMPTY", "stages": []})

    def test_placeholder_answer_is_rejected(self) -> None:
        data = {
            "title": "CLEAR TOUCH GRID LAYOUT",
            "blocks": [{"label": "TEXT PLACEHOLDER", "primitives": []}],
        }
        self.assertEqual(placeholder_marker(data), "GRID LAYOUT")
        with patch(
            "touchlearn.agent.scene.chat_json",
            return_value=LLMResult(True, provider="fake", model="fake", data=data),
        ):
            result = generate_scene("把这张技术路线图做成触觉板")
        self.assertFalse(result.ok)
        self.assertIn("占位", result.message)

    def test_generate_scene_compiles_roadmap_field(self) -> None:
        data = {
            "title": "TECH ROADMAP",
            "title_zh": "技术路线图",
            "confidence": 0.7,
            "roadmap": {
                "stages": [
                    {"heading": "需求分析", "items": ["明确目标"]},
                    {"heading": "方案设计", "items": ["总体架构"]},
                ]
            },
        }
        with patch(
            "touchlearn.agent.scene.chat_json",
            return_value=LLMResult(True, provider="fake", model="fake", data=data),
        ):
            result = generate_scene("画一张技术路线图")
        self.assertTrue(result.ok)
        self.assertEqual(len(result.scene["blocks"]), 2)
        self.assertEqual(result.scene["blocks"][0]["label_zh"], "需求分析")

    def test_normalize_keeps_paper_hint(self) -> None:
        scene, _ = normalize_roadmap(
            {"stages": [{"heading": "阶段一", "items": ["要点"]}]},
            fallback_title="技术路线图",
        )
        again, _ = normalize_scene(scene, fallback_title="技术路线图")
        self.assertEqual(again.get("paper_hint") or "", scene.get("paper_hint") or "")

    def test_generate_scene_reports_the_reasoning_fallback(self) -> None:
        scene = scene_templates()[0]["scene"]
        first = LLMResult(False, finish_reason="length", message="truncated")
        second = LLMResult(
            True,
            provider="tokenhub",
            model="glm-5.3",
            data={"scene": scene, "confidence": 0.8},
        )
        with patch("touchlearn.agent.scene.chat_json", side_effect=[first, second]):
            result = generate_scene("画一个串联电路", model="glm-5.3", effort="high")
        self.assertTrue(result.ok)
        self.assertTrue(any("自动关闭隐藏推理重试" in item for item in result.notes))


if __name__ == "__main__":
    unittest.main()
