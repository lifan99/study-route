"""Extract independently checkable PDF passages and locate unverified page regions."""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from io import BytesIO

import pdfplumber
import pypdf
from pdfminer.pdfexceptions import PDFException
from pdfplumber.utils.exceptions import PdfminerException
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .pdf_geometry import (
    Box,
    Run,
    bounds,
    contains,
    displayed_crop,
    intersects,
    line_runs,
    normalized,
    pad,
    prose_blocks,
    script_regions,
    separated_words,
    union,
)
from .pdf_paint import paint_regions

LAYOUT_VERSION = f"plumber-{pdfplumber.__version__}-pypdf-{pypdf.__version__}-layout4"


@dataclass(frozen=True)
class TextBlock:
    text: str
    box: Box | None
    kind: str = "text"


@dataclass(frozen=True)
class PageIssue:
    kind: str
    box: Box | None


@dataclass(frozen=True)
class PageLayout:
    number: int
    blocks: list[TextBlock]
    issues: list[PageIssue]


def _unreadable(text: str) -> bool:
    return (
        "\ufffd" in text
        or re.search(r"\(cid:\d+\)", text) is not None
        or any(unicodedata.category(c) in {"Co", "Cc", "Cs"} for c in text)
    )


def _rules(table, figures: list[dict]) -> list[dict]:
    # Suppress only strokes on cell boundaries, never a symbol inside a cell.
    cells = table.cells
    vertical = {round(c[i], 2) for c in cells for i in (0, 2)}
    horizontal = {round(c[i], 2) for c in cells for i in (1, 3)}
    rules = []
    for obj in figures:
        box = bounds(obj)
        if (
            not contains(pad(table.bbox, 0.5, 0.5), box)
            or obj["fill"]
            or obj["object_type"] == "curve"
        ):
            continue
        x0, y0, x1, y1 = (round(v, 2) for v in box)
        if (
            (abs(y1 - y0) < 0.1 and y0 in horizontal)
            or (abs(x1 - x0) < 0.1 and x0 in vertical)
            or (
                obj["object_type"] == "rect"
                and x0 in vertical
                and x1 in vertical
                and y0 in horizontal
                and y1 in horizontal
            )
        ):
            rules.append(obj)
    return rules


def _header_background(table, figures, chars, underlays, strokes, wide_areas):
    """Ignore only a first-painted, light backing for an independently ruled header."""
    if not underlays or any(intersects(area, table.bbox) for area in wide_areas):
        return []
    header = table.rows[0].bbox
    if header not in underlays:
        return []
    fills = [obj for obj in figures if obj["fill"] and bounds(obj) == header]
    if len(fills) != 1:
        return []
    grid = [obj for obj in figures if obj is not fills[0] and intersects(bounds(obj), table.bbox)]
    if any(obj["object_type"] != "line" for obj in grid):
        return []
    # Every stroke counts. A later wide or pale line may conceal lettering
    # or erase an earlier visible rule along exactly the same centerline.
    actual = Counter(bounds(obj) for obj in grid)
    if actual - strokes:
        return []
    glyphs = [bounds(char) for char in chars if intersects(bounds(char), table.bbox)]
    if any(intersects(pad(line, 0.75, 0.75), glyph) for line in actual for glyph in glyphs):
        return []
    left, top, right, bottom = header
    verticals = {x1 for x1, y1, x2, y2 in actual if x1 == x2 and y1 <= top and bottom <= y2}
    horizontals = {y1 for x1, y1, x2, y2 in actual if y1 == y2 and x1 <= left and right <= x2}
    edges = {cell[i] for cell in table.rows[0].cells if cell for i in (0, 2)}
    return fills if {top, bottom} <= horizontals and edges <= verticals else []


def _table_blocks(table, chars: list[dict], view: Box) -> list[Run]:
    if not contains(view, table.bbox):
        return []
    rows = table.rows
    if len(rows) < 2 or len(rows[0].cells) < 2:
        return []
    values = table.extract(x_tolerance=2, y_tolerance=1, expand_ligatures=False)
    for row in rows:
        if any(cell is None for cell in row.cells):
            return []
    if any(not value or "\n" in value or "\t" in value for row in values for value in row):
        return []
    # Only column headers must be unique. Repeated labels or identical printed
    # rows are valid; preserve them verbatim rather than treating column 1 as an ID.
    if len(set(values[0])) != len(values[0]):
        return []
    # Every glyph must be fully inside precisely one cell; a center-point
    # match alone can assign an overprinted value to the wrong column.
    cells = table.cells
    for char in chars:
        if intersects(table.bbox, bounds(char)) and not any(
            contains(cell, bounds(char)) for cell in cells
        ):
            return []
    # Repeating the header beside a nonadjacent row would create a quotable
    # sequence absent from the original table. Keep the complete physical order.
    text = "\n".join("\t".join(row) for row in values)
    return [Run(text, table.bbox)] if len(text) <= 640 else []


def _layout(page) -> PageLayout:
    view = displayed_crop(page)
    unknown_page, marked, underlays, grid_strokes, wide_strokes = paint_regions(page)
    if unknown_page:
        return PageLayout(page.page_number, [], [PageIssue("unsupported_layout", None)])
    # The original glyph boxes must survive cropping: cutting a glyph at the
    # crop edge and then extracting its whole character creates an invalid quote.
    chars = [c for c in page.chars if intersects(bounds(c), view)]
    figures = [
        obj
        for obj in page.lines + page.rects + page.curves
        if (obj["stroke"] or obj["fill"]) and intersects(bounds(obj), view)
    ]
    images = [bounds(i) for i in page.images if intersects(bounds(i), view)]
    if len(chars) > 20000 or len(figures) > 600:
        return PageLayout(page.page_number, [], [PageIssue("unsupported_layout", None)])
    regions: list[tuple[str, Box]] = [("image", box) for box in images]
    blocked_glyphs = set()
    hidden_boxes = []
    for kind, obj in marked:
        box = bounds(obj)
        if not intersects(box, view):
            continue
        if obj["object_type"] == "char":
            blocked_glyphs.add((obj["text"], box))
        if kind == "hidden":
            hidden_boxes.append(box)
        elif kind == "formula":
            regions.append((kind, pad(box, obj["size"] * 0.8, obj["size"] * 0.4)))
        else:
            regions.append((kind, pad(box, 0.5, 0.5)))
    # Invisible OCR overlays are not reliable evidence from the printed scan.
    # Only need an extra gap for hidden glyphs outside the image.
    regions.extend(
        ("unsupported_layout", box)
        for box in hidden_boxes
        if not any(contains(image, box) for image in images)
    )
    trusted_chars = []
    for char in chars:
        if (char["text"], bounds(char)) in blocked_glyphs:
            continue
        a, b, c, d, _, _ = char["matrix"]
        if not contains(view, bounds(char)) or abs(b) > 0.001 or abs(c) > 0.001 or a <= 0 or d <= 0:
            regions.append(("unsupported_layout", bounds(char)))
        elif (
            _unreadable(char["text"])
            or char["width"] <= 0
            or char["fontname"].split("+")[-1] in {"Symbol", "ZapfDingbats"}
        ):
            # Symbol's minus can decode to a zero-width hyphen directly over
            # its operand. Keep its neighbouring value out of source evidence.
            regions.append(("encoding", pad(bounds(char), char["size"] * 0.6, 1)))
        else:
            trusted_chars.append(char)

    words = separated_words(trusted_chars)
    regions.extend(("formula", box) for box in script_regions(words))

    blocked_tables = []
    table_blocks = []
    grid_ids = set()
    tables = page.find_tables() if figures else []
    backing_boxes = {bounds(obj) for obj in underlays}
    wide_areas = [pad(bounds(obj), reach, reach) for obj, reach in wide_strokes]
    solid_strokes = Counter(
        bounds(obj) for obj in grid_strokes if not (obj.get("dash") or ([],))[0]
    )
    for table in tables:
        if not intersects(view, table.bbox):
            continue
        blocked_tables.append(table.bbox)
        rules = _rules(table, figures)
        rules.extend(
            _header_background(table, figures, chars, backing_boxes, solid_strokes, wide_areas)
        )
        grid_ids.update(id(rule) for rule in rules)
        non_rule = any(id(o) not in grid_ids and intersects(bounds(o), table.bbox) for o in figures)
        blocks = (
            []
            if non_rule or any(intersects(area, table.bbox) for _, area in regions)
            else _table_blocks(table, chars, view)
        )
        if blocks:
            table_blocks.extend(blocks)
        else:
            regions.append(("table", table.bbox))

    for obj in figures:
        if id(obj) in grid_ids:
            continue
        box = bounds(obj)
        # A horizontal stroke between vertically arranged glyphs can be a
        # fraction bar or an underlined radical. Bind the adjoining glyphs
        # to the gap as well, to prevent indexing a lone numerator/denominator.
        near = pad(box, 5.0, 15.0) if box[3] - box[1] < 2 else pad(box, 1.0, 1.0)
        touching = [bounds(w) for w in words if intersects(bounds(w), near)]
        kind = "formula" if touching and box[3] - box[1] < 2 else "drawing"
        regions.append((kind, union([pad(box, 0.6, 0.6), *touching])))

    rows = line_runs(words)
    safe_rows = [
        [
            r
            for r in row
            if not any(intersects(r.box, box) for box in blocked_tables)
            and not any(intersects(r.box, area) for _, area in regions)
        ]
        for row in rows
    ]
    prose, unruled = prose_blocks([row for row in safe_rows if row])
    regions.extend(("table", box) for box in unruled)
    blocks = [TextBlock(r.text, normalized(r.box, view)) for r in prose]
    blocks.extend(TextBlock(r.text, normalized(r.box, view), "table") for r in table_blocks)
    scanned = images and not any(
        (char["text"], bounds(char)) not in blocked_glyphs for char in chars
    )
    # Report a rotated line, unmapped word, or drawing as a single location
    # instead of consuming the reviewer's page list with one box per glyph.
    joined: dict[str, list[Box]] = {}
    for kind, area in regions:
        if kind not in joined:
            joined[kind] = []
        remaining = []
        for other in joined[kind]:
            if intersects(pad(area, 0.6, 0.6), other):
                area = union([area, other])
            else:
                remaining.append(other)
        joined[kind] = [*remaining, area]
    issues = [
        PageIssue("needs_ocr" if scanned and kind == "image" else kind, normalized(box, view))
        for kind, boxes in joined.items()
        for box in boxes
    ]
    return PageLayout(page.page_number, blocks, issues)


def inspect_pdf(raw: bytes) -> list[PageLayout]:
    """Keep every physical page, including empty pages and unparsed visual evidence."""
    try:
        reader = PdfReader(BytesIO(raw))
        if reader.is_encrypted:
            raise ValueError("请先解密 PDF 再导入。")
        results = []
        with pdfplumber.open(BytesIO(raw)) as pdf:
            if len(pdf.pages) != len(reader.pages) or not pdf.pages:
                raise ValueError("无法确认 PDF 物理页数。")
            for page in pdf.pages:
                try:
                    results.append(_layout(page))
                except (
                    PDFException,
                    PdfminerException,
                    PyPdfError,
                    ValueError,
                    KeyError,
                    IndexError,
                    TypeError,
                    OverflowError,
                    RecursionError,
                    ZeroDivisionError,
                ):
                    results.append(
                        PageLayout(page.page_number, [], [PageIssue("unsupported_layout", None)])
                    )
                finally:
                    page.close()
        return results
    except (
        PDFException,
        PdfminerException,
        PyPdfError,
        OSError,
        KeyError,
        IndexError,
        TypeError,
    ) as exc:
        raise ValueError("无法读取 PDF，请确认文件能正常打开。") from exc
