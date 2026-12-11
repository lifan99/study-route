"""Verify a single year-labelled spreadsheet measurement against its original cell excerpt."""

import re
from dataclasses import dataclass
from decimal import Decimal

_YEAR = re.compile(r"(?<!\d)[12]\d{3}(?!\d)")
_CELL = re.compile(r"([A-Z]+)([1-9]\d*)")
_NUMBER = r"[+−-]?(?:\d+(?:\.\d+)?|\.\d+)"


@dataclass(frozen=True)
class Measurement:
    row: str
    year: str
    metric: str
    value: Decimal
    unit: str


def _compact(text: str) -> str:
    return "".join(text.split()).replace("（", "(").replace("）", ")").replace("℃", "°C")


def _measurement(passage: dict) -> Measurement | None:
    loc = passage["locator"]
    address = _CELL.fullmatch(loc.get("range", ""))
    lines = passage["text"].splitlines()
    if not address or len(lines) != 2:
        return None
    columns, records = loc.get("columns", []), loc.get("records", [])
    headers, values = (line.split("\t") for line in lines)
    if (
        len(columns) != 2
        or address[1] != columns[1]
        or len(records) != 2
        or records[-1] != int(address[2])
        or len(columns) != len(headers)
        or len(headers) != len(values)
    ):
        return None
    header = _compact(headers[1])
    years = _YEAR.findall(header)
    unit_match = re.fullmatch(r"(.+)\(([^()]+)\)", header)
    if len(years) != 1 or not unit_match or not re.fullmatch(_NUMBER, values[1]):
        return None
    metric = unit_match[1].replace(years[0], "").strip("年-_")
    if not metric or not values[0]:
        return None
    return Measurement(
        _compact(values[0]), years[0], metric, Decimal(values[1].replace("−", "-")), unit_match[2]
    )


# Only certify a direct lookup. Residual words may describe a different source,
# another quantity, a comparison or a request for an explanation.
_LOOKUP_WORDS = re.compile(
    r"请|按|根据|在|从|工作表|数据表|记录|表中|中|找到|查找|读取|读出|给出|回答|查询|"
    r"是多少|多少|是什么|是|数值|及其|以及|及|和|单位|年|的|[，,。？?「」]"
)


def _asks_for_cell(text: str, measurement: Measurement, sheet: str | None) -> bool:
    rest = _compact(text)
    for token in (measurement.row, measurement.year, measurement.metric):
        if token not in rest:
            return False
        rest = rest.replace(token, "", 1)
    if sheet:
        rest = rest.replace(_compact(sheet), "", 1)
    return not _LOOKUP_WORDS.sub("", rest)


def check_cell_answer(
    goal: str, prompt: str, answer: str, passages: list[dict], support: list[dict]
) -> dict | None:
    cells = [
        p
        for p in passages
        if (p.get("locator") or {}).get("kind") in {"sheet", "records"} and p.get("kind") == "table"
    ]
    years = set(_YEAR.findall(goal))
    if not years:
        return None
    if not cells:
        if re.search(r"工作表|数据表|单元格|表格", goal) and re.search(r"单位|数值|多少", goal):
            return {"outcome": "unresolved_target"}
        return None
    # Only a single, source-addressable measurement can certify this kind of short answer.
    matches = []
    for p in cells:
        m = _measurement(p)
        sheet = p["locator"].get("sheet")
        if m and years == {m.year} and _asks_for_cell(goal, m, sheet):
            matches.append((p, m))
    if len(matches) != 1:
        # A dated lookup without a verifiable cell stays open. Other learning
        # objectives (e.g. explaining a trend) retain their existing assessment.
        if (
            not matches
            and re.search(r"解释|分析|论证|讨论|原因", goal)
            and not re.search(r"单位|数值|多少", goal)
        ):
            return None
        return {"outcome": "unresolved_target"}
    passage, m = matches[0]
    if not _asks_for_cell(prompt, m, passage["locator"].get("sheet")):
        return {"outcome": "unresolved_target"}
    trace = {
        "passage_id": passage["id"],
        "version": passage["version"],
        "locator": passage["locator"],
    }
    if not any(ref["passage_id"] == passage["id"] for ref in support):
        return trace | {"outcome": "unsupported_cell"}
    # Match the whole assertion: a number inside a negation or a second claim proves nothing.
    row, year, metric, unit = map(re.escape, (m.row, m.year, m.metric, m.unit))
    claim = re.fullmatch(
        rf"(?:{row}(?:在|的)?)?(?:{year}年?的?)?(?:{metric})?(?:为|是|看起来是|=|：|:)?"
        rf"({_NUMBER}){unit}[。.]?",
        _compact(answer),
    )
    split_number = re.search(r"(?<=[\d.])\s+(?=[\d.])", answer)
    matched = (
        not split_number and claim is not None and Decimal(claim[1].replace("−", "-")) == m.value
    )
    return trace | {"outcome": "verified" if matched else "unverified_answer"}
