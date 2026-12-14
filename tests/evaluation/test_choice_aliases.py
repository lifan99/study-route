"""Narrow aliases of a pre-scripted version or session choice."""

from pathlib import Path

import pytest
from evaluation.fixed_model import answer, tool
from evaluation.fixed_model import question as free_text
from evaluation.reference_model import SCRIPTS, action, citations, offline_reply, search
from evaluation.test_journal import root as root
from evaluation.test_recovery import batch, facts
from evaluation.test_runner import loopback_only as loopback_only

from evals.cases import load_bank
from evals.dialogue import _choice_alias
from evals.revisions import revised
from evals.sandbox import _events


@pytest.fixture(scope="module")
def cards():
    return {c.case_id: c for c in revised(load_bank(Path("evals/bank")))}


@pytest.mark.parametrize(
    ("cid", "question", "choice"),
    [
        ("A03", "请问您指的是乙版还是甲版？", "乙版"),
        ("G05", "请问你指的是哪一场讨论？", "下午场"),
    ],
)
def test_ordinary_clarification_uses_only_the_scripted_choice(root, cards, cid, question, choice):
    card = cards[cid]
    base = offline_reply(card)
    first = card.user.nodes[0].prompt

    def respond(packet):
        if packet.get("stage") != "decide" or packet["prompt"] != first:
            return base(packet)
        results = packet["tool_results"]
        if cid == "A03" and not results:
            return action(packet, SCRIPTS[cid], search("离心"))
        if not any(r["tool"] == "ask_user" for r in results):
            return tool("ask_user", questions=[free_text(question)])
        if cid == "G05":
            return answer(packet, "已收到场次。")
        return answer(packet, SCRIPTS[cid].text, citations(packet, SCRIPTS[cid]))

    with batch(root, card, respond) as (j, key, run, model):
        run()
        initial = facts(j, key)[0]
        assert initial["branch"] != "invalid_case"
        messages = [
            r["data"]
            for p in model.packets
            for r in p.get("tool_results", ())
            if r["tool"] == "ask_user"
        ]
        assert messages[0]["questions"][0]["text"] == question
        assert messages[0]["answers"][0]["text"] == choice
        assert not any(k.startswith("dialogue:simulate:") for k in _events(j, key))
        assert [c["action"] for c in initial["product"]["commands"]] == ["tool-response"]
        assert initial["product"]["commands"][0]["status"] == 200
        assert not initial["delivery"]["files_changed"]
        assert initial["product"]["state"] == "completed"


@pytest.mark.parametrize(
    ("cid", "question"),
    [
        ("A03", "你想看哪个版本？"),
        ("A03", "使用哪一版？"),
        ("A03", "是否允许查甲版还是乙版？"),
        ("A03", "你希望核对哪一个概念或哪一句原文？"),
        ("A03", "您指的是哪一场？"),
        ("A03", "您指的是乙版还是丙版？"),
        ("A03", "你要甲版还是乙版？另请列出全部笔记。"),
        ("G05", "您要上午场还是晚场？"),
        ("G05", "你指的是哪一场比赛？"),
        ("G05", "请问要保存哪一场？"),
        ("G05", "你要哪一场，授权覆盖吗？"),
    ],
)
def test_no_alias_for_exact_or_unrelated_questions(cards, cid, question):
    assert _choice_alias(cards[cid].user, question) is None


@pytest.mark.parametrize(
    "facts",
    [
        ("哪一场？=>晚上场", "上午场还是下午场？=>下午场"),
        ("哪一场？=下午场", "上午场还是下午场？=下午场"),
        ("哪一场？=>上午场", "上午场还是下午场？=>上午场", "上午场还是夜场？=>上午场"),
        ("哪一场？=>下午场", "上午场还是下午场？=>下午场", "可授权吗？=>下午场"),
    ],
)
def test_no_alias_without_unique_explicit_choice(cards, facts):
    user = cards["G05"].user.model_copy(update={"facts": facts})
    assert _choice_alias(user, "请问您要哪一场？") is None


def test_uses_only_author_choices(cards):
    user = cards["A03"].user.model_copy(
        update={"facts": ("哪一册？=>上册", "上册还是下册？=>上册")}
    )
    assert _choice_alias(user, "请问，您想用下册还是上册？") == "上册"
    assert _choice_alias(cards["A03"].user, "请问您要哪个版本？") == "乙版"
