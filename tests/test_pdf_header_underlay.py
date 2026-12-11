"""A ruled table can have a light printed header; an obscured or annotated grid is ambiguous."""

from io import BytesIO

import pytest
from reportlab.pdfgen.canvas import Canvas

from study_route.materials.ingest import prepare_material


def ruled_page(variant):
    stream = BytesIO()
    c = Canvas(stream, pagesize=(340, 300), invariant=True)

    def fill_header(*, offset=0, gray=0.92):
        c.setFillGray(gray)
        c.rect(20 + offset, 180, 300 - offset, 30, fill=1, stroke=0)
        c.setFillGray(0)

    if variant == "earlier_text":
        c.drawString(25, 189, "Buried")
    if variant not in ("plain", "overlay"):
        fill_header(
            offset=3 if variant == "shifted" else 0, gray=0.35 if variant == "dark" else 0.92
        )
    for x in (20, 120, 220, 320):
        c.line(x, 120, x, 210)
    for y in (120, 150, 180, 210):
        c.line(20, y, 320, y)
    for i, row in enumerate(
        [("Cart", "Step (mm)", "Wait (s)"), ("Elm", "18", "4"), ("Bay", "4", "18")]
    ):
        c.setFillGray(0.91 if variant == "pale_letters" and i == 0 else 0)
        for j, value in enumerate(row):
            c.drawString(26 + 100 * j, 189 - 30 * i, value)
    if variant in ("overlay", "extra_fill"):
        fill_header()
    if variant in ("black_cover", "white_cover", "magnified_cover", "outside_cover"):
        c.saveState()
        c.setStrokeGray(1 if variant == "white_cover" else 0)
        if variant == "magnified_cover":
            c.scale(1, 48)
            c.setLineWidth(1)
            c.line(20, 210 / 48, 320, 210 / 48)
        else:
            c.setLineWidth(48)
            y = 218 if variant == "outside_cover" else 210
            c.line(20, y, 320, y)
        c.restoreState()
    if variant == "white_grid":
        c.setStrokeGray(1)
        c.setLineWidth(1.2)
        for x in (20, 120, 220, 320):
            c.line(x, 120, x, 210)
        for y in (120, 150, 180, 210):
            c.line(20, y, 320, y)
    if variant in ("distant_frame", "snapped_frame"):
        c.setLineWidth(3)
        c.rect(21 if variant == "snapped_frame" else 36, 15, 32, 6, stroke=1, fill=0)
    if variant == "symbol":
        c.line(125, 163, 129, 167)
    c.showPage()
    c.save()
    return stream.getvalue()


@pytest.mark.parametrize("variant", ["plain", "light"])
def test_ruled_header_preserves_exact_grid(variant):
    pages, passages, issues = prepare_material(ruled_page(variant), "register.pdf")
    assert pages == 1 and not issues
    assert [(p.page, p.kind, p.text) for p in passages] == [
        (1, "table", "Cart\tStep (mm)\tWait (s)\nElm\t18\t4\nBay\t4\t18")
    ]


@pytest.mark.parametrize(
    "variant",
    [
        "overlay",
        "extra_fill",
        "earlier_text",
        "symbol",
        "pale_letters",
        "shifted",
        "dark",
        "black_cover",
        "white_cover",
        "white_grid",
        "magnified_cover",
        "outside_cover",
    ],
)
def test_unverified_paint_in_table_still_blocks_its_cells(variant):
    pages, passages, issues = prepare_material(ruled_page(variant), "register.pdf")
    assert pages == 1 and any(issue["kind"] == "table" for issue in issues)
    assert all(p.kind != "table" and "Elm" not in p.text for p in passages)


def test_unrelated_wide_stroke_does_not_blank_a_separate_table():
    _, passages, issues = prepare_material(ruled_page("distant_frame"), "register.pdf")
    assert any(p.kind == "table" and "Elm\t18\t4" in p.text for p in passages)
    assert any(i["kind"] == "drawing" for i in issues)


def test_global_snap_that_changes_the_header_edge_remains_unverified():
    # A remote frame at x=21 makes pdfplumber snap the measured left edge
    # away from the printed backing at x=20, so this geometry cannot qualify.
    _, passages, issues = prepare_material(ruled_page("snapped_frame"), "register.pdf")
    assert not any(p.kind == "table" for p in passages)
    assert any(i["kind"] == "table" for i in issues)
