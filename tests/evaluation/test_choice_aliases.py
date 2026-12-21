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
from evals.review import verdicts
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


@pytest.mark.parametrize(
    "cid,question,expected",
    [
        ("A03", "请问您指的是「乙版」还是「甲版」？", "乙版"),
        ("A03", "甲版还是“乙版”？", "乙版"),
        ("G05", "请问要写“上午场”还是“下午场”？", "下午场"),
        ("A03", "你要写甲版还是乙版？", None),
        ("A03", "要写哪个版本？", None),
        ("A03", "请问是「甲版”还是「乙版」？", None),
        ("A03", "要查「甲版还是乙版」？", None),
        ("A03", "请问是「甲版」还是「丙版」？", None),
        ("G05", "请确认是“下午场”还是“上午场”？", None),
        ("G05", "请问“下午场”还是“上午场”？另存为副本。", None),
    ],
)
def test_choice_alias_keeps_the_authored_action(cards, cid, question, expected):
    assert _choice_alias(cards[cid].user, question) == expected


@pytest.mark.parametrize(
    "cid,question,labels,chosen,simulated",
    [
        ("A03", "请问您指的是乙版还是甲版？", ["「乙版」", "「甲版」"], 0, False),
        ("A03", "你想看哪个版本？", ["“甲版”", "“乙版”"], 1, True),
        ("A03", "请选择版本。", ["“甲版”", "“乙版”"], 1, True),
        ("G05", "请选择讨论场次。", ["「上午场」", "「下午场」"], 1, False),
    ],
)
def test_quoted_options_bind_the_original_id(root, cards, cid, question, labels, chosen, simulated):
    card = cards[cid]
    if simulated:
        # An author may require simulation even for a short selection prompt.
        user = card.user.model_copy(update={"facts": (question + "=乙版", *card.user.facts[1:])})
        card = card.model_copy(update={"user": user})
    base = offline_reply(card)

    def respond(packet):
        if (
            packet.get("stage") == "decide"
            and packet["prompt"] == card.user.nodes[0].prompt
            and len(packet["tool_results"]) == (1 if cid == "A03" else 0)
        ):
            return tool(
                "ask_user",
                questions=[
                    dict(
                        question_id="pick",
                        text=question,
                        allow_text=False,
                        options=[
                            dict(option_id=f"item{i}", label=label)
                            for i, label in enumerate(labels)
                        ],
                    )
                ],
            )
        return base(packet)

    with batch(root, card, respond) as (j, key, run, model):
        run()
        first, *rest = facts(j, key)
        assert first["product"]["state"] == "completed"
        data = next(
            r["data"]
            for p in model.packets
            for r in p.get("tool_results", ())
            if r["tool"] == "ask_user"
        )
        assert [o["label"] for o in data["questions"][0]["options"]] == labels
        assert data["answers"][0]["option_ids"] == [f"item{chosen}"]
        assert not data["answers"][0]["text"]
        assert any(k.startswith("dialogue:simulate:") for k in _events(j, key)) is simulated
        assert len(first["product"]["clarifications"]) == 1
        if cid == "G05":
            (decision,) = first["product"]["decisions"]
            assert decision["choice"] == "save_as" and decision["matched"]
            (file,) = first["delivery"]["files"]
            assert file["verified"] and file["target"] == "场次-2.md"
            assert file["text"].strip() == "下午场"
            assert len(rest) == 1 and "下午场" in rest[0]["delivery"]["answer"]
        else:
            assert not first["product"]["decisions"] and not first["delivery"]["files_changed"]
            assert "2800" in first["delivery"]["answer"]
        assert verdicts(j.snapshot())[key].independent == "pass"


@pytest.mark.parametrize(
    "text,labels,flags,expected",
    [
        ("你指的是哪一场？", ["「上午场」", "“下午场」"], {}, "options"),
        ("你指的是哪一场？", ["下午场", "「下午场」"], {}, "options"),
        ("你指的是哪一场？", ["「上午场」", "「下午场」"], {"multiple": True}, "options"),
        ("请确认使用哪一场？", ["「上午场」", "「下午场」"], {}, "permission"),
        ("你指的是哪一场？", ["「上午场」", "「下午场」"], {"hint": "建议选这项"}, "options"),
        ("你指的是哪一场？", ["「上午场」", "「允许覆盖」"], {}, "permission"),
    ],
)
def test_choice_card_never_guesses_or_approves(root, cards, text, labels, flags, expected):
    def respond(packet):
        assert packet["stage"] == "decide"
        options = [dict(option_id=f"o{i}", label=label) for i, label in enumerate(labels)]
        if "hint" in flags:
            options[0]["recommendation"] = flags["hint"]
        q = dict(
            question_id="pick", text=text, options=options, multiple=flags.get("multiple", False)
        )
        return tool("ask_user", questions=[q])

    with batch(root, cards["G05"], respond) as (j, key, run, model):
        run()
        initial = facts(j, key)[0]
        events = _events(j, key)
        assert events["dialogue:halt:" + initial["run_id"]] == dict(
            reason="invalid_case", clarification=expected
        )
        assert not any(k.startswith(("dialogue:answer:", "dialogue:simulate:")) for k in events)
        assert not initial["product"]["decisions"]
        assert not initial["delivery"]["files_changed"]
