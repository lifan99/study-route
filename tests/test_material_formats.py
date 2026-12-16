from io import BytesIO
from zipfile import ZipFile

import pytest


def test_text_formats_keep_original_line_positions_and_non_utf8_is_explained():
    from study_route.materials.formats import material_format, supported_extensions
    from study_route.materials.ingest import prepare_material

    assert {".pdf", ".docx", ".md", ".pptx", ".xlsx", ".epub", ".jpg", ".tsv"} <= set(
        supported_extensions()
    )
    assert material_format("学习.MaRkDoWn") == "md"
    assert material_format("相片.JpG") == "jpeg"
    raw = "\ufeff# 实验一\r\n\r\n单位是千克。\r\n请保留这个条件。".encode()
    units, passages, issues = prepare_material(raw, "说明.md")
    p = next(p for p in passages if "单位" in p.text)
    assert p.locator["start_line"] == 3 and p.locator["end_line"] == 4
    assert p.locator["heading"] == ["实验一"] and p.page == p.locator["unit"] <= units
    assert p.text == "单位是千克。\n请保留这个条件。" and not issues
    with pytest.raises(ValueError, match="UTF-8"):
        prepare_material("中文".encode("gbk"), "旧.txt")


def test_markdown_code_preserves_whitespace_and_does_not_change_heading():
    from study_route.materials.ingest import prepare_material

    _, passages, _ = prepare_material(
        b"# Notes\n\n```python\n# no heading\n    x = 2\n```\n\nNext.", "n.md"
    )
    assert any("    x = 2" in p.text for p in passages)
    assert passages[-1].locator["heading"] == ["Notes"]


def test_renamed_or_incomplete_binary_files_have_explanatory_errors():
    from study_route.materials.ingest import prepare_material

    with pytest.raises(ValueError):
        prepare_material(b"%PDF-1.4\n", "lecture.docx")
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("notes.txt", "Only a text document")
    with pytest.raises(ValueError):
        prepare_material(buffer.getvalue(), "lecture.docx")
    with pytest.raises(ValueError):
        prepare_material(b"section\x00two", "notes.txt")
    with pytest.raises(ValueError):
        prepare_material(b"notes", "notes.exe")


def test_large_plain_text_line_has_small_original_spans_without_losing_content():
    from study_route.materials.ingest import prepare_material

    original = "线" * 680 + "速率"
    _, passages, _ = prepare_material(original.encode(), "long.txt")
    assert "".join(p.text for p in passages) == original
    assert all(p.locator["start_line"] == p.locator["end_line"] == 1 for p in passages)
    assert all(len(p.text) <= 640 for p in passages)


def test_incomplete_ooxml_with_matching_type_returns_a_material_error():
    from study_route.materials.ingest import prepare_material

    package = BytesIO()
    with ZipFile(package, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        archive.writestr("word/document.xml", "<not-a-document/>")
    with pytest.raises(ValueError, match="文档|结构|Office"):
        prepare_material(package.getvalue(), "草稿.docx")


def test_office_library_structural_errors_are_reported_as_an_invalid_document(monkeypatch):
    from docx import Document
    from docx.oxml.exceptions import InvalidXmlError

    from study_route.materials import docx, ingest

    data = BytesIO()
    Document().save(data)

    def invalid_required_element(raw):
        raise InvalidXmlError("missing required XML element")

    monkeypatch.setattr(docx, "WordDocument", invalid_required_element)
    with pytest.raises(ValueError, match="文档结构"):
        ingest.prepare_material(data.getvalue(), "讲义.docx")


def test_markdown_unread_visuals_and_hidden_markup_are_not_teaching_text():
    from study_route.materials.ingest import prepare_material

    note = """# 图像

可查询的文字定义。

![图上所谓 42](plot.png)

<!-- 教师私注 777 -->

```markdown
![语法范例](demo.png)
```
"""
    _, passages, issues = prepare_material(note.encode(), "笔记.md")
    text = "\n".join(p.text for p in passages)
    assert "可查询的文字定义" in text and "语法范例" in text
    assert "所谓 42" not in text and "教师私注" not in text
    assert any(i["kind"] == "image" and i["locator"]["start_line"] == 5 for i in issues)
