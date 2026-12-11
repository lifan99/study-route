"""Quote Word body blocks in source order, retaining cell and heading coordinates."""

import re
from io import BytesIO
from itertools import groupby

from docx import Document as WordDocument
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from .document import Block, Document, Gap

_MATH = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_RUN_TEXT = {qn("w:" + name) for name in ("rPr", "t", "tab", "br", "cr", "noBreakHyphen")}
_SKIP = {
    qn("w:" + name)
    for name in (
        "pPr",
        "rPr",
        "bookmarkStart",
        "bookmarkEnd",
        "proofErr",
        "commentRangeStart",
        "commentRangeEnd",
        "commentReference",
        "lastRenderedPageBreak",
    )
}


def _inline(node, paragraph, risks):
    """Use the library's run text for ordinary runs. Split at omitted inline objects."""
    tag = node.tag
    if tag in _SKIP:
        return
    if tag == qn("w:r"):
        run = Run(node, paragraph)
        # Any hidden or shifted ancestor makes this run unsafe to flatten.
        # Conflicting toggles stay pending instead of exposing a possible answer.
        issue = (
            _font_issue(node.rPr)
            or risks.get(node.style)
            or risks.get(paragraph._p.style)
            or risks.get(None)
        )
        if issue:
            yield issue, ""
        elif all(child.tag in _RUN_TEXT for child in node):
            yield "text", run.text
        else:
            for child in node:
                yield from _inline(child, paragraph, risks)
    elif tag in (qn("w:p"), qn("w:hyperlink")):
        for child in node:
            yield from _inline(child, paragraph, risks)
    elif tag == qn("w:t"):
        yield "text", node.text or ""
    elif tag in (qn("w:tab"), qn("w:br"), qn("w:cr"), qn("w:noBreakHyphen")):
        yield "text", {qn("w:tab"): "\t", qn("w:noBreakHyphen"): "‑"}.get(tag, "\n")
    elif tag in (qn("w:drawing"), qn("w:pict")):
        # A Word drawing may be a chart or a shape, not necessarily an embedded image.
        is_picture = any(
            isinstance(el.tag, str) and el.tag.rsplit("}", 1)[-1] in ("blip", "imagedata")
            for el in node.iter()
        )
        yield ("image" if is_picture else "drawing"), ""
    elif any(
        isinstance(el.tag, str) and el.tag.startswith("{" + _MATH + "}") for el in node.iter()
    ):
        yield "formula", ""
    else:
        yield "unsupported_layout", ""


def _paragraph(paragraph, loc, blocks, issues, risks):
    for segment, (kind, parts) in enumerate(
        groupby(_inline(paragraph._p, paragraph, risks), key=lambda x: x[0]), 1
    ):
        anchor = {**loc, "segment": segment}
        if kind == "text":
            text = "".join(part[1] for part in parts).strip()
            if text:
                blocks.append(Block(text, anchor))
        else:
            issues.append(Gap(kind, anchor))


def _table_block(table, loc, issues, risks):
    # Merged and nested cells cannot be assigned to one rectangular grid. Keep
    # every accepted table in one quote so a repeated value retains all labels.
    if table.style is not None and risks.get(table.style.style_id):
        return None
    if table._tbl.xpath(
        ".//w:gridSpan | .//w:vMerge | .//w:hMerge | .//w:tbl | .//w:sdt | .//w:ins | .//w:del"
    ):
        return None
    height, width = len(table.rows), len(table.columns)
    if height < 2 or width < 2 or height * width > 640:
        return None
    rows = []
    for row_num, row in enumerate(table.rows, 1):
        if row.grid_cols_before or row.grid_cols_after or len(row.cells) != width:
            return None
        values = []
        for col_num, cell in enumerate(row.cells, 1):
            if len(cell.paragraphs) != 1:
                return None
            parts = list(_inline(cell.paragraphs[0]._p, cell.paragraphs[0], risks))
            anchor = {
                **loc,
                "row": row_num,
                "column": col_num,
                "label": f"{loc['label']} · 第 {row_num} 行第 {col_num} 列",
            }
            kinds = {kind for kind, _ in parts if kind != "text"}
            if kinds:
                issues.extend(Gap(kind, anchor) for kind in sorted(kinds))
                return None
            value = "".join(text for _, text in parts).strip()
            if not value or "\t" in value or len(value.splitlines()) != 1:
                return None
            values.append(value)
        rows.append(values)
    headers = rows[0]
    keys = [r[0].casefold() for r in rows[1:]]
    head_flags = table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    explicit = head_flags and head_flags[0].get(qn("w:val")) not in {"false", "0", "off"}
    named = all(re.match(r"[^\W\d_]", h) or re.fullmatch(r"\d{4}年", h) for h in headers)
    if (
        not explicit
        and not named
        or len(set(h.casefold() for h in headers)) != width
        or len(set(keys)) != len(keys)
    ):
        return None
    text = "\n".join("\t".join(row) for row in rows)
    # The shared index splits ordinary prose at 640 characters. A table must fit intact.
    if len(text) > 640:
        return None
    anchor = {
        **loc,
        "row_start": 1,
        "row_end": height,
        "column_start": 1,
        "column_end": width,
        "label": f"{loc['label']} · 第 1–{height} 行、第 1–{width} 列",
    }
    return Block(text, anchor, "table")


def _outline(element):
    values = element.xpath("./w:pPr/w:outlineLvl/@w:val")
    if not values:
        return None
    return int(values[0]) + 1 if values[0] in tuple("012345678") else 0


def _font_issue(props):
    if props is None:
        return None
    for tag in ("vanish", "webHidden", "strike", "dstrike"):
        flag = props.find(qn("w:" + tag))
        if flag is not None and flag.get(qn("w:val")) not in {"false", "off", "0"}:
            return "unsupported_layout"
    align = props.find(qn("w:vertAlign"))
    position = props.find(qn("w:position"))
    if (align is not None and align.get(qn("w:val")) != "baseline") or (
        position is not None and position.get(qn("w:val")) != "0"
    ):
        return "formula"
    return None


def _inherit(values, parents):
    for key in parents:
        chain = set()
        ancestor = key
        while ancestor in parents and ancestor not in chain and ancestor not in values:
            chain.add(ancestor)
            ancestor = parents[ancestor]
        for child in chain:
            values[child] = values.get(ancestor)


def _style_rules(word):
    levels, risks, parents = {}, {}, {}
    for style in word.styles:
        key = style.style_id
        base = style.element.xpath("./w:basedOn/@w:val")
        if base:
            parents[key] = base[0]
        for props in style.element.xpath("./w:rPr | ./w:tblStylePr/w:rPr"):
            if issue := _font_issue(props):
                risks[key] = issue
                break
        if style.type == WD_STYLE_TYPE.PARAGRAPH:
            level = _outline(style.element)
            named = re.fullmatch(r"heading ([1-9])", style.name or "", flags=re.IGNORECASE)
            if level is not None or named:
                levels[key] = level if level is not None else int(named[1])
    _inherit(levels, parents)
    _inherit(risks, parents)
    for props in word.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr"):
        risks[None] = _font_issue(props)
    for typ in (WD_STYLE_TYPE.CHARACTER, WD_STYLE_TYPE.PARAGRAPH):
        style = word.styles.default(typ)
        if style is not None and risks.get(style.style_id):
            risks[None] = risks[style.style_id]
    return levels, risks


def _end_section(section, locations, issues):
    columns = section.find(qn("w:cols"))
    if columns is not None and (
        columns.get(qn("w:num"), "1") != "1" or len(columns.findall(qn("w:col"))) > 1
    ):
        issues.extend(Gap("reading_order", loc) for loc in locations)
    locations.clear()


def parse(raw: bytes) -> Document:
    word = WordDocument(BytesIO(raw))
    blocks, issues, headings, section_locations = [], [], [], []
    styles, risks = _style_rules(word)
    known = iter(word.iter_inner_content())
    unit = table_num = 0
    for node in word.element.body:
        if node.tag == qn("w:sectPr"):
            _end_section(node, section_locations, issues)
            continue
        if node.tag in _SKIP:
            continue
        unit += 1
        loc = {"kind": "docx", "unit": unit, "label": f"正文块 {unit}"}
        section_locations.append(loc)
        if node.tag not in (qn("w:p"), qn("w:tbl")):
            issues.append(Gap("unsupported_layout", loc))
            continue
        item = next(known)
        if isinstance(item, Paragraph):
            level = _outline(node)
            if level is None:
                level = styles.get(item._p.style)
            if level:
                headings = [(n, title) for n, title in headings if n < level]
                # An incomplete heading cannot safely label its following material.
                pieces = list(_inline(item._p, item, risks))
                if pieces and all(kind == "text" for kind, _ in pieces):
                    title = "".join(text for _, text in pieces).strip()
                    if title:
                        headings.append((level, title))
        path = [title for _, title in headings]
        loc["heading_path"] = path
        if path:
            loc["label"] += " · " + " / ".join(path)
        if isinstance(item, Paragraph):
            _paragraph(item, loc, blocks, issues, risks)
            for section in node.xpath("./w:pPr/w:sectPr"):
                _end_section(section, section_locations, issues)
        else:
            table_num += 1
            loc.update(table=table_num, label=f"{loc['label']} · 表 {table_num}")
            block = _table_block(item, loc, issues, risks)
            if block is None:
                issues.append(Gap("table", loc))
            else:
                blocks.append(block)
    return Document(unit, blocks, issues)
