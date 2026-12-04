import io

import pytest
from pypdf import PdfReader
from test_app import api, pdf
from test_quiz_workflow import setup_quiz
from test_reading_notebook import BookAuthor


def test_native_pdf_and_markdown_contain_margin_and_pointer(tmp_path):
    with api(tmp_path) as c:
        u, _ = setup_quiz(c)
        m = c.post(u + "/materials", files={"file": ("source.pdf", pdf())}).json()
        url = u + "/materials/" + m["id"] + "/versions/" + m["version"]
        p = c.get(url + "/units/1").json()["blocks"][0]
        c.post(
            u + "/annotations",
            json={
                "source": {
                    "material_id": m["id"],
                    "version": m["version"],
                    "unit": 1,
                    "passage_id": p["id"],
                },
                "text": "Margin A",
            },
        ).raise_for_status()
        md = c.get(url + "/annotations.md").raise_for_status().text
        assert p["text"] in md and "Margin A" in md and m["version"] in md
        page = PdfReader(
            io.BytesIO(c.get(url + "/annotations.pdf").raise_for_status().content)
        ).pages[0]
        assert any(x.get_object()["/Contents"] == "Margin A" for x in page["/Annots"])


@pytest.mark.parametrize(
    ("new", "status"),
    [("moved Anchor.", "located"), ("Anchor. Anchor.", "ambiguous"), ("different.", "missing")],
)
def test_relocate_preserves_old_on_doubt(tmp_path, new, status):
    with api(tmp_path) as c:
        u, q = setup_quiz(c)

        def upload(text):
            return c.post(u + "/materials", files={"file": ("anchor.txt", text.encode())}).json()

        a = upload("Anchor.")
        unit = u + "/materials/" + a["id"] + "/versions/" + a["version"] + "/units/1"
        pid = c.get(unit).json()["blocks"][0]["id"]
        anchor = {"material_id": a["id"], "version": a["version"], "unit": 1, "passage_id": pid}
        aid = c.post(u + "/annotations", json={"source": anchor, "text": "why"}).json()["id"]
        b = upload(new)
        saved = c.get(u + "/annotations").json()[0]
        assert saved["relocation"] == status
        assert saved["source"]["version"] == (b["version"] if status == "located" else a["version"])
        result = c.post(u + "/annotations/" + aid + "/relocate").raise_for_status().json()
        assert result["status"] == status
        assert result["source"]["version"] == (
            b["version"] if status == "located" else a["version"]
        )
        assert c.get(unit).status_code == 409
        assert saved["text"] == "why"


def test_two_book_confirmations_edit_preview_and_undo(tmp_path):
    with api(tmp_path, BookAuthor()) as c:
        u, q = setup_quiz(c)
        book = c.post(
            u + "/activities",
            json={
                "activity": "book",
                "request_id": "b",
                "prompt": "index",
                "material_ids": q["material_ids"],
            },
        ).json()
        base = u + "/activities/" + book["id"]

        def advance():
            return c.post(base + "/advance").raise_for_status().json()

        assert advance()["output"]["proposal"]
        assert c.post(base + "/confirm").status_code == 409
        c.post(base + "/confirm-proposal").raise_for_status()
        assert advance()["output"]["chapters"] == []
        assert c.post(base + "/confirm-proposal").status_code == 409
        c.post(base + "/confirm").raise_for_status()
        original = advance()["output"]["chapters"]
        download = c.get(base + "/download?revision=1").raise_for_status()
        assert (
            original[0]["text"] in download.text
            and original[0]["sources"][0]["version"] in download.text
        )
        proposal = (
            c.post(base + "/edits/preview", json={"chapter": 0, "text": "Edited excerpt"})
            .raise_for_status()
            .json()
        )
        assert c.get(base).json()["output"]["chapters"] == original
        edited = c.post(base + "/edits/apply", json=proposal).raise_for_status().json()
        assert edited["output"]["chapters"][0]["text"] == "Edited excerpt"
        assert c.post(base + "/edits/undo?revision=1").status_code == 409
        restored = c.post(base + "/edits/undo?revision=2").raise_for_status().json()
        assert restored["output"]["chapters"] == original
