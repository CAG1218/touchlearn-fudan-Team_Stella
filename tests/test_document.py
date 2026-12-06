from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from tests import EXAMPLES  # noqa: F401  (ensures src is on sys.path)

from touchlearn import cnbraille
from touchlearn.agent.document import (
    CELL_PITCH_MM,
    LINE_PITCH_MM,
    MARGIN_MM,
    DocumentError,
    build_document_layout,
    cell_capacity,
    document_plain_text,
    estimate_paper,
    normalize_document,
    sanitize_text,
    typeset_document,
    wrap_text,
)
from touchlearn.agent.documents import extract_document
from touchlearn.agent.router import classify_request
from touchlearn.agent.scene import TEMPLATES, min_braille_pitch_mm
from touchlearn.agent.standards import STATUS_FAIL, check_plate
from touchlearn.geometry import build_mesh
from touchlearn.layout import build_layout
from touchlearn.model import diagram_from_dict
from touchlearn.paper import canvas_for, paper_size

PRACTICE = """三年级数学练习
一、口算
1、25+37=  2、84-29=  3、6×7=  4、72÷8=
二、填空
1、一个正方形的边长是6厘米，它的周长是（    ）厘米。
2、3.5读作（    ），百分之六十写作（    ）。
三、解答
1、小明有24支铅笔，平均分给6个同学，每人分到多少支？
2、一个长方形长8米，宽5米，面积是多少平方米？
"""


def practice_spec() -> dict:
    return normalize_document(PRACTICE, fallback_title="三年级数学练习")


CIRCUIT = next(tid for tid, entry in TEMPLATES.items() if entry.get("circuit"))

MIXED = """物理练习

一、下面这个电路，闭合开关后灯泡会亮吗？

[[图]]

二、用这个斜面把小车推上去，省力还是费力？

[[图]]
"""


def mixed_spec() -> dict:
    return normalize_document(
        MIXED,
        fallback_title="物理练习",
        figures=[
            {"template": CIRCUIT, "text": "开关与灯泡"},
            {"template": CIRCUIT, "text": "斜面"},
        ],
    )


def document_diagram(spec: dict, paper: str = "A4", page_index: int = 0, pages: int = 1) -> dict:
    return diagram_from_dict(
        {
            "schema_version": "0.2.0",
            "id": "document-test",
            "title": str(spec.get("title") or "盲文文档"),
            "title_zh": "正文",
            "domain": "document",
            "canvas": canvas_for(paper),
            "source": {"kind": "document", "ref": "test"},
            "elements": [
                {
                    "id": "document",
                    "kind": "document",
                    "label": "BODY",
                    "label_zh": "正文",
                    "order": 1,
                    "semantics": {},
                }
            ],
            "relations": [],
            "layout": {
                "engine": "document",
                "options": {"document": spec, "paper": paper, "page_index": page_index},
            },
            "constraints": {},
            "audio": {"intro": "测试"},
        }
    )


class SanitizeTests(unittest.TestCase):
    def test_fullwidth_digits_percent_and_celsius(self) -> None:
        clean, substitutions, dropped = sanitize_text("温度２５℃，占５０％，约３.５千克。")
        self.assertEqual(clean, "温度25摄氏度，占百分之五十，约3.5千克。")
        self.assertEqual(dropped, {})
        self.assertIn("℃", substitutions)
        self.assertIn("%", substitutions)

    def test_thousands_separator_and_power(self) -> None:
        clean, substitutions, _ = sanitize_text("1,234 人，x^2+3")
        self.assertIn("1234", clean)
        self.assertIn("的平方", clean)
        self.assertEqual(substitutions.get("千分位逗号"), 1)
        self.assertEqual(substitutions.get("^"), 1)

    def test_collapses_repeated_spaces_without_dropping_text(self) -> None:
        clean, _, dropped = sanitize_text("3.5读作（    ），写作（    ）。")
        self.assertEqual(clean, "3.5读作（ ），写作（ ）。")
        self.assertEqual(dropped, {})

    def test_greek_letters_and_primes_keep_their_reading(self) -> None:
        clean, substitutions, dropped = sanitize_text("α 角，μ 是摩擦因数，P′ = 30分。")
        self.assertEqual(dropped, {})
        self.assertIn("阿尔法", clean)
        self.assertIn("缪", clean)
        self.assertIn("P撇", clean)
        self.assertEqual(substitutions.get("α"), 1)
        self.assertEqual(substitutions.get("μ"), 1)

    def test_option_and_question_dots_become_enumeration_marks(self) -> None:
        spec = normalize_document(
            "A. P′ = 30分\nB. α 角增大\n1. 求 μ 的值",
            fallback_title="物理练习",
        )
        texts = [block["text"] for block in spec["blocks"]]
        self.assertIn("A、P撇 = 30分", texts)
        self.assertIn("B、阿尔法 角增大", texts)
        self.assertIn("1、求 缪 的值", texts)


class NormalizeTests(unittest.TestCase):
    def test_plain_text_splits_headings_and_questions(self) -> None:
        spec = practice_spec()
        types = [block["type"] for block in spec["blocks"]]
        self.assertEqual(types[0], "paragraph")
        self.assertEqual(types.count("heading"), 3)
        self.assertEqual(types.count("question"), 5)
        self.assertIn("一、口算", [block["text"] for block in spec["blocks"] if block["type"] == "heading"])

    def test_question_numbering_is_preserved(self) -> None:
        spec = normalize_document("1、第一题\n2、第二题", fallback_title="小测")
        questions = [block["text"] for block in spec["blocks"] if block["type"] == "question"]
        self.assertEqual(questions, ["1、第一题", "2、第二题"])

    def test_empty_document_is_rejected(self) -> None:
        with self.assertRaises(DocumentError):
            normalize_document("   \n\n  ", fallback_title="空")

    def test_plain_text_view_round_trips(self) -> None:
        spec = practice_spec()
        again = normalize_document(document_plain_text(spec), fallback_title="三年级数学练习")
        # ``document_plain_text`` separates every block with a blank line, so the
        # re-normalised spec gains explicit ``blank`` blocks.  The content-bearing
        # blocks must survive unchanged.
        original = [block for block in spec["blocks"] if block["type"] != "blank"]
        round_trip = [block for block in again["blocks"] if block["type"] != "blank"]
        self.assertEqual(
            [block["type"] for block in round_trip],
            [block["type"] for block in original],
        )
        self.assertEqual(
            [block["text"] for block in round_trip],
            [block["text"] for block in original],
        )


class WrappingTests(unittest.TestCase):
    def test_cell_counts_are_additive_across_word_units(self) -> None:
        # The 分词空方 between two words is a printed cell; dropping it made
        # ``wrap_text`` think a line was shorter than it is.
        text = "一个正方形的边长是"
        atoms = cnbraille.split_units(text)
        total = sum(atom["cells"] for atom in atoms) + sum(
            1 for atom in atoms[1:] if atom.get("sep_before")
        )
        self.assertEqual(total, cnbraille.cell_count(text))

    def test_wrap_never_exceeds_the_cell_capacity(self) -> None:
        capacity = cell_capacity(paper_size("A5")[0])
        lines = wrap_text("1、一个正方形的边长是6厘米，它的周长是多少厘米？", capacity, 2)
        self.assertGreaterEqual(len(lines), 2)
        for text, indent in lines:
            self.assertLessEqual(cnbraille.cell_count(text) + indent, capacity)
            self.assertTrue(text)

    def test_over_wide_han_run_is_chunked_instead_of_overflowing(self) -> None:
        # A long Han run has no space to break at, so the engine cuts it between
        # characters rather than printing past the margin.
        lines = wrap_text("一个正方形的边长是六厘米", 4)
        self.assertGreaterEqual(len(lines), 2)
        for text, indent in lines:
            self.assertLessEqual(cnbraille.cell_count(text) + indent, 4)
            self.assertTrue(text)
        self.assertEqual("".join(text for text, _ in lines), "一个正方形的边长是六厘米")


class TypesetTests(unittest.TestCase):
    def test_line_pitch_and_cell_pitch_are_fixed_physical_values(self) -> None:
        result = typeset_document(practice_spec(), "A4")
        self.assertEqual(result.line_pitch_mm, LINE_PITCH_MM)
        self.assertGreaterEqual(result.line_pitch_mm, 10.0)
        self.assertEqual(CELL_PITCH_MM, cnbraille.CELL_SPACING_MM)

    def test_every_page_fits_its_line_budget(self) -> None:
        result = typeset_document(practice_spec(), "A5")
        self.assertGreaterEqual(len(result.pages), 2)
        for index, page in enumerate(result.pages):
            budget = result.lines_first_page if index == 0 else result.lines_other_page
            self.assertLessEqual(len(page.lines), budget)

    def test_indent_applies_only_to_body_lines(self) -> None:
        result = typeset_document(normalize_document("一、口算\n1、25+37=", fallback_title="练"), "A5")
        for page in result.pages:
            for line in page.lines:
                if line.kind == "heading" or not line.text:
                    self.assertEqual(line.indent, 0)
                else:
                    self.assertEqual(line.indent, 2)

    def test_heading_is_never_the_last_line_of_a_page(self) -> None:
        result = typeset_document(practice_spec(), "A5")
        for page in result.pages[:-1]:
            last = [line for line in page.lines if line.kind != "blank"]
            if last:
                self.assertNotEqual(last[-1].kind, "heading")

    def test_last_page_is_not_left_with_one_or_two_lines(self) -> None:
        # 25 questions overflow two A5 pages by a hair; without balancing the
        # third plate would carry a single question.
        text = "\n".join(f"{index}、计算 {index}+{index}=" for index in range(1, 26))
        spec = normalize_document(text, fallback_title="口算")
        result = typeset_document(spec, "A5")
        self.assertGreaterEqual(len(result.pages), 2)
        for page in result.pages:
            body = [line for line in page.lines if line.kind != "blank"]
            self.assertGreaterEqual(len(body), 3)
            self.assertLessEqual(len(page.lines), result.lines_other_page)

    def test_paper_escalates_when_a5_needs_too_many_pages(self) -> None:
        paper, result, notes = estimate_paper(practice_spec(), "")
        self.assertIn(paper, {"A4", "A3"})
        self.assertTrue(notes)
        explicit, explicit_result, _ = estimate_paper(practice_spec(), "A5")
        self.assertEqual(explicit, "A5")
        self.assertGreaterEqual(len(explicit_result.pages), 3)

    def test_short_document_stays_on_a5(self) -> None:
        paper, result, notes = estimate_paper(normalize_document("一、口算\n1、25+37=", fallback_title="短练"), "")
        self.assertEqual(paper, "A5")
        self.assertEqual(len(result.pages), 1)
        self.assertEqual(notes, [])


class FigureDocumentTests(unittest.TestCase):
    def test_markers_bind_figures_in_reading_order(self) -> None:
        spec = mixed_spec()
        types = [block["type"] for block in spec["blocks"]]
        self.assertEqual(types.count("figure"), 2)
        figures = [index for index, kind in enumerate(types) if kind == "figure"]
        headings = [index for index, kind in enumerate(types) if kind == "heading"]
        self.assertLess(headings[0], figures[0])
        self.assertLess(figures[0], headings[1])
        self.assertLess(figures[1], len(types))
        captions = [block["text"] for block in spec["blocks"] if block["type"] == "figure"]
        self.assertEqual(captions, ["开关与灯泡", "斜面"])

    def test_extra_figures_append_and_missing_marker_is_dropped(self) -> None:
        extra = normalize_document(
            "正文\n\n[[图]]",
            fallback_title="练",
            figures=[{"template": CIRCUIT}, {"template": CIRCUIT}],
        )
        self.assertEqual(sum(1 for block in extra["blocks"] if block["type"] == "figure"), 2)
        self.assertTrue(any("多于" in note for note in extra["warnings"]), extra["warnings"])
        missing = normalize_document("正文\n\n[[图]]", fallback_title="练")
        self.assertEqual(sum(1 for block in missing["blocks"] if block["type"] == "figure"), 0)
        self.assertTrue(
            any("没有对应的图形" in note for note in missing["warnings"]),
            missing["warnings"],
        )

    def test_confirmed_spec_accepts_appended_figures(self) -> None:
        spec = dict(mixed_spec(), sanitized=True)
        again = normalize_document(
            spec,
            fallback_title="物理练习",
            sanitize=False,
            figures=[{"template": CIRCUIT, "text": "补充电路"}],
        )
        self.assertEqual(sum(1 for block in again["blocks"] if block["type"] == "figure"), 3)
        self.assertEqual(again["blocks"][-1]["text"], "补充电路")

    def test_figure_stays_with_its_question_on_a4(self) -> None:
        result = typeset_document(mixed_spec(), "A4")
        self.assertEqual(len(result.pages), 2)
        for page in result.pages:
            figures = [line for line in page.lines if line.kind == "figure"]
            self.assertEqual(len(figures), 1, f"page {page.index + 1}")
            page_text = "".join(line.text for line in page.lines if line.text)
            wanted = "电路" if page.index == 0 else "斜面"
            self.assertIn(wanted, page_text, "the introducing question must share the plate")

    def test_figure_is_never_split_across_pages(self) -> None:
        result = typeset_document(mixed_spec(), "A4")
        figure_ids = [
            line.figure_id
            for page in result.pages
            for line in page.lines
            if line.kind == "figure"
        ]
        self.assertEqual(sorted(figure_ids), ["fig1", "fig2"])
        self.assertEqual(len(figure_ids), len(set(figure_ids)))
        for page in result.pages:
            self.assertLessEqual(sum(1 for line in page.lines if line.kind == "figure"), 1)

    def test_grouped_question_is_atomic_across_pages(self) -> None:
        # The millimetre paginator is the one that can move a whole headed block
        # forward; a diagram in the flow is what selects it.
        text = (
            "\n".join(
                f"{index}、一个正方形的边长是六厘米，它的周长是多少厘米，请写出计算过程。"
                for index in range(1, 24)
            )
            + "\n\n[[图]]"
        )
        spec = normalize_document(text, fallback_title="周长", figures=[{"template": CIRCUIT}])
        result = typeset_document(spec, "A5")
        pages_by_group: dict[int, set[int]] = {}
        for page in result.pages:
            for line in page.lines:
                if line.group:
                    pages_by_group.setdefault(line.group, set()).add(page.index)
        self.assertTrue(pages_by_group)
        for group, pages in pages_by_group.items():
            self.assertEqual(len(pages), 1, f"group {group} split across pages {pages}")

    def test_blank_rows_never_stack(self) -> None:
        spec = normalize_document("第一段\n\n\n\n第二段\n\n\n第三段", fallback_title="空行")
        result = typeset_document(spec, "A5")
        for page in result.pages:
            for before, after in zip(page.lines, page.lines[1:]):
                self.assertFalse(
                    before.kind == "blank" and after.kind == "blank",
                    "stacked blank rows waste tactile rows",
                )

    def test_tall_figure_is_clamped_and_fitted_to_small_paper(self) -> None:
        tall = normalize_document(
            "题目\n[[图]]",
            fallback_title="练",
            figures=[{"template": CIRCUIT, "height_mm": 200}],
        )
        figure = next(block for block in tall["blocks"] if block["type"] == "figure")
        self.assertEqual(figure["height_mm"], 160.0)
        # A sheet that cannot hold the requested drawing height shrinks the
        # figure to the largest height that still fits and reports it, instead
        # of refusing the whole document.
        small = typeset_document(tall, "A5")
        placed = next(
            line for page in small.pages for line in page.lines if line.kind == "figure"
        )
        self.assertLess(placed.height_mm, 160.0)
        self.assertGreaterEqual(placed.height_mm, 40.0)
        self.assertTrue(
            any("原高 160 mm" in warning and "已缩到" in warning for warning in small.warnings),
            small.warnings,
        )
        self.assertEqual(len(typeset_document(tall, "A4").pages), 1)

    def test_custom_sheet_shrinks_figure_to_fit(self) -> None:
        # Repro: a custom 150 x 160 plate could not hold the default 80 mm
        # figure and turned the whole draft into “no typesettable body”.
        spec = normalize_document(
            "一、题目\n[[图]]",
            fallback_title="练习",
            figures=[{"template": CIRCUIT, "text": "电路", "height_mm": 80}],
        )
        paper, result, _ = estimate_paper(spec, "自定义150×160")
        self.assertEqual(paper, "自定义150×160")
        self.assertGreaterEqual(len(result.pages), 1)
        figure = next(
            line for page in result.pages for line in page.lines if line.kind == "figure"
        )
        self.assertLess(figure.height_mm, 80.0)
        self.assertGreaterEqual(figure.height_mm, 40.0)
        self.assertTrue(
            any("已缩到" in warning for warning in result.warnings), result.warnings
        )

    def test_long_caption_wraps_instead_of_truncating(self) -> None:
        # A normal Chinese caption is wider than 29 cells on A4; cutting it
        # would silently drop the end of the sentence under the figure.
        caption = "开关与灯泡和电阻组成的串联电路示意图"
        spec = normalize_document(
            "一、看图\n[[图]]",
            fallback_title="电路",
            figures=[{"template": CIRCUIT, "text": caption}],
        )
        result = typeset_document(spec, "A4")
        figure = next(line for page in result.pages for line in page.lines if line.kind == "figure")
        self.assertGreaterEqual(len(figure.caption_lines), 2)
        self.assertEqual(
            "".join(figure.caption_lines).replace(" ", ""),
            f"图1，{caption}".replace(" ", ""),
        )
        capacity = cell_capacity(paper_size("A4")[0])
        for row in figure.caption_lines:
            self.assertLessEqual(cnbraille.cell_count(row), capacity)
        layout = build_document_layout(document_diagram(spec, "A4", 0, len(result.pages)))
        caption_rows = [
            primitive
            for feature in layout.features
            if feature.id == "fig1_caption"
            for primitive in feature.primitives
            if primitive.kind == "braille"
        ]
        self.assertEqual(len(caption_rows), len(figure.caption_lines))

    def test_every_mixed_page_meshes_and_passes_compliance(self) -> None:
        spec = mixed_spec()
        result = typeset_document(spec, "A4")
        for index, page in enumerate(result.pages):
            with self.subTest(page=index + 1):
                layout = build_document_layout(
                    document_diagram(spec, "A4", index, len(result.pages))
                )
                mesh = build_mesh(layout)
                report = check_plate(layout, mesh, audio_ready=False)
                failures = [check.rule_id for check in report.checks if check.status == STATUS_FAIL]
                self.assertEqual(failures, [])
                self.assertTrue(report.printable)
                self.assertTrue(mesh.stats()["watertight"])
                self.assertTrue(any(feature.id.endswith("_caption") for feature in layout.features))


class DocumentLayoutTests(unittest.TestCase):
    def test_layout_stays_inside_the_sheet_and_draws_every_body_line(self) -> None:
        spec = practice_spec()
        paper = "A4"
        result = typeset_document(spec, paper)
        layout = build_document_layout(document_diagram(spec, paper, 0, len(result.pages)))
        width, height = paper_size(paper)
        for feature in layout.features:
            left, top, fw, fh = feature.bbox()
            self.assertGreaterEqual(left, 0.0)
            self.assertGreaterEqual(top, 0.0)
            self.assertLessEqual(left + fw, width + 1e-6, feature.id)
            self.assertLessEqual(top + fh, height + 1e-6, feature.id)
        body = [feature for feature in layout.features if feature.id == "body"]
        self.assertTrue(body, [feature.id for feature in layout.features])
        braille_cells = 0
        for feature in body:
            for primitive in feature.primitives:
                if primitive.kind == "braille" and primitive.text:
                    braille_cells += cnbraille.cell_count(primitive.text)
        self.assertGreater(braille_cells, 0)

    def test_no_two_braille_rows_are_closer_than_ten_mm(self) -> None:
        # Covers the header (title/subtitle), the footer (page number/brand)
        # and the gap between an in-figure label and its caption.  All of them
        # were once below the 10 mm standard line-pitch lower bound.
        for spec in (practice_spec(), mixed_spec()):
            result = typeset_document(spec, "A5")
            for page in range(len(result.pages)):
                layout = build_document_layout(
                    document_diagram(spec, "A5", page, len(result.pages))
                )
                self.assertGreaterEqual(
                    min_braille_pitch_mm(layout),
                    10.0 - 1e-6,
                    f"page {page + 1}",
                )

    def test_second_page_uses_the_without_subtitle_capacity(self) -> None:
        spec = practice_spec()
        spec["subtitle"] = "三年级上学期"
        result = typeset_document(spec, "A5")
        # The subtitle costs exactly one line of body space on page one.
        self.assertEqual(result.lines_other_page, result.lines_first_page + 1)


class RouterTests(unittest.TestCase):
    def test_text_upload_routes_to_document(self) -> None:
        decision = classify_request("请把这张试卷打印成盲文", has_text=True, use_llm=False)
        self.assertEqual(decision.subject, "document")

    def test_curve_request_still_routes_to_function(self) -> None:
        decision = classify_request("画一个正弦函数图像", use_llm=False)
        self.assertEqual(decision.subject, "function")


class DocxExtractionTests(unittest.TestCase):
    def test_reads_word_document_xml(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "worksheet.docx"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(
                    "word/document.xml",
                    (
                        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                        "<w:body><w:p><w:r><w:t>一、口算</w:t></w:r></w:p>"
                        "<w:p><w:r><w:t>1、25+37=</w:t></w:r></w:p></w:body></w:document>"
                    ),
                )
            result = extract_document(path)
            self.assertTrue(result.ok, result.message)
            self.assertIn("一、口算", result.text)
            self.assertIn("25+37=", result.text)


if __name__ == "__main__":
    unittest.main()
