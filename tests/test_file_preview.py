"""Approval previews must show the change, even near the end of a long note."""

import pytest
from test_workspace_writes import (
    NAME,
    base,
    choice,
    get_effect,
    item,
    observed,
    plans,
    routine,
    seed,
    setup,
    spec,
    submit,
    write,
)

from study_route.workspace_files.writes import _preview_diff


def test_long_note_shows_the_edit_between_unchanged_sections():
    start = "观察记录🌏\r\n" * 2100
    end = "\n下次复习" * 2400
    diff = _preview_diff(start + "过期数据。" + end, start + "新数据。" + end)
    assert "过期数据。" in diff and "新数据。" in diff
    assert str(len(start) + 1) in diff
    assert len(diff) < 1000


@pytest.mark.parametrize("part", ["开头", "结尾"])
def test_long_addition_shows_both_extremes_and_marks_omitted_text(part):
    original = "笔记\n" * 9000
    addition = "第一条" + "摘录。" * 7000 + "最后一条"
    after = addition + original if part == "开头" else original + addition
    for before, candidate in ((original, after), (after, original)):
        diff = _preview_diff(before, candidate)
        assert "第一条" in diff and "最后一条" in diff
        assert "省略" in diff and "其他改动" in diff and "完整正文" in diff
        assert len(diff) < 8400


def test_unchanged_and_short_files():
    # Large unchanged drafts already have a nonempty preview in pending decisions.
    assert "相同" in _preview_diff("旧" * 16000, "旧" * 16000)
    assert "-原文\n+改文" in _preview_diff("第一行\n原文", "第一行\n改文")


def test_large_append_previews_the_result_that_will_be_published(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    old = "读书记录\r\n" * 2500
    addition = "下周复习第七章。"
    fid = seed(tmp_path, pid, NAME, old)
    with routine(tmp_path, pid, plans(write("append", content=addition))) as client:
        run = submit(client, base(pid), spec("extend", "帮我补充一下读书记录，先预览。"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert addition in card["preview"]["diff"]
        assert client.get(item(pid, fid)).text == old
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        receipt = get_effect(client, run)
        assert receipt["file_id"] == fid and receipt["version"] == 2
        assert client.get(item(pid, fid, 2)).text == card["preview"]["content"] == old + addition
