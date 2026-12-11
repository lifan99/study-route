"""Extract bounded, labelled TSV quotations with their original spreadsheet coordinates."""

import csv
import io
import re
from collections import Counter
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zipfile import ZipFile

from defusedxml import ElementTree
from openpyxl import load_workbook
from openpyxl.utils import coordinate_to_tuple, get_column_letter

from .document import Block, Document, Gap

# Kept below the passage splitter's 640-character boundary. Splitting a TSV
# mid-row would detach values from their labels.
_QUOTE_LIMIT = 600
_GRID_LIMIT = 120_000
_BLOCK_LIMIT = 12_000
_UNIT_LABELS = {"单位", "计量单位", "unit", "units"}

# A projected excerpt omits the intervening rows. Only project a run of
# recognisable observations. A text cell in a measurement column can be the
# next section's heading, even when its first column has a completely new name.
_SCALAR = re.compile(
    r"(?:[+\-−]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?%?"
    r"|\d{1,4}[-/]\d{1,2}[-/]\d{1,4}(?: \d{1,2}:\d{2}(?::\d{2})?)?"
    r"|\d{1,2}:\d{2}(?::\d{2})?|TRUE|FALSE)"
)


@dataclass
class Row:
    number: int
    values: list[str | None]
    lines: tuple[int, int] | None = None


def _escape(text: str) -> str:
    # A newline or tab inside one cell must never introduce a different row/column.
    return (
        text.replace("\\", "\\\\")
        .replace("\t", r"\t")
        .replace("\r", r"\r")
        .replace("\n", r"\n")
        .replace("\u2028", r"\u2028")
        .replace("\u2029", r"\u2029")
        .replace("\x85", r"\x85")
    )


def _address(row, col):
    return f"{get_column_letter(col)}{row}"


def _location(unit, sheet, address):
    source = f"工作表「{sheet}」" if sheet is not None else "数据表"
    locator = {"kind": "sheet" if sheet is not None else "records", "unit": unit}
    if sheet is not None:
        locator["sheet"] = sheet
    return locator | {"range": address, "label": f"{source} {address}"}


def _located_rows(unit, sheet, address, rows, columns):
    loc = _location(unit, sheet, address)
    loc["columns"] = [get_column_letter(col) for col in columns]
    loc["records"] = [row.number for row in rows]
    if rows[-1].lines is not None:
        first = rows[0].lines[0] if ":" in address else rows[-1].lines[0]
        last = rows[-1].lines[1]
        loc.update(line_start=first, line_end=last, header_line=rows[0].lines[0])
        loc["label"] += f"（原文件第 {first}–{last} 行）"
    return loc


def _append_table(unit, sheet, rows, columns, blocks, issues):
    first, last = rows[0], rows[-1]
    extent = f"{_address(first.number, columns[0])}:{_address(last.number, columns[-1])}"
    if any(len(row.values) != len(columns) for row in rows):
        issues.append(Gap("table", _location(unit, sheet, extent)))
        return

    # None is a cell whose display cannot be verified. An actual empty cell is "".
    size = sum(sum(len(value or "") + 1 for value in row.values) for row in rows)
    if size <= _QUOTE_LIMIT and all(None not in row.values for row in rows):
        text = "\n".join("\t".join(row.values) for row in rows)
        loc = _located_rows(unit, sheet, extent, rows, columns)
        if len(rows) == 1 or len(columns) == 1:
            blocks.append(Block(text, loc, "table"))
            return
        blocks.append(Block(text, loc, "table", evidence_use="preview_only"))

    # Each excerpt identifies one cell by its source row label and column
    # header. Do not borrow a heading across blank sections or duplicate labels.
    headers = first.values
    header_counts = Counter(headers)
    if not headers[0]:
        issues.append(Gap("table", _location(unit, sheet, extent)))
        return
    unit_columns = [i for i, h in enumerate(headers) if h and h.strip().casefold() in _UNIT_LABELS]
    measures = [i for i in range(1, len(columns)) if i not in unit_columns]
    for index, row in enumerate(rows[1:], 1):
        key = (row.values[0] or "").strip().casefold()
        values = [row.values[i].strip() for i in measures if row.values[i]]
        if (
            not key
            or key == headers[0].strip().casefold()
            or key in _UNIT_LABELS
            or not values
            or not all(_SCALAR.fullmatch(value) for value in values)
            # A row of four-digit years can be an unmerged second header tier.
            or (len(values) > 1 and all(re.fullmatch(r"[12]\d{3}", value) for value in values))
        ):
            area = f"{_address(row.number, columns[0])}:{_address(last.number, columns[-1])}"
            issues.append(Gap("table", _location(unit, sheet, area)))
            rows = rows[:index]
            if len(rows) == 1:
                return
            break
    row_counts = Counter(row.values[0] for row in rows[1:])
    incomplete = False
    for row in rows[1:]:
        key = row.values[0]
        for index in range(1, len(columns)):
            value, heading = row.values[index], headers[index]
            if value in ("", None):
                continue
            if not key or row_counts[key] != 1 or not heading or header_counts[heading] != 1:
                incomplete = True
                continue
            selected = sorted({0, index, *unit_columns})
            if any(not row.values[i] or header_counts[headers[i]] != 1 for i in unit_columns):
                incomplete = True
                continue
            text = (
                "\t".join(headers[i] for i in selected)
                + "\n"
                + "\t".join(row.values[i] for i in selected)
            )
            if len(text) > _QUOTE_LIMIT:
                incomplete = True
                continue
            address = _address(row.number, columns[index])
            loc = _located_rows(unit, sheet, address, [first, row], [columns[i] for i in selected])
            blocks.append(Block(text, loc, "table"))
            if len(blocks) > _BLOCK_LIMIT:
                raise ValueError("可定位的表格片段过多，请分表导入。")
    if incomplete or len(rows) < 2 or len(columns) < 2:
        issues.append(Gap("table", _location(unit, sheet, extent)))


def _delimited(raw, delimiter):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("表格编码无法确认，请另存为 UTF-8。") from exc
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        raise ValueError("文本表格含有无法可靠显示的控制字符。")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    rows = []
    previous = cells = 0
    try:
        for number, values in enumerate(reader, 1):
            cells += max(1, len(values))
            if cells > _GRID_LIMIT or len(values) > 16_384:
                raise ValueError("数据表超过可核对的行列上限，请分表导入。")
            rows.append(Row(number, [_escape(v) for v in values], (previous + 1, reader.line_num)))
            previous = reader.line_num
    except csv.Error as exc:
        raise ValueError("无法确定表格的列或引号边界，请检查原文件。") from exc
    if not rows or not any(any(row.values) for row in rows):
        raise ValueError("表格没有可读取的内容。")
    width = max(len(r.values) for r in rows)
    blocks, issues = [], []
    _append_table(1, None, rows, list(range(1, width + 1)), blocks, issues)
    return Document(1, blocks, issues)


_DATE_FORMATS = {
    "yyyy-mm-dd": "%Y-%m-%d",
    "yyyy/mm/dd": "%Y/%m/%d",
    "mm/dd/yyyy": "%m/%d/%Y",
    "dd/mm/yyyy": "%d/%m/%Y",
    "yyyy-mm-dd hh:mm:ss": "%Y-%m-%d %H:%M:%S",
    "yyyy-mm-dd h:mm:ss": "%Y-%m-%d {hour}:%M:%S",
    "hh:mm:ss": "%H:%M:%S",
    "hh:mm": "%H:%M",
}


def _display(cell):
    value, fmt = cell.value, cell.number_format or "General"
    if value is None:
        return ""
    if cell.data_type == "e":
        return None
    if isinstance(value, str):
        # A fourth format section can replace literal text with custom output.
        return _escape(value) if ";" not in fmt else None
    if isinstance(value, bool):
        return ("TRUE" if value else "FALSE") if fmt.casefold() == "general" else None
    if isinstance(value, datetime | date | time):
        pattern = _DATE_FORMATS.get(fmt.casefold())
        if pattern:
            return value.strftime(pattern).replace("{hour}", str(getattr(value, "hour", 0)))
        return None
    if not isinstance(value, int | float):
        return None
    decimal = Decimal(str(value))
    if fmt.casefold() == "general":
        plain = format(decimal, "f")
        if "." in plain:
            plain = plain.rstrip("0").rstrip(".")
        return plain if len(plain.lstrip("-")) <= 11 else None
    number = re.fullmatch(r"(#,##)?0(?:\.(0{1,12}))?(%)?", fmt)
    if not number:
        return None
    places = len(number[2] or "")
    if number[3]:
        decimal *= 100
    try:
        rounded = decimal.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return format(rounded, f"{',' if number[1] else ''}.{places}f") + (number[3] or "")


def _sheet_layout(stream):
    # Read-only worksheets provide typed cells but omit visibility, merged ranges
    # and drawings. Read just those features and bound iteration by actual cells,
    # independent of the optional (sometimes stale) dimension in the XML.
    hidden_rows, hidden_cols, uncertain = set(), [], []
    min_row, min_col, max_row, max_col = 1_048_577, 16_385, 0, 0
    has_drawing = False
    current_row = last_col = 0
    for event, node in ElementTree.iterparse(stream, events=("start", "end"), forbid_dtd=True):
        if event == "end":
            node.clear()
            continue
        name = node.tag.rsplit("}", 1)[-1]
        if name == "row":
            number = int(node.get("r", current_row + 1))
            if not current_row < number <= 1_048_576:
                raise ValueError("工作表行号无法核对。")
            current_row, last_col = number, 0
            if node.get("hidden") in ("1", "true"):
                hidden_rows.add(number)
        elif name == "c":
            addr = node.get("r")
            row, col = coordinate_to_tuple(addr) if addr else (current_row, last_col + 1)
            if row != current_row or not last_col < col <= 16_384:
                raise ValueError("工作表单元格地址无法核对。")
            last_col = col
            min_row, min_col = min(min_row, row), min(min_col, col)
            max_row, max_col = max(max_row, row), max(max_col, col)
        elif name == "col" and node.get("hidden") in ("1", "true"):
            hidden_cols.append((int(node.attrib["min"]), int(node.attrib["max"])))
        elif name == "mergeCell":
            uncertain.append(node.attrib["ref"])
        elif name == "conditionalFormatting":
            uncertain.extend(node.get("sqref", "").split() or [""])
        elif name == "sheetFormatPr" and node.get("zeroHeight") in ("1", "true"):
            uncertain.append("")
        elif name in {"drawing", "legacyDrawing", "picture"}:
            has_drawing = True
    bounds = min_row, min_col, max_row, max_col
    return bounds, hidden_rows, hidden_cols, uncertain, has_drawing


def _excel(raw):
    blocks, issues = [], []
    grid_cells = 0
    with ExitStack() as stack:
        archive = stack.enter_context(ZipFile(io.BytesIO(raw)))
        books = [
            stack.enter_context(
                closing(
                    load_workbook(
                        io.BytesIO(raw), read_only=True, data_only=cached, keep_links=False
                    )
                )
            )
            for cached in (False, True)
        ]
        sheets = books[0].sheetnames
        for unit, sheet in enumerate(sheets, 1):
            ws = books[0][sheet]
            if ws.sheet_state != "visible":
                continue
            if not hasattr(ws, "iter_rows"):
                issues.append(Gap("drawing", _location(unit, sheet, "")))
                continue
            # openpyxl does not expose the resolved XML member through its public API.
            with archive.open(ws._worksheet_path) as xml:
                bounds, hidden_rows, hidden_cols, uncertain, drawing = _sheet_layout(xml)
            r1, c1, r2, c2 = bounds
            if drawing:
                issues.append(Gap("drawing", _location(unit, sheet, "")))
            if uncertain:
                issues.extend(Gap("table", _location(unit, sheet, area)) for area in uncertain)
                continue
            if not r2:
                continue
            grid_cells += (r2 - r1 + 1) * (c2 - c1 + 1)
            if grid_cells > _GRID_LIMIT:
                raise ValueError("工作表占用的行列范围过大，请分表导入。")
            excluded = set()
            for left, right in hidden_cols:
                excluded.update(range(max(left, c1), min(right, c2) + 1))
            columns = [col for col in range(c1, c2 + 1) if col not in excluded]
            if not columns:
                continue
            selection = dict(min_row=r1, min_col=c1, max_row=r2, max_col=c2)
            formulas, caches = (book[sheet].iter_rows(**selection) for book in books)
            rows = []
            for number, (live, saved) in enumerate(zip(formulas, caches, strict=True), r1):
                if number in hidden_rows:
                    continue
                row = []
                for col in columns:
                    cell = live[col - c1]
                    if cell.data_type == "f":
                        loc = _location(unit, sheet, _address(number, col))
                        cached = saved[col - c1]
                        formula = cell.value
                        loc.update(
                            formula=formula
                            if isinstance(formula, str)
                            else getattr(formula, "text", None),
                            cache_status="missing" if cached.value is None else "present",
                        )
                        if cached.value is not None:
                            loc["cached_display"] = _display(cached)
                        issues.append(Gap("formula", loc))
                        row.append(None)
                    else:
                        value = _display(cell)
                        if value is None:
                            issues.append(
                                Gap("table", _location(unit, sheet, _address(number, col)))
                            )
                        row.append(value)
                rows.append(Row(number, row))
            if rows and any(any(row.values) for row in rows):
                _append_table(unit, sheet, rows, columns, blocks, issues)
    if not blocks and not issues:
        raise ValueError("工作簿没有可读取的可见内容。")
    return Document(len(sheets), blocks, issues)


def parse(raw: bytes, extension: str) -> Document:
    """Read a workbook or UTF-8 delimited file into source-located tables and gaps."""
    if extension in (".csv", ".tsv"):
        return _delimited(raw, "," if extension == ".csv" else "\t")
    if extension == ".xlsx":
        return _excel(raw)
    raise ValueError("无法识别的数据表格式。")
