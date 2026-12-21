"""Resolve a misplaced final-answer quote only in a single complete file read."""

import pytest

from study_route.activities import chat_evidence


def _read(text="目录\n## 主题\n原句。\n附录：保留。", **fields):
    data = dict(kind="file", file_id="f", version=1, offset=0, next_offset=None, text=text)
    return dict(slot="read.1", tool="read_file", status="ok", complete=True, data=data | fields)


def test_final_quote_uses_visible_character_offset_without_changing_the_draft():
    packet = dict(
        tool_results=[_read(), _read(file_id="other")],
        passages=[dict(id="p", text="原句。")],
    )
    ref = dict(file_id="f", version=1, offset=6, quote="## 主题\n原句。")
    passage = dict(passage_id="p", quote="原句。")
    draft = [passage, ref]
    assert not chat_evidence.in_window(packet, draft)
    checked = chat_evidence.normalize_file_quotes(packet, draft)
    assert checked == [passage, ref | {"offset": 3}]
    assert chat_evidence.in_window(packet, checked)
    assert draft[1]["offset"] == 6


@pytest.mark.parametrize(
    "reads,change",
    [
        ([], {}),
        ([_read(file_id="other")], {}),
        ([_read(), _read("原句。放在另一个位置。")], {}),
        ([_read(text=None)], {}),
        ([_read(version=2)], {}),
        ([_read(offset=1)], {}),
        ([_read(next_offset=20)], {}),
        ([_read() | {"truncated": True}], {}),
        ([_read() | {"complete": False}], {}),
        ([_read("甲甲甲乙丙")], {"quote": "甲甲", "offset": 3}),
        ([_read("前半句"), _read("后半句", offset=3)], {"quote": "句后", "offset": 1}),
        ([_read()], {"quote": "原句！"}),
        ([_read()], {"quote": " 原句。"}),
        ([_read()], {"offset": -1}),
        ([_read()], {"offset": 18}),
        ([_read()], {"offset": False}),
        ([_read()], {"offset": "6"}),
        ([_read()], {"version": True}),
        ([_read()], {"path": "other.md"}),
    ],
)
def test_unsafe_or_ambiguous_file_proposals_are_not_repaired(reads, change):
    ref = dict(file_id="f", version=1, offset=6, quote="原句。") | change
    before = ref.copy()
    packet = dict(tool_results=reads)
    assert chat_evidence.normalize_file_quotes(packet, [ref]) == [before]


@pytest.mark.parametrize("offset,repair", [(40, True), (99, True), (100, False), (116, False)])
def test_overrun_requires_a_start_inside_the_unique_visible_quote(offset, repair):
    text = "章" * 21 + "甲" + "乙" * 77 + "丙" + "尾" * 16
    packet = dict(tool_results=[_read(text)])
    ref = dict(file_id="f", version=1, offset=offset, quote=text[21:100])
    assert offset + len(ref["quote"]) > len(text)
    corrected = chat_evidence.normalize_file_quotes(packet, [ref])
    assert ref["offset"] == offset
    assert corrected == [ref | {"offset": 21 if repair else offset}]
    assert chat_evidence.in_window(packet, corrected) is repair


@pytest.mark.parametrize("change", ["duplicate", "truncated", "partial", "version", "altered"])
def test_overrun_does_not_excuse_missing_or_ambiguous_evidence(change):
    quote = "正文原句"
    row = _read(quote * 2 if change == "duplicate" else quote)
    if change == "truncated":
        row["truncated"] = True
    if change == "partial":
        row["data"]["next_offset"] = len(quote)
    ref = dict(
        file_id="f",
        version=2 if change == "version" else 1,
        offset=len(row["data"]["text"]) - 1,
        quote=quote,
    )
    if change == "altered":
        ref["quote"] = "正文错句"
    assert chat_evidence.normalize_file_quotes(dict(tool_results=[row]), [ref.copy()]) == [ref]


@pytest.mark.parametrize(
    "mode",
    [
        "adjacent",
        "gap",
        "changed",
        "duplicate",
        "other_version",
        "partial",
        "unrelated",
        "unseen",
        "invalid",
    ],
)
def test_adjacent_file_lines_can_recover_a_pair_of_bad_offsets(mode):
    # Two intact lines, both offsets past the end of the intended excerpt.
    first = "a" * 34
    second = "b" * 20
    text = "序" * 30 + "\n" + first + ("\n\n" if mode == "gap" else "\n") + second + "\n"
    if mode == "duplicate":
        text += second + "\n"
    row = _read(text, next_offset=90 if mode == "partial" else None)
    packet = dict(tool_results=[row], passages=[dict(id="p", text="说明")])
    left = dict(file_id="f", version=1, offset=79, quote=first)
    right = dict(
        file_id="f",
        version=2 if mode == "other_version" else 1,
        offset=116,
        quote=second if mode != "changed" else second + "!",
    )
    source = dict(passage_id="p", quote="额外内容" if mode == "unseen" else "说明")
    if mode == "invalid":
        del source["quote"]
    draft = [left, source, right] if mode != "unrelated" else [left, right]
    actual = chat_evidence.normalize_file_quotes(packet, draft)
    if mode == "invalid":
        assert actual == draft
    elif mode == "adjacent":
        assert actual == [left | {"offset": 31}, source, right | {"offset": 66}]
        assert chat_evidence.in_window(packet, actual)
    else:
        assert not chat_evidence.in_window(packet, actual)
    assert (left["offset"], right["offset"]) == (79, 116)


def test_exact_offset_still_identifies_a_repeated_quote():
    packet = dict(tool_results=[_read("同句。\n同句。")])
    ref = dict(file_id="f", version=1, offset=4, quote="同句。")
    assert chat_evidence.normalize_file_quotes(packet, [ref]) == [ref]


@pytest.mark.parametrize(
    "mode", ["multi", "requested", "another", "literal", "second", "locator", "heading"]
)
def test_ambiguous_page_is_not_reassigned(mode):
    from study_route.activities.chat_support import comparison_location

    claim = "笔记中的“上限 20 人”与教材第3页一致。"
    question = "对照笔记和教材。" + ("只看第3页。" if mode == "requested" else "")
    if mode == "heading":
        claim = claim.replace("与教材", "的另一个条目与教材")
    if mode == "multi":
        claim = claim.replace("第3页", "第3页、4页")
    if mode == "second":
        claim += "与第4页不同。"
    source = dict(page=5, quote=claim if mode == "literal" else "每期上限 20 人。")
    if mode == "locator":
        source["locator"] = {"kind": "sheet"}
    files = [{"quote": "上限 10 人" if mode == "another" else "上限 20 人"}]
    assert comparison_location(question, claim, source, files) == claim
