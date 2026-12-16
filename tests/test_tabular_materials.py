import csv
import io
from datetime import date
from zipfile import ZipFile

import pytest


def parse(raw, extension):
    from study_route.materials.tabular import parse as parse_material

    return parse_material(raw, extension)


def xlsx(*sheets):
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    for title, populate in sheets:
        populate(book.create_sheet(title))
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


def test_short_csv_retains_empty_cells_and_quoted_newline_in_one_record():
    raw = '\ufeff组别,2024（℃）,2025（℃）\r\n"实验\nB",,24\r\n'.encode()
    doc = parse(raw, ".csv")
    assert doc.units == 1
    [block] = [b for b in doc.blocks if b.evidence_use == "preview_only"]
    assert block.kind == "table"
    assert block.text.splitlines() == ["组别\t2024（℃）\t2025（℃）", r"实验\nB" + "\t\t24"]
    assert block.locator["range"] == "A1:C2"
    assert block.locator["line_start"] == 1
    assert block.locator["line_end"] == 3
    assert block.locator["records"] == [1, 2]


def test_short_tsv_retains_row_and_column_order():
    doc = parse("组别\t甲\t乙\nB\t24\t25\n".encode(), ".tsv")
    preview, a, b = doc.blocks
    assert (preview.kind, preview.text) == ("table", "组别\t甲\t乙\nB\t24\t25")
    assert preview.evidence_use == "preview_only"
    assert [(hit.locator["range"], hit.text) for hit in [a, b]] == [
        ("B2", "组别\t甲\nB\t24"),
        ("C2", "组别\t乙\nB\t25"),
    ]


def test_large_csv_repeats_original_headers_and_resolves_target_in_source():
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["组别", "2024（℃）", "2025（℃）"])
    writer.writerow(["实验\nA", "24", "24"])
    for i in range(100):
        writer.writerow([f"实验组{i}", "24", "24"])
    doc = parse(stream.getvalue().encode(), ".csv")
    (hit,) = [b for b in doc.blocks if b.locator["range"] == "C102"]
    assert hit.text == "组别\t2025（℃）\n实验组99\t24"
    assert hit.locator["records"] == [1, 102]
    assert (hit.locator["line_start"], hit.locator["line_end"]) == (103, 103)
    assert "C102" in hit.locator["label"]


@pytest.mark.parametrize("raw", [b'a,b\nA,"unfinished', b"a,b\nbad,\xff", b"a,b\nx,\0"])
def test_invalid_csv_is_rejected_before_publication(raw):
    with pytest.raises(ValueError):
        parse(raw, ".csv")


def test_ragged_csv_preserves_uncertain_relationship_as_gap():
    doc = parse(b"group,2024,2025\nB,24\nA,1,2,3", ".csv")
    assert not doc.blocks
    assert any(i.kind == "table" for i in doc.issues)


def test_xlsx_sheet_identity_offsets_labels_and_hidden_data():
    def first(ws):
        ws.append(["组别", "2025（℃）"])
        ws.append(["实验 A", 24])

    def target(ws):
        ws["B2"], ws["C2"], ws["D2"] = "组别", "教师备注", "2025（℃）"
        ws["B3"], ws["C3"], ws["D3"] = "实验 B", "密钥标记", 24
        ws["B4"], ws["D4"] = "隐藏行标记", 24
        ws.column_dimensions["C"].hidden = True
        ws.row_dimensions[4].hidden = True

    def hidden(ws):
        ws.append(["隐藏表内容"])
        ws.sheet_state = "hidden"

    doc = parse(xlsx(("旧实验", first), ("隐藏", hidden), ("温度", target)), ".xlsx")
    assert doc.units == 3
    first_block, target_block = [b for b in doc.blocks if ":" in b.locator["range"]]
    assert first_block.locator["sheet"] == "旧实验"
    assert target_block.locator["sheet"] == "温度"
    assert target_block.locator["unit"] == 3
    assert target_block.locator["range"] == "B2:D3"
    assert target_block.locator["columns"] == ["B", "D"]
    assert target_block.text == "组别\t2025（℃）\n实验 B\t24"
    assert not any("隐藏表内容" in b.text or "密钥标记" in b.text for b in doc.blocks)


def test_xlsx_displays_known_formats_and_keeps_unknown_unit_format_for_review():
    def data(ws):
        ws.append(["样本", "日期", "比率", "读数"])
        ws.append(["B", date(2025, 1, 2), 0.125, 1.235])
        ws["B2"].number_format = "yyyy-mm-dd"
        ws["C2"].number_format = "0.0%"
        ws["D2"].number_format = "0.00"

    def custom(ws):
        ws.append(["样本", "温度"])
        ws.append(["A", 9999])
        ws["B2"].number_format = '0.00"°C"'

    doc = parse(xlsx(("测量", data), ("其他", custom)), ".xlsx")
    assert "B\t2025-01-02\t12.5%\t1.24" in doc.blocks[0].text
    assert not any("9999" in b.text for b in doc.blocks)
    assert any(i.locator.get("range") == "B2" for i in doc.issues)


def test_xlsx_formula_cache_and_merged_headers_are_not_plain_values():
    def formulas(ws):
        ws.append(["组别", "总数", "倍数"])
        ws.append(["B", "=1+2", "=2*2"])

    def merge(ws):
        ws.append(["组别", "温度（℃）", None])
        ws.merge_cells("B1:C1")
        ws.append(["B", 23, 24])

    original = xlsx(("计算", formulas), ("分组表头", merge))
    saved = io.BytesIO()
    with ZipFile(io.BytesIO(original)) as source, ZipFile(saved, "w") as out:
        for name in source.namelist():
            data = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                assert b"<f>1+2</f><v></v>" in data
                data = data.replace(b"<f>1+2</f><v></v>", b"<f>1+2</f><v>3</v>")
            out.writestr(name, data)
    doc = parse(saved.getvalue(), ".xlsx")
    assert not doc.blocks
    gaps = {i.locator["range"]: i for i in doc.issues}
    assert gaps["B2"].kind == "formula"
    assert gaps["B2"].locator["formula"] == "=1+2"
    assert gaps["B2"].locator["cache_status"] == "present"
    assert gaps["B2"].locator["cached_display"] == "3"
    assert gaps["C2"].locator["cache_status"] == "missing"
    assert gaps["B1:C1"].kind == "table"


def test_xlsx_sparse_extreme_coordinates_do_not_expand_dense_grid():
    def sparse(ws):
        ws["A1"], ws["XFD1048576"] = "样本", 24

    with pytest.raises(ValueError):
        parse(xlsx(("稀疏表", sparse)), ".xlsx")


def test_large_table_keeps_row_specific_units_with_each_value():
    rows = ["实验,单位,2024,2025", "实验 A,℃,24,24"]
    rows.extend(f"实验组{i},℉,24,24" for i in range(100))
    doc = parse(("\n".join(rows)).encode(), ".csv")
    [hit] = [b for b in doc.blocks if b.locator["range"] == "D102"]
    assert hit.text == "实验\t单位\t2025\n实验组99\t℉\t24"
    assert hit.locator["columns"] == ["A", "B", "D"]


def test_separate_units_row_in_large_table_cannot_lose_units():
    rows = ["实验,2024,2025", "单位,℃,℃"]
    rows.extend(f"实验组{i},24,24" for i in range(100))
    doc = parse(("\n".join(rows)).encode(), ".csv")
    assert not doc.blocks
    assert any(i.kind == "table" for i in doc.issues)


def test_sheet_with_default_hidden_rows_does_not_disclose_values():
    def hidden(ws):
        ws.append(["样本", "保密数据"])
        ws.append(["标记", 24])
        ws.sheet_format.zeroHeight = True

    doc = parse(xlsx(("默认隐藏", hidden)), ".xlsx")
    assert not doc.blocks
    assert doc.issues


def test_conditional_number_format_must_not_be_quoted_as_general():
    from openpyxl.formatting.rule import Rule
    from openpyxl.styles.differential import DifferentialStyle
    from openpyxl.styles.numbers import NumberFormat

    def conditional(ws):
        ws.append(["样本", "比率"])
        ws.append(["示例 A", 0.25])
        style = DifferentialStyle(numFmt=NumberFormat(numFmtId=10, formatCode="0.00%"))
        ws.conditional_formatting.add(
            "B2",
            Rule(type="cellIs", operator="greaterThan", formula=["0"], dxf=style),
        )

    doc = parse(xlsx(("条件格式", conditional)), ".xlsx")
    assert all("0.25" not in b.text for b in doc.blocks)
    assert any(i.kind == "table" and i.locator["range"] == "B2" for i in doc.issues)


def test_retrieval_citation_and_preview_resolve_repeated_24_to_sheet_and_cell(tmp_path):
    import sqlite3

    from study_route.evidence.adjudication import checked_quotes
    from study_route.materials import library

    def temperatures(sheet):
        sheet.append(["地点", "2024 年（℃）", "2025 年（℃）"])
        sheet.append(["A 地", 21, 24])
        sheet.append(["B 地", 24, 24])

    def humidity(sheet):
        sheet.append(["地点", "2024 年（%）", "2025 年（%）"])
        sheet.append(["A 地", 24, 20])
        sheet.append(["B 地", 24, 24])

    raw = xlsx(("湿度", humidity), ("温度", temperatures))
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        library.init_db(db)
        material = library.ingest(db, tmp_path, "P", "观测.xlsx", raw)
        hits = library.search(db, "P", [material["id"]], "B 地在 2025 年的温度是多少")
        first = hits[0]
        ref = checked_quotes([{"passage_id": first["id"], "quote": "24"}], {first["id"]: first})[0]
        assert ref["locator"]["sheet"] == "温度"
        assert ref["locator"]["range"] == "C3"
        assert ref["quote"] == "地点\t2025 年（℃）\nB 地\t24"
        assert all(":" not in hit["locator"]["range"] for hit in hits)
        view = library.unit_contents(db, "P", material["id"], ref["version"], 2)
        assert any(row["id"] == first["id"] and row["text"] == ref["quote"] for row in view)
        assert any(
            row["locator"]["range"] == "A1:C3" and "A 地\t21\t24" in row["text"] for row in view
        )


@pytest.mark.parametrize("extension", [".xlsx", ".csv"])
@pytest.mark.parametrize("second_key", ["地点", "测站"])
def test_projected_value_does_not_borrow_header_from_preceding_table(extension, second_key):
    from study_route.materials.ingest import prepare_material

    rows = [["地点", "温度（℃）"], ["A", 24], [second_key, "降水量（mm）"], ["B", 11]]
    if extension == ".xlsx":

        def populate(sheet):
            for row in rows:
                sheet.append(row)

        raw = xlsx(("观测", populate))
    else:
        stream = io.StringIO(newline="")
        csv.writer(stream).writerows(rows)
        raw = stream.getvalue().encode()

    _, passages, issues = prepare_material(raw, "观测" + extension)
    indexed = {p.locator["range"]: p.text for p in passages if p.evidence_use == "eligible"}
    assert indexed["B2"] == "地点\t温度（℃）\nA\t24"
    assert "B3" not in indexed
    assert "B4" not in indexed
    assert any(i["locator"]["range"] == "A3:B4" and i["kind"] == "table" for i in issues)
    assert any(p.evidence_use == "preview_only" and "B\t11" in p.text for p in passages)


def test_multilevel_header_is_not_converted_to_row_of_measurements():
    raw = "地点,温度（℃）,降水量（mm）\n测点,早间,晚间\nA,24,11\n".encode()
    doc = parse(raw, ".csv")
    assert not [b for b in doc.blocks if b.evidence_use == "eligible"]
    assert any(i.locator["range"] == "A2:C3" for i in doc.issues)


def test_unmerged_year_subheaders_cannot_be_interpreted_as_measurements():
    raw = "地点,温度（℃）,降水量（mm）\n测站,2024,2025\nA,24,11\n".encode()
    doc = parse(raw, ".csv")
    assert not [b for b in doc.blocks if b.evidence_use == "eligible"]
    assert any(i.locator["range"] == "A2:C3" for i in doc.issues)
