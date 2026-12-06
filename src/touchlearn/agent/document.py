"""Deterministic Chinese-braille document typesetting.

The scene engine draws diagrams: it reserves a fixed title band, places a
handful of labels next to shapes and wraps a label at most twice.  That is the
wrong tool for prose.  When a teacher asks for a page of text, an exam paper
or a textbook paragraph, the plate needs a document model:

* one cell grid shared by every line, so the left edge is straight;
* wrapping at word boundaries to the exact number of cells the sheet holds;
* a 2-cell first-line indent for every paragraph (GF 0019 layout convention);
* a 12 mm line pitch, inside the 10-15 mm band published for GB/T 39758 /
  ISO 17049 and airier than the 10 mm lower bound used by scene labels;
* pagination with a running header, page number, QR zone and footer rule;
* a deterministic text sanitiser, because a model may emit a percent sign or
  an ASCII bracket that the checked braille tables do not carry.

An LLM may decide *what* the document says; this module alone decides where
every cell goes.  Nothing here guesses a reading: unsupported characters are
substituted or dropped with an explicit record, never encoded as a made-up
dot pattern.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Sequence

from .. import cnbraille, tactile_braille
from ..paper import choose_paper, parse_paper, paper_size
from .parametric import _footer, _qr_zone

DOCUMENT_VERSION = 1
MAX_BLOCKS = 600
MAX_CHARS = 80000
MAX_FIGURES = 30

MARGIN_MM = 6.0
CELL_PITCH_MM = cnbraille.CELL_SPACING_MM
CELL_HEIGHT_MM = cnbraille.CELL_HEIGHT_MM
# GB/T 39758-2021 / ISO 17049:2013 publish a 10-15 mm line pitch.  The old
# scene engine stacked labels at 8.6 mm, which is below that band and is the
# direct cause of the "lines are too close" report.  12 mm is mid-band and
# leaves 5.2 mm of clear space between two 6.8 mm rows.
LINE_PITCH_MM = 12.0
INDENT_CELLS = 2
# Title and subtitle are two braille rows on page one.  A 3.2 mm gap on top of
# the 6.8 mm cell height puts their baselines exactly 10 mm apart, the lower
# bound of the 10-15 mm line pitch in GB/T 39758-2021 / ISO 17049:2013.  A
# 2.0 mm gap would have stacked them 8.8 mm apart.
HEADER_GAP_MM = 3.2
RULE_AFTER_HEADER_MM = 3.0
BODY_GAP_MM = 4.0
FOOTER_RESERVE_MM = 44.0
RULE_WIDTH_MM = 1.0

# A figure sits between two braille blocks.  It is never taller than the
# content width: a narrow column would force the 0-100 scene into a tall
# portrait box, which distorts a circuit and makes it unreadable by touch.
FIGURE_MIN_HEIGHT_MM = 40.0
FIGURE_MAX_HEIGHT_MM = 160.0
FIGURE_DEFAULT_HEIGHT_MM = 80.0
FIGURE_GAP_MM = 2.0
# The caption is a braille row, and an in-figure label can sit on the bottom
# edge of the drawing box.  A 3.2 mm gap on top of the 6.8 mm cell height keeps
# caption and label at least 10 mm apart, the standard line-pitch lower bound.
FIGURE_CAPTION_GAP_MM = 3.2
# The first body row after a figure is also a braille row.  The trailing gap
# must likewise reach 10 mm from the last caption row, not the generic 2 mm
# decorative gap.  The old 2 mm left the two rows 8.8 mm apart.
FIGURE_AFTER_MM = 3.2

BLOCK_TYPES = {
    "heading",
    "paragraph",
    "question",
    "option",
    "note",
    "figure",
    "blank",
    "page_break",
}
TYPE_ALIASES = {
    "title": "heading",
    "subtitle": "heading",
    "head": "heading",
    "section": "heading",
    "text": "paragraph",
    "body": "paragraph",
    "prose": "paragraph",
    "item": "question",
    "exercise": "question",
    "choice": "option",
    "answer": "option",
    "figure": "figure",
    "image": "figure",
    "diagram": "figure",
    "graphic": "figure",
    "fig": "figure",
    "illustration": "figure",
    "scene": "figure",
    "spacer": "blank",
    "gap": "blank",
    "empty": "blank",
    "pagebreak": "page_break",
    "page-break": "page_break",
    "new_page": "page_break",
}

_HEADING_RE = re.compile(
    r"^(?:[一二三四五六七八九十百]+[、.．]|第[一二三四五六七八九十百]+[章节部分单元篇]|"
    r"[（(]?[一二三四五六七八九十]+[）)]|[0-9]+[、.．]\s*[^\d\s])"
)


class DocumentError(ValueError):
    """Raised when a document cannot be typeset without guessing."""


# ---------------------------------------------------------------------------
# Text sanitising
# ---------------------------------------------------------------------------

# Characters the checked GB/T 18028 operator table does not carry but that a
# model may still write.  Only symbols with a fixed Chinese reading are
# substituted; anything else is dropped and reported.
_SYMBOL_WORDS: dict[str, str] = {
    "%": "百分之",
    "℃": "摄氏度",
    "°": "度",
    "~": "至",
    "～": "至",
    "&": "和",
    "→": "到",
    "←": "从",
    "↑": "上",
    "↓": "下",
    "⇒": "推出",
    "⇔": "等价于",
    "∈": "属于",
    "∉": "不属于",
    "∪": "并",
    "∩": "交",
    "⊂": "包含于",
    "⊆": "包含于",
    "√": "根号",
    "∝": "正比于",
    "∞": "无穷",
    "∠": "角",
    "△": "三角形",
    "□": "正方形",
    "○": "圆",
    "²": "的平方",
    "³": "的立方",
    # Greek letters appear in physics and maths but are not in the checked
    # GB/T 18028 operator table.  Spelling the name keeps the formula readable
    # instead of dropping the variable as an unknown symbol.
    "α": "阿尔法",
    "β": "贝塔",
    "γ": "伽马",
    "δ": "德尔塔",
    "ε": "艾普西龙",
    "ζ": "泽塔",
    "η": "伊塔",
    "θ": "西塔",
    "ι": "约塔",
    "κ": "卡帕",
    "λ": "兰姆达",
    "μ": "缪",
    "µ": "缪",
    "ν": "纽",
    "ξ": "克西",
    "ο": "奥密克戎",
    "π": "派",
    "ρ": "柔",
    "σ": "西格玛",
    "τ": "陶",
    "υ": "宇普西龙",
    "φ": "斐",
    "χ": "希",
    "ψ": "普西",
    "ω": "欧米伽",
    "Γ": "伽马",
    "Δ": "德尔塔",
    "Θ": "西塔",
    "Λ": "兰姆达",
    "Ξ": "克西",
    "Π": "派",
    "Σ": "西格玛",
    "Υ": "宇普西龙",
    "Φ": "斐",
    "Ψ": "普西",
    "Ω": "欧米伽",
    "•": "·",
    "●": "·",
    "▪": "·",
    "■": "·",
    "◦": "·",
    "–": "—",
}

_FULLWIDTH_MATH = {
    "＋": "+",
    "－": "-",
    "＝": "=",
    "／": "/",
    "＊": "*",
    "％": "%",
    "＜": "<",
    "＞": ">",
    "．": ".",
}

_ASCII_PUNCT = {
    ",": "，",
    ";": "；",
    ":": "：",
    "?": "？",
    "!": "！",
    "(": "（",
    ")": "）",
    "[": "【",
    "]": "】",
    "{": "（",
    "}": "）",
}

_SUPPORTED_PUNCT = set(cnbraille.PUNCTUATION_CELLS) | set(cnbraille.MULTI_PUNCTUATION)
_MATH_CHARS = set(
    "0123456789"
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "+-−×*÷/=≠≈><≥≤±.·"
)
_QUOTE_PAIRS = {'"': ("“", "”"), "'": ("‘", "’")}
_THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_CN_DIGITS = "零一二三四五六七八九"
_CN_UNITS = ("", "十", "百", "千")


def _int_to_chinese(value: int) -> str:
    """Spell a 0..9999 integer the way it is read aloud (60 -> 六十)."""
    if value < 0:
        return "负" + _int_to_chinese(-value)
    if value == 0:
        return "零"
    if value >= 10000:
        return str(value)
    text = ""
    zero_pending = False
    for position in range(3, -1, -1):
        digit = (value // (10 ** position)) % 10
        if digit == 0:
            if text:
                zero_pending = True
            continue
        if zero_pending:
            text += "零"
            zero_pending = False
        text += _CN_DIGITS[digit] + _CN_UNITS[position]
    # 10-19 are read "十/十一", never "一十/一十一".
    if text.startswith("一十"):
        text = text[1:]
    return text


def _percent_word(match: re.Match[str]) -> str:
    value = match.group(1)
    if "." in value:
        return "百分之" + value
    number = int(value)
    return "百分之" + _int_to_chinese(number)
_CELSIUS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*℃")
_POWER_RE = re.compile(r"\^([23]|[0-9]+|[A-Za-z]+)")
_ABS_RE = re.compile(r"\|([^|\n]{1,24})\|")
_LATIN_RUN_RE = re.compile(r"[A-Za-z]+")
_STANDALONE_DOT_RE = re.compile(r"(?<!\d)\.(?!\d)")
# An option label or a question number uses a dot as its separator.  The
# generic full-stop rule must not turn "A. -3" into "A。-3" or "1.题目" into
# "1。题目", so the label dot is rewritten before the punctuation pass.
_OPTION_LABEL_DOT_RE = re.compile(r"(?m)^[ \t]*([A-D])[.．](?![A-Za-z])[ \t]*")
_QUESTION_NUMBER_DOT_RE = re.compile(r"(?m)^[ \t]*(\d{1,3})[.．](?!\d)[ \t]*")
# Zero-width and soft-hyphen characters come from PDF/DOCX copy-paste.  They
# carry no reading and must disappear without being reported as unsupported.
_INVISIBLE_CHARS = frozenset("\u200b\u200c\u200d\u2060\ufeff\u00ad")


def _count(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _alternate(text: str, mark: str, left: str, right: str) -> str:
    out: list[str] = []
    opening = True
    for character in text:
        if character == mark:
            out.append(left if opening else right)
            opening = not opening
        else:
            out.append(character)
    return "".join(out)


def sanitize_text(text: str) -> tuple[str, dict[str, int], dict[str, int]]:
    """Map arbitrary model/extracted text onto the checked braille tables.

    Returns ``(clean, substitutions, dropped)``.  Substitutions are recorded by
    the source symbol, drops by the character, so the UI can show exactly what
    changed before the user prints.  A Chinese character outside the bundled
    GB2312 reading table is dropped here rather than raising halfway through a
    multi-page build; the caller still surfaces the count.
    """
    substitutions: dict[str, int] = {}
    dropped: dict[str, int] = {}

    value = str(text or "")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\u3000", " ").replace("\u00a0", " ").replace("\t", " ")
    value = "".join(
        character
        for character in value
        if character in {"\n", " "}
        or (
            character not in _INVISIBLE_CHARS
            and not (ord(character) < 32 or 0x7F <= ord(character) < 0xA0)
        )
    )
    # Full-width digits and letters first, so "６０" becomes "60".  Full-width
    # punctuation is a real braille cell and is left alone; folding it to ASCII
    # and back would only add noise to the substitution record.
    value = "".join(
        chr(ord(character) - 0xFEE0)
        if 0xFF10 <= ord(character) <= 0xFF19
        or 0xFF21 <= ord(character) <= 0xFF3A
        or 0xFF41 <= ord(character) <= 0xFF5A
        else character
        for character in value
    )

    def substitute(pattern: re.Pattern[str], replacement: Any, label: str) -> None:
        nonlocal value
        result, count = pattern.subn(replacement, value)
        if count:
            substitutions[label] = substitutions.get(label, 0) + count
            value = result

    for mark, replacement in _FULLWIDTH_MATH.items():
        if mark in value:
            substitutions[mark] = substitutions.get(mark, 0) + value.count(mark)
            value = value.replace(mark, replacement)

    # Preserve the option/question separator before the full-stop pass.
    substitute(_OPTION_LABEL_DOT_RE, r"\1、", "选项编号点")
    substitute(_QUESTION_NUMBER_DOT_RE, r"\1、", "题号点")

    substitute(_THOUSANDS_RE, "", "千分位逗号")
    substitute(_PERCENT_RE, _percent_word, "%")
    substitute(_CELSIUS_RE, r"\1摄氏度", "℃")
    substitute(_POWER_RE, lambda match: {"2": "的平方", "3": "的立方"}.get(match.group(1), f"的{match.group(1)}次方"), "^")
    substitute(_ABS_RE, r"\1的绝对值", "|…|")
    substitute(re.compile(r"\.{3,}|…{2,}"), "……", "...")
    substitute(re.compile(r"-{2,}"), "——", "--")
    # A full stop at the end of a sentence is a Chinese period.  A dot between
    # two digits is a decimal point and stays part of the maths run.
    substitute(_STANDALONE_DOT_RE, "。", ".")

    # Prime marks read differently by context: after a number they are minutes
    # and seconds, after a letter they mark a differentiated variable, so
    # "30′" is 三十分 and "P′" is P 撇.  A bare ASCII apostrophe after a letter
    # follows the same rule, e.g. "P'".
    substitute(re.compile(r"(?<=[0-9])\s*′"), "分", "′")
    substitute(re.compile(r"(?<=[0-9])\s*″"), "秒", "″")
    substitute(re.compile(r"(?<=[A-Za-z])''"), "两撇", "''")
    substitute(re.compile(r"(?<=[A-Za-z])'"), "撇", "'")
    substitute(re.compile(r"(?<=[A-Za-z])′"), "撇", "′")
    substitute(re.compile(r"(?<=[A-Za-z])″"), "两撇", "″")
    substitute(re.compile(r"′"), "撇", "′")
    substitute(re.compile(r"″"), "两撇", "″")

    for symbol, word in _SYMBOL_WORDS.items():
        if symbol in value:
            substitutions[symbol] = substitutions.get(symbol, 0) + value.count(symbol)
            value = value.replace(symbol, word)

    for mark, replacement in _ASCII_PUNCT.items():
        if mark in value:
            substitutions[mark] = substitutions.get(mark, 0) + value.count(mark)
            value = value.replace(mark, replacement)

    for mark, (left, right) in _QUOTE_PAIRS.items():
        if mark in value:
            substitutions[mark] = substitutions.get(mark, 0) + value.count(mark)
            value = _alternate(value, mark, left, right)

    # The checked letter table has no mixed-case run; GB/T 18028 writes a
    # capital-letter sign before the letters, so normalising the run to upper
    # case is deterministic and keeps the word readable.
    def _upper(match: re.Match[str]) -> str:
        run = match.group(0)
        if run.isupper() or run.islower():
            return run
        substitutions["英文大小写混写"] = substitutions.get("英文大小写混写", 0) + 1
        return run.upper()

    value = _LATIN_RUN_RE.sub(_upper, value)

    table = cnbraille.pinyin_table()
    kept: list[str] = []
    for character in value:
        if character in {"\n", " "}:
            kept.append(character)
            continue
        if "\u4e00" <= character <= "\u9fff":
            if character in table:
                kept.append(character)
            else:
                _count(dropped, character)
            continue
        if character in _SUPPORTED_PUNCT:
            kept.append(character)
            continue
        if character in _MATH_CHARS:
            kept.append(character)
            continue
        _count(dropped, character)

    value = "".join(kept)
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r" *\n *", "\n", value)
    value = re.sub(r"([，。、；：？！）】》”’]) +", r"\1", value)
    value = value.strip()
    return value, substitutions, dropped


def _clean_title(value: Any) -> str:
    text, _, _ = sanitize_text(str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:60]


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def _join_lines(lines: Sequence[str]) -> str:
    """Join wrapped source lines without inserting a space inside Chinese."""
    out = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if not out:
            out = line
            continue
        previous = out[-1]
        following = line[0]
        if "\u4e00" <= previous <= "\u9fff" or "\u4e00" <= following <= "\u9fff":
            out += line
        else:
            out += " " + line
    return out


def _looks_heading(text: str) -> bool:
    value = text.strip()
    if not value or len(value) > 36:
        return False
    if value[-1] in "，。；：、,.;:":
        return False
    return bool(_HEADING_RE.match(value))


_QUESTION_LINE_RE = re.compile(r"^\s*\d{1,3}\s*[、.．)）]\s*\S")
_OPTION_LINE_RE = re.compile(r"^\s*[A-DＡ-Ｄa-d]\s*[、.．)）]\s*\S")
_INLINE_OPTION_RE = re.compile(r"(?=[A-DＡ-Ｄ][、.．)）])")
# A figure marker on its own line, e.g. "[[图]]" or "【图1】".  It lets the
# plain-text editor keep figure position without a block editor: the teacher
# writes the question, puts a marker under it, and the diagram is typeset
# exactly there.
_FIGURE_MARKER_RE = re.compile(r"^\s*[\[【]{1,2}\s*图\s*(?:\d{1,2})?\s*[\]】]{1,2}\s*$")
_FIGURE_SOURCES = ("scene", "circuit", "roadmap")


def _split_option_line(line: str) -> list[str]:
    """Split "A、-3  B、0  C、1" into one block per option."""
    parts = [part.strip() for part in _INLINE_OPTION_RE.split(line) if part.strip()]
    return parts if len(parts) > 1 else [line]


def _blocks_from_plain(text: str) -> list[dict[str, Any]]:
    """Split plain text into blocks, honouring question and option prefixes.

    A PDF or a pasted worksheet often puts one question and its options on
    consecutive single-spaced lines.  Splitting only on blank lines would fuse
    them into one long label, so a line that starts a question or an option
    always opens a new block.  Lines that do not start a structure stay joined,
    which keeps hard-wrapped prose together.
    """
    blocks: list[dict[str, Any]] = []
    chunks = [chunk for chunk in re.split(r"\n\s*\n", text) if chunk.strip()]
    for index, chunk in enumerate(chunks):
        lines = [line.strip() for line in chunk.split("\n") if line.strip()]
        if not lines:
            continue
        if len(lines) == 1 and _FIGURE_MARKER_RE.match(lines[0]):
            blocks.append({"type": "figure", "text": ""})
        elif len(lines) == 1 and _QUESTION_LINE_RE.match(lines[0]):
            # A numbered item is a question before it is a heading: "1、..."
            # matches both patterns, and the block must survive a plain-text
            # round trip with the same type.
            blocks.append({"type": "question", "text": lines[0]})
        elif len(lines) == 1 and _OPTION_LINE_RE.match(lines[0]):
            blocks.append({"type": "option", "text": lines[0]})
        elif len(lines) == 1 and _looks_heading(lines[0]):
            blocks.append({"type": "heading", "text": lines[0]})
        else:
            pending: list[str] = []

            def flush() -> None:
                if pending:
                    blocks.append({"type": "paragraph", "text": _join_lines(pending)})
                    pending.clear()

            for position, line in enumerate(lines):
                if _FIGURE_MARKER_RE.match(line):
                    flush()
                    blocks.append({"type": "figure", "text": ""})
                elif _QUESTION_LINE_RE.match(line):
                    flush()
                    blocks.append({"type": "question", "text": line})
                elif _OPTION_LINE_RE.match(line):
                    flush()
                    for part in _split_option_line(line):
                        blocks.append({"type": "option", "text": part})
                elif _looks_heading(line):
                    # A section heading such as "一、口算" is its own block even
                    # when the source glued it to the preceding line; joining it
                    # into a paragraph would run the heading and body together.
                    flush()
                    blocks.append({"type": "heading", "text": line})
                else:
                    pending.append(line)
            flush()
        if index + 1 < len(chunks):
            blocks.append({"type": "blank", "text": ""})
    return blocks


_QUESTION_PREFIX_RE = re.compile(r"^\s*(?:\d+\s*[、.．)]|[A-Za-z]\s*[、.．)])")


def _figure_height(value: Any) -> float:
    try:
        height = float(value)
    except (TypeError, ValueError):
        height = FIGURE_DEFAULT_HEIGHT_MM
    return round(min(FIGURE_MAX_HEIGHT_MM, max(FIGURE_MIN_HEIGHT_MM, height)), 1)


def _as_figure_item(value: Any) -> dict[str, Any]:
    """Accept a wrapped figure block or a bare scene/circuit object."""
    if not isinstance(value, dict):
        raise DocumentError("图形必须是 JSON 对象。")
    if any(key in value for key in (*_FIGURE_SOURCES, "template")):
        return value
    if "blocks" in value:
        return {"scene": value}
    if "components" in value or "nets" in value:
        return {"circuit": value}
    return {"scene": value}


def _normalize_figure(item: dict[str, Any], *, sanitize: bool = True) -> tuple[dict[str, Any], list[str]]:
    """Turn one figure block into a confirmed, normalised scene.

    A figure is a scene JSON, a circuit (converted by the deterministic circuit
    compiler), a roadmap, or a scene template id.  A photograph or a raster
    image is refused rather than drawn as a grey blob a reader cannot
    interpret: the vision step that turns a photo into structure is a separate
    stage, and this module only typesets structure it already trusts.
    """
    from .scene import (
        SceneError,
        circuit_to_scene,
        normalize_circuit,
        normalize_roadmap,
        normalize_scene,
        scene_templates,
    )

    caption_raw = str(item.get("text") or item.get("caption") or "")
    if sanitize:
        caption_raw, _, _ = sanitize_text(caption_raw)
    caption = re.sub(r"\s+", " ", caption_raw).strip()[:60]
    fallback = caption[:32] or "示意图"

    source: dict[str, Any] | None = None
    kind = ""
    for key in _FIGURE_SOURCES:
        value = item.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as error:
                raise DocumentError(f"图形 {key} 不是合法 JSON：{error.msg}") from error
        if isinstance(value, dict):
            source = value
            kind = key
            break
    if source is None and item.get("template"):
        wanted = str(item["template"])
        for entry in scene_templates():
            if entry["id"] == wanted:
                if isinstance(entry.get("circuit"), dict):
                    source = entry["circuit"]
                    kind = "circuit"
                else:
                    source = entry.get("scene")
                    kind = "scene"
                break
        if source is None:
            raise DocumentError(f"没有图形模板“{wanted}”。")
    if source is None:
        if item.get("image") or item.get("src"):
            raise DocumentError(
                "暂不支持直接插入图片：请提供可触摸的 scene 或 circuit JSON；照片需要先转成结构再排版。"
            )
        raise DocumentError("图形块缺少 scene、circuit、roadmap 或 template 字段。")

    try:
        if kind == "circuit":
            circuit, figure_warnings = normalize_circuit(source)
            scene, scene_warnings = normalize_scene(circuit_to_scene(circuit), fallback_title=fallback)
            figure_warnings.extend(scene_warnings)
        elif kind == "roadmap":
            scene, figure_warnings = normalize_roadmap(source, fallback_title=fallback)
        else:
            scene, figure_warnings = normalize_scene(source, fallback_title=fallback)
    except (SceneError, ValueError) as error:
        raise DocumentError(f"图形无法排版：{error}") from error

    return (
        {
            "type": "figure",
            "text": caption,
            "scene": scene,
            "height_mm": _figure_height(item.get("height_mm")),
            "source": kind,
        },
        figure_warnings,
    )


def _bind_figure(item: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    """Normalise a figure, passing an already-confirmed scene through."""
    if isinstance(item.get("scene"), dict) and isinstance(item.get("height_mm"), (int, float)):
        return {
            "type": "figure",
            "text": str(item.get("text") or ""),
            "scene": item["scene"],
            "height_mm": _figure_height(item["height_mm"]),
            "source": str(item.get("source") or ""),
        }
    figure, figure_warnings = _normalize_figure(item)
    warnings.extend(figure_warnings)
    return figure


def _inject_figures(
    blocks: list[dict[str, Any]],
    figures: Sequence[Any] | None,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """Bind provided figures to the “图” markers in the plain-text body.

    Markers keep the author's position; extra figures go to the end in their
    given order, and a marker with no figure is dropped with a warning instead
    of becoming a paragraph of square brackets.
    """
    pending = [_as_figure_item(item) for item in (figures or [])]
    out: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "figure" and "scene" not in block:
            if not pending:
                warnings.append("正文里有“图”标记，但没有对应的图形；该标记已跳过。")
                continue
            out.append(_bind_figure(pending.pop(0), warnings))
            continue
        out.append(block)
    for extra in pending:
        out.append(_bind_figure(extra, warnings))
        warnings.append("图形多于正文中的“图”标记，已按顺序追加到文末。")
    return out


def normalize_document(
    raw: Any,
    *,
    fallback_title: str = "",
    sanitize: bool = True,
    figures: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Normalise a model document spec, plain string or block list.

    The result is deterministic: block types, question numbers, option labels
    and sanitised text are fixed here, and both the preview and the build use
    the same structure.  ``figures`` fills the “图” markers in a plain-text
    body; a structured block list carries its figures inline instead.
    """
    if isinstance(raw, dict) and raw.get("sanitized") is True and not sanitize:
        spec = {
            "version": DOCUMENT_VERSION,
            "sanitized": True,
            "title": _clean_title(raw.get("title") or fallback_title),
            "subtitle": _clean_title(raw.get("subtitle") or ""),
            "blocks": [],
            "cleaning": dict(raw.get("cleaning") or {}),
            "warnings": list(raw.get("warnings") or []),
            "source": str(raw.get("source") or "")[:400],
        }
        for block in raw.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            entry: dict[str, Any] = {
                "type": str(block.get("type") or "paragraph"),
                "text": str(block.get("text") or ""),
            }
            if entry["type"] == "figure":
                # A confirmed spec already holds a normalised scene.  Copying
                # it verbatim is what lets a rebuild reproduce every dot; a
                # second normalization pass could silently renumber blocks.
                if not isinstance(block.get("scene"), dict):
                    spec["warnings"].append("有一个图形块缺少场景数据，已跳过。")
                    continue
                entry["scene"] = block["scene"]
                entry["height_mm"] = _figure_height(block.get("height_mm"))
                entry["source"] = str(block.get("source") or "")
            spec["blocks"].append(entry)
        if figures:
            # A confirmed spec may predate the figures the user has just added.
            # Appending them here keeps "add a diagram to an analysed body"
            # working without re-parsing (and re-sanitising) the text.
            spec["blocks"] = _inject_figures(spec["blocks"], figures, spec["warnings"])
        return spec

    substitutions: dict[str, int] = {}
    dropped: dict[str, int] = {}
    warnings: list[str] = []
    title_raw = ""
    subtitle_raw = ""
    source = ""
    raw_blocks: list[Any] = []

    if isinstance(raw, str):
        # Split the raw text before sanitising.  Option labels and question
        # numbers are detected on the source punctuation ("A." / "1."); if the
        # text were sanitised first, the full-stop pass would rewrite those
        # separators and every option would fuse into one block.
        plain_blocks = _blocks_from_plain(raw)
        blocks = []
        for item in plain_blocks:
            block_type = str(item.get("type") or "paragraph")
            if block_type == "figure":
                blocks.append(item)
                continue
            text = str(item.get("text") or "")
            if sanitize:
                text, sub_i, drop_i = sanitize_text(text)
                for key, count in sub_i.items():
                    substitutions[key] = substitutions.get(key, 0) + count
                for key, count in drop_i.items():
                    dropped[key] = dropped.get(key, 0) + count
            if block_type == "blank":
                blocks.append({"type": "blank", "text": ""})
                continue
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                blocks.append({"type": block_type, "text": text})
        blocks = _inject_figures(blocks, figures, warnings)
        title = _clean_title(fallback_title)
        subtitle = ""
    elif isinstance(raw, dict):
        title_raw = str(raw.get("title") or "")
        subtitle_raw = str(raw.get("subtitle") or "")
        source = str(raw.get("source") or "")
        blocks_value = raw.get("blocks")
        if isinstance(blocks_value, list) and blocks_value:
            raw_blocks = blocks_value
        else:
            body = str(raw.get("text") or "")
            if body.strip():
                # A bare text body is split with the same structural rules as a
                # plain string, so a page transcribed by the vision model keeps
                # its question and option boundaries.
                raw_blocks = _blocks_from_plain(body)
            else:
                raw_blocks = []
    elif isinstance(raw, list):
        raw_blocks = raw
    else:
        raise DocumentError("文档内容必须是 JSON 对象、文本或段落数组。")

    if not isinstance(raw, str):
        blocks = []
        question_counter = 0
        option_index = 0
        for item in raw_blocks:
            if isinstance(item, str):
                item = {"type": "paragraph", "text": item}
            if not isinstance(item, dict):
                continue
            block_type = str(item.get("type") or "paragraph").strip().lower()
            block_type = TYPE_ALIASES.get(block_type, block_type)
            if block_type not in BLOCK_TYPES:
                block_type = "paragraph"
            if block_type == "figure":
                if isinstance(item.get("scene"), dict) and isinstance(item.get("height_mm"), (int, float)):
                    # Injected by _inject_figures or carried from a confirmed
                    # spec: the scene is already normalised.
                    blocks.append(
                        {
                            "type": "figure",
                            "text": str(item.get("text") or ""),
                            "scene": item["scene"],
                            "height_mm": _figure_height(item.get("height_mm")),
                            "source": str(item.get("source") or ""),
                        }
                    )
                else:
                    figure, figure_warnings = _normalize_figure(item, sanitize=sanitize)
                    blocks.append(figure)
                    warnings.extend(figure_warnings)
                continue
            text = str(item.get("text") or "")
            if sanitize:
                text, sub_i, drop_i = sanitize_text(text)
                for key, count in sub_i.items():
                    substitutions[key] = substitutions.get(key, 0) + count
                for key, count in drop_i.items():
                    dropped[key] = dropped.get(key, 0) + count
            if block_type == "blank":
                blocks.append({"type": "blank", "text": ""})
                continue
            if block_type == "page_break":
                blocks.append({"type": "page_break", "text": ""})
                continue
            text = re.sub(r"\s+", " ", text).strip()
            if not text:
                continue
            if block_type == "question":
                option_index = 0
                if not _QUESTION_PREFIX_RE.match(text):
                    number = item.get("number")
                    if isinstance(number, (int, float)):
                        question_counter = int(number)
                    else:
                        question_counter += 1
                    text = f"{question_counter}、{text}"
            elif block_type == "option":
                option_index += 1
                label = str(item.get("label") or "").strip()
                if not label:
                    label = chr(ord("A") + min(option_index - 1, 25))
                if not _QUESTION_PREFIX_RE.match(text):
                    text = f"{label}、{text}"
            blocks.append({"type": block_type, "text": text})
        title = _clean_title(title_raw or fallback_title)
        subtitle = _clean_title(subtitle_raw)

    if len(blocks) > MAX_BLOCKS:
        blocks = blocks[:MAX_BLOCKS]
        warnings.append(f"文档超过 {MAX_BLOCKS} 个段落，已截断；请拆分文件后分批打印。")

    figure_count = sum(1 for block in blocks if block.get("type") == "figure")
    if figure_count > MAX_FIGURES:
        raise DocumentError(
            f"一份文档最多 {MAX_FIGURES} 张图形，当前 {figure_count} 张；请拆分文件后分批打印。"
        )

    total_chars = sum(len(block["text"]) for block in blocks)
    if total_chars > MAX_CHARS:
        raise DocumentError(
            f"正文约 {total_chars} 字，超过单次 {MAX_CHARS} 字的排版上限。请按章节拆分文件，分次打印。"
        )

    if not blocks:
        raise DocumentError("没有可排版的正文。请粘贴文字或上传含文字的 PDF/TXT/DOCX。")

    return {
        "version": DOCUMENT_VERSION,
        "sanitized": True,
        "title": title or "盲文文档",
        "subtitle": subtitle,
        "blocks": blocks,
        "cleaning": {"substitutions": substitutions, "dropped": dropped},
        "warnings": warnings,
        "source": source[:400],
    }


def document_plain_text(spec: dict[str, Any]) -> str:
    """Editable plain-text view, with one blank line between blocks.

    A figure becomes a ``[[图]]`` marker so the text stays the editable source
    of truth: moving the marker moves the diagram, and a round trip through
    the textarea does not silently drop it.
    """
    parts: list[str] = []
    for block in spec.get("blocks") or []:
        if block.get("type") == "figure":
            parts.append("[[图]]")
            continue
        text = str(block.get("text") or "")
        if block.get("type") == "blank":
            text = ""
        parts.append(text)
    return "\n\n".join(parts).strip()


# ---------------------------------------------------------------------------
# Wrapping and pagination
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TextLine:
    text: str
    indent: int = 0
    kind: str = "body"
    # A figure carries its own scene and physical height; every other line is
    # one 12 mm braille row.  ``height_mm`` is the drawing height only; the
    # caption row and the gaps are added by ``_line_height``.
    height_mm: float = LINE_PITCH_MM
    scene: dict[str, Any] | None = None
    caption: str = ""
    # A caption longer than one braille row is wrapped, not cut: the reader
    # loses the end of the sentence otherwise.  ``_flow`` fills this with the
    # wrapped rows so pagination and drawing agree on the real height.
    caption_lines: tuple[str, ...] = ()
    figure_id: str = ""
    # Lines that must never be split across plates (a heading, question or
    # option) share a positive group id; 0 marks a splittable paragraph or a
    # blank.  Pagination uses it to move a whole headed block, not its tail.
    group: int = 0

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"text": self.text, "indent": self.indent, "kind": self.kind}
        if self.kind == "figure":
            data.update(
                {
                    "figure_id": self.figure_id,
                    "caption": self.caption,
                    "height_mm": self.height_mm,
                    "blocks": len((self.scene or {}).get("blocks") or []),
                }
            )
        return data


@dataclass
class Page:
    index: int
    lines: list[TextLine]
    cells_per_line: int
    body_top_mm: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index + 1,
            "line_count": len(self.lines),
            "cells_per_line": self.cells_per_line,
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass
class TypesetResult:
    pages: list[Page]
    paper: str
    width_mm: float
    height_mm: float
    cells_per_line: int
    lines_first_page: int
    lines_other_page: int
    line_pitch_mm: float
    warnings: list[str] = field(default_factory=list)

    def stats(self) -> dict[str, Any]:
        return {
            "paper": self.paper,
            "canvas_mm": [self.width_mm, self.height_mm],
            "cells_per_line": self.cells_per_line,
            "lines_first_page": self.lines_first_page,
            "lines_other_page": self.lines_other_page,
            "line_pitch_mm": self.line_pitch_mm,
            "cell_pitch_mm": CELL_PITCH_MM,
            "pages": len(self.pages),
            "lines": sum(len(page.lines) for page in self.pages),
            "figures": sum(
                1 for page in self.pages for line in page.lines if line.kind == "figure"
            ),
            "cells": sum(
                cnbraille.cell_count(line.text) + line.indent
                for page in self.pages
                for line in page.lines
                if line.text
            ),
        }


def _line_height(line: TextLine) -> float:
    """Physical height of one flow item, gap included."""
    if line.kind == "figure":
        rows = len(line.caption_lines) or (1 if line.caption else 0)
        caption_height = 0.0
        if rows:
            # The last caption row only needs one cell height; extra rows are
            # full 12 mm braille pitches so the reader can separate them.
            caption_height = FIGURE_CAPTION_GAP_MM + (rows - 1) * LINE_PITCH_MM + CELL_HEIGHT_MM
        return FIGURE_GAP_MM + line.height_mm + caption_height + FIGURE_AFTER_MM
    return LINE_PITCH_MM


def _caption_height(line: TextLine) -> float:
    """Height of the braille caption rows under one figure."""
    rows = len(line.caption_lines) or (1 if line.caption else 0)
    if not rows:
        return 0.0
    return FIGURE_CAPTION_GAP_MM + (rows - 1) * LINE_PITCH_MM + CELL_HEIGHT_MM


def _fit_figures(
    flow: Sequence[TextLine],
    budget: float,
    paper: str,
    warnings: list[str],
) -> list[TextLine]:
    """Scale a figure down when it is taller than one sheet's body.

    Braille dot size and line pitch are fixed, so a drawing that does not fit
    the body height cannot be squeezed by the paginator.  Refusing the whole
    document for a custom sheet is the wrong answer: shrink the drawing itself
    to the largest height that still fits, and tell the reader why.  The
    minimum height stays at ``FIGURE_MIN_HEIGHT_MM`` so the shape keeps its
    topology; only if even that does not fit does pagination report a larger
    sheet as the fix.
    """
    fitted: list[TextLine] = []
    for line in flow:
        if line.kind != "figure" or _line_height(line) <= budget + 1e-6:
            fitted.append(line)
            continue
        room = budget - FIGURE_GAP_MM - FIGURE_AFTER_MM - _caption_height(line)
        height = max(FIGURE_MIN_HEIGHT_MM, math.floor(room * 10.0 + 1e-9) / 10.0)
        height = min(height, line.height_mm)
        if height < line.height_mm - 1e-6:
            label = line.caption or line.figure_id or "图形"
            warnings.append(
                f"{paper} 单页可用高度 {budget:.0f} mm，{label} 原高 "
                f"{line.height_mm:.0f} mm，已缩到 {height:.0f} mm 排入；"
                "需要保持原尺寸请改用 A5 或更大的纸张。"
            )
            fitted.append(replace(line, height_mm=height))
        else:
            fitted.append(line)
    return fitted


def _body_budget(capacity: int) -> float:
    """Millimetres available to a page that holds ``capacity`` text lines.

    The last row only needs one cell height, not a full pitch, so text-only
    documents keep exactly the capacity the integer paginator allowed.
    """
    if capacity <= 0:
        return 0.0
    return (capacity - 1) * LINE_PITCH_MM + CELL_HEIGHT_MM


def cell_capacity(width_mm: float, margin_mm: float = MARGIN_MM) -> int:
    usable = width_mm - 2.0 * margin_mm
    return max(1, int((usable - cnbraille.CELL_WIDTH_MM) // CELL_PITCH_MM) + 1)


def _header_layout(height_mm: float, page_index: int, has_subtitle: bool) -> tuple[float, float, int]:
    """Return (rule_y, body_top, capacity) for one page."""
    title_bottom = MARGIN_MM + CELL_HEIGHT_MM
    if has_subtitle and page_index == 0:
        subtitle_top = title_bottom + HEADER_GAP_MM
        header_bottom = subtitle_top + CELL_HEIGHT_MM
    else:
        header_bottom = title_bottom
    rule_y = header_bottom + RULE_AFTER_HEADER_MM
    body_top = rule_y + BODY_GAP_MM
    body_bottom = height_mm - FOOTER_RESERVE_MM
    span = body_bottom - body_top - CELL_HEIGHT_MM
    capacity = int(math.floor(span / LINE_PITCH_MM + 1e-9)) + 1 if span >= 0 else 0
    return rule_y, body_top, max(0, capacity)


def _chunk_cells(text: str, capacity: int) -> list[str]:
    """Greedily cut ``text`` into pieces that each fit ``capacity`` cells."""
    chunks: list[str] = []
    current = ""
    for character in text:
        trial = current + character
        try:
            used = cnbraille.cell_count(trial)
        except cnbraille.BrailleError:
            if current:
                chunks.append(current)
            current = character
            continue
        if current and used > capacity:
            chunks.append(current)
            current = character
        else:
            current = trial
    if current:
        chunks.append(current)
    return chunks


def _expand_atoms(text: str, capacity: int) -> list[dict[str, Any]]:
    atoms = cnbraille.split_units(text)
    expanded: list[dict[str, Any]] = []
    for atom in atoms:
        if int(atom["cells"]) <= capacity:
            expanded.append(atom)
            continue
        # A maximal Han run or a long number can be longer than one line.
        # Chinese braille may break between characters; cut the run so it can
        # wrap.  The line text is re-encoded, which keeps the dots on the plate
        # and the decoder sheet derived from the same string.
        chunks = _chunk_cells(str(atom["text"]), capacity)
        for index, chunk in enumerate(chunks):
            try:
                cells = cnbraille.cell_count(chunk)
            except cnbraille.BrailleError as error:
                raise DocumentError(
                    f"有一段文字无法排进每行 {capacity} 方：{chunk[:12]}…（{error}）"
                ) from error
            expanded.append(
                {
                    "kind": atom["kind"],
                    "text": chunk,
                    "cells": cells,
                    "sep_before": bool(atom["sep_before"]) if index == 0 else False,
                }
            )
    return expanded


def _join_atoms(atoms: Sequence[dict[str, Any]]) -> str:
    parts: list[str] = []
    for atom in atoms:
        if parts and atom.get("sep_before"):
            parts.append(" ")
        parts.append(str(atom["text"]))
    return "".join(parts)


def wrap_text(text: str, capacity: int, first_indent: int = 0) -> list[tuple[str, int]]:
    """Greedy word wrap measured in braille cells, not characters."""
    text = str(text or "").strip()
    if not text:
        return []
    if capacity <= 0:
        raise DocumentError("纸张宽度不足以排下一方盲文。")
    if first_indent >= capacity:
        first_indent = 0
    atoms = _expand_atoms(text, max(1, capacity - first_indent))
    lines: list[tuple[str, int]] = []
    current: list[dict[str, Any]] = []
    indent = first_indent
    for atom in atoms:
        candidate = _join_atoms([*current, atom])
        try:
            used = cnbraille.cell_count(candidate)
        except cnbraille.BrailleError as error:
            raise DocumentError(f"无法编码这段文字：{error}") from error
        if current and used + indent > capacity:
            lines.append((_join_atoms(current), indent))
            current = [atom]
            indent = 0
        else:
            current.append(atom)
    if current:
        lines.append((_join_atoms(current), indent))
    # Final guard: a single atom wider than the line is a geometry error, never
    # silently printed past the margin.
    for index, (line_text, line_indent) in enumerate(lines):
        if cnbraille.cell_count(line_text) + line_indent > capacity:
            raise DocumentError(
                f"第 {index + 1} 行超过每行 {capacity} 方：{line_text[:12]}…"
            )
    return lines


def _block_lines(block: dict[str, Any], capacity: int) -> list[TextLine]:
    block_type = str(block.get("type") or "paragraph")
    text = str(block.get("text") or "")
    if block_type == "blank":
        return [TextLine("", 0, "blank")]
    if block_type == "page_break":
        return [TextLine("", 0, "page_break")]
    if block_type == "figure":
        return [
            TextLine(
                "",
                0,
                "figure",
                height_mm=_figure_height(block.get("height_mm")),
                scene=block.get("scene"),
                caption=text,
            )
        ]
    indent = 0 if block_type == "heading" else INDENT_CELLS
    wrapped = wrap_text(text, capacity, indent)
    return [
        TextLine(line_text, line_indent, "heading" if block_type == "heading" else "body")
        for line_text, line_indent in wrapped
    ]


def _trim_blank_edges(lines: list[TextLine]) -> list[TextLine]:
    start = 0
    end = len(lines)
    while start < end and lines[start].kind == "blank":
        start += 1
    while end > start and lines[end - 1].kind == "blank":
        end -= 1
    return lines[start:end]


def _collapse_blanks(lines: list[TextLine]) -> list[TextLine]:
    """Drop stacked blank rows left behind by a carry across a page break."""
    out: list[TextLine] = []
    for line in lines:
        if line.kind == "blank" and out and out[-1].kind == "blank":
            continue
        out.append(line)
    return out


def _flow(spec: dict[str, Any], capacity: int) -> list[TextLine]:
    flow: list[TextLine] = []
    figure_counter = 0
    group_id = 0

    def blank() -> None:
        if flow and flow[-1].kind != "blank":
            flow.append(TextLine("", 0, "blank"))

    def grouped(lines: list[TextLine]) -> list[TextLine]:
        """Mark a block's wrapped lines as one unbreakable unit."""
        nonlocal group_id
        group_id += 1
        return [replace(item, group=group_id) for item in lines]

    for block in spec.get("blocks") or []:
        block_type = str(block.get("type") or "paragraph")
        if block_type == "blank":
            blank()
            continue
        if block_type == "page_break":
            if flow and flow[-1].kind != "page_break":
                flow.append(TextLine("", 0, "page_break"))
            continue
        if block_type == "figure":
            figure_counter += 1
            caption = str(block.get("text") or "").strip()
            label = f"图{figure_counter}" + (f"，{caption}" if caption else "")
            caption_rows = tuple(text for text, _ in wrap_text(label, capacity, 0))
            blank()
            flow.append(
                replace(
                    grouped(_block_lines(block, capacity))[0],
                    caption=label,
                    caption_lines=caption_rows,
                    figure_id=f"fig{figure_counter}",
                )
            )
            blank()
            continue
        lines = _block_lines(block, capacity)
        if not lines:
            continue
        if block_type == "heading":
            blank()
            flow.extend(grouped(lines))
            blank()
        elif block_type == "question":
            blank()
            flow.extend(grouped(lines))
        elif block_type == "option":
            flow.extend(grouped(lines))
        else:
            flow.extend(lines)
    return _trim_blank_edges(flow)


def _paginate(
    flow: Sequence[TextLine],
    first_capacity: int,
    other_capacity: int,
) -> list[list[TextLine]]:
    pages: list[list[TextLine]] = []
    current: list[TextLine] = []
    for line in flow:
        if line.kind == "page_break":
            if current:
                pages.append(_collapse_blanks(_trim_blank_edges(current)))
                current = []
            continue
        capacity = first_capacity if not pages else other_capacity
        if len(current) >= capacity:
            carry: TextLine | None = None
            if current and current[-1].kind == "heading":
                carry = current.pop()
            pages.append(_collapse_blanks(_trim_blank_edges(current)))
            current = []
            if carry is not None:
                current.append(carry)
                current.append(TextLine("", 0, "blank"))
        if line.kind == "blank" and not current:
            continue
        current.append(line)
    if current:
        pages.append(_collapse_blanks(_trim_blank_edges(current)))
    return pages


def _paginate_mm(
    flow: Sequence[TextLine],
    first_capacity: int,
    other_capacity: int,
) -> list[list[TextLine]]:
    """Paginate by physical height so a figure is never split across plates.

    A figure occupies its drawing height plus a caption row and gaps; it is
    kept whole.  When the remaining space on a page cannot hold the next item,
    the page is closed early and the reader gets a short page instead of a
    diagram cut in half by a page boundary.
    """
    pages: list[list[TextLine]] = []
    current: list[TextLine] = []
    used = 0.0
    for line in flow:
        if line.kind == "page_break":
            if current:
                pages.append(_collapse_blanks(_trim_blank_edges(current)))
                current = []
                used = 0.0
            continue
        capacity = first_capacity if not pages else other_capacity
        budget = _body_budget(capacity)
        height = _line_height(line)
        if height > budget + 1e-6:
            raise DocumentError(
                f"一张图形高 {line.height_mm:.0f} mm，加说明后超过单页可用高度 "
                f"{budget:.0f} mm；请调小图形高度或换成更大的纸张。"
            )
        if current and used + height > budget + 1e-6:
            carry: list[TextLine] = []
            if line.kind == "figure":
                # Keep the material that introduces a figure on the same
                # plate: a question ending on the previous sheet and its
                # circuit on the next is unreadable.  The run can be a body
                # paragraph ("如图所示…") or a heading/question line, so walk
                # back over both instead of only paragraphs.
                end = len(current)
                while end > 0 and current[end - 1].kind == "blank":
                    end -= 1
                start = end
                while start > 0 and current[start - 1].kind in {"body", "heading"}:
                    start -= 1
                candidate = current[start:end]
                moved = sum(_line_height(item) for item in candidate) + LINE_PITCH_MM
                # Do not gut the current plate to keep the pair together: a
                # heading alone on a sheet wastes a whole sheet of paper.
                remaining = sum(1 for item in current[:start] if item.kind != "blank")
                if (
                    candidate
                    and remaining >= 2
                    and moved + height <= _body_budget(other_capacity) + 1e-6
                ):
                    carry = [*candidate, TextLine("", 0, "blank")]
                    del current[start:]
                    used -= sum(_line_height(item) for item in candidate)
            elif line.group:
                # A headed block (heading, question, option) is atomic: if its
                # tail would spill onto the next plate, move the lines already
                # placed back with it instead of splitting the sentence.
                start = len(current)
                while start > 0 and current[start - 1].group == line.group:
                    start -= 1
                candidate = current[start:]
                remaining = sum(1 for item in current[:start] if item.kind != "blank")
                moved = sum(_line_height(item) for item in candidate) + height
                if (
                    candidate
                    and remaining >= 2
                    and moved <= _body_budget(other_capacity) + 1e-6
                ):
                    carry = list(candidate)
                    del current[start:]
                    used -= sum(_line_height(item) for item in candidate)
            pages.append(_collapse_blanks(_trim_blank_edges(current)))
            current = []
            used = 0.0
            if carry:
                current.extend(carry)
                used = sum(_line_height(item) for item in carry)
                if carry[0].kind == "heading":
                    current.append(TextLine("", 0, "blank"))
                    used += LINE_PITCH_MM
        if line.kind == "blank" and not current:
            continue
        current.append(line)
        used += height
    if current:
        pages.append(_collapse_blanks(_trim_blank_edges(current)))
    return pages


def _balance_pages(
    flow: Sequence[TextLine],
    pages: list[list[TextLine]],
    first_capacity: int,
    other_capacity: int,
) -> list[list[TextLine]]:
    """Spread content when the last page would carry only one or two lines.

    A sheet of braille paper costs the same whether it holds 19 lines or one.
    Printing the tail of a worksheet alone on its own plate looks broken and
    wastes a sheet, so the same flow is re-paginated with a smaller per-page
    target.  Explicit ``page_break`` blocks are the author's choice and are
    never rebalanced.
    """
    if len(pages) < 2:
        return pages
    if any(line.kind == "page_break" for line in flow):
        return pages
    last_body = sum(1 for line in pages[-1] if line.kind != "blank")
    if last_body > 2:
        return pages
    total = sum(len(page) for page in pages)
    target = max(1, int(math.ceil(total / len(pages))))
    if target >= other_capacity:
        return pages
    balanced = _paginate(flow, min(first_capacity, target), min(other_capacity, target))
    # Never trade a short last page for an extra plate.
    return pages if len(balanced) > len(pages) else balanced


def typeset_document(spec: dict[str, Any], paper: str) -> TypesetResult:
    """Lay a normalised document out on one catalogue sheet size."""
    width_mm, height_mm = paper_size(paper)
    cells = cell_capacity(width_mm)
    subtitle = str(spec.get("subtitle") or "")
    _, _, first_capacity = _header_layout(height_mm, 0, bool(subtitle))
    _, _, other_capacity = _header_layout(height_mm, 1, False)
    if first_capacity < 1 or other_capacity < 1:
        raise DocumentError(f"{paper} 放不下正文：边距、页眉和二维码区已占满纸张。")

    warnings: list[str] = []
    flow = _flow(spec, cells)
    has_figure = any(line.kind == "figure" for line in flow)
    if has_figure:
        # A diagram is atomic: balancing a tail across pages would move a
        # figure away from the question it belongs to, so figures keep the
        # natural break.  Fit it to the tighter of the first and later pages so
        # the same plate size never depends on where the figure lands.
        budget = min(_body_budget(first_capacity), _body_budget(other_capacity))
        flow = _fit_figures(flow, budget, paper, warnings)
        pages = _paginate_mm(flow, first_capacity, other_capacity)
    else:
        pages = _paginate(flow, first_capacity, other_capacity)
        pages = _balance_pages(flow, pages, first_capacity, other_capacity)
    if not pages:
        pages = [[]]

    # A heading must not be the last line of a page: a tactile reader loses the
    # connection to the content it introduces.  Move it forward once.
    if not has_figure:
        for index in range(len(pages) - 1):
            page = pages[index]
            last = len(page) - 1
            while last >= 0 and page[last].kind == "blank":
                last -= 1
            if last >= 0 and page[last].kind == "heading":
                moved = page[last]
                del page[last:]
                pages[index + 1].insert(0, moved)
                pages[index + 1].insert(1, TextLine("", 0, "blank"))

    result_pages: list[Page] = []
    for index, lines in enumerate(pages):
        rule_y, body_top, capacity = _header_layout(height_mm, index, bool(subtitle))
        result_pages.append(Page(index=index, lines=lines, cells_per_line=cells, body_top_mm=body_top))
        used = sum(_line_height(line) for line in lines)
        if used > _body_budget(capacity) + 1e-6:
            warnings.append(f"第 {index + 1} 页内容高度 {used:.0f} mm，超过 {capacity} 行上限。")

    return TypesetResult(
        pages=result_pages,
        paper=paper,
        width_mm=width_mm,
        height_mm=height_mm,
        cells_per_line=cells,
        lines_first_page=first_capacity,
        lines_other_page=other_capacity,
        line_pitch_mm=LINE_PITCH_MM,
        warnings=warnings,
    )


def estimate_paper(spec: dict[str, Any], requested: str = "") -> tuple[str, TypesetResult, list[str]]:
    """Pick a sheet: explicit choice wins, otherwise A5 if it stays short."""
    notes: list[str] = []
    explicit = parse_paper(requested)
    if explicit:
        return explicit, typeset_document(spec, explicit), notes
    short = typeset_document(spec, "A5")
    if len(short.pages) <= 2:
        return "A5", short, notes
    medium = typeset_document(spec, "A4")
    notes.append(f"A5 需要 {len(short.pages)} 页，已自动改用 A4（{len(medium.pages)} 页）。")
    if len(medium.pages) <= 10:
        return "A4", medium, notes
    large = typeset_document(spec, "A3")
    notes.append(f"A4 需要 {len(medium.pages)} 页，已自动改用 A3（{len(large.pages)} 页）。")
    return "A3", large, notes


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def _truncate_header(text: str, capacity: int, label: str, warnings: list[str]) -> str:
    value = str(text or "").strip()
    if not value:
        return ""
    try:
        if cnbraille.cell_count(value) <= capacity:
            return value
        atoms = cnbraille.split_units(value)
    except cnbraille.BrailleError:
        warnings.append(f"标题中有无法编码的字符，页眉已省略：{label}")
        return ""
    kept: list[dict[str, Any]] = []
    for atom in atoms:
        if cnbraille.cell_count(_join_atoms([*kept, atom])) > capacity:
            break
        kept.append(atom)
    if not kept:
        warnings.append(f"{label}太长，页眉放不下，已省略。")
        return ""
    warnings.append(f"{label}超过每行 {capacity} 方，页眉已截断；完整标题保存在文档信息里。")
    return _join_atoms(kept)


def _draw_document_figure(
    builder: Any,
    line: TextLine,
    x: float,
    y: float,
    width: float,
) -> None:
    """Draw one inline figure plus its braille caption.

    The diagram is squeezed to a landscape-or-square box: a 0-100 scene mapped
    into a narrow portrait column would be visibly distorted, and a stretched
    circuit is harder to trace than a smaller faithful one.
    """
    from .scene import build_scene_figure

    draw_height = min(line.height_mm, width)
    if draw_height < line.height_mm - 1e-6:
        builder.warnings.append(
            f"{line.figure_id} 高 {line.height_mm:.0f} mm，超过内容区宽度 {width:.0f} mm；"
            "已按等宽正方形排入，请调小 height_mm。"
        )
    rect = (x, y + FIGURE_GAP_MM, width, draw_height)
    count = build_scene_figure(builder, line.scene or {}, rect, id_prefix=line.figure_id or "fig")
    builder.trace.append(
        {
            "stage": "layout",
            "action": "place_figure",
            "decision": (
                f"{line.figure_id}：{count} 个图块，图区 {width:.0f} × {draw_height:.0f} mm，"
                "正文行距保持 12 mm"
            ),
            "reason": "图形作为整块排入正文，凸起点径与线宽不缩放；盲文说明行在图形下方。",
        }
    )
    caption = line.caption or line.figure_id
    caption_feature = builder.feature(f"{line.figure_id}_caption", "label", label=caption)
    capacity = cell_capacity(builder.diagram.canvas.width_mm)
    rows = line.caption_lines or tuple(text for text, _ in wrap_text(caption, capacity, 0))
    caption_top = y + FIGURE_GAP_MM + draw_height + FIGURE_CAPTION_GAP_MM
    for row_index, row in enumerate(rows):
        if not row:
            continue
        builder.braille(
            caption_feature,
            x,
            caption_top + row_index * LINE_PITCH_MM,
            row,
        )


def build_document_layout(diagram: Any) -> Any:
    """Layout engine entry point, dispatched from ``layout.build_layout``."""
    from ..layout import LayoutResult, _Builder, base_plate_polygon

    options = diagram.layout.get("options") or {}
    raw = options.get("document")
    if isinstance(raw, dict) and raw.get("sanitized") is True:
        spec = normalize_document(raw, fallback_title=diagram.title, sanitize=False)
    else:
        spec = normalize_document(raw, fallback_title=diagram.title, sanitize=True)
    paper = str(options.get("paper") or diagram.canvas.size or "A5")
    page_index = int(options.get("page_index") or 0)
    result = typeset_document(spec, paper)
    page_index = max(0, min(page_index, len(result.pages) - 1))
    page = result.pages[page_index]
    width = result.width_mm
    height = result.height_mm
    margin = float(diagram.canvas.margin_mm)
    cells = result.cells_per_line
    subtitle = str(spec.get("subtitle") or "")

    builder = _Builder(diagram)
    warnings: list[str] = list(spec.get("warnings") or [])
    warnings.extend(result.warnings)

    # Running header: the title sits on the shared left edge so a reader can
    # find the margin with one finger, and a raised rule closes the band.
    title_text = _truncate_header(str(spec.get("title") or diagram.title_zh or diagram.title), cells, "标题", warnings)
    if title_text:
        title_feature = builder.feature("header_title", "title", label=title_text)
        builder.braille(title_feature, margin, MARGIN_MM, title_text)
    if subtitle and page_index == 0:
        subtitle_text = _truncate_header(subtitle, cells, "副标题", warnings)
        if subtitle_text:
            subtitle_feature = builder.feature("header_subtitle", "title", label=subtitle_text)
            builder.braille(
                subtitle_feature,
                margin,
                MARGIN_MM + CELL_HEIGHT_MM + HEADER_GAP_MM,
                subtitle_text,
            )

    rule_y, body_top, _ = _header_layout(height, page_index, bool(subtitle))
    rule = builder.feature("header_rule", "rule")
    builder.line(rule, ((margin, rule_y), (width - margin, rule_y)), RULE_WIDTH_MM)

    body = builder.feature("body", "text")
    content_width = width - 2.0 * margin
    cursor = body_top
    for line in page.lines:
        if line.kind == "figure":
            _draw_document_figure(builder, line, margin, cursor, content_width)
            cursor += _line_height(line)
            continue
        if line.text:
            x = margin + line.indent * CELL_PITCH_MM
            builder.braille(body, x, cursor, line.text)
        cursor += LINE_PITCH_MM

    qr_rect = _qr_zone(builder, width, height, margin)
    footer_rule = builder.feature("footer_rule", "rule")
    footer_rule_y = height - MARGIN_MM - 33.0
    builder.line(footer_rule, ((margin, footer_rule_y), (qr_rect[0] - 2.0, footer_rule_y)), RULE_WIDTH_MM)

    page_text = f"第{page_index + 1}页，共{len(result.pages)}页"
    page_feature = builder.feature("page_number", "text")
    builder.braille(page_feature, margin + 0.5, height - MARGIN_MM - 7.0, page_text)
    brand = builder.feature("brand", "text")
    # The brand sits one 10 mm line pitch above the page number, the lower
    # bound of the GB/T 39758-2021 / ISO 17049:2013 band.  The older 8.5 mm
    # offset pressed the two rows too close for a fingertip to separate.
    builder.braille(brand, margin + 0.5, height - MARGIN_MM - 17.0, "触摸学习")
    if page_text and cnbraille.cell_count(page_text) * CELL_PITCH_MM > qr_rect[0] - margin - 4.0:
        warnings.append("页脚页码接近二维码预留区，请核对预览。")

    builder.trace.append(
        {
            "stage": "layout",
            "action": "typeset_document",
            "decision": (
                f"{result.paper} 第 {page_index + 1}/{len(result.pages)} 页；"
                f"每行 {cells} 方，行距 {LINE_PITCH_MM:.1f} mm，首行缩进 {INDENT_CELLS} 方"
            ),
            "reason": "正文按词边界换行，每行不超过实际方容量；行距取 GB/T 39758 / ISO 17049 的 10-15 mm 区间中值。",
        }
    )
    builder.warnings.extend(warnings)
    # A page that holds only a figure has no body braille; without this, the
    # empty body feature would have no bbox and crash the clearance checks and
    # the printability report.
    builder.prune_empty()
    return LayoutResult(
        diagram=diagram,
        width=width,
        height=height,
        base_polygon=base_plate_polygon(width, height),
        features=builder.features,
        trace=builder.trace,
        warnings=builder.warnings,
    )


def document_narration(spec: dict[str, Any], pages: int) -> dict[str, Any]:
    title = str(spec.get("title") or "盲文文档")
    blocks = spec.get("blocks") or []
    heads = [
        str(block.get("text") or "")
        for block in blocks
        if block.get("type") in {"heading", "question"}
    ][:4]
    figure_count = sum(1 for block in blocks if block.get("type") == "figure")
    intro = (
        f"这是一份中文盲文文档，标题是{title}，全文共 {pages} 页。"
        "每页上方是标题和一条横向分隔线，左上角有方向缺口，右下角是二维码区。"
    )
    steps = ["先摸左上角的缺口，确认纸张方向。"]
    if heads:
        steps.append("正文的主要标题依次是：" + "；".join(heads) + "。")
    steps.append("正文按从上到下、从左到右排列，每段第一行空两方；行与行之间留出较大的行距，方便手指分行。")
    if figure_count:
        steps.append(
            f"全文有 {figure_count} 张触觉图形，穿插在正文里，图的下方有一行盲文写着图号和说明。"
            "读图时先整体摸一遍轮廓，再按图里的编号逐块细读；图形和正文在同一张板上。"
        )
    steps.append("页脚左侧是页码，格式为第几页共几页。")
    outro = (
        "盲文按 GF 0019-2018 编码；数字和拉丁字母按 GB/T 18028-2010 加数号或字母号。"
        "如果有个别字词需要调整，请回到草稿修改正文后重新生成。"
    )
    return {"intro": intro, "steps": steps, "outro": outro}
