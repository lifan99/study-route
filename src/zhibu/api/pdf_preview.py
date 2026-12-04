"""Create a one-page PDF view of a region in displayed, top-left page coordinates."""

from io import BytesIO
from pathlib import Path

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import RectangleObject


def read_page(reader: PdfReader, number: int) -> PageObject:
    if not 1 <= number <= len(reader.pages):
        raise KeyError("此版本中找不到这一页。")
    return reader.pages[number - 1]


def region_pdf(path: Path, number: int, box: tuple[float, float, float, float]) -> bytes:
    with path.open("rb") as original:
        reader = PdfReader(original)
        page = read_page(reader, number)
        crop, media = page.cropbox, page.mediabox
        x, y = max(crop.left, media.left), max(crop.bottom, media.bottom)
        width = min(crop.right, media.right) - x
        height = min(crop.top, media.top) - y
        if width <= 0 or height <= 0 or page.rotation % 90:
            raise ValueError("此页的显示范围异常，请查看原页。")
        left, top, right, bottom = box
        # Map the rotated screen rectangle back to the original bottom-left PDF frame.
        match page.rotation % 360:
            case 0:
                bounds = (left, 1 - bottom, right, 1 - top)
            case 90:
                bounds = (top, left, bottom, right)
            case 180:
                bounds = (1 - right, top, 1 - left, bottom)
            case 270:
                bounds = (1 - bottom, 1 - right, 1 - top, 1 - left)
        x0, y0, x1, y1 = bounds
        rect = RectangleObject((x + width * x0, y + height * y0, x + width * x1, y + height * y1))
        writer = PdfWriter()
        output_page = writer.add_page(page)
        output_page.cropbox = output_page.mediabox = rect
        output = BytesIO()
        writer.write(output)
        return output.getvalue()
