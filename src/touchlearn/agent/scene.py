"""Generic tactile-scene compiler.

The robot and function paths are deliberately narrow.  This module handles the
long tail: a circuit, a geometry proof, a flowchart, a route map, a bar chart,
a cell diagram, or any other two-dimensional schematic that can be reduced to
lines, outlines, arrows, text and braille.

A scene spec uses normalized coordinates (0-100) inside one content box, so a
language model never has to guess millimetres.  The compiler maps the spec onto
an A5/A4/A3 plate, keeps a 6 mm margin, reserves the QR corner, and reuses the
same deterministic mesh and compliance pipeline as the specialized engines.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from .. import font, tactile_braille
from ..layout import (
    Feature,
    LayoutResult,
    Point,
    Primitive,
    _Builder,
    arc_points,
    base_plate_polygon,
    rect_polygon,
    text_width,
)
from ..model import Diagram
from ..paper import PAPER_ORDER, choose_paper, paper_size, parse_paper
from .circuit import (
    CircuitError,
    circuit_from_scene,
    circuit_to_scene,
    default_circuit,
    normalize_circuit,
)
from .llm import chat_json, scene_effort, scene_model
from .parametric import _axis_arrow, _fit_text, _footer, _place_label, _qr_zone

SCENE_VERSION = 1
# A5 content box kept for callers that import it; build_scene_layout now
# derives the box from the actual canvas so A4/A3 plates get the extra room.
CONTENT_BOX = (8.0, 24.0, 132.0, 142.0)
MAX_BLOCKS = 12
MAX_PRIMITIVES = 48
ALLOWED = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ()+-./:=?^_")
TYPE_ALIASES = {
    "line": "polyline",
    "path": "polyline",
    "polyline": "polyline",
    "polygon": "polygon",
    "triangle": "polygon",
    "rect": "rect",
    "rectangle": "rect",
    "box": "rect",
    "circle": "circle",
    "ellipse": "ellipse",
    "arrow": "arrow",
    "arc": "arc",
    "point": "point",
    "dot": "point",
    "text": "text",
    "label": "text",
    "braille": "braille",
}


class SceneError(ValueError):
    """Raised when a scene spec cannot be compiled without guessing."""


@dataclass
class SceneGeneration:
    ok: bool
    scene: dict[str, Any] = field(default_factory=dict)
    circuit: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    provider: str = ""
    model: str = ""
    message: str = ""
    notes: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "confidence": round(self.confidence, 3),
            "provider": self.provider,
            "model": self.model,
            "message": self.message,
            "notes": self.notes,
            "questions": self.questions,
            "block_count": len(self.scene.get("blocks") or []),
            "editor": "circuit" if self.circuit else "scene",
        }


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def _number(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if not math.isfinite(float(value)):
        return default
    return float(value)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _point(value: Any, default: Point | None = None) -> Point | None:
    if isinstance(value, dict):
        x, y = value.get("x"), value.get("y")
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        x, y = value[0], value[1]
    else:
        return default
    nx, ny = _number(x), _number(y)
    if nx is None or ny is None:
        return default
    return (_clamp(nx, 0.0, 100.0), _clamp(ny, 0.0, 100.0))


def _points(value: Any, minimum: int = 2, maximum: int = 72) -> list[Point]:
    if not isinstance(value, (list, tuple)):
        return []
    result: list[Point] = []
    for item in value[:maximum]:
        point = _point(item)
        if point is not None:
            result.append(point)
    return result if len(result) >= minimum else []


def _ascii(text: Any, limit: int = 32) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = []
    for character in text.upper():
        if character in ALLOWED:
            cleaned.append(character)
        elif character in {"×", "✕", "·"}:
            cleaned.append("X")
        elif character in {"−", "–", "—"}:
            cleaned.append("-")
        else:
            cleaned.append(" ")
    value = " ".join("".join(cleaned).split())
    return value[:limit].strip()


def _chinese(text: Any, limit: int = 60) -> str:
    if not isinstance(text, str):
        return ""
    value = " ".join(text.split())
    return value[:limit]


def _slug(text: Any, fallback: str) -> str:
    cleaned = []
    for character in str(text or "").lower():
        if character.isalnum() and character.isascii():
            cleaned.append(character)
        elif character in {"-", "_"}:
            cleaned.append("_")
    value = "".join(cleaned).strip("_")
    return (value or fallback)[:24]


_PLACEHOLDER_RE = re.compile(
    r"PLACEHOLDER|STRUCTURE\s+ONLY|GRID\s+LAYOUT|TEMPLATE\s+ONLY|LOREM\s+IPSUM",
    re.IGNORECASE,
)


def placeholder_marker(data: Any) -> str:
    """Return the placeholder phrase a vision model used, if any.

    A weak or overloaded vision model sometimes answers an unreadable image with
    a generic grid whose labels say ``STRUCTURE ONLY`` or ``TEXT PLACEHOLDER``.
    That is a refusal dressed up as an answer: the deterministic compiler will
    happily turn it into a printable but meaningless plate.  Callers use this
    check to stop before the plate is built.
    """
    if not isinstance(data, dict):
        return ""
    parts = [str(data.get("title") or ""), str(data.get("subtitle") or "")]
    for block in data.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        parts.append(str(block.get("label") or ""))
        for primitive in block.get("primitives") or []:
            if isinstance(primitive, dict):
                parts.append(str(primitive.get("text") or ""))
    match = _PLACEHOLDER_RE.search(" ".join(parts))
    return match.group(0) if match else ""


def _width(value: Any, default: float = 2.0) -> float:
    number = _number(value, default)
    return round(_clamp(number if number is not None else default, 1.0, 3.2), 3)


def _height(value: Any, default: float = 4.5) -> float:
    number = _number(value, default)
    return round(_clamp(number if number is not None else default, 3.2, 6.2), 3)


def _ellipse_points(cx: float, cy: float, rx: float, ry: float, count: int = 36) -> list[Point]:
    return [
        (
            cx + rx * math.cos(2.0 * math.pi * index / count),
            cy + ry * math.sin(2.0 * math.pi * index / count),
        )
        for index in range(count)
    ]


def _normalize_primitive(raw: Any, warnings: list[str]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    kind = TYPE_ALIASES.get(str(raw.get("type") or raw.get("kind") or "").strip().lower())
    if kind is None:
        warnings.append(f"忽略了未知图元类型：{raw.get('type') or raw.get('kind') or '空'}")
        return None

    if kind in {"polyline", "polygon", "arrow"}:
        points = _points(raw.get("points"), minimum=3 if kind == "polygon" else 2)
        if not points:
            return None
        if kind == "arrow":
            return {"type": "arrow", "points": points[:4], "width": _width(raw.get("width"), 2.0), "head": _width(raw.get("head"), 4.0)}
        return {"type": kind, "points": points, "width": _width(raw.get("width", raw.get("stroke")), 2.0)}

    if kind == "rect":
        x = _number(raw.get("x"))
        y = _number(raw.get("y"))
        width = _number(raw.get("w", raw.get("width")))
        height = _number(raw.get("h", raw.get("height")))
        if None in {x, y, width, height}:
            return None
        x, y = _clamp(float(x), 0.0, 100.0), _clamp(float(y), 0.0, 100.0)
        width = _clamp(float(width), 0.5, 100.0 - x)
        height = _clamp(float(height), 0.5, 100.0 - y)
        return {"type": "rect", "x": x, "y": y, "w": width, "h": height, "width": _width(raw.get("width", raw.get("stroke")), 2.0)}

    if kind == "circle":
        cx, cy = _point(raw.get("center") if raw.get("center") is not None else [raw.get("cx"), raw.get("cy")], (50.0, 50.0))
        radius = _number(raw.get("r", raw.get("radius")), 4.0) or 4.0
        return {"type": "circle", "cx": cx, "cy": cy, "r": _clamp(radius, 0.8, 48.0), "width": _width(raw.get("width"), 2.0)}

    if kind == "ellipse":
        cx, cy = _point([raw.get("cx"), raw.get("cy")], (50.0, 50.0))
        rx = _clamp(_number(raw.get("rx", raw.get("r")), 8.0) or 8.0, 0.8, 48.0)
        ry = _clamp(_number(raw.get("ry"), 5.0) or 5.0, 0.8, 48.0)
        return {"type": "polygon", "points": _ellipse_points(cx, cy, rx, ry), "width": _width(raw.get("width"), 2.0)}

    if kind == "arc":
        cx, cy = _point([raw.get("cx"), raw.get("cy")], (50.0, 50.0))
        radius = _clamp(_number(raw.get("r", raw.get("radius")), 10.0) or 10.0, 0.8, 48.0)
        start = _clamp(_number(raw.get("start_deg"), 0.0) or 0.0, -360.0, 360.0)
        end = _clamp(_number(raw.get("end_deg"), 90.0) or 90.0, -360.0, 360.0)
        return {"type": "arc", "cx": cx, "cy": cy, "r": radius, "start_deg": start, "end_deg": end, "width": _width(raw.get("width"), 2.0)}

    if kind == "point":
        cx, cy = _point([raw.get("cx"), raw.get("cy")], (50.0, 50.0))
        radius = _clamp(_number(raw.get("r"), 1.6) or 1.6, 1.0, 4.0)
        return {"type": "point", "cx": cx, "cy": cy, "r": radius}

    if kind == "text":
        position = _point([raw.get("x"), raw.get("y")])
        text = _ascii(raw.get("text", raw.get("label")), 22)
        if position is None or not text:
            if raw.get("text") or raw.get("label"):
                warnings.append("文字标注含不支持的字符，已省略；中文请放在 label_zh 或 note 中。")
            return None
        return {"type": "text", "x": position[0], "y": position[1], "text": text, "height": _height(raw.get("height"), 4.5)}

    if kind == "braille":
        position = _point([raw.get("x"), raw.get("y")])
        if position is None:
            return None
        raw_text = raw.get("text")
        if isinstance(raw_text, str) and tactile_braille.contains_chinese(raw_text):
            text = _chinese(raw_text, 40)
            if not text:
                return None
            if not tactile_braille.safe_text(text):
                warnings.append(f"盲文标签含拼音表未收录的汉字，已省略：{text[:12]}")
                return None
            return {"type": "braille", "x": position[0], "y": position[1], "text": text}
        text = _ascii(raw_text, 22)
        if not text:
            return None
        if any(character.isalpha() for character in text):
            # Latin cells cannot be read by touch, and braille is reserved
            # for Chinese prose.  Drop the label rather than raise an
            # unreadable word.
            warnings.append("盲文图元只能承载中文，拉丁字母已省略。")
            return None
        # Digits and arithmetic signs are mathematics.  They stay in the
        # standard raised glyphs a textbook uses, so a coordinate or a side
        # length is never turned into a braille dot pattern.
        return {"type": "text", "x": position[0], "y": position[1], "text": text, "height": 4.5}

    return None


def normalize_scene(raw: Any, *, fallback_title: str = "") -> tuple[dict[str, Any], list[str]]:
    if not isinstance(raw, dict):
        raise SceneError("场景必须是 JSON 对象。")
    warnings: list[str] = []
    title = _ascii(raw.get("title"), 32) or _ascii(fallback_title, 32) or "TACTILE DIAGRAM"
    title_zh = _chinese(raw.get("title_zh"), 40) or _chinese(fallback_title, 40) or title
    subtitle = _plate_text(raw.get("subtitle"), 32)
    if not any("\u4e00" <= character <= "\u9fff" or character.isdigit() for character in subtitle):
        # A Latin-only subtitle leaves at most stray punctuation such as "/".
        subtitle = "示意图"
    blocks_raw = raw.get("blocks")
    if not isinstance(blocks_raw, list) or not blocks_raw:
        raise SceneError("场景至少需要一个 blocks 图块。")

    blocks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(blocks_raw[:MAX_BLOCKS]):
        if not isinstance(item, dict):
            continue
        block_id = _slug(item.get("id"), f"b{index + 1}")
        while block_id in seen_ids:
            block_id = f"{block_id}_{index + 1}"
        seen_ids.add(block_id)
        primitives: list[dict[str, Any]] = []
        for primitive_raw in (item.get("primitives") or [])[:MAX_PRIMITIVES]:
            primitive = _normalize_primitive(primitive_raw, warnings)
            if primitive is not None:
                primitives.append(primitive)
        if not primitives:
            warnings.append(f"图块 {block_id} 没有可绘制的图元，已跳过。")
            continue
        label = _ascii(item.get("label"), 18)
        label_zh = _chinese(item.get("label_zh"), 24)
        note = _chinese(item.get("note"), 180)
        marker = _point(item.get("marker")) if item.get("marker") is not None else None
        blocks.append(
            {
                "id": block_id,
                "label": label,
                "label_zh": label_zh or label or block_id.upper(),
                "note": note,
                "primitives": primitives,
                "marker": list(marker) if marker else None,
                "show_label": bool(item.get("show_label", True)),
                "kind": _slug(item.get("kind"), "scene"),
            }
        )
    if not blocks:
        raise SceneError("没有可绘制的图块；请检查坐标系与图元类型。")

    ids = {block["id"] for block in blocks}
    order_raw = raw.get("reading_order")
    order: list[str] = []
    if isinstance(order_raw, list):
        for item in order_raw:
            block_id = _slug(item, "")
            if block_id in ids and block_id not in order:
                order.append(block_id)
    for block in blocks:
        if block["id"] not in order:
            order.append(block["id"])
    by_id = {block["id"]: block for block in blocks}
    blocks = [by_id[block_id] for block_id in order]

    footer_lines: list[str] = []
    raw_footer = raw.get("footer_lines")
    if isinstance(raw_footer, list):
        for item in raw_footer:
            value = _plate_text(item, 28)
            if value:
                footer_lines.append(value)
    if not footer_lines:
        footer_lines = ["示意图 不按比例", "扫码听讲解"]
    footer_lines = footer_lines[:2]

    notes: list[str] = []
    if isinstance(raw.get("notes"), list):
        for item in raw.get("notes")[:6]:
            value = _chinese(item, 180)
            if value:
                notes.append(value)

    scene = {
        "version": SCENE_VERSION,
        "title": title,
        "title_zh": title_zh,
        "subtitle": subtitle,
        "blocks": blocks,
        "reading_order": order,
        "footer_lines": footer_lines,
        "notes": notes,
        "scale_note": _plate_text(raw.get("scale_note"), 28) or "示意图 不按比例",
    }
    hint = str(raw.get("paper_hint") or "").strip().upper()
    if hint in {"A5", "A4", "A3"}:
        # A text roadmap needs a minimum physical row pitch; the compiler cannot
        # see the sheet at normalization time, so the caller reads this hint.
        scene["paper_hint"] = hint
    return scene, warnings


# ---------------------------------------------------------------------------
# Roadmap: staged text, not a picture
# ---------------------------------------------------------------------------

ROADMAP_STAGE_LIMIT = 4
ROADMAP_ITEM_LIMIT = 4
# Larger sheets keep the same physical row pitch, so the timeline is nudged
# right to stay visually centred instead of hugging the left edge.
ROADMAP_X_OFFSET = {"A5": 0.0, "A4": 4.0, "A3": 10.0}
# The roadmap maps 92 normalised units onto the sheet's content box, so the
# physical pitch is 92 * box_height / 100 / row_count.  A fixed row count per
# paper is not enough: the 0.8-row inter-stage gap is part of row_count, and
# ignoring it put A5 at 8.78 mm for a four-stage board.  Select by the actual
# pitch instead.
ROADMAP_MIN_PITCH_MM = 10.0
# A3 is the last resort.  Its 347.5 mm content box keeps 28 rows at 10.5 mm
# even with three inter-stage gaps, so the tail is trimmed here, never by
# shrinking the dots.
ROADMAP_MAX_LINES = 28


def _roadmap_pitch_mm(sheet: str, rows: float) -> float:
    if rows <= 0:
        return float("inf")
    width, height = paper_size(sheet)
    box_height = height - 38.0 - 6.0 - 28.5
    return 92.0 * box_height / 100.0 / rows


def _roadmap_clean(value: Any, limit: int) -> str:
    """Keep the characters Chinese braille can actually encode."""
    if not isinstance(value, str):
        return ""
    kept: list[str] = []
    for character in " ".join(value.split()):
        if "\u4e00" <= character <= "\u9fff":
            kept.append(character)
        elif character.isascii() and (character.isalnum() or character in " +-./:=?"):
            kept.append(character)
        elif character in "，、。：；（）·":
            kept.append(character)
    return " ".join("".join(kept).split())[:limit]


def _plate_text(value: Any, limit: int) -> str:
    """Keep Chinese, Arabic digits and arithmetic signs; drop Latin letters.

    Scene templates used to carry English words such as START or PARK.  A raised
    Latin word cannot be read by touch, so those characters are removed rather
    than printed.
    """
    if not isinstance(value, str):
        return ""
    kept: list[str] = []
    for character in " ".join(value.split()):
        if "\u4e00" <= character <= "\u9fff":
            kept.append(character)
        elif character.isdigit() or character in " +-./=():，、。：；·":
            kept.append(character)
    return " ".join("".join(kept).split())[:limit]


def _roadmap_safe(text: str, warnings: list[str]) -> str:
    kept: list[str] = []
    dropped: list[str] = []
    for character in text:
        if "\u4e00" <= character <= "\u9fff" and not tactile_braille.safe_text(character):
            dropped.append(character)
            continue
        kept.append(character)
    if dropped:
        warnings.append(f"盲文拼音表未收录「{''.join(dropped[:6])}」，已省略。")
    return "".join(kept)


def _braille_lines(
    text: str,
    max_mm: float,
    max_chars: int,
    warnings: list[str],
    max_lines: int = 2,
) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= max_chars and tactile_braille.width(text) <= max_mm:
        return [text]
    if max_lines >= 2 and len(text) >= 2:
        # Split near the middle instead of filling the first row: a 6-character
        # heading that is 2 mm too wide should become 4+2, not 5+1.
        best: tuple[float, str, str] | None = None
        for cut in range(1, len(text)):
            left, right = text[:cut], text[cut:]
            if len(left) > max_chars or len(right) > max_chars:
                continue
            left_width = tactile_braille.width(left)
            right_width = tactile_braille.width(right)
            if left_width > max_mm or right_width > max_mm:
                continue
            score = max(left_width, right_width)
            if best is None or score < best[0]:
                best = (score, left, right)
        if best is not None:
            return [best[1], best[2]]
    lines: list[str] = []
    current = ""
    for character in text:
        trial = current + character
        if current and (len(trial) > max_chars or tactile_braille.width(trial) > max_mm):
            lines.append(current)
            current = character
        else:
            current = trial
    if current:
        lines.append(current)
    if len(lines) > max_lines:
        warnings.append(f"「{text[:8]}」过长，只保留前 {max_lines} 行。")
        lines = lines[:max_lines]
    return lines


def _roadmap_geometry(sheet: str) -> dict[str, float]:
    """Column positions and usable line widths for one sheet."""
    width, _ = paper_size(sheet)
    box_left = 8.0
    box_right = width - 8.0
    box_width = box_right - box_left
    delta = ROADMAP_X_OFFSET.get(sheet, 0.0)
    heading_x = 22.0 + delta
    item_x = 28.0 + delta
    return {
        "spine_x": 16.0 + delta,
        "heading_x": heading_x,
        "item_x": item_x,
        "bullet_x": 24.5 + delta,
        "label_x": 6.0 + delta,
        "heading_mm": box_right - (box_left + heading_x / 100.0 * box_width) - 4.0,
        "item_mm": box_right - (box_left + item_x / 100.0 * box_width) - 4.0,
    }


def normalize_roadmap(raw: Any, *, fallback_title: str = "") -> tuple[dict[str, Any], list[str]]:
    """Compile a staged roadmap into stacked Chinese-braille rows.

    A tech-roadmap infographic is text organised in stages, not a picture.  If
    a vision model is asked to redraw every icon, the text is lost and the
    result is a grid of meaningless shapes.  This path keeps the words and lets
    deterministic geometry decide the spacing: one vertical spine, a numbered
    node per stage, the heading in Chinese braille, and one line per item.
    """
    if not isinstance(raw, dict):
        raise SceneError("路线图必须是 JSON 对象。")
    warnings: list[str] = []
    title = _ascii(raw.get("title"), 32) or _ascii(fallback_title, 32) or "ROADMAP"
    title_zh = _chinese(raw.get("title_zh"), 40) or _chinese(fallback_title, 40) or title
    subtitle = _plate_text(raw.get("subtitle"), 32) or "从上到下"

    stages_raw = raw.get("stages")
    if not isinstance(stages_raw, list) or not stages_raw:
        raise SceneError("路线图缺少 stages 阶段列表。")

    cleaned_stages: list[dict[str, Any]] = []
    for entry in stages_raw[:ROADMAP_STAGE_LIMIT]:
        if isinstance(entry, str):
            heading_raw, items_raw = entry, []
        elif isinstance(entry, dict):
            heading_raw = (
                entry.get("heading")
                or entry.get("title")
                or entry.get("label_zh")
                or entry.get("label")
                or entry.get("name")
            )
            items_raw = (
                entry.get("items")
                or entry.get("steps")
                or entry.get("bullets")
                or entry.get("points")
                or []
            )
        else:
            continue
        if not isinstance(items_raw, list):
            items_raw = [items_raw]
        heading = _roadmap_safe(_roadmap_clean(heading_raw, 16), warnings)
        items: list[str] = []
        for item in items_raw[:ROADMAP_ITEM_LIMIT]:
            cleaned = _roadmap_safe(_roadmap_clean(item, 20), warnings)
            if cleaned:
                items.append(cleaned)
        if not heading and not items:
            continue
        cleaned_stages.append({"heading": heading, "items": items})
    if not cleaned_stages:
        raise SceneError("路线图没有可读的阶段文字。")

    def wrap(sheet_name: str, notes: list[str]) -> list[dict[str, Any]]:
        geom = _roadmap_geometry(sheet_name)
        rows_out: list[dict[str, Any]] = []
        for stage in cleaned_stages:
            rows_out.append(
                {
                    "heading": stage["heading"],
                    "heading_lines": _braille_lines(
                        stage["heading"], geom["heading_mm"], 14, notes
                    ),
                    "items": [
                        lines
                        for item in stage["items"]
                        if (lines := _braille_lines(item, geom["item_mm"], 18, notes))
                    ],
                    "notes": stage["items"],
                }
            )
        return rows_out

    def line_count(rows_in: list[dict[str, Any]]) -> int:
        return sum(
            len(stage["heading_lines"]) + sum(len(group) for group in stage["items"])
            for stage in rows_in
        )

    gap = 0.8
    sheet = "A3"
    prepared: list[dict[str, Any]] = []
    # Smallest sheet whose rows still clear the 10 mm standard line pitch.
    # Trying them in order lets an item wrap onto a second row instead of
    # forcing A3 for a few tenths of a millimetre.
    for candidate in ("A5", "A4", "A3"):
        scratch: list[str] = []
        candidate_rows = wrap(candidate, scratch)
        used = line_count(candidate_rows) + gap * max(0, len(candidate_rows) - 1)
        if used and _roadmap_pitch_mm(candidate, used) >= ROADMAP_MIN_PITCH_MM - 1e-9:
            sheet = candidate
            prepared = candidate_rows
            warnings.extend(scratch)
            break
        if candidate == "A3" and used:
            # The fallback sheet still gets the content; the trim loop below
            # removes tail items until 28 rows fit.  Never compress the pitch.
            sheet = candidate
            prepared = candidate_rows
            warnings.extend(scratch)
            break

    # Trim the tail instead of shrinking the dots.
    while line_count(prepared) > ROADMAP_MAX_LINES:
        for stage in reversed(prepared):
            if stage["items"]:
                stage["items"].pop()
                warnings.append("路线图内容过多，已从末尾删减部分要点以保持点距。")
                break
        else:
            break

    prepared = [stage for stage in prepared if stage["heading_lines"] or stage["items"]]
    lines = line_count(prepared)
    if lines == 0:
        raise SceneError("路线图没有可读的阶段文字。")

    rows = lines + gap * max(0, len(prepared) - 1)
    if _roadmap_pitch_mm(sheet, rows) < ROADMAP_MIN_PITCH_MM - 1e-6:
        raise SceneError(
            f"{sheet} 放不下这么多盲文行（行距会低于 {ROADMAP_MIN_PITCH_MM:.0f} mm）；"
            "请删减阶段或要点后重试。"
        )
    pitch = 92.0 / rows
    paper_hint = sheet if sheet != "A5" else ""
    geom = _roadmap_geometry(sheet)

    spine_x = geom["spine_x"]
    heading_x = geom["heading_x"]
    bullet_x = geom["bullet_x"]
    item_x = geom["item_x"]

    blocks: list[dict[str, Any]] = []
    cursor = 4.0
    for index, stage in enumerate(prepared, start=1):
        primitives: list[dict[str, Any]] = []
        if index == 1:
            primitives.append(
                {
                    "type": "line",
                    "points": [[spine_x, 4.0], [spine_x, 96.0]],
                    "width": 2.2,
                }
            )
        y = cursor
        for text in stage["heading_lines"]:
            primitives.append(
                {"type": "braille", "x": heading_x, "y": round(y, 3), "text": text}
            )
            y += pitch
        for group in stage["items"]:
            for line_index, text in enumerate(group):
                if line_index == 0:
                    primitives.append(
                        {"type": "point", "cx": bullet_x, "cy": round(y + 1.8, 3), "r": 1.0}
                    )
                primitives.append(
                    {"type": "braille", "x": item_x, "y": round(y, 3), "text": text}
                )
                y += pitch
        node_y = round((cursor + max(cursor, y - pitch) + 4.6) / 2.0, 3)
        primitives.append({"type": "point", "cx": spine_x, "cy": node_y, "r": 1.7})
        blocks.append(
            {
                "id": f"stage{index}",
                "label": f"STAGE {index}",
                "label_zh": stage["heading"] or f"第 {index} 阶段",
                "note": "；".join(stage["notes"]),
                "marker": [geom["label_x"], node_y],
                "show_label": False,
                "kind": "roadmap",
                "primitives": primitives,
            }
        )
        cursor = y + gap * pitch

    scene, extra = normalize_scene(
        {
            "title": title,
            "title_zh": title_zh,
            "subtitle": subtitle,
            "blocks": blocks,
            "reading_order": [block["id"] for block in blocks],
            "footer_lines": ["技术路线 从上到下", "扫码听讲解"],
            "notes": ["从上到下依次是各阶段；每个阶段先摸标题，再摸下面的要点。"],
            "paper_hint": paper_hint,
        },
        fallback_title=fallback_title,
    )
    return scene, warnings + extra


def scene_summary(scene: dict[str, Any]) -> dict[str, Any]:
    blocks = scene.get("blocks") or []
    primitive_count = sum(len(block.get("primitives") or []) for block in blocks)
    return {
        "title": scene.get("title"),
        "title_zh": scene.get("title_zh"),
        "subtitle": scene.get("subtitle"),
        "block_count": len(blocks),
        "primitive_count": primitive_count,
        "reading_order": [
            {
                "index": index,
                "id": block.get("id"),
                "label": block.get("label"),
                "label_zh": block.get("label_zh"),
                "note": block.get("note"),
            }
            for index, block in enumerate(blocks, start=1)
        ],
        "footer_lines": scene.get("footer_lines"),
        "notes": scene.get("notes"),
        "scale_note": scene.get("scale_note"),
    }


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def scene_paper(scene: dict[str, Any]) -> str:
    """Smallest catalogue sheet that holds this scene's Chinese braille.

    Every block label carries a braille line under the printed text, so a
    template that fit A5 with Latin letters may need A4 once the labels are
    encoded.  Width and row count are measured in millimetres; a character
    count alone would under-estimate the taller label box.
    """
    blocks = scene.get("blocks") or []
    labels = [str(scene.get("title_zh") or "")] + [
        f"{index} {block.get('label_zh') or block.get('label') or ''}".strip()
        for index, block in enumerate(blocks, start=1)
    ]
    widths: list[float] = []
    rows = 0
    for raw in labels:
        text = str(raw or "").strip()
        if not text:
            continue
        rows += 1
        try:
            widths.append(tactile_braille.width(text))
        except Exception:  # a label the table cannot encode is reported later
            continue
    return choose_paper(
        blocks=len(blocks),
        primitives=sum(len(block.get("primitives") or []) for block in blocks),
        chars=len(str(scene.get("title_zh") or "")) + sum(
            len(str(block.get("note") or "")) for block in blocks
        ),
        braille_rows=rows,
        braille_width_mm=max(widths) if widths else 0.0,
    )


def _next_paper(name: str) -> str:
    try:
        index = PAPER_ORDER.index(name)
    except ValueError:
        return ""
    return PAPER_ORDER[index + 1] if index + 1 < len(PAPER_ORDER) else ""


def min_braille_pitch_mm(layout: LayoutResult) -> float:
    """Smallest vertical gap between two horizontally overlapping braille rows.

    Braille rows that do not overlap in X are separate columns and may sit at
    any height.  Two rows that do overlap must keep the 10 mm line-pitch lower
    bound of GB/T 39758-2021 / ISO 17049:2013.  Returns ``inf`` when the layout
    carries fewer than two such rows.
    """
    rows: list[tuple[float, float, float]] = []
    for feature in layout.features:
        for primitive in feature.primitives:
            if primitive.kind != "braille" or not primitive.text:
                continue
            x, y = primitive.points[0]
            rows.append((x, y, x + tactile_braille.width(primitive.text)))
    worst = float("inf")
    for index, (x0, y0, right0) in enumerate(rows):
        for x1, y1, right1 in rows[index + 1:]:
            if y0 == y1 or right0 <= x1 or right1 <= x0:
                continue
            worst = min(worst, abs(y1 - y0))
    return worst


def fit_scene_page(
    scene: dict[str, Any],
    build_payload: Any,
    *,
    requested: str = "",
    warnings: list[str] | None = None,
) -> tuple[str, dict[str, Any], LayoutResult]:
    """Lay the scene out, stepping up paper while braille labels collide.

    ``build_payload(paper)`` returns a diagram payload for that sheet.  The
    estimate from :func:`scene_paper` only measures ink; this loop is the
    physical check, because a per-block braille label is taller than the
    printed line and may force a crowded scene onto the next catalogue size.
    An explicit user choice is never overridden.
    """
    from ..layout import build_layout
    from ..model import diagram_from_dict

    explicit = parse_paper(requested)
    paper = explicit or scene_paper(scene)
    while True:
        payload = build_payload(paper)
        layout = build_layout(diagram_from_dict(payload))
        crowded = any(
            item.startswith("label '") and "could not keep" in item
            for item in layout.warnings
        )
        # Explicit paper choice normally wins, but never at the cost of a
        # sub-10 mm braille line pitch: a plate that cannot be read by touch
        # is not a valid answer to "print this on A5".
        tight = min_braille_pitch_mm(layout) < ROADMAP_MIN_PITCH_MM - 1e-6
        bigger = _next_paper(paper)
        # An explicit sheet still wins over a clearance warning: the user asked
        # for A4 and the report records the warning.  A sub-10 mm line pitch is
        # different in kind -- the plate would not be readable by touch -- so
        # that alone may override the explicit choice.
        if not tight and (not crowded or explicit):
            return paper, payload, layout
        if not bigger:
            if tight:
                raise SceneError(
                    f"{paper} 放不下 10 mm 行距的盲文行；请改用更大纸张或删减文字。"
                )
            return paper, payload, layout
        if warnings is not None:
            if tight:
                warnings.append(
                    f"{paper} 上的盲文行距会低于 10 mm，已自动改用 {bigger}。"
                )
            else:
                warnings.append(f"{paper} 上中文盲文标注无法保持 2 mm 净空，已自动改用 {bigger}。")
        paper = bigger


def content_box(width: float, height: float, margin: float) -> tuple[float, float, float, float]:
    """Content area for a plate of any catalogue size.

    The title band (28.5 mm, including the Chinese braille title and the
    subtitle) and the footer/QR band (38 mm plus a 6 mm gutter) are fixed
    physical sizes, so a larger sheet gives the drawing more room instead of
    stretching the title.  The band leaves 2 mm between the subtitle's ink and
    the top of the drawing, which is why it is not the bare 26 mm of the first
    layout release.
    """
    left = margin + 2.0
    top = 28.5
    right = width - margin - 2.0
    bottom = height - 38.0 - 6.0
    if right - left < 40.0 or bottom - top < 40.0:
        raise SceneError("板面太小，放不下标题、内容区和二维码区。")
    return (left, top, right - left, bottom - top)


def _mapper(box: tuple[float, float, float, float]) -> tuple[float, float, float, float, Any]:
    left, top, width, height = box

    def to_mm(point: Point) -> Point:
        return (left + point[0] / 100.0 * width, top + point[1] / 100.0 * height)

    return left, top, width, height, to_mm


def _clamp_label(
    x: float,
    y: float,
    ink_width: float,
    ink_height: float,
    box: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
) -> tuple[float, float]:
    """Slide a point-anchored label until its ink stays inside ``box``.

    A scene uses normalised 0-100 coordinates, but Chinese braille is three to
    six cells wide per word, so a label authored at the far right of a drawing
    can reach past the plate edge once it is mapped to millimetres.  Outlines
    must never move (that would falsify the geometry); a label is only a name,
    so sliding it left or up keeps both the reading order and the geometry
    intact.  If a label is wider than the whole box it is pinned to the left
    edge and the caller warns that the figure needs more room.
    """
    left, top, width, height = box
    right = left + width
    bottom = top + height
    ink_left = x - pad
    ink_top = y - pad
    if ink_width >= width or ink_left < left:
        x = left + pad
    elif ink_left + ink_width > right:
        x = right - ink_width + pad
    if ink_height >= height or ink_top < top:
        y = top + pad
    elif ink_top + ink_height > bottom:
        y = bottom - ink_height + pad
    return x, y


def _add_primitive(builder: _Builder, feature: Feature, primitive: dict[str, Any], to_mm: Any, box: tuple[float, float, float, float]) -> None:
    left, top, width, height = box
    kind = primitive["type"]
    if kind == "polyline":
        builder.line(feature, [to_mm(point) for point in primitive["points"]], primitive["width"])
    elif kind == "polygon":
        builder.line(feature, [to_mm(point) for point in primitive["points"]], primitive["width"], closed=True)
    elif kind == "rect":
        x = left + primitive["x"] / 100.0 * width
        y = top + primitive["y"] / 100.0 * height
        w = primitive["w"] / 100.0 * width
        h = primitive["h"] / 100.0 * height
        builder.line(feature, rect_polygon(x, y, w, h), primitive["width"], closed=True)
    elif kind == "circle":
        cx, cy = to_mm((primitive["cx"], primitive["cy"]))
        radius = primitive["r"] / 100.0 * min(width, height)
        builder.circle(feature, cx, cy, radius)
    elif kind == "point":
        cx, cy = to_mm((primitive["cx"], primitive["cy"]))
        radius = primitive["r"] / 100.0 * min(width, height)
        # A junction dot is a point symbol, and a tactile point below 2 mm in
        # diameter disappears under a fingertip.  A figure embedded in a short
        # band scales the 0-100 box down, so the floor is applied in mm rather
        # than in the author's units.
        builder.circle(feature, cx, cy, max(1.0, radius))
    elif kind == "arc":
        cx, cy = to_mm((primitive["cx"], primitive["cy"]))
        radius = primitive["r"] / 100.0 * min(width, height)
        points = arc_points(cx, cy, radius, primitive["start_deg"], primitive["end_deg"], segments=24)
        builder.line(feature, points, primitive["width"])
    elif kind == "arrow":
        points = [to_mm(point) for point in primitive["points"]]
        builder.line(feature, points, primitive["width"])
        tip = points[-1]
        previous = points[-2]
        length = min(6.0, max(2.5, math.dist(tip, previous) * 0.35))
        _axis_arrow(builder, feature, tip, (tip[0] - previous[0], tip[1] - previous[1]), length=length, half=length * 0.55)
    elif kind == "text":
        # Raised outline text can only render ASCII; Latin words are
        # unreadable by touch and Chinese has no outline glyph, so keep just
        # digits and arithmetic signs.  Names travel in braille primitives.
        value = "".join(
            character
            for character in str(primitive["text"])
            if character.isdigit() or character in " +-./=():^"
        ).strip()
        if not value:
            return
        text_height = float(primitive.get("height") or 6.0)
        x, y = to_mm((primitive["x"], primitive["y"]))
        pad = font.stroke_width(text_height) / 2.0
        x, y = _clamp_label(
            x,
            y,
            text_width(value, text_height) + 2.0 * pad,
            text_height + 2.0 * pad,
            box,
            pad=pad,
        )
        builder.text(feature, x, y, value, primitive["height"])
    elif kind == "braille":
        x, y = to_mm((primitive["x"], primitive["y"]))
        text = primitive["text"]
        # UEB uses lowercase cells plus a capital sign, so the Latin path keeps
        # lowering the text it always did.  Chinese braille is case-free and
        # must reach cnbraille untouched.
        display = text if tactile_braille.contains_chinese(text) else text.lower()
        ink_width = tactile_braille.width(display)
        ink_height = tactile_braille.height(display)
        x, y = _clamp_label(x, y, ink_width, ink_height, box)
        if ink_width > box[2]:
            note = (
                f"图形区宽 {box[2]:.0f} mm 放不下盲文标签「{text}」（需 {ink_width:.0f} mm），"
                "已贴左放置；请加大图形宽度或换更短的标签。"
            )
            if note not in builder.warnings:
                builder.warnings.append(note)
        builder.braille(feature, x, y, display)
    else:
        raise SceneError(f"未知图元：{kind}")


def build_scene_layout(diagram: Diagram) -> LayoutResult:
    options = diagram.layout.get("options") or {}
    scene, warnings = normalize_scene(options.get("scene"), fallback_title=diagram.title)
    builder = _Builder(diagram)
    width = diagram.canvas.width_mm
    height = diagram.canvas.height_mm
    margin = float(diagram.canvas.margin_mm)
    box = content_box(width, height, margin)
    left, top, box_width, box_height = box

    # The plate carries Chinese braille only.  scene["title"] is the English
    # title for the web UI and the audio, not something to raise as letters.
    title_zh = _plate_text(scene.get("title_zh") or scene.get("title") or "触觉示意图", 10)
    title_zh = _roadmap_safe(title_zh, warnings)
    title_feature = builder.feature("title", "title", label=title_zh)
    title_lines = _braille_lines(title_zh, width - 2 * margin, 10, warnings, max_lines=1)
    if title_lines:
        line = title_lines[0]
        builder.braille(
            title_feature,
            (width - tactile_braille.width(line)) / 2.0,
            margin + 2.0,
            line,
        )

    subtitle_zh = _plate_text(scene.get("subtitle"), 16)
    subtitle_zh = _roadmap_safe(subtitle_zh, warnings)
    # One braille line only: the title band is a fixed 28.5 mm and a second
    # line would run into the drawing.  Over-long subtitles are truncated.
    subtitle_lines = _braille_lines(
        subtitle_zh,
        width - 2 * margin - 4.0,
        10,
        warnings,
        max_lines=1,
    )
    if subtitle_lines:
        # kind="label" keeps the subtitle in the same collision pass as the
        # numbered block labels.
        subtitle_feature = builder.feature("subtitle", "label", label=subtitle_zh)
        line = subtitle_lines[0]
        # Title sits at margin + 2 mm; a 12 mm offset puts the two rows one
        # full 10 mm line pitch apart, the standard lower bound.  The old
        # 11.5 mm offset stacked them 9.5 mm apart.
        builder.braille(
            subtitle_feature,
            (width - tactile_braille.width(line)) / 2.0,
            margin + 12.0,
            line,
        )

    builder.trace.append(
        {
            "stage": "layout",
            "action": "choose_engine",
            "decision": "scene / normalized 0-100 coordinates",
            "reason": "The request is not a function or a serial robot; a generic scene preserves the described structure without inventing measurements.",
        }
    )
    builder.trace.append(
        {
            "stage": "layout",
            "action": "map_content_box",
            "decision": f"x {left:.0f}-{left + box_width:.0f} mm, y {top:.0f}-{top + box_height:.0f} mm",
            "reason": f"Reserves the title, footer and 30x30 mm QR corner on the {diagram.canvas.size} sheet.",
        }
    )

    obstacles: list[Feature] = []
    block_features: list[tuple[int, dict[str, Any], Feature]] = []
    to_mm = _mapper(box)[4]
    for index, block in enumerate(scene["blocks"], start=1):
        feature = builder.feature(f"block_{block['id']}", block.get("kind") or "scene", label=block.get("label") or "", semantic_id=block["id"], index=index)
        for primitive in block["primitives"]:
            _add_primitive(builder, feature, primitive, to_mm, box)
        obstacles.append(feature)
        block_features.append((index, block, feature))
        builder.trace.append(
            {
                "stage": "layout",
                "action": "place_block",
                "decision": f"{index}. {block.get('label') or block['id']} / {len(block['primitives'])} primitives",
                "reason": block.get("note") or "Reading order follows the confirmed scene specification.",
            }
        )

    # Labels are placed after every outline exists, so a label cannot land on
    # a later block.  The title band and the footer/QR band are reserved.
    reserved = [(0.0, 0.0, width, 28.5), (0.0, height - 38.0, width, 38.0)]
    for index, block, feature in block_features:
        # A block that already carries its own braille rows (roadmap headings
        # and items) opts out of the extra marker label.  The embedded-figure
        # path honoured this flag but the full-page path did not, so a roadmap
        # drew its stage name twice and the duplicate landed on the next row.
        if block.get("show_label") is False:
            continue
        # Only the Arabic index is raised; the block name travels in Chinese
        # braille, because a Latin word has no tactile letter shape.
        # The block number is standard raised print; the Chinese name is
        # braille.  Duplicating the digit in braille would add dots the reader
        # cannot compare with the printed coordinate system.
        label_text = str(index)
        braille_label = _plate_text(block.get("label_zh") or block.get("label") or "", 24)
        braille_label = _roadmap_safe(braille_label, warnings)
        anchor = block.get("marker")
        if anchor is None:
            box = feature.bbox()
            anchor = (box[0], box[1])
        else:
            anchor = to_mm(tuple(anchor))
        _place_label(
            builder,
            f"label_{block['id']}",
            label_text,
            anchor,
            obstacles,
            reserved,
            margin,
            semantic_id=block["id"],
            index=index,
            text_height=3.8,
            preferred=(1.0, -1.0),
            braille_text=braille_label,
        )

    qr_rect = _qr_zone(builder, width, height, margin)
    footer_lines = list(scene.get("footer_lines") or [])
    if scene.get("scale_note") and scene["scale_note"] not in footer_lines:
        footer_lines.insert(0, scene["scale_note"])
    footer_braille = [_plate_text(line, 28) for line in footer_lines[:3]]
    _footer(builder, width, height, margin, qr_rect, braille_lines=[line for line in footer_braille if line])

    builder.warnings.extend(warnings)
    return LayoutResult(
        diagram=diagram,
        width=width,
        height=height,
        base_polygon=base_plate_polygon(width, height),
        features=builder.features,
        trace=builder.trace,
        warnings=builder.warnings,
    )


# ---------------------------------------------------------------------------
# Embedding a scene inside another layout
# ---------------------------------------------------------------------------


def build_scene_figure(
    builder: _Builder,
    scene: dict[str, Any],
    rect: tuple[float, float, float, float],
    *,
    id_prefix: str,
    warnings: list[str] | None = None,
) -> int:
    """Draw one normalised scene into an arbitrary millimetre rectangle.

    The document engine calls this to put a touchable diagram between braille
    paragraphs.  Only the body of the scene is drawn: the plate title, footer
    and QR corner belong to the page, and a second raised title inside a
    figure would be read as body text and break the reading order.

    Primitive sizes are never scaled.  A 1.6 mm dot and a 1.2 mm line feel the
    same here as on a full-page diagram; only the 0-100 mapping box changes,
    so a circuit or a geometry sketch keeps every stroke width the user chose.
    Labels carry the same numbered index and Chinese braille name as a
    full-page scene, but are confined to ``rect`` so they cannot drift into a
    neighbouring paragraph.
    """
    left, top, width, height = rect
    if width < 30.0 or height < 30.0:
        raise SceneError("图形区小于 30 mm，放不下可触摸的示意图；请加大图形高度或换更大的纸张。")

    box = (left, top, width, height)
    to_mm = _mapper(box)[4]
    obstacles: list[Feature] = []
    placed: list[tuple[int, dict[str, Any], Feature]] = []
    for index, block in enumerate(scene.get("blocks") or [], start=1):
        feature = builder.feature(
            f"{id_prefix}_{block['id']}",
            block.get("kind") or "scene",
            label=block.get("label") or "",
            semantic_id=f"{id_prefix}:{block['id']}",
            index=index,
        )
        for primitive in block["primitives"]:
            _add_primitive(builder, feature, primitive, to_mm, box)
        obstacles.append(feature)
        placed.append((index, block, feature))

    for index, block, feature in placed:
        if block.get("show_label") is False:
            continue
        anchor = block.get("marker")
        if anchor is None:
            bbox = feature.bbox()
            anchor = (bbox[0], bbox[1])
        else:
            anchor = to_mm(tuple(anchor))
        braille_label = _plate_text(block.get("label_zh") or block.get("label") or "", 24)
        _place_label(
            builder,
            f"{id_prefix}_label_{block['id']}",
            str(index),
            anchor,
            obstacles,
            (),
            0.0,
            semantic_id=f"{id_prefix}:{block['id']}",
            index=index,
            text_height=3.4,
            preferred=(1.0, -1.0),
            braille_text=braille_label or None,
            bounds=rect,
        )
    return len(placed)


# ---------------------------------------------------------------------------
# Narration
# ---------------------------------------------------------------------------


def scene_narration(scene: dict[str, Any]) -> dict[str, Any]:
    title = scene.get("title_zh") or scene.get("title") or "触觉示意图"
    intro = f"这是一张{title}的触觉示意图。图幅左上角有缺口，缺口方向是上方。"
    steps = ["先摸左上角的缺口，确认图的方向。"]
    for index, block in enumerate(scene.get("blocks") or [], start=1):
        label = block.get("label_zh") or block.get("label") or block.get("id")
        step = f"编号 {index} 是{label}。"
        if block.get("note"):
            step += str(block["note"]).rstrip("。") + "。"
        steps.append(step)
    steps.append("按编号顺序把各部分连起来，先整体摸一遍，再回到编号 1 逐步细读。")
    if scene.get("notes"):
        steps.extend(str(note).rstrip("。") + "。" for note in scene["notes"][:3])
    outro = "这是一张结构示意图，用来表达部件位置和连接关系；具体尺寸以说明和打印设置为准。音频只描述触摸顺序，不替代课程讲解。"
    return {"intro": intro, "steps": steps, "outro": outro}


# ---------------------------------------------------------------------------
# LLM generation
# ---------------------------------------------------------------------------

SCENE_SYSTEM = (
    "你是触觉教材的结构设计助手。你把用户的二维示意图需求转成严格 JSON，供确定性编译器排成可打印触觉板。"
    "板面最小 A5，会根据内容复杂度自动放大到 A4/A3。"
    "只输出 JSON 对象，不要 Markdown，不要解释。不要输出毫米坐标；所有 x/y 都用内容区的 0-100 归一化坐标，"
    "原点在左上角，x 向右，y 向下。线条宽度用毫米，范围 1.2-3.0。"
    "以文字为主的图（技术路线图、流程图、时间轴、组织结构图）优先提取阶段和要点，不要描摹图标。"
    "不要编造用户没有提供的事实、数字或标签；不确定的内容放到 questions 或 notes。"
)

SCENE_PROMPT = """请把下面的需求转成触觉场景 JSON。

用户需求：
{request}

已有提示：
{hint}

输出结构：
{{
  "supported": true,
  "title": "不超过 28 个字符的英文标题",
  "title_zh": "中文标题",
  "subtitle": "不超过 40 个字符的英文副标题，可空",
  "confidence": 0.0,
  "circuit": {{
    "title": "ELECTRIC CIRCUIT",
    "title_zh": "串联电路",
    "loop": [15, 25, 85, 85],
    "components": [
      {{"id": "battery", "type": "battery", "side": "bottom", "offset": 0.5, "state": ""}},
      {{"id": "switch", "type": "switch", "side": "left", "offset": 0.5, "state": "open"}}
    ],
    "notes": ["电流从电池正极出发，依次经过开关、电阻和灯泡，再回到负极。"]
  }},
  "roadmap": {{
    "title": "TECH ROADMAP",
    "title_zh": "技术路线图",
    "subtitle": "从上到下",
    "stages": [
      {{"heading": "阶段名称", "items": ["要点一", "要点二"]}},
      {{"heading": "阶段名称", "items": ["要点一", "要点二"]}}
    ]
  }},
  "blocks": [
    {{
      "id": "battery",
      "label": "BATTERY",
      "label_zh": "电池",
      "note": "一句中文触摸说明",
      "marker": [50, 85],
      "show_label": true,
      "primitives": [
        {{"type": "rect", "x": 35, "y": 40, "w": 30, "h": 14, "width": 2.2}},
        {{"type": "line", "points": [[50, 54], [50, 70]], "width": 2.0}},
        {{"type": "braille", "x": 42, "y": 44, "text": "电池"}}
      ]
    }}
  ],
  "reading_order": ["battery"],
  "footer_lines": ["示意图 不按比例", "扫码听讲解"],
  "notes": ["这张板只表达连接关系，不表示真实尺寸。"],
  "questions": ["请确认开关位置是否正确。"],
  "unsupported_reason": ""
}}

规则：
1. 可用图元：line（points）、polygon（points）、rect（x,y,w,h）、circle（cx,cy,r）、ellipse（cx,cy,rx,ry）、arrow（points）、arc（cx,cy,r,start_deg,end_deg）、point（cx,cy,r）、text（x,y,text,height）、braille（x,y,text）。
2. 所有坐标在 0-100；矩形和文字不要越界；图块之间尽量留出 2-3 个单位的空隙。
3. 每个场景 1-10 个图块；每个图块对应一个可触摸的学习单元，按阅读顺序编号。
4. 触觉板不打印英文。text 图元只能放阿拉伯数字和 ()+-./= 等符号，绝不能放英文字母；中文一律用 braille 图元。label 仅用于网页显示，中文名称放在 label_zh 和 note 中。
5. 只画轮廓和必要的实心小元素（箭头、圆点）；不要画大面积实心色块。
6. 如果需求无法用二维线条/形状可靠表达（例如照片美化、写文章、生成任意三维物体），返回 {{"supported": false, "unsupported_reason": "原因", "confidence": 0.0}}。
7. 如果用户给了尺寸，只能把它转换成相对比例，并在 notes 中说明实际尺寸需在打印设置中确认。
8. 最多 10 个图块；不要为了凑数拆散一个学习单元。
9. 如果是串联电路，优先填写 circuit 并省略 blocks。type 只能是 battery、switch、resistor、lamp、ammeter、voltmeter、motor；side 只能是 top、right、bottom、left，表示元件所在的回路边；offset 是 0 到 1 的位置，0.5 表示该边中点；不要输出导线，编译器会根据元件自动生成闭合导线。只有并联或非串联电路才用 blocks 自己画导线。
10. circuit、roadmap、blocks 三选一：有 circuit 或 roadmap 时 blocks 可以为空；不要同时给出两套互相矛盾的几何。
11. 如果图片或需求是技术路线图、研发计划、里程碑、时间轴、分栏的阶段图，用 roadmap 记录文字，不要用 blocks 描摹每个图标。stages 最多 4 个，按从上到下的顺序；每个阶段 heading 不超过 12 个汉字，items 最多 4 条、每条不超过 18 个汉字。
12. roadmap 必须保留中文原文，不要转成拼音、不要翻译成英文、不要拆成单个字；编译器会自动生成中文盲文和点距。
13. 绝对不要输出 PLACEHOLDER、TEMPLATE、STRUCTURE ONLY、GRID LAYOUT、LOREM IPSUM 这类占位文字。看不清的字不要用占位符代替：把读不出的条目写进 questions。
"""

SCENE_IMAGE_HINT = (
    "用户上传了图片。请先判断图片类型：如果是电路原理图或接线图，用 circuit 字段记录每个元件的类型、"
    "所在回路边和顺序；如果是技术路线图、研发计划、时间轴或分栏阶段图，按阶段把标题和要点抄进 roadmap；"
    "如果是其他示意图，再用 blocks 重建主要轮廓、部件和标注。"
    "以文字为主的图必须逐条抄下原文，不要输出占位网格，不要逐像素描摹，不要还原照片纹理；"
    "看不清的文字不要猜，放到 questions 中。"
)

CIRCUIT_HINTS = (
    "电路",
    "回路",
    "串联",
    "电池",
    "电阻",
    "灯泡",
    "开关",
    "电流表",
    "电压表",
    "电动机",
    "circuit",
    "battery",
    "resistor",
    "lamp",
    "switch",
)


def _wants_circuit(text: str, data: dict[str, Any]) -> bool:
    """Only convert a generated scene when the request clearly means a circuit.

    A parallel circuit is deliberately excluded: the semantic model describes
    one closed loop, and silently flattening a parallel network would change
    the physics being taught.
    """
    kind = str(data.get("kind") or data.get("scene_type") or "").strip().lower()
    if kind == "circuit":
        return True
    lowered = (text or "").lower()
    if "并联" in lowered or "parallel" in lowered:
        return False
    return any(hint in lowered for hint in CIRCUIT_HINTS)


def scene_has_wires(scene: dict[str, Any]) -> bool:
    for block in scene.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        block_id = str(block.get("id") or "").strip().lower()
        kind = str(block.get("kind") or "").strip().lower()
        label = str(block.get("label") or "").strip().upper()
        if block_id in {"wire", "wires"} or kind in {"wire", "wires"} or label in {"WIRE", "WIRES"}:
            return True
    return False


def generate_scene(
    text: str,
    *,
    images: Sequence[str | Path] = (),
    hint: str = "",
    use_vision: bool = True,
    model: str | None = None,
    effort: str | None = None,
) -> SceneGeneration:
    request = (text or "").strip() or "一张二维示意图"
    prompt = SCENE_PROMPT.format(request=request[:4000], hint=(hint or "无")[:800])
    if images and use_vision:
        prompt += "\n\n" + SCENE_IMAGE_HINT
    vision_call = bool(images and use_vision)
    # A user-selected model wins; otherwise keep the preset's fast scene model
    # for text and the dedicated vision model for images.
    chosen_model = model or (None if vision_call else (scene_model() or None))
    chosen_effort = effort if effort not in {None, ""} else (scene_effort() or None)
    result = chat_json(
        SCENE_SYSTEM,
        prompt,
        images=images if use_vision else (),
        kind="vision" if vision_call else "text",
        # The transport applies the provider's full output budget, so hidden
        # reasoning tokens cannot silently consume a small app-side cap.
        model=chosen_model,
        # Scene specs are formatting, not puzzles; a user-selected thinking
        # level is still honoured on the first attempt.
        effort=chosen_effort,
    )
    retried = False
    if not result.ok and result.finish_reason == "length" and chosen_effort not in {None, "", "off"}:
        # The user asked for a high thinking budget, but it consumed the whole
        # output window.  One retry without hidden reasoning still honours the
        # model choice and returns a complete scene instead of a hard failure.
        result = chat_json(
            SCENE_SYSTEM,
            prompt,
            images=images if use_vision else (),
            kind="vision" if vision_call else "text",
            model=chosen_model,
            effort="off",
        )
        retried = True
    if not result.ok:
        return SceneGeneration(False, provider=result.provider, model=result.model, message=result.message)
    data = result.data if isinstance(result.data, dict) else None
    if data is None:
        return SceneGeneration(False, provider=result.provider, model=result.model, message="模型返回的不是 JSON 对象。")

    if data.get("supported") is False:
        reason = _chinese(data.get("unsupported_reason"), 240) or "模型判断该需求不适合转成二维触觉图。"
        return SceneGeneration(False, provider=result.provider, model=result.model, message=reason, raw=data)

    # A vision model answering an unreadable image with "STRUCTURE ONLY" or
    # "TEXT PLACEHOLDER" is refusing in disguise.  The compiler would happily
    # print that grid, so stop and ask for a better source instead.
    marker = placeholder_marker(data)
    if marker:
        return SceneGeneration(
            False,
            provider=result.provider,
            model=result.model,
            message=(
                f"模型没有读出图中的实际内容，只返回了占位描述（{marker}）。"
                "这通常是原图信息太密、文字太小或分栏过多造成的。请换一张更清晰的局部图，"
                "或用一句话写出图里的阶段和要点，让系统按文字排版成中文盲文路线图。"
            ),
            raw=data,
        )

    confidence = data.get("confidence", 0.55)
    try:
        confidence = max(0.0, min(1.0, float(confidence)))
    except (TypeError, ValueError):
        confidence = 0.55
    notes = [str(item).strip()[:180] for item in (data.get("notes") or []) if isinstance(item, str) and item.strip()][:5]
    questions = [str(item).strip()[:180] for item in (data.get("questions") or []) if isinstance(item, str) and item.strip()][:5]

    # Text-heavy diagrams (roadmaps, timelines, stage charts) are compiled from
    # the words, not redrawn icon by icon; the result is Chinese braille.
    raw_roadmap = data.get("roadmap")
    if isinstance(raw_roadmap, dict):
        try:
            roadmap_scene, roadmap_warnings = normalize_roadmap(
                raw_roadmap, fallback_title=request[:28]
            )
        except SceneError as error:
            notes.append(f"模型给出的路线图结构无法排版（{error}），已改按普通图块处理。")
        else:
            notes.extend(roadmap_warnings[:4])
            return SceneGeneration(
                True,
                scene=roadmap_scene,
                confidence=confidence,
                provider=result.provider,
                model=result.model,
                message="已按阶段排成中文盲文路线图。",
                notes=notes,
                questions=questions,
                raw=data,
            )

    circuit: dict[str, Any] = {}
    warnings: list[str] = []
    raw_circuit = data.get("circuit")
    if isinstance(raw_circuit, dict):
        # An empty component list must not be normalized into the built-in
        # series circuit: that would silently invent four components the model
        # never saw, especially dangerous when the source is an uploaded image.
        raw_components = raw_circuit.get("components")
        raw_blocks = raw_circuit.get("blocks")
        if (not isinstance(raw_components, list) or not raw_components) and not isinstance(raw_blocks, list):
            notes.append("模型返回的电路没有任何元件，已忽略这套电路结构。")
            # Must be None, not {}: normalize_circuit accepts any dict and fills
            # an empty component list with the built-in four-component circuit.
            raw_circuit = None
    if isinstance(raw_circuit, dict):
        try:
            circuit, circuit_warnings = normalize_circuit(raw_circuit)
            compiled = circuit_to_scene(circuit)
            if isinstance(data.get("title"), str) and data["title"].strip():
                compiled["title"] = data["title"]
            if isinstance(data.get("title_zh"), str) and data["title_zh"].strip():
                compiled["title_zh"] = data["title_zh"]
            scene, warnings = normalize_scene(compiled, fallback_title=request[:28])
            warnings.extend(circuit_warnings)
            notes.append("电路元件已转成可编辑的串联回路，导线由编译器自动生成。")
        except (CircuitError, SceneError) as error:
            circuit = {}
            notes.append(f"模型返回的电路结构无法使用（{error}），已尝试按普通图块排版。")

    if not circuit:
        raw_scene = data.get("scene") if isinstance(data.get("scene"), dict) else data
        if not isinstance(raw_scene.get("blocks"), list) or not raw_scene.get("blocks"):
            if not warnings:
                return SceneGeneration(False, provider=result.provider, model=result.model, message="模型没有返回可排版的图块或电路。", raw=data)
        try:
            scene, warnings = normalize_scene(raw_scene, fallback_title=request[:28])
        except SceneError as error:
            return SceneGeneration(False, provider=result.provider, model=result.model, message=str(error), raw=data)
        recovered = None
        if _wants_circuit(request, data) or scene_has_wires(raw_scene):
            recovered = circuit_from_scene(scene)
        if recovered is not None:
            try:
                circuit, circuit_warnings = normalize_circuit(recovered)
                scene, extra_warnings = normalize_scene(circuit_to_scene(circuit), fallback_title=request[:28])
                warnings.extend(circuit_warnings)
                warnings.extend(extra_warnings)
                notes.append("已把图中的电气元件整理成可编辑的串联回路，导线由编译器重新连接。")
            except (CircuitError, SceneError) as error:
                circuit = {}
                notes.append(f"图中的电气元件无法整理成可编辑回路（{error}）；保留普通示意图。")
    notes.extend(warnings[:4])
    if retried:
        notes.append("所选思考强度占满了输出预算，已自动关闭隐藏推理重试并完整生成。")
    return SceneGeneration(
        True,
        scene=scene,
        circuit=circuit,
        confidence=confidence,
        provider=result.provider,
        model=result.model,
        message="已生成场景候选。",
        notes=notes,
        questions=questions,
        raw=data,
    )


def generate_scene_from_image(
    path: str | Path,
    *,
    text: str = "",
    hint: str = "",
    model: str | None = None,
    effort: str | None = None,
) -> SceneGeneration:
    return generate_scene(text, images=[path], hint=hint, model=model, effort=effort)


# ---------------------------------------------------------------------------
# Offline templates
# ---------------------------------------------------------------------------


def _template_scene(
    title: str,
    title_zh: str,
    subtitle: str,
    blocks: list[dict[str, Any]],
    order: list[str],
    notes: list[str],
    footer: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "version": SCENE_VERSION,
        "title": title,
        "title_zh": title_zh,
        "subtitle": subtitle,
        "blocks": blocks,
        "reading_order": order,
        "footer_lines": footer or ["示意图 不按比例", "扫码听讲解"],
        "notes": notes,
        "scale_note": "示意图 不按比例",
    }


def _triangle_scene() -> dict[str, Any]:
    return _template_scene(
        "TRIANGLE",
        "三角形与高",
        "几何 三个顶点",
        [
            {
                "id": "triangle",
                "label": "TRIANGLE",
                "label_zh": "三角形",
                "note": "三条边围成三角形，中间细线是从顶点 1 落到底边的高。",
                "marker": [50, 45],
                "primitives": [
                    {"type": "polygon", "points": [[50, 6], [10, 88], [90, 88]], "width": 2.6},
                    {"type": "line", "points": [[50, 6], [50, 88]], "width": 1.2},
                    {"type": "line", "points": [[50, 82], [56, 82], [56, 88]], "width": 1.2},
                    {"type": "braille", "x": 50, "y": 0.5, "text": "1"},
                    {"type": "braille", "x": 4, "y": 90, "text": "2"},
                    {"type": "braille", "x": 92, "y": 90, "text": "3"},
                ],
            }
        ],
        ["triangle"],
        ["底边水平放置，顶点 1 在上方；高与底边垂直。"],
    )


def _pythagorean_scene() -> dict[str, Any]:
    return _template_scene(
        "RIGHT TRIANGLE",
        "直角三角形与边长",
        "几何 边长比例",
        [
            {
                "id": "triangle",
                "label": "RIGHT TRIANGLE",
                "label_zh": "直角三角形",
                "note": "直角在顶点 2。竖直直角边标 3，水平直角边标 4，斜边标 5。",
                "marker": [2, 5],
                "show_label": False,
                "primitives": [
                    {"type": "polygon", "points": [[20, 15], [20, 75], [80, 75]], "width": 2.8},
                    {"type": "line", "points": [[20, 67], [28, 67], [28, 75]], "width": 1.2},
                    {"type": "braille", "x": 14, "y": 8, "text": "1"},
                    {"type": "braille", "x": 14, "y": 78, "text": "2"},
                    {"type": "braille", "x": 84, "y": 78, "text": "3"},
                    {"type": "braille", "x": 10, "y": 44, "text": "3"},
                    {"type": "braille", "x": 48, "y": 80, "text": "4"},
                    {"type": "braille", "x": 44, "y": 40, "text": "5"},
                ],
            }
        ],
        ["triangle"],
        ["三个数字是边长比例，不代表毫米；打印尺寸以板面为准。"],
    )


def _circuit_scene() -> dict[str, Any]:
    """The built-in circuit is compiled from the semantic model.

    The editor and the printer must agree on component positions and wire
    routing; producing both from the same circuit description removes the old
    static drawing that could not follow an edited component.
    """
    return circuit_to_scene(default_circuit())


def _flowchart_scene() -> dict[str, Any]:
    return _template_scene(
        "FLOWCHART",
        "流程图",
        "逻辑 从上到下",
        [
            {
                "id": "start",
                "label": "START",
                "label_zh": "开始",
                "note": "第一步是开始。",
                "marker": [28, 10],
                "show_label": False,
                "primitives": [
                    {"type": "rect", "x": 35, "y": 4, "w": 30, "h": 12, "width": 2.3},
                    {"type": "braille", "x": 41, "y": 8, "text": "开始"},
                ],
            },
            {
                "id": "process",
                "label": "READ INPUT",
                "label_zh": "读取输入",
                "note": "第二步读取输入数据。",
                "marker": [26, 31],
                "show_label": False,
                "primitives": [
                    {"type": "rect", "x": 33, "y": 24, "w": 34, "h": 14, "width": 2.3},
                    {"type": "braille", "x": 37, "y": 28, "text": "读取输入"},
                ],
            },
            {
                "id": "decision",
                "label": "CHECK",
                "label_zh": "判断",
                "note": "第三步是菱形判断框。",
                "marker": [16, 60],
                "show_label": False,
                "primitives": [
                    {"type": "polygon", "points": [[50, 44], [78, 59], [50, 74], [22, 59]], "width": 2.3},
                    {"type": "braille", "x": 43, "y": 56, "text": "判断"},
                ],
            },
            {
                "id": "output",
                "label": "OUTPUT",
                "label_zh": "输出",
                "note": "最后输出结果。",
                "marker": [26, 88],
                "show_label": False,
                "primitives": [
                    {"type": "rect", "x": 33, "y": 81, "w": 34, "h": 13, "width": 2.3},
                    {"type": "braille", "x": 39, "y": 85, "text": "输出"},
                ],
            },
            {
                "id": "arrows",
                "label": "FLOW",
                "label_zh": "连接箭头",
                "note": "箭头表示执行顺序，从上往下。",
                "marker": [62, 41],
                "show_label": False,
                "primitives": [
                    {"type": "arrow", "points": [[50, 16], [50, 24]], "width": 2.0},
                    {"type": "arrow", "points": [[50, 38], [50, 44]], "width": 2.0},
                    {"type": "arrow", "points": [[50, 74], [50, 81]], "width": 2.0},
                ],
            },
        ],
        ["start", "process", "decision", "output", "arrows"],
        ["矩形是步骤，菱形是判断，箭头表示执行顺序。"],
        ["逻辑 从上到下", "示意图 不按比例"],
    )


def _coordinate_scene() -> dict[str, Any]:
    return _template_scene(
        "COORDINATE PLANE",
        "平面直角坐标系",
        "数学 四个象限",
        [
            {
                "id": "axes",
                "label": "AXES",
                "label_zh": "坐标轴",
                "note": "横轴向右，纵轴向上，交点是原点。",
                "marker": [94, 94],
                "show_label": False,
                "primitives": [
                    {"type": "arrow", "points": [[8, 55], [92, 55]], "width": 2.4},
                    {"type": "arrow", "points": [[50, 92], [50, 8]], "width": 2.4},
                    {"type": "point", "cx": 50, "cy": 55, "r": 1.4},
                    {"type": "braille", "x": 92, "y": 50, "text": "横轴"},
                    {"type": "braille", "x": 53, "y": 5, "text": "纵轴"},
                    {"type": "braille", "x": 53, "y": 58, "text": "原点"},
                ],
            },
            {
                "id": "quadrants",
                "label": "QUADRANTS",
                "label_zh": "四个象限",
                "note": "从右上角开始逆时针依次是第一、第二、第三、第四象限，板上标 1 到 4。",
                "marker": [78, 18],
                "show_label": False,
                "primitives": [
                    {"type": "braille", "x": 72, "y": 24, "text": "1"},
                    {"type": "braille", "x": 22, "y": 24, "text": "2"},
                    {"type": "braille", "x": 20, "y": 78, "text": "3"},
                    {"type": "braille", "x": 72, "y": 78, "text": "4"},
                ],
            },
        ],
        ["axes", "quadrants"],
        ["坐标轴只表示方向和象限，不表示具体刻度。"],
        ["数学 四个象限", "示意图 不按比例"],
    )


def _route_scene() -> dict[str, Any]:
    return _template_scene(
        "ROUTE MAP",
        "路线示意图",
        "方向示意",
        [
            {
                "id": "home",
                "label": "HOME",
                "label_zh": "家",
                "note": "路线从家出发。",
                "marker": [8, 78],
                "show_label": False,
                "primitives": [
                    {"type": "rect", "x": 5, "y": 82, "w": 14, "h": 12, "width": 2.3},
                    {"type": "braille", "x": 7, "y": 86, "text": "家"},
                ],
            },
            {
                "id": "route",
                "label": "ROUTE",
                "label_zh": "路线",
                "note": "粗线是行走路线，转弯处要放慢速度。",
                "marker": [40, 62],
                "show_label": False,
                "primitives": [
                    {"type": "polyline", "points": [[12, 88], [28, 70], [28, 50], [48, 50], [48, 28], [72, 28], [72, 55], [88, 55]], "width": 3.0},
                ],
            },
            {
                "id": "crossing",
                "label": "CROSSING",
                "label_zh": "路口",
                "note": "横向短线是路口，通过前先停下确认。",
                "marker": [54, 38],
                "show_label": False,
                "primitives": [
                    {"type": "line", "points": [[44, 44], [52, 44]], "width": 1.8},
                    {"type": "line", "points": [[44, 50], [52, 50]], "width": 1.8},
                    {"type": "line", "points": [[44, 56], [52, 56]], "width": 1.8},
                ],
            },
            {
                "id": "school",
                "label": "SCHOOL",
                "label_zh": "学校",
                "note": "路线先到学校。",
                "marker": [60, 12],
                "show_label": False,
                "primitives": [
                    {"type": "rect", "x": 65, "y": 16, "w": 20, "h": 12, "width": 2.3},
                    {"type": "braille", "x": 68, "y": 20, "text": "学校"},
                ],
            },
            {
                "id": "park",
                "label": "PARK",
                "label_zh": "公园",
                "note": "最后到公园。",
                "marker": [94, 64],
                "show_label": False,
                "primitives": [
                    {"type": "circle", "cx": 82, "cy": 55, "r": 8, "width": 2.3},
                    {"type": "braille", "x": 78, "y": 53, "text": "公园"},
                ],
            },
        ],
        ["home", "route", "crossing", "school", "park"],
        ["路线图只表达先后和转弯方向，不代表真实距离与比例。"],
        ["方向示意 不按比例", "扫码听讲解"],
    )


def _bar_chart_scene() -> dict[str, Any]:
    return _template_scene(
        "BAR CHART",
        "柱状图",
        "数据 四个数值",
        [
            {
                "id": "axes",
                "label": "AXES",
                "label_zh": "坐标轴",
                "note": "竖轴表示数值，横轴表示类别。",
                "marker": [4, 10],
                "show_label": False,
                "primitives": [
                    {"type": "arrow", "points": [[10, 85], [92, 85]], "width": 2.2},
                    {"type": "arrow", "points": [[10, 85], [10, 12]], "width": 2.2},
                ],
            },
            {
                "id": "bars",
                "label": "BARS",
                "label_zh": "四根柱子",
                "note": "四根柱子的高度分别表示 40、65、30、55。",
                "marker": [80, 40],
                "show_label": False,
                "primitives": [
                    {"type": "polygon", "points": [[20, 85], [30, 85], [30, 45], [20, 45]], "width": 1.8},
                    {"type": "polygon", "points": [[35, 85], [45, 85], [45, 20], [35, 20]], "width": 1.8},
                    {"type": "polygon", "points": [[50, 85], [60, 85], [60, 55], [50, 55]], "width": 1.8},
                    {"type": "polygon", "points": [[65, 85], [75, 85], [75, 30], [65, 30]], "width": 1.8},
                ],
            },
            {
                "id": "labels",
                "label": "LABELS",
                "label_zh": "类别编号",
                "note": "横轴下从左到右是类别 1 到 4。",
                "marker": [8, 92],
                "show_label": False,
                "primitives": [
                    {"type": "braille", "x": 23, "y": 88, "text": "1"},
                    {"type": "braille", "x": 38, "y": 88, "text": "2"},
                    {"type": "braille", "x": 53, "y": 88, "text": "3"},
                    {"type": "braille", "x": 68, "y": 88, "text": "4"},
                ],
            },
        ],
        ["axes", "bars", "labels"],
        ["柱子的高度是相对比例；具体数值以音频和说明中的 40、65、30、55 为准。"],
        ["数据 相对高度", "示意图 不按比例"],
    )


def _cell_scene() -> dict[str, Any]:
    membrane = _ellipse_points(50.0, 50.0, 38.0, 30.0, 44)
    mitochondria = _ellipse_points(30.0, 66.0, 10.0, 5.0, 24)
    return _template_scene(
        "PLANT CELL",
        "植物细胞结构",
        "生物 植物细胞",
        [
            {
                "id": "membrane",
                "label": "CELL",
                "label_zh": "细胞膜",
                "note": "最外面的大椭圆是细胞膜。",
                "marker": [50, 10],
                "show_label": False,
                "primitives": [
                    {"type": "polygon", "points": membrane, "width": 2.6},
                ],
            },
            {
                "id": "nucleus",
                "label": "NUCLEUS",
                "label_zh": "细胞核",
                "note": "右侧的大圆是细胞核，里面小圆是核仁。",
                "marker": [78, 30],
                "show_label": False,
                "primitives": [
                    {"type": "circle", "cx": 62, "cy": 38, "r": 10, "width": 2.2},
                    {"type": "point", "cx": 62, "cy": 38, "r": 3.2},
                ],
            },
            {
                "id": "mitochondria",
                "label": "MITO",
                "label_zh": "线粒体",
                "note": "左下方的椭圆是线粒体，内部折线表示膜褶。",
                "marker": [16, 74],
                "show_label": False,
                "primitives": [
                    {"type": "polygon", "points": mitochondria, "width": 2.2},
                    {"type": "polyline", "points": [[24, 66], [27, 63], [30, 69], [33, 63], [36, 66]], "width": 1.4},
                ],
            },
            {
                "id": "vacuole",
                "label": "VACUOLE",
                "label_zh": "液泡",
                "note": "左上方的圆是液泡。",
                "marker": [46, 22],
                "show_label": False,
                "primitives": [
                    {"type": "circle", "cx": 34, "cy": 34, "r": 7, "width": 2.2},
                ],
            },
        ],
        ["membrane", "nucleus", "mitochondria", "vacuole"],
        ["这是示意图，细胞器的数量和比例不是真实细胞的比例。"],
        ["生物 植物细胞", "示意图 不按比例"],
    )


def _roadmap_scene() -> dict[str, Any]:
    scene, _ = normalize_roadmap(
        {
            "title": "TECH ROADMAP",
            "title_zh": "技术路线图",
            "subtitle": "从上到下",
            "stages": [
                {"heading": "需求分析", "items": ["明确目标", "调研现状"]},
                {"heading": "方案设计", "items": ["总体架构", "关键指标"]},
                {"heading": "原型验证", "items": ["制作样机", "测试改进"]},
                {"heading": "迭代优化", "items": ["收集反馈", "版本迭代"]},
            ],
        },
        fallback_title="技术路线图",
    )
    return scene


TEMPLATES: dict[str, dict[str, Any]] = {
    "triangle": {
        "label": "三角形与高",
        "description": "三条边、三个顶点和一条高。",
        "keywords": ["三角形", "三边", "几何", "高线", "triangle", "geometry"],
        "scene": _triangle_scene,
    },
    "pythagorean": {
        "label": "直角三角形 3-4-5",
        "description": "直角边 3、4，斜边 5 的直角三角形。",
        "keywords": ["勾股", "直角三角形", "直角", "斜边", "pythagorean", "right triangle"],
        "scene": _pythagorean_scene,
    },
    "circuit": {
        "label": "串联电路",
        "description": "电池、开关、电阻和灯泡组成的回路，可在图形编辑器里移动和替换。",
        "keywords": ["电路", "电池", "电阻", "开关", "灯泡", "串联", "并联", "circuit", "battery", "resistor", "lamp"],
        "scene": _circuit_scene,
        "circuit": default_circuit,
        "editor": "circuit",
    },
    "flowchart": {
        "label": "流程图",
        "description": "开始、处理、判断、输出的纵向流程。",
        "keywords": ["流程", "步骤", "判断", "框图", "算法", "flowchart", "process", "decision"],
        "scene": _flowchart_scene,
    },
    "coordinate": {
        "label": "平面直角坐标系",
        "description": "横轴、纵轴、原点和四个象限。",
        "keywords": ["坐标系", "象限", "坐标轴", "平面直角", "coordinate", "quadrant"],
        "scene": _coordinate_scene,
    },
    "route": {
        "label": "路线示意图",
        "description": "从家出发，经路口到学校和公园。",
        "keywords": ["地图", "路线", "导航", "校园", "路口", "盲道", "map", "route", "orientation"],
        "scene": _route_scene,
    },
    "bar_chart": {
        "label": "柱状图",
        "description": "四根不同高度的柱子。",
        "keywords": ["柱状图", "条形图", "统计图", "数据图", "bar chart", "histogram"],
        "scene": _bar_chart_scene,
    },
    "cell": {
        "label": "植物细胞",
        "description": "细胞膜、细胞核、线粒体和液泡。",
        "keywords": ["细胞", "细胞核", "线粒体", "液泡", "生物", "cell", "nucleus", "mitochondria"],
        "scene": _cell_scene,
    },
    "roadmap": {
        "label": "技术路线图",
        "description": "四个阶段，每阶段两个要点，中文盲文竖排。",
        "keywords": ["技术路线", "路线图", "里程碑", "研发计划", "时间轴", "阶段", "roadmap", "milestone"],
        "scene": _roadmap_scene,
    },
}


def template_preview(template_id: str) -> dict[str, Any] | None:
    """Return a normalized template scene and its editable circuit, if any."""
    entry = TEMPLATES.get((template_id or "").strip().lower())
    if entry is None:
        return None
    try:
        scene, _ = normalize_scene(entry["scene"]())
    except SceneError:
        return None
    circuit = None
    factory = entry.get("circuit")
    if callable(factory):
        try:
            circuit, _ = normalize_circuit(factory())
        except CircuitError:
            circuit = None
    return {
        "id": str(template_id).strip().lower(),
        "label": entry["label"],
        "description": entry["description"],
        "scene": scene,
        "circuit": circuit,
        "editor": "circuit" if circuit else "scene",
    }


def scene_templates() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for template_id, entry in TEMPLATES.items():
        preview = template_preview(template_id)
        if preview is None:
            continue
        result.append(
            {
                "id": template_id,
                "label": entry["label"],
                "description": entry["description"],
                "scene": preview["scene"],
                "circuit": preview["circuit"],
                "editor": preview["editor"],
                "thumbnail": f"/api/templates/{template_id}/thumbnail.svg",
                "summary": scene_summary(preview["scene"]),
            }
        )
    return result


def match_template(text: str) -> tuple[str, dict[str, Any], int] | None:
    haystack = (text or "").lower()
    if not haystack:
        return None
    best: tuple[str, dict[str, Any], int] | None = None
    for template_id, entry in TEMPLATES.items():
        score = sum(1 for keyword in entry["keywords"] if keyword.lower() in haystack)
        if score and (best is None or score > best[2]):
            best = (template_id, copy.deepcopy(entry["scene"]()), score)
    return best
