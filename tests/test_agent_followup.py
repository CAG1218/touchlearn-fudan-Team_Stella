from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import EXAMPLES  # noqa: F401  (ensures src is on sys.path)

from touchlearn.agent.agent import TouchLearnAgent
from touchlearn.agent.router import classify_request, extract_function


class FollowUpContextTests(unittest.TestCase):
    """A short sentence after a draft must edit that draft, not restart it."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.agent = TouchLearnAgent(output_root=Path(self.temp.name))

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _function_draft(self) -> dict:
        draft = self.agent.analyze(
            {"subject": "auto", "text": "把函数 y=x^2+2x+1 做成触觉板，标出零点和顶点。"}
        )
        self.assertEqual(draft["subject"], "function")
        self.assertTrue(draft["ready"], draft.get("questions"))
        return draft

    def test_domain_follow_up_inherits_expression(self) -> None:
        first = self._function_draft()
        second = self.agent.analyze(
            {
                "subject": "auto",
                "text": "定义域改为（-2，4）",
                "reuse_draft_id": first["id"],
                "history": ["把函数 y=x^2+2x+1 做成触觉板，标出零点和顶点。"],
            }
        )
        self.assertEqual(second["subject"], "function")
        self.assertTrue(second["ready"], second.get("questions"))
        self.assertEqual(second["fields"]["expression"], "X^2+2X+1")
        self.assertEqual(second["fields"]["x_min"], -2.0)
        self.assertEqual(second["fields"]["x_max"], 4.0)
        self.assertFalse(second["fields"]["auto_window"])
        self.assertEqual(second["fields"]["x_source"], "manual")
        self.assertTrue(second["fields"]["context"]["carried_fields"])

    def test_open_interval_is_encoded_not_questioned(self) -> None:
        first = self._function_draft()
        second = self.agent.analyze(
            {
                "subject": "auto",
                "text": "定义域改为（-2，4）",
                "reuse_draft_id": first["id"],
            }
        )
        self.assertEqual(second["fields"]["interval_marks"], {"open_min": True, "open_max": True})
        self.assertEqual(second["questions"], [])
        self.assertTrue(
            any("开区间" in note for note in second["notes"]),
            second["notes"],
        )

    def test_no_repeat_question_about_known_expression(self) -> None:
        first = self._function_draft()
        second = self.agent.analyze(
            {"subject": "auto", "text": "标出顶点", "reuse_draft_id": first["id"]}
        )
        self.assertEqual(second["subject"], "function")
        self.assertTrue(second["ready"], second.get("questions"))
        self.assertFalse(
            any("解析式" in question for question in second["questions"]),
            second["questions"],
        )

    def test_closed_interval_does_not_add_open_marker_note(self) -> None:
        first = self._function_draft()
        second = self.agent.analyze(
            {
                "subject": "auto",
                "text": "定义域改为 [-2, 4]",
                "reuse_draft_id": first["id"],
            }
        )
        self.assertNotIn("interval_marks", second["fields"])
        self.assertFalse(any("空心标记" in note for note in second["notes"]))

    def test_paper_and_thickness_are_not_asked_again(self) -> None:
        draft = self.agent.analyze(
            {
                "subject": "auto",
                "text": "把函数 y=x^2+2x+1 做成触觉板，标出零点和顶点。",
                "paper": "自定义150×150",
                "thickness_mm": 2.0,
            }
        )
        self.assertEqual(draft["subject"], "function")
        self.assertTrue(draft["ready"], draft.get("questions"))
        self.assertEqual(draft["questions"], [])
        self.assertTrue(any("GF 0019" in note for note in draft["notes"]))
        self.assertEqual(draft["fields"]["paper"], "自定义150×150")

    def test_new_diagram_mentioning_a_paper_is_not_a_parameter_edit(self) -> None:
        first = self._function_draft()
        second = self.agent.analyze(
            {"subject": "auto", "text": "画一个 A4 大小的串联电路图", "reuse_draft_id": first["id"]}
        )
        self.assertEqual(second["subject"], "scene")

    def test_follow_up_keeps_custom_paper_when_no_chip_is_sent(self) -> None:
        first = self.agent.analyze(
            {
                "subject": "auto",
                "text": "把函数 y=x^2+2x+1 做成 自定义150×150×2 触觉板，标出顶点。",
            }
        )
        self.assertEqual(first["fields"]["paper"], "自定义150×150")
        second = self.agent.analyze(
            {"subject": "auto", "text": "定义域改为（-2，4）", "reuse_draft_id": first["id"]}
        )
        self.assertEqual(second["fields"]["paper"], "自定义150×150")
        self.assertEqual(second["questions"], [])
        self.assertTrue(
            any("沿用上一轮板材" in note for note in second["notes"]),
            second["notes"],
        )

    def test_document_title_follow_up_keeps_the_document(self) -> None:
        first = self.agent.analyze(
            {
                "subject": "document",
                "document_text": "第一课 春天来了\n小草发芽了。\n花儿开了。",
            }
        )
        self.assertEqual(first["subject"], "document")
        self.assertTrue(first["ready"], first.get("questions"))
        second = self.agent.analyze(
            {"subject": "auto", "text": "标题改为 春晓", "reuse_draft_id": first["id"]}
        )
        self.assertEqual(second["subject"], "document")
        self.assertTrue(second["ready"], second.get("questions"))
        self.assertEqual(second["fields"]["title"], "春晓")

    def test_parameter_change_is_not_a_new_subject(self) -> None:
        first = self._function_draft()
        second = self.agent.analyze(
            {"subject": "auto", "text": "换成 A4 纸", "reuse_draft_id": first["id"]}
        )
        self.assertEqual(second["subject"], "function")
        self.assertEqual(second["fields"]["paper"], "A4")
        self.assertFalse(second["fields"]["context"]["new_subject_request"])


class RouterKnownStateTests(unittest.TestCase):
    def test_classify_request_accepts_known_context(self) -> None:
        decision = classify_request(
            "定义域改为（-2，4）",
            use_llm=False,
            known="函数解析式 X^2+2X+1；x 范围 [-3, 1]",
        )
        self.assertEqual(decision.provider, "heuristic")

    def test_extract_function_accepts_known_context_offline(self) -> None:
        with patch("touchlearn.agent.router.llm_status", return_value={"configured": False}):
            result = extract_function("请画它的图像", known="函数解析式 X^2+2X+1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["expression"], "")


if __name__ == "__main__":
    unittest.main()
