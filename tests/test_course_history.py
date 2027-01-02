"""Course continuity through the worker, actual request body and local records."""

import json
from contextlib import closing

import pytest
from chat_activity_client import chat_client
from library_fixture import put_selection
from native_chat import NativeResponder, from_passage
from test_activity_runs import observed as activity
from test_activity_runs import submit as start
from test_agent_loop import call, facts
from test_chat_tool_planning import setup, submit
from test_chat_web_sources import spec
from test_runtime_kernel import observed
from test_task_api import command, listing
from test_tool_waits import ask, reply
from test_workspace_files import base

from study_route.activities import chat_context, task_inputs, tool_scope, tool_steps
from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from study_route.db import connect
from study_route.runtime.gateway import Failure


def turn(client, pid, key, prompt, doc=None, **fields):
    tid, url = submit(client, pid, doc, key=key, prompt=prompt, **fields)
    observed(client, url, "completed")
    return tid


def fixed(text):
    return dict(text=text, citations=[])


@pytest.mark.parametrize("size", [1, 110])
def test_original_student_work_and_correction_survive_when_replies_do_not_fit(tmp_path, size):
    pid, _, _ = setup(tmp_path, None)
    prompts = [
        "我把 3x+4 写成 3(x+4)。",
        "我想先看展开。",
        "乘法怎么分配？",
        "能换个例子吗？",
        "刚才常数写错了，是 6。",
        "再看我的写法。",
    ]
    script = NativeResponder(lambda p: fixed("先拆开乘法再比较常数项。" * size))
    with chat_client(tmp_path, base(pid), script=script) as client:
        ids = [turn(client, pid, str(i), prompt) for i, prompt in enumerate(prompts)]
        messages = client.get(base(pid) + "/chats/synthetic").raise_for_status().json()["messages"]
    assert len(script.requests) == len(prompts)
    packet = facts(script.requests[-1])
    rows = packet["history"]
    assert packet["current"] == prompts[-1]
    assert [r["prompt"] for r in rows] == prompts[:-1]
    assert [m["id"] for m in messages] == ids
    assert all(m["text"] and m["prompt"] == p for m, p in zip(messages, prompts, strict=True))
    assert len(json.dumps(rows, ensure_ascii=False)) <= 6000
    assert len(encode_context(packet)) <= MAX_CONTEXT_CHARS
    if size > 1:
        assert "reply" not in rows[0]
    else:
        assert all("reply" in r for r in rows)
    with closing(connect(tmp_path)) as db:
        ctx = chat_context.load(db, pid, ids[-1])
        assert ctx["history_ids"] == ids[:-1]
        refs = tool_scope.recorded_refs(db, ids[-1])
        assert {r[8:] for r in refs if r.startswith("history:")} == set(ids[:-1])
        for tid, pair, old in zip(ids[:-1], rows, messages[:-1], strict=True):
            linked = any(r.startswith(f"assistant_history:{tid}:") for r in refs)
            assert linked == ("reply" in pair)
            if linked:
                assert pair["reply"] == old["text"]
        assert not db.execute("SELECT 1 FROM study_turns").fetchone()
        assert not db.execute("SELECT 1 FROM runtime_effects").fetchone()


def test_identity_and_input_proof_cover_exact_originals_on_send_and_recovery(tmp_path, monkeypatch):
    from study_route.activities import trace_view
    from study_route.runtime.service import TurnService

    pid, _, _ = setup(tmp_path, None)
    script = NativeResponder(lambda _: fixed("对照两种算法。"))
    opened = []
    original = TurnService._gateway

    def capture(service, claim):
        opened.append(service)
        return original(service, claim)

    monkeypatch.setattr(TurnService, "_gateway", capture)
    with chat_client(tmp_path, base(pid), script=script) as client:
        first = turn(client, pid, "one", "我用逐项相加。")
        turn(client, pid, "two", "改为从后往前算。")
        last = turn(client, pid, "three", "再核对两次。")
    packet = facts(script.requests[-1])
    with closing(connect(tmp_path)) as db, db:
        task = db.execute(
            "SELECT task_id FROM agent_task_turns WHERE turn_id=?", (last,)
        ).fetchone()[0]
        assert not task_inputs.recover(db, task).redo
        trace_view._checked(db, opened[-1], pid, "synthetic", last)
        for bad in (
            packet["history"][:1],
            list(reversed(packet["history"])),
            [packet["history"][-1] | {"reply": "借来的解释"}],
        ):
            with pytest.raises(Failure, match="scope_changed"):
                tool_scope.packet_refs(db, last, packet | {"history": bad})
        db.execute(
            "UPDATE activity_runs SET spec=json_set(spec,'$.prompt','改动的原文') WHERE id=?",
            (first,),
        )
        with pytest.raises(Failure, match="scope_changed"):
            tool_scope.packet_refs(db, last, packet)
        assert task_inputs.recover(db, task).redo
        with pytest.raises(Failure, match="scope_changed"):
            task_inputs.require_current(db, last)
        with pytest.raises(Failure):
            trace_view._checked(db, opened[-1], pid, "synthetic", last)


def test_goal_amendment_keeps_original_and_corrected_text_separate(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    before, after = "我先想比较两种表示。", "改一下，只分析递推的边界。"
    answers = iter(
        [
            call("clarify", "ask_user", **ask()["arguments"]),
            fixed("先看第一项。"),
            fixed("继续核对。"),
        ]
    )
    script = NativeResponder(lambda _: next(answers))
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = start(client, base(pid), spec("start", before))
        activity(client, run, "waiting")
        (task,) = listing(client, base(pid))
        command(client, base(pid), task, "amend", text=after).raise_for_status()
        activity(client, run, "completed")
        turn(client, pid, "follow", "按我改过的问法继续。", session_id="private-chat")
    (row,) = facts(script.requests[-1])["history"]
    assert row["prompt"] == before and row["amendment"] == after
    assert row["reply"] == "先看第一项。"


def test_narrower_sources_do_not_turn_model_option_labels_into_user_text(tmp_path):
    pid, doc, _ = setup(tmp_path, "一篇没有选择的新资料。")
    answers = iter(
        [call("clarify", "ask_user", **ask()["arguments"]), fixed("好的。"), fixed("继续核对。")]
    )
    script = NativeResponder(lambda _: next(answers))
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = start(client, base(pid), spec("ask", "继续讨论这个内容。"))
        card = activity(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        activity(client, run, "completed")
        turn(client, pid, "new", "继续。", doc, session_id="private-chat")
    (row,) = facts(script.requests[-1])["history"]
    assert row == {"prompt": "继续讨论这个内容。", "clarifications": [{"answer": "先讲第一章"}]}


def test_old_quote_cannot_be_reassigned_to_a_newer_uncited_answer(tmp_path):
    text = "浅色外壳吸收的可见光较少。"
    pid, doc, _ = setup(tmp_path, text)

    def respond(packet):
        if packet["prompt"] == "接着看":
            return fixed("暂时放下。")
        if not packet["passages"]:
            return call("look", "search_materials", query="浅色")
        return from_passage(packet)

    script = NativeResponder(respond)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        turn(client, pid, "first", "浅色外壳有什么特点？", doc)
        turn(client, pid, "another", "接着看", doc)
        current = turn(client, pid, "last", "回想前面的原文。", doc, source_required=True)
    packet = facts(script.requests[-2])
    assert packet["previous_quotes"][0]["quote"] == text
    with closing(connect(tmp_path)) as db:
        for bad in (
            dict(history=packet["history"][-1:]),
            dict(previous_quotes=[packet["previous_quotes"][0] | {"quote": "外壳"}]),
        ):
            with pytest.raises(Failure, match="scope_changed"):
                tool_scope.packet_refs(db, current, packet | bad)


def test_final_fit_drops_lecture_before_student_correction_and_never_copies_quote():
    quote = dict(quote="原话", passage_id="source")
    pair = dict(prompt="之前符号错了，应该写负号。", reply="示例。" * 400)
    packet = dict(
        history=[pair],
        tool_results=[],
        previous_quotes=[quote],
        prompt="当前要求",
        current="学生修订",
        facts="大" * (MAX_CONTEXT_CHARS - 260),
    )
    fitted = tool_steps.fit_packet(packet, "decide")
    assert fitted["history"] == [{"prompt": pair["prompt"]}]
    assert not fitted.get("previous_quotes")
    assert fitted["current"] == packet["current"]
    assert len(encode_context(fitted)) <= MAX_CONTEXT_CHARS
    assert packet["history"][0]["reply"] and packet["previous_quotes"] == [quote]


def test_recent_citation_stays_with_its_answer_after_final_fit():
    recent = dict(prompt="这是哪条规则？", reply="第二条。")
    q1 = dict(passage_id="one", quote="第一条。")
    q2 = dict(passage_id="two", quote="第二条。")
    frozen = dict(previous_quotes=[q2, q1], quote_owners=[1, 2])
    packet = dict(
        history=[dict(prompt="前一条", reply="背景" * 400), recent],
        previous_quotes=[q2, q1],
        tool_results=[],
        goal="大" * (MAX_CONTEXT_CHARS - 400),
    )
    fitted = tool_steps.fit_packet(packet, "decide", frozen=frozen)
    assert fitted["previous_quotes"] == [q2] and fitted["history"][-1] == recent
    assert fitted["history"][0] == {"prompt": "前一条"}


def test_new_chat_memory_opt_out_and_revoked_personal_preference_are_separate(tmp_path):
    from test_agent_memory import create, url

    pid, _, _ = setup(tmp_path, None)
    script = NativeResponder(lambda _: fixed("核对完毕。"))
    with chat_client(tmp_path, base(pid), script=script) as client:
        pref = create(client, pid, "用中文回答", "personal")
        turn(client, pid, "one", "我对极限的疑问。")
        turn(client, pid, "new", "介绍空间向量。", session_id="clean")
        new = facts(script.requests[-1])
        assert not new["history"] and [p["memory_id"] for p in new["memories"]] == [pref["id"]]
        turn(client, pid, "off", "私下练习。", memory=False)
        off = facts(script.requests[-1])
        assert not off["history"] and not off["memories"]
        turn(client, pid, "back", "重新开始。")
        assert facts(script.requests[-1])["history"] == []
        client.delete(
            url(pid) + "/" + pref["id"], params={"version": pref["version"]}
        ).raise_for_status()
        turn(client, pid, "withdrawn", "再看看。", session_id="clean")
        withdrawn = facts(script.requests[-1])
        assert not withdrawn["history"] and not withdrawn["memories"]
    assert all("极限" not in str(facts(r)) for r in script.requests[1:])


@pytest.mark.parametrize("change", ["version", "library", "recipient"])
def test_old_material_and_reply_are_not_revived_by_grant_changes(tmp_path, change):
    from test_library_revocation import put, setup_library

    pid, lid, _ = setup_library(tmp_path)

    def respond(packet):
        if packet["prompt"] == "换个话题":
            return fixed("新的内容。")
        if not packet["passages"]:
            return call("find", "search_materials", query="quartzsignal")
        return from_passage(packet)

    script = NativeResponder(respond)
    with chat_client(tmp_path, base(pid), script=script) as client:
        old = turn(client, pid, "old", "请查 quartzsignal。")
        assert "REV-TEXT" in str(script.requests)
        if change == "version":
            with closing(connect(tmp_path)) as db, db:
                put(db, tmp_path, lid, "private33.txt", b"quartzsignal NEW")
        elif change == "recipient":
            endpoint = base(pid) + "/chat-recipient"
            for enabled in [False, True]:
                revision = client.get(endpoint).raise_for_status().json()["revision"]
                client.put(
                    endpoint, json=dict(enabled=enabled, revision=revision)
                ).raise_for_status()
        else:
            endpoint = base(pid) + "/chat-library-selection/synthetic"
            for mode, ids in [("none", []), ("selected", [lid])]:
                put_selection(
                    client, endpoint, json=dict(mode=mode, library_ids=ids)
                ).raise_for_status()
        turn(client, pid, "after", "换个话题")
        current = facts(script.requests[-1])
        assert "REV-TEXT" not in str(current) and not current.get("previous_quotes")
        assert not current["history"] and not current["passages"]
        with closing(connect(tmp_path)) as db:
            task = db.execute(
                "SELECT task_id FROM agent_task_turns WHERE turn_id=?", (old,)
            ).fetchone()[0]
            assert task_inputs.recover(db, task).redo


def test_retiring_a_material_clears_bindings_before_any_successor_can_use_them(tmp_path):
    from study_route.activities.runtime_bridge import ActivityProjection

    pid, _, _ = setup(tmp_path, None)
    script = NativeResponder(lambda _: fixed("先举例。"))
    with chat_client(tmp_path, base(pid), script=script) as client:
        turn(client, pid, "first", "提出问题。")
        last = turn(client, pid, "next", "继续。")
    with closing(connect(tmp_path)) as db, db:
        ctx = chat_context.load(db, pid, last)
        assert ctx["history_binding"] and ctx["history"]
        ActivityProjection().continue_chat(db, last, "changed", editions={})
        fresh = chat_context.load(db, pid, "changed")
        assert not ({"history_binding", "quote_owners"} & fresh.keys())
        assert not fresh["history_ids"] and not fresh["history"] and not fresh["previous_quotes"]


def test_amended_comparison_does_not_reuse_a_retired_subject():
    from study_route.activities.chat_support import comparison_prompt

    row = dict(prompt="对照旧稿.md 和讲义。", reply="已核对。", amendment="换个话题。")
    assert comparison_prompt([row]) is None
    row["amendment"] = "对照新稿.md 和讲义。"
    assert comparison_prompt([row]) == row["amendment"]


@pytest.mark.parametrize("changed", ["prompt", "reply"])
def test_initial_binding_rejects_a_projection_that_disagrees_with_its_receipt(tmp_path, changed):
    pid, _, _ = setup(tmp_path, None)
    script = NativeResponder(lambda _: fixed("原始讲解。"))
    with chat_client(tmp_path, base(pid), script=script) as client:
        first = turn(client, pid, "original", "我逐项展开。")
        with closing(connect(tmp_path)) as db, db:
            if changed == "prompt":
                db.execute(
                    "UPDATE activity_runs SET spec=json_set(spec,'$.prompt','其他原文') WHERE id=?",
                    (first,),
                )
            else:
                db.execute(
                    "UPDATE activity_runs SET output=json_set(output,'$.text','其他讲解') WHERE id=?",
                    (first,),
                )
        turn(client, pid, "later", "再谈一次。")
        assert not facts(script.requests[-1])["history"]
        assert "其他" not in str(facts(script.requests[-1]))


def test_history_limits_charge_escaped_text_and_use_only_whole_approved_sources():
    from study_route.activities.course_history import Window

    seed = {}
    window = Window(seed)
    for i in range(20):
        original = {"prompt": '提出解法"\\\n' * 55, "reply": "解释。" * 75}
        ref = dict(passage_id=str(i))
        if not window.append(str(i), original, [(ref, "摘录" * 70)]):
            break
    assert len(seed) <= 5 and set(seed) == {q["passage_id"] for q in window.quotes}
    assert (
        sum(len(json.dumps(part, ensure_ascii=False)) for part in [window.pairs, window.quotes])
        <= 6000
    )
    assert window.pairs[-1]["prompt"] == original["prompt"]
    assert window.ids == [str(i) for i in range(len(window.ids))]
    assert 1 < len(window.ids) < 20


@pytest.mark.parametrize("when", ["before_send", "after_send"])
def test_changed_original_fences_actual_send_or_late_publication(tmp_path, monkeypatch, when):
    from study_route.agent.chat_model import ChatModelGateway

    pid, _, _ = setup(tmp_path, None)
    follow = "再详细讲讲。"

    def damage():
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE activity_runs SET output=json_set(output,'$.text','新的解释') WHERE id=?",
                (first,),
            )

    original = ChatModelGateway.decide

    def before(self, packet, **kwargs):
        if when == "before_send" and packet["facts"]["prompt"] == follow:
            damage()
        return original(self, packet, **kwargs)

    def provider(packet):
        if packet["prompt"] == follow:
            if when == "after_send":
                damage()
            return fixed("过期的总结。")
        return fixed("原解释。")

    monkeypatch.setattr(ChatModelGateway, "decide", before)
    script = NativeResponder(provider)
    with chat_client(tmp_path, base(pid), script=script) as client:
        first = turn(client, pid, "one", "讲解这一步。")
        tid, url = submit(client, pid, key="again", prompt=follow)
        result = observed(client, url, "failed")
        assert result["reason"] == "scope_changed" and result["text"] is None
        assert "过期的总结" not in str(result)
        assert len(script.requests) == (1 if when == "before_send" else 2)
        with closing(connect(tmp_path)) as db:
            assert not db.execute(
                "SELECT 1 FROM artifact_editions WHERE run_id=?", (tid,)
            ).fetchone()
            bills = list(
                db.execute("SELECT state FROM runtime_call_attempts WHERE turn_id=?", (tid,))
            )
            assert [b[0] for b in bills] == ([] if when == "before_send" else ["settled"])
