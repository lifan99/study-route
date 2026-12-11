"""Real Office packages retain original structural anchors and isolate unreadable elements."""

from io import BytesIO

from docx import Document
from docx.oxml import parse_xml
from PIL import Image
from pptx import Presentation
from pptx.oxml import parse_xml as ppt_xml
from pptx.util import Inches

from study_route.materials.docx import parse as parse_word
from study_route.materials.pptx import parse as parse_slides


def package(document):
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def picture():
    image = BytesIO()
    Image.new("RGB", (3, 3), "gold").save(image, "PNG")
    image.seek(0)
    return image


def textbox(slide, text):
    box = slide.shapes.add_textbox(0, 0, Inches(3), Inches(1))
    box.text = text
    return box


def test_word_anchors_follow_interleaved_body_tables_and_repeated_headings():
    word = Document()
    word.add_heading("速度", level=1)
    word.add_heading("方向", level=2)
    word.add_paragraph("先读定义")
    table = word.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "运动方向"
    table.cell(0, 1).text = "描述"
    table.cell(1, 0).text = "正东"
    table.cell(1, 1).text = "向右"
    word.add_heading("速度", level=1)
    word.add_paragraph("再读例子")

    result = parse_word(package(word))
    assert result.units == 6
    assert [block.text for block in result.blocks] == [
        "速度",
        "方向",
        "先读定义",
        "运动方向\t描述\n正东\t向右",
        "速度",
        "再读例子",
    ]
    assert [block.locator["unit"] for block in result.blocks] == [1, 2, 3, 4, 5, 6]
    assert result.blocks[2].locator["heading_path"] == ["速度", "方向"]
    assert result.blocks[-1].locator["heading_path"] == ["速度"]
    assert result.blocks[0].locator["label"] != result.blocks[4].locator["label"]
    anchor = result.blocks[3].locator
    assert (anchor["table"], anchor["row_end"], anchor["column_end"]) == (1, 2, 2)
    assert all(b.locator["kind"] and b.locator["label"] for b in result.blocks)


def test_word_marks_image_math_and_merged_table_without_inventing_contiguous_quotes():
    word = Document()

    paragraph = word.add_paragraph("甲")
    paragraph._p.append(
        parse_xml(
            '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
            "<m:r><m:t>不可引用</m:t></m:r></m:oMath>"
        )
    )
    paragraph.add_run("乙")
    paragraph.add_run().add_picture(picture())
    paragraph.add_run("丙")
    table = word.add_table(rows=2, cols=2)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "跨列"
    word.add_paragraph("完整的相邻定义")

    result = parse_word(package(word))
    assert [b.text for b in result.blocks] == ["甲", "乙", "丙", "完整的相邻定义"]
    assert len({str(b.locator) for b in result.blocks[:3]}) == 3
    assert {(g.kind, g.locator["unit"]) for g in result.issues} == {
        ("formula", 1),
        ("image", 1),
        ("table", 2),
    }


def test_presentation_order_uses_deck_order_keeps_source_numbers_and_excludes_notes():
    ppt = Presentation()
    first, hidden, second = [ppt.slides.add_slide(ppt.slide_layouts[6]) for _ in range(3)]
    textbox(first, "相同的引文")
    hidden._element.set("show", "0")
    textbox(hidden, "隐藏答案")
    textbox(second, "相同的引文")
    second.notes_slide.notes_text_frame.text = "教师备注答案"
    ids = ppt.slides._sldIdLst
    ids.insert(0, ids[-1])  # physical slide3.xml now appears first
    ids.insert(1, ids[-1])  # hidden slide2.xml remains in the middle

    result = parse_slides(package(ppt))
    assert result.units == 3
    assert [b.text for b in result.blocks] == ["相同的引文", "相同的引文"]
    assert [b.locator["unit"] for b in result.blocks] == [1, 3]
    assert [b.locator["slide_id"] for b in result.blocks] == [second.slide_id, first.slide_id]
    assert all(b.locator["shape_id"] == 2 for b in result.blocks)
    assert all(g.locator["unit"] != 2 for g in result.issues)


def test_presentation_image_only_slide_and_native_math_keep_distinct_locations():
    ppt = Presentation()

    image_slide = ppt.slides.add_slide(ppt.slide_layouts[6])
    photo = image_slide.shapes.add_picture(picture(), 0, 0, width=Inches(1))
    lesson = ppt.slides.add_slide(ppt.slide_layouts[5])
    lesson.shapes.title.text = "转弯"
    words = textbox(lesson, "附近的完整定义")
    math_line = words.text_frame.add_paragraph()
    math_line.add_run().text = "速度"
    math_line._p.append(
        ppt_xml(
            '<a14:m xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main" '
            'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
            "<m:oMath><m:r><m:t>不可引用</m:t></m:r></m:oMath></a14:m>"
        )
    )
    math_line.add_run().text = "变化"

    result = parse_slides(package(ppt))
    assert [b.text for b in result.blocks] == ["转弯", "附近的完整定义", "速度", "变化"]
    assert len({str(b.locator) for b in result.blocks}) == 4
    assert all(b.locator["title"] == "转弯" for b in result.blocks)
    assert {(g.kind, g.locator.get("shape_id")) for g in result.issues} >= {
        ("image", photo.shape_id),
        ("formula", words.shape_id),
    }
    assert next(g for g in result.issues if g.kind == "image").locator["unit"] == 1


def test_word_does_not_quote_script_positions_or_silently_drop_embedded_body_blocks():
    word = Document()
    word.add_paragraph("x").add_run("2").font.superscript = True
    wrapper = parse_xml(
        '<w:sdt xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:sdtContent><w:p><w:r><w:t>包裹文本</w:t></w:r></w:p></w:sdtContent></w:sdt>"
    )
    word._element.body.insert(1, wrapper)
    word.add_paragraph("可引用的后文")
    result = parse_word(package(word))
    assert [(b.text, b.locator["unit"]) for b in result.blocks] == [("x", 1), ("可引用的后文", 3)]
    assert {(g.kind, g.locator["unit"]) for g in result.issues} == {
        ("formula", 1),
        ("unsupported_layout", 2),
    }


def test_presentation_ambiguous_layout_only_exposes_individual_shapes():
    ppt = Presentation()
    slide = ppt.slides.add_slide(ppt.slide_layouts[6])
    left = textbox(slide, "并排定义甲")
    right = textbox(slide, "并排定义乙")
    right.left = Inches(4)
    table = slide.shapes.add_table(1, 2, 0, Inches(2), Inches(6), Inches(1))
    table.table.cell(0, 0).text = "关系不明的值"

    result = parse_slides(package(ppt))
    assert [b.locator["shape_id"] for b in result.blocks] == [left.shape_id, right.shape_id]
    assert [b.text for b in result.blocks] == ["并排定义甲", "并排定义乙"]
    assert {(g.kind, g.locator["unit"]) for g in result.issues} >= {
        ("reading_order", 1),
        ("table", 1),
    }


def test_presentation_marks_unsupported_math_container_and_omits_hidden_shape_text():
    ppt = Presentation()
    slide = ppt.slides.add_slide(ppt.slide_layouts[6])
    hidden = textbox(slide, "隐藏形状中的答案")
    hidden._element.xpath("./*/p:cNvPr")[0].set("hidden", "1")
    textbox(slide, "可引用")
    slide.shapes._spTree.append(
        ppt_xml(
            '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
            'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
            '<mc:Choice Requires="m"><m:oMath><m:r><m:t>公式</m:t></m:r></m:oMath></mc:Choice>'
            "<mc:Fallback/></mc:AlternateContent>"
        )
    )
    result = parse_slides(package(ppt))
    assert [b.text for b in result.blocks] == ["可引用"]
    assert any(g.kind == "formula" and g.locator["unit"] == 1 for g in result.issues)


def test_custom_word_outline_and_explicit_columns_have_checkable_positions():
    from docx.enum.style import WD_STYLE_TYPE
    from docx.oxml.ns import qn

    word = Document()
    style = word.styles.add_style("章标题", WD_STYLE_TYPE.PARAGRAPH)
    style.base_style = word.styles["Heading 1"]
    word.add_paragraph("新章节", style="章标题")
    word.add_paragraph("分栏正文")
    word.sections[0]._sectPr.xpath("./w:cols")[0].set(qn("w:num"), "2")
    result = parse_word(package(word))
    assert result.blocks[1].locator["heading_path"] == ["新章节"]
    assert any(g.kind == "reading_order" and g.locator["unit"] == 2 for g in result.issues)


def test_word_table_keeps_both_24s_with_original_headers_and_units():
    word = Document()
    labelled = word.add_table(rows=3, cols=3)
    for row, values in zip(
        labelled.rows,
        [
            ("实验", "早晨温度（℃）", "午后温度（℃）"),
            ("实验甲", "24", "26"),
            ("实验乙", "22", "24"),
        ],
        strict=True,
    ):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    unlabelled = word.add_table(rows=2, cols=2)
    for row, values in zip(unlabelled.rows, [("实验甲", "24"), ("实验乙", "24")], strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    word.add_paragraph("温度仍可读")

    result = parse_word(package(word))
    assert [b.text for b in result.blocks] == [
        "实验\t早晨温度（℃）\t午后温度（℃）\n实验甲\t24\t26\n实验乙\t22\t24",
        "温度仍可读",
    ]
    assert result.blocks[0].kind == "table"
    assert {(g.kind, g.locator["table"]) for g in result.issues} == {("table", 2)}


def test_inherited_word_style_never_reveals_hidden_answers_or_flattens_exponents():
    from docx.enum.style import WD_STYLE_TYPE

    word = Document()
    hidden = word.styles.add_style("教师专用", WD_STYLE_TYPE.CHARACTER)
    hidden.font.hidden = True
    derived = word.styles.add_style("继承教师专用", WD_STYLE_TYPE.CHARACTER)
    derived.base_style = hidden
    word.add_paragraph("可读正文").add_run("教师答案", style=derived)
    superscript = word.styles.add_style("指数", WD_STYLE_TYPE.CHARACTER)
    superscript.font.superscript = True
    word.add_paragraph("x").add_run("2", style=superscript)
    private_p = word.styles.add_style("参考解", WD_STYLE_TYPE.PARAGRAPH)
    private_p.font.hidden = True
    word.add_paragraph("另一份隐藏答案", style=private_p)

    result = parse_word(package(word))
    assert [b.text for b in result.blocks] == ["可读正文", "x"]
    assert {(g.kind, g.locator["unit"]) for g in result.issues} == {
        ("unsupported_layout", 1),
        ("formula", 2),
        ("unsupported_layout", 3),
    }


def test_word_document_run_defaults_are_respected():
    from docx.oxml import OxmlElement

    word = Document()
    defaults = word.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr")[0]
    defaults.append(OxmlElement("w:vanish"))
    word.add_paragraph("不应进入引用的默认隐藏文字")
    result = parse_word(package(word))
    assert result.blocks == []
    assert [g.kind for g in result.issues] == ["unsupported_layout"]


def test_ppt_paragraph_and_shape_defaults_cannot_turn_raised_numbers_into_plain_text():
    ppt = Presentation()
    slide = ppt.slides.add_slide(ppt.slide_layouts[6])
    shape = textbox(slide, "普通说明")
    paragraph = shape.text_frame.add_paragraph()
    paragraph.add_run().text = "不能作平面文本引用"
    paragraph._p.get_or_add_pPr().get_or_add_defRPr().set("baseline", "30000")
    shape2 = textbox(slide, "另一个不可作正文的上标")
    shape2.text_frame._txBody.xpath("./a:lstStyle")[0].append(
        ppt_xml(
            '<a:lvl1pPr xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:defRPr baseline="30000"/></a:lvl1pPr>'
        )
    )
    result = parse_slides(package(ppt))
    assert [b.text for b in result.blocks] == ["普通说明"]
    assert {g.locator.get("shape_id") for g in result.issues if g.kind == "formula"} == {
        shape.shape_id,
        shape2.shape_id,
    }


def test_ppt_default_master_text_style_cannot_leak_invisible_title_or_its_locator():
    ppt = Presentation()
    slide = ppt.slides.add_slide(ppt.slide_layouts[5])
    slide.shapes.title.text = "母版隐藏的教师信息"
    textbox(slide, "可读的正文")
    props = slide.slide_layout.slide_master.element.xpath(
        "./p:txStyles/p:titleStyle/a:lvl1pPr/a:defRPr"
    )[0]
    for child in list(props):
        if child.tag.endswith("Fill"):
            props.remove(child)
    props.append(
        ppt_xml('<a:noFill xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"/>')
    )
    result = parse_slides(package(ppt))
    assert [b.text for b in result.blocks] == ["可读的正文"]
    assert all("教师信息" not in str(item.locator) for item in [*result.blocks, *result.issues])
