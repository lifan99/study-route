from contextlib import closing
from io import BytesIO

import pypdfium2 as pdfium
import pytest
from PIL import ImageChops
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject
from reportlab.pdfgen.canvas import Canvas
from test_app import api, project


def original(text="Original example.", rotation=90):
    raw = BytesIO()
    doc = Canvas(raw, pagesize=(400, 600), invariant=True)
    doc.drawString(100, 300, "Cover")
    doc.showPage()
    # Registration marks stay visible across the four screen orientations.
    doc.setFillColorRGB(0.8, 0.1, 0.1)
    doc.rect(184, 200, 46, 118, stroke=0, fill=1)
    doc.setFillColorRGB(0, 0, 0)
    doc.drawString(150, 240, text)
    doc.showPage()
    doc.showPage()  # genuine blank page
    doc.save()
    writer = PdfWriter(clone_from=BytesIO(raw.getvalue()))
    detail = writer.pages[1]
    detail.cropbox = RectangleObject([40, 80, 360, 480])
    detail.rotate(rotation)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def render(raw, page_index):
    with pdfium.PdfDocument(raw) as doc, closing(doc[page_index]) as page:
        with closing(page.render(scale=1)) as bitmap, bitmap.to_pil() as image:
            return image.copy()


def version_path(client, pid, raw):
    res = client.post(f"/api/projects/{pid}/materials", files={"file": ("lesson.pdf", raw)})
    assert res.status_code == 201, res.text
    doc = res.json()
    return f"/api/projects/{pid}/materials/{doc['id']}/versions/{doc['version']}"


@pytest.mark.parametrize(
    ("rotation", "bounds"),
    [
        (0, [120, 280, 280, 380]),
        (90, [120, 180, 200, 380]),
        (180, [120, 180, 280, 280]),
        (270, [200, 180, 280, 380]),
    ],
)
def test_region_checks_physical_page_and_retires_replaced_document(tmp_path, rotation, bounds):
    with api(tmp_path) as client:
        pid = project(client)
        raw = original(rotation=rotation)
        base = version_path(client, pid, raw)
        region = "/pages/2/region?left=0.25&top=0.25&right=0.75&bottom=0.5"
        res = client.get(base + region)
        assert res.status_code == 200, res.text
        assert res.headers["content-type"] == "application/pdf"
        pages = PdfReader(BytesIO(res.content)).pages
        assert len(pages) == 1
        assert "Original example." in pages[0].extract_text()
        assert "Revised" not in pages[0].extract_text()
        assert pages[0].rotation == rotation
        assert list(pages[0].cropbox) == list(pages[0].mediabox) == bounds
        source = render(raw, 1)
        expected = source.crop(
            (source.width // 4, source.height // 4, 3 * source.width // 4, source.height // 2)
        )
        result = render(res.content, 0)
        assert any(lo < hi for lo, hi in expected.getextrema())  # this crop contains a visible mark
        assert result.size == expected.size
        assert ImageChops.difference(result, expected).getbbox() is None
        assert client.get(base + "/pdf").content == raw
        revised = original("Revised example.", rotation)
        latest = version_path(client, pid, revised)
        assert latest != base
        assert client.get(base + region).status_code == 409
        assert client.get(base + "/pdf").status_code == 409
        assert client.get(latest + "/pdf").content == revised


def test_region_bounds_and_edition_are_checked(tmp_path):
    with api(tmp_path) as client:
        pid, other = project(client), project(client, "另一项目")
        base = version_path(client, pid, original())
        query = "?left=0&top=0&right=1&bottom=1"
        suffix = "/pages/2/region"
        assert client.get(base.replace(pid, other) + suffix + query).status_code == 404
        assert client.get(base.rsplit("/", 1)[0] + "/missing" + suffix + query).status_code == 404
        assert client.get(base + "/pages/4/region" + query).status_code == 404
        assert client.get(base + "/pages/0/region" + query).status_code == 422
        for invalid in (
            "",
            query.replace("right=1", "right=0"),
            query.replace("top=0", "top=-1"),
            query.replace("left=0", "left=nan"),
            query.replace("bottom=1", "bottom=2"),
        ):
            assert client.get(base + suffix + invalid).status_code == 422


def test_quality_report_uses_edition_scope_and_slices_only_reported_issues(tmp_path):
    with api(tmp_path) as client:
        pid, other = project(client), project(client, "另一项目")
        base = version_path(client, pid, original())
        latest = version_path(client, pid, original("Revised"))
        assert latest != base
        assert client.get(base + "/quality").status_code == 409
        url = latest + "/quality"
        response = client.get(url)
        assert response.status_code == 200
        total = response.json()["total"]
        all_issues = []
        for offset in range(0, total, 5):
            chunk = client.get(url, params={"offset": offset, "limit": 5}).json()
            assert chunk["total"] == total
            assert len(chunk["issues"]) == min(5, total - offset)
            all_issues.extend(chunk["issues"])
        assert any(i["page"] == 3 and i["kind"] == "blank" for i in all_issues)
        assert all(i["page"] != 1 for i in all_issues)
        assert client.get(url + "?limit=1").json()["issues"] == all_issues[:1]
        assert client.get(url, params={"offset": total}).json() == {"issues": [], "total": total}
        assert client.get(url + "?limit=0").status_code == 422
        assert client.get(url.replace(pid, other)).status_code == 404
        assert client.get(base.rsplit("/", 1)[0] + "/missing/quality").status_code == 404


def test_ocr_requires_scoped_page_and_complete_region_before_engine_use(tmp_path):
    with api(tmp_path) as client:
        pid, other = project(client), project(client, "其他")
        base = version_path(client, pid, original())
        url = base + "/pages/2/ocr"
        assert client.post(url.replace(pid, other)).status_code == 404
        assert client.post(url + "?top=0").status_code == 422
        assert client.post(url + "?left=1&top=0&right=0&bottom=1").status_code == 422
        assert client.post(base + "/pages/4/ocr").status_code == 404
        assert client.post(url, headers={"Origin": "https://other.example"}).status_code == 403


def test_explicit_ocr_reads_the_requested_version_and_leaves_no_turn(tmp_path, monkeypatch):
    from study_route.materials import ocr

    raw = original("Earlier edition")
    calls = []

    def recognize(path, page, box):
        calls.append((path.read_bytes(), page, box))
        return "Candidate words"

    monkeypatch.setattr(ocr, "recognize_region", recognize)
    with api(tmp_path) as client:
        pid = project(client)
        base = version_path(client, pid, raw)
        updated = original("New edition")
        latest = version_path(client, pid, updated)
        assert client.post(base + "/pages/2/ocr").status_code == 409
        assert calls == []
        url = latest + "/pages/2/ocr"
        assert client.post(url).json() == {"text": "Candidate words"}
        assert client.post(url + "?left=0&top=0.2&right=1&bottom=0.5").json() == {
            "text": "Candidate words"
        }
        assert calls == [(updated, 2, None), (updated, 2, (0, 0.2, 1, 0.5))]
        assert client.get(f"/api/projects/{pid}").json()["turns"] == []

        def unavailable(*args):
            raise ocr.OcrUnavailable("请安装本机 OCR 语言包。")

        monkeypatch.setattr(ocr, "recognize_region", unavailable)
        res = client.post(url)
        assert res.status_code == 503 and "语言包" in res.json()["detail"]
