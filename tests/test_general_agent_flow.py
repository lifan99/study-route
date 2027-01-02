"""Exercise normal activity submissions and their durable receipts on the production route."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from chat_activity_client import answer_wait, chat_client, continue_after_restart
from e2e.general_tools_fixture import (
    BODY,
    BOOK,
    CONFLICT,
    NAME,
    RESULT,
    SUMMARY,
    fixed_model,
    pages,
    seed,
)
from library_fixture import put_selection
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_chat_clarifications import clarify, request
from test_chat_read_tools import Directory, definition, request_tool
from test_chat_tool_planning import ModelScript, answer_plan
from test_chat_web_sources import spec
from test_group_execution import charges, rows
from test_group_execution import plan as stored_plan
from test_library_revocation import search, setup_library
from test_mixed_evidence import history
from test_public_search import PROMPT, mode
from test_tool_effects import choice
from test_tool_waits import ask, reply
from test_web_fetch import IP, OFFICIAL, RELATED
from test_workspace_files import base, endpoint, item
from test_workspace_writes import upload

from study_route.db import connect
from study_route.materials import library
from study_route.tools import ToolResult


def select(c, url, lid):
    put_selection(
        c,
        url + "/chat-library-selection/private-chat",
        json={"mode": "selected", "library_ids": [lid]},
    ).raise_for_status()
    mode(c, "public")


def test_production_chat_roundtrip(tmp_path):
    pid, lid, doc = seed(tmp_path)
    script, transport, queries = fixed_model(), pages(), []
    body = spec("compare", PROMPT, tools=["materials"])
    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        web=lambda q: queries.append(q) or [SUMMARY],
        chat_web_transport=transport,
    ) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), body)
        result = observed(c, run, "completed")
        tid = run.split("/")[-1]
        message = history(c, base(pid))
        assert message["engine"] == 2 and message["id"] == tid
        assert message["text"] == "文件已保存。\n" + RESULT
        assert script.stages == ["decide"] * 7 + ["verify"]
        assert all(p["tool_protocol"] == 4 for p in script.packets)
        # The planning instructions must permit authorized workspace file quotes
        # alongside textbook citations and their distinct versioned identities.
        plan = script.requests[0]["messages"][0]["content"]
        assert "只有 passages 可作为本地引文" not in plan
        assert "file_id" in plan and "version" in plan and "offset" in plan
        url = f"/api/v2/projects/{pid}/turns/{tid}/calls"
        calls = c.get(url).raise_for_status().json()["calls"]
        assert [r["max_tokens"] for r in calls if r["max_tokens"]] == [4000] * 6 + [8000, 16000]
        assert sum(r["max_tokens"] for r in calls) == 48000
        assert queries == ["FastAPI"] and transport.sent == [(OFFICIAL, IP), (RELATED, IP)]
        assert [r["tool"] for r in script.packets[6]["tool_results"]] == [
            "update_plan",
            "search_materials",
            "search_web_summaries",
            "web_fetch",
            "web_fetch",
            "write_file",
        ]
        (book,) = message["sources"]
        (site,) = message["web_sources"]
        assert (book["page"], book["material_id"], book["version"]) == (
            42,
            doc.material_id,
            doc.version,
        )
        assert (site["kind"], site["url"], site["web_id"]) == ("page", RELATED, "page-3")
        (saved,) = result["chat_runtime"]["effects"]
        assert (saved["target"], saved["operation"], saved["version"]) == (NAME, "create", 1)
        mode(c, "off")
        text = c.get(item(pid, saved["file_id"]) + "?download=true").raise_for_status().text
        assert text.partition("\n\n参考出处 · 保存于 ")[0] == RESULT
        for field in (
            BOOK,
            BODY,
            "database.pdf",
            "第 42 页",
            doc.version,
            "已读正文",
            RELATED,
        ):
            assert field in text
        assert OFFICIAL not in text
        assert submit(c, base(pid), body) == run
        assert c.get(base(pid) + "/runs/activity/receipts/compare").json()["run_id"] == tid
        assert len(c.get(endpoint(pid)).json()["files"]) == 1
        assert len(script.stages) == 8 and len(transport.sent) == 2 and len(queries) == 1


def test_clarification_and_rejected_overwrite_survive_restart(tmp_path):
    pid, lid, doc = seed(tmp_path)
    script, transport, queries = fixed_model(), pages(), []

    def client():
        return chat_client(
            tmp_path,
            base(pid),
            script=script,
            web=lambda q: queries.append(q) or [SUMMARY],
            chat_web_transport=transport,
        )

    with client() as c:
        select(c, base(pid), lid)
        fid = upload(c, pid, NAME).raise_for_status().json()["file_id"]
        run = submit(c, base(pid), spec("reject", CONFLICT))
        first = observed(c, run, "waiting")["chat_runtime"]["pending"]
    with client() as c:
        continue_after_restart(c, base(pid), run=run)
        cmd = reply(first, options=("a",), text="")
        old = c.post(run + "/tool-response", json=cmd).raise_for_status().json()
        second = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert second["preview"]["operation"] == "overwrite"
        assert first["wait_id"] != second["wait_id"]
    with client() as c:
        assert c.post(run + "/tool-response", json=cmd).raise_for_status().json() == old
        continue_after_restart(c, base(pid), run=run)
        c.post(run + "/tool-response", json=choice(second, "reject")).raise_for_status()
        assert not observed(c, run, "completed")["chat_runtime"].get("effects")
        assert c.get(item(pid, fid)).text == "local"
        message = history(c, base(pid))
        assert message["text"] == "按你的选择取消了保存，原件未变。\n" + RESULT
        (book,) = message["sources"]
        (site,) = message["web_sources"]
        assert (book["page"], book["material_id"], book["version"]) == (
            42,
            doc.material_id,
            doc.version,
        )
        assert (site["kind"], site["url"]) == ("page", OFFICIAL)
        assert queries == ["FastAPI"] and transport.sent == [(OFFICIAL, IP)]
        assert script.stages == ["decide"] * 6 + ["verify"]


def test_simple_chat_without_sources_or_plan(tmp_path):
    pid, _, _ = seed(tmp_path)
    script = ModelScript(answer_plan, answer=lambda p: dict(text="普通回答。", citations=[]))
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("normal", "你好", web_requested=False))
        state = observed(c, run, "completed")
        assert not (state.get("chat_runtime") or {}).get("plan")
        assert history(c, base(pid))["text"] == "普通回答。"
        assert script.stages == ["decide"]
        assert {"ask_user", "update_plan"} <= {tool["name"] for tool in script.packets[0]["tools"]}
        assert (
            script.packets[0]["selected_materials"] == 0 and script.packets[0]["tool_protocol"] == 4
        )


def test_old_receipt_never_redispatched(tmp_path):
    pid, _, doc = setup_library(tmp_path)
    prior = spec("old", "旧教材 PRIVATE", tools=["materials"])

    def legacy_plan(packet, script):
        return (
            clarify(packet, script)
            if packet["prompt"] == request()["prompt"]
            else search(packet, script)
        )

    with chat_client(tmp_path, base(pid), script=ModelScript(legacy_plan)) as c:
        old = submit(c, base(pid), prior)
        observed(c, old, "completed")
        original = history(c, base(pid))
        assert original["sources"][0]["material_id"] == doc.material_id
        answered = submit(c, base(pid), request("answered"))
        accepted = observed(c, answered, "waiting")["chat_runtime"]["pending"]
        old_receipt = answer_wait(c, answered, "第一版", card=accepted).raise_for_status().json()
        observed(c, answered, "completed")
        waiting = submit(c, base(pid), request())
        wait = observed(c, waiting, "waiting")
    from test_chat_tool_planning import counting_gateway
    from test_tool_scope import mark_historical

    mark_historical(
        tmp_path,
        pid,
        counting_gateway(pid, [], None, {}),
        3,
        *(run.split("/")[-1] for run in [old, answered, waiting]),
    )
    fresh = ModelScript(answer_plan)
    with chat_client(tmp_path, base(pid), script=fresh) as c:
        assert submit(c, base(pid), prior) == old
        assert history(c, base(pid))["text"] == original["text"]
        assert history(c, base(pid))["sources"] == original["sources"]
        receipt = answer_wait(c, answered, "第一版", card=accepted).raise_for_status().json()
        assert receipt == old_receipt and receipt["run_id"] == answered.split("/")[-1]
        assert c.get(answered).json()["state"] == "completed"
        stale = c.post(
            waiting + "/answer", json={"after": wait["last_seq"], "answer": "保存为旧文件.md"}
        )
        assert stale.status_code == 409 and "原问题卡" in stale.json()["detail"]
        stale_card = answer_wait(
            c, waiting, "保存为旧文件.md", card=wait["chat_runtime"]["pending"]
        )
        assert stale_card.status_code == 409
        status = c.get(waiting).raise_for_status().json()
        assert status["reason"] == "capability_changed" and status["last_seq"] == wait["last_seq"]
        assert status["chat_runtime"]["allowed_actions"] == ["cancel"]
        snapshot = (
            c.get(
                waiting.replace("/api/projects/", "/api/v2/projects/").replace(
                    "/runs/activity/", "/turns/"
                )
            )
            .raise_for_status()
            .json()
        )
        assert snapshot["reason"] == "capability_changed" and snapshot["allowed_actions"] == [
            "cancel"
        ]
        assert not fresh.packets and not c.get(endpoint(pid)).json()["files"]
        c.post(waiting + "/cancel").raise_for_status()
        observed(c, submit(c, base(pid), spec("fresh", "你好")), "completed")
        assert "PRIVATE" not in str(fresh.packets) and fresh.stages == ["decide"]


@pytest.mark.parametrize("finish", ["resume", "revoke", "cancel"])
def test_probe_tool_does_not_special_case_chat(tmp_path, finish):
    pid, lid, doc = setup_library(tmp_path)
    starts = []

    def execute(bound, execution):
        def inspect(db, pid, editions, passage):
            starts.append(dict(editions))
            return {"information": library.file_page(db, editions, "", 0), "refs": []}

        saved = execution.read_tool(bound.slot, inspect)
        return ToolResult("read", information=saved["information"])

    probe = replace(
        definition("inspect_titles", Directory, execute, "查询当前选书"),
        visible=lambda view: view.has_library,
    )
    steps = iter([request_tool(probe.name), ask(), None])
    script = ModelScript(lambda *_: next(steps))
    options = dict(script=script, chat_tool_definitions=(probe,))
    with chat_client(tmp_path, base(pid), **options) as c:
        run = submit(c, base(pid), spec("probe", "使用当前选书"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert probe.name in [t["name"] for t in script.packets[0]["tools"]]
        assert "private33.txt" in str(script.packets[-1]) and "private33.txt" not in c.get(run).text
        assert starts == [{doc.material_id: doc.version}]
    script.packets.clear()
    with chat_client(tmp_path, base(pid), **options) as c:
        if finish == "cancel":
            c.post(run + "/cancel").raise_for_status()
        if finish == "revoke":
            selection = base(pid) + "/chat-library-selection/private-chat"
            put_selection(c, selection, json={"mode": "none", "library_ids": []}).raise_for_status()
            put_selection(
                c, selection, json={"mode": "selected", "library_ids": [lid]}
            ).raise_for_status()
        if finish == "resume":
            continue_after_restart(c, base(pid), run=run)
        res = c.post(run + "/tool-response", json=reply(card))
        if finish == "resume":
            res.raise_for_status()
            observed(c, run, "completed")
            assert script.stages == ["decide"] * 3
        else:
            assert res.status_code == 409 and not script.packets
        assert len(starts) == 1
        with closing(connect(tmp_path)) as db:
            calls = db.execute(
                "SELECT step,state FROM runtime_calls WHERE step LIKE 'read.%'"
            ).fetchall()
            assert [tuple(row) for row in calls] == [("read.1", "completed")]


def test_preswitch_restart_uses_the_assembled_route(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    script = ModelScript(search)
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("old", "旧教材"))
        observed(c, run, "completed")
        record = history(c, base(pid))
        assert record["sources"]
    with chat_client(tmp_path, base(pid), script=script) as c:
        assert history(c, base(pid))["sources"] == record["sources"]


@pytest.mark.parametrize(
    ("body", "valid"),
    [
        ("教材建议复用连接池中的连接[1]。官网正文建议每个请求使用一个会话[2]。", True),
        ("教材建议复用连接池中的连接[1]。官网正文建议每个请求使用2个会话[2]。", False),
        ("教材建议复用连接池中的连接[1]。官网正文建议每个请求使用两个会话[2]。", False),
        ("教材建议复用连接池中的连接[1]。官网正文建议请求 req-2 使用一个会话[2]。", True),
        ("教材建议复用连接池中的连接。[1] 官网正文建议每个请求使用一个会话。[2]", True),
        ("教材建议复用连接池中的连接[2]。官网正文建议每个请求使用一个会话[1]。", False),
        ("教材建议不要复用连接池中的连接[1]。官网正文建议每个请求使用一个会话[2]。", False),
        ("教材建议每个请求使用一个会话[1]。官网正文建议复用连接池中的连接[2]。", False),
        (
            "教材写道“Use one session per request.”[1]。官网正文写道“Reuse connections in a pool.”[2]。",
            False,
        ),
        ("教材建议复用连接池中的连接[1]。官网正文建议每个请求使用一个会话[3]。", False),
        ("教材建议复用连接池中的连接[0]。", False),
        ("教材建议复用连接池中的连接[1]，官网正文建议每个请求使用一个会话[1]。", False),
    ],
)
def test_file_claims_are_checked_before_commit_and_within_budget(tmp_path, body, valid):
    from e2e.general_tools_fixture import plan

    pid, lid, _ = seed(tmp_path)
    script = fixed_model()

    def choose(packet):
        choice = plan(packet)
        if choice.get("finish_reason") == "tool_calls":
            function = choice["message"]["tool_calls"][0]["function"]
            if function["name"] == "write_file":
                function["arguments"] = json.dumps(
                    json.loads(function["arguments"]) | {"content": body}
                )
        return choice

    script.respond = choose
    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        web=lambda q: [SUMMARY],
        chat_web_transport=pages(),
    ) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), spec("claim", PROMPT, tools=["materials"]))
        state = observed(c, run, "completed")
        if valid:
            receipt = state["chat_runtime"]["effects"][0]
            saved = c.get(item(pid, receipt["file_id"])).raise_for_status().text
            assert body in saved and "[1] 《database.pdf》" in saved and "[2] FastAPI" in saved
            assert script.stages == ["decide"] * 7 + ["verify"]
        else:
            assert state["reason"] == "partial"
            assert "未保存" in output(c, run)["text"]
            assert not state["chat_runtime"].get("effects")
            assert not c.get(endpoint(pid)).json()["files"]
            assert not rows(tmp_path, "SELECT effect_id FROM runtime_effects")
            assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")
            # Six decisions had tools. The answer-only request cannot retry the
            # refused write or consume a correction allowance.
            (blocked,) = stored_plan(tmp_path, 5)["items"]
            assert blocked["tool"] == "write_file" and blocked["blocked"] == "invalid_draft"
            assert [bool(r.get("tools")) for r in script.requests] == [True] * 6 + [False]
            assert not script.packets[-1].get("tool_feedback")
            assert not charges(tmp_path)


def test_new_write_in_answer_only_turn_is_rejected(tmp_path):
    from e2e.general_tools_fixture import plan

    pid, lid, _ = seed(tmp_path)
    script = fixed_model()

    def choose(packet):
        if not packet["tools"]:
            return call("unexpected", "write_file", operation="create", path=NAME, content="重试")
        proposal = plan(packet)
        fn = proposal["message"]["tool_calls"][0]["function"]
        if fn["name"] == "write_file":
            fn["arguments"] = json.dumps(json.loads(fn["arguments"]) | {"content": "错误来源[9]。"})
        return proposal

    script.respond = choose
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda q: [SUMMARY], chat_web_transport=pages()
    ) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), spec("retry", PROMPT, tools=["materials"]))
        assert observed(c, run, "failed")["reason"] == "model_output_invalid"
        assert not script.requests[-1].get("tools")
        assert not charges(tmp_path)
        assert not rows(tmp_path, "SELECT effect_id FROM runtime_effects")
        assert not c.get(endpoint(pid)).json()["files"]
