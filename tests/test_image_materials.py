from io import BytesIO

import pytest
from PIL import Image


def photo(format="JPEG", orientation=None):
    raw = BytesIO()
    with Image.new("RGB", (100, 60), "white") as image:
        image.paste("black", (0, 0, 50, 60))
        options = {}
        if orientation:
            tags = Image.Exif()
            tags[274] = orientation
            options["exif"] = tags
        image.save(raw, format=format, **options)
    return raw.getvalue()


@pytest.mark.parametrize("format", ["PNG", "JPEG"])
def test_upload_creates_only_a_located_visual_gap_without_invoking_ocr(format):
    from study_route.materials import images

    document = images.parse(photo(format))
    assert document.units == 1
    assert not document.blocks
    assert len(document.issues) == 1
    gap = document.issues[0]
    assert gap.kind == "needs_ocr"
    assert gap.locator["unit"] == 1
    assert gap.locator["kind"] == "image"
    assert gap.locator["box"] == [0, 0, 1, 1]


def test_preview_and_regional_ocr_use_the_same_oriented_photo_pixels(tmp_path, monkeypatch):
    from study_route.materials import images, ocr

    path = tmp_path / "board.jpg"
    path.write_bytes(photo(orientation=6))
    with Image.open(BytesIO(images.preview_png(path))) as preview:
        assert preview.size == (60, 100)
        assert preview.convert("L").getpixel((30, 25)) < 20
        assert preview.convert("L").getpixel((30, 75)) > 235
        assert not preview.getexif()

    def local_engine(png):
        with Image.open(BytesIO(png)) as crop:
            assert crop.size == (60, 50)
            assert crop.convert("L").getpixel((30, 25)) < 20
        return " 黑板草稿 "

    monkeypatch.setattr(ocr, "_recognize_png", local_engine)
    assert images.recognize_region(path, (0, 0, 1, 0.5)) == "黑板草稿"


def test_engine_missing_keeps_original_available(tmp_path, monkeypatch):
    from study_route.materials import images, ocr

    path = tmp_path / "board.png"
    path.write_bytes(photo("PNG"))
    monkeypatch.setattr(ocr.os, "name", "posix")
    monkeypatch.setattr(ocr.shutil, "which", lambda _: None)
    with pytest.raises(ocr.OcrUnavailable, match="OCR"):
        images.recognize_region(path, None)
    with Image.open(BytesIO(images.preview_png(path))) as preview:
        assert preview.size == (100, 60)


@pytest.mark.parametrize("bad", [b"missing", photo("GIF"), photo()[:150]])
def test_reject_unreadable_or_unsupported_image_bytes(bad):
    from study_route.materials import images

    with pytest.raises(ValueError):
        images.parse(bad)


@pytest.mark.parametrize("box", [(0, 0, 1, 1.1), (float("nan"), 0, 1, 1), (0, 0.5, 1, 0.5)])
def test_invalid_image_region_cannot_reach_ocr(tmp_path, monkeypatch, box):
    from study_route.materials import images, ocr

    path = tmp_path / "board.png"
    path.write_bytes(photo("PNG"))
    monkeypatch.setattr(ocr, "_recognize_png", lambda _: pytest.fail("无效区域进入 OCR"))
    with pytest.raises(ValueError):
        images.recognize_region(path, box)


def test_crop_preserves_local_detail_on_a_photo_wider_than_the_default_preview(tmp_path):
    from study_route.materials import images

    path = tmp_path / "board.png"
    with Image.new("RGB", (4000, 200), "white") as source:
        source.save(path)
    with Image.open(BytesIO(images.preview_png(path))) as preview:
        assert preview.size == (2400, 120)
    with Image.open(BytesIO(images.preview_png(path, (0, 0, 0.25, 1)))) as crop:
        assert crop.size == (1000, 200)


def test_animated_png_is_not_reduced_silently_to_first_frame():
    from study_route.materials import images

    result = BytesIO()
    with Image.new("RGB", (30, 40), "white") as a, Image.new("RGB", (30, 40), "black") as b:
        a.save(result, format="PNG", save_all=True, append_images=[b])
    with pytest.raises(ValueError, match="静态"):
        images.parse(result.getvalue())


def test_declared_png_rejects_a_real_jpeg_without_replacing_the_old_edition(tmp_path):
    from contextlib import closing

    from study_route.db import connect
    from study_route.materials import library

    with closing(connect(tmp_path)) as db, db:
        library.init_db(db)
        original = library.ingest(db, tmp_path, "project", "黑板.png", photo("PNG"))
        with pytest.raises(ValueError):
            library.ingest(db, tmp_path, "project", "黑板.png", photo("JPEG"))
        assert library.list_materials(db, "project")[0]["version"] == original["version"]
