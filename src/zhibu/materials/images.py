"""Single-frame classroom photographs. Preview and OCR share display-space coordinates."""

import math
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from . import ocr
from .document import Document, Gap

# A compressed classroom photo can otherwise allocate hundreds of MB at decode time.
_MAX_PIXELS = 32_000_000
_PREVIEW_EDGE = 2400


@contextmanager
def _opened(source: BytesIO | Path):
    try:
        with Image.open(source, formats=("JPEG", "PNG")) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise ValueError("图片像素过多，请缩小原图后再导入。")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("请选择单张静态图片。")
            image.load()
            yield image
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取这张 PNG 或 JPEG 图片。") from exc


def parse(raw: bytes, *, expected_format: str | None = None) -> Document:
    with _opened(BytesIO(raw)) as image:
        if expected_format is not None and image.format.lower() != expected_format:
            raise ValueError("图片内容与文件扩展名不符，请核对后重新导入。")
        # Keep the original bytes untouched. Locators use the displayed dimensions.
        width, height = image.size
        if image.getexif().get(274) in (5, 6, 7, 8):
            width, height = height, width
    locator = {
        "kind": "image",
        "unit": 1,
        "label": "原图",
        "box": [0.0, 0.0, 1.0, 1.0],
        "width": width,
        "height": height,
    }
    return Document(1, [], [Gap("needs_ocr", locator)])


def preview_png(path: Path, box: ocr.Box | None = None) -> bytes:
    """Render an authorized original or selection with EXIF orientation applied."""
    left, top, right, bottom = box if box is not None else (0.0, 0.0, 1.0, 1.0)
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError("所选区域不在原图内。")

    with _opened(path) as image:
        ImageOps.exif_transpose(image, in_place=True)
        width, height = image.size
        region = (
            math.floor(left * width),
            math.floor(top * height),
            math.ceil(right * width),
            math.ceil(bottom * height),
        )
        with image.crop(region) as crop:
            crop.thumbnail((_PREVIEW_EDGE, _PREVIEW_EDGE), Image.Resampling.LANCZOS)
            # Preserve PNG transparency and resolve JPEG CMYK for browser display.
            mode = "RGBA" if ("A" in crop.getbands() or "transparency" in crop.info) else "RGB"
            with crop.convert(mode) as preview:
                preview.info.clear()
                buffer = BytesIO()
                preview.save(buffer, format="PNG")
                return buffer.getvalue()


def recognize_region(path: Path, box: ocr.Box | None = None) -> str:
    """Return a local OCR draft only when the user selects the action."""
    return ocr.recognize_rendered(lambda: preview_png(path, box))
