"""Disposable chat worker, real activity commands, two independent browser tabs."""

from contextlib import closing

from chat_activity_client import chat_client, prepare_chat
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
    plans = iter([ask(), ask("chapter", False), {"action": "answer", "source_required": False}])
    script = ModelScript(lambda *_: next(plans))
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
        run = submit(c, url, request())
        wait = observed(c, run, "waiting")
        first = wait["chat_runtime"]["pending"]
        bridge = run.replace("/api/projects/", "/api/v2/projects/")
        assert c.get(bridge).raise_for_status().json()["progress"] == wait
        assert history(c, url)["chat_runtime"] == wait["chat_runtime"]
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
        assert c.get(run).json() == wait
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
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
        assert c.get(run).json() == again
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
        assert script.stages == ["plan", "plan", "plan", "answer"]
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
    plans = iter([ask() | {"update_plan": update}, {"action": "answer", "source_required": False}])
    script = ModelScript(lambda *_: next(plans))
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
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
        assert script.stages == ["plan", "plan", "answer"]
        with closing(connect(tmp_path)) as db:
            assert not db.execute("SELECT id FROM activity_runs WHERE activity!='chat'").fetchall()


def test_revocation_hides_questions_and_prior_receipts(tmp_path):
    url, _ = prepare_chat(tmp_path)
    first = ask() | {"update_plan": {"steps": ["私有教材", "核对问题"]}}
    plans = iter([first, ask("chapter")])
    script = ModelScript(lambda *_: next(plans))
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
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
        assert script.plan_calls == 2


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
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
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
    first = ask() | {"update_plan": {"steps": ["询问教材", "拟答"]}}
    first["arguments"]["questions"].append({"question_id": "focus", "text": "还有什么需要说明？"})
    second = ask("chapter") | {
        "update_plan": {"steps": ["询问章节", "回答"], "reason": "需要定位章节"}
    }
    plans = iter([first, second])

    def plan(packet, script):
        if script.plan_calls == 1:
            with closing(connect(tmp_path)) as db, db:
                db.execute("UPDATE runtime_turns SET revision=revision+17 WHERE phase='running'")
        return next(plans)

    script = ModelScript(plan)
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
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
        assert script.plan_calls == 2


def test_plain_chat_status_shape_and_protocol_2_catalog_are_unchanged(tmp_path):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(lambda *_: {"action": "answer", "source_required": False})
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=2) as c:
        run = submit(c, url, request())
        state = observed(c, run, "completed")["chat_runtime"]
        assert state == {"phase": "completed", "allowed_actions": []}
        assert {"ask_user", "update_plan"}.isdisjoint(t["name"] for t in script.packets[0]["tools"])
        assert "chat_runtime" not in history(c, url)


def test_failed_or_unconfirmed_call_never_marks_plan_done(tmp_path):
    import httpx

    url, _ = prepare_chat(tmp_path)
    decision = {
        "action": "answer",
        "source_required": False,
        "update_plan": {"steps": ["回答问题", "检查来源"]},
    }

    def timeout(packet):
        raise httpx.ReadTimeout("synthetic lost answer")

    for state, answer, step in (
        ("failed", lambda packet: {"bad": True}, "failed"),
        ("interrupted", timeout, "unknown"),
    ):
        script = ModelScript(lambda *_: decision, answer=answer)
        with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
            run = submit(c, url, request(state))
            status = observed(c, run, state)["chat_runtime"]
            assert [s["status"] for s in status["plan"]["steps"]] == [step, "pending"]
            assert history(c, url)["chat_runtime"] == status
            assert script.stages == ["plan", "answer"]


def test_learning_plan_follows_published_handoff_without_an_answer_call(tmp_path):
    from test_learning_handoff import ChatProject

    url, _ = prepare_chat(tmp_path)
    decision = {
        "action": "recommend_learning",
        "source_required": False,
        "learning": {"mode": "resume", "topic": "代数"},
        "update_plan": {"steps": ["推荐待答练习"]},
    }
    script = ModelScript(lambda *_: decision)
    with chat_client(tmp_path, url, script=script, chat_tool_protocol=3) as c:
        project = ChatProject(c, url.rsplit("/", 1)[1])
        target = project.seed("代数", "original")
        for prompt, expected in (("继续代数", "completed"), ("继续其他课程", "failed")):
            run = submit(c, url, request(prompt) | {"prompt": prompt, "tools": []})
            state = observed(c, run, "completed")["chat_runtime"]
            message = history(c, url)
            if expected == "completed":
                assert message["learning_handoff"]["path_id"] == target["path_id"]
            else:
                assert "learning_handoff" not in message
            assert state["plan"]["steps"] == [{"text": "推荐待答练习", "status": expected}]
            assert message["chat_runtime"] == state
        assert script.stages == ["plan", "plan"]
