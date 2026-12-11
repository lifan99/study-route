"""PDF-coordinate operations on pdfplumber's displayed, top-down page objects."""

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import pairwise

from pdfplumber import utils

type Box = tuple[float, float, float, float]


def bounds(obj: dict) -> Box:
    return obj["x0"], obj["top"], obj["x1"], obj["bottom"]


def union(boxes: Iterable[Box]) -> Box:
    items = list(boxes)
    return (
        min(b[0] for b in items),
        min(b[1] for b in items),
        max(b[2] for b in items),
        max(b[3] for b in items),
    )


def pad(box: Box, x: float, y: float) -> Box:
    return box[0] - x, box[1] - y, box[2] + x, box[3] + y


def intersects(a: Box, b: Box) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def contains(outer: Box, inner: Box) -> bool:
    return (
        outer[0] <= inner[0] <= inner[2] <= outer[2]
        and outer[1] <= inner[1] <= inner[3] <= outer[3]
    )


def displayed_crop(page) -> Box:
    # pdfminer positions glyphs relative to the rotated MediaBox; the raw
    # CropBox can be asymmetric or extend outside it. Rotate all four sides.
    mx, my, rx, ry = map(float, page.page_obj.mediabox)
    cx, cy, dx, dy = map(float, page.page_obj.cropbox)
    x0, y0, x1, y1 = max(cx, mx), max(cy, my), min(dx, rx), min(dy, ry)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("无可见页面区域")
    relative = {
        0: (x0 - mx, ry - y1, x1 - mx, ry - y0),
        90: (y0 - my, x0 - mx, y1 - my, x1 - mx),
        180: (rx - x1, y0 - my, rx - x0, y1 - my),
        270: (ry - y1, rx - x1, ry - y0, rx - x0),
    }[page.rotation]
    ox, oy = page.mediabox[:2]
    return relative[0] + ox, relative[1] + oy, relative[2] + ox, relative[3] + oy


def normalized(box: Box, view: Box) -> Box | None:
    width, height = view[2] - view[0], view[3] - view[1]
    values = (
        (box[0] - view[0]) / width,
        (box[1] - view[1]) / height,
        (box[2] - view[0]) / width,
        (box[3] - view[1]) / height,
    )
    left, top, right, bottom = (min(1.0, max(0.0, v)) for v in values)
    if left >= right or top >= bottom:
        return None
    return left, top, right, bottom


@dataclass(frozen=True)
class Run:
    text: str
    box: Box

    @property
    def height(self) -> float:
        return self.box[3] - self.box[1]


def separated_words(chars: list[dict]) -> list[dict]:
    # Preserve ordinary spaces verbatim, but split a run of printed spaces
    # wide enough to be a gutter. A single PDF text-show can span both columns.
    words = utils.extract_words(
        chars,
        return_chars=True,
        keep_blank_chars=True,
        x_tolerance=1.5,
        y_tolerance=0.65,
        extra_attrs=["size", "fontname"],
        expand_ligatures=False,
    )
    parts = []
    for word in words:
        clusters = [[]]
        spaces = []
        for char in word["chars"]:
            if char["text"].isspace():
                spaces.append(char)
                continue
            if spaces:
                if spaces[-1]["x1"] - spaces[0]["x0"] > char["size"] and clusters[-1]:
                    clusters.append([])
                else:
                    clusters[-1].extend(spaces)
                spaces = []
            clusters[-1].append(char)
        for cluster in clusters:
            if cluster:
                parts.append(
                    dict(
                        zip(
                            ("x0", "top", "x1", "bottom"),
                            union(bounds(c) for c in cluster),
                            strict=True,
                        )
                    )
                    | {"text": "".join(c["text"] for c in cluster), "chars": cluster}
                )
    return parts


def script_regions(words: list[dict]) -> list[Box]:
    # A PDF text-rise (Ts) shifts glyph outlines without changing the text
    # matrix. Some producers instead place the exponent on a second baseline.
    ordered = sorted(words, key=lambda w: w["top"])
    regions = []
    for index, upper in enumerate(ordered):
        for k in range(index + 1, len(ordered)):
            lower = ordered[k]
            if lower["top"] >= upper["bottom"]:
                break
            upper_char, lower_char = upper["chars"][0], lower["chars"][0]
            height = max(upper_char["size"], lower_char["size"])
            gap = max(lower["x0"] - upper["x1"], upper["x0"] - lower["x1"])
            if gap > height * 0.55:
                continue
            shifted = abs(upper_char["matrix"][5] - lower_char["matrix"][5]) > 0.7
            equal_font = (upper_char["fontname"], upper_char["size"]) == (
                lower_char["fontname"],
                lower_char["size"],
            )
            if shifted or (equal_font and lower["top"] - upper["top"] > 0.7):
                regions.append(union([bounds(upper), bounds(lower)]))
    return regions


def line_runs(words: list[dict]) -> list[list[Run]]:
    rows = []
    for group in utils.cluster_objects(words, "top", 2):
        row: list[Run] = []
        for word in sorted(group, key=lambda w: w["x0"]):
            text, box = word["text"], bounds(word)
            if not text.strip():
                continue
            if row:
                prev = row[-1]
                gap = box[0] - prev.box[2]
                if -0.5 <= gap <= prev.height * 0.7:
                    spacer = " " if gap > prev.height * 0.15 else ""
                    row[-1] = Run(prev.text + spacer + text, union([prev.box, box]))
                    continue
            row.append(Run(text, box))
        if row:
            rows.append(row)
    return rows


def prose_blocks(rows: list[list[Run]]) -> tuple[list[Run], list[Box]]:
    # A repeated row of short aligned values can be an unruled table. Do
    # not turn its columns into separate, apparently independent statements.
    ambiguous = []
    # Three or more regular aligned rows of short labels (e.g. group and
    # outcome) could be a table even when none of the values are numbers.
    for first, second, third in zip(rows[:-2], rows[1:-1], rows[2:], strict=True):
        if all(len(row) == 2 for row in (first, second, third)) and all(
            len(r.text.strip()) <= 16
            and not r.text.rstrip().endswith((".", "。", "!", "?", "！", "？"))
            for row in (first, second, third)
            for r in row
        ):
            if all(
                second[0].box[1] - first[0].box[3] < 2 * first[0].height
                and third[0].box[1] - second[0].box[3] < 2 * second[0].height
                and max(a.box[0], b.box[0], c.box[0]) - min(a.box[0], b.box[0], c.box[0]) < a.height
                for a, b, c in zip(first, second, third, strict=True)
            ):
                ambiguous.append(union(r.box for row in (first, second, third) for r in row))
    for first, second in pairwise(rows):
        if (
            len(first) < 2
            or len(first) != len(second)
            or second[0].box[1] - first[0].box[3] > 2 * first[0].height
        ):
            continue
        if all(abs(a.box[0] - b.box[0]) < a.height for a, b in zip(first, second, strict=True)):
            if len(first) >= 3 or any(
                r.text.strip() and sum(ch.isdigit() for ch in r.text) >= len(r.text.strip()) / 2
                for r in first + second
            ):
                ambiguous.append(union(r.box for r in first + second))

    paragraphs: list[list[Run]] = []
    for row in rows:
        for run in row:
            if any(intersects(run.box, area) for area in ambiguous):
                continue
            # Follow consecutive lines only along their shared left margin.
            # Distinct margins, headings, large gaps, and font size changes
            # start new passages and cannot create cross-column quotations.
            for group in reversed(paragraphs):
                last = group[-1]
                if (
                    abs(run.box[0] - last.box[0]) <= min(last.height, run.height) * 0.65
                    and -1 < run.box[1] - last.box[3] <= last.height * 0.85
                    and abs(run.height - last.height) < last.height * 0.2
                ):
                    group.append(run)
                    break
            else:
                paragraphs.append([run])
    blocks = [
        Run("\n".join(r.text.strip() for r in group), union(r.box for r in group))
        for group in paragraphs
    ]
    # Order paragraphs in overlapping vertical bands from left to right.
    bands: list[list[Run]] = []
    bottom = float("-inf")
    for run in sorted(blocks, key=lambda r: (r.box[1], r.box[0])):
        if run.box[1] >= bottom:
            bands.append([])
            bottom = run.box[3]
        else:
            bottom = max(bottom, run.box[3])
        bands[-1].append(run)
    return [r for band in bands for r in sorted(band, key=lambda r: r.box[0])], ambiguous
