"""Check the boundary between a structural source address and actual evidence."""

from dataclasses import replace

from study_route.agent import runtime
from study_route.evidence.adjudication import checked_quotes
from study_route.turns import readability

LOCATION = {
    "kind": "cell_range",
    "unit": 2,
    "label": "温度 · B2:C3",
    "sheet": "温度",
    "range": "B2:C3",
    "private": "local-only-member",
}
PASSAGE = {
    "id": "p",
    "material_id": "m",
    "name": "数据.xlsx",
    "page": 2,
    "text": "实验\t年份\n甲\t24",
    "kind": "table",
    "version": "v",
    "parser_version": "xlsx-1",
    "box": None,
    "locator": LOCATION,
}


def test_source_reopens_exact_structural_reference_without_exposing_locals_to_model():
    (source,) = checked_quotes([{"passage_id": "p", "quote": "24"}], {"p": PASSAGE})
    assert source["quote"] == PASSAGE["text"] and source["locator"] == LOCATION
    request, _ = runtime._context("目标", "initial", "解释", [], [PASSAGE])
    row = request["passages"][0]
    assert row["location"] == LOCATION["label"] and "page" not in row
    assert "local-only-member" not in str(request)


def test_gap_prompt_identifies_a_sheet_cell_without_calling_it_a_page(monkeypatch):
    gap = {"page": 2, "kind": "formula", "box": None, "locator": LOCATION}
    monkeypatch.setattr(readability.library, "page_issues", lambda *args: [gap])
    issues = readability.reading_limits(
        None, "p", [{"id": "m", "version": "v", "name": "数据.xlsx"}], [PASSAGE]
    )
    reply = readability.review_reply(issues, {})
    assert "温度 · B2:C3" in reply.text and "第 2 页" not in reply.text
    request = runtime._reading_context(issues, [PASSAGE])["reading_issues"]
    assert request[0]["location"] == LOCATION["label"] and "page" not in request[0]


def test_reader_scope_tracks_only_the_selected_format_versions(monkeypatch):
    from study_route.materials import formats

    material = {"name": "notes.md", "format": "md"}
    pdf = {"name": "讲义.pdf", "format": "pdf"}
    original = formats.reader_scope([material])
    monkeypatch.setitem(
        formats.FORMATS, "docx", replace(formats.FORMATS["docx"], version="changed")
    )
    assert formats.reader_scope([material]) == original
    monkeypatch.setitem(formats.FORMATS, "md", replace(formats.FORMATS["md"], version="md-test"))
    assert formats.reader_scope([material]) != original
    monkeypatch.setitem(formats.FORMATS, "pdf", replace(formats.FORMATS["pdf"], version="pdf-test"))
    assert formats.reader_scope([pdf]) == formats.reader_scope([]) == "pdf-test"
    assert formats.reader_scope([material, pdf]) == {"md": "md-test", "pdf": "pdf-test"}
