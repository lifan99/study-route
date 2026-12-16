"""Real PDF drawing commands exercise source order, trust and location together."""

from io import BytesIO

import pytest
from PIL import Image
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas


def inspect_pages(*draw_pages):
    from study_route.materials.layout import inspect_pdf

    raw = BytesIO()
    canvas = Canvas(raw, pagesize=(400, 600), invariant=True)
    for draw in draw_pages:
        draw(canvas)
        canvas.showPage()
    canvas.save()
    return inspect_pdf(raw.getvalue())


def texts(page):
    return [block.text for block in page.blocks]


def test_simple_page_retains_chinese_punctuation_and_physical_page():
    def paragraph(c):
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        c.setFont("STSong-Light", 12)
        c.drawString(40, 500, "速度随方向变化。")

    blank, page = inspect_pages(lambda c: None, paragraph)
    assert blank.number == 1 and not blank.blocks and not blank.issues
    assert page.number == 2 and not page.issues
    assert texts(page) == ["速度随方向变化。"]
    left, top, right, bottom = page.blocks[0].box
    assert left == pytest.approx(0.1) and top < 1 / 6 < bottom
    assert 0.28 < right < 0.4


@pytest.mark.parametrize("order", [(0, 1, 2, 3), (3, 1, 2, 0)])
def test_columns_have_identical_readable_passages_for_both_paint_orders(order):
    def columns(c):
        c.drawString(25, 575, "Lecture header")
        content = [
            (25, 490, "Left definition"),
            (25, 474, "continues here."),
            (230, 490, "Right example"),
            (230, 474, "stays separate."),
        ]
        for i in order:
            c.drawString(*content[i])
        c.drawString(25, 25, "Footnote")

    (page,) = inspect_pages(columns)
    assert texts(page) == [
        "Lecture header",
        "Left definition\ncontinues here.",
        "Right example\nstays separate.",
        "Footnote",
    ]
    assert not page.issues


def test_ruled_table_keeps_years_and_values_in_their_cells():
    def table(c):
        for x in (35, 135, 235, 335):
            c.line(x, 380, x, 470)
        for y in (380, 410, 440, 470):
            c.line(35, y, 335, y)
        for y, row in zip(
            (450, 420, 390),
            [
                ("Site", "2024 (kg)", "2025 (kg)"),
                ("A", "17", "24"),
                ("B", "24", "31"),
            ],
            strict=True,
        ):
            for x, value in zip((45, 145, 245), row, strict=True):
                c.drawString(x, y, value)

    (page,) = inspect_pages(table)
    assert not page.issues
    assert any("Site\t2024 (kg)\t2025 (kg)\nA\t17\t24" in t for t in texts(page))
    assert any("B\t24\t31" in t for t in texts(page))


def test_missing_grid_divider_keeps_nearby_prose_but_withholds_cells():
    def merged(c):
        c.drawString(30, 550, "A usable paragraph.")
        for x in (35, 135, 335):
            c.line(x, 380, x, 470)
        c.line(235, 380, 235, 440)
        for y in (380, 410, 440, 470):
            c.line(35, y, 335, y)
        c.drawString(150, 450, "Combined")
        c.drawString(150, 420, "24")

    (page,) = inspect_pages(merged)
    assert texts(page) == ["A usable paragraph."]
    assert "table" in {issue.kind for issue in page.issues}


def test_raster_only_and_mixed_images_keep_distinct_page_locations():
    def scan(c):
        c.drawInlineImage(Image.new("RGB", (4, 4), "navy"), 40, 200, 160, 120)

    def mixed(c):
        c.drawString(40, 550, "Readable heading.")
        scan(c)

    scan_page, mixed_page = inspect_pages(scan, mixed)
    assert not scan_page.blocks
    assert [i.kind for i in scan_page.issues] == ["needs_ocr"]
    assert texts(mixed_page) == ["Readable heading."]
    (issue,) = mixed_page.issues
    assert issue.kind == "image"
    assert issue.box == pytest.approx((0.1, 280 / 600, 0.5, 400 / 600))


@pytest.mark.parametrize("offset", [5, -4])
def test_shifted_sub_or_superscript_is_withheld_without_losing_plain_line(offset):
    def math(c):
        c.drawString(25, 555, "Ordinary x2 is searchable.")
        c.drawString(40, 490, "x")
        c.setFont("Helvetica", 8)
        c.drawString(46, 490 + offset, "2")

    (page,) = inspect_pages(math)
    assert texts(page) == ["Ordinary x2 is searchable."]
    assert "formula" in {i.kind for i in page.issues}


def test_text_rise_and_painted_fraction_cannot_become_ordinary_digits():
    def formulas(c):
        t = c.beginText(40, 490)
        t.textOut("x")
        t.setRise(5)
        t.textOut("2")
        c.drawText(t)
        c.drawString(45, 407, "3")
        c.line(40, 402, 58, 402)
        c.drawString(45, 389, "4")

    (page,) = inspect_pages(formulas)
    assert not page.blocks
    assert "formula" in {i.kind for i in page.issues}


def test_vector_only_and_invisible_or_overlaid_text_do_not_become_evidence():
    def vector(c):
        c.circle(170, 220, 40)

    def overlay(c):
        c.drawString(35, 505, "Visible title.")
        c.drawString(45, 250, "Covered text")
        c.drawInlineImage(Image.new("RGB", (4, 4), "navy"), 40, 200, 160, 120)

    drawn, mixed = inspect_pages(vector, overlay)
    assert not drawn.blocks and "drawing" in {i.kind for i in drawn.issues}
    assert texts(mixed) == ["Visible title."]


def test_rotation_reports_one_unreadable_line_in_displayed_crop_coordinates():
    from pypdf import PdfWriter
    from pypdf.generic import RectangleObject

    from study_route.materials.layout import inspect_pdf

    raw = BytesIO()
    c = Canvas(raw, pagesize=(400, 600))
    c.drawString(100, 300, "Rotated line")
    c.save()
    writer = PdfWriter(clone_from=BytesIO(raw.getvalue()))
    page = writer.pages[0]
    page.cropbox = RectangleObject([50, 100, 350, 550])
    page.rotate(90)
    edited = BytesIO()
    writer.write(edited)
    (result,) = inspect_pdf(edited.getvalue())
    assert not result.blocks
    (issue,) = result.issues
    assert issue.kind == "unsupported_layout"
    left, top, right, bottom = issue.box
    assert left < 200 / 450 < right and top == pytest.approx(50 / 300, abs=0.001)
    assert 0.32 < bottom < 0.5


def test_opaque_shapes_and_transparent_fonts_cannot_publish_an_answer():
    def invisible(c):
        c.setFillAlpha(0)
        c.drawString(40, 490, "Invisible answer")

    (page,) = inspect_pages(invisible)
    assert not page.blocks
    assert page.issues


def test_same_baseline_with_large_space_gutter_does_not_quote_across_columns():
    def gutter(c):
        c.setFont("Courier", 10)
        c.drawString(25, 490, "Left text" + " " * 18 + "Right sample")
        c.drawString(25, 476, "continues" + " " * 18 + "ends here.")

    (page,) = inspect_pages(gutter)
    assert texts(page) == ["Left text\ncontinues", "Right sample\nends here."]


def test_staggered_unruled_numeric_rows_do_not_publish_a_column_of_numbers():
    def values(c):
        c.drawString(40, 540, "Figure caption.")
        for x, y, word in [(40, 490, "Site"), (180, 489, "2025"), (40, 470, "A"), (180, 469, "24")]:
            c.drawString(x, y, word)

    (page,) = inspect_pages(values)
    assert texts(page) == ["Figure caption."]
    assert "table" in {i.kind for i in page.issues}


def test_small_drawn_dash_cannot_turn_a_negative_number_positive():
    def stroke(c):
        c.drawString(40, 530, "Visible text.")
        c.line(40, 493, 45, 493)
        c.drawString(47, 490, "2")

    (page,) = inspect_pages(stroke)
    assert texts(page) == ["Visible text."]
    assert "formula" in {i.kind for i in page.issues}


def test_painted_object_touching_only_page_edge_cannot_produce_empty_locator():
    def edge(c):
        c.drawInlineImage(Image.new("RGB", (4, 4), "navy"), 400, 440, 40, 40)
        c.drawString(40, 500, "Visible text.")

    (page,) = inspect_pages(edge)
    assert texts(page) == ["Visible text."]
    for item in [*page.issues, *page.blocks]:
        if item.box:
            left, top, right, bottom = item.box
            assert 0 <= left < right <= 1 and 0 <= top < bottom <= 1


def test_table_does_not_make_nonadjacent_source_rows_quoteable():
    def small(c):
        for x in (20, 100, 180):
            c.line(x, 200, x, 290)
        for y in (200, 230, 260, 290):
            c.line(20, y, 180, y)
        for y, first, second in [
            (270, "City", "Year"),
            (240, "First", "24"),
            (210, "Second", "31"),
        ]:
            c.drawString(25, y, first)
            c.drawString(105, y, second)

    (page,) = inspect_pages(small)
    assert texts(page) == ["City\tYear\nFirst\t24\nSecond\t31"]


@pytest.mark.parametrize("formula", ["−2", "x₂"])
def test_unreliably_mapped_symbol_font_never_publishes_changed_formula(formula):
    def math(c):
        c.drawString(40, 540, "Normal text.")
        c.drawString(40, 490, formula)

    (page,) = inspect_pages(math)
    assert texts(page) == ["Normal text."]
    assert "encoding" in {issue.kind for issue in page.issues}


@pytest.mark.parametrize("rise", [3, 4, 5, -3])
def test_smaller_font_with_explicit_rise_does_not_flatten(rise):
    def math(c):
        c.drawString(40, 540, "Plain paragraph.")
        t = c.beginText(40, 490)
        t.setFont("Helvetica", 12)
        t.textOut("x")
        t.setFont("Helvetica", 8)
        t.setRise(rise)
        t.textOut("2")
        c.drawText(t)

    (page,) = inspect_pages(math)
    assert texts(page) == ["Plain paragraph."]
    assert "formula" in {i.kind for i in page.issues}


def test_short_parallel_label_and_outcome_columns_require_review():
    def unruled(c):
        for y, label, value in [
            (490, "Study group", "Outcome"),
            (474, "Group A", "Remission"),
            (458, "Group B", "Progression"),
        ]:
            c.drawString(40, y, label)
            c.drawString(220, y, value)

    (page,) = inspect_pages(unruled)
    assert not page.blocks
    assert "table" in {i.kind for i in page.issues}


def test_locally_clipped_raster_still_leaves_unrelated_prose():
    def clipped(c):
        c.drawString(40, 540, "Plain paragraph.")
        c.saveState()
        path = c.beginPath()
        path.rect(40, 200, 100, 100)
        c.clipPath(path, stroke=0)
        c.drawInlineImage(Image.new("RGB", (4, 4), "navy"), 40, 200, 160, 120)
        c.restoreState()

    (page,) = inspect_pages(clipped)
    assert texts(page) == ["Plain paragraph."]
    assert "image" in {i.kind for i in page.issues}


def test_scan_with_invisible_ocr_layer_still_offers_scan_review():
    def hidden(c):
        c.drawInlineImage(Image.new("RGB", (4, 4), "navy"), 20, 20, 360, 560)
        t = c.beginText(40, 490)
        t.setTextRenderMode(3)
        t.textOut("OCR guessed 24")
        c.drawText(t)

    (page,) = inspect_pages(hidden)
    assert not page.blocks
    assert "needs_ocr" in {i.kind for i in page.issues}


@pytest.mark.parametrize("how", ["white", "transparent"])
def test_unprinted_text_leaves_visible_paragraph(how):
    def hidden(c):
        c.drawString(40, 540, "Plain paragraph.")
        c.saveState()
        if how == "white":
            c.setFillColorRGB(1, 1, 1)
        else:
            c.setFillAlpha(0)
        c.drawString(40, 490, "Unprinted value 24")
        c.restoreState()
        c.drawString(40, 430, "Next paragraph.")

    (page,) = inspect_pages(hidden)
    assert texts(page) == ["Plain paragraph.", "Next paragraph."]
    assert page.issues


def test_repeated_region_in_first_column_preserves_every_physical_table_row():
    def draw(c):
        for x in (20, 120, 220, 320):
            c.line(x, 200, x, 320)
        for y in (200, 230, 260, 290, 320):
            c.line(20, y, 320, y)
        rows = [
            ("Region", "Category", "Cap"),
            ("EAST", "junior", "12"),
            ("EAST", "senior", "18"),
            ("EAST", "senior", "18"),
        ]
        for y, row in zip((300, 270, 240, 210), rows, strict=True):
            for x, value in zip((25, 125, 225), row, strict=True):
                c.drawString(x, y, value)

    (page,) = inspect_pages(draw)
    assert not page.issues
    (table,) = page.blocks
    assert table.kind == "table" and table.box is not None
    assert (
        table.text == "Region\tCategory\tCap\nEAST\tjunior\t12\nEAST\tsenior\t18\nEAST\tsenior\t18"
    )
