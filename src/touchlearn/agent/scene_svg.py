"""Render a normalized scene as an SVG the browser editor can manipulate.

The tactile pipeline draws everything in millimetres on an A5 sheet.  The
editor must show the same geometry, otherwise a drag that looks fine on screen
would move a component somewhere else on the printed plate.  This renderer
therefore uses the real sheet coordinate system (148 x 210 mm) and applies the
same content-box mapping as :func:`touchlearn.agent.scene.build_scene_layout`.
"""

from __future__ import annotations

import math
from html import escape
from typing import Any

from .. import font, tactile_braille as braille
from ..layout import base_plate_polygon

PLATE_WIDTH = 148.0
PLATE_HEIGHT = 210.0
# Matches build_scene_layout's canvas margin (canvas_for defaults to 6 mm), so
# the header, the footer and the QR corner sit where the plate will print them.
SHEET_MARGIN = 6.0
QR_SIZE = 30.0

COLORS = {
    "title": "#111111",
    "subtitle": "#666666",
    "plate": "#d8d5cd",
    "content": "#e4e0d7",
    "block": "#1d1d1b",
    "wire": "#1d1d1b",
    "selected": "#0f766e",
    "label": "#5b5b57",
    "qr": "#c9c5bc",
}


def _content_box() -> tuple[float, float, float, float]:
    # Imported lazily so scene.py can import this module for thumbnails without
    # creating an import cycle at module load time.
    from .scene import CONTENT_BOX

    return CONTENT_BOX


def _fmt(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _points(points: list[list[float]] | tuple[tuple[float, float], ...]) -> str:
    return " ".join(f"{_fmt(float(x))},{_fmt(float(y))}" for x, y in points)


def _plate_field(value: Any, limit: int) -> str:
    """Keep exactly the characters :func:`build_scene_layout` prints.

    A raised Latin word cannot be read by touch and a character the braille
    table does not know would be silently mis-encoded, so the plate drops both.
    The editor applies the same filter instead of drawing what will not print.
    """
    from .scene import _plate_text

    return _plate_text(value, limit)


def _braille_text(
    text: str, max_width: float, max_chars: int = 28, *, truncate: bool = True
) -> str:
    """Return the braille-safe prefix of ``text`` that fits ``max_width``.

    ``truncate=False`` drops an over-wide line instead of shortening it, which
    is what ``parametric._footer`` does: a squeezed legend line falls below the
    readable braille pitch.
    """
    kept = [
        character
        for character in str(text or "")
        if character == " " or braille.safe_text(character)
    ]
    value = " ".join("".join(kept).split())[:max_chars]
    if braille.width(value) <= max_width:
        return value
    if not truncate:
        return ""
    while value and braille.width(value) > max_width:
        value = value[:-1].rstrip()
    return value


def _braille_svg(text: str, x: float, y: float, color: str) -> str:
    """Draw one braille line as dots, the same geometry the plate raises."""
    if not text:
        return ""
    try:
        centers = braille.dot_centers(text, x, y)
    except Exception:  # an unencodable character must not break the editor
        return ""
    radius = braille.dot_diameter(text) / 2.0
    return "".join(
        f'<circle cx="{_fmt(cx)}" cy="{_fmt(cy)}" r="{_fmt(radius)}" fill="{color}"/>'
        for cx, cy in centers
    )


def _svg_text(text: str, x: float, y: float, height: float, color: str) -> str:
    """Browser-font fallback for a string the 3x5 stroke font cannot draw."""
    return (
        f'<text x="{_fmt(x)}" y="{_fmt(y + height)}" '
        f'font-family="system-ui, sans-serif" font-size="{_fmt(round(height, 3))}" '
        f'fill="{color}">{escape(text)}</text>'
    )


def _text(text: str, x: float, y: float, height: float, color: str) -> str:
    text = text or ""
    # The stroke font is ASCII-only and falls back to a question-mark glyph for
    # anything else.  Chinese already travels as braille in the header and the
    # footer; should one slip through here, draw it with the browser font rather
    # than print a row of "?".
    if any(ord(character) > 127 for character in text):
        return _svg_text(text, x, y, height, color)
    width = font.stroke_width(height)
    strokes = font.text_strokes(text, x, y, height)
    if not strokes:
        return ""
    return "".join(
        f'<polyline points="{_points([list(point) for point in stroke])}" fill="none" '
        f'stroke="{color}" stroke-width="{_fmt(width)}" stroke-linecap="round" '
        f'stroke-linejoin="round"/>'
        for stroke in strokes
        if len(stroke) >= 2
    )


def _arc_points(cx: float, cy: float, radius: float, start_deg: float, end_deg: float, segments: int = 24) -> list[tuple[float, float]]:
    start = math.radians(start_deg)
    end = math.radians(end_deg)
    return [
        (
            cx + radius * math.cos(start + (end - start) * index / segments),
            cy + radius * math.sin(start + (end - start) * index / segments),
        )
        for index in range(segments + 1)
    ]


def _primitive_svg(primitive: dict[str, Any], to_mm_x: Any, to_mm_y: Any, color: str) -> str:
    kind = primitive.get("type")
    if kind == "polyline":
        return (
            f'<polyline points="{_points([(to_mm_x(x), to_mm_y(y)) for x, y in primitive["points"]])}" '
            f'fill="none" stroke="{color}" stroke-width="{_fmt(primitive["width"])}" '
            f'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    if kind == "polygon":
        return (
            f'<polygon points="{_points([(to_mm_x(x), to_mm_y(y)) for x, y in primitive["points"]])}" '
            f'fill="none" stroke="{color}" stroke-width="{_fmt(primitive["width"])}" '
            f'stroke-linejoin="round"/>'
        )
    if kind == "rect":
        x = to_mm_x(primitive["x"])
        y = to_mm_y(primitive["y"])
        width = primitive["w"] / 100.0 * (_content_box()[2])
        height = primitive["h"] / 100.0 * (_content_box()[3])
        return (
            f'<rect x="{_fmt(x)}" y="{_fmt(y)}" width="{_fmt(width)}" height="{_fmt(height)}" '
            f'fill="none" stroke="{color}" stroke-width="{_fmt(primitive["width"])}"/>'
        )
    if kind == "circle":
        cx, cy = to_mm_x(primitive["cx"]), to_mm_y(primitive["cy"])
        radius = primitive["r"] / 100.0 * min(_content_box()[2], _content_box()[3])
        return (
            f'<circle cx="{_fmt(cx)}" cy="{_fmt(cy)}" r="{_fmt(radius)}" fill="none" '
            f'stroke="{color}" stroke-width="{_fmt(primitive["width"])}"/>'
        )
    if kind == "point":
        cx, cy = to_mm_x(primitive["cx"]), to_mm_y(primitive["cy"])
        radius = max(0.8, primitive["r"] / 100.0 * min(_content_box()[2], _content_box()[3]))
        return f'<circle cx="{_fmt(cx)}" cy="{_fmt(cy)}" r="{_fmt(radius)}" fill="{color}"/>'
    if kind == "arc":
        cx, cy = to_mm_x(primitive["cx"]), to_mm_y(primitive["cy"])
        radius = primitive["r"] / 100.0 * min(_content_box()[2], _content_box()[3])
        points = _arc_points(cx, cy, radius, primitive["start_deg"], primitive["end_deg"])
        return (
            f'<polyline points="{_points(points)}" fill="none" stroke="{color}" '
            f'stroke-width="{_fmt(primitive["width"])}" stroke-linecap="round"/>'
        )
    if kind == "arrow":
        points = [(to_mm_x(x), to_mm_y(y)) for x, y in primitive["points"]]
        if len(points) < 2:
            return ""
        tip, previous = points[-1], points[-2]
        length = min(6.0, max(2.5, math.dist(tip, previous) * 0.35))
        angle = math.atan2(tip[1] - previous[1], tip[0] - previous[0])
        left = (tip[0] - length * math.cos(angle - 0.5), tip[1] - length * math.sin(angle - 0.5))
        right = (tip[0] - length * math.cos(angle + 0.5), tip[1] - length * math.sin(angle + 0.5))
        return (
            f'<polyline points="{_points(points)}" fill="none" stroke="{color}" '
            f'stroke-width="{_fmt(primitive["width"])}" stroke-linecap="round" stroke-linejoin="round"/>'
            f'<polygon points="{_points([tip, left, right])}" fill="{color}"/>'
        )
    if kind == "text":
        return _text(
            str(primitive.get("text") or ""),
            to_mm_x(primitive["x"]),
            to_mm_y(primitive["y"]),
            float(primitive["height"]),
            color,
        )
    if kind == "braille":
        radius = braille.dot_diameter(str(primitive.get("text") or "")) / 2.0
        return "".join(
            f'<circle cx="{_fmt(cx)}" cy="{_fmt(cy)}" r="{_fmt(radius)}" fill="{color}"/>'
            for cx, cy in braille.dot_centers(
                str(primitive.get("text") or ""),
                to_mm_x(primitive["x"]),
                to_mm_y(primitive["y"]),
            )
        )
    return ""


def _primitive_bbox(primitive: dict[str, Any]) -> tuple[float, float, float, float] | None:
    kind = primitive.get("type")
    if kind in {"polyline", "polygon", "arrow"}:
        points = primitive.get("points") or []
        xs = [float(point[0]) for point in points if len(point) >= 2]
        ys = [float(point[1]) for point in points if len(point) >= 2]
        return (min(xs), min(ys), max(xs), max(ys)) if xs and ys else None
    if kind == "rect":
        x, y = float(primitive["x"]), float(primitive["y"])
        return (x, y, x + float(primitive["w"]), y + float(primitive["h"]))
    if kind in {"circle", "point", "arc"}:
        cx, cy, radius = float(primitive["cx"]), float(primitive["cy"]), float(primitive["r"])
        return (cx - radius, cy - radius, cx + radius, cy + radius)
    if kind == "text":
        x, y = float(primitive["x"]), float(primitive["y"])
        height = float(primitive["height"])
        return (x, y, x + font.text_width(str(primitive.get("text") or ""), height) / 1.32, y + height / 1.42)
    if kind == "braille":
        x, y = float(primitive["x"]), float(primitive["y"])
        width, height = braille.bbox(str(primitive.get("text") or ""), 0.0, 0.0)[2:]
        return (x, y, x + width / 1.32, y + height / 1.42)
    return None


def _block_bbox(block: dict[str, Any]) -> tuple[float, float, float, float] | None:
    boxes = [box for primitive in block.get("primitives") or [] if (box := _primitive_bbox(primitive))]
    if not boxes:
        return None
    return (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )


def _label_svg(index: int, block: dict[str, Any], to_mm_x: Any, to_mm_y: Any) -> str:
    marker = block.get("marker")
    if not marker:
        box = _block_bbox(block)
        if box is None:
            return ""
        marker = (box[0], box[1])
    x = to_mm_x(float(marker[0]))
    y = to_mm_y(float(marker[1]))
    label = str(block.get("label_zh") or "").strip()
    radius = 2.6
    text_x = x + radius + 1.2
    name_text = (
        f'<text x="{_fmt(text_x)}" y="{_fmt(y)}" dominant-baseline="central" '
        f'font-family="system-ui, sans-serif" font-size="3.2" fill="{COLORS["label"]}">{escape(label)}</text>'
        if label
        else ""
    )
    return (
        f'<g class="scene-label" pointer-events="none">'
        f'<circle cx="{_fmt(x)}" cy="{_fmt(y)}" r="{_fmt(radius)}" fill="#ffffff" stroke="{COLORS["label"]}" stroke-width="0.6"/>'
        f'<text x="{_fmt(x)}" y="{_fmt(y)}" text-anchor="middle" dominant-baseline="central" '
        f'font-family="system-ui, sans-serif" font-size="3.1" fill="{COLORS["label"]}">{index}</text>'
        f'{name_text}'
        f'</g>'
    )


def _scene_block_svg(
    index: int,
    block: dict[str, Any],
    *,
    show_names: bool,
    to_mm_x: Any,
    to_mm_y: Any,
) -> str:
    kind = str(block.get("kind") or "scene")
    color = COLORS["wire"] if kind in {"wire", "wires"} else COLORS["block"]
    parts: list[str] = [
        f'<g class="scene-block" data-block-id="{escape(str(block.get("id")))}" '
        f'data-kind="{escape(kind)}" data-label="{escape(str(block.get("label") or ""))}" '
        f'data-label-zh="{escape(str(block.get("label_zh") or ""))}">'
    ]
    for primitive in block.get("primitives") or []:
        fragment = _primitive_svg(primitive, to_mm_x, to_mm_y, color)
        if fragment:
            parts.append(fragment)
    box = _block_bbox(block)
    if box is not None:
        x0, y0, x1, y1 = box
        pad = 1.6
        parts.append(
            f'<rect class="block-hit" x="{_fmt(to_mm_x(max(0.0, x0 - pad)))}" '
            f'y="{_fmt(to_mm_y(max(0.0, y0 - pad)))}" '
            f'width="{_fmt(to_mm_x(min(100.0, x1 + pad)) - to_mm_x(max(0.0, x0 - pad)))}" '
            f'height="{_fmt(to_mm_y(min(100.0, y1 + pad)) - to_mm_y(max(0.0, y0 - pad)))}" '
            f'fill="transparent" stroke="none" data-bbox="{_fmt(x0)},{_fmt(y0)},{_fmt(x1)},{_fmt(y1)}"/>'
        )
        parts.append(
            f'<rect class="block-outline" x="{_fmt(to_mm_x(max(0.0, x0 - pad)))}" '
            f'y="{_fmt(to_mm_y(max(0.0, y0 - pad)))}" '
            f'width="{_fmt(to_mm_x(min(100.0, x1 + pad)) - to_mm_x(max(0.0, x0 - pad)))}" '
            f'height="{_fmt(to_mm_y(min(100.0, y1 + pad)) - to_mm_y(max(0.0, y0 - pad)))}" '
            f'fill="none" stroke="{COLORS["selected"]}" stroke-width="0.5" stroke-dasharray="2.5 2"/>'
        )
    if show_names and block.get("show_label", True):
        parts.append(_label_svg(index, block, to_mm_x, to_mm_y))
    parts.append("</g>")
    return "".join(parts)


def scene_to_svg(scene: dict[str, Any], *, show_names: bool = False) -> str:
    """Return an editor-ready SVG for ``scene``.

    ``show_names`` adds a numbered Chinese badge at each block marker.  The
    badges are pointer-transparent so a drag always lands on the block itself.
    """
    left, top, width, height = _content_box()

    def to_mm_x(value: float) -> float:
        return left + float(value) / 100.0 * width

    def to_mm_y(value: float) -> float:
        return top + float(value) / 100.0 * height

    title_zh = str(scene.get("title_zh") or "触觉示意图")
    block_names = "、".join(
        str(block.get("label_zh") or "").strip()
        for block in scene.get("blocks") or []
        if str(block.get("label_zh") or "").strip()
    )
    description = f"{title_zh}；板面为 GF 0019 中文盲文，不是英文盲文。"
    if block_names:
        description += f"图块：{block_names}。"
    parts: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_fmt(PLATE_WIDTH)} {_fmt(PLATE_HEIGHT)}" '
        f'class="scene-svg" role="img" aria-label="{escape(title_zh)}" '
        f'data-plate-width="{_fmt(PLATE_WIDTH)}" data-plate-height="{_fmt(PLATE_HEIGHT)}" '
        f'data-content-box="{_fmt(left)},{_fmt(top)},{_fmt(width)},{_fmt(height)}">',
        f"<title>{escape(title_zh)}</title>",
        f"<desc>{escape(description)}</desc>",
        f'<rect width="{_fmt(PLATE_WIDTH)}" height="{_fmt(PLATE_HEIGHT)}" fill="#ffffff"/>',
    ]

    plate = base_plate_polygon(PLATE_WIDTH, PLATE_HEIGHT)
    parts.append(
        f'<polygon class="scene-plate" points="{_points(plate)}" fill="#fbfaf6" '
        f'stroke="{COLORS["plate"]}" stroke-width="0.7"/>'
    )
    parts.append(
        f'<rect class="scene-content-box" x="{_fmt(left)}" y="{_fmt(top)}" width="{_fmt(width)}" '
        f'height="{_fmt(height)}" fill="none" stroke="{COLORS["content"]}" stroke-width="0.4" stroke-dasharray="3 3"/>'
    )

    # Header mirrors build_scene_layout: the Chinese title and subtitle are
    # braille, not a Latin stroke font.  build_scene_layout uses title_zh for
    # the raised heading and never prints the English title, so drawing
    # "ELECTRIC CIRCUIT" here would promise ink the plate does not carry.
    title_zh = _plate_field(scene.get("title_zh") or scene.get("title") or "触觉示意图", 10)
    title_line = _braille_text(title_zh, PLATE_WIDTH - 2 * SHEET_MARGIN, max_chars=10)
    if title_line:
        parts.append(
            _braille_svg(
                title_line,
                (PLATE_WIDTH - braille.width(title_line)) / 2.0,
                SHEET_MARGIN + 2.0,
                COLORS["title"],
            )
        )
    subtitle_zh = _plate_field(scene.get("subtitle"), 16)
    subtitle_line = _braille_text(subtitle_zh, PLATE_WIDTH - 2 * SHEET_MARGIN - 4.0, max_chars=10)
    if subtitle_line:
        parts.append(
            _braille_svg(
                subtitle_line,
                (PLATE_WIDTH - braille.width(subtitle_line)) / 2.0,
                SHEET_MARGIN + 11.5,
                COLORS["subtitle"],
            )
        )

    for index, block in enumerate(scene.get("blocks") or [], start=1):
        parts.append(
            _scene_block_svg(
                index,
                block,
                show_names=show_names,
                to_mm_x=to_mm_x,
                to_mm_y=to_mm_y,
            )
        )

    qr_left = PLATE_WIDTH - SHEET_MARGIN - QR_SIZE
    qr_top = PLATE_HEIGHT - SHEET_MARGIN - QR_SIZE
    parts.append(
        f'<rect class="scene-qr" x="{_fmt(qr_left + 0.5)}" y="{_fmt(qr_top + 0.5)}" '
        f'width="{_fmt(QR_SIZE - 1.0)}" height="{_fmt(QR_SIZE - 1.0)}" fill="none" '
        f'stroke="{COLORS["qr"]}" stroke-width="0.6" stroke-dasharray="3 3"/>'
    )
    # Footer mirrors parametric._footer: the brand and each legend line are
    # braille stacked above the brand, and a line wider than the space left of
    # the QR corner is skipped instead of squeezed below the braille pitch.
    footer_x = SHEET_MARGIN + 0.5
    available = max(qr_left - footer_x - 1.0, 20.0)
    brand = _braille_text("触摸学习", available, max_chars=6)
    if brand:
        parts.append(
            _braille_svg(brand, footer_x, PLATE_HEIGHT - SHEET_MARGIN - 7.0, COLORS["subtitle"])
        )
    footer_lines = list(scene.get("footer_lines") or [])
    if scene.get("scale_note") and scene["scale_note"] not in footer_lines:
        footer_lines.insert(0, scene["scale_note"])
    valid = [
        line
        for line in (
            _braille_text(_plate_field(str(text), 28), available, truncate=False)
            for text in footer_lines[:3]
        )
        if line
    ]
    step = braille.height("中") + 1.8
    baseline = PLATE_HEIGHT - SHEET_MARGIN - 15.5
    for index, line in enumerate(valid):
        parts.append(
            _braille_svg(
                line,
                footer_x,
                baseline - (len(valid) - 1 - index) * step,
                COLORS["subtitle"],
            )
        )

    parts.append("</svg>")
    return "\n".join(parts) + "\n"
