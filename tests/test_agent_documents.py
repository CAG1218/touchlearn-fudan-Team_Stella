from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests import EXAMPLES  # noqa: F401  (ensures src is on sys.path)

from touchlearn.agent.documents import extract_document, scene_from_text


class DocumentTextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_reads_utf8_text(self) -> None:
        path = self.root / "worksheet.txt"
        path.write_text("画出函数 y=x^2-2x-3 的图像。", encoding="utf-8")
        result = extract_document(path)
        self.assertTrue(result.ok)
        self.assertIn("x^2-2x-3", result.text)
        self.assertEqual(result.metadata()["chars"], len(result.text))

    def test_reads_gb18030_text(self) -> None:
        path = self.root / "gb.txt"
        path.write_bytes("串联电路：电池、开关、电阻。".encode("gb18030"))
        result = extract_document(path)
        self.assertTrue(result.ok)
        self.assertIn("电池", result.text)

    def test_empty_text_is_reported(self) -> None:
        path = self.root / "empty.txt"
        path.write_text("   \n", encoding="utf-8")
        result = extract_document(path)
        self.assertFalse(result.ok)
        self.assertIn("为空", result.message)

    def test_scene_from_text_accepts_bare_and_wrapped(self) -> None:
        bare = '{"title":"T","blocks":[{"id":"a","primitives":[{"type":"circle","cx":50,"cy":50,"r":10}]}]}'
        wrapped = '{"scene":' + bare + "}"
        self.assertEqual(scene_from_text(bare)["title"], "T")
        self.assertEqual(scene_from_text(wrapped)["title"], "T")
        self.assertIsNone(scene_from_text("画一个三角形"))
        self.assertIsNone(scene_from_text('{"title":"T","blocks":[]}'))

    def test_pdf_without_text_layer_is_reported(self) -> None:
        try:
            from pypdf import PdfWriter
        except ImportError:
            self.skipTest("pypdf not installed")
        path = self.root / "scan.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        with path.open("wb") as handle:
            writer.write(handle)
        result = extract_document(path)
        self.assertFalse(result.ok)
        self.assertIn("扫描件", result.message)

    def test_scanned_pdf_is_rasterized_for_the_vision_model(self) -> None:
        try:
            import pymupdf
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("pymupdf / Pillow not installed")
        image_path = self.root / "page.png"
        image = Image.new("L", (600, 800), 255)
        draw = ImageDraw.Draw(image)
        draw.rectangle((70, 90, 530, 330), fill=0)
        draw.line((90, 420, 510, 420), fill=0, width=8)
        image.save(image_path)

        document = pymupdf.open()
        page = document.new_page(width=595, height=842)
        page.insert_image(page.rect, filename=str(image_path))
        path = self.root / "scanned.pdf"
        document.save(path)
        document.close()

        result = extract_document(path)
        self.assertTrue(result.ok)
        self.assertTrue(result.rasterized)
        self.assertEqual(len(result.page_images), 1)
        self.assertTrue(Path(result.page_images[0]).is_file())
        self.assertIn("视觉模型", result.message)
        self.assertEqual(result.metadata()["page_images"], 1)


def _ink_image(path: Path) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (320, 200), "white")
    draw = ImageDraw.Draw(image)
    draw.line((30, 170, 280, 30), fill="black", width=4)
    draw.line((30, 170, 290, 170), fill="black", width=4)
    draw.rectangle((150, 60, 230, 110), outline="black", width=4)
    image.save(path)


class EmbeddedFigureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_docx_body_text_and_picture_share_one_document(self) -> None:
        try:
            from docx import Document
            from docx.shared import Inches
        except ImportError:
            self.skipTest("python-docx not installed")
        image = self.root / "slope.png"
        _ink_image(image)
        path = self.root / "physics.docx"
        document = Document()
        document.add_paragraph("如图，物体沿斜面匀速上滑。")
        document.add_picture(str(image), width=Inches(2))
        document.add_paragraph("A、30 N")
        document.save(path)

        result = extract_document(path, raster_dir=self.root / "pages")
        self.assertTrue(result.ok)
        self.assertIn("沿斜面匀速上滑", result.text)
        self.assertIn("[[图]]", result.text)
        self.assertEqual(len(result.figure_images), 1)
        self.assertTrue(Path(result.figure_images[0]).is_file())

    def test_pptx_slide_text_and_picture(self) -> None:
        try:
            from pptx import Presentation
            from pptx.util import Inches
        except ImportError:
            self.skipTest("python-pptx not installed")
        image = self.root / "figure.png"
        _ink_image(image)
        path = self.root / "lesson.pptx"
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
        box.text_frame.text = "实验装置说明"
        slide.shapes.add_picture(str(image), Inches(1), Inches(2), width=Inches(3))
        presentation.save(path)

        result = extract_document(path, raster_dir=self.root / "pages")
        self.assertTrue(result.ok)
        self.assertIn("实验装置说明", result.text)
        self.assertIn("[[图]]", result.text)
        self.assertEqual(len(result.figure_images), 1)

    def test_xlsx_cells_and_picture(self) -> None:
        try:
            from openpyxl import Workbook
            from openpyxl.drawing.image import Image as XLImage
        except ImportError:
            self.skipTest("openpyxl not installed")
        image = self.root / "chart.png"
        _ink_image(image)
        path = self.root / "data.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet["A1"] = "测量数据"
        sheet["A2"] = "5.0 N"
        sheet.add_image(XLImage(str(image)), "A5")
        workbook.save(path)

        result = extract_document(path, raster_dir=self.root / "pages")
        self.assertTrue(result.ok)
        self.assertIn("测量数据", result.text)
        self.assertIn("[[图]]", result.text)
        self.assertEqual(len(result.figure_images), 1)

    def test_pdf_text_page_with_vector_figure_keeps_both(self) -> None:
        try:
            import pymupdf
        except ImportError:
            self.skipTest("pymupdf not installed")
        path = self.root / "text-and-figure.pdf"
        document = pymupdf.open()
        page = document.new_page(width=595, height=842)
        page.insert_text((72, 90), "Work and energy theorem")
        page.insert_text((72, 120), "A body slides up a slope at constant speed.")
        # A sizeable vector figure: 6% of the page area, above the detector.
        for x1, y1, x2, y2 in (
            (120, 300, 420, 300),
            (120, 300, 120, 480),
            (120, 480, 420, 480),
            (420, 300, 420, 480),
            (120, 480, 420, 300),
        ):
            page.draw_line((x1, y1), (x2, y2), width=2)
        document.save(path)
        document.close()

        result = extract_document(path, raster_dir=self.root / "pages")
        self.assertTrue(result.ok)
        self.assertIn("Work and energy", result.text)
        self.assertIn("[[图]]", result.text)
        self.assertEqual(len(result.figure_images), 1)
        self.assertEqual(result.figure_pages, [1])



if __name__ == "__main__":
    unittest.main()
