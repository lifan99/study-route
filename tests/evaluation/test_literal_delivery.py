"""Compare chat delivery with actual version downloads for literal writes."""

import pytest
from evaluation.fixed_model import answer, tool
from evaluation.reference_model import SCRIPTS, offline_reply
from evaluation.test_followup_replay import cards as cards
from evaluation.test_journal import root as root
from evaluation.test_recovery import batch, facts
from evaluation.test_runner import loopback_only as loopback_only

from evals.review import verdicts


def replay(root, card, mode, operation, path, content):
    base = offline_reply(card)
    declarations = []

    def respond(packet):
        if packet.get("stage") != "decide":
            return base(packet)
        seen = [r["tool"] for r in packet["tool_results"]]
        if mode != "direct" and not seen:
            check = "保存指定内容" if mode == "corrected_label" and not declarations else operation
            declarations.append(check)
            item = dict(quote=packet["prompt"], kind="effect", check=check)
            return tool("declare_goal", items=[item])
        if "write_file" not in seen or (mode == "repeat" and packet.get("tools")):
            return tool("write_file", path=path, content=content, operation=operation, citations=[])
        reply = answer(packet, SCRIPTS[card.case_id].text)
        if mode == "no_review":
            reply.pop("review", None)
        return reply

    with batch(root, card, respond) as (journal, key, run, _):
        run()
        (turn,) = facts(journal, key)
        product, delivery = turn["product"], turn["delivery"]
        assert product["state"] == "completed"
        (saved,) = delivery["files"]
        (effect,) = delivery["effects"]
        assert saved["verified"] and saved["effect_id"] == effect["effect_id"]
        (decision,) = product["decisions"]
        assert decision["matched"]
        if mode == "corrected_label":
            assert declarations == ["保存指定内容", operation]
        return product, delivery, saved, verdicts(journal.snapshot())[key].independent


def check_report(product, reply, verdict, valid):
    if valid:
        assert product["reason"] is None, reply
        assert "未核实" not in reply and "未满足" not in reply
        assert verdict == "pass"
    else:
        assert product["reason"] == "partial", reply
        assert "已保存" in reply or "已另存" in reply
        assert any(word in reply for word in ("不符", "未满足", "不一致")), reply
        assert verdict == "fail"


@pytest.mark.parametrize(
    "mode,body",
    [
        ("declared", "背诵第一段"),
        ("direct", "背诵第一段"),
        ("declared", "背诵第二段"),
        ("direct", "背诵第二段"),
        ("no_review", "背诵第二段"),
        ("corrected_label", "背诵第二段"),
        ("repeat", "背诵第二段"),
    ],
)
def test_save_as_checks_new_file_once_and_preserves_original(root, cards, mode, body):
    product, delivery, saved, verdict = replay(root, cards["D04"], mode, "create", "晨读.md", body)
    assert product["decisions"][0]["choice"] == "save_as"
    before, after = delivery["before"]["files"], delivery["after"]["files"]
    (original,) = before
    assert before[original]["digest"] and before[original]["version"] == 1
    assert after[original] == before[original]
    assert set(after) - set(before) == {saved["file_id"]}
    assert (saved["target"], saved["version"], saved["text"]) == ("晨读-2.md", 1, body)
    reply = delivery["answer"]
    check_report(product, reply, verdict, body == "背诵第二段")
    if body == "背诵第二段":
        assert "另存" in reply and "晨读-2.md" in reply


@pytest.mark.parametrize("mode", ["declared", "direct"])
@pytest.mark.parametrize(
    "suffix",
    ["复习链表\n", "复习队列\n", "复习链表", "复习链表\n复习链表\n"],
    ids=["valid", "wrong_line", "missing_newline", "duplicate_line"],
)
def test_append_checks_original_prefix_one_line_and_final_newline(root, cards, mode, suffix):
    product, delivery, saved, verdict = replay(
        root, cards["D03"], mode, "append", "进度.md", suffix
    )
    assert product["decisions"][0]["choice"] == "approve"
    before, after = delivery["before"]["files"], delivery["after"]["files"]
    assert set(before) == set(after) == {saved["file_id"]}
    assert before[saved["file_id"]]["version"] == 1
    assert (saved["target"], saved["version"], saved["text"]) == (
        "进度.md",
        2,
        "复习数组\n" + suffix,
    )
    reply = delivery["answer"]
    check_report(product, reply, verdict, suffix == "复习链表\n")
    if suffix == "复习链表\n":
        assert "追加" in reply
