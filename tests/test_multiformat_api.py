from dataclasses import replace
from io import BytesIO
from pathlib import Path

from PIL import Image
from portable_multiformat import fixtures
from test_app import api, pdf, project

from study_route.materials import formats
from study_route.materials.formats import parser_version


def upload(client, pid, name, raw):
    item = client.post(f"/api/projects/{pid}/materials", files={"file": (name, raw)})
    assert item.status_code == 201, item.text
    m = item.json()
    return f"/api/projects/{pid}/materials/{m['id']}/versions/{m['version']}"


def test_server_advertises_accepted_formats_and_openapi(tmp_path):
    with api(tmp_path) as client:
        response = client.get("/api/material-formats")
        assert response.status_code == 200
        assert {".pdf", ".pptx", ".docx", ".txt", ".md", ".epub", ".jpg", ".xlsx", ".tsv"} <= set(
            response.json()["extensions"]
        )
        schema = client.get("/openapi.json").json()["components"]["schemas"]
        for name in ("Citation", "PageIssue"):
            assert "locator" in schema[name]["properties"]


def test_reviewing_a_specific_structured_quote_uses_its_authorized_edition(tmp_path):
    with api(tmp_path) as client:
        pid, other = project(client), project(client, "别的项目")
        raw = "# 动力学\n\n旧版的引文 <标签>，& 原位置。".encode()
        base = upload(client, pid, "速度.md", raw)
        download = client.get(base + "/original")
        assert download.content == raw and "attachment" in download.headers["content-disposition"]
        unit = client.get(base + "/units/2").raise_for_status().json()
        block = unit["blocks"][0]
        assert block["locator"]["start_line"] == 3
        url = base + "/units/2/view"
        view = client.get(
            url, params={"passage_id": block["id"], "parser": parser_version("md")}
        ).raise_for_status()
        assert "&lt;标签&gt;" in view.text and "第 3 行" in view.text
        assert 'aria-current="location"' in view.text and "New edition." not in view.text
        assert (
            client.get(base + "/units/1/view", params={"passage_id": block["id"]}).status_code
            == 404
        )
        assert client.get(base + "/units/2/view?parser=unknown").status_code == 404
        assert client.get(base + "/units/999").status_code == 404
        for suffix in ("/original", "/units/2", "/units/2/view"):
            assert client.get(base.replace(pid, other) + suffix).status_code == 404
        assert client.get(base + "/image").status_code == 404
        newer = upload(client, pid, "速度.md", b"New edition.")
        assert base != newer
        assert client.get(base + "/original").status_code == 409
        assert client.get(url, params={"passage_id": block["id"]}).status_code == 409
        assert client.get(newer + "/original").content == b"New edition."


def test_image_preview_region_and_opt_in_ocr_share_original_scope(tmp_path, monkeypatch):
    from study_route.materials import images

    raw = BytesIO()
    Image.new("RGB", (80, 60), "white").save(raw, format="PNG")
    calls = []

    def recognize(path, box=None):
        calls.append((path.read_bytes(), box))
        return "试读文本"

    monkeypatch.setattr(images, "recognize_region", recognize)
    with api(tmp_path) as client:
        pid, other = project(client), project(client, "别的项目")
        base = upload(client, pid, "笔记.png", raw.getvalue())
        params = {"left": 0.25, "top": 0.5, "right": 0.75, "bottom": 1}
        preview = client.get(base + "/image", params=params).raise_for_status()
        assert Image.open(BytesIO(preview.content)).size == (40, 30)
        assert not calls
        assert client.post(base + "/image/ocr?top=0.2").status_code == 422
        assert client.post(base.replace(pid, other) + "/image/ocr").status_code == 404
        assert client.post(base + "/image/ocr", params=params).raise_for_status().json() == {
            "text": "试读文本"
        }
        assert calls == [(raw.getvalue(), (0.25, 0.5, 0.75, 1))]


def test_every_advertised_suffix_uploads_and_opens_its_registered_preview(tmp_path):
    samples = {"lecture.pdf": pdf(), **fixtures()}
    with api(tmp_path) as client:
        policy = client.get("/api/material-formats").raise_for_status().json()
        assert sorted(policy["extensions"]) == sorted(Path(name).suffix for name in samples)
        pid = project(client)
        for name, raw in samples.items():
            edition = upload(client, pid, name, raw)
            suffix = Path(name).suffix[1:]
            fmt = {"jpg": "jpeg", "markdown": "md"}.get(suffix, suffix)
            preview = policy["previews"][fmt]
            if fmt == "pdf":
                assert preview == "pdf"
                assert client.get(edition + "/pdf").raise_for_status().content == raw
            elif fmt in {"png", "jpeg"}:
                assert preview == "image"
                image = client.get(edition + "/image").raise_for_status()
                assert Image.open(BytesIO(image.content)).format == "PNG"
            else:
                assert preview == "structure"
                view = client.get(edition + "/units/1/view", params={"parser": parser_version(fmt)})
                assert view.raise_for_status().headers["content-type"].startswith("text/html")
        materials = client.get(f"/api/projects/{pid}/materials").raise_for_status().json()
        assert {m["format"] for m in materials} == set(policy["previews"])


def test_one_registry_entry_drives_acceptance_reader_version_and_preview(tmp_path, monkeypatch):
    # Register a new name for PNG only in the table. Its stored original has a new suffix too.
    monkeypatch.setitem(
        formats.FORMATS,
        "photo",
        replace(formats.FORMATS["png"], extensions=(".photo",), version="photo-test"),
    )
    raw = BytesIO()
    Image.new("RGB", (5, 3)).save(raw, format="PNG")
    with api(tmp_path) as client:
        pid = project(client)
        policy = client.get("/api/material-formats").raise_for_status().json()
        assert ".photo" in policy["extensions"] and policy["previews"]["photo"] == "image"
        edition = upload(client, pid, "capture.PHOTO", raw.getvalue())
        report = (
            client.get(edition + "/units/1", params={"parser": "photo-test"})
            .raise_for_status()
            .json()
        )
        assert report["issues"][0]["kind"] == "needs_ocr"
        assert client.get(edition + "/units/1?parser=png-1").status_code == 404
        assert Image.open(
            BytesIO(client.get(edition + "/image").raise_for_status().content)
        ).size == (5, 3)
        assert client.get(edition + "/pdf").status_code == 404
