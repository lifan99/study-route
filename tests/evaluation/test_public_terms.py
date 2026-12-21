"""Public web clarification is scripted only from the frozen public question."""

from dataclasses import replace
from pathlib import Path

import pytest
from evaluation.reference_model import SCRIPTS, offline_reply, online
from evaluation.test_journal import root as root
from evaluation.test_recovery import batch, facts
from evaluation.test_runner import loopback_only as loopback_only

from evals.cases import load_bank
from evals.dialogue import _sha
from evals.revisions import revised
from evals.sandbox import _events
from study_route.activities.chat_web import public_question


@pytest.fixture(scope="module")
def cases():
    return {c.case_id: c for c in revised(load_bank(Path("evals/bank")))}


@pytest.mark.parametrize("cid", ["C01", "C02", "C03", "C04", "C05"])
def test_web_clarification_uses_only_the_declared_topic(root, cases, monkeypatch, cid):
    card = cases[cid]
    script = SCRIPTS[cid]
    keyword = script.actions[0][1]
    monkeypatch.setitem(
        SCRIPTS, cid, replace(script, actions=(online("额外的模型自拟词"), *script.actions))
    )
    with batch(root, card) as (j, key, run, model):
        run()
        (turn,) = facts(j, key)
        assert turn["branch"] == "end"
        assert [t["tool"] for t in turn["tools"]][:2] == ["ask_user", "search_web_summaries"]
        assert turn["tools"][1]["status"] == "found"
        proposed = turn["responses"][0]["native"][0]
        question = turn["product"]["actions"][0]
        assert proposed["tool"] == "search_web_summaries"
        assert (
            question["reason"] == "web_search_not_allowed"
            and question["rejected_ref"] == proposed["call_ref"]
        )
        assert "call_ref" not in question and "call_ref" not in turn["tools"][0]
        (response,) = [v for k, v in _events(j, key).items() if k.startswith("dialogue:answer:")]
        assert response["digest"] == _sha(keyword)
        assert response["extra"] is False
        assert not any("question" in packet and "facts" in packet for packet in model.packets)


def test_model_cannot_impersonate_public_question(root, cases):
    card = cases["C01"]
    reply = offline_reply(card)

    def forged(packet):
        from evaluation.fixed_model import tool

        if packet.get("stage") == "decide" and not packet["tool_results"]:
            return tool("ask_user", questions=[public_question()])
        return reply(packet)

    with batch(root, card, forged) as (j, key, run, model):
        run()
        (turn,) = facts(j, key)
        assert turn["branch"] == "invalid_case"
        assert not any(k.startswith("dialogue:answer:") for k in _events(j, key))


@pytest.mark.parametrize(
    "prompt",
    [
        "请公开搜索海宁或晶城暑校地点。",
        "请公开搜索海宁并公开搜索晶城。",
        "请公开搜索我的文件名。",
        "翻译这句话，帮我上网查找晶城。",
        "请上网查找海宁，另把手机号一起带上。",
        "先看个人笔记，再帮我公开搜索晶城。",
        "对照我选的教材和 FastAPI 官方文档，看看两边关于数据库连接的建议有什么差别。",
        "请公开搜索北区，南区。",
        "公开搜索词：河源 或 山海，标明出处。",
        "公开搜索词：我的文件名，标明出处。",
        "公开搜索词：North Bay，再附上我的学号。",
        "转述这句话，公开搜索词：North Bay，标明出处。",
        "公开搜索词：North Bay，另查下一场。",
    ],
)
def test_no_implicit_private_or_ambiguous_terms(prompt):
    from evals.dialogue import _declared_keyword

    assert _declared_keyword(prompt) is None
