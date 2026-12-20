"""Save-as is a completed user decision, not permission to read the new file."""

from contextlib import closing

import pytest
from chat_activity_client import continue_after_restart
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript, setup
from test_chat_web_sources import spec
from test_mixed_evidence import history
from test_runtime_kernel import observed as runtime_observed
from test_tool_effects import choice
from test_workspace_files import base, endpoint, item, seed, set_access
from test_workspace_writes import NAME, interrupt, manual_worker, plans, routine, write

from study_route.db import connect

ORIGINAL = "晨读.md"
COPY = "晨读-2.md"
BODY = "背诵第二段"
LITERAL = "新建《晨读.md》，内容就写“背诵第二段”。"
# Asking for the actual name requires a follow-up after the user's decision.
REPORT_NAME = LITERAL + "保存后告诉我实际的文件名。"


def start(c, pid, decision="save_as", *, prompt=REPORT_NAME):
    run = submit(c, base(pid), spec("duplicate", prompt))
    card = observed(c, run, "waiting")["chat_runtime"]["pending"]
    assert card["preview"]["save_as"] == COPY
    c.post(run + "/tool-response", json=choice(card, decision)).raise_for_status()
    return run


def report(packet):
    (receipt,) = packet["tool_results"]
    assert receipt["status"] == "applied"
    return {"text": f"已另存为{receipt['data']['target']}。", "citations": []}


@pytest.mark.parametrize(
    "proposal,decision,label",
    [(op, choice, "create") for op in ("create", "overwrite") for choice in ("approve", "save_as")]
    + [
        ("create", "save_as", "answer"),
        ("overwrite", "save_as", "overwrite"),
        ("create", "save_as", "read"),
    ],
)
@pytest.mark.parametrize("body", ["背诵第一段", BODY], ids=["wrong", "correct"])
def test_declared_literal_collision_checks_approved_file(tmp_path, proposal, decision, body, label):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, ORIGINAL, "原文")
    copy = decision == "save_as"
    target, version, operation = (COPY, 1, "create") if copy else (ORIGINAL, 2, "overwrite")
    # Keep the same positive self-review even when the proposed body is wrong.
    claim = f"已另存为《{COPY}》。" if copy else "文件已保存。"
    review = dict(revision=1, items=[dict(quote=LITERAL, status="done")], missing=[])
    item_goal = (
        dict(quote=LITERAL, kind="answer", check="核对正文")
        if label == "answer"
        else dict(quote=LITERAL, kind="effect", check="create" if label == "read" else label)
    )
    script = NativeScript(
        [
            call("goal", "declare_goal", items=[item_goal]),
            *([call("read", "read_file", file_id=fid, version=1)] if label == "read" else []),
            call("save", "write_file", operation=proposal, path=ORIGINAL, content=body),
            answer(dict(text=claim, partial=False, citations=[], review=review)),
        ]
    )
    with routine(tmp_path, pid, script) as c:
        run = start(c, pid, decision, prompt=LITERAL)
        result = observed(c, run, "completed")
        (receipt,) = result["chat_runtime"]["effects"]
        assert receipt["can_open"] and (receipt["file_id"] != fid) is copy
        assert (receipt["target"], receipt["version"], receipt["operation"]) == (
            target,
            version,
            operation,
        )
        assert c.get(item(pid, receipt["file_id"], version)).raise_for_status().text == body
        files = c.get(endpoint(pid)).raise_for_status().json()["files"]
        assert len(files) == (2 if copy else 1)
        if copy:
            assert c.get(item(pid, fid, 1)).raise_for_status().text == "原文"
        reply = history(c, base(pid))["text"]
        if body == BODY:
            assert not result.get("reason"), reply
            assert "未核实" not in reply
            assert ("另存" in reply and COPY in reply) if copy else "已保存" in reply
        else:
            assert result.get("reason") == "partial", reply
            assert "已保存" in reply or "已另存" in reply
            assert any(word in reply for word in ("不符", "未满足", "不一致")), reply


def test_literal_save_as_finishes_with_local_proof_and_no_follow_up(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, ORIGINAL, "原文")
    script = plans(write(path=ORIGINAL, content=BODY))
    with routine(tmp_path, pid, script) as c:
        run = start(c, pid, prompt=LITERAL)
        result = observed(c, run, "completed")
        assert not result.get("reason")
        (receipt,) = result["chat_runtime"]["effects"]
        assert receipt["can_open"] and receipt["file_id"] != fid
        assert (receipt["target"], receipt["version"], receipt["operation"]) == (COPY, 1, "create")
        assert "另存" in history(c, base(pid))["text"]
        assert c.get(item(pid, fid)).raise_for_status().text == "原文"
        assert c.get(item(pid, receipt["file_id"], 1)).raise_for_status().text == BODY
        assert script.stages == ["decide"]
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1
        set_access(c, pid, False)
        hidden = observed(c, run, "completed")["chat_runtime"]
        assert COPY not in str(hidden)
        assert not any(r.get("can_open") for r in hidden.get("effects", []))


@pytest.mark.parametrize("target", [ORIGINAL, COPY])
def test_repeated_save_after_save_as_answers_from_the_only_receipt(tmp_path, target):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, ORIGINAL, "原文")
    actions = iter([write(path=ORIGINAL, content=BODY), write(path=target, content=BODY), None])
    script = ModelScript(lambda *_: next(actions), answer=report)
    with routine(tmp_path, pid, script) as c:
        run = start(c, pid)
        (result,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert script.stages == ["decide"] * 3
        assert script.packets[-1]["blocked"] == "already_applied"
        assert history(c, base(pid))["text"] == "已另存为晨读-2.md。"
        assert (result["target"], result["version"], result["operation"]) == (COPY, 1, "create")
        assert c.get(item(pid, fid)).text == "原文"
        assert c.get(item(pid, result["file_id"])).text == BODY
        assert len(c.get(endpoint(pid)).json()["files"]) == 2
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM runtime_effects").fetchone()[0] == 1


def test_restart_after_save_as_reuses_the_committed_receipt_before_answering(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, NAME, "原文")
    actions = iter([write(), write(), None])
    script = ModelScript(lambda *_: next(actions), answer=report)
    run = interrupt(tmp_path, pid, script, "receipt", monkeypatch, approval="save_as")
    with routine(tmp_path, pid, script) as c:
        turn = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        continue_after_restart(c, base(pid), run=run)
        runtime_observed(c, turn, "completed")
        (effect,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert effect["target"] == "笔记/结果-2.md"
        assert history(c, base(pid))["text"] == "已另存为笔记/结果-2.md。"
        assert script.stages == ["decide"] * 3
        assert script.packets[-1]["blocked"] == "already_applied"
        assert len(c.get(endpoint(pid)).json()["files"]) == 2


def test_new_request_after_save_as_keeps_frozen_listing_and_requires_approval(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, ORIGINAL, "原文")
    script = plans(
        write(path=ORIGINAL, content=BODY),
        request_tool("list_files"),
        write(path="其他.md", content=BODY),
    )
    with routine(tmp_path, pid, script) as c:
        run = start(c, pid, prompt=LITERAL + "再列出原文件，并新建《其他.md》。")
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["target"] == "其他.md"
        assert [f["path"] for f in script.packets[-1]["tool_results"][-1]["data"]["files"]] == [
            ORIGINAL
        ]
        c.post(
            run + "/tool-response", json=choice(card) | {"command_id": "other"}
        ).raise_for_status()
        effects = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert [effect["target"] for effect in effects] == [COPY, "其他.md"]


@pytest.mark.parametrize(
    "different",
    [
        write(path=COPY, content="不同的新请求"),
        write("append", path=COPY, content=BODY),
        write(path=COPY, content=BODY, citations=[{"web_id": "web-1", "quote": "新增引用"}]),
    ],
    ids=["content", "operation", "citation"],
)
def test_save_as_does_not_acknowledge_a_different_request(tmp_path, different):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, ORIGINAL, "原文")
    script = plans(write(path=ORIGINAL, content=BODY), different)
    with routine(tmp_path, pid, script) as c:
        append = different["arguments"]["operation"] == "append"
        status = observed(c, start(c, pid), "failed" if append else "completed")
        assert status["reason"] == ("scope_changed" if append else "partial")
        if not append:
            assert script.packets[-1]["blocked"] == "already_applied"
        (effect,) = status["chat_runtime"]["effects"]
        assert c.get(item(pid, effect["file_id"])).text == BODY
        assert len(c.get(endpoint(pid)).json()["files"]) == 2
        assert "不同的新请求" not in (history(c, base(pid))["text"] or "")


@pytest.mark.parametrize(
    "prompt,retry",
    [(LITERAL, "create"), ("把今天的复习结论“背诵第二段”保存为《晨读.md》。", "append")],
)
def test_rejected_save_has_no_success_to_reuse(tmp_path, prompt, retry):
    from test_tool_effects import write_statuses

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, ORIGINAL, "原文")
    script = NativeScript(
        [
            call("list", "list_files"),
            call("read", "read_file", file_id=fid, version=1),
            call("save", "write_file", operation="create", path=ORIGINAL, content=BODY),
            call("retry", "write_file", operation=retry, path=ORIGINAL, content=BODY),
        ]
    )
    with routine(tmp_path, pid, script) as c:
        run = start(c, pid, "reject", prompt=prompt)
        status = observed(c, run, "completed")
        assert not status.get("reason") and not status["chat_runtime"].get("effects")
        assert write_statuses(tmp_path) == ["rejected"]
        assert len(script.requests) == 3
        assert history(c, base(pid))["text"] == "按你的选择取消了保存，原件未变。"
        assert c.get(item(pid, fid)).raise_for_status().text == "原文"
        assert len(c.get(endpoint(pid)).json()["files"]) == 1


@pytest.mark.parametrize("case", ["changed", "other_target", "other_obligation"])
def test_literal_rejection_closes_only_the_verified_edit(tmp_path, case):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, ORIGINAL, "原文")
    prompt = {
        "other_target": LITERAL.replace(ORIGINAL, "计划.md"),
        "other_obligation": LITERAL + "再给我一句学习建议。",
    }.get(case, LITERAL)
    advice = "可以先读一遍再合书回忆。"
    review = dict(revision=1, items=[dict(quote=prompt, status="done")], missing=[])
    script = NativeScript(
        [
            call("save", "write_file", operation="create", path=ORIGINAL, content=BODY),
            answer(dict(text=advice, citations=[], review=review)),
        ]
    )
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("decline", prompt))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        if case == "changed":
            seed(tmp_path, pid, ORIGINAL, "新版本", version=2, file_id=fid)
        c.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        status = observed(c, run, "completed")
        assert not status["chat_runtime"].get("effects")
        assert len(script.requests) == 2
        reply = history(c, base(pid))["text"]
        if case == "other_obligation":
            assert advice in reply and "取消" in reply
        else:
            assert status["reason"] == "partial" and "原件未变" not in reply


def test_repeated_save_cannot_send_a_receipt_after_file_access_was_revoked(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, ORIGINAL, "原文")

    def plan(packet, _):
        if packet["tool_results"]:
            set_access(c, pid, False)
            set_access(c, pid, True)
        return write(path=ORIGINAL, content=BODY)

    script = ModelScript(plan)
    with routine(tmp_path, pid, script) as c:
        from test_task_api import listing

        run = start(c, pid)
        observed(c, run, "interrupted")
        (task,) = listing(c, base(pid))
        assert task["pause_reason"] == "authorization" and not task["active"]
        assert COPY not in str(task)
        assert script.stages == ["decide"] * 2
        assert len(c.get(endpoint(pid)).json()["files"]) == 2


def saved_copy(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, ORIGINAL, "原文")
    with routine(tmp_path, pid, plans(write(path=ORIGINAL, content=BODY), answer=report)) as c:
        observed(c, start(c, pid), "completed")
        assert COPY in history(c, base(pid))["text"]
    return pid


def test_follow_up_cannot_relay_a_revoked_save_as_name_to_a_later_turn(tmp_path):
    pid = saved_copy(tmp_path)

    def repeat(packet):
        return {"text": "回顾上次答复。" + packet["history"][-1]["reply"], "citations": []}

    second = plans(answer=repeat)
    with routine(tmp_path, pid, second) as c:
        observed(c, submit(c, base(pid), spec("relay", "再说一次。")), "completed")
        assert COPY in second.packets[-1]["history"][-1]["reply"]
        set_access(c, pid, False)
        set_access(c, pid, True)

    third = plans()
    with routine(tmp_path, pid, third) as c:
        observed(c, submit(c, base(pid), spec("later", "继续。")), "completed")
        assert COPY not in str(third.packets)


def test_revocation_after_history_freeze_blocks_the_first_follow_up_send(tmp_path, monkeypatch):
    pid = saved_copy(tmp_path)
    script = plans()
    with manual_worker(tmp_path, pid, script, monkeypatch) as (c, service):
        follow_up = submit(c, base(pid), spec("queued", "继续。"))
        set_access(c, pid, False)
        set_access(c, pid, True)
        from test_task_api import listing

        assert service.claim() is None
        (task,) = [
            t
            for t in listing(c, base(pid), "private-chat")
            if follow_up.endswith(t["current_turn_id"])
        ]
        assert task["pause_reason"] == "authorization" and not task["active"]
        assert COPY not in str(task)
        assert not script.packets
