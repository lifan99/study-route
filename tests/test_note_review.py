"""A material note may include synthesis without transferring trust to it."""

import pytest
from chat_activity_client import chat_client, continue_after_restart
from native_chat import from_passage
from test_activity_runs import observed, submit
from test_chat_tool_planning import setup
from test_chat_turn_policy import scripted, search
from test_group_execution import charges, rows
from test_learning_files import request
from test_note_sources import PATH, WEATHER, note
from test_tool_effects import choice
from test_workspace_files import base, item, seed

INTRO = "短时间内的大气状况是天气。[1]\n"
EXERCISE = "上学前我会先看看当天的预报，再决定要带什么。"
PROMPT = "根据讲义，把天气的含义和复习心得追加到《复习.md》。"


def test_unverified_synthesis_is_disclosed_in_the_approved_bytes(tmp_path):
    pid, doc, _ = setup(tmp_path, WEATHER)
    prior = "之前的观察。\r\n"
    fid = seed(tmp_path, pid, PATH, prior)

    def propose(p):
        return note("add", INTRO + EXERCISE, from_passage(p)["citations"], operation="append")

    script = scripted(search("天气"), propose, from_passage)
    url = base(pid)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as client:
        run = submit(client, url, request(doc, prompt=PROMPT))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        candidate = card["preview"]["content"]
        assert candidate.startswith(prior + INTRO + EXERCISE)
        assert "已核对引用的原文" in candidate and "推断" in candidate and WEATHER in candidate
        assert client.get(item(pid, fid)).content == prior.encode()
        assert not charges(tmp_path)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as client:
        assert client.get(run).json()["chat_runtime"]["pending"] == card
        continue_after_restart(client, url, run=run)
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(client, run, "completed")
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["version"] == 2 and receipt["applied"]
        assert client.get(item(pid, fid, 2)).content == candidate.encode()
        assert rows(tmp_path, "SELECT COUNT(*) FROM workspace_file_commits") == [(1,)]


@pytest.mark.parametrize(
    "prompt,body",
    [
        ("只" + PROMPT, INTRO + EXERCISE),
        (PROMPT, "# 天气[1]\n" + EXERCISE),
        (PROMPT, INTRO + "我的理解：天气记录需要 76 小时。"),
    ],
)
def test_source_floor_and_hard_errors_survive_analysis(tmp_path, prompt, body):
    pid, doc, _ = setup(tmp_path, WEATHER)
    fid = seed(tmp_path, pid, PATH, "原文")

    def propose(p):
        rid = "repair" if p.get("tool_feedback") else "add"
        return note(rid, body, from_passage(p)["citations"], operation="append")

    script = scripted(search("天气"), propose, propose)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), request(doc, prompt=prompt))
        assert observed(client, run, "completed")["reason"] == "partial"
        assert len(charges(tmp_path)) == 1
        assert not rows(tmp_path, "SELECT step FROM runtime_effects")
        assert client.get(item(pid, fid)).text == "原文"


@pytest.mark.parametrize(
    "claim,reason",
    [
        ("我的建议：缩短复习间隔。", "negation_changed"),
        ("谁都可以在 90 天内掌握。", "unsupported_quantity"),
        ("讲义第 3 页给出了练习。", "ambiguous_source"),
        ("第一次只复习重点。[3]", "unknown_marker"),
        ("网页正文指出要复习。[1]", "wrong_source"),
        ("回顾旧题不会帮助发现弱点。", "ambiguous_source"),
        ("回顾旧题有助于发现弱点。[1]", "wrong_source"),
    ],
)
def test_unbound_text_cannot_mask_a_concrete_error(claim, reason):
    from study_route.activities.chat_support import review_file_claims

    quotes = ["延长复习间隔。", "回顾旧题有助于发现弱点。"]
    result = review_file_claims(
        "延长复习间隔[1]。\n" + claim,
        {0: "material", 1: "material"},
        quotes,
        material_pages={0: 1, 1: 2},
        require_material=True,
        allow_synthesis=True,
    )
    assert [(issue["claim"], issue["reason"]) for issue in result.issues] == [(2, reason)]


def test_synthesis_does_not_remove_an_existing_unique_attribution():
    from study_route.activities.chat_support import review_file_claims

    result = review_file_claims(
        "天气说的是一个地方短时间内的大气状况。",
        {0: "material"},
        [WEATHER],
        named_materials=frozenset({0}),
        allow_synthesis=True,
    )
    assert not result.issues and not result.has_synthesis


def test_a_different_negative_clause_cannot_turn_analysis_into_a_reversal():
    from study_route.activities.chat_support import review_file_claims

    result = review_file_claims(
        INTRO + EXERCISE,
        {0: "material", 1: "material"},
        [WEATHER, "短期变化不能用来推断气候趋势。"],
        require_material=True,
        allow_synthesis=True,
    )
    assert not result.issues and result.has_synthesis
