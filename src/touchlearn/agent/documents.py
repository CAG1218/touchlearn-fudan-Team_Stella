"""Read text-bearing uploads and, where possible, their embedded figures.

The tactile-textbook route needs the *whole* page, not just its prose.  Images
are handled by :mod:`touchlearn.agent.vision`; this module covers the container
formats a teacher is likely to upload:

* PDF -- text layer plus embedded images or vector drawings;
* DOCX / PPTX / XLSX / ODT -- body text plus the pictures stored in the zip;
* TXT / MD / CSV / JSON / HTML / RTF -- plain text;
* images -- reported so the caller can send the page to the vision model.

Every richer extractor is optional.  When a library is missing, the same zip
structure is parsed directly where that is safe; a blank page is never turned
into a fake "scan", and an encrypted or legacy file gets an explicit message
instead of invented content.  Figure positions are preserved as ``[[图]]``
markers in the extracted text and the matching image paths are returned in the
same order, so the deterministic document engine can bind them.
"""

from __future__ import annotations

import base64
import html
import json
import re
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_TEXT_CHARS = 60_000
MAX_PDF_PAGES = 40
MAX_RASTER_PAGES = 6
MAX_MEDIA_FILES = 24
RASTER_DPI = 150
MAX_RASTER_EDGE = 2200

FIGURE_MARKER = "[[图]]"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
LEGACY_FORMATS = {
    ".doc": "旧版 .doc 不支持直接读取，请另存为 .docx 或 PDF 后上传。",
    ".ppt": "旧版 .ppt 不支持直接读取，请另存为 .pptx 或 PDF 后上传。",
    ".xls": "旧版 .xls 不支持直接读取，请另存为 .xlsx 或 CSV 后上传。",
    ".pages": "Apple Pages 文件无法直接读取，请导出为 .docx 或 PDF 后上传。",
    ".key": "Keynote 文件无法直接读取，请导出为 .pptx 或 PDF 后上传。",
    ".numbers": "Numbers 文件无法直接读取，请导出为 .xlsx 或 CSV 后上传。",
}


@dataclass
class DocumentText:
    ok: bool
    text: str = ""
    pages: int = 0
    message: str = ""
    truncated: bool = False
    page_images: list[str] = field(default_factory=list)
    rasterized: bool = False
    rasterizer: str = ""
    # Figures embedded in a text-bearing file, in the same order as the
    # ``[[图]]`` markers in ``text``.
    figure_images: list[str] = field(default_factory=list)
    figure_pages: list[int] = field(default_factory=list)
    extracted_format: str = ""

    def metadata(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "chars": len(self.text),
            "pages": self.pages,
            "truncated": self.truncated,
            "message": self.message,
            "rasterized": self.rasterized,
            "rasterizer": self.rasterizer,
            "page_images": len(self.page_images),
            "figures": len(self.figure_images),
            "format": self.extracted_format,
        }


def _decode(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _bounded(text: str) -> tuple[str, bool]:
    cleaned = text.replace("\x00", "").strip()
    if len(cleaned) <= MAX_TEXT_CHARS:
        return cleaned, False
    return cleaned[:MAX_TEXT_CHARS], True


def _has_ink(path: Path) -> bool:
    """Return False for an all-white page, True when it carries marks.

    A blank page usually means the PDF is a form or an empty export, not a
    scan.  Treating it as an image would hand a white rectangle to the vision
    model and produce an invented diagram.  If Pillow is unavailable we keep the
    page: the caller still sees an honest "no text layer" note.
    """
    try:
        from PIL import Image
    except ImportError:
        return True
    try:
        with Image.open(path) as image:
            grayscale = image.convert("L")
            histogram = grayscale.histogram()
            total = sum(histogram)
            if total == 0:
                return False
            dark = sum(histogram[:246])
            return dark / total > 0.0015
    except Exception:
        return True


def _unique_prefix(path: Path, directory: Path) -> str:
    prefix = f"{path.stem}-{uuid.uuid4().hex[:6]}"
    return str(directory / prefix)


def _clean_suffix(value: str) -> str:
    suffix = Path(str(value or "")).suffix.lower()
    return suffix if suffix in IMAGE_SUFFIXES else ".png"


def _save_media(data: bytes, target: Path) -> Path | None:
    """Persist one embedded image, skipping blank logos and tiny decoration."""
    if not data or len(data) > 24 * 1024 * 1024:
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    if not _has_ink(target):
        target.unlink(missing_ok=True)
        return None
    return target


def _number_pages(text: str) -> int:
    return len([chunk for chunk in text.split("\f") if chunk.strip()]) if "\f" in text else 0


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


def _rasterize_with_pymupdf(path: Path, directory: Path) -> tuple[list[str], str]:
    import pymupdf as fitz  # type: ignore

    document = fitz.open(str(path))
    try:
        count = min(document.page_count, MAX_RASTER_PAGES)
        images: list[str] = []
        for index in range(count):
            saved = _render_pymupdf_page(document, index, path, directory)
            if saved is not None:
                images.append(saved)
        return images, "pymupdf"
    finally:
        document.close()


def _render_pymupdf_page(document: Any, index: int, path: Path, directory: Path) -> str | None:
    import pymupdf as fitz  # type: ignore

    page = document.load_page(index)
    rect = page.rect
    scale = RASTER_DPI / 72.0
    longest = max(rect.width, rect.height) * scale
    if longest > MAX_RASTER_EDGE:
        scale *= MAX_RASTER_EDGE / longest
    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, colorspace=fitz.csRGB)
    target = Path(f"{_unique_prefix(path, directory)}-p{index + 1}.png")
    pixmap.save(str(target))
    if _has_ink(target):
        return str(target)
    target.unlink(missing_ok=True)
    return None


def _rasterize_with_pdftoppm(path: Path, directory: Path) -> tuple[list[str], str]:
    binary = shutil.which("pdftoppm")
    if not binary:
        raise FileNotFoundError("pdftoppm not found")
    with tempfile.TemporaryDirectory(dir=str(directory)) as temp_dir:
        prefix = Path(temp_dir) / "page"
        result = subprocess.run(
            [
                binary,
                "-png",
                "-r",
                str(RASTER_DPI),
                "-f",
                "1",
                "-l",
                str(MAX_RASTER_PAGES),
                str(path),
                str(prefix),
            ],
            capture_output=True,
            timeout=90,
        )
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", errors="replace")[:200]
            raise RuntimeError(message or "pdftoppm failed")
        produced = sorted(Path(temp_dir).glob("page-*.png"))
        images: list[str] = []
        for index, source in enumerate(produced):
            if not _has_ink(source):
                continue
            target = Path(f"{_unique_prefix(path, directory)}-p{index + 1}.png")
            source.replace(target)
            images.append(str(target))
        return images, "pdftoppm"


def _rasterize_with_pypdf(path: Path, directory: Path) -> tuple[list[str], str]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    images: list[str] = []
    for index, page in enumerate(reader.pages[:MAX_RASTER_PAGES]):
        for image_index, image in enumerate(page.images):
            try:
                data = image.data
            except Exception:
                continue
            suffix = _clean_suffix(str(image.name or ""))
            target = Path(f"{_unique_prefix(path, directory)}-p{index + 1}-{image_index + 1}{suffix}")
            saved = _save_media(data, target)
            if saved is not None:
                images.append(str(saved))
    return images, "pypdf"


def _rasterize_pdf(path: Path, directory: Path | None = None) -> tuple[list[str], str, str]:
    """Render a scanned PDF to PNG pages.

    Returns ``(paths, backend, error)``; ``backend`` is empty when every
    renderer failed.  The caller decides whether a blank page or a missing
    renderer is fatal for its task.
    """
    target_dir = directory or (path.parent / "pages")
    target_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for backend in (_rasterize_with_pymupdf, _rasterize_with_pdftoppm, _rasterize_with_pypdf):
        try:
            images, name = backend(path, target_dir)
            return images, name, ""
        except Exception as error:  # try the next optional backend
            errors.append(f"{backend.__name__.replace('_rasterize_with_', '')}: {error}")
    return [], "", "; ".join(errors)


def _page_has_vector_figure(page: Any, threshold: float = 0.035) -> bool:
    """True when a text page also carries a noticeable vector drawing.

    A text-only page usually has zero or one rule line.  A circuit, geometry
    figure or labelled diagram is many paths covering a real area.  The area
    test keeps a long table's border lines from turning the whole page into a
    duplicate "figure".
    """
    try:
        drawings = page.get_drawings()
    except Exception:
        return False
    if len(drawings) < 4:
        return False
    try:
        import pymupdf as fitz  # type: ignore

        union = None
        for drawing in drawings:
            rect = drawing.get("rect")
            if rect is None:
                continue
            union = fitz.Rect(rect) if union is None else union | fitz.Rect(rect)
        if union is None:
            return False
        page_area = abs(page.rect.width * page.rect.height) or 1.0
        return abs(union.width * union.height) / page_area >= threshold
    except Exception:
        return True


def _pdf_figures_with_pymupdf(path: Path, directory: Path, page_count: int) -> tuple[list[str], list[int], str]:
    """Extract embedded pictures, or render pages that hold vector figures."""
    import pymupdf as fitz  # type: ignore

    document = fitz.open(str(path))
    images: list[str] = []
    pages: list[int] = []
    try:
        for index in range(min(page_count, MAX_PDF_PAGES)):
            page = document.load_page(index)
            page_saved = False
            try:
                embedded = page.get_images(full=True)
            except Exception:
                embedded = []
            for image_index, item in enumerate(embedded[:MAX_MEDIA_FILES]):
                xref = item[0]
                try:
                    info = document.extract_image(xref)
                except Exception:
                    continue
                suffix = _clean_suffix(str(info.get("ext") or ""))
                target = Path(
                    f"{_unique_prefix(path, directory)}-p{index + 1}-img{image_index + 1}{suffix}"
                )
                saved = _save_media(info.get("image") or b"", target)
                if saved is not None:
                    images.append(str(saved))
                    pages.append(index + 1)
                    page_saved = True
            if page_saved:
                continue
            if _page_has_vector_figure(page):
                saved = _render_pymupdf_page(document, index, path, directory)
                if saved is not None:
                    images.append(saved)
                    pages.append(index + 1)
        return images, pages, "pymupdf"
    finally:
        document.close()


def _pdf_figures_with_pypdf(path: Path, directory: Path, page_count: int) -> tuple[list[str], list[int], str]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    images: list[str] = []
    pages: list[int] = []
    for index, page in enumerate(reader.pages[: min(page_count, MAX_PDF_PAGES)]):
        for image_index, image in enumerate(page.images[:MAX_MEDIA_FILES]):
            try:
                data = image.data
            except Exception:
                continue
            suffix = _clean_suffix(str(image.name or ""))
            target = Path(
                f"{_unique_prefix(path, directory)}-p{index + 1}-img{image_index + 1}{suffix}"
            )
            saved = _save_media(data, target)
            if saved is not None:
                images.append(str(saved))
                pages.append(index + 1)
    return images, pages, "pypdf"


def _pdf_figures(path: Path, directory: Path, page_count: int) -> tuple[list[str], list[int], str]:
    errors: list[str] = []
    for backend in (_pdf_figures_with_pymupdf, _pdf_figures_with_pypdf):
        try:
            return backend(path, directory, page_count)
        except Exception as error:
            errors.append(f"{backend.__name__.replace('_pdf_figures_with_', '')}: {error}")
    return [], [], "; ".join(errors)


def _extract_pdf(path: Path, raster_dir: Path | None = None) -> DocumentText:
    try:
        from pypdf import PdfReader
    except ImportError:
        return DocumentText(
            False,
            message="未安装 pypdf，无法读取 PDF 文字层；可安装 `pip install pypdf` 后重试，或把关键页导出为 PNG。",
        )
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return DocumentText(False, message="PDF 已加密，无法读取文字层。")
        pages = len(reader.pages)
        page_texts: list[str] = []
        consumed = 0
        text_pages = 0
        for index, page in enumerate(reader.pages[:MAX_PDF_PAGES]):
            try:
                page_text = page.extract_text() or ""
            except Exception as error:  # one broken page must not kill the upload
                page_text = ""
                if index == 0:
                    return DocumentText(False, pages=pages, message=f"PDF 首页文字层解析失败：{error}")
            page_text = page_text.strip()
            page_texts.append(page_text)
            if page_text:
                consumed += len(page_text)
                text_pages += 1
            if consumed >= MAX_TEXT_CHARS:
                break
        text, truncated = _bounded("\n\n".join(chunk for chunk in page_texts if chunk))
        if text:
            figure_dir = raster_dir or (path.parent / "pages")
            figure_dir.mkdir(parents=True, exist_ok=True)
            figures, figure_pages, backend = _pdf_figures(path, figure_dir, pages)
            markers = {page: 0 for page in figure_pages}
            for page in figure_pages:
                markers[page] = markers.get(page, 0) + 1
            if figures:
                chunks: list[str] = []
                for index, page_text in enumerate(page_texts):
                    if page_text:
                        chunks.append(page_text)
                    for _ in range(markers.get(index + 1, 0)):
                        chunks.append(FIGURE_MARKER)
                text, truncated = _bounded("\n\n".join(chunks))
            note = f"已读取 PDF 文字层（{text_pages}/{pages} 页有文字）。"
            if figures:
                note += f" 另提取了 {len(figures)} 张页面图形，按页插入“图”标记。"
            return DocumentText(
                True,
                text=text,
                pages=pages,
                message=note,
                truncated=truncated,
                figure_images=figures,
                figure_pages=figure_pages,
                extracted_format="pdf",
            )

        # No text layer: this is the scanned-document path.  Render pages and
        # hand them to the vision model; never infer the content from the file
        # name or a blank page.
        images, backend, error = _rasterize_pdf(path, raster_dir)
        if images:
            note = f"PDF 没有可提取的文字层（扫描件），已把 {len(images)} 页渲染为图片交给视觉模型理解。"
            if len(images) < min(pages, MAX_RASTER_PAGES):
                note += f" 只处理前 {MAX_RASTER_PAGES} 页，空白页已跳过。"
            return DocumentText(
                True,
                pages=pages,
                message=note,
                page_images=images,
                rasterized=True,
                rasterizer=backend,
                extracted_format="pdf-scan",
            )
        if error:
            note = "PDF 没有可提取的文字层（可能是扫描件），但本机没有可用的 PDF 渲染器。请安装 PyMuPDF（`pip install pymupdf`）或 poppler，或把关键页导出为 PNG。"
        else:
            note = "PDF 没有可提取的文字层（可能是扫描件或空白页），渲染后也没有发现可读内容。请检查文件，或把关键页导出为 PNG。"
        return DocumentText(False, pages=pages, message=note, rasterizer=backend, extracted_format="pdf")
    except Exception as error:
        return DocumentText(False, message=f"PDF 读取失败：{error}")


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def _docx_relationships(archive: zipfile.ZipFile) -> dict[str, str]:
    try:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(archive.read("word/_rels/document.xml.rels"))
    except Exception:
        return {}
    mapping: dict[str, str] = {}
    for relationship in root:
        if str(relationship.get("TargetMode") or "").lower() == "external":
            continue
        identifier = str(relationship.get("Id") or "")
        target = str(relationship.get("Target") or "")
        if identifier and target:
            mapping[identifier] = target
    return mapping


def _zip_target_to_name(target: str, default_dir: str) -> str:
    value = target.replace("\\", "/").lstrip("/")
    if value.startswith("word/") or value.startswith("ppt/") or value.startswith("xl/"):
        return value
    return f"{default_dir}/{value}"


def _extract_docx(path: Path, raster_dir: Path | None = None) -> DocumentText:
    """Read DOCX body text and pictures without requiring python-docx.

    ``word/document.xml`` holds the body; a ``<w:drawing>`` is replaced by a
    ``[[图]]`` marker at that exact position, and the matching media file is
    returned in the same order.  Fields, headers and deleted revisions are
    skipped rather than guessed at.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
            relationships = _docx_relationships(archive)
            media_dir = raster_dir or (path.parent / "pages")
            media_dir.mkdir(parents=True, exist_ok=True)
            figures: list[str] = []
            figure_pages: list[int] = []
            counter = {"index": 0}

            def replace_drawing(match: re.Match[str]) -> str:
                block = match.group(0)
                identifier = ""
                found = re.search(r'r:(?:embed|id|link)="([^"]+)"', block)
                if found:
                    identifier = found.group(1)
                target = relationships.get(identifier, "")
                if not target:
                    return ""
                name = _zip_target_to_name(target, "word")
                try:
                    data = archive.read(name)
                except KeyError:
                    return ""
                counter["index"] += 1
                suffix = _clean_suffix(name)
                target_path = Path(
                    f"{_unique_prefix(path, media_dir)}-docx{counter['index']}{suffix}"
                )
                saved = _save_media(data, target_path)
                if saved is None:
                    return ""
                figures.append(str(saved))
                figure_pages.append(0)
                return f"\n{FIGURE_MARKER}\n"

            xml = re.sub(
                r"<w:(?:drawing|pict)\b[^>]*>.*?</w:(?:drawing|pict)>",
                replace_drawing,
                xml,
                flags=re.DOTALL | re.IGNORECASE,
            )
    except KeyError:
        return DocumentText(False, message="DOCX 缺少 word/document.xml，文件可能已损坏。")
    except (zipfile.BadZipFile, OSError) as error:
        return DocumentText(False, message=f"DOCX 读取失败：{error}")

    xml = re.sub(r"<w:instrText\b[^>]*>.*?</w:instrText>", "", xml, flags=re.DOTALL)
    xml = re.sub(r"<w:delText\b[^>]*>.*?</w:delText>", "", xml, flags=re.DOTALL)
    xml = re.sub(r"</w:(?:p|tr)>", "\n", xml)
    xml = re.sub(r"</w:tc>", "\t", xml)
    xml = re.sub(r"<w:tab[^>]*/>", "\t", xml)
    xml = re.sub(r"<w:br[^>]*/>", "\n", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    text = html.unescape(text).replace("\r", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        if figures:
            text = "\n\n".join(FIGURE_MARKER for _ in figures)
        else:
            return DocumentText(False, message="DOCX 里没有可读取的正文文字。")
    bounded, truncated = _bounded(text)
    note = "已读取 DOCX 正文。"
    if figures:
        note += f" 另提取了 {len(figures)} 张内嵌图片，按原文位置插入“图”标记。"
    return DocumentText(
        True,
        text=bounded,
        message=note,
        truncated=truncated,
        figure_images=figures,
        figure_pages=figure_pages,
        extracted_format="docx",
    )


# ---------------------------------------------------------------------------
# PPTX
# ---------------------------------------------------------------------------


def _extract_pptx(path: Path, raster_dir: Path | None = None) -> DocumentText:
    """Read slide text and pictures in slide order."""
    media_dir = raster_dir or (path.parent / "pages")
    media_dir.mkdir(parents=True, exist_ok=True)
    figures: list[str] = []
    figure_pages: list[int] = []
    page_texts: list[str] = []
    pages = 0
    try:
        from pptx import Presentation

        presentation = Presentation(str(path))
        pages = len(presentation.slides)
        for slide_index, slide in enumerate(presentation.slides, start=1):
            parts: list[str] = []
            picture_index = 0
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    for paragraph in shape.text_frame.paragraphs:
                        value = "".join(run.text for run in paragraph.runs).strip()
                        if value:
                            parts.append(value)
                if getattr(shape, "has_table", False):
                    for row in shape.table.rows:
                        cells = [cell.text.strip() for cell in row.cells]
                        if any(cells):
                            parts.append("\t".join(cells))
                if getattr(shape, "shape_type", None) == 13:  # MSO_SHAPE_TYPE.PICTURE
                    try:
                        image = shape.image
                        picture_index += 1
                        suffix = _clean_suffix(f".{image.ext}")
                        target = Path(
                            f"{_unique_prefix(path, media_dir)}-slide{slide_index}-img{picture_index}{suffix}"
                        )
                        saved = _save_media(image.blob, target)
                    except Exception:
                        saved = None
                    if saved is not None:
                        figures.append(str(saved))
                        figure_pages.append(slide_index)
                        parts.append(FIGURE_MARKER)
            page_texts.append("\n".join(parts))
    except ImportError:
        return _extract_pptx_zip(path, media_dir, figures, figure_pages)
    except Exception as error:
        return DocumentText(False, message=f"PPTX 读取失败：{error}")

    text, truncated = _bounded("\n\n".join(chunk for chunk in page_texts if chunk.strip()))
    if not text:
        return DocumentText(False, message="PPTX 里没有可读取的文字。", extracted_format="pptx")
    note = f"已读取 PPTX 的 {pages} 页文字。"
    if figures:
        note += f" 另提取了 {len(figures)} 张内嵌图片，按页插入“图”标记。"
    return DocumentText(
        True,
        text=text,
        pages=pages,
        message=note,
        truncated=truncated,
        figure_images=figures,
        figure_pages=figure_pages,
        extracted_format="pptx",
    )


def _extract_pptx_zip(
    path: Path,
    media_dir: Path,
    figures: list[str],
    figure_pages: list[int],
) -> DocumentText:
    """Zip fallback: slide text in slide order plus ``ppt/media`` pictures."""
    try:
        with zipfile.ZipFile(path) as archive:
            slides = sorted(
                (name for name in archive.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", name)),
                key=lambda name: int(re.search(r"slide(\d+)", name).group(1)),
            )
            page_texts: list[str] = []
            for slide_index, name in enumerate(slides, start=1):
                xml = archive.read(name).decode("utf-8", errors="replace")
                values = re.findall(r"<a:t>(.*?)</a:t>", xml, flags=re.DOTALL)
                page_texts.append("\n".join(html.unescape(value) for value in values))
            media = sorted(name for name in archive.namelist() if name.startswith("ppt/media/"))
            for index, name in enumerate(media[:MAX_MEDIA_FILES], start=1):
                suffix = _clean_suffix(name)
                target = Path(f"{_unique_prefix(path, media_dir)}-pptx{index}{suffix}")
                saved = _save_media(archive.read(name), target)
                if saved is not None:
                    figures.append(str(saved))
                    figure_pages.append(0)
                    if page_texts:
                        page_texts[-1] = f"{page_texts[-1]}\n{FIGURE_MARKER}".strip()
            text, truncated = _bounded("\n\n".join(chunk for chunk in page_texts if chunk.strip()))
            if not text:
                return DocumentText(False, message="PPTX 里没有可读取的文字。", extracted_format="pptx")
            note = f"已读取 PPTX 的 {len(slides)} 页文字。"
            if figures:
                note += f" 另提取了 {len(figures)} 张内嵌图片。"
            return DocumentText(
                True,
                text=text,
                pages=len(slides),
                message=note,
                truncated=truncated,
                figure_images=figures,
                figure_pages=figure_pages,
                extracted_format="pptx",
            )
    except (zipfile.BadZipFile, OSError) as error:
        return DocumentText(False, message=f"PPTX 读取失败：{error}")


# ---------------------------------------------------------------------------
# XLSX / CSV
# ---------------------------------------------------------------------------


def _extract_xlsx(path: Path, raster_dir: Path | None = None) -> DocumentText:
    """Read every sheet as tab-separated rows, plus workbook pictures."""
    media_dir = raster_dir or (path.parent / "pages")
    media_dir.mkdir(parents=True, exist_ok=True)
    figures: list[str] = []
    figure_pages: list[int] = []
    lines: list[str] = []
    sheet_count = 0
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(str(path), data_only=True, read_only=True)
        try:
            for sheet in workbook.worksheets:
                sheet_count += 1
                lines.append(f"【{sheet.title}】")
                for row in sheet.iter_rows(values_only=True):
                    cells = ["" if value is None else str(value) for value in row]
                    while cells and not cells[-1].strip():
                        cells.pop()
                    if any(cell.strip() for cell in cells):
                        lines.append("\t".join(cells))
        finally:
            workbook.close()
    except ImportError:
        return _extract_xlsx_zip(path, media_dir, figures, figure_pages)
    except Exception as error:
        return DocumentText(False, message=f"XLSX 读取失败：{error}")

    try:
        with zipfile.ZipFile(path) as archive:
            media = sorted(name for name in archive.namelist() if name.startswith("xl/media/"))
            for index, name in enumerate(media[:MAX_MEDIA_FILES], start=1):
                suffix = _clean_suffix(name)
                target = Path(f"{_unique_prefix(path, media_dir)}-xlsx{index}{suffix}")
                saved = _save_media(archive.read(name), target)
                if saved is not None:
                    figures.append(str(saved))
                    figure_pages.append(0)
    except (zipfile.BadZipFile, OSError):
        pass

    text, truncated = _bounded("\n".join(lines))
    if not text:
        return DocumentText(False, message="XLSX 里没有可读取的文字。", extracted_format="xlsx")
    if figures:
        text += "\n\n" + "\n\n".join(FIGURE_MARKER for _ in figures)
    note = f"已读取 XLSX 的 {sheet_count} 个工作表。"
    if figures:
        note += f" 另提取了 {len(figures)} 张工作簿图片，追加到正文末尾。"
    return DocumentText(
        True,
        text=text,
        pages=sheet_count,
        message=note,
        truncated=truncated,
        figure_images=figures,
        figure_pages=figure_pages,
        extracted_format="xlsx",
    )


def _extract_xlsx_zip(
    path: Path,
    media_dir: Path,
    figures: list[str],
    figure_pages: list[int],
) -> DocumentText:
    """Zip fallback: shared strings in workbook order."""
    try:
        with zipfile.ZipFile(path) as archive:
            shared: list[str] = []
            if "xl/sharedStrings.xml" in archive.namelist():
                xml = archive.read("xl/sharedStrings.xml").decode("utf-8", errors="replace")
                for item in re.findall(r"<si>(.*?)</si>", xml, flags=re.DOTALL):
                    shared.append("".join(re.findall(r"<t[^>]*>(.*?)</t>", item, flags=re.DOTALL)))
            sheets = sorted(
                (name for name in archive.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", name)),
                key=lambda name: int(re.search(r"sheet(\d+)", name).group(1)),
            )
            lines: list[str] = []
            for sheet_index, name in enumerate(sheets, start=1):
                lines.append(f"【工作表 {sheet_index}】")
                xml = archive.read(name).decode("utf-8", errors="replace")
                for row in re.findall(r"<row\b[^>]*>(.*?)</row>", xml, flags=re.DOTALL):
                    cells: list[str] = []
                    for cell in re.findall(r"<c\b[^>]*?(?:/>|>.*?</c>)", row, flags=re.DOTALL):
                        value = re.search(r"<v>(.*?)</v>", cell, flags=re.DOTALL)
                        inline = re.search(r"<t[^>]*>(.*?)</t>", cell, flags=re.DOTALL)
                        raw = inline.group(1) if inline else (value.group(1) if value else "")
                        if 't="s"' in cell and raw.isdigit():
                            index = int(raw)
                            raw = shared[index] if index < len(shared) else ""
                        cells.append(html.unescape(raw))
                    if any(cell.strip() for cell in cells):
                        lines.append("\t".join(cells))
            media = sorted(name for name in archive.namelist() if name.startswith("xl/media/"))
            for index, name in enumerate(media[:MAX_MEDIA_FILES], start=1):
                suffix = _clean_suffix(name)
                target = Path(f"{_unique_prefix(path, media_dir)}-xlsx{index}{suffix}")
                saved = _save_media(archive.read(name), target)
                if saved is not None:
                    figures.append(str(saved))
                    figure_pages.append(0)
                    lines.append(FIGURE_MARKER)
            text, truncated = _bounded("\n".join(lines))
            if not text:
                return DocumentText(False, message="XLSX 里没有可读取的文字。", extracted_format="xlsx")
            return DocumentText(
                True,
                text=text,
                pages=len(sheets),
                message=f"已读取 XLSX 的 {len(sheets)} 个工作表。",
                truncated=truncated,
                figure_images=figures,
                figure_pages=figure_pages,
                extracted_format="xlsx",
            )
    except (zipfile.BadZipFile, OSError) as error:
        return DocumentText(False, message=f"XLSX 读取失败：{error}")


def _extract_csv(path: Path) -> DocumentText:
    try:
        if path.stat().st_size > 30 * 1024 * 1024:
            return DocumentText(False, message="CSV 文件超过 30 MB 限制。")
        text, truncated = _bounded(_decode(path.read_bytes()))
    except OSError as error:
        return DocumentText(False, message=f"读取失败：{error}")
    if not text:
        return DocumentText(False, message="CSV 内容为空。")
    return DocumentText(True, text=text, message="已读取 CSV 表格文字。", truncated=truncated, extracted_format="csv")


# ---------------------------------------------------------------------------
# Plain text, Markdown, JSON, HTML, RTF, ODT
# ---------------------------------------------------------------------------


def _extract_plain(path: Path, label: str = "文本") -> DocumentText:
    try:
        if path.stat().st_size > 30 * 1024 * 1024:
            return DocumentText(False, message=f"{label}文件超过 30 MB 限制。")
        text, truncated = _bounded(_decode(path.read_bytes()))
    except OSError as error:
        return DocumentText(False, message=f"读取失败：{error}")
    if not text:
        return DocumentText(False, message=f"{label}内容为空。")
    return DocumentText(True, text=text, message=f"已读取{label}内容。", truncated=truncated, extracted_format=path.suffix.lower().lstrip("."))


def _extract_html(path: Path, raster_dir: Path | None = None) -> DocumentText:
    try:
        raw = path.read_bytes()
    except OSError as error:
        return DocumentText(False, message=f"读取失败：{error}")
    text = _decode(raw)
    figures: list[str] = []
    figure_pages: list[int] = []
    media_dir = raster_dir or (path.parent / "pages")
    media_dir.mkdir(parents=True, exist_ok=True)
    for index, match in enumerate(
        re.finditer(r'<img[^>]+src="data:image/([a-zA-Z0-9]+);base64,([^"]+)"', text, flags=re.IGNORECASE),
        start=1,
    ):
        suffix = _clean_suffix(f".{match.group(1)}")
        target = Path(f"{_unique_prefix(path, media_dir)}-html{index}{suffix}")
        try:
            data = base64.b64decode(match.group(2), validate=False)
        except Exception:
            continue
        saved = _save_media(data, target)
        if saved is not None:
            figures.append(str(saved))
            figure_pages.append(0)
            text = text.replace(match.group(0), f"<p>{FIGURE_MARKER}</p>")
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"</(?:p|div|li|h[1-6]|tr)>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\r", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    bounded, truncated = _bounded(text)
    if not bounded:
        return DocumentText(False, message="HTML 里没有可读取的正文文字。")
    note = "已读取 HTML 正文。"
    if figures:
        note += f" 另提取了 {len(figures)} 张内嵌图片。"
    return DocumentText(
        True,
        text=bounded,
        message=note,
        truncated=truncated,
        figure_images=figures,
        figure_pages=figure_pages,
        extracted_format="html",
    )


def _extract_rtf(path: Path) -> DocumentText:
    try:
        text = _decode(path.read_bytes())
    except OSError as error:
        return DocumentText(False, message=f"读取失败：{error}")
    text = re.sub(r"\\'[0-9a-fA-F]{2}", " ", text)
    text = re.sub(r"\\u(-?\d+)\??", lambda match: chr(int(match.group(1)) % 65536), text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", " ", text)
    text = text.replace("\\{", "{").replace("\\}", "}").replace("\\\\", "\\")
    text = re.sub(r"[{}]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return DocumentText(False, message="RTF 里没有可读取的正文文字。")
    bounded, truncated = _bounded(text)
    return DocumentText(True, text=bounded, message="已读取 RTF 正文。", truncated=truncated, extracted_format="rtf")


def _extract_odt(path: Path, raster_dir: Path | None = None) -> DocumentText:
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("content.xml").decode("utf-8", errors="replace")
            media_dir = raster_dir or (path.parent / "pages")
            media_dir.mkdir(parents=True, exist_ok=True)
            figures: list[str] = []
            figure_pages: list[int] = []
            xml = re.sub(
                r"<draw:(?:frame|image)\b[^>]*>.*?</draw:(?:frame|image)>",
                f"\n{FIGURE_MARKER}\n",
                xml,
                flags=re.DOTALL,
            )
            media = sorted(name for name in archive.namelist() if name.startswith("Pictures/"))
            for index, name in enumerate(media[:MAX_MEDIA_FILES], start=1):
                suffix = _clean_suffix(name)
                target = Path(f"{_unique_prefix(path, media_dir)}-odt{index}{suffix}")
                saved = _save_media(archive.read(name), target)
                if saved is not None:
                    figures.append(str(saved))
                    figure_pages.append(0)
    except (KeyError, zipfile.BadZipFile, OSError) as error:
        return DocumentText(False, message=f"ODT 读取失败：{error}")
    xml = re.sub(r"</text:(?:p|h)>", "\n", xml)
    xml = re.sub(r"<text:tab[^>]*/>", "\t", xml)
    xml = re.sub(r"<text:line-break[^>]*/>", "\n", xml)
    text = re.sub(r"<[^>]+>", "", xml)
    text = html.unescape(text).replace("\r", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return DocumentText(False, message="ODT 里没有可读取的正文文字。")
    bounded, truncated = _bounded(text)
    note = "已读取 ODT 正文。"
    if figures:
        note += f" 另提取了 {len(figures)} 张内嵌图片。"
    return DocumentText(
        True,
        text=bounded,
        message=note,
        truncated=truncated,
        figure_images=figures,
        figure_pages=figure_pages,
        extracted_format="odt",
    )


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def extract_document(path: Path, *, raster_dir: Path | None = None) -> DocumentText:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf(path, raster_dir=raster_dir)
    if suffix == ".docx":
        return _extract_docx(path, raster_dir=raster_dir)
    if suffix == ".pptx":
        return _extract_pptx(path, raster_dir=raster_dir)
    if suffix == ".xlsx":
        return _extract_xlsx(path, raster_dir=raster_dir)
    if suffix == ".odt":
        return _extract_odt(path, raster_dir=raster_dir)
    if suffix == ".csv":
        return _extract_csv(path)
    if suffix in {".html", ".htm"}:
        return _extract_html(path, raster_dir=raster_dir)
    if suffix == ".rtf":
        return _extract_rtf(path)
    if suffix in LEGACY_FORMATS:
        return DocumentText(False, message=LEGACY_FORMATS[suffix])
    if suffix in IMAGE_SUFFIXES:
        return DocumentText(False, message="这是图片，交给视觉模型按页面理解。")
    if suffix not in {".txt", ".json", ".md"}:
        return DocumentText(
            False,
            message=(
                f"暂不支持读取 {suffix or '未知'} 文件。"
                "目前支持 PDF、DOCX、PPTX、XLSX、ODT、TXT、MD、CSV、JSON、HTML、RTF 和常见图片。"
            ),
        )
    return _extract_plain(path, label="文本")


def scene_from_text(text: str) -> dict[str, Any] | None:
    """Return a scene object when the text is a scene JSON document.

    Accepts either a bare scene (``{"title": ..., "blocks": [...]}``) or a
    wrapper with a ``scene`` key.  Anything else is ignored; this function
    never guesses a structure from prose.
    """
    stripped = text.strip()
    if not stripped.startswith("{"):
        return None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    candidate = payload.get("scene") if isinstance(payload.get("scene"), dict) else payload
    if not isinstance(candidate, dict):
        return None
    blocks = candidate.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        return None
    return candidate
