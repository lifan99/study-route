from io import BytesIO
from zipfile import ZipFile

import pytest


def book(chapters, spine=("z", "a"), *, package=None, heads=None, assets=None):
    result = BytesIO()
    with ZipFile(result, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OPS/book.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        manifest = "".join(
            f'<item id="{key}" href="text/{key}.xhtml" media-type="application/xhtml+xml"/>'
            for key in chapters
        )
        references = "".join(f'<itemref idref="{key}"/>' for key in spine)
        archive.writestr(
            "OPS/book.opf",
            package
            if package is not None
            else (
                '<package xmlns="http://www.idpf.org/2007/opf">'
                f"<manifest>{manifest}</manifest><spine>{references}</spine></package>"
            ),
        )
        for name, data in (assets or {}).items():
            archive.writestr(name, data)
        for key, body in chapters.items():
            archive.writestr(
                f"OPS/text/{key}.xhtml",
                '<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml">'
                f"<head><title>书名</title>{(heads or {}).get(key, '')}</head><body>{body}</body></html>",
            )
    return result.getvalue()


def test_spine_order_and_repeated_titles_still_identify_the_original_paragraph():
    from study_route.materials import epub

    document = epub.parse(
        book({"a": "<h1>速度</h1><p>乙段</p>", "z": "<h1>速度</h1><p>甲<span>段</span></p>"})
    )
    assert document.units == 2
    assert [b.text for b in document.blocks] == ["速度", "甲段", "速度", "乙段"]
    first, last = document.blocks[1].locator, document.blocks[3].locator
    assert (first["unit"], first["resource"], first["paragraph"]) == (1, "OPS/text/z.xhtml", 2)
    assert (last["unit"], last["resource"], last["paragraph"]) == (2, "OPS/text/a.xhtml", 2)
    assert first["label"] != last["label"]


def test_visual_math_alternative_text_hidden_and_script_content_stay_out_of_teaching_text():
    from study_route.materials import epub

    sample = book(
        {
            "z": '<p>先看定义</p><p>读图<img alt="未经核对的值" src="x.png"/></p>'
            '<p>等于<math xmlns="http://www.w3.org/1998/Math/MathML"><mi>V</mi></math></p>'
            '<script>脚本</script><p hidden="">隐藏内容</p><p>再看例子</p>'
        },
        spine=["z"],
    )
    document = epub.parse(sample)
    assert [b.text for b in document.blocks] == ["先看定义", "再看例子"]
    assert [(i.kind, i.locator["resource"], i.locator["paragraph"]) for i in document.issues] == [
        ("image", "OPS/text/z.xhtml", 2),
        ("formula", "OPS/text/z.xhtml", 3),
    ]


@pytest.mark.parametrize("package,spine", [("<package>", ("z",)), (None, ("missing",))])
def test_damaged_package_or_spine_keeps_real_resources_with_order_explicitly_unconfirmed(
    package, spine
):
    from study_route.materials import epub

    document = epub.parse(book({"z": "<p>定义</p>", "a": "<p>例子</p>"}, spine, package=package))
    assert {b.text for b in document.blocks} == {"定义", "例子"}
    assert {i.locator["resource"] for i in document.issues if "顺序待核" in i.locator["label"]} == {
        "OPS/text/z.xhtml",
        "OPS/text/a.xhtml",
    }
    assert all("顺序待核" in b.locator["label"] for b in document.blocks)


def test_restricted_xml_rejects_entity_declarations():
    from study_route.materials import epub

    with pytest.raises(ValueError):
        epub.parse(
            book(
                {"z": "<p>定义</p>"},
                package='<!DOCTYPE package [<!ENTITY title "书名">]><package/>',
            )
        )


def test_spine_excludes_non_linear_supplements_and_does_not_fetch_remote_items():
    from study_route.materials import epub

    package = (
        '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
        '<item id="a" href="text/a.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="z" href="text/z.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="remote" href="https://example.invalid/t.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="z"/><itemref idref="a" linear="no"/>'
        "</spine></package>"
    )
    document = epub.parse(book({"a": "<p>答案</p>", "z": "<p>定义</p>"}, package=package))
    assert [b.text for b in document.blocks] == ["定义"]
    assert not document.issues


def test_partial_spine_recovers_declared_chapters_without_importing_orphan_answers_or_navigation():
    from study_route.materials import epub

    package = (
        '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
        '<item id="a" href="text/a.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="z" href="text/z.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="n" properties="nav" href="text/n.xhtml" media-type="application/xhtml+xml"/>'
        '</manifest><spine><itemref idref="z"/><itemref idref="lost"/></spine></package>'
    )
    raw = book(
        {"a": "<p>例子</p>", "z": "<p>定义</p>", "n": "<h1>目录</h1>", "old": "<p>旧答案</p>"},
        package=package,
    )
    result = epub.parse(raw)
    assert {block.text for block in result.blocks} == {"定义", "例子"}
    assert {gap.locator["resource"] for gap in result.issues} == {
        "OPS/text/a.xhtml",
        "OPS/text/z.xhtml",
    }


def test_inline_styles_keep_teacher_answers_out_of_public_text_even_on_an_ancestor():
    from study_route.materials import epub

    raw = book(
        {
            "z": '<div style="DISPLAY: none !important"><p>答案甲</p></div>'
            '<p>定义<span style=" Visibility : Hidden ">答案乙</span>可见</p>'
        },
        spine=["z"],
    )
    assert [b.text for b in epub.parse(raw).blocks] == ["定义可见"]


def test_ebook_local_and_embedded_styles_hide_matching_subtrees_only():
    from study_route.materials import epub

    chapter = (
        '<div class="answer"><p id="example">答案甲</p></div>'
        '<p id="solution">答案乙</p><div class="lesson"><p class="notes">答案丙</p></div>'
        '<p class="notes">正文照常可见</p>'
    )
    raw = book(
        {"z": chapter},
        spine=["z"],
        heads={
            "z": "<style>#solution { visibility: hidden; }</style>"
            '<link rel="stylesheet" href="../styles/lesson.css"/>'
        },
        assets={
            "OPS/styles/lesson.css": ".answer, div.lesson > p.notes { /* 教师版 */ DISPLAY: none !important }"
        },
    )
    document = epub.parse(raw)
    assert [b.text for b in document.blocks] == ["正文照常可见"]
    assert not document.issues


@pytest.mark.parametrize(
    "style",
    [
        '<link rel="stylesheet" href="https://example.invalid/styles.css"/>',
        '<link rel="stylesheet" href="../missing.css"/>',
        "<style>@media print { .answer {display: none} }</style>",
        "<style>.answer { visibility: var(--teacher-mode) }</style>",
    ],
)
def test_unverified_styles_quarantine_only_the_dependent_chapter(style):
    from study_route.materials import epub

    raw = book(
        {"z": '<p class="answer">教师答案</p>', "a": "<p>独立章节的定义</p>"}, heads={"z": style}
    )
    document = epub.parse(raw)
    assert [b.text for b in document.blocks] == ["独立章节的定义"]
    (gap,) = document.issues
    assert gap.kind == "unsupported_layout"
    assert gap.locator["resource"] == "OPS/text/z.xhtml" and "样式" in gap.locator["label"]


def test_invalid_display_override_cannot_make_a_hidden_answer_eligible():
    from study_route.materials import epub

    raw = book(
        {"z": '<p class="answer" style="display: misspelled">教师答案</p>'},
        spine=["z"],
        heads={"z": "<style>.answer {display:none}</style>"},
    )
    assert not epub.parse(raw).blocks


def test_normal_positive_paragraph_indent_keeps_visible_text_and_visibility_can_be_restored():
    from study_route.materials import epub

    raw = book(
        {
            "z": '<p style="text-indent: 2em">可见定义</p><p style="visibility:hidden">答案'
            '<span style="visibility:visible">学生例子</span>答案</p>'
        },
        spine=["z"],
    )
    assert [b.text for b in epub.parse(raw).blocks] == ["可见定义", "学生例子"]
