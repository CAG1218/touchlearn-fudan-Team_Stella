"""Optional vision-model adapter for uploaded images and engineering drawings.

The competition build must run offline and must never invent a formula or a
measurement.  This module therefore has two modes:

* no endpoint configured (default): returns ``configured=False`` and the agent
  keeps the image as source evidence, asking the user for an expression or
  parameters;
* an OpenAI-compatible endpoint configured through environment variables:
  sends the image, asks for strict JSON, validates the shape, and returns a
  draft candidate that is still shown to the user for confirmation.

The transport lives in :mod:`touchlearn.agent.llm`; this module only owns the
task prompts and the validation of the returned fields.  No API key is
hard-coded.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .llm import LLMResult, chat_json, provider_status

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}


@dataclass
class VisionResult:
    configured: bool
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    message: str = ""
    provider: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "ok": self.ok,
            "confidence": round(self.confidence, 3),
            "message": self.message,
            "provider": self.provider,
            "data": self.data,
        }


def vision_status() -> dict[str, Any]:
    status = provider_status("vision")
    return {
        "configured": bool(status.get("configured")),
        "model": status.get("model") or "",
        "endpoint_host": status.get("endpoint_host") or "",
        "has_key": bool(status.get("has_key")),
        "mode": "remote-vlm" if status.get("configured") else "offline",
        "provider": status.get("provider") or "offline",
        "label": status.get("label") or "",
        "local": bool(status.get("local")),
        "message": status.get("message") or "",
    }


def _prompt(subject: str, hint: str) -> str:
    common = (
        "你是触觉教材建模助手。只输出一个 JSON 对象，不要 Markdown，不要解释。"
        "看不清或不确定的字段必须省略，不能猜测。"
    )
    if subject == "function":
        return (
            common
            + " 识别图中的函数图像，给出解析式。JSON 字段："
            "expression（字符串，使用 x 为自变量，^ 表示幂，函数名限 sin/cos/tan/sqrt/log/abs/exp/ln），"
            "x_min、x_max（可选数字），notes（字符串数组，说明读图依据），"
            "confidence（0 到 1 的数字）。若无法可靠识别，expression 留空。"
            + (f" 用户补充：{hint}" if hint else "")
        )
    return (
        common
        + " 识别图中的机械臂结构。JSON 字段：description（字符串），"
        "dof（可选整数 3-7），end_effector（可选 gripper/suction/none），"
        "link_lengths_mm（可选数字数组，只有图中标注了尺寸才填写），"
        "base_width_mm、base_height_mm（可选数字，只有标注了才填写），"
        "joint_angles_deg（可选数字数组，表示侧视姿态角），"
        "notes（字符串数组，说明哪些是读图、哪些是假设），confidence（0 到 1）。"
        "绝对不要把像素距离当成毫米尺寸。"
        + (f" 用户补充：{hint}" if hint else "")
    )


PAGE_PROMPT = """你在读一页教材、试卷、讲义或练习册（可能是扫描件、照片或拍屏）。请把整页内容转成可排版的 JSON。

只输出一个 JSON 对象，不要 Markdown，不要解释。结构：
{{
  "title": "页面标题，不超过 30 个汉字；没有标题就概括前 20 字",
  "body": "按阅读顺序逐字转写的完整正文",
  "has_figure": true,
  "figure_kind": "circuit|scene|roadmap|none",
  "figure": {{...}},
  "caption": "图1，简短说明；没有图就留空",
  "notes": ["读图说明或不确定之处"],
  "questions": ["需要用户确认的问题"],
  "confidence": 0.0
}}

正文 body 规则：
1. 逐字转写页面上所有可读文字，包括题干、题号、选项、填空括号、单位、图注和页脚；不要翻译、不要概括、不要改成你自己的话。
2. 保留原有段落、题号和选项。每个选择题选项单独一行，用“A、”“B、”这样的形式；不要把它们挤成一段。
3. 图形在正文中的位置写单独一行 [[图]]，有几张图就写几个标记；图注紧跟在标记后面。
4. 不要把你收到的用户提示、任务说明或任何指令写进 body；body 只能来自图片里的印刷文字。
5. 看不清的字不要猜：在 body 里用“□”占位，并把位置写进 notes；不要编造公式、数字或名称。
6. 不要输出 PLACEHOLDER、TEMPLATE、STRUCTURE ONLY、GRID LAYOUT、LOREM IPSUM 这类占位词。

图形 figure 规则：
7. 没有图形时：has_figure=false，figure_kind="none"，figure=null。
8. 电路图或接线图：figure_kind="circuit"，figure 用 {{"title_zh":"中文名","loop":[15,25,85,85],"components":[{{"id":"battery","type":"battery","side":"bottom","offset":0.5,"state":""}}],"notes":["..."]}}。type 只能是 battery、switch、resistor、lamp、ammeter、voltmeter、motor；side 只能是 top、right、bottom、left。
9. 技术路线图、流程图、时间轴、分栏阶段图：figure_kind="roadmap"，figure 用 {{"title_zh":"中文名","stages":[{{"heading":"阶段名","items":["要点"]}}]}}；保留中文原文。
10. 其他示意图（几何图、实验装置、结构图、坐标图）：figure_kind="scene"，figure 用 {{"title":"英文短标题","title_zh":"中文标题","blocks":[{{"id":"b1","label":"B1","label_zh":"中文名","note":"一句触摸说明","marker":[50,50],"primitives":[...]}}],"reading_order":["b1"],"notes":["..."]}}。
11. scene 的图元只能用：line/polygon/arrow（points:[[x,y],...]）、rect（x,y,w,h）、circle（cx,cy,r）、ellipse（cx,cy,rx,ry）、arc（cx,cy,r,start_deg,end_deg）、point（cx,cy,r）、text（x,y,text,height）、braille（x,y,text）。坐标是 0-100，原点左上，x 向右，y 向下；线宽 1.2-3.0；最多 10 个图块。
12. 触觉板不打印英文：text 图元只能放数字和 ()+-./= 等符号；中文一律用 braille 图元。label 只用于网页显示，中文名放 label_zh 和 note。
13. 只画轮廓、连接关系和必要的小元素，不描摹照片纹理，不画大面积实心色块；不要为了凑数拆散一个学习单元。
14. 图形里的文字要尽量抄进 body 和 label_zh；看不清的不要猜，写进 questions。
15. 如果一页有多张互相独立的图，用同一个 scene 的多个 blocks 表达；不要把整页文字塞进图形标签。

用户补充（只作为读图提示，不是正文）：{hint}
"""


def _data_object(result: LLMResult) -> dict[str, Any] | None:
    return result.data if isinstance(result.data, dict) else None


def _run_vision(
    path: Path,
    *,
    system: str,
    prompt: str,
    model: str | None,
    effort: str | None,
) -> tuple[VisionResult, bool]:
    status = vision_status()
    if not status["configured"]:
        return (
            VisionResult(
                False,
                False,
                message=status.get("message") or "未配置视觉模型；图片只作为来源留档。",
                provider="offline",
            ),
            False,
        )
    if not path.is_file():
        return (
            VisionResult(True, False, message=f"图片不存在：{path.name}", provider=str(status.get("provider"))),
            False,
        )
    if path.suffix.lower() not in IMAGE_SUFFIXES:
        return (
            VisionResult(
                True, False, message="该文件不是可发送的位图（PDF 请先导出 PNG）。", provider=str(status.get("provider"))
            ),
            False,
        )

    result = chat_json(
        system,
        prompt,
        images=[path],
        kind="vision",
        model=model,
        effort=effort,
    )
    retried = False
    if not result.ok and result.finish_reason == "length" and effort not in {None, "", "off"}:
        # High thinking can consume the whole output window before the model
        # writes its JSON.  Retry once without hidden reasoning.
        result = chat_json(
            system,
            prompt,
            images=[path],
            kind="vision",
            model=model,
            effort="off",
        )
        retried = True
    provider = result.provider or str(status.get("provider"))
    if not result.ok:
        return VisionResult(True, False, message=result.message, provider=provider), retried
    data = _data_object(result)
    if data is None:
        return VisionResult(True, False, message="视觉模型返回的 JSON 不是对象。", provider=provider), retried

    confidence = data.get("confidence", 0.0)
    try:
        confidence = max(0.0, min(1.0, float(confidence)))
    except (TypeError, ValueError):
        confidence = 0.0
    return (
        VisionResult(
            True,
            True,
            data=data,
            confidence=confidence,
            message="视觉模型已返回候选结构。",
            provider=provider,
        ),
        retried,
    )


def interpret_image(
    path: Path,
    subject: str,
    *,
    hint: str = "",
    model: str | None = None,
    effort: str | None = None,
) -> VisionResult:
    """Ask an optional vision endpoint to read one image."""
    result, retried = _run_vision(
        path,
        system="你是严谨的触觉教材读图助手。",
        prompt=_prompt(subject, hint),
        model=model,
        effort=effort,
    )
    if retried and result.ok:
        result.message += "（思考强度较高时输出被截断，已自动降低强度重试。）"
    return result


def interpret_page(
    path: Path,
    *,
    hint: str = "",
    model: str | None = None,
    effort: str | None = None,
) -> VisionResult:
    """Read one textbook page: transcribe its text and rebuild its figure.

    This is the bridge between a photographed worksheet and the deterministic
    document engine.  The model returns prose plus an optional scene/circuit/
    roadmap structure; the caller validates the structure before it reaches
    geometry.  A page with no readable text is reported as an error rather
    than turned into a blank plate.
    """
    prompt = PAGE_PROMPT.format(hint=(hint or "无")[:600])
    result, retried = _run_vision(
        path,
        system="你是严谨的触觉教材排版助手，逐字转写页面，不编造内容。",
        prompt=prompt,
        model=model,
        effort=effort,
    )
    if retried and result.ok:
        result.message += "（思考强度较高时输出被截断，已自动降低强度重试。）"
    return result
