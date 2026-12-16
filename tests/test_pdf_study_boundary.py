"""Exercise the grading boundary for real PDFs whose visual content is partly unreadable."""

from contextlib import closing
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from study_route.db import connect
from study_route.materials import library
from study_route.turns import service


def picture_handout(caption):
    buffer = BytesIO()
    pdf = Canvas(buffer, invariant=True)
    if caption:
        pdf.drawString(60, 720, caption)
    pdf.drawImage(ImageReader(Image.new("RGB", (24, 24), "green")), 50, 500, 100, 100)
    pdf.save()
    return buffer.getvalue()


CAPTION = "The graph illustrates the lesson."
TITLE = "chart.pdf"


class FixedReply:
    def __init__(self, readable_basis):
        self.readable_basis = readable_basis
        self.calls = []

    def reply(self, *, goal, stage, answer, history, passages, reading_issues=None):
        self.calls.append((passages, reading_issues))
        ref = {"passage_id": passages[0]["id"], "quote": CAPTION}
        return SimpleNamespace(
            coverage="full",
            readable_basis=self.readable_basis,
            sufficiency="sufficient",
            evidence_quote=answer,
            text="Unsafe generated feedback.",
            help_kind="key_hint",
            support=[ref],
            citations=[ref],
            transfer_prompt="Give another example.",
            usage={},
        )


def prepare(root, caption):
    with closing(connect(root)) as db, db:
        library.init_db(db)
        service.init_db(db)
        project = service.create_project(db, "Charts", "Explain the graph in the lesson.")["id"]
        material = library.ingest(db, root, project, TITLE, picture_handout(caption))
    return project, material


@pytest.mark.parametrize("covers_readable_text", [True, False])
def test_same_page_usable_caption_and_unresolved_image_are_separate(tmp_path, covers_readable_text):
    project, source = prepare(tmp_path, CAPTION)
    model = FixedReply(covers_readable_text)
    result = service.submit(
        lambda: connect(tmp_path), model, project, "s", "The graph illustrates it.", [source["id"]]
    )
    assert result["state"] == "completed", result.get("error")
    passages, issues = model.calls[0]
    assert any(
        issue["page"] == 1 and issue["name"] == TITLE and issue["kind"] == "image"
        for issue in (issues or [])
    )
    assert any(CAPTION in p["text"] for p in passages)
    if covers_readable_text:
        assert result["next_action"] == "verify_in_new_situation"
        cite = result["support"][0]
        assert cite["parser_version"] and 0 <= cite["box"][0] < cite["box"][2] <= 1
    else:
        assert result["status"] == "unconfirmed" and result["sufficiency"] == "unknown"
        assert result["next_action"] == "ask_for_explanation" and result["citations"] == []
        assert "Unsafe generated feedback." not in result["text"]
        assert TITLE in result["text"] and "第 1 页" in result["text"]


def test_scan_only_preserves_answer_and_names_the_page_without_calling_a_model(tmp_path):
    project, source = prepare(tmp_path, "")
    answer = "I think the graph increases."
    result = service.submit(lambda: connect(tmp_path), None, project, "s", answer, [source["id"]])
    assert (result["state"], result["status"], result["answer"]) == (
        "completed",
        "unconfirmed",
        answer,
    )
    assert TITLE in result["text"] and "第 1 页" in result["text"]
    assert "识别" in result["text"] and not result["support"]


def test_repeated_number_from_a_table_keeps_all_headers_in_visible_evidence():
    from study_route.evidence.adjudication import checked_quotes

    table = "Site\t2024 (kg)\t2025 (kg)\nA\t17\t24\nB\t24\t31"
    page = {
        "id": "grid",
        "name": "weights.pdf",
        "page": 2,
        "version": "v",
        "material_id": "m",
        "parser_version": "test",
        "kind": "table",
        "box": [0.1, 0.2, 0.8, 0.6],
        "text": table,
    }
    (cited,) = checked_quotes([{"passage_id": "grid", "quote": "24"}], {"grid": page})
    assert cited["quote"] == table and cited["kind"] == "table"
    with pytest.raises(ValueError):
        checked_quotes([{"passage_id": "grid", "quote": "B\t17\t24"}], {"grid": page})


def test_review_message_prioritizes_the_page_retrieved_for_the_question(tmp_path):
    raw = BytesIO()
    canvas = Canvas(raw, invariant=True)
    for name in ("Maple", "Birch", "Kingfisher"):
        canvas.drawString(50, 680, name)
        canvas.drawImage(ImageReader(Image.new("RGB", (10, 10), "blue")), 100, 220, 80, 80)
        canvas.showPage()
    canvas.save()
    with closing(connect(tmp_path)) as db, db:
        library.init_db(db)
        service.init_db(db)
        project = service.create_project(db, "Birds", "Kingfisher")["id"]
        material = library.ingest(db, tmp_path, project, "birds.pdf", raw.getvalue())
    result = service.submit(
        lambda: connect(tmp_path),
        FixedReply(False),
        project,
        "birds",
        "Kingfisher",
        [material["id"]],
    )
    assert {p["page"] for p in result["retrieved"]} == {3}
    assert "《birds.pdf》第 3 页" in result["text"] and result["status"] == "unconfirmed"
