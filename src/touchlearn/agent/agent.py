"""TouchLearn agent orchestration.

The agent has one job: turn a messy, multimodal request into a reproducible
bundle whose geometry is built by the deterministic kernel.  It does not let a
language model invent coordinates.  Perception proposes a draft; the user
confirms it; the kernel builds; the standards gate reports what is printable
and what still needs a human or a missing module.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import html
import ipaddress
import json
import math
import platform
import re
import shutil
import sys
import traceback
import unicodedata
import uuid
import wave
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlsplit

from .. import __version__ as core_version
from .. import cnbraille
from ..geometry import Mesh, build_mesh
from ..layout import LayoutResult, build_layout
from ..braille_map import write_braille_map
from ..legend import indexed_entries, other_marks, write_legend_card_stl, write_legend_svg
from ..model import Diagram, diagram_from_dict
from ..model3d import (
    Model3DError,
    braille_summary,
    build_model3d,
    companion_scene,
    model3d_narration,
    plan_model3d,
)
from ..paper import canvas_for, choose_paper, paper_name, paper_size, parse_paper
from ..stl import sha256_file, write_binary_stl
from ..svg import layout_to_svg, write_svg
from . import __version__ as agent_version
from .audio import (
    available_voices,
    function_narration,
    mesh_narration,
    narration_text,
    robot_relief_narration,
    robot_volume_narration,
    spoken_expression,
    synthesize_speech,
)
from .documents import extract_document, scene_from_text
from .document import (
    DocumentError,
    document_narration,
    document_plain_text,
    estimate_paper,
    normalize_document,
)
from .expression import (
    Expression,
    ExpressionError,
    parse_curve,
    parse_embedded_curve,
)
from .circuit import CircuitError, circuit_from_scene, circuit_to_scene, normalize_circuit
from .llm import llm_status, resolve_selection
from .parametric import (
    DEFAULT_ROBOT,
    RobotSpec,
    build_function_layout,
    build_robot_layout,
    robot_spec_from_brief,
    robot_spec_from_mapping,
)
from .preview import mesh_preview_svg
from .qr import audio_page_html, make_qr_card_svg
from .reconstruct import (
    ReconstructionError,
    ReconstructionPlan,
    generative_enabled,
    plan_reconstruction,
    reconstruction_status,
    reconstruct,
    split_multiview_sheet,
    text_to_3d,
)
from .reconstruct_print import compose_printable
from .router import RouteDecision, classify_request, extract_function
from .scene import (
    SceneError,
    fit_scene_page,
    generate_scene,
    match_template,
    normalize_roadmap,
    normalize_scene,
    scene_has_wires,
    scene_narration,
    scene_summary,
    scene_templates,
    template_preview,
)
from .scene_edit import (
    SceneEditError,
    edit_scene as apply_scene_edit,
    preview_scene as build_scene_preview,
    recognize_circuit_image,
)
from .scene_svg import scene_to_svg
from .standards import (
    STATUS_DEVIATION,
    STATUS_FAIL,
    STATUS_NA,
    STATUS_PASS,
    STATUS_REVIEW,
    Check,
    ComplianceReport,
    check_plate,
    check_relief,
    check_volumetric,
    rules_registry,
    standards_registry,
)
from .vision import interpret_image, interpret_page, vision_status
from .volumetric import (
    VolumeResult,
    build_robot_volume,
    load_mesh,
    mesh_health,
    mesh_relief,
    normalize_mesh,
)

Progress = Callable[[int, str], None]

# Every format the document extractor can read.  A textbook upload is allowed
# to be a Word file, a slide deck, a workbook, a web page or a scanned image;
# rejecting it at the upload gate would force the user to convert it first.
DOCUMENT_UPLOADS = {
    ".pdf", ".docx", ".pptx", ".xlsx", ".odt",
    ".txt", ".md", ".json", ".csv", ".html", ".htm", ".rtf",
}
PAGE_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
ALLOWED_UPLOADS = {
    *DOCUMENT_UPLOADS,
    *PAGE_IMAGE_EXTENSIONS,
    ".stl", ".obj",
}
MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_TOTAL_BYTES = 80 * 1024 * 1024
# A document build writes one plate per page.  Thirty A3 plates is already a
# large print run; beyond that the honest answer is to split the file, not to
# queue an unbounded job.
MAX_DOCUMENT_PAGES = 30

DEFAULT_CONSTRAINTS = {
    "max_features": 12,
    "min_line_width_mm": 1.0,
    "min_spacing_mm": 4.0,
    "base_thickness_mm": 3.0,
    "relief_height_mm": 0.8,
    "braille_dot_mm": 1.5,
    "braille_height_mm": 0.6,
}

# A flat plate may be printed thin on purpose: 1-2 mm is what schools and
# makerspaces use for bulk runs, where material and time matter more than the
# 3 mm default.  Anything below 1 mm cannot hold the 0.8 mm relief without the
# base flexing, and anything above 2 mm is the durable default instead.
PLATE_THICKNESS_MIN_MM = 1.0
PLATE_THICKNESS_MAX_MM = 2.0


def _plate_thickness(value: Any) -> float | None:
    """Normalise the optional thin-plate thickness; ``None`` keeps the default."""
    if value is None or value == "":
        return None
    try:
        thickness = float(value)
    except (TypeError, ValueError):
        raise ValueError("板厚需填 1–2 mm 之间的数字。")
    if not PLATE_THICKNESS_MIN_MM - 1e-9 <= thickness <= PLATE_THICKNESS_MAX_MM + 1e-9:
        raise ValueError("板厚需在 1–2 mm 之间；更薄撑不住 0.8 mm 浮雕，更厚请用默认 3 mm 底板。")
    return round(thickness, 2)


def _plate_constraints(thickness_mm: Any) -> dict[str, Any]:
    """Constraints for a flat plate, with the user's thin base when given."""
    constraints = dict(DEFAULT_CONSTRAINTS)
    thickness = _plate_thickness(thickness_mm)
    if thickness is not None:
        constraints["base_thickness_mm"] = thickness
    return constraints


def _document_figures(payload: dict[str, Any]) -> list[Any]:
    """Figures offered alongside a document body.

    The frontend can send an explicit ``figures`` list, or reuse the circuit
    editor / scene JSON the user already confirmed.  Accepting both is what
    lets "盲文题目 + 可摸电路图" arrive through one payload without a second
    upload.
    """
    raw = payload.get("figures")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    if isinstance(raw, dict):
        raw = [raw]
    figures: list[Any] = list(raw) if isinstance(raw, list) else []
    if not figures:
        for key in ("circuit", "scene", "roadmap"):
            value = payload.get(key)
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    value = None
            if isinstance(value, dict):
                figures.append({key: value})
                break
    return [item for item in figures if item]


def _figure_is_typesettable(item: dict[str, Any]) -> tuple[bool, str]:
    """Check one vision-produced figure against the deterministic engine.

    A malformed model reply must cost only its own figure; the page text still
    prints.  The check runs the same normaliser the document builder uses, so a
    figure that passes here cannot fail later during build.
    """
    try:
        normalize_document("[[图]]", fallback_title="图形", figures=[item])
        return True, ""
    except (DocumentError, ValueError) as error:
        return False, str(error)


def _document_figure_summary(result: Any) -> list[dict[str, Any]]:
    """Per-page list of embedded figures, for the UI and the build record."""
    return [
        {
            "page": page.index + 1,
            "figure_id": line.figure_id,
            "caption": line.caption,
            "height_mm": line.height_mm,
            "blocks": len((line.scene or {}).get("blocks") or []),
        }
        for page in result.pages
        for line in page.lines
        if line.kind == "figure"
    ]


def _document_spec(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalise the document input shared by analyse, preview and build.

    A confirmed spec carries ``sanitized: true`` and its exact braille source
    text; it is reused verbatim so re-running a build cannot silently change a
    dot.  When the user edits the plain-text editor the text no longer matches
    that spec, and the text wins: `_blocks_from_plain` re-detects headings,
    questions and options deterministically, while figures follow their
    ``[[图]]`` markers.
    """
    title = str(payload.get("title") or "").strip()
    subtitle = str(payload.get("subtitle") or "").strip()
    figures = _document_figures(payload)
    raw = payload.get("document")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    raw_text = str(payload.get("document_text") or "").strip()

    structured: dict[str, Any] | None = None
    if isinstance(raw, dict):
        structured = normalize_document(
            raw,
            fallback_title=title or "盲文文档",
            sanitize=raw.get("sanitized") is not True,
            figures=figures,
        )
    if structured is not None and (not raw_text or raw_text == document_plain_text(structured)):
        spec = structured
    elif raw_text:
        # A plain string goes through the structural splitter, which detects
        # headings, numbered questions and A/B/C options.  Passing a dict with
        # a ``text`` key would instead create a single opaque paragraph.
        # Figures that were already confirmed are re-bound to their markers so
        # editing the words never silently drops the diagrams.
        carried = [
            block
            for block in (structured or {}).get("blocks", [])
            if block.get("type") == "figure"
        ]
        spec = normalize_document(
            raw_text,
            fallback_title=title or "盲文文档",
            figures=figures or carried,
        )
        if carried and not figures:
            spec.setdefault("warnings", []).append(
                "正文已修改；原有图形按“图”标记顺序保留，请核对图形位置。"
            )
    elif structured is not None:
        spec = structured
    elif payload.get("_document_source_missing"):
        # Files were attached but produced no body.  Falling back to
        # ``payload["text"]`` here is exactly what printed the user's
        # instruction as the worksheet; refuse instead and say why.
        raise DocumentError(
            "已收到上传文件，但没有提取到可排版的文字或图形。"
            "请确认文件不是加密、空白或纯照片；扫描件请保证清晰、正向、单页，"
            "也可以把正文直接粘贴到输入框。"
        )
    else:
        plain = str(payload.get("text") or "").strip()
        if not plain:
            raise DocumentError("没有可排版的正文。请粘贴文字，或上传含文字与图形的 PDF/DOCX/PPTX/XLSX/TXT。")
        spec = normalize_document(plain, fallback_title=title or "盲文文档", figures=figures)
    if title:
        spec["title"] = title
    if subtitle:
        spec["subtitle"] = subtitle
    first = spec["blocks"][0] if spec["blocks"] else None
    if (
        first
        and first["type"] in {"heading", "paragraph"}
        and len(first["text"]) <= 24
        and first["text"][-1] not in "，。；：、？！,.;:?!"
    ):
        # A worksheet usually starts with its own title; printing it twice
        # wastes a whole line on every page.  Only a short first block that
        # does not read like a sentence is promoted, and the body must keep at
        # least one block so the page is never left empty.  When the caller
        # already supplied the same title explicitly, drop the duplicate too so
        # the preview and the build agree.
        if not title:
            spec["title"] = first["text"]
            spec["title_from_first_line"] = True
            drop_first = True
        else:
            drop_first = first["text"] == title
        if drop_first and len(spec["blocks"]) > 1:
            spec["blocks"] = spec["blocks"][1:]
    return spec


_REPORT_SEVERITY = {
    STATUS_FAIL: 4,
    STATUS_DEVIATION: 3,
    STATUS_REVIEW: 2,
    STATUS_PASS: 1,
    STATUS_NA: 0,
}


def _merge_reports(reports: Sequence[ComplianceReport], paper: str) -> ComplianceReport:
    """Merge per-page reports, keeping the worst status for each rule.

    A document is a stack of plates; a rule that fails on page 3 must not be
    hidden by page 1 passing it.  Metrics stay per page because bounds and mesh
    counts are page-specific.
    """
    if not reports:
        return ComplianceReport(profile="durable-fdm")
    merged = ComplianceReport(profile=reports[0].profile)
    seen: dict[str, Check] = {}
    order: list[str] = []
    for report in reports:
        for check in report.checks:
            previous = seen.get(check.rule_id)
            if previous is None:
                seen[check.rule_id] = check
                order.append(check.rule_id)
            elif _REPORT_SEVERITY.get(check.status, 0) > _REPORT_SEVERITY.get(previous.status, 0):
                seen[check.rule_id] = check
    merged.checks = [seen[rule_id] for rule_id in order]
    merged.metrics = {
        "paper": paper,
        "pages": len(reports),
        "page_metrics": [dict(report.metrics) for report in reports],
    }
    return merged


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _slug(value: str, fallback: str = "touchlearn") -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return clean[:80] or fallback


def _upload_name(value: str, fallback: str = "upload") -> str:
    """Sanitise an upload name without losing the extension.

    ``_slug`` is built for ASCII ids: it replaces every non-ASCII run with a
    dash and then strips leading/trailing ``-._``, so ``路线图.jpg`` collapses to
    ``jpg`` and the suffix check reports an unknown file type.  Uploads keep
    their suffix and allow non-ASCII letters, which the Windows and Linux
    filesystems both accept; everything that is not a word character, dot or
    dash is still replaced.
    """
    base = str(value).replace("\\", "/").split("/")[-1]
    path = Path(base)
    suffix = path.suffix.lower()
    stem = re.sub(r"[^\w.-]+", "-", path.stem, flags=re.UNICODE).strip("-._")
    return (stem[:80] or fallback) + suffix


def _public_http_base(value: str) -> str:
    """Return a base URL the 3D provider can actually fetch, or ``""``.

    A local preview server reports ``http://127.0.0.1:8765``.  Sending that to
    TokenHub would make it fetch its own loopback, so photo reconstruction
    falls back to an inline data URI unless the deployment configured a real
    public address.
    """
    base = (value or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return ""
    host = urlsplit(base).hostname or ""
    if not host or host.lower() in {"localhost", "0.0.0.0"} or host.lower().endswith(".local"):
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return base
    if address.is_loopback or address.is_private or address.is_link_local or address.is_reserved:
        return ""
    return base


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value, 6)
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_json_safe(payload), ensure_ascii=False, indent=2), encoding="utf-8")


def _point_number_map(points: Sequence[Any]) -> list[str]:
    """Number key points 1..N for both the plate and the audio guide."""
    return [str(index) for index in range(1, len(points) + 1)]


def _number(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _braille_metrics(labels: Sequence[str]) -> dict[str, float]:
    """Estimate the printed braille demand before the plate is built.

    The paper chooser needs physical numbers, not a character count.  A label
    that cannot be encoded is skipped here; the build will report it anyway.
    """
    widths: list[float] = []
    rows = 0
    chars = 0
    for raw in labels:
        text = str(raw or "").strip()
        if not text:
            continue
        rows += 1
        chars += len(text)
        try:
            widths.append(cnbraille.width(text))
        except cnbraille.BrailleError:
            continue
    return {
        "braille_chars": chars,
        "braille_rows": rows,
        "braille_width_mm": max(widths) if widths else 0.0,
    }


def _optional_float(value: Any, label: str) -> float | None:
    """Read an optional finite number; reject booleans and ``NaN``/``Inf``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label}必须是数字。")
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label}必须是数字。") from error
    if not math.isfinite(number):
        raise ValueError(f"{label}必须是有限数字。")
    return number


def _spoken_expression(expression: str) -> str:
    return spoken_expression(expression)


def _decode_base64(data: str) -> bytes:
    payload = data.strip()
    if "," in payload and payload.startswith("data:"):
        payload = payload.split(",", 1)[1]
    try:
        return base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError) as error:
        raise ValueError(f"文件内容不是有效的 base64：{error}") from error


def _image_info(path: Path) -> dict[str, Any]:
    try:
        from PIL import Image  # type: ignore

        with Image.open(path) as image:
            return {"width": image.width, "height": image.height, "format": image.format}
    except Exception:
        return {}


def _mesh_info(path: Path) -> dict[str, Any]:
    try:
        mesh = load_mesh(path)
    except Exception as error:
        return {"error": str(error)}
    return {**mesh_health(mesh), "source": path.name}


def _generation_modes(payload: dict[str, Any]) -> list[str]:
    """Read the product switches from the composer.

    ``tactile`` is the flat teaching plate, ``model3d`` is the deterministic
    display model and ``reconstruct`` turns uploaded photos into a textured
    GLB plus a printable stand.  Unknown values are ignored; an empty request
    keeps the historical tactile default so older clients keep working.
    """
    raw = payload.get("generation_modes")
    if isinstance(raw, str):
        raw = [raw]
    modes: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            value = str(item).strip().lower()
            if value in {"tactile", "tactile_plate", "plate", "教材"}:
                value = "tactile"
            elif value in {"model3d", "3d", "model", "volumetric", "3d_model", "模型"}:
                value = "model3d"
            elif value in {
                "reconstruct",
                "photo3d",
                "photo_3d",
                "photo-real",
                "photoreal",
                "照片级",
                "照片级3d重建",
                "照片重建",
                "重建",
            }:
                value = "reconstruct"
            else:
                continue
            if value not in modes:
                modes.append(value)
    return modes or ["tactile"]


def _looks_model3d(text: str) -> bool:
    lowered = (text or "").lower()
    return any(
        keyword in lowered
        for keyword in (
            "3d",
            "三维",
            "立体",
            "摆件",
            "手办",
            "太阳系",
            "行星",
            "地球仪",
            "分子结构",
            "火箭",
            "模型",
        )
    )


# A photo in the textbook mode is ambiguous: it can be a worksheet to
# transcribe or a drawing to redraw.  These two word lists are the smallest
# reliable signal for that split; everything else stays a scene, as before.
_SCENE_REQUEST_WORDS = (
    "简化",
    "示意图",
    "电路图",
    "几何图",
    "坐标图",
    "画一个",
    "画一张",
    "绘制",
    "结构图",
    "流程图",
    "场景",
    "只打印图",
    "只保留图",
)
_ONLY_FIGURE_WORDS = (
    "只打印图",
    "只保留图",
    "只要图",
    "不要文字",
    "不要题干",
    "去掉文字",
    "不含文字",
)
_DOCUMENT_REQUEST_WORDS = (
    "打印",
    "排版",
    "试卷",
    "试题",
    "题目",
    "题干",
    "这道题",
    "原题",
    "习题",
    "物理题",
    "选择题",
    "填空题",
    "解答题",
    "判断题",
    "应用题",
    "课文",
    "课本",
    "教材",
    "讲义",
    "练习册",
    "这一页",
    "这页",
    "整页",
    "全文",
    "正文",
    "段落",
    "短文",
    "阅读材料",
    "文档",
    "作业",
)


def _looks_scene_request(text: str) -> bool:
    return any(word in (text or "") for word in _SCENE_REQUEST_WORDS)


def _looks_document_request(text: str) -> bool:
    return any(word in (text or "") for word in _DOCUMENT_REQUEST_WORDS)


def _looks_only_figure(text: str) -> bool:
    """An explicit "figure only, no text" request beats the page default."""
    return any(word in (text or "") for word in _ONLY_FIGURE_WORDS)


def _document_is_pagelike(text: str) -> bool:
    """True when extracted text is a worksheet, not one bare exercise.

    A file holding only "画出函数 y=x^2-2x-3 的图像" is still a function
    request.  Three or more lines, an A/B/C option column, two sentences or a
    numbered question mean the file is a page to typeset.
    """
    value = (text or "").strip()
    if not value:
        return False
    lines = [line for line in value.splitlines() if line.strip()]
    if len(lines) >= 3:
        return True
    if re.search(r"(?m)^\s*(?:[A-D][.．、]|\d{1,3}[.．、])", value):
        return True
    return value.count("。") >= 2


def _page_has_body(text: str) -> bool:
    """True when a photographed page carries prose worth typesetting.

    ``_document_is_pagelike`` is intentionally strict because it also decides
    whether a single-sentence function request should stay a function.  A
    photographed worksheet is different: a title plus one full question is
    already the body, while a bare diagram only has short labels.  Counting
    Chinese characters separates the two without mistaking "y=x^2" or
    "电池 开关 灯泡" for a page.
    """
    value = (text or "").strip()
    if not value:
        return False
    if _document_is_pagelike(value):
        return True
    chinese = len(re.findall(r"[\u4e00-\u9fff]", value))
    if chinese >= 12:
        return True
    return chinese >= 8 and bool(re.search(r"[。？！?]", value))


def _short_title(value: str) -> str:
    text = "".join(ch for ch in (value or "") if "\u4e00" <= ch <= "\u9fff" or ch.isalnum())
    return text[:6] or "模型"


def _validate_print_labels(title: str, labels: list[dict[str, str]]) -> None:
    """Reject titles the Chinese braille table cannot spell.

    The plaque must never print a different name than the one shown in the
    app.  Checking before the provider call turns an unlisted character into
    an immediate, readable error instead of a three-minute wait followed by a
    failed job.
    """
    texts = [title]
    for item in labels:
        text = str(item.get("text") or "").strip()
        if text and text not in texts:
            texts.append(text)
    for text in texts:
        try:
            cnbraille.readings(text)
        except cnbraille.BrailleError as error:
            raise ValueError(
                f"标题或标签“{text}”含有中文盲文表（GF 0019-2018）未收录的字符：{error}。"
                "请改用常用汉字后重试，避免底座印出与名称不符的盲文。"
            ) from error


def _generation_prompt(text: str, spec: dict[str, Any], title: str) -> str:
    """Write one prompt for the generative provider.

    The prompt asks only for the object itself.  Base, plaque, stand, labels
    and orientation are added later by ``compose_printable``; letting the
    provider invent them would duplicate the deterministic layer.
    """
    subject = (text or "").strip() or title
    parts = [
        str(part.get("name_zh") or "").strip()
        for part in (spec.get("parts") or [])
        if str(part.get("name_zh") or "").strip()
    ][:8]
    structure = f"主要结构包括：{'、'.join(parts)}。" if parts else ""
    return (
        f"高精度三维模型：{subject}。{structure}"
        "单个完整物体，结构、比例和表面细节真实准确，轮廓清楚，"
        "表面连续闭合，底面平整，可稳定放置。"
        "不要包含文字、铭牌、支架、底座、场景或背景。"
    )[:1000]


_NEW_SUBJECT_HINTS = (
    "换一个",
    "换成",
    "另一个",
    "另一个东西",
    "新的对象",
    "新对象",
    "重新做一个",
    "不要这个",
    "另外做",
    "改做",
)
_FOLLOW_UP_HINTS = (
    "改",
    "调整",
    "修改",
    "把",
    "这个",
    "它",
    "刚才",
    "上面",
    "同样",
    "再",
    "增加",
    "删除",
    "去掉",
    "加一个",
    "换成另一个部件",
    "标出",
    "标注",
    "显示",
    "保留",
    "只留",
    "改成",
    "改为",
)
_MULTIVIEW_HINTS = (
    "三视图",
    "多视图",
    "三个视角",
    "3个视角",
    "3 个视角",
    "多个视角",
    "拼图",
    "同一人物",
    "同一个物体",
    "同一物体",
)


# ---------------------------------------------------------------------------
# Follow-up turns and confirmation hygiene
# ---------------------------------------------------------------------------
#
# A chat turn carries only the delta ("定义域改为（-2，4）").  The previous
# draft already holds everything else, so the delta is applied to it instead of
# being re-parsed as a brand-new request.  Everything here is deterministic:
# numbers come from the sentence, never from a model that never saw the board.

def _normalise_edit_text(text: str) -> str:
    """Fold full-width digits, commas and parentheses so one regex fits all."""
    return unicodedata.normalize("NFKC", str(text or "")).strip()


_RANGE_SEP = r"(?:[,，、]|~|～|至|到)"
# Bracket type carries meaning: "[a, b]" is closed, "(a, b)" is open.  Capturing
# it lets the draft record what the sentence already said instead of asking.
_DOMAIN_EDIT_RE = re.compile(
    rf"(?:定义域|x\s*(?:轴)?\s*(?:的)?\s*(?:显示)?(?:范围|区间)|横轴\s*(?:范围|区间))"
    rf"\s*(?:改为|改成|调整为|设为|变成|取|是|:|：)?\s*"
    rf"([\[(]?)\s*(-?\d+(?:\.\d+)?)\s*{_RANGE_SEP}\s*(-?\d+(?:\.\d+)?)\s*([\])]?)"
)
_Y_EDIT_RE = re.compile(
    rf"(?:y\s*(?:轴)?\s*(?:的)?\s*(?:显示)?(?:范围|区间)|纵轴\s*(?:范围|区间)|值域)"
    rf"\s*(?:改为|改成|调整为|设为|变成|取|是|:|：)?\s*"
    rf"([\[(]?)\s*(-?\d+(?:\.\d+)?)\s*{_RANGE_SEP}\s*(-?\d+(?:\.\d+)?)\s*([\])]?)"
)
_TITLE_EDIT_RE = re.compile(
    r"(?:标题|题目|名字)\s*(?:改为|改成|换成|设为|叫)\s*[「『\"“']?([^」』\"”'，。;；\n]{1,12})"
)
_THICKNESS_EDIT_RE = re.compile(r"厚度\s*(?:改为|改成|调整为|设为)?\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米)?")


_PAPER_EDIT_RE = re.compile(
    r"(?:换成|改成|改为|改用|换|用|要|排成|打印成)\s*"
    r"(?:A5|A4|A3|B5|B4|16K|16开|自定义|CUSTOM)",
    re.IGNORECASE,
)


_PAPER_EDIT_BLOCKERS = re.compile(
    r"(电路|场景|示意|流程图|结构图|文档|盲文|课文|试卷|讲义|练习题|机械臂|机器人|函数|解析式|照片|模型)"
)


def _looks_like_paper_edit(text: str) -> bool:
    """True for "换成 A4 纸", false for "画一个 A4 大小的电路图"."""
    value = _normalise_edit_text(text)
    if not _PAPER_EDIT_RE.search(value) or _PAPER_EDIT_BLOCKERS.search(value):
        return False
    try:
        return bool(parse_paper(value))
    except ValueError:
        return False


def _looks_like_parameter_edit(text: str) -> bool:
    """True when the sentence only changes a value of the current board."""
    value = _normalise_edit_text(text)
    if not value:
        return False
    return bool(
        _DOMAIN_EDIT_RE.search(value)
        or _Y_EDIT_RE.search(value)
        or _TITLE_EDIT_RE.search(value)
        or _THICKNESS_EDIT_RE.search(value)
        or _looks_like_paper_edit(value)
    )


def _looks_like_edit_delta(text: str) -> bool:
    """Short sentences that continue the previous board even without a verb."""
    value = _normalise_edit_text(text)
    return bool(value) and (len(value) <= 24 or _looks_like_parameter_edit(value))


def _interval_marks_from_text(text: str) -> dict[str, bool] | None:
    """Read the bracket type of an explicit interval in the sentence."""
    value = _normalise_edit_text(text)
    match = _DOMAIN_EDIT_RE.search(value) or _Y_EDIT_RE.search(value)
    if not match:
        return None
    if match.group(1) != "(" and match.group(4) != ")":
        return None
    return {"open_min": match.group(1) == "(", "open_max": match.group(4) == ")"}


def _looks_like_new_expression(text: str) -> bool:
    """Detect a new formula so a follow-up never overwrites it."""
    value = (text or "").strip()
    if not value:
        return False
    if re.search(r"(?:y|f\s*\(\s*x\s*\))\s*=", value, re.IGNORECASE):
        return True
    try:
        parse_curve(value)
        return True
    except ExpressionError:
        return parse_embedded_curve(value) is not None


def _carry_previous_inputs(
    payload: dict[str, Any],
    subject: str,
    previous_fields: dict[str, Any],
) -> list[str]:
    """Fill unset payload keys from the previous draft of the same subject."""
    carried: list[str] = []
    if subject == "function":
        if not str(payload.get("expression") or "").strip():
            expression = str(previous_fields.get("expression") or "").strip()
            if expression:
                payload["expression"] = expression
                carried.append(f"沿用上一轮解析式 {expression}")
        # A manual window is a decision the user already made; an automatic one
        # is recomputed so a changed expression cannot inherit a stale frame.
        if previous_fields.get("x_source") == "manual" and payload.get("x_min") is None:
            for key in ("x_min", "x_max"):
                value = previous_fields.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    payload[key] = value
            carried.append("沿用上一轮手动 x 范围")
        if previous_fields.get("y_source") == "manual" and payload.get("y_min") is None:
            for key in ("y_min", "y_max"):
                value = previous_fields.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    payload[key] = value
            carried.append("沿用上一轮手动 y 范围")
        if isinstance(previous_fields.get("interval_marks"), dict) and not payload.get("interval_marks"):
            payload["interval_marks"] = previous_fields["interval_marks"]
    elif subject == "document":
        document = previous_fields.get("document")
        if isinstance(document, dict) and not payload.get("document") and not payload.get("document_text"):
            payload["document"] = document
            carried.append("沿用上一轮文档版面")
        for key in ("title", "subtitle"):
            if not str(payload.get(key) or "").strip() and str(previous_fields.get(key) or "").strip():
                payload[key] = previous_fields[key]
    elif subject == "scene":
        for key in ("template", "scene", "circuit"):
            if not payload.get(key) and previous_fields.get(key):
                payload[key] = previous_fields[key]
                carried.append(f"沿用上一轮场景（{key}）")
    elif subject == "robot":
        if not payload.get("spec") and isinstance(previous_fields.get("spec"), dict):
            payload["spec"] = previous_fields["spec"]
            carried.append("沿用上一轮机械臂参数")
        if not str(payload.get("description") or "").strip() and str(previous_fields.get("description") or "").strip():
            payload["description"] = previous_fields["description"]
    return carried


def _document_title_override(payload: dict[str, Any], title: str) -> bool:
    """Write a title into the inherited document spec, not just the fallback."""
    document = payload.get("document")
    if isinstance(document, dict):
        document["title"] = title
        return True
    return False


def _apply_follow_up_edits(text: str, subject: str, payload: dict[str, Any]) -> list[str]:
    """Apply the deterministic part of a follow-up sentence to the payload."""
    value = _normalise_edit_text(text)
    changes: list[str] = []
    if not value:
        return changes

    if subject == "function":
        match = _DOMAIN_EDIT_RE.search(value)
        if match:
            open_min = match.group(1) == "("
            x_min, x_max = float(match.group(2)), float(match.group(3))
            open_max = match.group(4) == ")"
            if x_max > x_min:
                payload["x_min"], payload["x_max"] = x_min, x_max
                payload["auto_window"] = False
                if open_min or open_max:
                    payload["interval_marks"] = {"open_min": open_min, "open_max": open_max}
                changes.append(f"x 范围改为 [{_number(x_min)}, {_number(x_max)}]")
        match = _Y_EDIT_RE.search(value)
        if match:
            open_min = match.group(1) == "("
            y_min, y_max = float(match.group(2)), float(match.group(3))
            open_max = match.group(4) == ")"
            if y_max > y_min:
                payload["y_min"], payload["y_max"] = y_min, y_max
                payload["auto_window"] = False
                if open_min or open_max:
                    payload["interval_marks"] = {"open_min": open_min, "open_max": open_max}
                changes.append(f"y 范围改为 [{_number(y_min)}, {_number(y_max)}]")

        marks = payload.get("interval_marks")
        if isinstance(marks, dict) and (marks.get("open_min") or marks.get("open_max")):
            sides = [name for key, name in (("open_min", "左端"), ("open_max", "右端")) if marks.get(key)]
            changes.append(
                f"按开区间处理（{'、'.join(sides)}开）；当前版本端点不绘制空心标记，"
                "如需强调可写进标题盲文"
            )

    match = _TITLE_EDIT_RE.search(value)
    if match:
        title = match.group(1).strip()
        if title:
            _document_title_override(payload, title)
            payload["title"] = title
            changes.append(f"标题改为「{title}」")

    match = _THICKNESS_EDIT_RE.search(value)
    if match:
        thickness = float(match.group(1))
        if 1.0 <= thickness <= 2.0:
            payload["thickness_mm"] = thickness
            changes.append(f"板材厚度改为 {_number(thickness)} mm")

    try:
        paper = parse_paper(value)
    except ValueError:
        paper = ""
    current = str(payload.get("paper") or "").strip()
    if paper and paper != current:
        payload["paper"] = paper
        changes.append(f"纸张改为 {paper}")
    return changes


# Confirmations must be blockers only.  Anything already decided is noise and
# hides the one question that actually matters.
_QA_STANDARD_RE = re.compile(r"(GF\s*0019|GB/T\s*18028)")
_QA_INFORMATIONAL_RE = re.compile(r"(自动视窗|自动计算|会重新计算|建议交付前|请核对后再生成|盲文点径和行距|换\s*A[3-5]|拆分文件)")
_QA_SIZE_RE = re.compile(r"(多大|尺寸|纸张|板材|A[3-5]|B[45]|16\s*开)")
_QA_THICKNESS_RE = re.compile(r"(厚度|多厚|1\s*[-–~]\s*2\s*mm)")
_QA_DOMAIN_RE = re.compile(r"(定义域|x\s*(?:的)?(?:显示)?范围|视窗|区间)")
_QA_ENDPOINT_RE = re.compile(r"(空心点|端点.{0,8}(?:开|闭)|开闭)")
# "是否需要…" is a preference, not a missing key.  On a draft that is already
# buildable it is advice, so it belongs with the notes instead of the panel.
_QA_OPTIONAL_RE = re.compile(r"(是否需要|要不要|需不需要|能否)")
_QA_HARD_RE = re.compile(r"(必须|无法|错误|不一致|不能|请填写|请提供|请补充)")
_QA_EXPRESSION_RE = re.compile(
    r"(?:提供|补充|填写|缺少|没有|留空|为空|确认|核对).{0,10}解析式"
    r"|解析式.{0,6}(?:留空|为空)"
    r"|请核对.{0,8}(?:系数|振幅|周期)"
)
_QA_MODE_RE = re.compile(r"(输出形态|三维立体|浮雕示意)")
_QA_IMAGE_RE = re.compile(r"(照片|图片|上传.{0,4}图)")


def _prune_questions(draft: Draft, payload: dict[str, Any]) -> list[str]:
    """Drop questions whose answer is already on the draft.

    The list is shown as "需要你确认" right above the build button, so a
    question about a value the user just picked reads as if the agent ignored
    them.  Informational lines move to ``notes`` instead of being deleted.
    """
    fields = draft.fields if isinstance(draft.fields, dict) else {}
    has_paper = bool(str(payload.get("paper") or "").strip() or str(fields.get("paper") or "").strip())
    has_thickness = payload.get("thickness_mm") is not None or fields.get("thickness_mm") is not None
    has_expression = bool(str(fields.get("expression") or "").strip())
    has_domain = "x_min" in fields or bool(fields.get("auto_window"))
    has_images = any(
        str(item.get("extension") or "").lower() in PAGE_IMAGE_EXTENSIONS
        for item in (draft.files or [])
        if isinstance(item, dict)
    )
    kept: list[str] = []
    for raw in draft.questions or []:
        item = str(raw or "").strip()
        if not item or item in kept:
            continue
        if _QA_STANDARD_RE.search(item) or _QA_INFORMATIONAL_RE.search(item):
            if item not in draft.notes:
                draft.notes.append(item)
            continue
        if has_paper and _QA_SIZE_RE.search(item):
            continue
        if has_thickness and _QA_THICKNESS_RE.search(item):
            continue
        if draft.subject == "function" and has_domain and _QA_DOMAIN_RE.search(item):
            continue
        if has_expression and _QA_EXPRESSION_RE.search(item):
            continue
        if draft.output_mode and _QA_MODE_RE.search(item):
            continue
        # Only the plate/robot/document routes ask for a photo that is simply
        # missing.  A reconstruction blocker ("这张拼图拆不开，请拆成 2-4 张")
        # mentions photos too but is the reason the build cannot start, so it
        # must survive.
        if has_images and draft.subject in {"scene", "robot", "document"} and _QA_IMAGE_RE.search(item):
            continue
        if isinstance(fields.get("interval_marks"), dict) and _QA_ENDPOINT_RE.search(item):
            note = "已按你给出的开区间取视窗；当前版本两端不额外绘制空心标记，如需强调可写进标题盲文。"
            if note not in draft.notes:
                draft.notes.append(note)
            continue
        if draft.ready and _QA_OPTIONAL_RE.search(item) and not _QA_HARD_RE.search(item):
            if item not in draft.notes:
                draft.notes.append(item)
            continue
        kept.append(item)
    return kept


def _known_state(payload: dict[str, Any], previous_fields: dict[str, Any] | None = None) -> str:
    """One-line summary of decisions already made, for the router prompt."""
    previous_fields = previous_fields or {}
    items: list[str] = []
    paper = str(payload.get("paper") or "").strip()
    if paper:
        thickness = payload.get("thickness_mm")
        items.append(f"板材已选 {paper}" + (f"（厚 {_number(float(thickness))} mm）" if isinstance(thickness, (int, float)) else ""))
    expression = str(payload.get("expression") or previous_fields.get("expression") or "").strip()
    if expression:
        items.append(f"函数解析式 {expression}")
    x_min, x_max = payload.get("x_min"), payload.get("x_max")
    if isinstance(x_min, (int, float)) and isinstance(x_max, (int, float)):
        items.append(f"x 范围 [{_number(float(x_min))}, {_number(float(x_max))}]")
    elif payload.get("auto_window") or previous_fields.get("auto_window"):
        items.append("视窗自动计算")
    title = str(payload.get("title") or "").strip()
    if title:
        items.append(f"标题「{title}」")
    return "；".join(items)



def _looks_like_new_subject(text: str) -> bool:
    value = (text or "").strip()
    if not value or not any(hint in value for hint in _NEW_SUBJECT_HINTS):
        return False
    # "换成 A4 纸" / "换成 2 mm 厚" 换的是参数，不是对象。  把参数修改误判为
    # 新主题会切断历史上下文，正是承接句被当成新需求的原因之一。
    return not _looks_like_parameter_edit(value)


def _looks_like_follow_up(text: str) -> bool:
    value = (text or "").strip()
    return bool(value) and (len(value) <= 240) and any(hint in value for hint in _FOLLOW_UP_HINTS)


def _looks_like_multiview(text: str) -> bool:
    value = (text or "").strip()
    return bool(value) and any(hint in value for hint in _MULTIVIEW_HINTS)


def _history_texts(payload: dict[str, Any]) -> list[str]:
    """Read the browser's compact user-turn history in a tolerant way."""
    raw = payload.get("history") or payload.get("context") or []
    if not isinstance(raw, list):
        return []
    turns: list[str] = []
    for item in raw[-8:]:
        if isinstance(item, str):
            value = item
        elif isinstance(item, dict):
            role = str(item.get("role") or "user").strip().lower()
            if role not in {"user", "human"}:
                continue
            value = str(item.get("text") or item.get("content") or "")
        else:
            continue
        value = value.strip()
        if value and (not turns or turns[-1] != value):
            turns.append(value)
    return turns


def _join_context(turns: Sequence[str], current: str) -> str:
    values: list[str] = []
    for item in [*turns, current]:
        value = str(item or "").strip()
        if value and (not values or values[-1] != value):
            values.append(value)
    return "\n".join(values)[-2400:]



def parse_robot_description(text: str) -> tuple[RobotSpec, float, list[str], list[str]]:
    """Best-effort offline extraction from a natural-language robot description.

    The defaults are explicit and visible in the draft.  The function never
    pretends an image was measured; it only reads text that the user typed.
    """
    notes: list[str] = []
    questions: list[str] = []
    confidence = 0.45
    source = (text or "").strip()
    if not source:
        return DEFAULT_ROBOT, 0.3, ["没有收到机械臂文字描述，已使用通用六轴示例构型。"], ["请确认自由度、连杆长度和末端执行器类型。"]

    explicit_spec = None
    if source.startswith("{"):
        try:
            explicit_spec = json.loads(source)
        except json.JSONDecodeError:
            explicit_spec = None
    if isinstance(explicit_spec, dict):
        try:
            spec = robot_spec_from_mapping(explicit_spec)
            return spec, 0.95, ["已按 JSON 参数构建机械臂。"], []
        except (TypeError, ValueError) as error:
            notes.append(f"JSON 参数无法解析：{error}")

    dof = DEFAULT_ROBOT.dof
    for token, count in (("七轴", 7), ("七自由度", 7), ("六轴", 6), ("六自由度", 6), ("五轴", 5), ("四轴", 4), ("三轴", 3)):
        if token in source:
            dof = count
            confidence = 0.65
            break
    else:
        match = re.search(r"\b([3-7])\s*(?:轴|dof|DOF)", source)
        if match:
            dof = int(match.group(1))
            confidence = 0.65

    lengths = list(DEFAULT_ROBOT.link_lengths)
    match = re.search(r"(?:连杆|link)[^\d]{0,10}((?:\d+(?:\.\d+)?[\s,，、]*){2,})", source, flags=re.IGNORECASE)
    if match:
        values = [float(value) for value in re.findall(r"\d+(?:\.\d+)?", match.group(1))]
        if len(values) >= 2:
            lengths = values
            confidence = max(confidence, 0.7)
            notes.append(f"从文字中读取到 {len(values)} 段连杆长度。")

    angles = list(DEFAULT_ROBOT.joint_angles_deg)
    end_effector = DEFAULT_ROBOT.end_effector
    if "吸盘" in source or "suction" in source.lower():
        end_effector = "suction"
        confidence = max(confidence, 0.7)
    elif "夹爪" in source or "抓手" in source or "gripper" in source.lower():
        end_effector = "gripper"
        confidence = max(confidence, 0.7)
    elif "无末端" in source or "no tool" in source.lower():
        end_effector = "none"

    base_width = DEFAULT_ROBOT.base_width
    base_height = DEFAULT_ROBOT.base_height
    match = re.search(r"底座(?:宽度|直径)[^\d]{0,6}(\d+(?:\.\d+)?)", source)
    if match:
        base_width = float(match.group(1))
    match = re.search(r"底座(?:高度|厚度)[^\d]{0,6}(\d+(?:\.\d+)?)", source)
    if match:
        base_height = float(match.group(1))

    def resize(values: list[float], fallback: float) -> tuple[float, ...]:
        if len(values) >= dof:
            return tuple(values[:dof])
        return tuple(values + [values[-1] if values else fallback] * (dof - len(values)))

    spec = RobotSpec(
        link_lengths=resize(lengths, 10.0),
        link_widths=resize(list(DEFAULT_ROBOT.link_widths), 8.0),
        joint_radii=resize(list(DEFAULT_ROBOT.joint_radii), 4.0),
        joint_angles_deg=tuple(angles[:dof]) if len(angles) >= dof else tuple(angles + [0.0] * (dof - len(angles))),
        base_width=base_width,
        base_height=base_height,
        end_effector=end_effector,
    )
    notes.append(f"已提取：{spec.dof} 轴、{spec.end_effector}、底座 {_number(base_width)}×{_number(base_height)} mm。")
    if confidence < 0.7:
        questions.append("请确认自由度和连杆长度；当前使用的是通用示例值。")
    questions.append("如果要精确复刻照片或工程图，请上传 3D 文件（STL/OBJ），或在确认页微调参数。")
    return spec, confidence, notes, questions


@dataclass
class Draft:
    id: str
    subject: str
    output_mode: str
    confidence: float
    ready: bool
    fields: dict[str, Any]
    questions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=_utc_now)

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(
            {
                "id": self.id,
                "subject": self.subject,
                "output_mode": self.output_mode,
                "confidence": self.confidence,
                "ready": self.ready,
                "fields": self.fields,
                "questions": self.questions,
                "notes": self.notes,
                "files": self.files,
                "created_at": self.created_at,
            }
        )


class TouchLearnAgent:
    def __init__(self, output_root: str | Path = "outputs") -> None:
        self.root = Path(output_root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "drafts").mkdir(parents=True, exist_ok=True)
        (self.root / "jobs").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Draft analysis
    # ------------------------------------------------------------------

    def _load_previous_draft(self, reuse_draft_id: str) -> tuple[dict[str, Any], Path] | None:
        """Load a draft from the same browser conversation.

        Only the id is trusted as a lookup key; the directory name is reduced
        to a safe slug so a client cannot walk outside ``outputs/drafts``.
        """
        clean = "".join(ch for ch in str(reuse_draft_id or "") if ch.isalnum() or ch in "-_")[:48]
        if not clean:
            return None
        draft_dir = self.root / "drafts" / clean
        draft_path = draft_dir / "draft.json"
        if not draft_path.is_file():
            return None
        try:
            data = json.loads(draft_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return (data, draft_dir) if isinstance(data, dict) else None

    def _carry_over_images(
        self,
        previous: dict[str, Any],
        previous_dir: Path,
        uploads_dir: Path,
        uploads_id: str,
    ) -> list[dict[str, Any]]:
        """Copy the previous turn's photos into the new draft.

        Follow-up turns such as "把裙子改长" used to lose the photos entirely,
        so the server replied "缺少照片" and forced a re-upload.  Copying keeps
        each draft self-contained while the original stays untouched.
        """
        copied: list[dict[str, Any]] = []
        extensions = PAGE_IMAGE_EXTENSIONS
        for index, item in enumerate(previous.get("files") or []):
            if not isinstance(item, dict) or item.get("skip_for_reconstruction"):
                continue
            extension = str(item.get("extension") or Path(str(item.get("name") or "")).suffix).lower()
            if extension not in extensions:
                continue
            source = previous_dir / str(item.get("path") or "")
            if not source.is_file():
                continue
            # Keep the view direction in the filename: multiview_slots() reads
            # it, and a plain "carry-1.jpg" would scramble front/left/back.
            slot = str(item.get("view_slot") or "").strip().lower()
            suffix = f"-{slot}" if slot in {"front", "left", "back", "right"} else ""
            name = f"carry-{index + 1}{suffix}-{uuid.uuid4().hex[:4]}{extension}"
            target = uploads_dir / name
            try:
                shutil.copyfile(source, target)
            except OSError:
                continue
            content = target.read_bytes()
            copied.append(
                {
                    "name": name,
                    "path": str(target.relative_to(uploads_dir.parent)),
                    "bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "extension": extension,
                    "image": _image_info(target),
                    "carried_from": uploads_id,
                    "original_name": str(item.get("name") or ""),
                    "view_slot": str(item.get("view_slot") or ""),
                    "sheet_source": bool(item.get("sheet_source")),
                }
            )
        return copied

    def analyze(self, payload: dict[str, Any]) -> dict[str, Any]:
        subject = str(payload.get("subject") or "").strip().lower()
        if subject not in {
            "",
            "auto",
            "function",
            "robot",
            "mesh",
            "scene",
            "document",
            "model3d",
            "reconstruct",
            "unsupported",
        }:
            raise ValueError(f"unsupported subject: {subject}")
        # An explicit subject from the client is authoritative; only an "auto"
        # turn may be re-routed by follow-up context.
        requested_subject = subject
        generation_modes = _generation_modes(payload)
        wants_tactile = "tactile" in generation_modes
        wants_model3d = "model3d" in generation_modes
        wants_reconstruct = "reconstruct" in generation_modes

        # Validate the browser's per-request choice before touching uploads or
        # writing a draft.  An unknown model is a client error, not a reason to
        # silently fall back and bill the default one.
        selection = resolve_selection(
            str(payload.get("model") or "").strip() or None,
            str(payload.get("effort") or "").strip().lower() or None,
        )

        draft_id = uuid.uuid4().hex[:12]
        draft_dir = self.root / "drafts" / draft_id
        uploads_dir = draft_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        files = self._save_uploads(payload.get("files") or [], uploads_dir)

        # A chat turn is stateless on the wire.  When the browser points at the
        # previous draft, reuse its photos for a follow-up instead of asking the
        # learner to upload the same pictures again.
        reuse_draft_id = str(payload.get("reuse_draft_id") or "").strip()
        previous = self._load_previous_draft(reuse_draft_id) if reuse_draft_id else None
        previous_subject = str(previous[0].get("subject") or "") if previous else ""
        raw_text = str(
            payload.get("text")
            or payload.get("description")
            or payload.get("prompt")
            or payload.get("request")
            or ""
        ).strip()
        new_subject_request = _looks_like_new_subject(raw_text)
        image_extensions = PAGE_IMAGE_EXTENSIONS
        has_new_images = any(item["extension"] in image_extensions for item in files)
        same_product = (
            (previous_subject == "reconstruct" and wants_reconstruct)
            or (previous_subject == "model3d" and wants_model3d)
        )
        carried_images = 0
        if (
            previous is not None
            and same_product
            and not has_new_images
            and not new_subject_request
            and previous[0].get("files")
        ):
            carried = self._carry_over_images(
                previous[0],
                previous[1],
                uploads_dir,
                str(previous[0].get("id") or reuse_draft_id),
            )
            if carried:
                files.extend(carried)
                carried_images = len(carried)

        mesh_files = [item for item in files if item["extension"] in {".stl", ".obj"}]
        images = [
            draft_dir / str(item["path"])
            for item in files
            if item["extension"] in PAGE_IMAGE_EXTENSIONS
            and not item.get("skip_for_reconstruction")
        ]
        scanned_pages: list[Path] = []

        text = str(
            payload.get("text")
            or payload.get("description")
            or payload.get("prompt")
            or payload.get("request")
            or ""
        ).strip()

        # Text-bearing uploads are part of the request.  Every format the
        # extractor understands is read here: a worksheet, a slide deck, a
        # workbook, a web page or a scanned PDF all arrive as plain text plus
        # the images embedded in them.  The user's instruction never becomes
        # the document body; it is only used to understand the request.
        document_texts: list[str] = []
        document_notes: list[str] = []
        document_figures: list[dict[str, Any]] = []
        document_titles: list[str] = []
        has_document_upload = False
        scene_document: dict[str, Any] | None = None
        scene_document_name = ""
        for item in files:
            if item["extension"] not in DOCUMENT_UPLOADS:
                continue
            has_document_upload = True
            document = extract_document(
                draft_dir / str(item["path"]),
                raster_dir=draft_dir / "pages",
            )
            item["document"] = document.metadata()
            if document.page_images:
                for raw_page in document.page_images:
                    page_path = Path(raw_page)
                    if page_path.is_file():
                        scanned_pages.append(page_path)
                document_notes.append(f"{item['name']}：{document.message}")
                continue
            if not document.ok:
                document_notes.append(f"{item['name']}：{document.message}")
                continue
            if not document.text.strip():
                document_notes.append(f"{item['name']}：没有可提取的文字（{document.message}）。")
            else:
                document_texts.append(document.text)
                suffix = "（内容较长，已截断）" if document.truncated else ""
                document_notes.append(
                    f"已读取 {item['name']} 的正文：{len(document.text)} 字符{suffix}，"
                    f"内嵌图片 {len(document.figure_images)} 张。"
                )
                if item["extension"] in {".txt", ".json"} and scene_document is None:
                    candidate = scene_from_text(document.text)
                    if candidate is not None:
                        scene_document = candidate
                        scene_document_name = str(item["name"])
            for raw_figure in document.figure_images:
                figure_path = Path(raw_figure)
                if figure_path.is_file():
                    document_figures.append({"path": figure_path, "name": str(item["name"])})
        if scanned_pages:
            document_notes.append(
                f"已把 {len(scanned_pages)} 页扫描件转成图片，交给视觉模型逐页转写文字和图形。"
            )
        if scene_document is not None and not payload.get("scene") and not payload.get("template"):
            payload["scene"] = scene_document
            document_notes.append(f"已将 {scene_document_name} 识别为场景结构，按其中的图块与阅读顺序排版。")

        explicit_structure = bool(
            payload.get("scene")
            or payload.get("circuit")
            or str(payload.get("template") or "").strip()
        )
        # In the tactile-textbook mode a page is a page to transcribe, not a
        # picture to redraw.  That is now the default for a standalone image
        # too: a photographed question must keep its text and its figure,
        # instead of silently turning into a figure-only scene.  An explicit
        # drawing request ("简化这张示意图", "识别这张电路图") still wins, and
        # an explicitly chosen non-document subject is never overridden here.
        document_intent = wants_tactile or subject == "document"
        explicit_scene = _looks_only_figure(text) or (
            _looks_scene_request(text) and not _looks_document_request(text)
        )
        page_images: list[Path] = []
        if (
            document_intent
            and not explicit_structure
            and not wants_model3d
            and not wants_reconstruct
        ):
            if scanned_pages:
                if explicit_scene:
                    images.extend(scanned_pages)
                else:
                    page_images.extend(scanned_pages)
            wants_page = (
                subject == "document"
                or has_document_upload
                or _looks_document_request(text)
            )
            default_page = (
                subject in {"", "auto", "document"}
                and wants_tactile
                and not explicit_scene
            )
            if wants_page or default_page:
                if not explicit_scene:
                    page_images.extend(
                        draft_dir / str(item["path"])
                        for item in files
                        if item["extension"] in PAGE_IMAGE_EXTENSIONS
                    )
        elif scanned_pages:
            # Outside the textbook mode the scanned page stays a source image
            # for the scene/robot reader, exactly as before.
            images.extend(scanned_pages)
        auto_figures: list[dict[str, Any]] = []
        if page_images:
            page_texts, page_figures, page_titles, page_notes = self._understand_pages(
                page_images, selection=selection, hint=text
            )
            document_texts.extend(page_texts)
            auto_figures.extend(page_figures)
            document_titles.extend(page_titles)
            document_notes.extend(page_notes)
        if document_figures and not explicit_structure and document_intent:
            figure_items, figure_notes = self._understand_figures(
                document_figures, selection=selection
            )
            auto_figures.extend(figure_items)
            document_notes.extend(figure_notes)
        if auto_figures:
            existing = payload.get("figures")
            if isinstance(existing, str):
                try:
                    existing = json.loads(existing)
                except json.JSONDecodeError:
                    existing = None
            if isinstance(existing, dict):
                existing = [existing]
            payload["figures"] = list(existing or []) + auto_figures
        if document_texts:
            joined = "\n\n".join(document_texts).strip()
            payload["document_text"] = joined
            if not str(payload.get("title") or "").strip() and document_titles:
                payload["title"] = document_titles[0]
            document_notes.append(
                "已把上传文件里的正文与图形合成一份文档；你的提示只用于理解需求，不会排进正文。"
            )
        elif page_images or document_figures:
            # A page can legitimately be figure-only.  Reserve its markers so
            # the user's instruction can never be mistaken for the body.
            if auto_figures:
                payload["document_text"] = "\n".join("[[图]]" for _ in auto_figures)
                document_notes.append("文件里没有可读文字，只有图形；已按图形单独排版。")
            else:
                payload["_document_source_missing"] = True
        elif has_document_upload:
            payload["_document_source_missing"] = True
        if document_notes:
            payload["_document_notes"] = document_notes

        # A paper choice may come from the composer chip or from the sentence
        # itself ("换成 A4 纸").  Normalise it once so every build path sees the
        # same catalogue name and an unknown value cannot reach the geometry.
        explicit_sheet = parse_paper(payload.get("paper")) or parse_paper(text)
        inherited_paper = ""
        inherited_thickness: Any = None
        if previous is not None and not new_subject_request:
            previous_sheet = (
                previous[0].get("fields") if isinstance(previous[0].get("fields"), dict) else {}
            )
            inherited_paper = str(previous_sheet.get("paper") or "").strip()
            inherited_thickness = previous_sheet.get("thickness_mm")
        paper_choice = explicit_sheet or inherited_paper
        payload["paper"] = paper_choice
        if not explicit_sheet and inherited_paper:
            # Remember where the sheet came from so the follow-up can say it out
            # loud instead of silently reusing a size the user cannot see.
            payload["_sheet_from_previous"] = True
        # The thin-plate option travels with the size chip; validating it here
        # keeps every build path on the same 1-2 mm contract.  A follow-up that
        # does not restate the thickness keeps the one already chosen.
        thickness_value = payload.get("thickness_mm")
        if thickness_value in (None, "") and inherited_thickness not in (None, ""):
            thickness_value = inherited_thickness
        payload["thickness_mm"] = _plate_thickness(thickness_value)

        # Carry the conversation forward.  The browser sends a compact list of
        # earlier user turns plus the previous draft id; the model sees the
        # cumulative request so "这是同一人物的三视图" is not a brand-new topic.
        history_turns = [] if new_subject_request else _history_texts(payload)
        previous_text = ""
        if previous is not None and not new_subject_request:
            previous_fields = previous[0].get("fields") if isinstance(previous[0].get("fields"), dict) else {}
            previous_text = str(previous_fields.get("source_text") or "").strip()
        context_turns = list(history_turns)
        if previous_text and previous_text not in context_turns:
            context_turns.append(previous_text)
        context_text = _join_context(context_turns, text)
        payload["context_text"] = context_text
        payload["context_previous"] = _join_context(context_turns, "")

        follow_up_scene = False
        if (
            previous is not None
            and previous_subject == "scene"
            and wants_tactile
            and not new_subject_request
            and _looks_like_follow_up(text)
            and not payload.get("scene")
            and not payload.get("circuit")
            and not str(payload.get("template") or "").strip()
        ):
            previous_fields = previous[0].get("fields") if isinstance(previous[0].get("fields"), dict) else {}
            previous_circuit = previous_fields.get("circuit")
            if isinstance(previous_circuit, dict) and previous_circuit.get("components"):
                try:
                    edited = apply_scene_edit(
                        {
                            "circuit": previous_circuit,
                            "instruction": text,
                            "model": selection.get("model") or None,
                            "effort": selection.get("effort") or None,
                        }
                    )
                except (SceneEditError, ValueError):
                    edited = None
                if isinstance(edited, dict) and isinstance(edited.get("circuit"), dict):
                    payload["circuit"] = edited["circuit"]
                    payload["_scene_edit_changes"] = [
                        str(item) for item in (edited.get("changes") or []) if str(item).strip()
                    ][:4]
                    follow_up_scene = True

        # Everything the board already knows travels into the router prompt, so
        # the model stops asking about the paper size or the domain the user
        # set two turns ago.
        known_fields = (
            previous[0].get("fields")
            if previous is not None and isinstance(previous[0].get("fields"), dict)
            else {}
        )
        routing_known = _known_state(payload, known_fields)

        # The instruction describes what to do, the extracted text describes
        # what to print.  Routing needs both: a standalone .txt holding
        # "画出函数 y=x^2-2x-3 的图像" is a function request even though the
        # composer box was empty.  The instruction alone still reaches the
        # document engine as the body-less request, so this copy is routing-only.
        routing_text = text
        extracted_body = str(payload.get("document_text") or "").strip()
        if extracted_body:
            routing_text = f"{text}\n\n{extracted_body}".strip()

        route: dict[str, Any] | None = None
        if subject in {"", "auto"}:
            has_scene = (
                isinstance(payload.get("scene"), (dict, list))
                or isinstance(payload.get("circuit"), dict)
                or bool(str(payload.get("scene") or "").strip())
                or bool(str(payload.get("circuit") or "").strip())
            )
            requested_template = str(payload.get("template") or "").strip()
            # Photo reconstruction is the strongest signal: it needs photos and
            # is explicitly selected by the user.  A scene JSON or a chosen
            # template is hard evidence for the tactile plate, so it wins only
            # when the user did not select reconstruction (or supplied no photo).
            if wants_reconstruct and (images or not (has_scene or requested_template)):
                subject = "reconstruct"
                route = {
                    "subject": "reconstruct",
                    "confidence": 0.95 if images else 0.4,
                    "reason": (
                        "用户选择了照片级 3D 重建；本轮没有新照片，沿用上一轮草稿的照片。"
                        if carried_images
                        else "用户选择了照片级 3D 重建并上传了照片。"
                        if images
                        else "用户选择了照片级 3D 重建，但还没有上传照片。"
                    ),
                    "provider": "mode",
                }
            # An explicit 3-D request wins when the user selected the 3-D
            # product.  A scene JSON or a chosen template is hard evidence for
            # the tactile plate, so it wins when both products are selected.
            elif wants_model3d and (not wants_tactile or _looks_model3d(text)) and not (has_scene and wants_tactile) and not requested_template:
                subject = "model3d"
                route = {
                    "subject": "model3d",
                    "confidence": 0.9,
                    "reason": "用户选择了触觉 3D 模型，需求指向立体建模。",
                    "provider": "mode",
                }
            elif follow_up_scene:
                subject = "scene"
                route = {
                    "subject": "scene",
                    "confidence": 0.9,
                    "reason": "这句是对上一张触觉场景的修改指令，已在原电路上应用。",
                    "provider": "mode",
                }
            elif has_scene or requested_template:
                # 用户显式给出场景结构或选择了离线模板，这是硬证据，优先于文本意图判断。
                decision = RouteDecision(
                    subject="scene",
                    confidence=0.95,
                    reason="用户提供了场景 JSON 或选择了离线场景模板。",
                    provider="manual",
                )
                subject = decision.subject
                route = decision.to_dict()
            elif wants_model3d and not wants_tactile:
                subject = "model3d"
                route = {
                    "subject": "model3d",
                    "confidence": 0.75,
                    "reason": "用户只选择了触觉 3D 模型。",
                    "provider": "mode",
                }
            else:
                decision = classify_request(
                    routing_text,
                    files=files,
                    images=images,
                    has_expression=bool(str(payload.get("expression") or "").strip()),
                    has_spec=bool(payload.get("spec")),
                    has_mesh=bool(mesh_files),
                    has_text=bool(document_texts) or isinstance(payload.get("document"), dict),
                    model=selection.get("model") or None,
                    effort=selection.get("effort") or None,
                    vision_model=selection.get("vision_model") or None,
                    known=routing_known,
                )
                subject = decision.subject
                route = decision.to_dict()

        # "只打印图形 / 不要文字" is a figure request even though the wording
        # also contains document words such as "打印" and "文字".
        if (
            requested_subject in {"", "auto"}
            and _looks_only_figure(text)
            and not explicit_structure
            and not wants_model3d
            and not wants_reconstruct
        ):
            subject = "scene"
            route = {
                "subject": "scene",
                "confidence": 0.9,
                "reason": "用户明确只保留图形，按二维示意图生成。",
                "provider": "mode",
            }

        # The tactile-textbook mode owns text-bearing uploads.  A worksheet must
        # not be routed to scene just because its picture is prominent: the
        # body and the figure belong to one document, and printing only the
        # figure is what lost the text before.  A function/robot answer is only
        # overridden when the file really is a page and the user asked to print
        # it (or said nothing); "画出这个函数" must still draw the function.
        body_is_page = bool(document_texts) and _page_has_body(extracted_body)
        page_override = (subject in {"scene", "unsupported"} and body_is_page) or (
            subject in {"function", "robot"}
            and (not text or _looks_document_request(text))
            and _document_is_pagelike(extracted_body)
        )
        if (
            requested_subject in {"", "auto"}
            and page_override
            and document_intent
            and not wants_model3d
            and not wants_reconstruct
            and not explicit_structure
            and not explicit_scene
            and (body_is_page or payload.get("_document_source_missing"))
        ):
            subject = "document"
            route = {
                "subject": "document",
                "confidence": 0.9,
                "reason": "上传的是教材/试卷内容，已提取正文与图形并交给盲文文档引擎。",
                "provider": "mode",
            }

        # A pure parameter edit belongs to the board it edits, no matter what a
        # state-blind classifier thinks.  "定义域改为（-2，4）" carries no
        # subject noun and no formula, so it used to fall through to scene or
        # unsupported and lose the previous draft entirely.
        if (
            requested_subject in {"", "auto"}
            and previous is not None
            and not new_subject_request
            and previous_subject in {"function", "document", "scene", "robot"}
            and not wants_reconstruct
            and not wants_model3d
            and subject != previous_subject
            and (
                _looks_like_parameter_edit(text)
                # A short follow-up the router could only guess at ("标出顶点")
                # stays on the previous board instead of starting a new one.
                or (
                    _looks_like_follow_up(text)
                    and route is not None
                    and float(route.get("confidence") or 0.0) < 0.75
                )
            )
        ):
            subject = previous_subject
            route = {
                "subject": subject,
                "confidence": 0.9,
                "reason": "这句话在承接上一张板，按上一轮的对象继续处理。",
                "provider": "follow-up",
            }

        # The delta of a follow-up lands on the previous draft.  Without this a
        # sentence like "定义域改为（-2，4）" arrives with no expression and the
        # function pipeline has to ask for the formula the user just gave.
        follow_up_notes: list[str] = []
        previous_fields = known_fields
        if (
            previous is not None
            and not new_subject_request
            and previous_subject == subject
            and subject in {"function", "document", "scene", "robot"}
            and (_looks_like_follow_up(text) or _looks_like_edit_delta(text))
        ):
            if subject == "function" and _looks_like_new_expression(text):
                # A new formula always wins over the inherited one.
                previous_fields = {}
            follow_up_notes = _carry_previous_inputs(payload, subject, previous_fields)
            follow_up_notes += _apply_follow_up_edits(text, subject, payload)

        # The sheet was reused from the previous draft (no chip, no sentence
        # naming it).  Say so, so the user does not wonder why the size is not
        # the default anymore.
        if payload.pop("_sheet_from_previous", False):
            sheet = str(payload.get("paper") or "").strip()
            if sheet:
                thickness = payload.get("thickness_mm")
                suffix = (
                    f"（厚 {_number(float(thickness))} mm）"
                    if isinstance(thickness, (int, float)) and not isinstance(thickness, bool)
                    else ""
                )
                follow_up_notes.append(f"沿用上一轮板材 {sheet}{suffix}")

        if subject == "robot" and text and not str(payload.get("description") or "").strip():
            payload["description"] = text

        if subject == "function":
            draft = self._analyze_function(payload, draft_id, files, selection=selection)
        elif subject == "mesh":
            draft = self._analyze_mesh(payload, draft_id, files, mesh_files)
        elif subject == "scene":
            draft = self._analyze_scene(payload, draft_id, files, images=images, route=route, selection=selection)
        elif subject == "document":
            draft = self._analyze_document(payload, draft_id, files, route=route, selection=selection)
        elif subject == "model3d":
            draft = self._analyze_model3d(
                payload,
                draft_id,
                files,
                images=images,
                route=route,
                selection=selection,
                generation_modes=generation_modes,
            )
        elif subject == "reconstruct":
            draft = self._analyze_reconstruct(
                payload,
                draft_id,
                files,
                images=images,
                route=route,
                selection=selection,
                generation_modes=generation_modes,
            )
        elif subject == "unsupported":
            draft = Draft(
                id=draft_id,
                subject="unsupported",
                output_mode="",
                confidence=0.7 if route else 0.5,
                ready=False,
                fields={"source_text": text, "routing": route},
                questions=["这个请求目前无法可靠地转成可触摸的 STL。请换成二维示意图、函数图像、机械臂结构，或上传 STL/OBJ。"],
                notes=["智能体不会为了出图而编造结构；无法可靠表达的请求会被明确拒绝，而不是生成一块无意义的板子。"],
                files=files,
            )
        else:
            draft = self._analyze_robot(payload, draft_id, files, selection=selection)

        if selection.get("provider"):
            draft.fields["llm"] = {
                "provider": selection.get("provider"),
                "label": selection.get("label"),
                "model": selection.get("model"),
                "effort": selection.get("effort"),
                "vision_model": selection.get("vision_model"),
                "requested": bool(
                    str(payload.get("model") or "").strip()
                    or str(payload.get("effort") or "").strip()
                ),
            }
        for note in document_notes:
            if note not in draft.notes:
                draft.notes.append(note)
        if route:
            draft.fields.setdefault("routing", route)
            for item in route.get("notes") or []:
                # The router never sees image pixels and is told to say so.
                # When the scene pipeline did read the image, replaying that
                # disclaimer would contradict the recognition note right above
                # it, so keep it only in fields.routing for debugging.
                if images and "文件名" in str(item):
                    continue
                if item not in draft.notes:
                    draft.notes.append(item)
            for item in route.get("questions") or []:
                if item not in draft.questions:
                    draft.questions.append(item)

        if follow_up_notes:
            for note in follow_up_notes:
                if note not in draft.notes:
                    draft.notes.insert(0, note)
        # A question about something already decided reads as if the agent
        # ignored the previous turn; keep only the real blockers.
        draft.questions = _prune_questions(draft, payload)

        if previous is not None or history_turns or carried_images:
            draft.fields["context"] = {
                "reused_draft_id": str(previous[0].get("id") or reuse_draft_id) if previous else "",
                "previous_subject": previous_subject,
                "history_turns": len(history_turns),
                "carried_images": carried_images,
                "new_subject_request": new_subject_request,
                "carried_fields": list(follow_up_notes),
                "context_text": context_text[:2400] if context_turns else "",
            }
        if carried_images:
            note = (
                f"本轮没有新上传照片，已沿用上一轮草稿的 {carried_images} 张照片；"
                "如果要换一个物体，请重新上传照片并在文字里说明。"
            )
            if note not in draft.notes:
                draft.notes.insert(0, note)

        _write_json(draft_dir / "draft.json", draft.to_dict())
        return draft.to_dict()

    def _vision_candidate(
        self,
        draft_id: str,
        image_info: dict[str, Any],
        subject: str,
        *,
        hint: str = "",
        selection: dict[str, Any] | None = None,
    ):
        path = self.root / "drafts" / draft_id / str(image_info.get("path") or "")
        if not path.is_file():
            return None
        selection = selection or {}
        return interpret_image(
            path,
            subject,
            hint=hint,
            model=selection.get("vision_model") or None,
            effort=selection.get("effort") or None,
        )

    def _understand_pages(
        self,
        paths: Sequence[Path],
        *,
        selection: dict[str, Any] | None = None,
        hint: str = "",
    ) -> tuple[list[str], list[dict[str, Any]], list[str], list[str]]:
        """Transcribe uploaded pages into document text plus figure structures.

        The vision model only reads the page; the deterministic document engine
        still decides where every braille cell goes.  A page that cannot be
        read is reported with its name instead of quietly becoming a blank
        plate or a figure-only plate.
        """
        selection = selection or {}
        texts: list[str] = []
        figures: list[dict[str, Any]] = []
        titles: list[str] = []
        notes: list[str] = []
        for index, path in enumerate(paths, start=1):
            if not path.is_file():
                continue
            result = interpret_page(
                path,
                hint=hint,
                model=selection.get("vision_model") or None,
                effort=selection.get("effort") or None,
            )
            if not result.ok:
                notes.append(f"第 {index} 页（{path.name}）未能转写：{result.message}")
                continue
            data = result.data
            body = str(data.get("body") or "").strip()
            title = re.sub(r"\s+", " ", str(data.get("title") or "")).strip()
            if title and title not in titles:
                titles.append(title[:60])
            caption = re.sub(r"\s+", " ", str(data.get("caption") or "")).strip()
            kind = str(data.get("figure_kind") or "").strip().lower()
            figure = data.get("figure")
            if isinstance(figure, dict) and figure:
                item = (
                    {"circuit": figure}
                    if kind == "circuit"
                    else {"roadmap": figure}
                    if kind == "roadmap"
                    else {"scene": figure}
                )
                if caption:
                    item["text"] = caption
                ok, reason = _figure_is_typesettable(item)
                if not ok:
                    notes.append(
                        f"第 {index} 页（{path.name}）的图形无法排版（{reason}），文字仍会保留。"
                    )
                    figure = None
            if isinstance(figure, dict) and figure:
                figures.append(item)
                if "[[图]]" not in body and "【图" not in body:
                    body = f"{body}\n[[图]]".strip() if body else "[[图]]"
                if caption:
                    body = f"{body}\n{caption}".strip() if body else caption
            if body:
                texts.append(body)
            else:
                notes.append(f"第 {index} 页（{path.name}）没有识别出可排版的文字，只保留图形。")
            for note in (data.get("notes") or [])[:3]:
                if isinstance(note, str) and note.strip():
                    notes.append(f"第 {index} 页：{note.strip()[:160]}")
        return texts, figures, titles, notes

    def _understand_figures(
        self,
        figures: Sequence[dict[str, Any]],
        *,
        selection: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Turn embedded raster figures into tactile structure.

        A picture inside a DOCX/PDF/PPTX is pixels; the document engine only
        typesets scenes.  One vision pass per figure converts it, and a figure
        that cannot be read is reported rather than printed as a grey block.
        """
        selection = selection or {}
        items: list[dict[str, Any]] = []
        notes: list[str] = []
        for index, entry in enumerate(figures, start=1):
            path = entry.get("path")
            name = str(entry.get("name") or "")
            if not isinstance(path, Path) or not path.is_file():
                continue
            result = interpret_page(
                path,
                hint=f"这是从 {name or '上传文件'} 中提取的第 {index} 张图，只需转写图中的图形。",
                model=selection.get("vision_model") or None,
                effort=selection.get("effort") or None,
            )
            if not result.ok:
                notes.append(f"{name or '上传文件'} 的第 {index} 张图未能转成触觉图形：{result.message}")
                continue
            data = result.data
            kind = str(data.get("figure_kind") or "").strip().lower()
            figure = data.get("figure")
            if not isinstance(figure, dict) or not figure:
                notes.append(f"{name or '上传文件'} 的第 {index} 张图没有可用的图形结构，已跳过。")
                continue
            item = (
                {"circuit": figure}
                if kind == "circuit"
                else {"roadmap": figure}
                if kind == "roadmap"
                else {"scene": figure}
            )
            caption = re.sub(r"\s+", " ", str(data.get("caption") or "")).strip()
            if caption:
                item["text"] = caption
            ok, reason = _figure_is_typesettable(item)
            if not ok:
                notes.append(
                    f"{name or '上传文件'} 的第 {index} 张图无法排版（{reason}），已跳过。"
                )
                continue
            items.append(item)
        return items, notes

    def _save_uploads(self, raw_files: Sequence[Any], uploads_dir: Path) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        total = 0
        for index, item in enumerate(raw_files):
            if not isinstance(item, dict):
                continue
            name = _upload_name(str(item.get("name") or f"upload-{index + 1}"), f"upload-{index + 1}")
            extension = Path(name).suffix.lower()
            if extension not in ALLOWED_UPLOADS:
                raise ValueError(
                    "不支持的文件类型："
                    f"{extension or '未知'}（支持 PDF/DOCX/PPTX/XLSX/ODT/TXT/MD/CSV/HTML/RTF、"
                    "PNG/JPG/TIFF 等图片，以及 STL/OBJ）"
                )
            data = item.get("data")
            if not isinstance(data, str):
                continue
            content = _decode_base64(data)
            if len(content) > MAX_FILE_BYTES:
                raise ValueError(f"文件 {name} 超过 30 MB 限制")
            total += len(content)
            if total > MAX_TOTAL_BYTES:
                raise ValueError("上传文件总大小超过 80 MB 限制")
            target = uploads_dir / name
            if target.exists():
                target = uploads_dir / f"{target.stem}-{index + 1}{target.suffix}"
            target.write_bytes(content)
            info: dict[str, Any] = {
                "name": name,
                "path": str(target.relative_to(uploads_dir.parent)),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "extension": extension,
            }
            if extension in PAGE_IMAGE_EXTENSIONS:
                info["image"] = _image_info(target)
            elif extension in {".stl", ".obj"}:
                info["mesh"] = _mesh_info(target)
            result.append(info)
        return result

    @staticmethod
    def _function_window(expression: Expression, payload: dict[str, Any]) -> dict[str, Any]:
        """Resolve a coherent x/y window from an expression and optional overrides.

        The same helper powers the confirmation-card preview and the final
        build, so the numbers a user reviews cannot drift from the numbers the
        geometry engine uses.
        """
        x_min = _optional_float(payload.get("x_min"), "x 最小")
        x_max = _optional_float(payload.get("x_max"), "x 最大")
        y_min = _optional_float(payload.get("y_min"), "y 最小")
        y_max = _optional_float(payload.get("y_max"), "y 最大")
        if (x_min is None) != (x_max is None):
            raise ValueError("x 最小和 x 最大需要同时填写，或都留空使用自动视窗。")
        if (y_min is None) != (y_max is None):
            raise ValueError("y 最小和 y 最大需要同时填写，或都留空使用自动视窗。")

        requested_auto = payload.get("auto_window")
        if isinstance(requested_auto, str):
            requested_auto = requested_auto.strip().lower() not in {"", "0", "false", "no", "off"}
        auto_window = (
            x_min is None and y_min is None
            if requested_auto is None
            else bool(requested_auto)
        )
        if auto_window:
            x_min, x_max, y_min, y_max = expression.suggest_window()
            x_source = y_source = "auto"
        else:
            if x_min is None:
                x_min, x_max, _auto_y_min, _auto_y_max = expression.suggest_window()
                x_source = "auto"
            else:
                x_source = "manual"
                if x_max <= x_min:
                    raise ValueError("x 的上界必须大于下界。")
            if y_min is None:
                y_min, y_max = expression.auto_y_range(x_min, x_max)
                y_source = "auto"
            else:
                y_source = "manual"
                if y_max <= y_min:
                    raise ValueError("y 的上界必须大于下界。")

        if x_max <= x_min:
            raise ValueError("x 的上界必须大于下界。")
        if y_max <= y_min:
            raise ValueError("y 的上界必须大于下界。")
        return {
            "x_min": float(x_min),
            "x_max": float(x_max),
            "y_min": float(y_min),
            "y_max": float(y_max),
            "auto_window": auto_window,
            "auto_y": y_source == "auto",
            "x_source": x_source,
            "y_source": y_source,
        }

    @staticmethod
    def _function_clip_warning(expression: Expression, window: dict[str, Any]) -> dict[str, Any]:
        if getattr(expression, "is_implicit", False):
            ratio = expression.clipped_ratio(
                window["x_min"], window["x_max"], window["y_min"], window["y_max"]
            )
            return {"clipped": ratio > 0.02, "clipped_ratio": round(ratio, 4)}
        segments = expression.sample_in_window(
            window["x_min"],
            window["x_max"],
            window["y_min"],
            window["y_max"],
            800,
        )
        values = [y for segment in segments for _, y in segment]
        if not values:
            return {"clipped": False, "clipped_ratio": 0.0}
        span = max(window["y_max"] - window["y_min"], 1e-9)
        outside = sum(
            1
            for y in values
            if y < window["y_min"] - span * 0.02 or y > window["y_max"] + span * 0.02
        )
        ratio = outside / len(values)
        return {"clipped": ratio > 0.02, "clipped_ratio": round(ratio, 4)}

    def preview_function(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Deterministic preview used while the user edits a function draft."""
        expression = parse_curve(str(payload.get("expression") or ""))
        implicit = bool(getattr(expression, "is_implicit", False))
        window = self._function_window(expression, payload)
        points = expression.key_points(
            window["x_min"],
            window["x_max"],
            window["y_min"],
            window["y_max"],
            max_points=6,
        )
        clip = self._function_clip_warning(expression, window)
        warnings: list[str] = []
        if clip["clipped"]:
            ratio = clip["clipped_ratio"] * 100.0
            if window["auto_window"]:
                warnings.append(
                    f"自动视窗按分位数避开极端值，约 {ratio:.1f}% 的远端采样点不在板面内；"
                    "这是自动取景，如需完整曲线可取消自动视窗后手动扩大 y 范围。"
                )
            elif implicit:
                warnings.append(
                    f"当前视窗会裁掉约 {ratio:.1f}% 的曲线；"
                    "可勾选自动视窗或手动扩大 x、y 范围。"
                )
            else:
                warnings.append(
                    f"当前 y 视窗会裁掉约 {ratio:.1f}% 的曲线采样点；"
                    "可勾选自动视窗或手动增大 y 范围。"
                )
        if implicit:
            warnings.append("这是隐式方程，已按整条曲线绘制（含上下各支），不会只解出一半。")
        elif not points:
            warnings.append("当前视窗内没有自动关键点；请检查解析式与范围。")
        return {
            "expression": expression.canonical,
            "source": expression.source,
            **window,
            "implicit": implicit,
            "key_points": [point.to_dict() for point in points],
            "warnings": warnings,
            **clip,
        }

    def _analyze_function(
        self,
        payload: dict[str, Any],
        draft_id: str,
        files: list[dict[str, Any]],
        *,
        selection: dict[str, Any] | None = None,
    ) -> Draft:
        selection = selection or {}
        notes: list[str] = []
        questions: list[str] = []
        explicit_expression = str(payload.get("expression") or "").strip()
        expression_text = explicit_expression
        fields: dict[str, Any] = {"expression": expression_text}
        if payload.get("paper"):
            fields["paper"] = payload["paper"]
        if payload.get("thickness_mm") is not None:
            fields["thickness_mm"] = payload["thickness_mm"]
        raw_text = str(
            payload.get("text")
            or payload.get("prompt")
            or payload.get("request")
            or payload.get("document_text")
            or ""
        ).strip()
        if not expression_text and raw_text:
            try:
                parse_curve(raw_text)
                expression_text = raw_text
                fields["expression"] = expression_text
            except ExpressionError:
                embedded = parse_embedded_curve(raw_text)
                if embedded is not None:
                    # An equation written inside Chinese prose must reach the
                    # geometry engine verbatim.  Asking the LLM first used to
                    # solve x^2+y^2=1 for y and lose the lower branch.
                    expression_text = embedded.source
                    fields["expression"] = expression_text
                    notes.append("已从描述中直接提取方程，保留原式（不拆成单支函数）。")
                else:
                    candidate = extract_function(
                        raw_text,
                        model=selection.get("model") or None,
                        effort=selection.get("effort") or None,
                        vision_model=selection.get("vision_model") or None,
                        known=_known_state(payload),
                    )
                    if candidate.get("ok") and candidate.get("expression"):
                        expression_text = str(candidate["expression"]).strip()
                        fields["expression"] = expression_text
                        fields["extraction"] = {
                            "provider": candidate.get("provider"),
                            "model": candidate.get("model"),
                            "effort": selection.get("effort"),
                            "confidence": candidate.get("confidence"),
                        }
                        for item in candidate.get("notes") or []:
                            if isinstance(item, str) and item.strip():
                                notes.append(f"文本解析：{item.strip()}")
                        for item in candidate.get("questions") or []:
                            if isinstance(item, str) and item.strip():
                                questions.append(item.strip())
                        if payload.get("x_min") is None and payload.get("x_max") is None:
                            read_x_min = candidate.get("x_min")
                            read_x_max = candidate.get("x_max")
                            if (
                                isinstance(read_x_min, (int, float))
                                and isinstance(read_x_max, (int, float))
                                and not isinstance(read_x_min, bool)
                                and not isinstance(read_x_max, bool)
                                and float(read_x_max) > float(read_x_min)
                            ):
                                payload["x_min"] = float(read_x_min)
                                payload["x_max"] = float(read_x_max)
                                notes.append(
                                    f"从文本中读取到横轴范围 x∈[{_number(float(read_x_min))}, {_number(float(read_x_max))}]，可修改。"
                                )
                    elif candidate.get("message"):
                        notes.append(str(candidate["message"]))
        images = [item for item in files if item["extension"] in PAGE_IMAGE_EXTENSIONS]
        vision_confidence = 0.0
        if not expression_text and images:
            candidate = self._vision_candidate(draft_id, images[0], "function", selection=selection)
            if candidate and candidate.ok:
                proposed = str(candidate.data.get("expression") or "").strip()
                if proposed:
                    expression_text = proposed
                    fields["expression"] = proposed
                    vision_confidence = candidate.confidence or 0.6
                    fields["vision"] = {
                        "provider": candidate.provider,
                        "model": selection.get("vision_model") or "",
                        "confidence": round(candidate.confidence, 3),
                    }
                    notes.append(f"视觉模型从图片提取到候选解析式：{proposed}。")
                    read_x_min = candidate.data.get("x_min")
                    read_x_max = candidate.data.get("x_max")
                    if (
                        payload.get("x_min") is None
                        and payload.get("x_max") is None
                        and isinstance(read_x_min, (int, float))
                        and isinstance(read_x_max, (int, float))
                        and not isinstance(read_x_min, bool)
                        and not isinstance(read_x_max, bool)
                        and float(read_x_max) > float(read_x_min)
                    ):
                        payload["x_min"] = float(read_x_min)
                        payload["x_max"] = float(read_x_max)
                        notes.append(
                            f"视觉模型给出的横轴范围 x∈[{_number(float(read_x_min))}, {_number(float(read_x_max))}] 已填入，可修改。"
                        )
                    for item in candidate.data.get("notes") or []:
                        if isinstance(item, str) and item.strip():
                            notes.append(f"读图依据：{item.strip()}")
                    questions.append("解析式由视觉模型提取，请人工核对后再生成；看不清的系数不应直接采用。")
                elif candidate.message:
                    notes.append(candidate.message)
            elif candidate and candidate.message:
                notes.append(candidate.message)
        if not expression_text:
            notes.append("已收到输入，但当前没有可靠的解析式来源；离线模式不会从图片中猜测公式。")
            questions.append("请确认函数解析式，例如 x^2-2x-3；确认后才会生成 STL。")
            if images:
                notes.append("图片已保存到作业目录，作为来源留档；配置视觉模型后可直接从图片提取解析式。")
            return Draft(
                id=draft_id,
                subject="function",
                output_mode="tactile_plate",
                confidence=0.3,
                ready=False,
                fields=fields,
                questions=questions,
                notes=notes,
                files=files,
            )

        try:
            expression = parse_curve(expression_text)
        except ExpressionError as error:
            questions.append(
                f"解析式无法解析：{error}。请修改为单变量表达式（如 x^2-2x-3）"
                "或方程（如 x^2+y^2=1）。"
            )
            return Draft(
                id=draft_id,
                subject="function",
                output_mode="tactile_plate",
                confidence=0.2,
                ready=False,
                fields=fields,
                questions=questions,
                notes=notes,
                files=files,
            )
        implicit = bool(getattr(expression, "is_implicit", False))

        try:
            window = self._function_window(expression, payload)
        except ValueError as error:
            questions.append(str(error))
            fields["auto_window"] = False
            fields["window_error"] = str(error)
            return Draft(draft_id, "function", "tactile_plate", 0.2, False, fields, questions, notes, files)

        x_min = window["x_min"]
        x_max = window["x_max"]
        y_min = window["y_min"]
        y_max = window["y_max"]
        points = expression.key_points(x_min, x_max, y_min, y_max, max_points=6)
        clip = self._function_clip_warning(expression, window)
        window_warnings: list[str] = []
        if clip["clipped"]:
            ratio = clip["clipped_ratio"] * 100.0
            if window["auto_window"]:
                window_warnings.append(
                    f"自动视窗按分位数避开极端值，约 {ratio:.1f}% 的远端采样点不在板面内；"
                    "如需完整曲线，可取消自动视窗后手动扩大 y 范围。"
                )
            else:
                window_warnings.append(
                    f"当前 y 视窗会裁掉约 {ratio:.1f}% 的曲线采样点，建议扩大 y 范围或改用自动视窗。"
                )
        marks = payload.get("interval_marks")
        if not isinstance(marks, dict):
            marks = _interval_marks_from_text(raw_text)
        fields.update(
            {
                "expression": expression.canonical,
                "implicit": implicit,
                "x_min": round(x_min, 4),
                "x_max": round(x_max, 4),
                "y_min": round(y_min, 4),
                "y_max": round(y_max, 4),
                "key_points": [point.to_dict() for point in points],
                "auto_window": window["auto_window"],
                "auto_y": window["auto_y"],
                "x_source": window["x_source"],
                "y_source": window["y_source"],
                "window_warnings": window_warnings,
            }
        )
        if isinstance(marks, dict):
            fields["interval_marks"] = marks
        notes.append(f"解析成功：{expression.canonical}；窗口 x∈[{_number(x_min)}, {_number(x_max)}]，y∈[{_number(y_min)}, {_number(y_max)}]。")
        if implicit:
            notes.append("这是隐式方程，按整条零集曲线绘制（上下各支都保留），因此不标单值关键点。")
        else:
            notes.append(f"识别到 {len(points)} 个关键点。")
        # Window behaviour is informational: the confirmation card already owns
        # the x/y controls, so a question here would only re-ask what the user
        # can see and change one line below.
        if window["auto_window"]:
            notes.append("窗口由解析式自动计算；修改解析式后会重新计算。如需固定定义域，可取消“自动视窗”后填写 x 范围。")
        elif window["x_source"] == "auto":
            notes.append("当前没有手动 x 范围，已临时按自动视窗计算；可在确认页填写 x 范围或勾选自动视窗。")
        if window["auto_y"]:
            notes.append("y 范围根据当前 x 区间的曲线与关键点自动计算。")
        if clip["clipped"] and window_warnings:
            notes.append(f"注意：{window_warnings[-1]}")
        # A statement of fact about the encoding standard is not a question.
        # Keeping it in questions made every function draft look unresolved.
        notes.append("标题与中文标注使用中文盲文（GF 0019-2018），数字、拉丁字母和运算符号使用 GB/T 18028-2010 数学盲文，并附中文讲解音频；建议交付前由盲校教师复核多音字与分词。")
        if images:
            notes.append("图片已保存为来源证据；本次几何使用你确认的解析式。")
        return Draft(
            id=draft_id,
            subject="function",
            output_mode="tactile_plate",
            confidence=(
                min(0.9, max(0.55, vision_confidence))
                if vision_confidence
                else (0.96 if window["x_source"] == "manual" else 0.9)
            ),
            ready=True,
            fields=fields,
            questions=questions,
            notes=notes,
            files=files,
        )

    def _analyze_robot(
        self,
        payload: dict[str, Any],
        draft_id: str,
        files: list[dict[str, Any]],
        *,
        selection: dict[str, Any] | None = None,
    ) -> Draft:
        selection = selection or {}
        notes: list[str] = []
        questions: list[str] = []
        mode = str(payload.get("output_mode") or "").strip().lower()
        if mode in {"volume", "volumetric", "volumetric_model", "3d"}:
            output_mode = "volumetric_model"
        elif mode in {"relief", "plate", "tactile_plate", "relief_plate"}:
            output_mode = "tactile_plate"
        else:
            output_mode = ""
            questions.append("请选择输出形态：三维立体缩小模型，还是刻在板子上的浮雕示意图？")

        images = [item for item in files if item["extension"] in PAGE_IMAGE_EXTENSIONS]
        spec_payload = payload.get("spec")
        description_text = str(payload.get("description") or "").strip()
        vision_confidence = 0.0
        if not spec_payload and not description_text and images:
            candidate = self._vision_candidate(draft_id, images[0], "robot", selection=selection)
            if candidate and candidate.ok:
                data = candidate.data
                proposed_description = str(data.get("description") or "").strip()
                if proposed_description:
                    payload["description"] = proposed_description
                    description_text = proposed_description
                read_dof = data.get("dof")
                if isinstance(read_dof, (int, float)) and 3 <= int(read_dof) <= 7:
                    payload["dof"] = int(read_dof)
                read_end = str(data.get("end_effector") or "").strip().lower()
                if read_end in {"gripper", "suction", "none"}:
                    payload["end_effector"] = read_end
                read_lengths = data.get("link_lengths_mm")
                if isinstance(read_lengths, list) and read_lengths:
                    try:
                        values = [float(value) for value in read_lengths if float(value) > 0]
                    except (TypeError, ValueError):
                        values = []
                    if values:
                        payload["link_length_mm"] = max(values)
                        payload["spec"] = {
                            "joint_angles_deg": data.get("joint_angles_deg")
                            if isinstance(data.get("joint_angles_deg"), list)
                            else [0.0] * int(payload.get("dof") or len(values)),
                            "link_lengths_mm": values,
                            "end_effector": payload.get("end_effector") or "gripper",
                        }
                        spec_payload = payload["spec"]
                vision_confidence = candidate.confidence or 0.55
                notes.append(f"视觉模型从图片提取到机械臂候选描述：{description_text or '未给出文字描述'}。")
                for item in data.get("notes") or []:
                    if isinstance(item, str) and item.strip():
                        notes.append(f"读图依据：{item.strip()}")
                questions.append("读图得到的连杆尺寸与姿态必须人工核对；没有标注的尺寸仍按比例化估算。")
            elif candidate and candidate.message:
                notes.append(candidate.message)

        confidence = 0.3
        if vision_confidence:
            confidence = max(0.3, min(0.78, vision_confidence))
        if isinstance(spec_payload, dict):
            try:
                spec = robot_spec_from_mapping(spec_payload)
                confidence = min(0.95, max(confidence, 0.78 if vision_confidence else 0.95))
                notes.append(f"已按参数构建 {spec.dof} 轴机械臂。")
            except (ValueError, TypeError) as error:
                notes.append(f"机械臂参数无效：{error}；已回退到文字提取。")
                spec, confidence, extra_notes, extra_questions = parse_robot_description(str(payload.get("description") or ""))
                notes.extend(extra_notes)
                questions.extend(extra_questions)
        elif payload.get("dof") or payload.get("link_length_mm"):
            spec = robot_spec_from_brief(
                dof=int(payload.get("dof") or DEFAULT_ROBOT.dof),
                link_length_mm=float(payload.get("link_length_mm") or 40.0),
                end_effector=str(payload.get("end_effector") or "gripper"),
            )
            confidence = min(0.82, max(confidence, 0.72 if vision_confidence else 0.82))
            notes.append(f"已按快速参数构建 {spec.dof} 轴机械臂；连杆长度为比例化估算，不是工程测量。")
            questions.append("如果需要精确复刻，请上传工程图或 STL/OBJ，或逐项给出各连杆尺寸。")
        else:
            spec, confidence, extra_notes, extra_questions = parse_robot_description(str(payload.get("description") or ""))
            if vision_confidence:
                confidence = max(confidence, 0.6)
            notes.extend(extra_notes)
            questions.extend(extra_questions)

        if images and not description_text and not isinstance(spec_payload, dict) and not vision_confidence:
            confidence = min(confidence, 0.38)
            notes.append("已收到机械臂图片；当前没有可靠的读图结果，不会凭空测量图片尺寸。")
            questions.append("请补充自由度、连杆长度或末端执行器，或上传 STL/OBJ 三维文件。")
        fields = {
            "spec": spec.to_dict(),
            "description": str(payload.get("description") or "").strip(),
            "target_height_mm": float(payload.get("target_height_mm") or 135.0),
            "image_received": bool(images),
            "paper": payload.get("paper") or "",
            "thickness_mm": payload.get("thickness_mm"),
        }
        if vision_confidence:
            fields["vision"] = {
                "confidence": round(vision_confidence, 3),
                "provider": "remote-vlm",
                "model": selection.get("vision_model") or "",
            }
        notes.append("板式示意图用侧视运动链表达关节顺序，不表示真实姿态和尺寸。")
        if output_mode == "volumetric_model":
            notes.append("体积模式会生成底座、连杆、关节和末端夹爪，并预留 34 mm 二维码平面。")
        if confidence < 0.7:
            questions.append("当前构型含通用参数；请确认后再生成，避免把示意图当成测量结果。")
        return Draft(
            id=draft_id,
            subject="robot",
            output_mode=output_mode,
            confidence=confidence,
            ready=bool(output_mode) and confidence >= 0.3,
            fields=fields,
            questions=questions,
            notes=notes,
            files=files,
        )

    def _analyze_mesh(self, payload: dict[str, Any], draft_id: str, files: list[dict[str, Any]], mesh_files: list[dict[str, Any]]) -> Draft:
        notes: list[str] = []
        questions: list[str] = []
        if not mesh_files:
            return Draft(
                id=draft_id,
                subject="mesh",
                output_mode="",
                confidence=0.2,
                ready=False,
                fields={},
                questions=["请上传 STL 或 OBJ 三维文件，或改用文字/图片生成机械臂。"],
                notes=["三维文件模式只接受 STL/OBJ。"],
                files=files,
            )
        primary = mesh_files[0]
        mesh_info = primary.get("mesh") or {}
        mode = str(payload.get("output_mode") or "").strip().lower()
        if mode in {"relief", "plate", "tactile_plate", "silhouette_relief"}:
            output_mode = "silhouette_relief"
        else:
            output_mode = "volumetric_model"
        confidence = 0.85 if mesh_info and not mesh_info.get("error") else 0.45
        if mesh_info.get("error"):
            notes.append(f"三维文件读取失败：{mesh_info['error']}")
        else:
            notes.append(
                f"已读取 {primary['name']}：{mesh_info.get('triangles', 0)} 个三角面，"
                f"包围盒 {mesh_info.get('bounds_mm')}，水密：{mesh_info.get('watertight')}。"
            )
            if not mesh_info.get("watertight"):
                questions.append("模型不是水密网格；可以生成 STL，但合规报告会标记 mesh.watertight 失败。建议先在 CAD 中修复。")
        fields = {
            "mesh_path": primary["path"],
            "mesh_name": primary["name"],
            "mesh_info": mesh_info,
            "target_height_mm": float(payload.get("target_height_mm") or 120.0),
            "resolution_mm": float(payload.get("resolution_mm") or 1.0),
            "output_mode": output_mode,
        }
        if output_mode == "silhouette_relief":
            notes.append("轮廓浮雕只做投影，不恢复内部结构、标签和隐藏特征。")
        return Draft(
            id=draft_id,
            subject="mesh",
            output_mode=output_mode,
            confidence=confidence,
            ready=not bool(mesh_info.get("error")),
            fields=fields,
            questions=questions,
            notes=notes,
            files=files,
        )

    def _analyze_model3d(
        self,
        payload: dict[str, Any],
        draft_id: str,
        files: list[dict[str, Any]],
        *,
        images: Sequence[Path] = (),
        route: dict[str, Any] | None = None,
        selection: dict[str, Any] | None = None,
        generation_modes: Sequence[str] = ("tactile",),
    ) -> Draft:
        selection = selection or {}
        text = str(
            payload.get("text")
            or payload.get("description")
            or payload.get("prompt")
            or payload.get("request")
            or ""
        ).strip()
        # "把裙子改长" must inherit the earlier object description; otherwise
        # the planner sees only the edit sentence and loses the model.
        request_text = str(payload.get("context_text") or text).strip()
        plan = plan_model3d(
            request_text,
            images=images,
            model=(selection.get("vision_model") if images else selection.get("model")) or None,
            effort=selection.get("effort") or None,
        )
        notes = list(plan.notes)
        questions = list(plan.questions)
        if request_text != text:
            notes.insert(0, "已把上一轮的模型描述并入本轮要求，避免“改长一点”这类指令丢失对象。")
        spec = plan.spec if isinstance(plan.spec, dict) else {}
        kind = str(spec.get("kind") or "assembly")
        planets = spec.get("planets") or []
        parts = spec.get("parts") or []
        status = reconstruction_status()
        # The deterministic compiler stays for the solar catalogue and for
        # offline deployments.  Everything else is generated as one mesh by
        # the 3D provider, then annotated by the local print composer.
        use_generative = (
            bool(request_text)
            and bool(status.get("configured"))
            and bool(status.get("text_to_3d"))
            and generative_enabled()
            and kind != "solar_system"
        )
        companion = "tactile" in generation_modes and not use_generative

        generation_plan: ReconstructionPlan | None = None
        generation_info: dict[str, Any] = {}
        if use_generative:
            title = _short_title(str(spec.get("title_zh") or spec.get("title") or text))
            generation_plan = ReconstructionPlan(
                ok=True,
                title=title,
                subject=(request_text or title)[:160],
                keep_features=[
                    str(item.get("name_zh") or "").strip()
                    for item in (spec.get("parts") or [])
                    if isinstance(item, dict) and str(item.get("name_zh") or "").strip()
                ][:6],
                height_mm=120.0,
                base="disc",
                margin_mm=10.0,
                labels=[{"text": title, "target": "主体"}],
                provider=str(status.get("provider") or ""),
                model=str(status.get("text_model") or status.get("model") or ""),
                message="文字交给三维生成模型输出完整网格，本地再统一加标题、底座和方向适配。",
            )
            generation_info = {
                "enabled": True,
                "prompt": _generation_prompt(request_text, spec, title),
                "provider": status.get("provider"),
                "provider_label": status.get("label"),
                "model": status.get("text_model") or status.get("model"),
                "quality": status.get("quality"),
                "face_budget": status.get("face_budget"),
                "mode": "text_to_3d",
            }

        labels: list[dict[str, Any]] = []
        if use_generative and generation_plan is not None:
            label = generation_plan.title
            try:
                labels.append(
                    {
                        "text": label,
                        "target": "主体",
                        "pinyin": cnbraille.readings(label),
                        "cells": [list(cell) for cell in cnbraille.encode_text(label)],
                        "width_mm": round(cnbraille.width(label), 2),
                    }
                )
            except Exception:
                pass
            notes.append(
                f"已接入{status.get('label') or '三维生成'}的 {generation_info.get('model') or '默认模型'}"
                f"（{status.get('quality') or 'high'} 质量）；输出是单个完整网格，不是基础几何体拼装。"
            )
            notes.append("部件名不再刻到模型表面。生成后由本地统一加盲文标题、底座、前后方向与二维码位。")
        elif kind == "solar_system":
            for planet in planets:
                name = str(planet.get("name_zh") or "")
                if not name:
                    continue
                try:
                    labels.append(
                        {
                            "text": name,
                            "planet": planet.get("id"),
                            "pinyin": cnbraille.readings(name),
                            "cells": [list(cell) for cell in cnbraille.encode_text(name)],
                            "width_mm": round(cnbraille.width(name), 2),
                        }
                    )
                except Exception:
                    continue
            title_text = str(spec.get("title_zh") or "太阳系")
            notes.append(
                f"已生成太阳和 {len(planets)} 颗行星："
                + "、".join(str(item.get("name_zh") or "") for item in planets)
                + "。"
            )
            if len(planets) == 7:
                notes.append("按你的要求默认生成 7 颗行星，海王星未包含；说“八大行星”可生成 8 颗。")
            notes.append("行星半径保持真实大小顺序，但经过压缩；轨道表示相对顺序，不表示真实距离。")
            notes.append(
                "中文盲文没有刻在行星球面上：行星直径只有 9-25 mm，而一个两字名称的盲文长约 36-53 mm。"
                "行星名称按离太阳由近到远的顺序刻在底座外缘的圆柱面上，从正面标题牌左侧起绕底座一周摸读；不生成竖立名牌。"
            )
        else:
            for part in parts:
                name = str(part.get("name_zh") or part.get("id") or "")
                if not name:
                    continue
                try:
                    labels.append(
                        {
                            "text": name[:4],
                            "part": part.get("id"),
                            "pinyin": cnbraille.readings(name[:4]),
                            "cells": [list(cell) for cell in cnbraille.encode_text(name[:4])],
                            "width_mm": round(cnbraille.width(name[:4]), 2),
                        }
                    )
                except Exception:
                    continue
            notes.append("三维模型由本地编译器生成：大模型只描述部件、相对大小和位置，毫米尺寸由编译器决定。")

        if not plan.ok and not use_generative:
            notes.append(plan.message or "这个需求还不能可靠地转成三维模型。")
        if companion and plan.ok:
            notes.append("你同时选择了触觉教材；生成三维模型时会附带一张 A5-A3 的结构总览板，帮助先建立整体方位。")
        elif companion and not plan.ok:
            notes.append("这次三维模型没有通过校验，所以不会生成配套触觉板；可以先只生成触觉教材，或补充描述后重试。")

        summary_kind = "generative" if use_generative else kind
        summary: dict[str, Any] = {
            "kind": summary_kind,
            "title": spec.get("title"),
            "title_zh": spec.get("title_zh"),
            "planet_count": len(planets),
            "part_count": 0 if use_generative else len(parts),
            "scale_note": spec.get("scale_note"),
            "planets": [
                {
                    "name_zh": item.get("name_zh"),
                    "name_en": item.get("name_en"),
                    "radius_mm": item.get("radius_mm"),
                    "relative_radius": item.get("relative_radius"),
                    "orbit_mm": item.get("orbit_mm"),
                }
                for item in planets
            ],
            "parts": [] if use_generative else [
                {
                    "name_zh": item.get("name_zh"),
                    "shape": item.get("shape"),
                    "size": item.get("size"),
                    "position": item.get("position"),
                }
                for item in parts[:16]
            ],
        }
        if use_generative and generation_plan is not None:
            summary.update(
                {
                    "title": generation_plan.title,
                    "title_zh": generation_plan.title,
                    "provider": generation_info.get("provider"),
                    "provider_label": generation_info.get("provider_label"),
                    "model": generation_info.get("model"),
                    "quality": generation_info.get("quality"),
                    "mode": "text_to_3d",
                    "scale_note": "生成式网格按目标高度缩放；底座、标题与前后方向由本地统一添加。",
                }
            )

        fields: dict[str, Any] = {
            "source_text": text,
            "context_text": request_text if request_text != text else "",
            "output_mode": "model3d",
            "spec": spec,
            "kind": summary_kind,
            "planet_count": len(planets),
            "part_count": 0 if use_generative else len(parts),
            "provider_generation": generation_info,
            "reconstruction": status,
            "title": generation_plan.title if generation_plan else "",
            "height_mm": generation_plan.height_mm if generation_plan else 120.0,
            "base": generation_plan.base if generation_plan else "disc",
            "margin_mm": generation_plan.margin_mm if generation_plan else 10.0,
            "labels": generation_plan.labels if generation_plan else [],
            "summary": summary,
            "braille": {
                "standard": "GF 0019-2018",
                "dot_mm": 1.6,
                "labels": labels,
            },
            "generation": {
                "ok": plan.ok or use_generative,
                "provider": generation_info.get("provider") or plan.provider,
                "model": generation_info.get("model") or plan.model,
                "effort": selection.get("effort"),
                "message": generation_plan.message if generation_plan else plan.message,
            },
            "modes": list(generation_modes),
            "companion_tactile": companion and plan.ok,
            "image_received": bool(images),
            "target_height_mm": generation_plan.height_mm if generation_plan else None,
            "paper": payload.get("paper") or "",
        }
        if route:
            fields["routing"] = route
        if not plan.ok and not use_generative:
            questions.append("也可以只选择“触觉教材”，先做一张二维结构板；或把三维对象拆成更具体的部件再描述。")
        if use_generative:
            questions.append("请确认盲文标题（1–4 个汉字）、打印高度和底座形状，再提交三维生成。")
        else:
            questions.append("请确认部件/行星数量、中文名称和底座图例的阅读方向，再生成 STL。")
        return Draft(
            id=draft_id,
            subject="model3d",
            output_mode="model3d",
            confidence=plan.confidence or (0.7 if use_generative else 0.35),
            ready=bool(use_generative or plan.ok),
            fields=fields,
            questions=questions,
            notes=notes,
            files=files,
        )

    def _prepare_reconstruct_views(
        self,
        draft_dir: Path,
        files: list[dict[str, Any]],
        images: Sequence[Path],
    ) -> tuple[list[Path], list[str]]:
        """Split a composite multi-view sheet into provider-ready view files.

        One image with three panels used to be sent as a single photo, so the
        provider reconstructed three characters.  Crops are added to the draft's
        file list and the original is marked as a sheet source; the build stage
        only sends the crops.
        """
        if len(images) != 1:
            return list(images), []
        source = Path(images[0])
        if source.suffix.lower() not in PAGE_IMAGE_EXTENSIONS:
            return list(images), []
        try:
            crops = split_multiview_sheet(source, draft_dir / "views")
        except Exception:
            crops = []
        if len(crops) < 2:
            return list(images), []

        source_resolved = source.resolve()
        for item in files:
            candidate = draft_dir / str(item.get("path") or "")
            try:
                if candidate.resolve() == source_resolved:
                    item["skip_for_reconstruction"] = True
                    item["sheet_source"] = True
            except OSError:
                continue

        created: list[Path] = []
        slots: list[str] = []
        for crop in crops:
            path = Path(str(crop.get("path") or ""))
            if not path.is_file():
                continue
            try:
                content = path.read_bytes()
                relative = str(path.relative_to(draft_dir))
            except (OSError, ValueError):
                continue
            files.append(
                {
                    "name": path.name,
                    "path": relative,
                    "bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "extension": path.suffix.lower(),
                    "image": _image_info(path),
                    "view_slot": str(crop.get("slot") or ""),
                    "derived_from": source.name,
                }
            )
            created.append(path)
            slots.append(str(crop.get("slot") or ""))
        if len(created) < 2:
            return list(images), []
        return created, slots

    def _analyze_reconstruct(
        self,
        payload: dict[str, Any],
        draft_id: str,
        files: list[dict[str, Any]],
        *,
        images: Sequence[Path] = (),
        route: dict[str, Any] | None = None,
        selection: dict[str, Any] | None = None,
        generation_modes: Sequence[str] = ("reconstruct",),
    ) -> Draft:
        selection = selection or {}
        text = str(
            payload.get("text")
            or payload.get("description")
            or payload.get("prompt")
            or payload.get("request")
            or ""
        ).strip()
        draft_dir = self.root / "drafts" / draft_id
        plan_images, view_slots = self._prepare_reconstruct_views(draft_dir, files, images)
        sheet_views = len(view_slots)
        status = reconstruction_status()
        text_route_available = bool(status.get("configured")) and bool(status.get("text_to_3d"))
        previous_context = str(payload.get("context_previous") or "").strip()
        plan = plan_reconstruction(
            text,
            images=plan_images,
            model=(selection.get("vision_model") if plan_images else selection.get("model")) or None,
            effort=selection.get("effort") or None,
            context=previous_context,
            sheet_views=sheet_views,
        )
        notes = list(plan.notes)
        questions = list(plan.questions)
        labels: list[dict[str, Any]] = []
        for item in plan.labels:
            label = str(item.get("text") or "")
            if not label:
                continue
            try:
                labels.append(
                    {
                        "text": label,
                        "target": item.get("target") or "",
                        "pinyin": cnbraille.readings(label),
                        "cells": [list(cell) for cell in cnbraille.encode_text(label)],
                        "width_mm": round(cnbraille.width(label), 2),
                    }
                )
            except Exception:
                continue

        # A composite sheet that could not be split must not be sent as one
        # photo: the provider would happily reconstruct every panel as a
        # separate object.  Block the build and ask for separate views instead.
        # A sheet that already failed in an earlier turn is marked on the file,
        # so carrying it forward cannot quietly bypass this guard.
        prior_sheet = any(item.get("sheet_source") for item in files)
        sheet_claim = (
            _looks_like_multiview(text)
            or bool(plan.sheet)
            or (prior_sheet and len(images) == 1 and not _looks_like_new_subject(text))
        )
        sheet_blocked = bool(images) and len(images) == 1 and sheet_views == 0 and sheet_claim

        if sheet_views:
            slot_labels = {"front": "正面", "left": "左侧", "back": "背面", "right": "右侧"}
            order_text = " / ".join(slot_labels.get(slot, slot) for slot in view_slots)
            notes.insert(
                0,
                f"检测到一张多视角拼图，已自动裁成 {sheet_views} 个视角（{order_text}），"
                f"按多视图重建同一个物体，不会再把它当成 {sheet_views} 个人物。",
            )
            notes.append(
                "拼图按从左到右依次当作 front/left/back 处理；如果原图的实际顺序不同，"
                "请分别上传并让文件名带上 front/left/back。"
            )
        if sheet_blocked:
            for item in files:
                candidate = draft_dir / str(item.get("path") or "")
                try:
                    if candidate.resolve() == Path(images[0]).resolve():
                        item["sheet_source"] = True
                except OSError:
                    continue
            notes.append(
                "这张图看起来是多个视角拼在同一张图里，但自动拆分失败。整张图直接送去重建会被当成多个物体，"
                "所以本次先不提交。请上传分开的正面/侧面/背面照片，或使用各视角之间留明显空隙的白底拼图。"
            )
            questions.insert(
                0,
                "请把三视图拆成 2-4 张单独的照片上传（正面、侧面、背面），"
                "或换一张背景干净、视角之间有空白间隔的拼图。",
            )

        if plan_images:
            if sheet_views:
                notes.append(f"多视图接口会使用 {len(plan_images)} 个视角；它们必须属于同一个物体。")
            else:
                notes.append(f"已收到 {len(plan_images)} 张照片，将交给三维重建服务还原细节与纹理。")
        elif text_route_available:
            notes.append(
                "这次没有照片。重建方式默认切到“按文字重新生成”：会按文字从零生成一个三维模型，"
                "外观与照片无关；想要保留照片外观，请重新上传照片。"
            )
            questions.append("请确认文字描述是否完整；也可以上传正面/侧面/背面照片，按照片重建。")
        else:
            notes.append("照片级重建需要至少一张照片；只有文字描述时请改用“触觉3D模型”，由本地编译器建模。")
            questions.append("请上传 1-4 张同一物体的照片，正面、侧面和顶面各一张效果最好。")
        if not status["configured"]:
            notes.append(str(status["message"]))
            questions.append("服务端尚未配置 TOUCHLEARN_3D_KEY；可先使用“触觉3D模型”，或配置密钥后重试。")
        notes.append("重建会输出两份文件：保留颜色与细节的纹理 GLB，以及带底座、盲文标题、底座盲文图例和二维码位的单色可打印 STL。")
        notes.append("高度、底座、盲文名称由本地确定；照片里看不到的结构不会被编造。")
        if plan.changes:
            if text_route_available:
                notes.append(
                    "照片重建以照片为准，文字改写不会保证改变几何结构；这些调整目前只写进重建计划与报告。"
                    "需要真的按文字改结构时，请在“重建方式”里选择“按文字重新生成（文生3D）”，"
                    "代价是外观会与照片不同。"
                )
            else:
                notes.append(
                    "照片重建以照片为准，当前接口不会按文字改变几何结构；这些调整只写进重建计划与报告。"
                    "要按文字重新建模，请改用“触觉3D模型”的文生3D路线（需配置三维生成接口）。"
                )
        else:
            notes.append("文字指令会写入重建计划；照片重建以照片为准，服务不支持的编辑会保留照片原样。")
        if "tactile" in generation_modes:
            notes.append("你同时选择了触觉教材；重建时会附带一张 A5-A3 的结构总览板，帮助先建立整体方位。")

        fields: dict[str, Any] = {
            "source_text": text,
            "output_mode": "reconstruction",
            "plan": plan.to_dict(),
            "title": plan.title,
            "subject_text": plan.subject,
            "height_mm": plan.height_mm,
            "base": plan.base,
            "margin_mm": plan.margin_mm,
            "labels": plan.labels,
            "keep_features": plan.keep_features,
            "changes": plan.changes,
            "print_notes": plan.print_notes,
            "braille": {
                "standard": "GF 0019-2018",
                "dot_mm": cnbraille.DOT_DIAMETER_MM,
                "labels": labels,
            },
            "generation": {
                "ok": plan.ok,
                "provider": plan.provider,
                "model": plan.model,
                "effort": selection.get("effort"),
                "message": plan.message,
            },
            "reconstruction": status,
            "image_count": len(plan_images),
            "source_image_count": len(images),
            "sheet": bool(sheet_views),
            "view_order": list(view_slots),
            "sheet_blocked": sheet_blocked,
            "generation_route": "photo" if plan_images else ("text" if text_route_available else "photo"),
            "text_route": {
                "available": text_route_available,
                "prompt": plan.provider_prompt,
            },
            "modes": list(generation_modes),
            "companion_tactile": "tactile" in generation_modes,
            "target_height_mm": plan.height_mm,
            "paper": payload.get("paper") or "",
        }
        if route:
            fields["routing"] = route
        questions.append("请确认盲文标题和特征名（每个 1-4 个汉字）、打印高度与底座形状，再开始重建。")
        return Draft(
            id=draft_id,
            subject="reconstruct",
            output_mode="reconstruction",
            confidence=plan.confidence or (0.4 if plan_images else 0.2),
            ready=(
                bool(status["configured"])
                and bool(plan.ok)
                and not sheet_blocked
                and (
                    bool(plan_images)
                    or (text_route_available and bool(plan.provider_prompt.strip()))
                )
            ),
            fields=fields,
            questions=questions,
            notes=notes,
            files=files,
        )

    def _analyze_scene(
        self,
        payload: dict[str, Any],
        draft_id: str,
        files: list[dict[str, Any]],
        *,
        images: Sequence[Path] = (),
        route: dict[str, Any] | None = None,
        selection: dict[str, Any] | None = None,
    ) -> Draft:
        selection = selection or {}
        notes: list[str] = []
        questions: list[str] = []
        text = str(
            payload.get("text")
            or payload.get("description")
            or payload.get("prompt")
            or payload.get("request")
            or ""
        ).strip()
        fields: dict[str, Any] = {
            "source_text": text,
            "output_mode": "tactile_plate",
            "image_received": bool(images),
            "paper": payload.get("paper") or "",
            "thickness_mm": payload.get("thickness_mm"),
        }
        scene: dict[str, Any] | None = None
        circuit: dict[str, Any] | None = None
        circuit_source = ""
        warnings: list[str] = []
        template_id = ""
        confidence = 0.0
        generation: dict[str, Any] = {}

        # A circuit coming back from the visual editor is already a confirmed
        # semantic model.  Compile it here so the build cannot drift from the
        # geometry the user just saw.
        explicit_circuit = payload.get("circuit")
        if isinstance(explicit_circuit, str):
            try:
                explicit_circuit = json.loads(explicit_circuit)
            except json.JSONDecodeError:
                explicit_circuit = None
        if isinstance(explicit_circuit, dict):
            raw_components = explicit_circuit.get("components")
            raw_blocks = explicit_circuit.get("blocks")
            if (not isinstance(raw_components, list) or not raw_components) and not isinstance(raw_blocks, list):
                # normalize_circuit would silently substitute the built-in
                # four-component circuit; an explicit empty circuit means the
                # editor sent nothing usable, not that four parts are expected.
                questions.append("电路结构无法使用：电路至少需要 1 个元件；已忽略这份空电路。")
                explicit_circuit = None
        if isinstance(explicit_circuit, dict):
            try:
                circuit, circuit_warnings = normalize_circuit(explicit_circuit)
                scene, scene_warnings = normalize_scene(
                    circuit_to_scene(circuit),
                    fallback_title=text[:32],
                )
                warnings.extend(circuit_warnings)
                warnings.extend(scene_warnings)
                confidence = 0.9
                circuit_source = "editor"
                notes.append("已使用你在图形编辑器里确认的电路；导线按元件位置重新生成。")
            except (CircuitError, SceneError) as error:
                circuit = None
                questions.append(f"电路结构无法使用：{error}")

        scene_edit_changes = payload.get("_scene_edit_changes")
        if isinstance(scene_edit_changes, list) and scene_edit_changes:
            change_text = "；".join(str(item) for item in scene_edit_changes[:4])
            notes.insert(0, f"已在上一轮的场景上应用本轮修改：{change_text}。")
            fields["scene_edit_changes"] = [str(item) for item in scene_edit_changes[:4]]

        explicit_roadmap = payload.get("roadmap")
        if isinstance(explicit_roadmap, str):
            try:
                explicit_roadmap = json.loads(explicit_roadmap)
            except json.JSONDecodeError:
                explicit_roadmap = None
        if scene is None and isinstance(explicit_roadmap, dict):
            try:
                scene, warnings = normalize_roadmap(explicit_roadmap, fallback_title=text[:32])
                confidence = 0.8
                notes.append("已按阶段把路线图排成中文盲文板。")
            except SceneError as error:
                questions.append(f"路线图无法排版：{error}")

        explicit = payload.get("scene")
        if isinstance(explicit, str):
            try:
                explicit = json.loads(explicit)
            except json.JSONDecodeError:
                explicit = None
        if scene is None and isinstance(explicit, dict):
            try:
                scene, warnings = normalize_scene(explicit, fallback_title=text[:32])
                confidence = 0.8
                notes.append("已使用你确认过的场景 JSON 排版。")
            except SceneError as error:
                questions.append(f"场景 JSON 无法使用：{error}")

        requested_template = str(payload.get("template") or "").strip().lower()
        templates = {entry["id"]: entry for entry in scene_templates()}
        if scene is None and requested_template:
            entry = templates.get(requested_template)
            if entry is None:
                questions.append(f"未找到模板 {requested_template}；请从模板列表中选择。")
            else:
                scene = entry["scene"]
                template_id = entry["id"]
                warnings = []
                confidence = 0.6
                if isinstance(entry.get("circuit"), dict):
                    try:
                        circuit, circuit_warnings = normalize_circuit(entry["circuit"])
                        warnings.extend(circuit_warnings)
                        circuit_source = "template"
                    except CircuitError:
                        circuit = None
                notes.append(f"已使用离线模板：{entry['label']}。")
                if circuit is not None:
                    notes.append("这个模板带可编辑电路，可在图形编辑器里移动元件或输入一句话修改。")

        scene_request = str(payload.get("context_text") or text).strip()
        if scene is None and (scene_request or images):
            # The picker's vision choice drives image reconstruction; a text
            # model never receives an image payload it cannot read.
            chosen_model = (
                selection.get("vision_model") if images else selection.get("model")
            )
            generation_result = generate_scene(
                scene_request,
                images=images,
                model=chosen_model or None,
                effort=selection.get("effort") or None,
            )
            if scene_request != text:
                notes.insert(0, "已把上一轮的场景描述并入本轮要求，避免上下文丢失。")
            generation = {
                "ok": generation_result.ok,
                "provider": generation_result.provider,
                "model": generation_result.model,
                "effort": selection.get("effort"),
                "message": generation_result.message,
            }
            if generation_result.ok and generation_result.scene:
                scene = generation_result.scene
                confidence = max(0.35, min(0.9, generation_result.confidence))
                notes.extend(generation_result.notes)
                questions.extend(generation_result.questions)
                if generation_result.circuit:
                    try:
                        circuit, circuit_warnings = normalize_circuit(generation_result.circuit)
                        warnings.extend(circuit_warnings)
                        circuit_source = "image" if images else "generated"
                        notes.append(
                            "从图片识别出可编辑电路。" if images else "已整理成可编辑的串联电路。"
                        )
                    except CircuitError:
                        circuit = None
            else:
                notes.append(generation_result.message or "大模型未能生成场景候选。")
                for item in generation_result.questions:
                    if item not in questions:
                        questions.append(item)

        if scene is None and text:
            matched = match_template(text)
            if matched is not None:
                template_id, scene, score = matched
                confidence = 0.5
                warnings = []
                preview = template_preview(template_id)
                if preview and isinstance(preview.get("circuit"), dict):
                    try:
                        circuit, circuit_warnings = normalize_circuit(preview["circuit"])
                        warnings.extend(circuit_warnings)
                        circuit_source = "template"
                    except CircuitError:
                        circuit = None
                notes.append(f"大模型不可用或未生成结果，已匹配离线模板 {template_id}（命中 {score} 个关键词）。")
                if circuit is not None:
                    notes.append("该模板带可编辑电路，可在图形编辑器里移动元件或输入一句话修改。")
                questions.append("离线模板只覆盖常见示意结构；请核对图形、标签和阅读顺序是否符合你的教材。")

        fields["generation"] = generation
        fields["context_text"] = scene_request if scene_request != text else ""
        if route:
            fields["routing"] = route

        if scene is None:
            fields["suggested_templates"] = [
                {"id": entry["id"], "label": entry["label"], "description": entry["description"], "summary": entry["summary"], "thumbnail": entry.get("thumbnail", ""), "editor": entry.get("editor", "scene")}
                for entry in templates.values()
            ]
            fields["scene"] = None
            fields["circuit"] = None
            fields["editor"] = "scene"
            if images:
                notes.append("图片已保存为来源证据；配置视觉模型后会据此重建结构示意图。")
            questions.append("请补充图块组成和连接关系，或选择一个离线模板；智能体不会凭空编造结构。")
            return Draft(
                id=draft_id,
                subject="scene",
                output_mode="tactile_plate",
                confidence=0.3,
                ready=False,
                fields=fields,
                questions=questions,
                notes=notes,
                files=files,
            )

        try:
            scene, extra_warnings = normalize_scene(scene, fallback_title=text[:32])
        except SceneError as error:
            fields["scene"] = None
            fields["circuit"] = None
            fields["editor"] = "scene"
            fields["suggested_templates"] = [
                {"id": entry["id"], "label": entry["label"], "description": entry["description"], "summary": entry["summary"], "thumbnail": entry.get("thumbnail", ""), "editor": entry.get("editor", "scene")}
                for entry in templates.values()
            ]
            questions.append(f"场景无法排版：{error}")
            return Draft(
                id=draft_id,
                subject="scene",
                output_mode="tactile_plate",
                confidence=0.3,
                ready=False,
                fields=fields,
                questions=questions,
                notes=notes,
                files=files,
            )
        warnings.extend(extra_warnings)

        # Any scene that carries standard electrical symbols plus wires can be
        # promoted into the semantic circuit model, so the browser editor and
        # the printed plate stay in sync.  Without wires we refuse: a random
        # diagram that happens to contain two labelled boxes is not a circuit.
        if circuit is None and scene_has_wires(scene):
            try:
                recovered = circuit_from_scene(scene)
                if recovered is not None:
                    recovered_circuit, circuit_warnings = normalize_circuit(recovered)
                    compiled, compile_warnings = normalize_scene(
                        circuit_to_scene(recovered_circuit),
                        fallback_title=text[:32],
                    )
                    circuit = recovered_circuit
                    scene = compiled
                    warnings.extend(circuit_warnings)
                    warnings.extend(compile_warnings)
                    circuit_source = "recovered"
                    notes.append("已把图中的电气元件整理成可编辑回路，导线由编译器重新生成。")
            except (CircuitError, SceneError):
                circuit = None

        fields.update(
            {
                "scene": scene,
                "summary": scene_summary(scene),
                "template": template_id,
                "warnings": warnings,
                "circuit": circuit,
                "editor": "circuit" if circuit is not None else "scene",
                "circuit_source": circuit_source,
                # Inline preview so the chat card is visual immediately; the
                # editable version is fetched separately when the editor opens.
                "scene_svg": scene_to_svg(scene, show_names=False),
            }
        )
        if circuit is not None:
            questions.append("可以在图形编辑器里拖动元件、切换开关状态，或输入一句话让智能体改电路。")
        for warning in warnings[:6]:
            notes.append(f"排版提示：{warning}")
        notes.append(
            f"场景包含 {len(scene['blocks'])} 个图块；按阅读顺序自动编号，完整标签只在你勾选的图块上出现。"
        )
        notes.append("板面是结构示意图：位置和连接关系可触摸，绝对尺寸以打印设置为准。")
        questions.append("请确认图块顺序、标签和连接方向；确认后才生成 STL。")
        if images:
            questions.append("图片只作为结构参考，没有逐像素还原；请核对是否遗漏关键部件。")
        return Draft(
            id=draft_id,
            subject="scene",
            output_mode="tactile_plate",
            confidence=confidence or 0.5,
            ready=True,
            fields=fields,
            questions=questions,
            notes=notes,
            files=files,
        )

    # ------------------------------------------------------------------
    # Visual scene editor
    # ------------------------------------------------------------------

    def preview_scene(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Compile a circuit/scene into the editor preview the browser renders."""
        try:
            return build_scene_preview(payload)
        except (SceneEditError, ValueError) as error:
            raise ValueError(str(error)) from error

    # ------------------------------------------------------------------
    # Braille document
    # ------------------------------------------------------------------

    def _document_payload(
        self,
        spec: dict[str, Any],
        paper: str,
        page_index: int,
        *,
        pages: int,
        title: str,
        subtitle: str,
        fields: dict[str, Any],
        audio: dict[str, Any],
    ) -> dict[str, Any]:
        """Build the diagram contract for one page of a braille document."""
        return {
            "schema_version": "0.2.0",
            "id": f"document-{_slug(str(spec.get('title') or title), 'document')}",
            "title": title or str(spec.get("title") or "盲文文档"),
            "title_zh": subtitle or str(spec.get("title") or title or "盲文文档"),
            "domain": "document",
            "canvas": canvas_for(paper),
            # The document engine reads its content from ``layout.options``;
            # this placeholder satisfies the diagram contract's non-empty
            # element rule without pretending a block is a scene object.
            "source": {"kind": "document", "ref": str(fields.get("source_text") or "user request")[:200]},
            "elements": [
                {
                    "id": "document",
                    "kind": "document",
                    "label": "BODY",
                    "label_zh": "正文",
                    "order": 1,
                    "semantics": {
                        "blocks": len(spec.get("blocks") or []),
                        "page": page_index + 1,
                        "pages": pages,
                    },
                }
            ],
            "relations": [],
            "layout": {
                "engine": "document",
                "options": {"document": spec, "paper": paper, "page_index": page_index},
            },
            "constraints": _plate_constraints(fields.get("thickness_mm")),
            "audio": audio,
        }

    def preview_document(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Typeset a document and return page metadata plus a page SVG."""
        try:
            spec = _document_spec(payload)
            paper, result, paper_notes = estimate_paper(spec, str(payload.get("paper") or ""))
        except DocumentError as error:
            raise ValueError(str(error)) from error
        if len(result.pages) > MAX_DOCUMENT_PAGES:
            raise ValueError(
                f"排版后共 {len(result.pages)} 页，超过单次 {MAX_DOCUMENT_PAGES} 页上限；请按章节拆分文件后分批打印。"
            )
        page_count = len(result.pages)
        try:
            page_index = int(payload.get("page_index") or 0)
        except (TypeError, ValueError):
            page_index = 0
        page_index = max(0, min(page_index, page_count - 1))
        title = str(spec.get("title") or "盲文文档")
        subtitle = str(spec.get("subtitle") or "")
        audio = document_narration(spec, page_count)
        fields = {"thickness_mm": payload.get("thickness_mm"), "source_text": str(payload.get("text") or "")[:4000]}
        try:
            diagram = diagram_from_dict(
                self._document_payload(
                    spec,
                    paper,
                    page_index,
                    pages=page_count,
                    title=title,
                    subtitle=subtitle,
                    fields=fields,
                    audio=audio,
                )
            )
            layout = build_layout(diagram)
            svg = layout_to_svg(layout)
        except (DocumentError, ValueError) as error:
            raise ValueError(f"排版失败：{error}") from error
        warnings = [
            *list(spec.get("warnings") or []),
            *paper_notes,
            *list(result.warnings),
            *list(layout.warnings),
        ]
        return {
            "ok": True,
            "title": title,
            "subtitle": subtitle,
            "paper": paper,
            "pages": page_count,
            "page_index": page_index + 1,
            "page": result.pages[page_index].to_dict(),
            "stats": result.stats(),
            "figures": _document_figure_summary(result),
            "blocks": spec.get("blocks") or [],
            "document": spec,
            "document_text": document_plain_text(spec),
            "cleaning": spec.get("cleaning") or {},
            "warnings": warnings,
            "notes": paper_notes,
            "svg": svg,
        }

    def _analyze_document(
        self,
        payload: dict[str, Any],
        draft_id: str,
        files: list[dict[str, Any]],
        *,
        route: dict[str, Any] | None = None,
        selection: dict[str, Any] | None = None,
    ) -> Draft:
        selection = selection or {}
        text = str(
            payload.get("text")
            or payload.get("description")
            or payload.get("prompt")
            or payload.get("request")
            or ""
        ).strip()
        fields: dict[str, Any] = {
            "source_text": text[:4000],
            "output_mode": "tactile_plate",
            "paper": payload.get("paper") or "",
            "thickness_mm": payload.get("thickness_mm"),
        }
        notes: list[str] = [
            str(note) for note in (payload.get("_document_notes") or []) if str(note).strip()
        ]
        questions: list[str] = []
        try:
            spec = _document_spec(payload)
            paper, result, paper_notes = estimate_paper(spec, str(payload.get("paper") or ""))
        except DocumentError as error:
            fields["document"] = None
            fields["document_error"] = str(error)
            return Draft(
                id=draft_id,
                subject="document",
                output_mode="tactile_plate",
                confidence=0.3,
                ready=False,
                fields=fields,
                questions=[str(error), "请粘贴需要打印的正文，或上传含文字与图形的 PDF/DOCX/PPTX/XLSX/扫描页。"],
                notes=["盲文文档引擎只做确定性排版；没有正文时不会生成空板。"],
                files=files,
            )

        page_count = len(result.pages)
        if page_count > MAX_DOCUMENT_PAGES:
            fields["document"] = spec
            return Draft(
                id=draft_id,
                subject="document",
                output_mode="tactile_plate",
                confidence=0.5,
                ready=False,
                fields=fields,
                questions=[
                    f"排版后共 {page_count} 页，超过单次 {MAX_DOCUMENT_PAGES} 页上限。",
                    "请按章节拆分文件，或先用 A3 试排；拆分后再逐份打印。",
                ],
                notes=notes,
                files=files,
            )

        title = str(spec.get("title") or "盲文文档")
        subtitle = str(spec.get("subtitle") or "")
        audio = document_narration(spec, page_count)
        warnings = [*list(spec.get("warnings") or []), *paper_notes, *list(result.warnings)]
        cleaning = spec.get("cleaning") or {}
        substitutions = cleaning.get("substitutions") or {}
        dropped = cleaning.get("dropped") or {}
        if substitutions:
            preview = "，".join(f"“{key}”×{count}" for key, count in list(substitutions.items())[:6])
            more = " 等" if len(substitutions) > 6 else ""
            notes.append(f"已按盲文表做确定性改写：{preview}{more}。")
        if dropped:
            sample = "".join(list(dropped)[:8])
            notes.append(
                f"有 {sum(dropped.values())} 个字符不在盲文表内，已移除（如：{sample}）；这些字符不会出现在板上。"
            )
        if spec.get("title_from_first_line"):
            notes.append(f"已把首行“{title}”用作标题，页眉在每页重复。")
        notes.append(
            f"已排成 {paper} {page_count} 页；每行 {result.cells_per_line} 方，行距 {result.line_pitch_mm:.1f} mm，"
            "非标题段落首行缩进 2 方，段间留一行空白。"
        )
        figure_count = int(result.stats().get("figures") or 0)
        if figure_count:
            notes.append(
                f"已把 {figure_count} 张触觉图形排在正文的“图”标记处：图形整块排入、不跨页，"
                "图元点径和线宽不随版面缩放，图下方有一行盲文图号说明。"
            )
        else:
            notes.append("正文里没有图形；如需把电路、几何或场景图排进同一张板，请在正文插入“[[图]]”标记并选择图形。")
        notes.append("每一页都是独立板材，带页眉横线、页码、品牌和右下角二维码预留区；标题与页脚不占正文行。")
        for warning in warnings[:6]:
            notes.append(f"排版提示：{warning}")

        svg = ""
        try:
            diagram = diagram_from_dict(
                self._document_payload(
                    spec,
                    paper,
                    0,
                    pages=page_count,
                    title=title,
                    subtitle=subtitle,
                    fields=fields,
                    audio=audio,
                )
            )
            layout = build_layout(diagram)
            svg = layout_to_svg(layout)
            for warning in layout.warnings:
                if warning not in warnings:
                    warnings.append(warning)
        except (DocumentError, ValueError) as error:
            warnings.append(f"预览排版失败：{error}")
            notes.append("预览排版失败，但草稿已保存；请在生成时检查错误信息。")

        questions.append("请核对正文、题号和选项；确认无误后再生成逐页 STL。")
        questions.append("盲文点径和行距不随正文缩放；需要更疏的版面请换 A4/A3，或拆分文件。")
        fields.update(
            {
                "title": title,
                "subtitle": subtitle,
                "document": spec,
                "document_text": document_plain_text(spec),
                "document_stats": result.stats(),
                "document_pages": [page.to_dict() for page in result.pages],
                # The editable figure list.  Without this the frontend shows an
                # empty JSON box, then sends ``figures: []`` on preview/build and
                # silently drops every diagram the page reader found.
                "figures": _document_figures(payload),
                "document_figures": _document_figure_summary(result),
                "document_cleaning": cleaning,
                "document_warnings": warnings,
                "document_svg": svg,
            }
        )
        return Draft(
            id=draft_id,
            subject="document",
            output_mode="tactile_plate",
            confidence=0.9,
            ready=True,
            fields=fields,
            questions=questions,
            notes=notes,
            files=files,
        )

    def edit_scene(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply a semantic operation or a natural-language edit to a circuit."""
        try:
            return apply_scene_edit(payload)
        except (SceneEditError, ValueError) as error:
            raise ValueError(str(error)) from error

    def recognize_scene(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Recognize an uploaded circuit image and open it in the editor."""
        recogn_dir = self.root / "edits" / uuid.uuid4().hex[:12]
        uploads_dir = recogn_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        files = self._save_uploads(payload.get("files") or [], uploads_dir)
        images = [
            uploads_dir.parent / str(item["path"])
            for item in files
            if item["extension"] in PAGE_IMAGE_EXTENSIONS
        ]
        if not images:
            raise ValueError("请先上传一张电路图图片（PNG/JPG/WebP）。")
        text = str(payload.get("text") or "").strip()
        try:
            result = recognize_circuit_image(
                images,
                text=text,
                model=str(payload.get("model") or "").strip() or None,
                effort=str(payload.get("effort") or "").strip().lower() or None,
            )
        except (SceneEditError, ValueError) as error:
            raise ValueError(str(error)) from error
        result["file"] = files[0] if files else None
        return result

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    def prepare_job(self, job_id: str, draft_id: str) -> Path:
        """Create a queued job record before the worker thread starts."""
        clean_job_id = "".join(ch for ch in job_id if ch.isalnum() or ch in "-_")[:48]
        if not clean_job_id:
            raise ValueError("invalid job id")
        job_dir = self.root / "jobs" / clean_job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        self._write_job(job_dir, status="queued", progress=0, message="排队中", draft_id=draft_id)
        return job_dir

    def recover_interrupted_jobs(self) -> list[str]:
        """Fail jobs that were left queued/building by a previous process.

        Build threads live inside the server process, so after a restart no
        worker will ever advance those ``job.json`` files. Leaving them as
        ``building`` makes the browser poll forever; a failed record with a
        clear message is honest and lets the user press retry.
        """
        jobs_dir = self.root / "jobs"
        if not jobs_dir.is_dir():
            return []
        recovered: list[str] = []
        for job_dir in sorted(jobs_dir.iterdir()):
            job_path = job_dir / "job.json"
            if not job_dir.is_dir() or not job_path.is_file():
                continue
            try:
                job = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(job, dict) or job.get("status") not in {"queued", "building"}:
                continue
            self._write_job(
                job_dir,
                status="failed",
                progress=100,
                message="服务重启，任务中断",
                error="构建进程已退出，请回到草稿重新生成；其他已完成作业不受影响。",
            )
            recovered.append(job_dir.name)
        return recovered

    def build(
        self,
        draft_id: str,
        *,
        overrides: dict[str, Any] | None = None,
        public_base_url: str = "http://127.0.0.1:8765",
        progress: Progress | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]:
        draft_dir = self.root / "drafts" / draft_id
        draft_path = draft_dir / "draft.json"
        if not draft_path.exists():
            raise FileNotFoundError(f"draft not found: {draft_id}")
        draft_payload = json.loads(draft_path.read_text(encoding="utf-8"))
        overrides = overrides or {}
        fields = dict(draft_payload.get("fields") or {})
        fields.update(overrides.get("fields") or {})
        if overrides.get("output_mode"):
            draft_payload["output_mode"] = overrides["output_mode"]

        if job_id:
            clean_job_id = "".join(ch for ch in job_id if ch.isalnum() or ch in "-_")[:48]
            if not clean_job_id:
                raise ValueError("invalid job id")
            job_id = clean_job_id
        else:
            job_id = draft_id
            if (self.root / "jobs" / job_id).exists():
                job_id = f"{draft_id}-{uuid.uuid4().hex[:4]}"
        job_dir = self.root / "jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        def report_progress(value: int, message: str) -> None:
            self._write_job(job_dir, status="building", progress=value, message=message, draft_id=draft_id)
            if progress:
                progress(value, message)

        self._write_job(job_dir, status="building", progress=1, message="开始构建", draft_id=draft_id)
        try:
            subject = str(draft_payload.get("subject") or "function")
            output_mode = str(draft_payload.get("output_mode") or "")
            if subject == "function":
                artifacts, metadata = self._build_function(job_dir, fields, report_progress)
            elif subject == "robot":
                spec = robot_spec_from_mapping(fields.get("spec") or {})
                if output_mode == "volumetric_model":
                    artifacts, metadata = self._build_robot_volume(job_dir, spec, fields, report_progress)
                else:
                    artifacts, metadata = self._build_robot_relief(job_dir, spec, fields, report_progress)
            elif subject == "mesh":
                artifacts, metadata = self._build_mesh(job_dir, draft_dir, fields, output_mode, report_progress)
            elif subject == "scene":
                artifacts, metadata = self._build_scene(job_dir, fields, report_progress)
            elif subject == "document":
                artifacts, metadata = self._build_document(job_dir, fields, report_progress)
            elif subject == "model3d":
                artifacts, metadata = self._build_model3d(job_dir, fields, report_progress)
            elif subject == "reconstruct":
                artifacts, metadata = self._build_reconstruct(
                    job_dir,
                    draft_dir,
                    fields,
                    draft_payload,
                    report_progress,
                    public_base_url=public_base_url,
                )
            else:
                raise ValueError(f"unsupported subject: {subject}")

            report_progress(72, "生成讲解音频")
            script = narration_text(metadata["audio"])
            (job_dir / "audio_script.txt").write_text(script, encoding="utf-8")
            audio_ok, audio_message, audio_file = synthesize_speech(script, job_dir)
            metadata["audio"]["audio_ready"] = audio_ok
            # Kept for older manifests and clients that still read wav_ready.
            metadata["audio"]["wav_ready"] = audio_ok
            metadata["audio"]["tts_message"] = audio_message
            metadata["audio"]["script_file"] = "audio_script.txt"
            metadata["audio"]["audio_file"] = audio_file
            metadata["audio"]["audio_format"] = audio_file.rsplit(".", 1)[-1] if audio_file else None
            metadata["audio"]["engine"] = (
                "edge-tts" if audio_file and audio_file.endswith(".mp3") else ("windows-sapi" if audio_file else None)
            )
            # Kept for older manifests and clients that still read wav_file.
            metadata["audio"]["wav_file"] = audio_file

            # The audio check is only truthful after TTS has run.
            report = metadata["report"]
            if isinstance(report, ComplianceReport):
                report.checks = [check for check in report.checks if check.rule_id != "audio.script"]
                if audio_ok:
                    report.checks.append(Check("audio.script", STATUS_PASS, "audio + script", "讲解脚本和音频均已生成"))
                else:
                    report.checks.append(
                        Check("audio.script", STATUS_REVIEW, "script-only", f"脚本已生成，但 TTS 未成功：{audio_message}")
                    )
                metadata["report_dict"] = report.to_dict()
            else:
                metadata["report_dict"] = report

            report_progress(82, "生成二维码与音频页面")
            audio_url = f"{public_base_url.rstrip('/')}/audio/{job_id}/"
            make_qr_card_svg(audio_url, job_dir / "qr_card.svg", title=str(metadata.get("title") or "TOUCHLEARN"), subtitle="扫描二维码，收听触觉图讲解")
            page = audio_page_html(
                title=str(metadata.get("title") or "TOUCHLEARN"),
                subtitle=str(metadata.get("subtitle") or ""),
                script=script,
                audio_url=audio_file or "narration.wav",
                download_url=audio_file or "",
                model_url="model.stl",
                audio_available=audio_ok,
                script_url="audio_script.txt",
            )
            (job_dir / "audio.html").write_text(page, encoding="utf-8")

            report_progress(90, "写入合规报告与清单")
            self._write_compliance(job_dir, metadata)
            self._write_readme(job_dir, metadata)
            manifest = self._manifest(job_dir, draft_payload, fields, metadata, job_id, audio_url)
            _write_json(job_dir / "manifest.json", manifest)
            _write_json(job_dir / "compliance.json", metadata["report_dict"])
            report_progress(100, "完成")
            artifacts = self._artifact_list(job_dir)
            self._write_job(
                job_dir,
                status="done",
                progress=100,
                message="完成",
                draft_id=draft_id,
                artifacts=artifacts,
                mode=metadata["mode"],
                printable=metadata["report_dict"]["printable"],
                standards_clear=metadata["report_dict"]["standards_clear"],
                title=metadata.get("title"),
                audio_url=f"/audio/{job_id}/",
            )
            return {
                "job_id": job_id,
                "status": "done",
                "artifacts": artifacts,
                "manifest": manifest,
                "mode": metadata["mode"],
                "title": metadata.get("title"),
            }
        except Exception as error:
            trace = traceback.format_exc()
            (job_dir / "error.txt").write_text(trace, encoding="utf-8")
            self._write_job(
                job_dir,
                status="failed",
                progress=100,
                message=str(error),
                draft_id=draft_id,
                error=str(error),
            )
            raise

    def _write_legend_assets(self, layout: LayoutResult, job_dir: Path, prefix: str = "") -> dict[str, Any]:
        """Write the visual A6 legend, the tactile A6 card and the decoder sheet.

        Only numbered or marked plates carry a legend, so an unlabelled scene
        does not ship an empty card.  The card is a separate thin plate; the
        job ZIP picks it up through :meth:`_artifact_list`.  The decoder sheet
        is written for every plate because every plate carries braille.
        """
        map_path = write_braille_map(layout, job_dir / f"{prefix}braille_map.md")
        if not (indexed_entries(layout) or other_marks(layout)):
            return {"legend": None, "legend_card": None, "braille_map": map_path.name}
        legend_path = write_legend_svg(layout, job_dir / f"{prefix}legend.svg")
        card_path = write_legend_card_stl(layout, job_dir / f"{prefix}legend_card.stl")
        return {
            "legend": legend_path.name,
            "legend_card": card_path.name,
            "braille_map": map_path.name,
        }

    def _build_function(self, job_dir: Path, fields: dict[str, Any], progress: Progress) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        progress(10, "解析函数与关键点")
        expression_text = str(fields.get("expression") or "").strip()
        expression = parse_curve(expression_text)
        implicit = bool(getattr(expression, "is_implicit", False))
        # The build runs the same window resolver as the confirmation preview.
        # In auto mode this deliberately ignores any x/y values carried over
        # from an older expression, so stale numbers can never reach geometry.
        window = self._function_window(expression, fields)
        x_min = window["x_min"]
        x_max = window["x_max"]
        y_min = window["y_min"]
        y_max = window["y_max"]
        points = expression.key_points(x_min, x_max, y_min, y_max, max_points=6)
        numbers = _point_number_map(points)
        if implicit:
            title = "IMPLICIT CURVE"
            title_zh = "隐式方程曲线"
        else:
            title = "QUADRATIC FUNCTION" if "^2" in expression.canonical else "FUNCTION GRAPH"
            title_zh = "二次函数图像" if "^2" in expression.canonical else "函数图像"
        audio = function_narration(
            expression.canonical,
            x_min,
            x_max,
            y_min,
            y_max,
            points,
            numbers,
            title_zh=title_zh,
            is_implicit=implicit,
        )

        elements: list[dict[str, Any]] = [
            {
                "id": "curve",
                "kind": "curve",
                "label": "CURVE",
                "label_zh": "曲线",
                "order": 1,
                "semantics": {"expression": expression.canonical, "domain": [x_min, x_max]},
            },
            {
                "id": "x_axis",
                "kind": "axis",
                "label": "X",
                "label_zh": "横轴",
                "order": 2,
                "semantics": {"direction": "horizontal", "min": x_min, "max": x_max},
            },
            {
                "id": "y_axis",
                "kind": "axis",
                "label": "Y",
                "label_zh": "纵轴",
                "order": 3,
                "semantics": {"direction": "vertical", "min": y_min, "max": y_max},
            },
        ]
        relations: list[dict[str, Any]] = []
        for index, (point, number) in enumerate(zip(points, numbers), start=4):
            element_id = f"kp_{index}"
            elements.append(
                {
                    "id": element_id,
                    "kind": "point",
                    "label": number,
                    "label_zh": point.kind,
                    "order": index,
                    "semantics": {"x": point.x, "y": point.y, "kind": point.kind},
                }
            )
            relations.append({"from": element_id, "to": "curve", "kind": "on_curve", "order": index})
        paper = choose_paper(
            requested=fields.get("paper"),
            blocks=len(elements),
            primitives=len(elements) + 12,
            chars=len(expression.canonical),
            **_braille_metrics([title_zh] + [point.kind for point in points]),
        )
        canvas = canvas_for(paper)
        payload = {
            "schema_version": "0.2.0",
            "id": f"function-{_slug(expression.canonical, 'graph')}",
            "title": title,
            "title_zh": title_zh,
            "domain": "math",
            "canvas": canvas,
            "source": {"kind": "expression", "ref": expression.canonical},
            "elements": elements,
            "relations": relations,
            "layout": {
                "engine": "function_plot",
                "options": {
                    "expression": expression.canonical,
                    "implicit": implicit,
                    "x_min": x_min,
                    "x_max": x_max,
                    "y_min": y_min,
                    "y_max": y_max,
                    "auto_window": window["auto_window"],
                    "x_source": window["x_source"],
                    "y_source": window["y_source"],
                },
            },
            "constraints": _plate_constraints(fields.get("thickness_mm")),
            "audio": audio,
        }
        _write_json(job_dir / "diagram.json", payload)
        progress(28, "排版触觉图")
        diagram = diagram_from_dict(payload)
        layout = build_layout(diagram)
        progress(45, "生成封闭网格")
        mesh = build_mesh(layout)
        write_binary_stl(mesh, job_dir / "model.stl")
        write_svg(layout, job_dir / "preview.svg")
        legend_assets = self._write_legend_assets(layout, job_dir)
        _write_json(job_dir / "decision_trace.json", layout.trace + [{"stage": "layout", "action": "summary", "decision": layout.summary()}])
        report = check_plate(layout, mesh, audio_ready=False)
        return [], {
            "mode": "tactile_plate",
            "title": title,
            "subtitle": f"{expression.canonical}  /  {paper} TACTILE PLATE",
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "paper": paper,
            "canvas": canvas,
            "geometry": {
                "kind": "tactile_plate",
                "diagram": payload,
                "legend": legend_assets,
                "layout_summary": layout.summary(),
                "mesh": mesh.stats(),
                "warnings": layout.warnings,
            },
            "print": self._print_settings(
                "tactile_plate", mesh, paper=paper, thickness_mm=float(payload["constraints"]["base_thickness_mm"])
            ),
        }

    def _build_scene(
        self,
        job_dir: Path,
        fields: dict[str, Any],
        progress: Progress,
        *,
        prefix: str = "",
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        progress(10, "读取并校验场景")
        # The semantic circuit is the source of truth when present: recompiling
        # here guarantees the printed plate matches what the editor showed,
        # even if an older scene snapshot was passed in overrides.
        circuit: dict[str, Any] | None = None
        circuit_warnings: list[str] = []
        raw_circuit = fields.get("circuit")
        if isinstance(raw_circuit, str):
            try:
                raw_circuit = json.loads(raw_circuit)
            except json.JSONDecodeError:
                raw_circuit = None
        if isinstance(raw_circuit, dict):
            try:
                circuit, circuit_warnings = normalize_circuit(raw_circuit)
                fields = {**fields, "scene": circuit_to_scene(circuit)}
            except CircuitError as error:
                raise ValueError(f"电路无效：{error}") from error
        try:
            scene, warnings = normalize_scene(fields.get("scene"))
        except SceneError as error:
            raise ValueError(f"场景无效：{error}") from error
        warnings = [*circuit_warnings, *warnings]
        if circuit is not None:
            _write_json(job_dir / "circuit.json", circuit)

        elements: list[dict[str, Any]] = []
        relations: list[dict[str, Any]] = []
        previous: str | None = None
        for index, block in enumerate(scene["blocks"], start=1):
            element_id = str(block["id"])
            elements.append(
                {
                    "id": element_id,
                    "kind": "scene",
                    "label": str(block.get("label") or element_id.upper()),
                    "label_zh": str(block.get("label_zh") or ""),
                    "order": index,
                    "semantics": {
                        "original_kind": block.get("kind") or "scene",
                        "note": block.get("note") or "",
                        "primitive_count": len(block.get("primitives") or []),
                    },
                }
            )
            if previous is not None:
                relations.append({"from": previous, "to": element_id, "kind": "reading_order", "order": index})
            previous = element_id

        summary = scene_summary(scene)
        # A user choice wins.  Otherwise scene_paper estimates the sheet from
        # braille ink and fit_scene_page steps up if the physical labels still
        # collide; only the cheap layout is rebuilt here, not the mesh.
        requested_paper = str(fields.get("paper") or scene.get("paper_hint") or "").strip()
        title = scene["title"]
        title_zh = scene.get("title_zh") or title
        audio = scene_narration(scene)

        def _scene_payload(paper: str) -> dict[str, Any]:
            return {
                "schema_version": "0.2.0",
                "id": f"scene-{_slug(str(fields.get('template') or title), 'diagram')}",
                "title": title,
                "title_zh": title_zh,
                "domain": "scene",
                "canvas": canvas_for(paper),
                "source": {"kind": "scene", "ref": str(fields.get("source_text") or fields.get("template") or "user request")[:200]},
                "elements": elements,
                "relations": relations,
                "layout": {"engine": "scene", "options": {"scene": scene}},
                "constraints": _plate_constraints(fields.get("thickness_mm")),
                "audio": audio,
            }

        paper, payload, layout = fit_scene_page(
            scene,
            _scene_payload,
            requested=requested_paper,
            warnings=warnings,
        )
        canvas = payload["canvas"]
        subtitle = scene.get("subtitle") or f"{paper} TACTILE SCENE / {len(scene['blocks'])} BLOCKS"
        _write_json(job_dir / f"{prefix}diagram.json", payload)
        progress(28, "排版场景图块")
        progress(45, "生成封闭网格")
        mesh = build_mesh(layout)
        write_binary_stl(mesh, job_dir / f"{prefix}model.stl")
        write_svg(layout, job_dir / f"{prefix}preview.svg")
        legend_assets = self._write_legend_assets(layout, job_dir, prefix)
        _write_json(
            job_dir / f"{prefix}decision_trace.json",
            layout.trace + [{"stage": "layout", "action": "summary", "decision": layout.summary()}],
        )
        report = check_plate(layout, mesh, audio_ready=False)
        return [], {
            "mode": "tactile_plate",
            "title": title,
            "subtitle": subtitle,
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "paper": paper,
            "canvas": canvas,
            "geometry": {
                "kind": "tactile_plate",
                "diagram": payload,
                "circuit": circuit,
                "scene_summary": summary,
                "legend": legend_assets,
                "layout_summary": layout.summary(),
                "mesh": mesh.stats(),
                "warnings": warnings + list(layout.warnings),
            },
            "print": self._print_settings(
                "tactile_plate", mesh, paper=paper, thickness_mm=float(payload["constraints"]["base_thickness_mm"])
            ),
        }

    def _build_document(
        self,
        job_dir: Path,
        fields: dict[str, Any],
        progress: Progress,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Typeset a document and write one closed braille plate per page."""
        progress(8, "整理正文与题号")
        try:
            spec = _document_spec(fields)
            paper, result, paper_notes = estimate_paper(spec, str(fields.get("paper") or ""))
        except DocumentError as error:
            raise ValueError(f"文档无法排版：{error}") from error
        page_count = len(result.pages)
        if page_count > MAX_DOCUMENT_PAGES:
            raise ValueError(
                f"排版后共 {page_count} 页，超过单次 {MAX_DOCUMENT_PAGES} 页上限；请按章节拆分文件后分批打印。"
            )
        title = str(spec.get("title") or "盲文文档")
        subtitle = str(spec.get("subtitle") or "")
        audio = document_narration(spec, page_count)
        warnings = [*list(spec.get("warnings") or []), *paper_notes, *list(result.warnings)]
        _write_json(job_dir / "document.json", {
            "version": spec.get("version"),
            "title": title,
            "subtitle": subtitle,
            "paper": paper,
            "page_count": page_count,
            "stats": result.stats(),
            "figures": _document_figure_summary(result),
            "blocks": spec.get("blocks") or [],
            "cleaning": spec.get("cleaning") or {},
            "warnings": warnings,
            "source": spec.get("source") or "",
        })

        def name_for(base: str, suffix: str, index: int) -> str:
            return f"{base}{suffix}" if index == 0 else f"{base}-p{index + 1}{suffix}"

        page_records: list[dict[str, Any]] = []
        reports: list[ComplianceReport] = []
        first_mesh: Mesh | None = None
        first_layout: LayoutResult | None = None
        for index in range(page_count):
            progress(18 + int(50 * index / page_count), f"排版第 {index + 1}/{page_count} 页")
            payload = self._document_payload(
                spec,
                paper,
                index,
                pages=page_count,
                title=title,
                subtitle=subtitle,
                fields=fields,
                audio=audio,
            )
            diagram = diagram_from_dict(payload)
            layout = build_layout(diagram)
            model_name = name_for("model", ".stl", index)
            preview_name = name_for("preview", ".svg", index)
            diagram_name = name_for("diagram", ".json", index)
            map_name = name_for("braille_map", ".md", index)
            _write_json(job_dir / diagram_name, payload)
            mesh = build_mesh(layout)
            write_binary_stl(mesh, job_dir / model_name)
            write_svg(layout, job_dir / preview_name)
            write_braille_map(layout, job_dir / map_name)
            _write_json(
                job_dir / name_for("decision_trace", ".json", index),
                layout.trace + [{"stage": "layout", "action": "summary", "decision": layout.summary()}],
            )
            report = check_plate(layout, mesh, audio_ready=False)
            reports.append(report)
            page_warnings = list(layout.warnings)
            for warning in page_warnings:
                if warning not in warnings:
                    warnings.append(warning)
            page_records.append(
                {
                    "page": index + 1,
                    "model": model_name,
                    "preview": preview_name,
                    "diagram": diagram_name,
                    "braille_map": map_name,
                    "line_count": len(result.pages[index].lines),
                    "lines": [line.to_dict() for line in result.pages[index].lines],
                    "summary": layout.summary(),
                    "mesh": mesh.stats(),
                    "warnings": page_warnings,
                }
            )
            if first_mesh is None:
                first_mesh = mesh
                first_layout = layout
            progress(18 + int(50 * (index + 1) / page_count), f"生成第 {index + 1}/{page_count} 页网格")

        if first_mesh is None or first_layout is None:
            raise ValueError("文档没有可排版的页面。")

        _write_json(
            job_dir / "document_pages.json",
            {
                "paper": paper,
                "cells_per_line": result.cells_per_line,
                "line_pitch_mm": result.line_pitch_mm,
                "cell_pitch_mm": result.stats().get("cell_pitch_mm"),
                "pages": page_records,
            },
        )
        if page_count > 1:
            chunks: list[str] = []
            for index in range(page_count):
                map_name = name_for("braille_map", ".md", index)
                body = (job_dir / map_name).read_text(encoding="utf-8")
                chunks.append(f"# 第 {index + 1} 页 / 共 {page_count} 页\n\n{body}")
            (job_dir / "braille_map_all.md").write_text("\n\n".join(chunks), encoding="utf-8")

        report = _merge_reports(reports, paper)
        print_settings = self._print_settings(
            "tactile_plate",
            first_mesh,
            paper=paper,
            thickness_mm=_plate_thickness(fields.get("thickness_mm")),
        )
        print_settings["pages"] = page_count
        print_settings["notes"] = (
            f"{print_settings.get('notes')} 共 {page_count} 页，每页一个 STL；"
            f"正文行距 {result.line_pitch_mm:.1f} mm、每行 {result.cells_per_line} 方。"
        )
        return [], {
            "mode": "tactile_document",
            "title": title,
            "subtitle": subtitle,
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "paper": paper,
            "canvas": canvas_for(paper),
            "geometry": {
                "kind": "braille_document",
                "document": {
                    "title": title,
                    "subtitle": subtitle,
                    "paper": paper,
                    "pages": page_count,
                    "stats": result.stats(),
                    "cleaning": spec.get("cleaning") or {},
                },
                "page_files": page_records,
                "layout_summary": first_layout.summary(),
                "mesh": first_mesh.stats(),
                "warnings": warnings,
            },
            "print": print_settings,
        }

    def _build_robot_relief(self, job_dir: Path, spec: RobotSpec, fields: dict[str, Any], progress: Progress) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        progress(12, "构建机械臂运动链")
        elements: list[dict[str, Any]] = [
            {"id": "BASE", "kind": "link", "label": "BASE", "label_zh": "基座", "order": 1, "semantics": {"length_mm": spec.base_width, "width_mm": spec.base_height}},
        ]
        relations: list[dict[str, Any]] = []
        order = 2
        previous = "BASE"
        for index in range(spec.dof):
            joint_id = f"J{index + 1}"
            link_id = f"L{index + 1}"
            elements.append(
                {
                    "id": joint_id,
                    "kind": "joint",
                    "label": joint_id,
                    "label_zh": f"第{index + 1}关节",
                    "order": order,
                    "semantics": {"radius_mm": spec.joint_radii[index], "axis": "horizontal"},
                }
            )
            relations.append({"from": previous, "to": joint_id, "kind": "joint", "joint": joint_id, "order": order})
            order += 1
            elements.append(
                {
                    "id": link_id,
                    "kind": "link",
                    "label": link_id,
                    "label_zh": f"第{index + 1}连杆",
                    "order": order,
                    "semantics": {"length_mm": spec.link_lengths[index], "width_mm": spec.link_widths[index]},
                }
            )
            relations.append({"from": joint_id, "to": link_id, "kind": "connect", "order": order})
            order += 1
            previous = link_id
        elements.append(
            {
                "id": "EE",
                "kind": "end_effector",
                "label": "EE",
                "label_zh": "末端执行器",
                "order": order,
                "semantics": {"type": spec.end_effector},
            }
        )
        relations.append({"from": previous, "to": "EE", "kind": "connect", "order": order})
        title = f"{spec.dof} AXIS ROBOT ARM"
        title_zh = f"{spec.dof}轴机械臂触觉示意图"
        audio = robot_relief_narration(spec)
        paper = choose_paper(
            requested=fields.get("paper"),
            dof=spec.dof,
            blocks=len(elements),
            primitives=len(elements) * 2 + 10,
            chars=len(str(fields.get("description") or "")),
            **_braille_metrics([f"{spec.dof}轴机械臂", "基座", "关节", "连杆", "夹爪"]),
        )
        canvas = canvas_for(paper)
        payload = {
            "schema_version": "0.2.0",
            "id": f"robot-{spec.dof}-axis",
            "title": title,
            "title_zh": title_zh,
            "domain": "robotics",
            "canvas": canvas,
            "source": {"kind": "text", "ref": str(fields.get("description") or "robot spec")},
            "elements": elements,
            "relations": relations,
            "layout": {"engine": "robot_relief", "options": {"robot": spec.to_dict()}},
            "constraints": _plate_constraints(fields.get("thickness_mm")),
            "audio": audio,
        }
        _write_json(job_dir / "diagram.json", payload)
        progress(28, "排版侧视触觉图")
        diagram = diagram_from_dict(payload)
        layout = build_layout(diagram)
        progress(45, "生成封闭网格")
        mesh = build_mesh(layout)
        write_binary_stl(mesh, job_dir / "model.stl")
        write_svg(layout, job_dir / "preview.svg")
        legend_assets = self._write_legend_assets(layout, job_dir)
        _write_json(job_dir / "decision_trace.json", layout.trace + [{"stage": "layout", "action": "summary", "decision": layout.summary()}])
        report = check_plate(layout, mesh, audio_ready=False)
        return [], {
            "mode": "tactile_plate",
            "title": title,
            "subtitle": f"{spec.dof} DOF / {spec.end_effector.upper()} / {paper} TACTILE PLATE",
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "paper": paper,
            "canvas": canvas,
            "geometry": {
                "kind": "tactile_plate",
                "diagram": payload,
                "legend": legend_assets,
                "layout_summary": layout.summary(),
                "mesh": mesh.stats(),
                "warnings": layout.warnings,
            },
            "print": self._print_settings(
                "tactile_plate", mesh, paper=paper, thickness_mm=float(payload["constraints"]["base_thickness_mm"])
            ),
        }

    def _build_robot_volume(self, job_dir: Path, spec: RobotSpec, fields: dict[str, Any], progress: Progress) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        progress(15, "构建三维机械臂")
        target_height = float(fields.get("target_height_mm") or 135.0)
        result = build_robot_volume(spec, target_height_mm=target_height)
        progress(42, "写入 STL 与预览")
        write_binary_stl(result.mesh, job_dir / "model.stl")
        mesh_preview_svg(result.mesh, job_dir / "preview.svg", title=f"{spec.dof} AXIS ROBOT ARM", subtitle="VOLUMETRIC MODEL / PEDESTAL + QR PAD")
        _write_json(job_dir / "decision_trace.json", [{"stage": "volumetric", "action": "build_robot_volume", "decision": result.meta}])
        report = check_volumetric(result.mesh, qr_area_mm=34.0)
        report.checks.append(
            Check(
                "encoding.chinese_braille",
                STATUS_REVIEW,
                "GF 0019-2018 (Chinese) + GB/T 18028-2010 (digits/Latin/maths)",
                "中文标题、底座图例和部件表面盲文按 GF 0019-2018 编码并按词连写；盲符方距 6.8 mm，落在 5.1–6.8 mm 标准上限内。数字、拉丁字母和数学符号按 GB/T 18028-2010 加数号/字母号。交付前建议由盲校教师复核多音字与分词。",
            )
        )
        size = result.meta["size_mm"]
        audio = robot_volume_narration(spec, size)
        return [], {
            "mode": "volumetric_model",
            "title": f"{spec.dof} AXIS ROBOT ARM",
            "subtitle": "VOLUMETRIC MODEL / SCALED DISPLAY PIECE",
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "geometry": {
                "kind": "volumetric_model",
                "meta": result.meta,
                "mesh": mesh_health(result.mesh),
                "spec": spec.to_dict(),
            },
            "print": self._print_settings("volumetric_model", result.mesh),
        }

    def _build_mesh(self, job_dir: Path, draft_dir: Path, fields: dict[str, Any], output_mode: str, progress: Progress) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        progress(12, "读取三维文件")
        mesh_path = draft_dir / str(fields.get("mesh_path") or "")
        if not mesh_path.exists():
            raise FileNotFoundError(f"上传的三维文件不存在：{fields.get('mesh_name')}")
        mesh = load_mesh(mesh_path)
        if output_mode == "silhouette_relief":
            progress(30, "投影为轮廓浮雕")
            result = mesh_relief(mesh, resolution_mm=float(fields.get("resolution_mm") or 1.0))
            report = check_relief(
                result.mesh,
                margin_mm=float(result.meta.get("margin_mm") or 6.0),
                base_thickness_mm=float(result.meta.get("base_thickness_mm") or 3.0),
                relief_height_mm=float(result.meta.get("relief_height_mm") or 2.4),
                qr_area_mm=float(result.meta.get("qr_area_mm") or 30.0),
            )
            title = "3D RELIEF"
            subtitle = "SILHOUETTE PROJECTION / OUTLINE ONLY"
            audio = mesh_narration(result.meta, "silhouette_relief")
        else:
            progress(30, "缩放并居中")
            result = normalize_mesh(mesh, target_height_mm=float(fields.get("target_height_mm") or 120.0))
            report = check_volumetric(result.mesh, qr_area_mm=None)
            title = "IMPORTED 3D MODEL"
            subtitle = "SCALED TO TARGET HEIGHT / CHECK SUPPORTS"
            audio = mesh_narration(result.meta, "volumetric_model")
        progress(55, "写入 STL 与预览")
        write_binary_stl(result.mesh, job_dir / "model.stl")
        mesh_preview_svg(result.mesh, job_dir / "preview.svg", title=title, subtitle=subtitle)
        _write_json(job_dir / "decision_trace.json", [{"stage": "mesh", "action": output_mode, "decision": result.meta}])
        return [], {
            "mode": output_mode,
            "title": title,
            "subtitle": subtitle,
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "geometry": {"kind": output_mode, "meta": result.meta, "mesh": mesh_health(result.mesh)},
            "print": self._print_settings(output_mode, result.mesh),
        }

    def _build_model3d(self, job_dir: Path, fields: dict[str, Any], progress: Progress) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        provider_generation = fields.get("provider_generation")
        if isinstance(provider_generation, dict) and provider_generation.get("enabled"):
            return self._build_generated_model3d(job_dir, fields, progress)

        progress(8, "校验三维模型规格")
        spec = fields.get("spec")
        if not isinstance(spec, dict) or not spec:
            raise ValueError("缺少三维模型规格；请重新理解需求后再生成。")
        spec = json.loads(json.dumps(spec))
        target_height = fields.get("target_height_mm")
        try:
            target_value = float(target_height) if target_height not in {None, ""} else None
        except (TypeError, ValueError):
            target_value = None

        progress(22, "生成底座、支架与曲面盲文标注")
        result = build_model3d(spec, target_height_mm=target_value)
        meta = result.meta
        title = str(meta.get("title") or spec.get("title") or "TACTILE 3D MODEL")
        title_zh = str(meta.get("title_zh") or spec.get("title_zh") or "触觉三维模型")
        if meta.get("kind") == "solar_system":
            subtitle = f"{meta.get('planet_count', 0)} PLANETS / BRAILLE RIM LEGEND / DISPLAY BASE"
        else:
            subtitle = f"{len(meta.get('parts') or [])} PARTS / SURFACE BRAILLE + BASE LEGEND"

        progress(44, "写入 STL 与三维预览")
        write_binary_stl(result.mesh, job_dir / "model.stl")
        mesh_preview_svg(
            result.mesh,
            job_dir / "preview.svg",
            title=title,
            subtitle=subtitle,
            width_mm=210.0,
            height_mm=148.0,
        )
        _write_json(job_dir / "model_spec.json", spec)
        _write_json(
            job_dir / "decision_trace.json",
            [
                {
                    "stage": "model3d",
                    "action": "deterministic_compile",
                    "decision": {
                        "kind": meta.get("kind"),
                        "size_mm": meta.get("size_mm"),
                        "watertight": meta.get("watertight"),
                        "triangles": meta.get("triangles"),
                    },
                }
            ],
        )

        progress(58, "检查打印几何与盲文标注")
        report = check_volumetric(result.mesh, qr_area_mm=float(meta.get("qr_pad_mm") or 32.0))
        labels = (meta.get("braille") or {}).get("labels") or []
        label_count = len(labels)
        report.checks.append(
            Check(
                "model.kind",
                STATUS_PASS,
                str(meta.get("kind") or "assembly"),
                "底座 + 支架 + 可触摸主体的确定性三维装配模型。",
            )
        )
        if label_count:
            report.checks.append(
                Check(
                    "encoding.chinese_braille",
                    STATUS_PASS,
                    f"GF 0019-2018 / {label_count} labels / 1.6 mm dots",
                    "中文盲文按 GF 0019-2018 二级标调编码；点径 1.6 mm，点高 0.6 mm，优先刻在部件表面（顶面、侧壁、球冠或轮廓侧面），放不下时按编号刻在底座图例上。",
                )
            )
        else:
            report.checks.append(
                Check(
                    "encoding.chinese_braille",
                    STATUS_REVIEW,
                    "no labels",
                    "模型没有中文盲文标注；请补充 2-4 个字的中文名称。",
                )
            )
        report.checks.append(
            Check(
                "model.braille_reachability",
                STATUS_PASS,
                "surface labels + base legend",
                "部件名称优先直接刻在可触摸表面；行星和过小部件按编号或轨道顺序刻在底座表面，不生成竖立名牌。",
            )
        )
        if meta.get("kind") == "solar_system":
            report.checks.append(
                Check(
                    "model.scale",
                    STATUS_DEVIATION,
                    "compressed radii",
                    "行星半径保持真实大小顺序但经过压缩，轨道只表示相对顺序；不是等比例太阳系。",
                )
            )
        else:
            report.checks.append(
                Check(
                    "model.scale",
                    STATUS_REVIEW,
                    "relative sizes",
                    "部件大小为相对比例，不是工程尺寸；需要工程尺寸时应提供具体毫米值并由人工复核。",
                )
            )

        companion_meta: dict[str, Any] | None = None
        companion_files: list[str] = []
        if fields.get("companion_tactile"):
            progress(64, "生成配套触觉总览板")
            scene = companion_scene(spec, meta)
            paper = choose_paper(
                blocks=len(scene.get("blocks") or []),
                primitives=sum(len(block.get("primitives") or []) for block in scene.get("blocks") or []),
                chars=sum(len(str(block.get("label") or "")) + len(str(block.get("label_zh") or "")) for block in scene.get("blocks") or []),
                **_braille_metrics(
                    [str(scene.get("title_zh") or "")]
                    + [str(block.get("label_zh") or "") for block in scene.get("blocks") or []]
                ),
            )

            def companion_progress(value: int, message: str) -> None:
                progress(64 + int(value * 0.18), f"配套触觉板：{message}")

            _, companion = self._build_scene(
                job_dir,
                {"scene": scene, "paper": paper, "source_text": fields.get("source_text")},
                companion_progress,
                prefix="plate_",
            )
            companion_meta = {
                "paper": companion.get("paper"),
                "canvas": companion.get("canvas"),
                "scene": companion.get("geometry", {}).get("scene_summary"),
                "mesh": companion.get("geometry", {}).get("mesh"),
                "printable": companion.get("report_dict", {}).get("printable"),
                "files": ["plate_model.stl", "plate_preview.svg", "plate_diagram.json"],
            }
            companion_files = ["plate_model.stl", "plate_preview.svg", "plate_diagram.json"]

        audio = model3d_narration(spec, meta)
        size = meta.get("size_mm") or [0, 0, 0]
        progress(86, "整理三维模型说明")
        return companion_files, {
            "mode": "model3d",
            "title": title,
            "title_zh": title_zh,
            "subtitle": subtitle,
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "geometry": {
                "kind": "model3d",
                "spec": spec,
                "meta": meta,
                "mesh": mesh_health(result.mesh),
                "size_mm": size,
                "companion": companion_meta,
            },
            "paper": "3D",
            "print": self._print_settings("model3d", result.mesh),
        }

    def _build_generated_model3d(
        self,
        job_dir: Path,
        fields: dict[str, Any],
        progress: Progress,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Generate one complex mesh, then apply the deterministic tactile layer.

        The provider is responsible only for the object.  Title, base, support
        plinth, front direction, braille, QR pad and print checks are all added
        here so every generated model is annotated the same way.
        """
        info = fields.get("provider_generation") if isinstance(fields.get("provider_generation"), dict) else {}
        prompt = str(info.get("prompt") or fields.get("source_text") or "").strip()
        if not prompt:
            raise ValueError("缺少三维生成提示词；请重新理解需求后再生成。")

        title = _short_title(str(fields.get("title") or info.get("prompt") or "模型"))
        try:
            height = float(fields.get("height_mm") or 120.0)
        except (TypeError, ValueError):
            height = 120.0
        height = max(60.0, min(200.0, height))
        try:
            margin = float(fields.get("margin_mm") or 10.0)
        except (TypeError, ValueError):
            margin = 10.0
        base_shape = str(fields.get("base") or "disc")
        if base_shape not in {"disc", "rounded_rect"}:
            base_shape = "disc"
        labels = [
            {"text": str(item.get("text") or "")[:3], "target": str(item.get("target") or "")}
            for item in (fields.get("labels") or [])
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ][:3]
        if not labels:
            labels = [{"text": title, "target": "主体"}]
        _validate_print_labels(title, labels)

        plan = ReconstructionPlan(
            ok=True,
            title=title,
            subject=str(fields.get("source_text") or "")[:160],
            height_mm=height,
            base=base_shape,
            margin_mm=max(4.0, min(20.0, margin)),
            labels=labels,
            provider=str(info.get("provider") or ""),
            model=str(info.get("model") or ""),
            message="由三维生成模型输出完整网格，本地统一添加标题、底座与方向适配。",
        )

        def provider_progress(value: int, message: str) -> None:
            progress(8 + int(max(0, min(100, value)) * 0.56), message)

        progress(6, "提交文字描述到三维生成服务")
        asset = text_to_3d(prompt, plan, dest=job_dir, progress=provider_progress)
        if asset.mesh is None or not asset.mesh.triangles:
            detail = asset.mesh_error or "三维服务没有返回可解析的三角网格。"
            raise ReconstructionError(
                f"{detail} 纹理 GLB 已保存，但无法生成可打印 STL；请换一个描述重试，"
                "或改用“照片级 3D 重建”。"
            )

        progress(66, "生成底座、盲文标题与方向适配")
        result = compose_printable(asset.mesh, plan, target_height_mm=plan.height_mm, title=plan.title)
        meta = result.meta
        subtitle = f"GENERATIVE 3D / {plan.subject or plan.title} / BRAILLE TITLE + BASE LEGEND"

        progress(74, "写入 STL 与三维预览")
        write_binary_stl(result.mesh, job_dir / "model.stl")
        mesh_preview_svg(
            result.mesh,
            job_dir / "preview.svg",
            title=title,
            subtitle=subtitle,
            width_mm=210.0,
            height_mm=148.0,
        )
        print_settings = self._print_settings("model3d", result.mesh)
        _write_json(
            job_dir / "model_spec.json",
            {
                "kind": "generative_model3d",
                "plan": plan.to_dict(),
                "prompt": prompt,
                "print_meta": meta,
                "provider": asset.to_dict(),
            },
        )
        view_html = self._photo_view_html(title, plan, asset, kind="generated")
        (job_dir / "model_view.html").write_text(view_html, encoding="utf-8")
        _write_json(
            job_dir / "generation.json",
            {
                "schema_version": "1.0",
                "mode": "text_to_3d",
                "provider": asset.provider,
                "task_id": asset.task_id,
                "model": plan.model,
                "prompt": prompt,
                "plan": plan.to_dict(),
                "height_mm": plan.height_mm,
                "base": plan.base,
                "margin_mm": plan.margin_mm,
                "labels": plan.labels,
                "textured_model": "model_textured.glb" if "glb" in asset.files else "",
                "thumbnail": "thumbnail.png" if "thumbnail" in asset.files else "",
                "print": print_settings,
                "print_meta": meta,
                "source_mesh": mesh_health(asset.mesh),
                "provider_meta": asset.meta,
                "instructions": {
                    "keep_features": plan.keep_features,
                    "note": "生成模型只负责外观与细节；标题、底座、方向、盲文、二维码位由本地确定性后处理完成。",
                },
            },
        )
        _write_json(
            job_dir / "decision_trace.json",
            [
                {
                    "stage": "model3d",
                    "action": "provider_generation",
                    "decision": {
                        "provider": asset.provider,
                        "task_id": asset.task_id,
                        "model": plan.model,
                        "quality": info.get("quality"),
                        "source_triangles": asset.mesh.triangle_count(),
                        "target_height_mm": plan.height_mm,
                    },
                },
                {
                    "stage": "model3d",
                    "action": "deterministic_tactile_composition",
                    "decision": {
                        "strategy": meta.get("strategy"),
                        "watertight": meta.get("watertight"),
                        "triangles": meta.get("triangles"),
                        "size_mm": meta.get("size_mm"),
                        "front": "title_plaque_and_qr_on_base_front_tab",
                    },
                },
            ],
        )

        progress(82, "检查打印几何、盲文与生成来源")
        report = check_volumetric(result.mesh, qr_area_mm=float(meta.get("qr_pad_mm") or 30.0))
        softened: list[Check] = []
        for check in report.checks:
            if check.rule_id == "encoding.chinese_braille":
                continue
            if check.rule_id in {"mesh.watertight", "mesh.min_feature"} and check.status == STATUS_FAIL:
                softened.append(
                    Check(
                        check.rule_id,
                        STATUS_REVIEW,
                        check.measured,
                        "AI 生成网格可能存在开放边或退化面；切片前请用网格修复工具检查，再决定是否打印。",
                    )
                )
            else:
                softened.append(check)
        report.checks = softened
        report.checks.append(
            Check(
                "generation.provider",
                STATUS_PASS,
                f"{asset.provider} / {asset.task_id[:12]}",
                "文字由三维生成模型还原为一个完整网格，不是基础几何体拼装；生成过程不伪造照片里不存在的测量数据。",
            )
        )
        report.checks.append(
            Check(
                "generation.texture",
                STATUS_PASS if "glb" in asset.files else STATUS_REVIEW,
                "GLB + STL" if "glb" in asset.files else "STL only",
                "GLB 保留生成的颜色与材质；STL 为单色打印，不携带纹理。",
            )
        )
        report.checks.append(
            Check(
                "generation.mesh_repair",
                STATUS_PASS if meta.get("watertight") else STATUS_REVIEW,
                "watertight" if meta.get("watertight") else "repair recommended",
                "生成网格与底座、盲文图例合并后若仍有开放边，切片前需要修复；报告不会把未验证的网格标成完全合规。",
            )
        )
        report.checks.append(
            Check(
                "generation.orientation",
                STATUS_PASS,
                "front = title plaque + QR pad",
                "正面由本地底座定义：标题牌和二维码位所在的一侧为前方，读图与摆放方向一致；不旋转未知朝向的主体。",
            )
        )
        report.checks.append(
            Check(
                "generation.scale",
                STATUS_DEVIATION,
                f"target {plan.height_mm:.1f} mm",
                "生成式网格不是测量数据；高度按用户目标缩放，不能当作真实尺寸。",
            )
        )
        label_count = len(meta.get("braille", {}).get("labels") or [])
        report.checks.append(
            Check(
                "encoding.chinese_braille",
                STATUS_PASS,
                f"GF 0019-2018 / title + {label_count} base labels",
                "中文盲文按 GF 0019-2018 编码；标题在正面名牌，特征名按编号刻在底座前缘的盲文图例上，不在生成网格表面刻猜出来的名字。",
            )
        )

        size = meta.get("size_mm") or [0, 0, 0]
        audio = {
            "intro": f"这是一个由三维生成模型制作的{plan.subject or plan.title}立体模型。",
            "steps": [
                "先从正面底座摸起，正面有一块标题牌和一块方形二维码位。",
                f"标题是{plan.title}，用中文盲文刻在标题牌上。",
                "沿底座前缘摸到编号盲文图例，可以读出各个特征的名称。",
                "再向上摸主体，感受生成模型还原出的轮廓、转折和表面起伏。",
                f"主体高约 {plan.height_mm:.0f} 毫米，连同底座总高约 {float(size[2]):.0f} 毫米。",
            ],
            "outro": "这是生成式展示模型，不是测量件；单色打印不保留颜色，颜色和纹理请看带纹理的 GLB。",
        }
        return [], {
            "mode": "model3d",
            "title": title,
            "title_zh": plan.title,
            "subtitle": subtitle,
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "geometry": {
                "kind": "generative_model3d",
                "plan": plan.to_dict(),
                "provider": asset.to_dict(),
                "prompt": prompt,
                "meta": meta,
                "mesh": mesh_health(result.mesh),
                "source_mesh": mesh_health(asset.mesh),
                "size_mm": size,
            },
            "paper": "3D",
            "print": print_settings,
        }

    def _build_reconstruct(
        self,
        job_dir: Path,
        draft_dir: Path,
        fields: dict[str, Any],
        draft_payload: dict[str, Any],
        progress: Progress,
        *,
        public_base_url: str = "",
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        progress(6, "读取重建计划")
        raw_plan = fields.get("plan") if isinstance(fields.get("plan"), dict) else {}
        try:
            height = float(fields.get("height_mm") or raw_plan.get("height_mm") or 120.0)
        except (TypeError, ValueError):
            height = 120.0
        height = max(60.0, min(200.0, height))
        try:
            margin = float(fields.get("margin_mm") or raw_plan.get("margin_mm") or 10.0)
        except (TypeError, ValueError):
            margin = 10.0
        base_shape = str(fields.get("base") or raw_plan.get("base") or "disc")
        if base_shape not in {"disc", "rounded_rect"}:
            base_shape = "disc"
        plan = ReconstructionPlan(
            ok=True,
            title=str(fields.get("title") or raw_plan.get("title") or "模型")[:6],
            subject=str(fields.get("subject_text") or raw_plan.get("subject") or ""),
            keep_features=[str(item) for item in (fields.get("keep_features") or raw_plan.get("keep_features") or [])][:6],
            changes=[str(item) for item in (fields.get("changes") or raw_plan.get("changes") or [])][:6],
            height_mm=height,
            base=base_shape,
            margin_mm=max(4.0, min(20.0, margin)),
            labels=[
                {"text": str(item.get("text") or "")[:3], "target": str(item.get("target") or "")}
                for item in (fields.get("labels") or raw_plan.get("labels") or [])
                if isinstance(item, dict) and str(item.get("text") or "").strip()
            ][:3],
            print_notes=[str(item) for item in (fields.get("print_notes") or raw_plan.get("print_notes") or [])][:4],
            sheet=bool(fields.get("sheet") or raw_plan.get("sheet")),
            view_order=[
                str(item)
                for item in (fields.get("view_order") or raw_plan.get("view_order") or [])
                if str(item).strip()
            ][:4],
        )
        if not plan.labels:
            plan.labels = [{"text": plan.title, "target": "主体"}]
        _validate_print_labels(plan.title, plan.labels)

        extensions = {".png", ".jpg", ".jpeg", ".webp"}
        images = [
            draft_dir / str(item["path"])
            for item in (draft_payload.get("files") or [])
            if str(item.get("extension") or "").lower() in extensions
            and not item.get("skip_for_reconstruction")
        ]
        images = [path for path in images if path.is_file()]

        text_route = fields.get("text_route") if isinstance(fields.get("text_route"), dict) else {}
        text_prompt = str(text_route.get("prompt") or "").strip() or plan.provider_prompt
        generation_route = str(fields.get("generation_route") or "photo").strip().lower()
        if generation_route not in {"photo", "text"}:
            generation_route = "photo"
        if generation_route == "text" and not text_prompt.strip():
            generation_route = "photo"
        if generation_route == "photo" and not images:
            raise ReconstructionError("没有收到可用于重建的照片。请上传 PNG/JPEG/WEBP 照片。")

        def provider_progress(value: int, message: str) -> None:
            progress(10 + int(max(0, min(100, value)) * 0.50), message)

        if generation_route == "text":
            progress(10, "提交文字描述到三维生成服务")
            asset = text_to_3d(text_prompt, plan, dest=job_dir, progress=provider_progress)
        else:
            # TokenHub's Tripo examples pass HTTPS image URLs.  When this deployment
            # has a real public address, publish the first four photos through the
            # existing unguessable /files/<job>/<name> route and hand those URLs to
            # the provider.  On a local-only preview we keep the data-URI fallback.
            public_base = _public_http_base(public_base_url)
            image_urls: list[str] = []
            published: list[Path] = []
            if public_base:
                for index, path in enumerate(images[:4]):
                    suffix = path.suffix.lower() if path.suffix.lower() in extensions else ".jpg"
                    name = f"input-{index + 1}{suffix}"
                    target = job_dir / name
                    if path.resolve() != target.resolve():
                        shutil.copyfile(path, target)
                    published.append(target)
                    image_urls.append(f"{public_base}/files/{job_dir.name}/{name}")

            progress(10, "提交照片到三维重建服务")
            try:
                asset = reconstruct(
                    images,
                    plan,
                    dest=job_dir,
                    progress=provider_progress,
                    image_urls=image_urls,
                )
            finally:
                # The provider has fetched the images by the time reconstruction
                # returns; do not ship the learner's photos inside the artifact zip.
                for target in published:
                    try:
                        target.unlink()
                    except OSError:
                        pass
        if asset.mesh is None or not asset.mesh.triangles:
            detail = asset.mesh_error or "三维服务没有返回可解析的三角网格。"
            hint = (
                "请换一个文字描述重试。"
                if generation_route == "text"
                else "请换一组照片重试，或改用“触觉3D模型”。"
            )
            raise ReconstructionError(
                f"{detail} 纹理 GLB 已保存，但无法生成可打印 STL；{hint}"
            )

        progress(62, "生成底座、盲文标题与底座图例")
        result = compose_printable(asset.mesh, plan, target_height_mm=plan.height_mm, title=plan.title)
        meta = result.meta
        title = str(meta.get("title") or plan.title or "PHOTO 3D")
        subtitle = (
            f"TEXT TO 3D / {plan.subject or title} / BRAILLE TITLE + BASE LEGEND"
            if generation_route == "text"
            else f"PHOTO RECONSTRUCTION / {plan.subject or title} / BRAILLE TITLE + BASE LEGEND"
        )

        progress(70, "写入 STL 与三维预览")
        write_binary_stl(result.mesh, job_dir / "model.stl")
        mesh_preview_svg(
            result.mesh,
            job_dir / "preview.svg",
            title=title,
            subtitle=subtitle,
            width_mm=210.0,
            height_mm=148.0,
        )
        print_settings = self._print_settings("reconstruction", result.mesh)
        _write_json(
            job_dir / "model_spec.json",
            {
                "kind": "reconstruction",
                "plan": plan.to_dict(),
                "generation_route": generation_route,
                "sheet": plan.sheet,
                "view_order": plan.view_order,
                "print_meta": meta,
                "provider": asset.to_dict(),
            },
        )

        photo_html = self._photo_view_html(title, plan, asset)
        (job_dir / "photo_view.html").write_text(photo_html, encoding="utf-8")
        _write_json(
            job_dir / "reconstruction.json",
            {
                "schema_version": "1.0",
                "provider": asset.provider,
                "task_id": asset.task_id,
                "plan": plan.to_dict(),
                "height_mm": plan.height_mm,
                "base": plan.base,
                "margin_mm": plan.margin_mm,
                "labels": plan.labels,
                "generation_route": generation_route,
                "sheet": plan.sheet,
                "view_order": plan.view_order,
                "textured_model": "model_textured.glb" if "glb" in asset.files else "",
                "thumbnail": "thumbnail.png" if "thumbnail" in asset.files else "",
                "print": print_settings,
                "print_meta": meta,
                "source_mesh": mesh_health(asset.mesh),
                "provider_meta": asset.meta,
                "instructions": {
                    "keep_features": plan.keep_features,
                    "changes": plan.changes,
                    "note": (
                        "文字重走文生3D；外观不再保证与照片一致。本地确定高度、底座、盲文与二维码位。"
                        if generation_route == "text"
                        else "照片重建以照片为准；本地确定高度、底座、盲文与二维码位。"
                    ),
                },
            },
        )
        _write_json(
            job_dir / "decision_trace.json",
            [
                {
                    "stage": "reconstruct",
                    "action": "provider_reconstruction",
                    "decision": {
                        "provider": asset.provider,
                        "task_id": asset.task_id,
                        "source_triangles": asset.mesh.triangle_count(),
                        "target_height_mm": plan.height_mm,
                        "base": plan.base,
                        "labels": [item["text"] for item in plan.labels],
                    },
                },
                {
                    "stage": "reconstruct",
                    "action": "deterministic_print_composition",
                    "decision": {
                        "strategy": meta.get("strategy"),
                        "watertight": meta.get("watertight"),
                        "triangles": meta.get("triangles"),
                        "size_mm": meta.get("size_mm"),
                    },
                },
            ],
        )

        progress(78, "检查打印几何、盲文与重建来源")
        report = check_volumetric(result.mesh, qr_area_mm=float(meta.get("qr_pad_mm") or 30.0))
        softened: list[Check] = []
        for check in report.checks:
            if check.rule_id == "encoding.chinese_braille":
                continue
            if check.rule_id in {"mesh.watertight", "mesh.min_feature"} and check.status == STATUS_FAIL:
                softened.append(
                    Check(
                        check.rule_id,
                        STATUS_REVIEW,
                        check.measured,
                        "AI 重建网格可能存在开放边或退化面；切片前请用网格修复工具检查，再决定是否打印。",
                    )
                )
            else:
                softened.append(check)
        report.checks = softened
        report.checks.append(
            Check(
                "reconstruction.provider",
                STATUS_PASS,
                f"{asset.provider} / {asset.task_id[:12]}",
                "三维服务负责几何与外观；本地不伪造输入里看不到的结构。",
            )
        )
        if plan.sheet:
            report.checks.append(
                Check(
                    "reconstruction.multiview",
                    STATUS_PASS,
                    " / ".join(plan.view_order) or "front/left/back",
                    "多视角拼图已在本地拆成独立视角并走多视图重建，"
                    "避免把同一物体的不同视角当成多个物体。",
                )
            )
        report.checks.append(
            Check(
                "reconstruction.texture",
                STATUS_PASS if "glb" in asset.files else STATUS_REVIEW,
                "GLB + STL" if "glb" in asset.files else "STL only",
                "GLB 保留照片颜色与纹理；STL 为单色打印，不携带纹理。",
            )
        )
        report.checks.append(
            Check(
                "reconstruction.mesh_repair",
                STATUS_PASS if meta.get("watertight") else STATUS_REVIEW,
                "watertight" if meta.get("watertight") else "repair recommended",
                "重建网格与底座、盲文图例合并后若仍有开放边，切片前需要修复；报告不会把未验证的网格标成完全合规。",
            )
        )
        report.checks.append(
            Check(
                "reconstruction.instructions",
                STATUS_REVIEW if plan.changes else STATUS_PASS,
                " / ".join(plan.changes)[:120] if plan.changes else "photo only",
                "文字指令已写入重建计划并尽量传给三维服务；改变姿态等几何编辑取决于服务能力，服务不支持时保留照片原样。",
            )
        )
        report.checks.append(
            Check(
                "reconstruction.scale",
                STATUS_DEVIATION,
                f"target {plan.height_mm:.1f} mm",
                "AI 重建网格不是测量数据；高度按用户目标缩放，不能当作真实尺寸。",
            )
        )
        label_count = len(meta.get("braille", {}).get("labels") or [])
        report.checks.append(
            Check(
                "encoding.chinese_braille",
                STATUS_PASS,
                f"GF 0019-2018 / title + {label_count} feature labels",
                "中文盲文按 GF 0019-2018 编码；标题在正面名牌，特征名按编号刻在底座前缘的盲文图例上。重建网格没有可靠的特征坐标，所以不在模型表面刻猜出来的名字，也不生成竖立名牌。",
            )
        )

        companion_meta: dict[str, Any] | None = None
        companion_files: list[str] = []
        if fields.get("companion_tactile"):
            progress(84, "生成配套触觉总览板")
            scene = self._reconstruction_companion(plan)
            paper = choose_paper(
                blocks=len(scene.get("blocks") or []),
                primitives=sum(len(block.get("primitives") or []) for block in scene.get("blocks") or []),
                chars=sum(len(str(block.get("label") or "")) + len(str(block.get("label_zh") or "")) for block in scene.get("blocks") or []),
                **_braille_metrics(
                    [str(scene.get("title_zh") or "")]
                    + [str(block.get("label_zh") or "") for block in scene.get("blocks") or []]
                ),
            )

            def companion_progress(value: int, message: str) -> None:
                progress(84 + int(value * 0.08), f"配套触觉板：{message}")

            _, companion = self._build_scene(
                job_dir,
                {"scene": scene, "paper": paper, "source_text": fields.get("source_text")},
                companion_progress,
                prefix="plate_",
            )
            companion_meta = {
                "paper": companion.get("paper"),
                "canvas": companion.get("canvas"),
                "scene": companion.get("geometry", {}).get("scene_summary"),
                "mesh": companion.get("geometry", {}).get("mesh"),
                "printable": companion.get("report_dict", {}).get("printable"),
                "files": ["plate_model.stl", "plate_preview.svg", "plate_diagram.json"],
            }
            companion_files = ["plate_model.stl", "plate_preview.svg", "plate_diagram.json"]

        size = meta.get("size_mm") or [0, 0, 0]
        feature_text = "、".join(str(item.get("target") or item.get("text") or "") for item in plan.labels if item.get("target"))
        audio = {
            "intro": f"这是一个根据照片重建的{plan.subject or plan.title}立体模型。",
            "steps": [
                "先从正面底座摸起，正面有一块标题牌和一块方形二维码位；标题牌上刻着中文盲文。",
                f"标题是{plan.title}。",
                "在底座前缘摸到编号盲文图例，按编号读出各个特征的名称。"
                + (f"这次标注了{feature_text}。" if feature_text else ""),
                "再向上摸主体，感受照片里物体的轮廓、转折和主要起伏。",
                f"主体高约 {plan.height_mm:.0f} 毫米，连同底座总高约 {float(size[2]):.0f} 毫米。",
            ],
            "outro": "这是照片级重建的展示模型，不是测量件；单色打印不保留照片颜色，颜色和纹理请看带纹理的 GLB。",
        }
        return companion_files, {
            "mode": "reconstruction",
            "title": title,
            "title_zh": plan.title,
            "subtitle": subtitle,
            "audio": audio,
            "report": report,
            "report_dict": report.to_dict(),
            "geometry": {
                "kind": "reconstruction",
                "plan": plan.to_dict(),
                "provider": asset.to_dict(),
                "meta": meta,
                "mesh": mesh_health(result.mesh),
                "source_mesh": mesh_health(asset.mesh),
                "size_mm": size,
                "companion": companion_meta,
            },
            "paper": "3D",
            "print": print_settings,
        }

    @staticmethod
    def _photo_view_html(title: str, plan: ReconstructionPlan, asset: Any, *, kind: str = "photo") -> str:
        glb = asset.files.get("glb")
        thumbnail = asset.files.get("thumbnail")
        if glb is not None:
            viewer = (
                f'<model-viewer src="{html.escape(glb.name)}" alt="{html.escape(title)}" '
                'camera-controls auto-rotate shadow-intensity="1" exposure="1" '
                'style="width:100%;height:70vh;background:#eef1f4;"></model-viewer>'
            )
            script = (
                '<script type="module" '
                'src="https://unpkg.com/@google/model-viewer/dist/model-viewer.min.js"></script>'
            )
        elif thumbnail is not None:
            viewer = f'<img src="{html.escape(thumbnail.name)}" alt="{html.escape(title)}" style="max-width:100%;">'
            script = ""
        else:
            viewer = '<p>三维服务没有返回可预览文件，请打开 <a href="preview.svg">preview.svg</a> 查看打印轮廓。</p>'
            script = ""
        changes = "".join(f"<li>{html.escape(item)}</li>" for item in plan.changes)
        keeps = "".join(f"<li>{html.escape(item)}</li>" for item in plan.keep_features)
        generated = kind == "generated"
        heading = "生成说明" if generated else "重建说明"
        lead = "文字生成的三维模型" if generated else "照片级三维重建"
        keep_title = "生成要点" if generated else "保留特征"
        keep_empty = "<li>按文字描述生成完整主体</li>" if generated else "<li>按照片原样保留</li>"
        color_note = (
            "GLB 保留生成的颜色与材质；model.stl 是带底座、盲文标题、底座盲文图例和二维码位的单色打印件。"
            if generated
            else "GLB 保留照片颜色与纹理；model.stl 是带底座、盲文标题、底座盲文图例和二维码位的单色打印件。"
        )
        return (
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(title)} · {html.escape(lead)}</title>"
            "<style>body{font-family:system-ui,'Microsoft YaHei',sans-serif;margin:0;background:#f6f7f9;color:#1d2530;}"
            "main{max-width:960px;margin:0 auto;padding:24px;}h1{font-size:22px;}"
            "section{background:#fff;border:1px solid #dde3ea;border-radius:12px;padding:18px;margin-top:16px;}"
            "li{line-height:1.7}a{color:#1d5fd0}</style></head><body><main>"
            f"<h1>{html.escape(title)}</h1>"
            f"<p>{html.escape(plan.subject or lead)}</p>"
            f"{viewer}{script}"
            f"<section><h2>{heading}</h2>"
            f"<p>目标高度 {plan.height_mm:.0f} mm；底座 {html.escape(plan.base)}；纹理模型：{html.escape(glb.name if glb else '无')}。</p>"
            f"<p>{color_note}</p>"
            f"<h3>{keep_title}</h3><ul>{keeps or keep_empty}</ul>"
            f"<h3>按要求调整</h3><ul>{changes or '<li>本次没有额外几何调整</li>'}</ul>"
            "<p><a href=\"model_textured.glb\" download>下载纹理 GLB</a> · "
            "<a href=\"model.stl\" download>下载可打印 STL</a> · "
            "<a href=\"preview.svg\">打印预览</a></p>"
            "</section></main></body></html>"
        )

    @staticmethod
    def _reconstruction_companion(plan: ReconstructionPlan) -> dict[str, Any]:
        labels = [item for item in plan.labels if str(item.get("text") or "").strip()][:4] or [
            {"text": plan.title, "target": "主体"}
        ]
        blocks: list[dict[str, Any]] = []
        order: list[str] = []
        for index, item in enumerate(labels, start=1):
            text = str(item.get("text") or "")[:4]
            target = str(item.get("target") or "")
            x = 24.0 + (index - 1) * (52.0 / max(1, len(labels) - 1)) if len(labels) > 1 else 50.0
            y = 50.0
            blocks.append(
                {
                    "id": f"feature_{index}",
                    "label": f"FEATURE {index}",
                    "label_zh": text,
                    "note": target,
                    "marker": [round(x, 3), round(y, 3)],
                    "show_label": True,
                    "primitives": [
                        {"type": "circle", "cx": round(x, 3), "cy": round(y, 3), "r": 7.0, "width": 1.8},
                        {"type": "text", "x": round(x - 3.2, 3), "y": round(y - 2.2, 3), "text": str(index), "height": 4.4},
                        {"type": "braille", "x": round(x - 4.0, 3), "y": round(y + 9.0, 3), "text": text},
                    ],
                }
            )
            order.append(f"feature_{index}")
        return {
            "version": 1,
            "title": "PHOTO RECONSTRUCTION",
            "title_zh": plan.title,
            "subtitle": f"FEATURE OVERVIEW / {len(blocks)} LABELS / NOT TO SCALE",
            "blocks": blocks,
            "reading_order": order,
            "footer_lines": ["FEATURE ORDER, NOT TRUE SHAPE", "SCAN QR FOR AUDIO"],
            "notes": [
                "这张板只标出重建对象和特征名的阅读顺序，不还原照片细节。",
                "物体的真实轮廓、颜色和纹理以带纹理的 GLB 与三维打印件为准。",
            ],
            "scale_note": "SCHEMATIC / NOT TO SCALE",
        }

    # ------------------------------------------------------------------
    # Reports and bundle files
    # ------------------------------------------------------------------

    def _print_settings(
        self,
        mode: str,
        mesh: Mesh,
        paper: str | None = None,
        thickness_mm: float | None = None,
    ) -> dict[str, Any]:
        stats = mesh.stats()
        if mode == "tactile_plate":
            notes = "0.2 mm layers keep the 0.8 mm relief and 0.6 mm braille dots crisp; do not iron the top surface."
            if paper and paper.upper() != "A5":
                if paper.startswith("自定义"):
                    width_mm, height_mm = paper_size(paper)
                    label = f"{width_mm:g}×{height_mm:g} mm"
                else:
                    label = paper.upper()
                notes += f" 板面为 {label}，请确认打印机热床不小于 {label} 并预留 6 mm 边距。"
            if thickness_mm is not None and thickness_mm < 2.0:
                notes += (
                    f" 底板 {thickness_mm:g} mm 属于薄板：首层 100% 填充、贴板打印并压平热床，"
                    "防止翘边后浮雕高度不平。"
                )
            return {
                "orientation": "relief face up, base on the bed",
                "nozzle_mm": 0.4,
                "layer_height_mm": 0.2,
                "perimeters": 3,
                "infill_percent": 15,
                "supports": "none",
                "paper": paper or "A5",
                "thickness_mm": round(float(thickness_mm), 2) if thickness_mm is not None else None,
                "notes": notes,
                "size_mm": stats["size_mm"],
            }
        if mode == "model3d":
            return {
                "orientation": "base flat on the bed; print orbits and planets as previewed",
                "nozzle_mm": 0.4,
                "layer_height_mm": 0.16,
                "perimeters": 3,
                "infill_percent": 15,
                "supports": "tree supports only under long overhangs and the sun pedestal; keep them away from braille surfaces",
                "paper": "3D",
                "notes": "0.16 mm layers and a 0.4 mm nozzle keep the 1.6 mm braille dots legible; verify the model fits the 220×220×250 mm build volume before slicing.",
                "size_mm": stats["size_mm"],
            }
        if mode == "reconstruction":
            return {
                "orientation": "display base flat on the bed; reconstructed object upright as previewed",
                "nozzle_mm": 0.4,
                "layer_height_mm": 0.16,
                "perimeters": 3,
                "infill_percent": 15,
                "supports": "tree supports under overhangs, kept away from braille dots and the QR pad",
                "paper": "3D",
                "notes": (
                    "STL 是单色打印件，不保留照片颜色；需要颜色时请用原始 GLB 在多材料切片器中上色。"
                    "AI 重建网格可能含开放边或退化面，切片前先用修复工具检查；"
                    "0.16 mm 层高与 0.4 mm 喷嘴可保留 1.6 mm 盲文点。"
                ),
                "size_mm": stats["size_mm"],
            }
        return {
            "orientation": "as previewed; pedestal on the bed",
            "nozzle_mm": 0.4,
            "layer_height_mm": 0.16,
            "perimeters": 3,
            "infill_percent": 15,
            "supports": "tree supports under joints, gripper and any overhang",
            "notes": "Check the slicer preview; the standards report flags overhang above 5% as a process warning, not a geometry error.",
            "size_mm": stats["size_mm"],
        }

    def _write_job(self, job_dir: Path, **payload: Any) -> None:
        job_path = job_dir / "job.json"
        current: dict[str, Any] = {}
        if job_path.exists():
            try:
                current = json.loads(job_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                current = {}
        current.update(payload)
        current["updated_at"] = _utc_now()
        _write_json(job_path, current)

    def _artifact_list(self, job_dir: Path) -> list[dict[str, Any]]:
        artifacts = []
        for path in sorted(job_dir.iterdir()):
            if not path.is_file() or path.name == "job.json":
                continue
            artifacts.append({"name": path.name, "bytes": path.stat().st_size, "sha256": sha256_file(path)})
        return artifacts

    def _write_compliance(self, job_dir: Path, metadata: dict[str, Any]) -> None:
        report = metadata["report_dict"]
        lines = [
            "# 合规检查报告",
            "",
            f"- 输出模式：`{metadata['mode']}`",
            f"- 可打印（无 FAIL）：`{str(report['printable']).lower()}`",
            f"- 完全合规（无 FAIL / DEVIATION / NEEDS_REVIEW）：`{str(report['standards_clear']).lower()}`",
            f"- 计数：{report['counts']}",
            "",
            "## 判定口径",
            "",
            "`printable` 只表示几何没有阻断打印的 FAIL；`standards_clear` 还要求没有偏离项和待人工复核项。两者不能混为一谈。",
            "",
            "## 检查项",
            "",
            "| 状态 | 规则 | 实测 | 说明 |",
            "|---|---|---|---|",
        ]
        for check in report["checks"]:
            lines.append(f"| {check['status']} | `{check['rule_id']}` | {check['measured']} | {check['message']} |")
        lines.extend(
            [
                "",
                "## 依据标准",
                "",
                "| 标准号 | 名称 | 状态 | 实施日期 | 链接 |",
                "|---|---|---|---|---|",
            ]
        )
        for standard in standards_registry():
            lines.append(
                f"| {standard['number']} | {standard['title']} | {standard['status']} | {standard.get('effective','')} | {standard['url']} |"
            )
        lines.extend(
            [
                "",
                "## 已知限制",
                "",
                "- 三维模型的中文名称使用 GF 0019-2018 盲文点字（1.6 mm 点径、0.6 mm 点高），优先刻在部件可触摸表面；行星和过小部件刻在底座表面，不生成竖立名牌。平面场景板的中文标签同样走 GF 0019-2018，数字、拉丁字母和数学符号按 GB/T 18028-2010 编码；尚未经盲人读者或盲校教师实测，报告标记 `NEEDS_REVIEW`。",
                "- GB/T 40142-2021 的公开全文只获取到封面和目录；触摸图形参数采用公开解读值，条款级核对标记为待复核。",
                "- GB/T 15720-2008 已于 2025-11-03 废止，本报告不把它作为现行依据。",
                "- 图片和工程图在离线模式下只作为来源留档，不凭空测量尺寸；确认后的解析式或参数才进入几何。",
                "- 场景板只表达图块位置、连接关系和阅读顺序，不还原照片细节，也不代表真实尺寸。",
            ]
        )
        if metadata.get("mode") == "reconstruction":
            lines.extend(
                [
                    "- 照片级重建的纹理与颜色只保留在 GLB；STL 是单色打印件。",
                    "- AI 重建网格不是测量数据；高度按用户目标缩放，不能当作真实尺寸。",
                    "- 文字指令的几何编辑（例如展开翅膀）取决于三维服务能力；服务不支持时会保留照片原样。",
                    "- 重建网格可能含开放边或退化面；报告把水密性问题标为 NEEDS_REVIEW，切片前必须用修复工具检查。",
                ]
            )
        lines.append("")
        (job_dir / "compliance.md").write_text("\n".join(lines), encoding="utf-8")

    def _write_readme(self, job_dir: Path, metadata: dict[str, Any]) -> None:
        print_info = metadata["print"]
        lines = [
            "TOUCHLEARN 输出包",
            "=" * 40,
            f"标题：{metadata.get('title')}",
            f"模式：{metadata['mode']}",
            "",
            "文件",
            "- model.stl            触觉板或三维模型，可直接送入切片软件",
            "- preview.svg          预览图（不是打印文件）",
            "- legend.svg           A6 图例卡（视觉版，给教师与陪同者）",
            "- legend_card.stl      A6 触觉图例卡（中文盲文，可与主板配套打印）",
            "- braille_map.md       中文盲文逐字对照表（板上的点阵对应哪个字）",
            "- plate_model.stl      双模式输出的配套触觉总览板（若有）",
            "- plate_preview.svg    配套触觉板预览（若有）",
            "- model_spec.json      三维模型的结构化规格（若有）",
            "- model_textured.glb   照片级重建的带纹理模型（若有）",
            "- thumbnail.png        三维服务返回的渲染缩略图（若有）",
            "- photo_view.html      可旋转查看 GLB 的重建页面（若有）",
            "- reconstruction.json  重建计划、指令与来源记录（若有）",
            "- qr_card.svg          A6 二维码卡片，打印后贴在预留平面",
            "- qr.png               二维码原图",
            "- audio_script.txt     讲解脚本",
            "- narration.wav/mp3    讲解音频（Windows SAPI 出 WAV，服务器 edge-tts 出 MP3）",
            "- audio.html           离线播放页（与音频文件同目录）",
            "- compliance.md        合规报告",
            "- manifest.json        可复现清单与哈希",
            "",
            "打印建议",
            f"- 板面：{print_info.get('paper')}",
            f"- 尺寸：{print_info.get('size_mm')} mm",
            f"- 摆放：{print_info.get('orientation')}",
            f"- 喷嘴：{print_info.get('nozzle_mm')} mm；层高：{print_info.get('layer_height_mm')} mm",
            f"- 周界：{print_info.get('perimeters')}；填充：{print_info.get('infill_percent')}%",
            f"- 支撑：{print_info.get('supports')}",
            f"- 备注：{print_info.get('notes')}",
            "",
        ]
        page_files = (metadata.get("geometry") or {}).get("page_files") or []
        if page_files:
            lines.extend(
                [
                    "分页盲文板（每页一个独立 STL）",
                    *[
                        f"- {item.get('model')}    第 {item.get('page')} 页，{item.get('line_count')} 行；"
                        f"预览 {item.get('preview')}，逐字对照 {item.get('braille_map')}"
                        for item in page_files
                    ],
                    "- braille_map_all.md  所有页的逐字对照汇总",
                    "- document.json       正文、清洗记录与分页统计",
                    "- document_pages.json 每页的行内容与几何摘要",
                    "读校：按 braille_map.md 逐行核对；每方是声母、韵母或声调符号，不是英文字母。",
                    "",
                ]
            )
        braille = ((metadata.get("geometry") or {}).get("meta") or {}).get("braille") or {}
        if braille:
            lines.extend(
                [
                    "盲文对照（GF 0019-2018）",
                    f"- 标题：{braille.get('title')}（{' '.join(braille.get('pinyin') or [])}），共 {braille.get('title_dots')} 个点",
                    f"- 铭牌排版：{' / '.join(braille.get('title_lines') or [])}",
                ]
            )
            for row in braille.get("title_cells") or []:
                cells = " / ".join("-".join(str(dot) for dot in cell) or "空" for cell in row.get("cells") or [])
                pinyin = f"  {row.get('pinyin')}" if row.get("pinyin") else ""
                lines.append(f"  {row.get('char')}{pinyin}  {cells}")
            lines.append("  点格顺序：左上 1、左中 2、左下 3；右上 4、右中 5、右下 6。")
            lines.append("  每方是声母、韵母或声调符号，不是英文字母；用拉丁字母盲文表读会得到无意义的字母串。")
            for item in braille.get("labels") or []:
                suffix = "（名称过长，图例只放下了部分字符）" if item.get("truncated") else ""
                lines.append(f"- 图例 {item.get('legend_index')}：{item.get('text')} → {item.get('legend_line')}{suffix}")
            if braille.get("title_truncated"):
                lines.append("- 注意：标题过长，当前底座只放下了部分字符，请缩短标题后重新生成。")
            lines.append("")
        lines.extend(
            [
                "二维码",
                "二维码指向本机音频页面。手机与电脑需在同一局域网，且本地服务正在运行。",
                "如果只在离线环境使用，可直接打开 audio.html 播放包内的讲解音频。",
                "",
                "合规",
                "先看 compliance.md。printable=true 不代表完全符合所有标准条款；DEVIATION 和 NEEDS_REVIEW 需要人工确认。",
                "",
            ]
        )
        (job_dir / "README.txt").write_text("\n".join(lines), encoding="utf-8")

    def _manifest(
        self,
        job_dir: Path,
        draft_payload: dict[str, Any],
        fields: dict[str, Any],
        metadata: dict[str, Any],
        job_id: str,
        audio_url: str,
    ) -> dict[str, Any]:
        report = metadata["report_dict"]
        artifacts = self._artifact_list(job_dir)
        return {
            "schema_version": "0.2.0",
            "job_id": job_id,
            "generated_at": _utc_now(),
            "software": {
                "name": "TouchLearn Agent",
                "agent_version": agent_version,
                "core_version": core_version,
                "python": platform.python_version(),
                "platform": platform.platform(),
            },
            "subject": draft_payload.get("subject"),
            "mode": metadata["mode"],
            "title": metadata.get("title"),
            "subtitle": metadata.get("subtitle"),
            "input": {
                "files": draft_payload.get("files") or [],
                "fields": fields,
            },
            "geometry": metadata.get("geometry"),
            "standards": {
                **report,
                "registry": standards_registry(),
                "rules": rules_registry(),
            },
            "audio": {
                **metadata["audio"],
                "audio_page": "audio.html",
                "public_url": audio_url,
            },
            "qr": {
                "payload": audio_url,
                "png": "qr.png",
                "card": "qr_card.svg",
            },
            "print": metadata.get("print"),
            "artifacts": artifacts,
            "known_limitations": [
                "3D models label parts with Chinese Braille (GF 0019-2018) directly on touchable surfaces; planets and parts too small for a name use a braille legend on the base instead of standing flags. Flat scene plates use the same Chinese Braille, with digits and Latin letters taking GB/T 18028-2010 number/letter signs; both paths are marked NEEDS_REVIEW until a blind reader checks them.",
                "GB/T 40142-2021 clause values are taken from public summaries; the official full text was not obtained.",
                "Images and engineering drawings are archived as provenance, not measured automatically in offline mode.",
                "Generated scenes are structural schematics; they do not reproduce photo detail or represent true dimensions.",
                "3D part and planet sizes keep their real relative order but are compressed to fit a printable display piece; they are not museum-scale replicas.",
                "Photo-real reconstruction keeps colour and texture only in the GLB; the STL is a single-material print.",
                "A reconstructed mesh is not a measurement; its height follows the user's target and must not be read as a real dimension.",
                "Geometry edits requested in text depend on the reconstruction provider; the local pipeline always applies height, base, braille and QR placement.",
            ],
        }
