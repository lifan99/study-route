"""Probe the installed local OCR with a raster-only synthetic handout."""

from io import BytesIO

import pytest
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from test_app import api
from test_quiz_workflow import setup_quiz


def test_scanned_handout_real_engine_and_original(tmp_path):
    pixels = Image.new("RGB", (760, 160), "white")
    ImageDraw.Draw(pixels).text(
        (32, 36), "SAMPLE ROCK 27", font=ImageFont.load_default(size=64), fill="black"
    )
    file = BytesIO()
    page = Canvas(file, pagesize=pixels.size, invariant=True)
    page.drawImage(ImageReader(pixels), 0, 0, 760, 160)
    page.save()
    with api(tmp_path) as c:
        url, _ = setup_quiz(c)
        m = (
            c.post(url + "/materials", files={"file": ("scan.pdf", file.getvalue())})
            .raise_for_status()
            .json()
        )
        base = url + "/materials/" + m["id"] + "/versions/" + m["version"]
        assert c.get(base + "/original").content == file.getvalue()
        assert not any(
            b["evidence_use"] == "eligible" for b in c.get(base + "/units/1").json()["blocks"]
        )
        result = c.post(base + "/pages/1/ocr")
        if result.status_code == 503:
            message = result.json()["detail"]
            assert "OCR" in message or "识别" in message
            pytest.skip(message)
        assert "ROCK" in result.raise_for_status().json()["text"].upper()
