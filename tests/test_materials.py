import io
import sqlite3
from pathlib import Path

import pytest


def pdf_bytes(*pages):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen.canvas import Canvas

    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    buffer = io.BytesIO()
    canvas = Canvas(buffer, invariant=True)
    for page in pages:
        canvas.setFont("STSong-Light", 12)
        canvas.drawString(40, 720, page)
        canvas.showPage()
    canvas.save()
    return buffer.getvalue()


@pytest.fixture
def db(tmp_path):
    from study_route.materials import library

    with sqlite3.connect(tmp_path / "library.sqlite") as conn:
        conn.row_factory = sqlite3.Row
        library.init_db(conn)
        yield conn


def test_search_only_returns_selected_current_project_and_physical_page(db, tmp_path):
    from study_route.materials.library import ingest, page_issues, search

    definition = "凝华是物质从气态直接变成固态的过程。"
    selected = ingest(db, tmp_path, "p", "物态.pdf", pdf_bytes("", definition))
    other = ingest(db, tmp_path, "q", "物态.pdf", pdf_bytes("凝华的另一种解释。"))
    extra = ingest(db, tmp_path, "p", "讲义.pdf", pdf_bytes("凝华也能发生在窗上。"))

    passages = search(db, "p", [selected["id"], other["id"]], "凝华是什么意思？")
    assert len(passages) == 1
    passage = passages[0]
    assert passage["id"]
    assert passage["text"] == definition
    assert passage.get("kind") == "text"
    assert isinstance(passage.get("parser_version"), str) and passage["parser_version"]
    left, top, right, bottom = passage["box"]
    assert 0 <= left < right <= 1 and 0 <= top < bottom <= 1
    assert passage["page"] == 2
    assert passage["version"] == selected["version"]
    assert passage["material_id"] == selected["id"] and passage["name"] == "物态.pdf"
    assert selected["pages"] == 2
    assert page_issues(db, "p", selected["id"], selected["version"]) == [
        {"page": 1, "kind": "blank", "box": None}
    ]
    assert search(db, "p", [], "凝华") == []
    assert search(db, "q", [extra["id"]], "凝华") == []
    assert search(db, "p", [selected["id"]], "什么是线粒体？") == []
    assert search(db, "p", [selected["id"]], "“” !? * OR") == []


def test_replacement_pins_original_files_and_preserves_passage_id_on_retry(db, tmp_path):
    from study_route.materials.library import ingest, list_materials, resolve_pdf, search

    old = pdf_bytes("凝华是气态直接变成固态。")
    new = pdf_bytes("蒸发是液体表面发生的汽化。")
    first = ingest(db, tmp_path, "p", "讲义.pdf", old)
    passage = search(db, "p", [first["id"]], "凝华")[0]
    assert ingest(db, tmp_path, "p", "讲义.pdf", old) == first
    assert search(db, "p", [first["id"]], "凝华")[0] == passage
    current = ingest(db, tmp_path, "p", "讲义.pdf", new)

    assert first["id"] == current["id"] and first["version"] != current["version"]
    assert list_materials(db, "p") == [current]
    assert list_materials(db, "q") == []
    assert search(db, "p", [first["id"]], "凝华") == []
    assert resolve_pdf(db, tmp_path, "p", first["id"], first["version"]).read_bytes() == old
    assert resolve_pdf(db, tmp_path, "p", first["id"], current["version"]).read_bytes() == new
    for project, version in [("q", first["version"]), ("p", "../outside")]:
        with pytest.raises(FileNotFoundError):
            resolve_pdf(db, tmp_path, project, first["id"], version)
    resolve_pdf(db, tmp_path, "p", first["id"], first["version"]).unlink()
    with pytest.raises(FileNotFoundError):
        resolve_pdf(db, tmp_path, "p", first["id"], first["version"])

    # Re-importing the old hash restores the original and retains its qualified passage IDs.
    assert ingest(db, tmp_path, "p", "讲义.pdf", old) == first
    assert resolve_pdf(db, tmp_path, "p", first["id"], first["version"]).read_bytes() == old
    assert resolve_pdf(db, tmp_path, "p", first["id"], current["version"]).read_bytes() == new
    assert search(db, "p", [first["id"]], "凝华") == [passage]
    assert search(db, "p", [first["id"]], "蒸发") == []


@pytest.mark.parametrize("kind", ["empty", "broken", "blank", "unsafe-name"])
def test_invalid_import_cannot_replace_published_material(db, tmp_path, kind):
    from study_route.materials.library import ingest, list_materials

    original = pdf_bytes("初始讲义写有可读的文字。")
    first = ingest(db, tmp_path, "p", "讲义.pdf", original)
    raw = {
        "empty": b"",
        "broken": b"%PDF-invalid",
        "blank": pdf_bytes(""),
        "unsafe-name": original,
    }[kind]
    filename = "../讲义.pdf" if kind == "unsafe-name" else "讲义.pdf"
    with pytest.raises(ValueError, match="文字|PDF|名称"):
        ingest(db, tmp_path, "p", filename, raw)
    assert list_materials(db, "p") == [first]


def test_failed_original_write_leaves_no_searchable_version(db, tmp_path):
    from study_route.materials.library import ingest, list_materials

    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    with pytest.raises(OSError):
        ingest(db, blocked, "p", "讲义.pdf", pdf_bytes("固态物质。"))
    assert list_materials(db, "p") == []


def test_damaged_original_is_unavailable_instead_of_displaying_changed_text(db, tmp_path):
    from study_route.materials.library import ingest, resolve_pdf

    doc = ingest(db, tmp_path, "p", "记录.pdf", pdf_bytes("原始版本。"))
    path = resolve_pdf(db, tmp_path, "p", doc["id"], doc["version"])
    path.write_bytes(pdf_bytes("与引用不同的内容。"))
    with pytest.raises(FileNotFoundError):
        resolve_pdf(db, tmp_path, "p", doc["id"], doc["version"])


def test_two_imports_of_same_name_keep_both_addressable_versions(db, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from threading import Barrier

    from study_route.materials.library import ingest, list_materials, resolve_pdf

    originals = [pdf_bytes("水滴发生蒸发。"), pdf_bytes("冰晶发生升华。")]
    start = Barrier(2)

    def upload(raw):
        with closing(sqlite3.connect(tmp_path / "library.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            start.wait(timeout=5)
            return ingest(conn, tmp_path, "p", "讲义.pdf", raw)

    with ThreadPoolExecutor(max_workers=2) as workers:
        versions = list(workers.map(upload, originals))

    assert versions[0]["id"] == versions[1]["id"]
    assert list_materials(db, "p") in ([versions[0]], [versions[1]])
    for version, raw in zip(versions, originals, strict=True):
        path = resolve_pdf(db, tmp_path, "p", version["id"], version["version"])
        assert path.read_bytes() == raw


@pytest.mark.parametrize("surround_with_blank_pages", [False, True])
def test_image_only_version_remains_available_with_scoped_ocr_issue(
    db, tmp_path, surround_with_blank_pages
):
    from PIL import Image
    from reportlab.pdfgen.canvas import Canvas

    from study_route.materials import library

    buffer = io.BytesIO()
    canvas = Canvas(buffer, invariant=True)
    if surround_with_blank_pages:
        canvas.showPage()
    canvas.drawInlineImage(Image.new("RGB", (20, 20), color="navy"), 40, 80)
    canvas.showPage()
    if surround_with_blank_pages:
        canvas.showPage()
    canvas.save()
    raw = buffer.getvalue()
    scan = library.ingest(db, tmp_path, "p", "扫描.pdf", raw)
    assert scan["pages"] == (3 if surround_with_blank_pages else 1)
    assert library.search(db, "p", [scan["id"]], "扫描") == []
    library.ingest(db, tmp_path, "p", "扫描.pdf", pdf_bytes("扫描本现有正文。"))
    assert library.resolve_pdf(db, tmp_path, "p", scan["id"], scan["version"]).read_bytes() == raw
    issues = library.page_issues(db, "p", scan["id"], scan["version"])
    expected_pages = (
        [(1, "blank"), (2, "needs_ocr"), (3, "blank")]
        if surround_with_blank_pages
        else [(1, "needs_ocr")]
    )
    assert [(issue["page"], issue["kind"]) for issue in issues] == expected_pages
    for issue in issues:
        if issue["kind"] == "blank":
            assert issue["box"] is None
        else:
            assert issue["box"] is None or len(issue["box"]) == 4
    with pytest.raises(FileNotFoundError):
        library.page_issues(db, "q", scan["id"], scan["version"])
    with pytest.raises(FileNotFoundError):
        library.page_issues(db, "p", scan["id"], "another-version")


def test_failed_replace_preserves_old_version_and_can_retry(db, tmp_path, monkeypatch):
    from study_route.materials.library import ingest, list_materials, resolve_pdf

    old = pdf_bytes("冰晶上的凝华。")
    new = pdf_bytes("海面的蒸发。")
    first = ingest(db, tmp_path, "p", "记录.pdf", old)

    def fail_rename(*args):
        raise PermissionError("simulated rename failure")

    with monkeypatch.context() as fault:
        fault.setattr("os.replace", fail_rename)
        with pytest.raises(PermissionError):
            ingest(db, tmp_path, "p", "记录.pdf", new)

    assert list_materials(db, "p") == [first]
    old_path = resolve_pdf(db, tmp_path, "p", first["id"], first["version"])
    saved_files = [file for file in (tmp_path / "materials").rglob("*") if file.is_file()]
    assert saved_files == [old_path]
    second = ingest(db, tmp_path, "p", "记录.pdf", new)
    assert list_materials(db, "p") == [second]
    assert old_path.read_bytes() == old


def test_original_can_publish_with_windows_open_file_semantics(db, tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from study_route.materials.library import ingest, resolve_pdf

    # Linux permits renaming an open source. Apply the Windows sharing constraint
    # here as well, while keeping actual file writes and the real atomic rename.
    handles = Path("/proc/self/fd")
    replace = os.replace

    def replace_closed(source, target):
        if handles.is_dir() and any(fd.resolve() == source for fd in handles.iterdir()):
            raise PermissionError("open staging file cannot be renamed")
        replace(source, target)

    monkeypatch.setattr(os, "replace", replace_closed)
    raw = pdf_bytes("液体的沸点随气压改变。")
    material = ingest(db, tmp_path, "p", "气压.pdf", raw)
    path = resolve_pdf(db, tmp_path, "p", material["id"], material["version"])
    assert path.read_bytes() == raw


def test_source_reads_only_scoped_matching_locators_in_requested_order(db, tmp_path):
    from study_route.materials.library import ingest, read_passages, search_candidates

    def add(project, title, sentence):
        return ingest(db, tmp_path, project, title, pdf_bytes(sentence))["id"]

    snow = "凝华在低温的表面形成霜。"
    lamp = "凝华可在灯泡内壁形成沉积物。"
    a = add("p", "霜.pdf", snow)
    b = add("p", "灯.pdf", lamp)
    outsider = add("q", "他人的.pdf", "凝华可能形成冰晶。")
    selected = [a, b]

    a_hit = search_candidates(db, "p", [a], "凝华")[0]
    b_hit = search_candidates(db, "p", [b], "凝华")[0]
    q_hit = search_candidates(db, "q", [outsider], "凝华")[0]
    assert "text" not in a_hit
    requested = [
        b_hit | {"page": 99, "text": "不是原文", "name": "错误名称"},
        a_hit | {"version": "无效版本"},
        q_hit,
        a_hit | {"material_id": b},
        a_hit,
    ]
    passages = read_passages(db, "p", selected, requested)
    assert [(p["id"], p["page"], p["name"], p["text"]) for p in passages] == [
        (b_hit["id"], 1, "灯.pdf", lamp),
        (a_hit["id"], 1, "霜.pdf", snow),
    ]
    assert read_passages(db, "p", [a], [b_hit]) == []
    assert read_passages(db, "p", [], [a_hit]) == []
    add("p", "霜.pdf", "新版说明了蒸发。")
    assert read_passages(db, "p", selected, [a_hit]) == []


def test_table_kind_follows_the_sourced_passage_through_search_and_read(db, tmp_path):
    from reportlab.pdfgen.canvas import Canvas

    from study_route.materials import library

    buffer = io.BytesIO()
    doc = Canvas(buffer, pagesize=(400, 600), invariant=True)
    for x in (35, 135, 235, 335):
        doc.line(x, 380, x, 470)
    for y in (380, 410, 440, 470):
        doc.line(35, y, 335, y)
    for y, cells in zip(
        (450, 420, 390),
        [("Site", "2024 (kg)", "2025 (kg)"), ("A", "17", "24"), ("B", "24", "31")],
        strict=True,
    ):
        for x, cell in zip((45, 145, 245), cells, strict=True):
            doc.drawString(x, y, cell)
    doc.showPage()
    doc.save()

    material = library.ingest(db, tmp_path, "p", "counts.pdf", buffer.getvalue())
    selected = [material["id"]]
    hits = library.search_candidates(db, "p", selected, "Site")
    assert [hit.get("kind") for hit in hits] == ["table"]
    (source,) = library.read_passages(db, "p", selected, [hits[0] | {"kind": "text"}])
    assert source["kind"] == "table"
    assert source["text"] == "Site\t2024 (kg)\t2025 (kg)\nA\t17\t24\nB\t24\t31"


def test_old_flat_text_is_retired_while_its_original_and_history_survive_reimport(tmp_path):
    import hashlib
    import json
    from contextlib import closing

    from study_route.materials import library
    from study_route.turns.basis import issued_passages

    raw = pdf_bytes("准确的描述。", "独立的新章节。")
    edition = hashlib.sha256(raw).hexdigest()
    material_id = "legacy-material"
    ref = {"material_id": material_id, "version": edition, "id": "flat-text"}
    quote = "错接的数据。"
    source = {
        "material_id": material_id,
        "version": edition,
        "page": 1,
        "passage_id": ref["id"],
        "quote": quote,
    }
    basis = {"issued_question": {"goal": "核对数据", "prompt": "解释数值", "sources": [source]}}
    turn = {"project_id": "p", "situation_id": "before-upgrade", "prompt": "解释数值"}
    original = tmp_path / "materials" / material_id / edition / "original.pdf"
    original.parent.mkdir(parents=True)
    original.write_bytes(raw)

    # One old passage lacks a location; another has an earlier, untyped layout record.
    path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE materials (id TEXT PRIMARY KEY, project_id TEXT, name TEXT,
                                    version TEXT, UNIQUE(project_id, name));
            CREATE TABLE material_versions (material_id TEXT, version TEXT, pages INTEGER,
                                            PRIMARY KEY(material_id, version));
            CREATE TABLE material_passages (passage_rowid INTEGER PRIMARY KEY, id TEXT UNIQUE,
                                            material_id TEXT, version TEXT, page INTEGER, text TEXT);
            CREATE VIRTUAL TABLE material_fts USING fts5(words);
            CREATE TABLE material_passage_locations (
                passage_rowid INTEGER PRIMARY KEY REFERENCES material_passages(passage_rowid),
                parser_version TEXT NOT NULL, box TEXT NOT NULL
            );
            CREATE TABLE study_turns (id TEXT, project_id TEXT, state TEXT, result TEXT);
        """)
        db.execute("INSERT INTO materials VALUES (?, 'p', '讲义.pdf', ?)", (material_id, edition))
        db.execute("INSERT INTO material_versions VALUES (?, ?, 2)", (material_id, edition))
        db.execute(
            "INSERT INTO material_passages VALUES (1, ?, ?, ?, 1, ?)",
            (ref["id"], material_id, edition, quote),
        )
        db.execute(
            "INSERT INTO material_passages VALUES (2, 'older-layout', ?, ?, 1, ?)",
            (material_id, edition, "更早解析器的片段。"),
        )
        db.execute("INSERT INTO material_passage_locations VALUES (2, 'older-parser', 'null')")
        db.execute("INSERT INTO material_fts(rowid, words) VALUES (1, '错接 数据')")
        db.execute(
            "INSERT INTO study_turns VALUES ('before-upgrade', 'p', 'completed', ?)",
            (json.dumps(basis),),
        )

    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        library.init_db(db)
        older = db.execute(
            "SELECT * FROM material_passage_locations WHERE passage_rowid=2"
        ).fetchone()
        assert dict(older).get("kind") == "text"
        assert library.search(db, "p", [material_id], "数据") == []
        assert library.read_passages(db, "p", [material_id], [ref]) == []
        assert issued_passages(db, turn, "核对数据", [material_id]) == []
        assert library.page_issues(db, "p", material_id, edition) == [
            {"page": 1, "kind": "legacy", "box": None},
            {"page": 2, "kind": "legacy", "box": None},
        ]
        assert library.resolve_pdf(db, tmp_path, "p", material_id, edition).read_bytes() == raw

        current = library.ingest(db, tmp_path, "p", "讲义.pdf", raw)
        assert (current["id"], current["version"]) == (material_id, edition)
        assert library.page_issues(db, "p", material_id, edition) == []
        hits = library.search(db, "p", [material_id], "描述")
        assert [hit["text"] for hit in hits] == ["准确的描述。"]
        assert hits[0]["id"] != ref["id"] and hits[0]["parser_version"] and hits[0]["box"]
        assert library.ingest(db, tmp_path, "p", "讲义.pdf", raw) == current
        assert library.search(db, "p", [material_id], "描述") == hits
        assert library.search(db, "p", [material_id], "数据") == []
        assert library.read_passages(db, "p", [material_id], [ref]) == []
        assert issued_passages(db, turn, "核对数据", [material_id]) == []
        assert (
            db.execute("SELECT text FROM material_passages WHERE id=?", (ref["id"],)).fetchone()[0]
            == quote
        )
        assert json.loads(db.execute("SELECT result FROM study_turns").fetchone()[0]) == basis


def test_search_keeps_a_nearby_matching_definition_with_its_own_location(db, tmp_path):
    from study_route.materials.library import ingest, search

    samples = Path(__file__).resolve().parents[1] / "examples" / "materials"
    selected = [
        ingest(db, tmp_path, "p", p.name, p.read_bytes())["id"] for p in samples.glob("*.pdf")
    ]
    question = "汽车转弯时表针没动，我认为速度没变。我还不明白，请给我一个教材里的提示。用自己的话解释转弯时速度是否变化"
    hits = search(db, "p", selected, question)
    assert len(hits) <= 5
    example = next(p for p in hits if "速度的方向改变，所以速度发生变化" in p["text"])
    definition = next(p for p in hits if p["text"] == "速度既有大小，也有方向。")
    assert (
        example["material_id"] == definition["material_id"]
        and example["page"] == definition["page"] == 2
    )
    assert definition["box"][3] < example["box"][1]


def test_text_edition_keeps_its_source_and_location_after_replacement(db, tmp_path):
    import hashlib

    from study_route.materials import library

    raw = "原先的定义包含紫晶。".encode()
    first = library.ingest(db, tmp_path, "p", "笔记.TXT", raw)
    assert first["format"] == "txt" and first["version"] == hashlib.sha256(raw).hexdigest()
    material = first["id"]
    hit = library.search(db, "p", [material], "紫晶")[0]
    assert hit["locator"] and hit["text"] == raw.decode()
    first_ref = (first["id"], first["version"])
    path = library.resolve_original(db, tmp_path, "p", *first_ref)
    assert path.name == "original.txt" and path.read_bytes() == raw

    with pytest.raises(ValueError):
        library.ingest(db, tmp_path, "p", "笔记.TXT", b"\xff\xfe\xff")
    assert library.list_materials(db, "p") == [first]
    second = library.ingest(db, tmp_path, "p", "笔记.TXT", "新版定义涉及磁场。".encode())
    assert second["id"] == material and second["version"] != first["version"]
    assert not library.search(db, "p", [material], "紫晶")
    assert not library.read_passages(db, "p", [material], [hit])
    assert library.read_passages(db, "p", [material], [hit], current_editions=False) == [hit]
    assert not library.read_passages(db, "q", [material], [hit], current_editions=False)
    rows = library.unit_contents(db, "p", *first_ref, hit["page"])
    assert [(row["id"], row["text"], row["kind"], row["locator"]) for row in rows] == [
        (hit["id"], hit["text"], hit["kind"], hit["locator"])
    ]
    assert path.read_bytes() == raw
    with pytest.raises(FileNotFoundError):
        library.unit_contents(db, "q", *first_ref, hit["page"])
    with pytest.raises(FileNotFoundError):
        library.unit_contents(db, "p", *first_ref, 99)
    with pytest.raises(FileNotFoundError):
        library.resolve_original(db, tmp_path, "q", *first_ref)
    with pytest.raises(FileNotFoundError):
        library.resolve_pdf(db, tmp_path, "p", *first_ref)
    path.write_bytes(b"changed")
    with pytest.raises(FileNotFoundError):
        library.resolve_original(db, tmp_path, "p", *first_ref)
    assert library.ingest(db, tmp_path, "p", "笔记.TXT", raw) == first
    assert library.search(db, "p", [material], "紫晶") == [hit]
    assert path.read_bytes() == raw


def test_parser_upgrade_is_scoped_to_format_and_old_structured_reference_survives(
    db, tmp_path, monkeypatch
):
    from study_route.materials import library

    raw = "紫晶的物理性质。".encode()
    note = library.ingest(db, tmp_path, "p", "笔记.txt", raw)
    handout = library.ingest(db, tmp_path, "p", "讲义.pdf", pdf_bytes("紫晶的物理性质。"))
    selected = [note["id"], handout["id"]]
    before = {p["name"]: p for p in library.search(db, "p", selected, "紫晶")}
    signature = library.parser_version
    monkeypatch.setattr(
        library, "parser_version", lambda fmt: "text-upgrade" if fmt == "txt" else signature(fmt)
    )
    assert library.search(db, "p", selected, "紫晶") == [before["讲义.pdf"]]
    library.ingest(db, tmp_path, "p", "笔记.txt", raw)
    after = {p["name"]: p for p in library.search(db, "p", selected, "紫晶")}
    assert after["讲义.pdf"] == before["讲义.pdf"]
    old, new = before["笔记.txt"], after["笔记.txt"]
    assert old["id"] != new["id"] and old["version"] == new["version"]
    assert [
        p["id"]
        for p in library.unit_contents(
            db, "p", note["id"], note["version"], old["page"], parser=old["parser_version"]
        )
    ] == [old["id"]]


def test_identical_reimport_restores_original_without_reparsing(db, tmp_path, monkeypatch):
    from study_route.materials import library

    raw = "同一份讲义。".encode()
    doc = library.ingest(db, tmp_path, "p", "甲.txt", raw)
    ref = (doc["id"], doc["version"])
    original = library.resolve_original(db, tmp_path, "p", *ref)
    original.unlink()

    def fail_reparse(*args):
        pytest.fail("原文摘要与解析器版本均未改变")

    monkeypatch.setattr(library, "prepare_material", fail_reparse)
    assert library.ingest(db, tmp_path, "p", "甲.txt", raw) == doc
    assert original.read_bytes() == raw


def test_historical_edition_keeps_its_unit_count_and_quality_report(db, tmp_path, monkeypatch):
    from study_route.materials import library

    raw = "开头。\n\n结尾。".encode()
    note = library.ingest(db, tmp_path, "p", "档案.md", raw)
    ref = ("p", note["id"], note["version"])
    original_parser = library.parser_version("md")
    assert note["pages"] == 2
    report = [{"page": 1, "kind": "formula", "box": None}]
    monkeypatch.setattr(library, "parser_version", lambda fmt: "rearranged-md")
    monkeypatch.setattr(library, "prepare_material", lambda content, name: (1, [], report))
    latest = library.ingest(db, tmp_path, "p", "档案.md", raw)
    assert library.edition_info(db, *ref) == latest
    assert library.edition_info(db, *ref, parser=original_parser) == note
    assert library.page_issues(db, *ref) == report
    assert library.page_issues(db, *ref, parser=original_parser) == []
    assert library.unit_contents(db, *ref, 1) == []
    assert library.unit_contents(db, *ref, 2, parser=original_parser)[0]["text"] == "结尾。"
    with pytest.raises(FileNotFoundError):
        library.page_issues(db, *ref, parser="unknown")
    with pytest.raises(FileNotFoundError):
        library.edition_info(db, "q", note["id"], note["version"])


def test_preview_only_table_has_structure_but_cannot_be_used_as_teaching_evidence(
    db, tmp_path, monkeypatch
):
    from study_route.materials import library
    from study_route.materials.ingest import IndexedPassage

    location = {"kind": "cells", "unit": 1}
    grid = IndexedPassage(
        1, "全年读数", "全年 读数", None, "table", location, evidence_use="preview_only"
    )
    monkeypatch.setattr(library, "prepare_material", lambda raw, name: (1, [grid], []))
    item = library.ingest(db, tmp_path, "p", "数据.csv", b"year,count\n2025,24")
    ref = (item["id"], item["version"])
    (preview,) = library.unit_contents(db, "p", *ref, 1)
    assert preview["text"] == "全年读数"
    forged = [{"id": preview["id"], "material_id": ref[0], "version": ref[1]}]
    for current in (True, False):
        assert library.read_passages(db, "p", [ref[0]], forged, current_editions=current) == []
    assert library.search_candidates(db, "p", [ref[0]], "读数") == []


def test_reading_materials_while_iterating_same_database_connection(db, tmp_path):
    from study_route.materials import library

    for name in ("甲.txt", "乙.txt"):
        library.ingest(db, tmp_path, "p", name, "速度沿切线方向。".encode())
    # A caller may stream materials and inspect their citations on the same connection.
    for row in db.execute("SELECT id, version FROM materials"):
        passages = library.search(db, "p", [row["id"]], "速度")
        assert len(passages) == 1
        assert library.page_issues(db, "p", row["id"], row["version"]) == []
