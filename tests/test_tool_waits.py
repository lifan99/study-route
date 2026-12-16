"""Disposable chat worker, real activity commands, two independent browser tabs."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client, continue_after_restart, prepare_chat
from test_activity_runs import observed, submit
from test_chat_clarifications import request
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript

from study_route.db import connect


def ask(qid="course", multiple=True):
    question = {
        "question_id": qid,
        "text": "使用哪一组教材？",
        "options": [
            {"option_id": "a", "label": "甲版", "recommendation": "包含新章节"},
            {"option_id": "b", "label": "乙版"},
        ],
        "multiple": multiple,
        "allow_text": multiple,
    }
    return request_tool("ask_user", questions=[question])


def reply(card, qid="course", options=("a", "b"), text="先讲第一章"):
    return {
        "command_id": "reply-" + qid,
        "kind": "answer",
        "wait_id": card["wait_id"],
        "expected_revision": card["expected_revision"],
        "answers": [{"question_id": qid, "option_ids": list(options), "text": text}],
    }


def history(client, url):
    return client.get(url + "/chats/reader").raise_for_status().json()["messages"][-1]


def test_multiple_waits_and_stale_tab(tmp_path):
    url, _ = prepare_chat(tmp_path)
    other, _ = prepare_chat(tmp_path)
    plans = iter([ask(), ask("chapter", False), None])
    script = ModelScript(lambda *_: next(plans))
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        wait = observed(c, run, "waiting")
        first = wait["chat_runtime"]["pending"]
        bridge = run.replace("/api/projects/", "/api/v2/projects/")
        assert c.get(bridge).raise_for_status().json()["progress"] == wait
        assert history(c, url)["chat_runtime"] == wait["chat_runtime"]
    with chat_client(tmp_path, url, script=script) as c:
        assert c.get(run).json() == wait
        assert c.post(run + "/tool-response", json=reply(first)).status_code == 409
        continue_after_restart(c, url, session="reader", run=run)
        endpoint = run + "/tool-response"
        body = reply(first)
        assert c.post(endpoint.replace(url, other), json=body).status_code == 404
        assert (
            c.post(run + "/answer", json={"answer": "同意", "after": wait["last_seq"]}).status_code
            == 409
        )
        forged = {k: v for k, v in body.items() if k != "answers"} | {
            "kind": "decision",
            "choice": "approve",
        }
        assert c.post(endpoint, json=forged).status_code == 409
        assert c.post(endpoint, json=reply(first, options=("x",))).status_code == 409
        assert c.post(endpoint, json=body | {"expected_revision": 1}).status_code == 409
        receipt = c.post(endpoint, json=body).raise_for_status().json()
        again = observed(c, run, "waiting")
        second = again["chat_runtime"]["pending"]
        assert second["wait_id"] != first["wait_id"]
        assert c.post(endpoint, json=body).raise_for_status().json() == receipt
        assert c.post(endpoint, json=reply(first, text="changed")).status_code == 409
        assert (
            c.post(
                endpoint, json=reply(first, text="changed") | {"command_id": "stale"}
            ).status_code
            == 409
        )
    with chat_client(tmp_path, url, script=script) as c:
        assert c.get(run).json() == again
        continue_after_restart(c, url, session="reader", run=run)
        assert c.post(endpoint, json=reply(second, "chapter", text="")).status_code == 409
        assert c.post(endpoint, json=reply(second, "chapter", ("b",))).status_code == 409
        last = reply(second, "chapter", ("b",), "")
        c.post(endpoint, json=last).raise_for_status()
        observed(c, run, "completed")
        assert c.post(endpoint, json=body).raise_for_status().json() == receipt
        assert [a["answer"] for a in history(c, url)["clarifications"]] == [
            "甲版、乙版；先讲第一章",
            "乙版",
        ]
        assert script.stages == ["decide"] * 3
        accepted = script.packets[-1]["tool_results"]
        assert [r["slot"] for r in accepted] == ["interaction.1", "interaction.2"]
        assert [r["data"]["answers"] for r in accepted] == [body["answers"], last["answers"]]
        with closing(connect(tmp_path)) as db:
            from study_route.runtime.interactions import responses

            saved = responses(db, wait["run_id"])
            assert list(saved) == ["interaction.1", "interaction.2"]
            assert [r["answers"] for r in saved.values()] == [body["answers"], last["answers"]]


def test_progress_follows_receipt(tmp_path):
    url, _ = prepare_chat(tmp_path)
    update = {"steps": ["选择教材", "组织答复"]}
    plans = iter([request_tool("update_plan", **update), ask(), None])
    script = ModelScript(lambda *_: next(plans))
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        state = observed(c, run, "waiting")["chat_runtime"]
        assert [s["status"] for s in state["plan"]["steps"]] == ["running", "pending"]
        assert state["plan"]["revision"] == 1
        assert {"ask_user", "update_plan"} <= {t["name"] for t in script.packets[0]["tools"]}
        c.post(run + "/tool-response", json=reply(state["pending"])).raise_for_status()
        done = observed(c, run, "completed")["chat_runtime"]
        assert "pending" not in done and history(c, url)["chat_runtime"] == done
        assert [s["status"] for s in done["plan"]["steps"]] == ["completed", "completed"]
        assert not c.get(url + "/organizer").raise_for_status().json()["entries"]
        assert script.stages == ["decide"] * 3
        with closing(connect(tmp_path)) as db:
            assert not db.execute("SELECT id FROM activity_runs WHERE activity!='chat'").fetchall()


def test_revocation_hides_questions_and_prior_receipts(tmp_path):
    url, _ = prepare_chat(tmp_path)
    first = request_tool("update_plan", steps=["私有教材", "核对问题"])
    plans = iter([first, ask(), ask("chapter")])
    script = ModelScript(lambda *_: next(plans))
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        endpoint = run + "/tool-response"
        answer = reply(observed(c, run, "waiting")["chat_runtime"]["pending"])
        assert "私有教材" in c.post(endpoint, json=answer).raise_for_status().text
        second = observed(c, run, "waiting")["chat_runtime"]["pending"]
        recipient = url + "/chat-recipient"
        revision = c.get(recipient).raise_for_status().json()["revision"]
        c.put(recipient, json={"revision": revision, "enabled": False}).raise_for_status()
        assert c.post(endpoint, json=reply(second, "chapter")).status_code == 409
        archived = c.post(endpoint, json=answer).raise_for_status().json()
        current = c.get(run).raise_for_status().json()
        saved = history(c, url)
        assert (
            saved.get("chat_runtime")
            == current["chat_runtime"]
            == {
                "phase": "waiting_input",
                "allowed_actions": ["cancel"],
            }
        )
        assert saved["clarifications"] == []
        for page in [archived, current, saved]:
            assert not any(
                s in str(page) for s in ["私有教材", "甲版", "使用哪一组教材", "先讲第一章"]
            )
        assert script.plan_calls == 3


def test_cancel_retains_completed_steps_without_promoting_pending_steps(tmp_path):
    url, _ = prepare_chat(tmp_path)
    plans = iter(
        [
            request_tool("update_plan", steps=["选择教材", "选择章节", "回答"]),
            ask(),
            ask("chapter", False),
        ]
    )
    script = ModelScript(lambda *_: next(plans))
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        one = observed(c, run, "waiting")["chat_runtime"]
        c.post(run + "/tool-response", json=reply(one["pending"])).raise_for_status()
        two = observed(c, run, "waiting")["chat_runtime"]
        assert [s["status"] for s in two["plan"]["steps"]] == ["completed", "running", "pending"]
        stopped = c.post(run + "/cancel").raise_for_status().json()["chat_runtime"]
        assert "pending" not in stopped
        assert [s["status"] for s in stopped["plan"]["steps"]] == [
            "completed",
            "pending",
            "pending",
        ]
        stale = reply(two["pending"], "chapter", ("a",), "")
        assert c.post(run + "/tool-response", json=stale).status_code == 409
        assert script.plan_calls == 3 and history(c, url)["chat_runtime"] == stopped


def test_group_answers_revision_is_not_event_cursor_and_plan_can_change(tmp_path):
    url, _ = prepare_chat(tmp_path)
    first = ask()
    first["arguments"]["questions"].append({"question_id": "focus", "text": "还有什么需要说明？"})
    plans = iter(
        [
            request_tool("update_plan", steps=["询问教材", "拟答"]),
            first,
            request_tool("update_plan", steps=["询问章节", "回答"], reason="需要定位章节"),
            ask("chapter"),
        ]
    )

    def plan(packet, script):
        if script.plan_calls == 1:
            with closing(connect(tmp_path)) as db, db:
                db.execute("UPDATE runtime_turns SET revision=revision+17 WHERE phase='running'")
        return next(plans)

    script = ModelScript(plan)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        wait = observed(c, run, "waiting")
        card = wait["chat_runtime"]["pending"]
        assert card["expected_revision"] != wait["last_seq"]
        body = reply(card)
        endpoint = run + "/tool-response"
        assert c.post(endpoint, json=body).status_code == 409
        body["answers"].append({"question_id": "focus", "text": "公式证明"})
        assert (
            c.post(endpoint, json=body | {"expected_revision": wait["last_seq"]}).status_code == 409
        )
        c.post(endpoint, json=body).raise_for_status()
        again = observed(c, run, "waiting")["chat_runtime"]
        assert again["plan"]["revision"] == 2 and again["plan"]["reason"] == "需要定位章节"
        assert again["plan"]["steps"][0] == {"text": "询问章节", "status": "running"}
        assert history(c, url)["clarifications"][0]["answer"].endswith("公式证明")
        assert script.plan_calls == 4


def test_plain_chat_offers_actions_without_recording_unused_steps(tmp_path):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(lambda *_: None)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        state = observed(c, run, "completed")["chat_runtime"]
        assert state == {"phase": "completed", "allowed_actions": []}
        assert {"ask_user", "update_plan"} <= {t["name"] for t in script.packets[0]["tools"]}
        assert "chat_runtime" not in history(c, url)


def test_failed_or_unconfirmed_call_never_marks_plan_done(tmp_path):
    import httpx

    url, _ = prepare_chat(tmp_path)
    from test_native_protocol import choice

    decision = request_tool("update_plan", steps=["回答问题", "检查来源"])

    def timeout(packet):
        raise httpx.ReadTimeout("synthetic lost answer")

    for state, answer, reason in (
        (
            "failed",
            lambda packet: choice(finish="length", content="截断"),
            "model_output_truncated",
        ),
        ("interrupted", timeout, "external_result_unknown"),
    ):
        script = ModelScript(lambda p, s: None if p["tool_results"] else decision, answer=answer)
        with chat_client(tmp_path, url, script=script) as c:
            run = submit(c, url, request(state))
            page = observed(c, run, state)
            assert page["reason"] == reason
            status = page["chat_runtime"]
            assert [s["status"] for s in status["plan"]["steps"]] == ["pending", "pending"]
            assert history(c, url)["chat_runtime"] == status
            assert script.stages == ["decide"] * 2


@pytest.mark.parametrize("session,expected", [("original", "completed"), ("missing", "running")])
def test_learning_plan_follows_the_actual_handoff(tmp_path, session, expected):
    from test_learning_handoff import ChatProject
    from test_workspace_writes import plans

    url, _ = prepare_chat(tmp_path)
    script = plans(
        request_tool("update_plan", steps=["继续待答题"]),
        request_tool("resume_learning", session=session),
    )
    with chat_client(tmp_path, url, script=script) as c:
        project = ChatProject(c, url.rsplit("/", 1)[1])
        target = project.seed("代数", "original")
        run = submit(c, url, request() | {"prompt": f"继续 {session} 待答题"})
        state = observed(c, run, "completed" if expected == "completed" else "waiting")[
            "chat_runtime"
        ]
        message = history(c, url)
        assert state["plan"]["steps"] == [{"text": "继续待答题", "status": expected}]
        assert message["chat_runtime"] == state
        if expected == "completed":
            assert len(script.requests) == 3
            assert script.packets[-1]["tool_results"][-1]["data"]["state"] == "ready"
            assert message["learning_handoff"]["path_id"] == target["path_id"]
        else:
            assert "learning_handoff" not in message
            assert len(script.requests) == 2 and "pending" in state
            stopped = c.post(run + "/cancel").raise_for_status().json()["chat_runtime"]
            assert stopped["plan"]["steps"][0]["status"] == "pending"


def test_answer_cannot_finish_an_unperformed_save_or_unverified_plan_label(tmp_path):
    from test_chat_web_sources import spec
    from test_library_revocation import search, setup_library

    pid, _, _ = setup_library(tmp_path)
    url = f"/api/projects/{pid}"

    def step(packet, script):
        if not packet["tool_results"]:
            return request_tool(
                "update_plan", steps=["查询教材", "保存文件", "提交全部修改", "回答"]
            )
        return search(packet, script)

    script = ModelScript(step)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("skip", "quartzsignal", tools=["materials"]))
        state = observed(c, run, "completed")["chat_runtime"]
        assert not state.get("effects")
        assert state["plan"]["steps"] == [
            {"text": "查询教材", "status": "completed"},
            {"text": "保存文件", "status": "pending"},
            {"text": "提交全部修改", "status": "pending"},
            {"text": "回答", "status": "completed"},
        ]


def test_failed_read_and_plan_revision_follow_receipts(tmp_path):
    from test_workspace_writes import plans

    url, _ = prepare_chat(tmp_path)
    script = plans(
        request_tool("update_plan", steps=["文件目录", "保存文件"]),
        request_tool("list_files"),
        request_tool("update_plan", steps=["保存文件", "读取文件", "回答"], reason="先核对原件"),
        request_tool("read_file", file_id="0" * 32, version=1),
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        state = observed(c, run, "completed")["chat_runtime"]
        assert state["plan"]["revision"] == 2
        assert state["plan"]["steps"] == [
            {"text": "保存文件", "status": "pending"},
            {"text": "读取文件", "status": "failed"},
            {"text": "回答", "status": "completed"},
        ]
        assert history(c, url)["chat_runtime"] == state


def test_file_receipt_does_not_sign_memory_or_deletion_steps(tmp_path):
    from test_workspace_writes import plans, write

    url, _ = prepare_chat(tmp_path)
    script = plans(request_tool("update_plan", steps=["保存记忆", "删除文件", "保存文件"]), write())
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request() | {"prompt": "整理为文件，保存在这里"})
        state = observed(c, run, "completed")["chat_runtime"]
        assert state["effects"][0]["operation"] == "create"
        assert state["plan"]["steps"] == [
            {"text": "保存记忆", "status": "pending"},
            {"text": "删除文件", "status": "pending"},
            {"text": "保存文件", "status": "completed"},
        ]
