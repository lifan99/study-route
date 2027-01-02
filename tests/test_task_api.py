"""Task controls at the real chat boundary, using disposable projects and fixed model HTTP."""

from threading import Event

import pytest
from chat_activity_client import chat_client
from library_fixture import put_selection
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, append, call, facts, review
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_tool_effects import choice
from test_workspace_files import base, item, seed, set_access


class Held(NativeScript):
    def __init__(self, responses):
        super().__init__(responses)
        self.entered, self.release = Event(), Event()

    def __call__(self, request):
        response = super().__call__(request)
        self.entered.set()
        assert self.release.wait(15)
        return response


def listing(c, url, sid="private-chat"):
    return c.get(f"{url}/chats/{sid}/tasks").raise_for_status().json()["tasks"]


def command(c, url, task, kind, *, sid="private-chat", **fields):
    tid = task["task_id"]
    body = dict(task_id=tid, kind=kind, expected_revision=task["revision"], command_id=kind)
    return c.post(f"{url}/chats/{sid}/tasks/{tid}/commands", json=body | fields)


def test_stale_card_is_not_authority(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "笔记.md", "原文")
    with chat_client(tmp_path, url, script=NativeScript([append("one")])) as c:
        run = submit(c, url, spec("pending", "请追加这行"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        for i in range(31):
            submit(c, url, spec(f"later-{i}", "另一个待办"))
        messages = c.get(url + "/chats/private-chat").raise_for_status().json()["messages"]
        assert len(messages) == 30 and all(m["id"] != run.split("/")[-1] for m in messages)
        tasks = listing(c, url)
        pending = next(t for t in tasks if t["state"] == "waiting_input")
        assert pending["task_id"] not in {m["task_id"] for m in messages}
        assert pending["current_turn_id"] == run.split("/")[-1]
        assert [t["position"] for t in tasks[1:]] == list(range(1, 32))
        for task in reversed(tasks):
            command(c, url, task, "cancel").raise_for_status()
        stale = c.post(run + "/tool-response", json=choice(card))
        assert stale.status_code == 409
        assert c.get(item(pid, fid, 2)).status_code == 404


def test_isolated_task_and_receipt(tmp_path):
    pid, _, other = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid, "笔记.md", "原文")
    script = NativeScript([append("one")])
    with chat_client(tmp_path, url, script=script) as c:
        body = spec("pending", "请追加这行")
        post = url + "/runs/activity"
        first = c.post(post, json=body).raise_for_status().json()
        run = post + "/" + first["run_id"]
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        replay = c.post(post, json=body).raise_for_status().json()
        receipt = c.get(post + "/receipts/pending").raise_for_status().json()
        (task,) = listing(c, url)
        assert first["task_id"] == replay["task_id"] == receipt["task_id"] == task["task_id"]
        assert receipt["run_id"] == task["original_turn_id"] == first["run_id"]
        assert task["pending"] == card and "tool-response" in task["allowed"]
        assert c.post(post, json=body | {"session_id": "other"}).status_code == 409
        assert c.get(base(other) + "/runs/activity/receipts/pending").status_code == 404
        assert command(c, base(other), task, "cancel").status_code == 404
        assert command(c, url, task, "cancel", sid="other").status_code == 404
        assert command(c, url, task, "cancel", task_id="unrelated").status_code == 409
        assert command(c, url, task, "prioritize", other_task_id="foreign").status_code == 404
        assert command(c, url, task, "explain").json()["explanation"]
        paused = command(c, url, task, "clarify").raise_for_status().json()
        assert paused["pause_reason"] == "user" and paused["explanation"]
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409
        assert command(c, url, task, "clarify").json() == paused
        assert command(c, url, task, "cancel").status_code == 409
        set_access(c, pid, False)
        redacted = listing(c, url)[0]
        assert "笔记.md" not in str(redacted)
        assert "笔记.md" not in command(c, url, task, "clarify").text
        assert redacted["scope_diff"] == ["files"] and "tool-response" not in redacted["allowed"]
        assert command(c, url, redacted, "resume").status_code == 409
        assert len(script.requests) == 1


def test_strict_limits_and_scope_for_both_transports(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    with chat_client(tmp_path, url, script=NativeScript([]), start_worker=False) as c:
        post = url + "/runs/activity"
        submit(c, url, spec("hold", "等候"))
        paused = command(c, url, listing(c, url)[0], "pause").raise_for_status().json()
        for option in (
            {"limits": {"price": 0}},
            {"limits": {"max_model_calls": True}},
            {"limits": {"max_model_calls": -1}},
            {"limits": {"turn_output_tokens": 48001}},
            {"limits": {"stage_output_tokens": 16001}},
            {"limits": {"max_actions": "9"}},
            {"selection": {"api_key": "not-real"}},
            {"selection": {"route": "other"}},
            {"selection": {"mode": "none", "library_ids": ["a"]}},
            {"selection": {"state": "running"}},
            {"state": "completed"},
        ):
            assert c.post(post, json=spec("bad", "拒绝") | option).status_code == 422
            assert command(c, url, paused, "resume", **option).status_code == 422
        assert command(c, url, paused, "resume", limits={"max_microunits": 9}).status_code == 409
        assert listing(c, url)[0]["revision"] == paused["revision"]


def test_budget_revision_after_restart_stays_with_one_task(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid, "笔记.md", "原文")
    script = NativeScript([append("one"), review("请追加这行")])
    body = spec("cost", "请追加这行", limits={"max_model_calls": 3})
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, body)
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        (task,) = listing(c, url)
        assert task["budget"]["remaining"]["max_model_calls"] == 2
        assert task["budget"]["charged_microunits"] is None
        assert task["budget"]["reserved_microunits"] == 0
    with chat_client(tmp_path, url, script=script) as c:
        (task,) = listing(c, url)
        assert task["pause_reason"] == "restart" and "tool-response" not in task["allowed"]
        assert command(c, url, task, "resume", limits={"max_actions": 0}).status_code == 409
        options = {"limits": {"max_model_calls": 12}}
        accepted = command(c, url, task, "resume", **options).raise_for_status().json()
        assert accepted["budget"]["remaining"]["max_model_calls"] == 11
        assert accepted["current_turn_id"] == task["current_turn_id"]
        assert len(script.requests) == 1
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        observed(c, run, "completed")
        assert command(c, url, task, "resume", **options).json() == accepted
        assert command(c, url, task, "resume", limits={"max_model_calls": 10}).status_code == 409
        assert submit(c, url, body) == run
        changed = body | {"limits": {"max_model_calls": 12}}
        assert c.post(url + "/runs/activity", json=changed).status_code == 409
        done = listing(c, url)[0]
        assert done["budget"]["remaining"]["max_model_calls"] == 10
        assert len(script.requests) == 2


def test_segment_receipts_follow_task_and_hide_revoked_details(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid, "笔记.md", "原文")
    script = NativeScript(
        [append("once"), call("next", "list_files"), append("again"), review("请追加到笔记.md")]
    )
    body = spec("segments", "请追加到笔记.md", limits={"max_model_calls": 6})
    with chat_client(tmp_path, url, script=script, gateway_options={"max_model_calls": 3}) as c:
        run = submit(c, url, body)
        original = observed(c, run, "completed")
        assert original["reason"] == "continued"
        (task,) = listing(c, url)
        current = url + "/runs/activity/" + task["current_turn_id"]
        assert run != current
        done = observed(c, current, "completed")
        receipt = c.get(url + "/runs/activity/receipts/segments").raise_for_status().json()
        assert (
            receipt["run_id"] == original["run_id"] and receipt["current_turn_id"] == done["run_id"]
        )
        assert receipt["task_id"] == done["task_id"] == original["task_id"] == task["task_id"]
        assert submit(c, url, body) == run
        final = listing(c, url)[0]
        assert final["budget"]["remaining"]["max_model_calls"] == 2
        (file,) = [r for r in final["results"] if "file_id" in r]
        assert file["can_open"] and file["target"] == "笔记.md" and file["version"] == 2
        assert any(r.get("turn_id") == done["run_id"] for r in final["results"])
        set_access(c, pid, False)
        hidden = listing(c, url)[0]
        assert "笔记.md" not in str(hidden)
        (fact,) = [r for r in hidden["results"] if "file_id" in r]
        assert fact["applied"] and not fact["can_open"] and fact["version"] == 2


def test_plan_cannot_claim_prior_action(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid)
    script = NativeScript(
        [
            call("listed", "list_files"),
            call("steps", "update_plan", steps=["列出文件", "回答"]),
            answer("只有一份文件。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("plan", "列出文件"))
        page = observed(c, run, "completed")
        assert [s["status"] for s in page["chat_runtime"]["plan"]["steps"]] == [
            "pending",
            "completed",
        ]
        (task,) = listing(c, url)
        assert task["plan"] == page["chat_runtime"]["plan"]["steps"]
        assert task["progress"] and task["state"] == "completed"


def test_partial_keeps_receipt_and_missing_goal(tmp_path):
    from test_goal_delivery import APPEND, PLAN

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid, "笔记.md", "原文")
    script = NativeScript(
        [
            call("goals", "declare_goal", items=[APPEND, PLAN]),
            append("save"),
            review("追加一行"),
            review("追加一行"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("partial", "追加一行，再整理计划"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        assert observed(c, run, "completed")["reason"] == "partial"
        (result,) = listing(c, url)
        assert result["state"] == "partial" and result["missing"] == ["整理计划"]
        assert result["results"][0]["can_open"]
        set_access(c, pid, False)
        assert "整理计划" not in str(listing(c, url))


def test_rebind_recipient_needs_fresh_consent_and_discards_private_inputs(tmp_path):
    from test_native_gateway import route
    from test_tool_waits import ask

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = NativeScript(
        [
            answer("PRIVATE-OLD"),
            call("private-call", "ask_user", **ask()["arguments"]),
            answer("新回复"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        observed(c, submit(c, url, spec("old", "PRIVATE-PROMPT")), "completed")
        run = submit(c, url, spec("paused", "帮我选择"))
        observed(c, run, "waiting")
        before = next(t for t in listing(c, url) if t["state"] == "waiting_input")
    with chat_client(
        tmp_path, url, script=script, gateway_options={"model": route(script, official=True)}
    ) as c:
        current = next(t for t in listing(c, url) if t["task_id"] == before["task_id"])
        assert "recipient" in current["scope_diff"] and "route" in current["scope_diff"]
        assert command(c, url, current, "resume").status_code == 409
        recipient = c.get(url + "/chat-recipient").raise_for_status().json()
        assert recipient["revision"] == current["recipient_revision"]
        stale = {
            "selection": {"mode": "none", "digest": current["scope_digest"]},
            "recipient_revision": recipient["revision"],
        }
        c.put(
            url + "/chat-recipient", json={"enabled": True, "revision": recipient["revision"]}
        ).raise_for_status()
        assert command(c, url, current, "resume", **stale).status_code == 409
        assert len(script.requests) == 2
        latest = next(t for t in listing(c, url) if t["task_id"] == before["task_id"])
        fresh = {
            "selection": {"mode": "none", "digest": latest["scope_digest"]},
            "recipient_revision": latest["recipient_revision"],
        }
        receipt = command(c, url, latest, "resume", **fresh).raise_for_status().json()
        assert receipt["current_turn_id"] != latest["current_turn_id"]
        observed(c, url + "/runs/activity/" + receipt["current_turn_id"], "completed")
        assert command(c, url, latest, "resume", **fresh).json() == receipt
        original = c.get(url + "/runs/activity/receipts/paused").json()
        assert original["task_id"] == before["task_id"] and original["run_id"] == run.split("/")[-1]
        assert len(script.requests) == 3
        assert all(
            secret not in str(script.requests[-1])
            for secret in ("PRIVATE-", "private-call", "使用哪一组教材")
        )
        assert len(script.requests[-1]["messages"]) == 2
        assert (
            next(t for t in listing(c, url) if t["task_id"] == latest["task_id"])["budget"][
                "remaining"
            ]["max_model_calls"]
            == 6
        )


def test_selection_is_local_to_one_task_and_cannot_bypass_a_revocation(tmp_path):
    from test_agent_loop import facts
    from test_library_revocation import setup_library
    from test_tool_waits import ask

    pid, lid, doc = setup_library(tmp_path)
    url = base(pid)
    script = NativeScript(
        [call("ask", "ask_user", **ask()["arguments"]), answer("完成"), answer("下一项")]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("pause", "选择教材"))
        observed(c, run, "waiting")
        (task,) = listing(c, url)
        command(c, url, task, "pause").raise_for_status()
        path = url + "/chat-library-selection/private-chat"
        put_selection(c, path, json={"mode": "none", "library_ids": []}).raise_for_status()
        (current,) = listing(c, url)
        assert current["scope_diff"] == ["selection"]
        assert command(c, url, current, "resume").status_code == 409
        grant = dict(mode="selected", library_ids=[lid], digest=current["scope_digest"])
        assert command(
            c,
            url,
            current,
            "resume",
            selection=grant,
            recipient_revision=current["recipient_revision"],
        ).status_code in (403, 409)
        put_selection(c, path, json={"mode": "selected", "library_ids": [lid]}).raise_for_status()
        (new,) = listing(c, url)
        assert (
            command(
                c,
                url,
                new,
                "resume",
                selection={"mode": "none", "digest": current["scope_digest"]},
                recipient_revision=new["recipient_revision"],
            ).status_code
            == 409
        )
        approved = (
            command(
                c,
                url,
                new,
                "resume",
                selection={"mode": "none", "digest": new["scope_digest"]},
                recipient_revision=new["recipient_revision"],
            )
            .raise_for_status()
            .json()
        )
        observed(c, url + "/runs/activity/" + approved["current_turn_id"], "completed")
        assert doc.material_id not in str(script.requests[-1])
        assert facts(script.requests[-1])["selected_materials"] == 0
        assert c.get(path).json() == {"mode": "selected", "library_ids": [lid]}
        observed(c, submit(c, url, spec("next", "普通聊天")), "completed")
        assert facts(script.requests[-1])["selected_materials"] == 1


@pytest.mark.parametrize("repeat", [True, False])
def test_old_tool_id_is_spent_even_for_new_recipient(tmp_path, repeat):
    from test_native_gateway import route
    from test_tool_waits import ask

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "笔记.md", "最初")
    script = NativeScript(
        [
            call("taken", "ask_user", **ask()["arguments"]),
            append("taken"),
            append("taken") if repeat else review("请追加到笔记.md"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("stale-id", "请追加到笔记.md"))
        observed(c, run, "waiting")
    with chat_client(
        tmp_path, url, script=script, gateway_options={"model": route(script, official=True)}
    ) as c:
        recipient = c.get(url + "/chat-recipient").json()
        c.put(
            url + "/chat-recipient", json={"enabled": True, "revision": recipient["revision"]}
        ).raise_for_status()
        (task,) = listing(c, url)
        granted = (
            command(
                c,
                url,
                task,
                "resume",
                selection={"mode": "none", "digest": task["scope_digest"]},
                recipient_revision=task["recipient_revision"],
            )
            .raise_for_status()
            .json()
        )
        latest = observed(c, url + "/runs/activity/" + granted["current_turn_id"], "completed")
        assert latest["reason"] == "partial"
        # A spent ID gets one format correction, never the previous question or an approval.
        assert len(script.requests) == 3
        assert facts(script.requests[-1])["blocked"] == "proposal_format"
        assert all(len(r["messages"]) == 2 and "taken" not in str(r) for r in script.requests[1:])
        assert c.get(item(pid, fid, 2)).status_code == 404
        (final,) = listing(c, url)
        assert not final["results"] and not final["pending"]
        remaining = final["budget"]["remaining"]
        assert remaining["max_model_calls"] == 5 and remaining["max_actions"] == 11


def test_rebinding_drops_private_question_but_keeps_verified_effect(tmp_path):
    from test_tool_waits import ask

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    script = NativeScript(
        [
            append("save"),
            call("question", "ask_user", **ask()["arguments"]),
            append("again"),
            review("请追加到笔记.md"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("change", "请追加到笔记.md"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["kind"] == "answer"
        (task,) = listing(c, url)
        command(c, url, task, "pause").raise_for_status()
        put_selection(
            c,
            url + "/chat-library-selection/private-chat",
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()
        (paused,) = listing(c, url)
        grant = (
            command(
                c,
                url,
                paused,
                "resume",
                selection={"mode": "none", "digest": paused["scope_digest"]},
                recipient_revision=paused["recipient_revision"],
            )
            .raise_for_status()
            .json()
        )
        observed(c, url + "/runs/activity/" + grant["current_turn_id"], "completed")
        assert (
            c.get(item(pid, fid, 2)).text.count("增加") == 1
            and c.get(item(pid, fid, 3)).status_code == 404
        )
        assert "使用哪一组教材" not in str(script.requests[2:])
        assert len([r for r in listing(c, url)[0]["results"] if "file_id" in r]) == 1


def test_configured_quote_reports_real_reservation_and_settled_amount(tmp_path):
    from study_route.runtime.task_budget import Quote

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = Held([answer("已完成")])
    with chat_client(tmp_path, url, script=script, chat_quote=Quote(100, 2, 3)) as c:
        info = c.get(url + "/chat-recipient").raise_for_status().json()
        assert info["task_limits"]["max_model_calls"] == 8 and info["cost_limit_available"]
        assert "input_microunits" not in str(info)
        request = spec(
            "quoted",
            "问候",
            limits={"max_microunits": 100000},
            selection={"mode": "none"},
            recipient_revision=info["revision"],
        )
        try:
            run = submit(c, url, request)
            assert script.entered.wait(5)
            active = listing(c, url)[0]["budget"]
            assert (
                active["billing_pending"]
                and active["reserved_microunits"] == 200 + script.requests[0]["max_tokens"] * 3
            )
        finally:
            script.release.set()
        observed(c, run, "completed")
        paid = listing(c, url)[0]["budget"]
        assert paid["charged_microunits"] == 43
        assert not paid["billing_pending"] and paid["reserved_microunits"] == 0


def test_task_plan_is_hidden_when_previously_used_file_is_revoked(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid, "封存.md")
    script = NativeScript(
        [
            call("list", "list_files"),
            call("plan", "update_plan", steps=["核对封存", "回答"]),
            answer("已列出文件。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("revoke", "列出文件"))
        observed(c, run, "completed")
        assert "封存" in str(listing(c, url))
        set_access(c, pid, False)
        assert "封存" not in str(listing(c, url))
        assert "封存" not in c.get(run).text


def test_unauthorized_older_effect_remains_local_after_recipient_change(tmp_path):
    from test_native_gateway import route
    from test_tool_waits import ask

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    script = NativeScript([append("save"), call("question", "ask_user", **ask()["arguments"])])
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("lost", "请追加这行"))
        pending = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(pending)).raise_for_status()
        assert observed(c, run, "waiting")["chat_runtime"]["pending"]["kind"] == "answer"
    with chat_client(
        tmp_path, url, script=script, gateway_options={"model": route(script, official=True)}
    ) as c:
        recipient = c.get(url + "/chat-recipient").json()
        c.put(
            url + "/chat-recipient", json={"enabled": True, "revision": recipient["revision"]}
        ).raise_for_status()
        (task,) = listing(c, url)
        assert "笔记.md" not in str(task)
        approved = (
            command(
                c,
                url,
                task,
                "resume",
                selection={"mode": "none", "digest": task["scope_digest"]},
                recipient_revision=task["recipient_revision"],
            )
            .raise_for_status()
            .json()
        )
        latest = observed(c, url + "/runs/activity/" + approved["current_turn_id"], "completed")
        assert latest["reason"] == "partial" and len(script.requests) == 2
        (final,) = listing(c, url)
        assert "笔记.md" not in str(final) and "笔记.md" not in str(latest)
        assert final["budget"]["remaining"]["max_model_calls"] == 6
        assert final["budget"]["remaining"]["max_actions"] == 10
        assert c.get(item(pid, fid, 2)).text == "开始增加"
        (result,) = final["results"]
        assert result["applied"] and not result["can_open"] and result["version"] == 2
        assert c.get(item(pid, fid, 3)).status_code == 404


def test_held_unpriced_request_has_no_invented_cost(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = Held([answer("问候")])
    with chat_client(tmp_path, url, script=script) as c:
        try:
            submit(c, url, spec("cost", "你好"))
            assert script.entered.wait(5)
            budget = listing(c, url)[0]["budget"]
            assert budget["billing_pending"]
            assert budget["reserved_microunits"] is None and budget["charged_microunits"] is None
        finally:
            script.release.set()


def test_explicit_options_pin_exact_inputs_and_scope_once(tmp_path):
    import json
    from contextlib import closing

    from test_tool_waits import ask

    from study_route.db import connect

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = NativeScript([call("ask", "ask_user", **ask()["arguments"])])
    with chat_client(tmp_path, url, script=script) as c:
        revision = c.get(url + "/chat-recipient").json()["revision"]
        body = spec("fresh", "新目标", selection={"mode": "none"}, recipient_revision=revision)
        run = submit(c, url, body)
        observed(c, run, "waiting")
        (task,) = listing(c, url)
        with closing(connect(tmp_path)) as db:
            receipt = db.execute(
                "select selection from runtime_gateway_scopes where turn_id=?",
                (task["current_turn_id"],),
            ).fetchone()
        options = json.loads(receipt[0])[-1]
        assert options["memory"] is False and options["web_requested"] is False
        paused = command(c, url, task, "pause").raise_for_status().json()
        same = (
            command(
                c,
                url,
                paused,
                "resume",
                recipient_revision=revision,
                selection={"mode": "none", "digest": paused["scope_digest"]},
            )
            .raise_for_status()
            .json()
        )
        assert same["current_turn_id"] == task["current_turn_id"]
        assert len(script.requests) == 1
        assert (
            c.post(
                url + "/runs/activity",
                json=body
                | dict(request_id="bad", memory=False, selection={"mode": "none", "memory": True}),
            ).status_code
            == 422
        )
        assert (
            c.post(
                url + "/runs/activity",
                json=body
                | dict(
                    request_id="new", selection={"mode": "none", "digest": task["scope_digest"]}
                ),
            ).status_code
            == 409
        )


def test_task_level_queue_priority_uses_revision_and_rechecks_other_session(tmp_path):
    from test_tool_waits import ask

    pid, _, other = setup(tmp_path, None)
    url = base(pid)
    script = NativeScript(
        [call("wait", "ask_user", **ask()["arguments"]), answer("乙项目"), answer("先做后一个任务")]
    )
    with chat_client(
        tmp_path, url, script=script, gateway_options={"all_model_projects": True}
    ) as c:
        run = submit(c, url, spec("same", "第一项"))
        observed(c, run, "waiting")
        foreign = submit(c, base(other), spec("same", "第二个项目"))
        observed(c, foreign, "completed")
        (outside,) = listing(c, base(other))
        next_run = submit(c, url, spec("next", "先做后一个任务"))
        first, second = listing(c, url)
        assert first["goal"] == "第一项" and second["goal"] == "先做后一个任务"
        assert "prioritize" in first["allowed"] and second["position"] == 1
        assert (
            command(c, url, first, "prioritize", other_task_id=outside["task_id"]).status_code
            == 404
        )
        choice = {"other_task_id": second["task_id"]}
        result = command(c, url, first, "prioritize", **choice).raise_for_status().json()
        assert result["pause_reason"] == "preempted"
        observed(c, next_run, "completed")
        current = next(t for t in listing(c, url) if t["task_id"] == first["task_id"])
        assert current["active"] and current["pause_reason"] is None and current["pending"]
        assert command(c, url, first, "prioritize", **choice).raise_for_status().json() == result
        assert command(c, url, current, "cancel").raise_for_status().json()["state"] == "canceled"


def test_equivalent_library_grants_keep_wait_and_original_turn(tmp_path):
    from contextlib import closing

    from test_library_revocation import setup_library
    from test_tool_waits import ask

    from study_route.db import connect
    from study_route.source_library import catalog, selection

    pid, a, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        b = catalog.create(db, "第二个库")
        selection.set_defaults(db, pid, [a, b])
    url = base(pid)
    script = NativeScript([call("ask", "ask_user", **ask()["arguments"]), answer("新范围")])
    with chat_client(tmp_path, url, script=script) as c:
        recipient = c.get(url + "/chat-recipient").json()["revision"]
        body = spec(
            "grants",
            "先问我再继续",
            selection={"mode": "selected", "library_ids": [a, b]},
            recipient_revision=recipient,
        )
        run = submit(c, url, body)
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]

        def resume_with(ids, key):
            (current,) = listing(c, url)
            paused = (
                command(c, url, current, "pause", command_id="pause-" + key)
                .raise_for_status()
                .json()
            )
            return (
                command(
                    c,
                    url,
                    paused,
                    "resume",
                    command_id="resume-" + key,
                    selection={
                        "mode": "selected",
                        "library_ids": ids,
                        "digest": paused["scope_digest"],
                    },
                    recipient_revision=recipient,
                )
                .raise_for_status()
                .json()
            )

        for ids, key in [([b, a], "order"), ([a, b, a], "duplicate")]:
            assert resume_with(ids, key)["current_turn_id"] == run.rsplit("/", 1)[-1]
            (same,) = listing(c, url)
            assert same["pending"] == card and "tool-response" in same["allowed"]
            assert len(script.requests) == 1

        # Dropping an empty library still changes the grant even with identical editions.
        changed = resume_with([a], "remove")
        assert changed["current_turn_id"] != run.rsplit("/", 1)[-1]
        observed(c, url + "/runs/activity/" + changed["current_turn_id"], "completed")
        assert len(script.requests) == 2


def test_slash_sessions_do_not_shadow_tasks_or_history(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    with chat_client(tmp_path, url, script=NativeScript([]), start_worker=False) as c:
        ids = ["team", "team/a", "team/tasks", "team/a/tasks"]
        for i, sid in enumerate(ids):
            submit(c, url, spec(f"request-{i}", "目标 " + sid, session_id=sid))
        (original,) = listing(c, url, "team")
        assert original["goal"] == "目标 team"
        assert c.get(url + "/chats/team/a").json()["messages"][0]["prompt"] == "目标 team/a"
        for sid in ids[1:]:
            params = {"session_id": sid}
            (task,) = c.get(url + "/chat-tasks", params=params).raise_for_status().json()["tasks"]
            history = c.get(url + "/chat-history", params=params).raise_for_status().json()
            (message,) = history["messages"]
            assert task["goal"] == message["prompt"] == "目标 " + sid
            assert task["current_turn_id"] == message["id"]
            tid = task["task_id"]
            path = f"{url}/chat-tasks/{tid}/commands"
            body = dict(
                task_id=tid, kind="pause", expected_revision=task["revision"], command_id="pause"
            )
            assert c.post(path, params={"session_id": "team"}, json=body).status_code == 404
            result = c.post(path, params=params, json=body).raise_for_status().json()
            assert result["pause_reason"] == "user"
            assert c.post(path, params=params, json=body).json() == result
        assert listing(c, url, "team") == [original]


def test_chat_capability_checks_native_configuration_without_dispatch(tmp_path):
    from dataclasses import replace

    from test_native_gateway import route

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = NativeScript([])
    known = route(script)

    def chat(client):
        caps = client.get(url + "/capabilities").raise_for_status().json()
        return next(cap for cap in caps if cap["name"] == "chat")

    for model, supported in [(known, True), (replace(known, config_revision="unknown"), False)]:
        with chat_client(tmp_path, url, script=script, gateway_options={"model": model}) as c:
            assert chat(c)["native_tools"] is supported
    assert not script.requests


def test_slash_session_authorizes_only_its_own_library_selection(tmp_path):
    pid, _, other = setup(tmp_path, None)
    url = base(pid)
    choice = "/chat-library-selection/"
    inherit = {"mode": "inherit", "library_ids": []}
    none = {"mode": "none", "library_ids": []}
    with chat_client(tmp_path, url, script=NativeScript([]), start_worker=False) as c:
        submit(c, url, spec("first", "第一项", session_id="team"))
        submit(c, url, spec("second", "第二项", session_id="team/tasks"))
        path = choice + "team%2Ftasks"
        assert c.get(url + path).raise_for_status().json() == inherit
        assert put_selection(c, url + path, json=none).raise_for_status().json() == none
        assert c.get(url + path).raise_for_status().json() == none
        assert c.get(url + choice + "team").json() == inherit
        assert c.get(base(other) + path).json() == inherit
        assert c.get(base("missing") + path).status_code == 404
        assert c.get(url + choice + "team%2Fmissing").json() == inherit
        assert c.get(url + "/chat-tasks", params={"session_id": "team/missing"}).status_code == 404
        invalid = {"mode": "selected", "library_ids": ["not-allowed"]}
        assert put_selection(c, url + path, json=invalid).status_code in (400, 422)
        current = c.get(url + path)
        assert current.json() == none
        assert c.put(
            url + choice, json=none, headers={"If-Match": current.headers["etag"]}
        ).status_code in (404, 422)
        assert listing(c, url, "team")[0]["scope_diff"] == []
        tasks = c.get(url + "/chat-tasks", params={"session_id": "team/tasks"}).json()["tasks"]
        assert tasks[0]["scope_diff"] == ["selection"]


def test_rejected_write_cannot_change_filename_in_next_segment(tmp_path):
    from test_workspace_files import endpoint

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid, "A.md", "原内容")
    prompt = "整理为文件，保存在这里"
    script = NativeScript(
        [
            call("first", "write_file", path="A.md", operation="create", content="内容"),
            call("listing", "list_files"),
            call("second", "write_file", path="B.md", operation="create", content="内容"),
            review(prompt),
            answer("已保存"),
        ]
    )
    with chat_client(tmp_path, url, script=script, gateway_options=dict(max_model_calls=3)) as c:
        run = submit(c, url, spec("segments", prompt, limits={"max_model_calls": 6}))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        observed(c, run, "completed")
        (task,) = listing(c, url)
        assert task["current_turn_id"] != task["original_turn_id"]
        observed(c, url + "/runs/activity/" + task["current_turn_id"], "completed")
        assert len(script.requests) >= 3
        assert [(f["path"], f["version"]) for f in c.get(endpoint(pid)).json()["files"]] == [
            ("A.md", 1)
        ]


def test_edit_after_rejection_requires_a_new_decision(tmp_path):
    from test_tool_waits import ask
    from test_workspace_files import endpoint

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, "A.md", "原内容")
    url = base(pid)
    prompt = "整理为文件，保存在这里"
    revised = prompt + "，使用短句"
    script = NativeScript(
        [
            call("first", "write_file", path="A.md", operation="create", content="内容"),
            call("question", "ask_user", **ask()["arguments"]),
            call("retry", "write_file", path="B.md", operation="create", content="短句"),
            review(revised),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("revision", prompt))
        first = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(first, "reject")).raise_for_status()
        observed(c, run, "waiting")
        (task,) = listing(c, url)
        command(c, url, task, "amend", text=revised).raise_for_status()
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["target"] == "B.md"
        assert [f["path"] for f in c.get(endpoint(pid)).json()["files"]] == ["A.md"]
        c.post(
            run + "/tool-response", json=choice(card) | {"command_id": "approve-revised"}
        ).raise_for_status()
        observed(c, run, "completed")
        assert {f["path"] for f in c.get(endpoint(pid)).json()["files"]} == {"A.md", "B.md"}


def test_directory_uses_only_selected_libraries(tmp_path):
    from contextlib import closing

    from test_library_revocation import put, setup_library

    from study_route.db import connect
    from study_route.source_library import catalog, selection

    pid, a, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        b = catalog.create(db, "第二个库")
        put(db, tmp_path, b, "unselected.txt", b"unselected content")
        selection.set_defaults(db, pid, [a, b])
    url = base(pid)
    script = NativeScript([call("dir", "kb_files"), answer("有一份资料 private33.txt")])
    with chat_client(tmp_path, url, script=script) as c:
        recipient = c.get(url + "/chat-recipient").json()["revision"]
        body = spec(
            "subset",
            "请列出资料库的目录",
            selection={"mode": "selected", "library_ids": [a]},
            recipient_revision=recipient,
        )
        observed(c, submit(c, url, body), "completed")
        assert len(script.requests) == 2
        assert "private33.txt" in str(script.requests[1]) and "unselected.txt" not in str(
            script.requests
        )


def test_resume_after_replacement_reuses_current_evidence_only(tmp_path):
    from contextlib import closing

    from test_agent_loop import facts, output
    from test_library_revocation import put, setup_library

    from study_route.db import connect

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "A.txt", b"anchorsignal FIRST")
        put(db, tmp_path, lid, "B.txt", b"anchorsignal SECOND")
    url = base(pid)
    prompt = "请新建进度.md，内容为开始，再查找 anchorsignal 和 quartzsignal"
    waiting, release = Event(), Event()

    class Replacement(NativeScript):
        def __call__(self, request):
            response = super().__call__(request)
            if len(self.requests) == 4:
                waiting.set()
                assert release.wait(15)
            return response

    replies = [
        call("write", "write_file", path="进度.md", operation="create", content="开始"),
        call("a", "search_materials", query="anchorsignal"),
        call("c", "search_materials", query="quartzsignal"),
        answer("停在这里"),
        call("new", "search_materials", query="quartzsignal"),
    ]
    script = Replacement(replies)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(
            c,
            url,
            spec(
                "replace",
                prompt,
                tools=["materials"],
                limits={"max_model_calls": 10, "max_searches": 3},
            ),
        )
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        try:
            assert waiting.wait(12)
            assert "REV-TEXT" in str(script.requests[-1])
            (task,) = listing(c, url)
            command(c, url, task, "pause").raise_for_status()
        finally:
            release.set()
        observed(c, run, "interrupted")
        with closing(connect(tmp_path)) as db, db:
            new = put(db, tmp_path, lid, "private33.txt", b"quartzsignal NEW-TEXT")
            passage = db.execute(
                "select id from material_passages where material_id=? and version=?",
                (new.material_id, new.version),
            ).fetchone()[0]
        quote = "quartzsignal NEW-TEXT"
        replies.extend(
            [
                answer(
                    dict(
                        text=quote,
                        review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
                        citations=[dict(passage_id=passage, quote=quote)],
                    )
                ),
                answer(
                    dict(
                        answers_question=True,
                        checks=[dict(claim=0, verdict="supported", sources=[0])],
                    )
                ),
            ]
        )
        (paused,) = listing(c, url)
        resumed = command(c, url, paused, "resume").raise_for_status().json()
        assert resumed["task_id"] == task["task_id"]
        current = url + "/runs/activity/" + resumed["current_turn_id"]
        assert current != run
        assert resumed["budget"]["remaining"]["max_searches"] == 1
        done = observed(c, current, "completed")
        assert "REV-TEXT" not in str(script.requests[4:])
        assert facts(script.requests[4])["searches"] == ["anchorsignal"]
        assert "FIRST" in str(script.requests[4]) and "SECOND" in str(script.requests[4])
        with closing(connect(tmp_path)) as db:
            assert db.execute("select count(*) from workspace_file_commits").fetchone()[0] == 1
        assert done.get("reason") is None, done
        assert output(c, current)["sources"][0]["passage_id"] == passage
