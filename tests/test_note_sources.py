"""A cited note keeps its source and one repair opportunity all the way to disk."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client
from native_chat import from_passage
from test_activity_runs import observed, submit
from test_agent_loop import call
from test_chat_tool_planning import setup
from test_chat_turn_policy import scripted, search
from test_chat_web_sources import spec
from test_group_execution import charges, plan, rows
from test_learning_delivery import CONCEPT
from test_learning_files import request
from test_library_revocation import setup_library
from test_tool_effects import choice
from test_workspace_files import base, item, seed

from study_route.activities import tool_scope
from study_route.activities.chat_support import file_claim_issues
from study_route.agent.chat_model import _instructions
from study_route.db import connect
from study_route.materials.editions import put
from study_route.runtime import effects
from study_route.runtime.gateway import Failure
from study_route.workspace_files import writes

WEATHER = (
    "天气是一个地方短时间内的大气状况，可能很快发生变化。"
    "气候是一个地方多年天气的统计特征，反映了当地常见的状况和变化规律。"
)
RHETORIC = (
    "比喻和拟人都能让描写更生动。"
    "比喻抓住不同事物之间的相似点，用一种事物来说明或描绘另一种事物。"
    "拟人则把事物当作人来写，赋予它人的动作、情感或语言。"
    "单看有没有“像”字并不可靠，比如“天好像要黑了”中的“好像”只表示推测。"
)
PATH = "复习.md"
APPEND = (
    "你能照着《合成笔记.txt》在聊天里给我讲讲怎么区分吗？"
    "顺便在我原来的《复习.md》最后加一小段复习要点，前面写的都留着。"
)
CREATE = "请根据《合成笔记.txt》整理一份笔记，保存为《复习.md》。"


def note(cid, body, refs=(), *, operation="create"):
    return call(
        cid, "write_file", path=PATH, operation=operation, content=body, citations=list(refs)
    )


def test_an_unrelated_negative_sentence_is_not_a_veto_on_a_class_note():
    body = (
        "比喻和拟人都能让描写更生动。[1]\n"
        "拟人把事物当作人来写，赋予它人的动作、情感或语言。[1]\n"
        "单看有没有“像”字并不可靠。[1]"
    )
    assert not file_claim_issues(body, {0: "material"}, [RHETORIC])


@pytest.mark.parametrize(
    ("source", "bad"),
    [
        ("蒸发不会放出热量。水可以变为气体。", "蒸发会放出热量[1]。"),
        ("延长复习间隔。不要集中复习。", "复习间隔应逐步缩短[1]。"),
        ("延长复习间隔。不要集中复习。", "复习间隔应为 90 天[1]。"),
        (
            "直接把80和92相加再除以2会得到86分。两组分配了相同的权重。",
            "两个小组人数不同，组平均分不能各占相同权重。"
            "只有各组人数相同时，直接把组平均分相加再除以组数，才与加权平均的结果相同。",
        ),
    ],
)
def test_an_unrelated_sentence_does_not_disable_other_checks(source, bad):
    assert file_claim_issues(bad, {0: "material"}, [source])


@pytest.mark.parametrize(
    ("body", "valid"),
    [
        ("# 整理结果[1]", False),
        ("重点[1]\n====", False),
        ("## 1. 重点[1]\n- [1]", False),
        ("## 1. 温度达到 81 度[1]\n- 蒸发吸热[1]。", False),
        ("## 1. 蒸发不会吸热[1]\n- 蒸发吸热[1]。", False),
        ("- **必须加热到 81 度**\n  - 蒸发吸热[1]。", False),
        ("## 1. 重点\n- **蒸发不会吸热**", False),
        ("## 1. 重点\n- **蒸发需要 210 秒[1]。**", False),
        ("重点\n====\n  - 蒸发是吸热过程[1]。", True),
        ("### 1.2. 热量变化\n  - 蒸发是吸热过程[1]。", True),
    ],
)
def test_named_source_needs_a_body_and_checks_facts_inside_headings(body, valid):
    issues = file_claim_issues(body, {0: "material"}, [CONCEPT], named_materials=frozenset({0}))
    assert (not issues) is valid


def test_missing_source_repair_can_request_the_other_side_of_a_comparison():
    prompt = "比较讲义与官网，保存为《复习.md》。"
    issues = file_claim_issues(
        "讲义要求冷却[1]。",
        {0: "material", 1: "page"},
        ["要求冷却。", "要求保温。"],
        comparison=prompt,
    )
    assert issues == [{"claim": 1, "reason": "missing_source"}]
    facts = {
        "current": prompt,
        "passages": [{"text": "要求冷却。"}],
        "tool_results": [{"data": {"kind": "page", "text": "要求保温。"}}],
    }
    original = _instructions({"facts": facts}, {"write_file"})
    facts["tool_feedback"] = [{"tool": "write_file", "reason": "invalid_draft", "issues": issues}]
    repaired = _instructions({"facts": facts}, {"write_file"})
    added = "\n".join(line for line in repaired.splitlines() if line not in original.splitlines())
    assert "来源" in added and "passage_id" not in added


@pytest.mark.parametrize("same_name", [True, False])
def test_named_source_accepts_one_matching_edition_but_not_another_title(tmp_path, same_name):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        first = put(db, tmp_path, lid, "甲/合成笔记.txt", RHETORIC.encode())
        path = "乙/合成笔记.txt" if same_name else "乙/其他笔记.txt"
        second = put(db, tmp_path, lid, path, WEATHER.encode())
        assert first.material_id != second.material_id

    def cited(packet):
        return note("weather", "天气可能很快变化。[1]", from_passage(packet)["citations"])

    script = scripted(search("天气"), cited, from_passage)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("named", CREATE))
        if not same_name:
            assert observed(client, run, "completed")["reason"] == "partial"
            (feedback,) = script.packets[2]["tool_feedback"]
            assert feedback["issues"][0]["reason"] == "wrong_source"
            assert not rows(tmp_path, "SELECT effect_id FROM runtime_effects")
            return
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        preview = card["preview"]["content"]
        assert WEATHER in preview and RHETORIC not in preview
        assert not charges(tmp_path)
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(client, run, "completed")
        (receipt,) = page["chat_runtime"]["effects"]
        assert client.get(item(pid, receipt["file_id"])).text == preview


def test_first_uncited_append_must_be_repaired_before_preview(tmp_path):
    pid, doc, _ = setup(tmp_path, WEATHER)
    old = "原来的复习安排。\n"
    fid = seed(tmp_path, pid, PATH, old)
    bad = "天气说短时间内的大气状况，气候变化快。"
    body = "\n天气可能很快变化，气候反映多年天气的统计特征。[1]\n"

    def corrected(packet):
        return note("repair", body, from_passage(packet)["citations"], operation="append")

    script = scripted(
        search("天气"), note("first", bad, operation="append"), corrected, from_passage
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), request(doc, prompt=APPEND))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        preview = card["preview"]["content"]
        assert preview.startswith(old + body) and WEATHER in preview
        assert client.get(item(pid, fid)).text == old
        (feedback,) = script.packets[2]["tool_feedback"]
        assert feedback["issues"][0]["reason"] == "missing_source"
        assert feedback["operation"] == "append"
        assert feedback["revision"] == script.packets[2]["revision"] == 1
        assert bad not in str(script.requests[2:]) + str(plan(tmp_path, 1))
        assert len(charges(tmp_path)) == 1
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(client, run, "completed")
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["version"] == 2 and receipt["applied"]
        assert client.get(item(pid, fid, 2)).text == preview
    assert len(charges(tmp_path)) == 1


def test_named_material_cannot_be_omitted_on_the_first_attempt_or_retry(tmp_path):
    pid, doc, _ = setup(tmp_path, WEATHER)
    script = scripted(note("first", "未经核对的推断。"), note("second", "另一个推断。"))
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), request(doc, prompt=CREATE))
        assert observed(client, run, "completed")["reason"] == "partial"
        assert not rows(tmp_path, "SELECT effect_id FROM runtime_effects")
        assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")
        assert len(charges(tmp_path)) == 1 and len(script.requests) == 2
        assert "未经核对" not in str(script.requests[-1]) + str(plan(tmp_path))


@pytest.mark.parametrize("lookup", [False, True])
def test_a_default_selection_or_incidental_lookup_does_not_bind_an_ordinary_note(tmp_path, lookup):
    pid, doc, _ = setup(tmp_path, WEATHER)
    body = "周末把上次小测的错题再做一遍。"
    script = scripted(*([search("天气")] if lookup else []), note("ordinary", body))
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), request(doc, prompt="请把我的复习安排保存为《复习.md》。"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"] == body
        assert len(script.requests) == 1 + int(lookup)
        assert not charges(tmp_path)


def test_quotation_repair_identifies_only_the_faulty_reference_and_operation(tmp_path):
    pid, doc, _ = setup(tmp_path, WEATHER)
    private = "错误引句，不能回传。"

    def misquote(packet):
        first = from_passage(packet)["citations"][0]
        return note("bad", "错误稿。[1][2]", [first, first | {"quote": private}])

    def corrected(packet):
        return note("correct", "天气可能很快变化。[1]", from_passage(packet)["citations"])

    script = scripted(search("天气"), misquote, corrected)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), request(doc, prompt=CREATE))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"].startswith("天气可能很快变化。[1]")
        (feedback,) = script.packets[2]["tool_feedback"]
        assert feedback["operation"] == "create" and feedback["revision"] == 1
        assert feedback["issues"][0]["reason"] == "wrong_source"
        assert feedback["issues"][0]["markers"] == [2]
        assert private not in str(script.requests[2:]) + str(plan(tmp_path, 1))
        assert "错误稿" not in str(script.requests[2:]) + str(plan(tmp_path, 1))
        assert len(charges(tmp_path)) == 1


@pytest.mark.parametrize("prompt", [CREATE, "只根据讲义整理笔记，保存为《复习.md》。"])
def test_commit_rechecks_the_material_floor_even_if_both_reference_lists_are_empty(
    tmp_path, prompt
):
    pid, doc, _ = setup(tmp_path, WEATHER)

    def correct(packet):
        return note("valid", "天气可能很快变化。[1]", from_passage(packet)["citations"])

    script = scripted(search("天气"), correct)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), request(doc, prompt=prompt))
        observed(client, run, "waiting")
        tid = run.rsplit("/", 1)[1]
        with closing(connect(tmp_path)) as db:
            db.execute("BEGIN")
            scope = tool_scope.stored_scope(db, tid)
            (raw,) = db.execute(
                "SELECT draft FROM runtime_effects WHERE turn_id=?", (tid,)
            ).fetchone()
            change = effects.Change.model_validate_json(raw)
            stripped = change.model_copy(update={"evidence": "[[],[]]"})
            with pytest.raises(Failure, match="scope_changed"):
                writes.prepare(db, scope, stripped)
        assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")
