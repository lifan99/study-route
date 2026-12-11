"""Render only the requested displayed region before using an explicitly invoked OCR engine."""

from io import BytesIO

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject
from reportlab.pdfgen.canvas import Canvas


def two_color_pdf(tmp_path, rotate=False):
    buf = BytesIO()
    paper = Canvas(buf, pagesize=(120, 80), invariant=True)
    paper.setFillColorRGB(0, 0, 0)
    paper.rect(10, 15, 50, 60, fill=1, stroke=0)
    paper.showPage()
    paper.setFillColorRGB(0, 0, 0)
    paper.rect(60, 15, 50, 60, fill=1, stroke=0)
    paper.save()
    writer = PdfWriter()
    for page in PdfReader(buf).pages:
        page.cropbox = RectangleObject((10, 15, 110, 75))
        if rotate:
            page.rotate(90)
        writer.add_page(page)
    doc = tmp_path / "scanned.pdf"
    writer.write(doc)
    return doc


@pytest.mark.parametrize(
    ("page", "rotate", "box", "dark"),
    [
        (1, False, (0, 0, 0.5, 1), True),
        (2, False, (0, 0, 0.5, 1), False),
        (1, True, (0, 0, 1, 0.5), True),
        (1, True, (0, 0.5, 1, 1), False),
    ],
)
def test_only_pixels_from_requested_page_and_visual_box_reach_engine(
    tmp_path, monkeypatch, page, rotate, box, dark
):
    from study_route.materials import ocr

    def engine(data):
        with Image.open(BytesIO(data)) as image:
            midpoint = image.convert("L").getpixel((image.width // 2, image.height // 2))
            assert (midpoint < 128) == dark
        return "  草稿\n第二行  "

    monkeypatch.setattr(ocr, "_recognize_png", engine)
    assert ocr.recognize_region(two_color_pdf(tmp_path, rotate), page, box) == "草稿\n第二行"


@pytest.mark.parametrize(
    ("page", "box"),
    [(0, None), (3, None), (1, (0, 0, float("nan"), 1)), (1, (0, 0, 0, 1)), (1, (0, 0, 1, 2))],
)
def test_invalid_region_never_invokes_ocr(tmp_path, monkeypatch, page, box):
    from study_route.materials import ocr

    monkeypatch.setattr(ocr, "_recognize_png", lambda _: pytest.fail("Invalid region reached OCR"))
    with pytest.raises(ValueError):
        ocr.recognize_region(two_color_pdf(tmp_path), page, box)


def test_large_page_is_downsampled_before_engine(tmp_path, monkeypatch):
    from study_route.materials import ocr

    doc = tmp_path / "large.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=50000, height=50000)
    writer.write(doc)

    def engine(data):
        with Image.open(BytesIO(data)) as image:
            assert max(image.size) <= 2400
        return ""

    monkeypatch.setattr(ocr, "_recognize_png", engine)
    assert ocr.recognize_region(doc, 1, None) == ""


def test_missing_local_engine_has_actionable_message(tmp_path, monkeypatch):
    from study_route.materials import ocr

    monkeypatch.setattr(ocr.shutil, "which", lambda _: None)
    with pytest.raises(ocr.OcrUnavailable, match="OCR|语言"):
        ocr._tesseract_png(b"image")


def test_small_region_of_a_large_page_keeps_enough_pixels_to_read(tmp_path, monkeypatch):
    from study_route.materials import ocr

    doc = tmp_path / "poster.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=50000, height=50000)
    writer.write(doc)

    def engine(data):
        with Image.open(BytesIO(data)) as image:
            assert min(image.size) >= 149
        return ""

    monkeypatch.setattr(ocr, "_recognize_png", engine)
    assert ocr.recognize_region(doc, 1, (0, 0, 0.001, 0.001)) == ""


def test_excessive_parallel_recognition_does_not_start_another_engine(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    from study_route.materials import ocr

    ready = Barrier(3)
    release = Event()

    def engine(data):
        ready.wait(timeout=5)
        release.wait(timeout=5)
        return "draft"

    monkeypatch.setattr(ocr, "_recognize_png", engine)
    doc = two_color_pdf(tmp_path)
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(ocr.recognize_region, doc, 1, None) for _ in range(2)]
        ready.wait(timeout=5)
        try:
            with pytest.raises(ocr.OcrUnavailable, match="稍后"):
                ocr.recognize_region(doc, 1, None)
        finally:
            release.set()
        assert [future.result() for future in futures] == ["draft", "draft"]
