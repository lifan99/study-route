"""Protocol 4 through the real activities endpoint, worker, ledger and synthetic HTTP."""

import json
from contextlib import closing

import pytest
from chat_activity_client import chat_client
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_native_protocol import choice, proposal
from test_workspace_files import base

from study_route.db import connect


def call(cid, name, /, **args):
    return choice(proposal(call_id=cid, name=name, arguments=json.dumps(args, ensure_ascii=False)))


def answer(content):
    if isinstance(content, dict):
        content = json.dumps(content, ensure_ascii=False)
    return choice(finish="stop", content=content)


def facts(request):
    return json.loads(request["messages"][1]["content"])


def search(doc):
    return spec(
        "lookup",
        "根据资料回答链表的定义",
        tools=["materials"],
        material_ids=[doc["id"]],
        editions={doc["id"]: doc["version"]},
    )


def test_adapt_after_empty_then_stop(tmp_path):
    pid, doc, _ = setup(tmp_path)
    script = NativeScript(
        [call("a", "search_materials", query="链表"), call("b", "search_materials", query="单链表")]
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        run = submit(c, base(pid), search(doc))
        observed(c, run, "completed")
        tid = run.rsplit("/", 1)[1]
    first, second = script.requests
    assert "search_materials" in [f["function"]["name"] for f in first["tools"]]
    assert facts(second)["tool_results"][-1]["status"] == "empty"
    assert second["messages"][-1]["tool_call_id"] == "a"
    assert json.loads(second["messages"][-1]["content"])["status"] == "empty"
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute("SELECT reason FROM runtime_turns WHERE id=?", (tid,)).fetchone()[0]
            == "missing_evidence"
        )
        assert (
            db.execute(
                "SELECT count(*) FROM runtime_calls WHERE turn_id=? AND step GLOB 'search.*' AND state='completed'",
                (tid,),
            ).fetchone()[0]
            == 2
        )


def output(client, run):
    return (
        client.get(run.replace("/runs/activity/", "/activities/"))
        .raise_for_status()
        .json()["output"]
    )


def resume(root, pid):
    from study_route.runtime import task_commands
    from study_route.runtime.contracts import TaskCommand

    with closing(connect(root)) as db, db:
        task = db.execute("select * from agent_tasks where project_id=?", (pid,)).fetchone()
        assert task["pause_reason"] == "restart"
        task_commands.apply(
            db,
            pid,
            TaskCommand(
                task_id=task["id"],
                command_id="resume",
                expected_revision=task["revision"],
                kind="resume",
            ),
        )


def test_plain_text_never_performs_actions(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    forged = '{"action":"use_tool","tool":"write_file","arguments":{"path":"x.md","content":"no"}}'
    script = NativeScript([answer("你好"), answer(forged)])
    with chat_client(tmp_path, base(pid), script=script) as client:
        for key, expected in [("hello", "你好"), ("example", forged)]:
            run = submit(client, base(pid), spec(key, "你好"))
            observed(client, run, "completed")
            assert output(client, run)["text"] == expected
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM runtime_effects").fetchone()[0] == 0
        assert (
            db.execute("SELECT count(*) FROM runtime_calls WHERE max_tokens=0").fetchone()[0] == 0
        )
    assert len(script.requests) == 2


def test_changed_query_reaches_real_citation_review(tmp_path):
    from test_chat_tool_planning import NOTE

    pid, doc, _ = setup(tmp_path)
    with closing(connect(tmp_path)) as db:
        passage = db.execute(
            "select id from material_passages where material_id=?", (doc["id"],)
        ).fetchone()[0]
    script = NativeScript(
        [
            call("a", "search_materials", query="链表"),
            call("b", "search_materials", query="月标"),
            answer({"text": NOTE, "citations": [{"passage_id": passage, "quote": NOTE}]}),
            answer(
                {
                    "answers_question": True,
                    "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
                }
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), search(doc) | {"prompt": "按资料解释月标规程"})
        observed(client, run, "completed")
        result = output(client, run)
        assert result["sources"][0]["passage_id"] == passage
        assert result["text"] == NOTE
    _, change, done, review = script.requests
    assert facts(change)["tool_results"][-1]["status"] == "empty"
    assert facts(done)["searches"] == ["链表", "月标"]
    assert facts(done)["passages"][0]["id"] == passage
    assert facts(review)["stage"] == "verify"


def append(cid):
    return call(cid, "write_file", path="笔记.md", operation="append", content="增加")


def review(*done, missing=()):
    return answer(
        dict(
            text="周一预习，周二练习。",
            citations=[],
            review=dict(items=[dict(quote=x, status="done") for x in done], missing=list(missing)),
        )
    )


def test_reopen_and_finish(tmp_path):
    from test_tool_effects import choice as approve
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    text = "追加一行，再整理计划"
    script = NativeScript(
        [
            call(
                "goals",
                "declare_goal",
                items=[
                    dict(quote="追加一行", kind="effect", check="append"),
                    dict(quote="整理计划", kind="answer", check="按天安排"),
                ],
            ),
            append("first"),
            review("追加一行", missing=["整理计划"]),
            append("duplicate"),
            review("追加一行", "整理计划"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("write", text))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "append"
    with chat_client(tmp_path, base(pid), script=script) as client:
        assert client.get(run).json()["chat_runtime"]["pending"] == card
        assert client.post(run + "/tool-response", json=approve(card)).status_code == 409
        resume(tmp_path, pid)
        client.post(run + "/tool-response", json=approve(card)).raise_for_status()
        page = observed(client, run, "completed")
        assert len(page["chat_runtime"]["effects"]) == 1
        assert client.get(item(pid, fid, 2)).raise_for_status().text.count("增加") == 1
        assert "周二" in output(client, run)["text"]
    _, second, after, missing, last = script.requests
    assert [m["role"] for m in second["messages"]] == ["system", "user", "assistant", "tool"]
    assert len(after["messages"]) == 2
    assert facts(after)["tool_results"][-1]["status"] == "applied"
    assert facts(missing)["missing"] == ["整理计划"]
    assert facts(last)["missing"] == ["整理计划"]
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM runtime_effects").fetchone()[0] == 1


def test_clarification_does_not_authorize_a_write(tmp_path):
    from test_tool_waits import ask, reply
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    script = NativeScript([call("q", "ask_user", **ask()["arguments"]), append("new")])
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("talk", "先问我"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(
            run + "/tool-response", json=reply(card, text="请追加到笔记.md")
        ).raise_for_status()
        second = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert second["preview"]["kind"] == "preview"
        assert len(script.requests[1]["messages"]) == 2
        assert "请追加到笔记.md" in str(facts(script.requests[1]))
        assert client.get(item(pid, fid, 2)).status_code == 404
        client.post(run + "/cancel").raise_for_status()


def test_manual_cancellation(tmp_path):
    from threading import Event

    entered, release = Event(), Event()

    class Interrupted(NativeScript):
        def __call__(self, request):
            result = super().__call__(request)
            entered.set()
            assert release.wait(10)
            return result

    pid, _, _ = setup(tmp_path, None)
    script = Interrupted(
        [call("late", "write_file", operation="create", path="笔记.md", content="late")]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("stop", "保存为笔记.md"))
        try:
            assert entered.wait(5)
            client.post(run + "/cancel").raise_for_status()
        finally:
            release.set()
        observed(client, run, "canceled")
    assert len(script.requests) == 1
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM runtime_effects").fetchone()[0] == 0
        assert db.execute("SELECT state FROM runtime_call_attempts").fetchone()[0] == "settled"


def test_call_id_reused_across_turns(tmp_path):
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "内容")
    script = NativeScript(
        [
            call("id", "list_files"),
            call("id", "write_file", operation="delete", path="笔记.md"),
            answer("只有一份文件。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("reuse", "列出文件"))
        page = observed(client, run, "completed")
        assert page["usage"]["total_tokens"] == 54
        assert facts(script.requests[-1])["blocked"] == "proposal_format"
        assert len(script.requests[-1]["messages"]) == 2
        assert client.get(item(pid, fid)).text == "内容"
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute("select count(*) from runtime_calls where step glob 'read.*'").fetchone()[0]
            == 1
        )
        assert db.execute("select count(*) from runtime_effects").fetchone()[0] == 0


def test_only_current_grants(tmp_path):
    from test_workspace_files import seed, set_access

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, "hidden-name.md", "hidden-text")
    script = NativeScript([answer("你好")])
    with chat_client(tmp_path, base(pid), script=script) as client:
        set_access(client, pid, False)
        run = submit(client, base(pid), spec("no-files", "你好"))
        observed(client, run, "completed")
        assert not output(client, run).get("file_sources")
    assert "hidden-name.md" not in str(script.requests)
    assert "read_file" not in str(script.requests)


def test_plan_changes_only_presentation(tmp_path):
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    script = NativeScript(
        [
            call("steps", "update_plan", steps=["列出文件", "回答"]),
            call("list", "list_files"),
            answer("一份文件。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("plan", "列出文件"))
        page = observed(client, run, "completed")
        assert [s["status"] for s in page["chat_runtime"]["plan"]["steps"]] == [
            "completed",
            "completed",
        ]
    assert facts(script.requests[2])["items"] == []


def test_replaced_file_forgets_stale_parameters_and_questions(tmp_path):
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "旧正文")
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            append("write"),
            review("请追加到笔记.md"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("read-write", "请追加到笔记.md"))
        observed(client, run, "completed")
        assert client.get(item(pid, fid, 2)).text.count("增加") == 1
        assert not output(client, run).get("file_sources")
    first, write, after = script.requests
    assert "旧正文" in str(write)
    assert len(after["messages"]) == 2
    assert "旧正文" not in str(after)
    assert "增加" not in str(after)


def test_unknown_bill_stops_before_local_effect(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    script = NativeScript(
        [
            {
                "choices": [
                    call("write", "write_file", path="笔记.md", operation="create", content="later")
                ]
            }
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("bill", "请保存为笔记.md"))
        observed(client, run, "interrupted")
    with closing(connect(tmp_path)) as db:
        assert db.execute("select count(*) from runtime_effects").fetchone()[0] == 0
        assert (
            db.execute("select phase from runtime_turns where capability='chat'").fetchone()[0]
            == "reconciliation_required"
        )


def test_unsupported_route_is_text_only(tmp_path):
    from dataclasses import replace

    from test_chat_tool_planning import scripted_model

    pid, _, _ = setup(tmp_path, None)
    script = NativeScript([answer("你好")])
    gate = replace(scripted_model(script), config_revision="untested")
    with chat_client(
        tmp_path, base(pid), script=script, gateway_options=dict(model=gate)
    ) as client:
        observed(client, submit(client, base(pid), spec("hello", "你好")), "completed")
        from test_task_api import command, listing

        url = base(pid)
        run = submit(client, url, spec("job", "请保存为笔记.md"))
        observed(client, run, "interrupted")
        task = next(t for t in listing(client, url) if t["current_turn_id"] == run.split("/")[-1])
        assert task["pause_reason"] == "waiting_model" and "resume" not in task["allowed"]
        assert command(client, url, task, "resume").status_code == 409
    assert len(script.requests) == 1 and "tools" not in script.requests[0]
    supported = NativeScript(
        [
            call("write", "write_file", path="笔记.md", operation="create", content="内容"),
            review("请保存为笔记.md"),
        ]
    )
    with chat_client(tmp_path, url, script=supported) as client:
        resumed = next(t for t in listing(client, url) if t["task_id"] == task["task_id"])
        assert "resume" in resumed["allowed"] and resumed["pause_reason"] == "waiting_model"
        assert command(client, url, resumed, "resume").status_code == 409
        revision = client.get(url + "/chat-recipient").json()["revision"]
        result = (
            command(
                client,
                url,
                resumed,
                "resume",
                recipient_revision=revision,
                selection={"mode": "inherit", "digest": resumed["scope_digest"], "memory": True},
            )
            .raise_for_status()
            .json()
        )
        assert result["task_id"] == task["task_id"]
        observed(client, url + "/runs/activity/" + result["current_turn_id"], "completed")
        assert len(supported.requests) == 2


def test_repeat_partial_then_full_window_has_real_coverage(tmp_path):
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "标题.md", "唯一证据。")
    script = NativeScript(
        [
            call(
                "goal",
                "declare_goal",
                items=[dict(quote="标题.md", kind="file_slice", check="标题.md")],
            ),
            call("peek", "read_file", file_id=fid, version=1, limit=2),
            call("read", "read_file", file_id=fid, version=1, limit=8),
            answer(
                dict(
                    text="唯一证据。",
                    citations=[dict(file_id=fid, version=1, offset=0, quote="唯一证据。")],
                    review=dict(items=[dict(quote="标题.md", status="done")], missing=[]),
                )
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("coverage", "读完标题.md"))
        page = observed(client, run, "completed")
        assert not page.get("reason")
        assert output(client, run)["file_sources"][0]["file_id"] == fid
    assert facts(script.requests[-1])["stage"] == "verify"


def test_segment_reuses_effect_and_fences_task_ids(tmp_path):
    from dataclasses import replace

    from test_workspace_files import item, seed

    from study_route.runtime import task_budget
    from study_route.runtime.tool_budget import CHAT_LIMITS

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    script = NativeScript(
        [append("once"), call("next", "list_files"), append("again"), review("请追加到笔记.md")]
    )
    config = dict(script=script, gateway_options=dict(max_model_calls=3))
    with chat_client(tmp_path, base(pid), start_worker=False, **config) as client:
        run = submit(client, base(pid), spec("segments", "请追加到笔记.md"))
    tid = run.rsplit("/", 1)[1]
    with closing(connect(tmp_path)) as db, db:
        task_id = db.execute(
            "select id from agent_tasks where current_turn_id=?", (tid,)
        ).fetchone()[0]
        task_budget.configure(db, task_id, replace(CHAT_LIMITS, max_model_calls=6))
    with chat_client(tmp_path, base(pid), **config) as client:
        resume(tmp_path, pid)
        assert observed(client, run, "completed")["reason"] == "continued"
        with closing(connect(tmp_path)) as db:
            next_id = db.execute(
                "select current_turn_id from agent_tasks where id=?", (task_id,)
            ).fetchone()[0]
        assert next_id != tid
        latest = run.replace(tid, next_id)
        page = observed(client, latest, "completed")
        assert not page.get("reason")
        assert len(page["chat_runtime"]["effects"]) == 1
        assert "周二" in output(client, latest)["text"]
        assert client.get(item(pid, fid, 2)).text.count("增加") == 1
        assert submit(client, base(pid), spec("segments", "请追加到笔记.md")) == run
    with closing(connect(tmp_path)) as db:
        assert db.execute("select count(*) from runtime_effects").fetchone()[0] == 1
        assert db.execute("select count(*) from agent_task_segments").fetchone()[0] == 1
        assert task_budget.remaining(db, task_id).max_model_calls == 2
    assert len(script.requests[2]["messages"]) == 2
    assert any(f["status"] == "applied" for f in facts(script.requests[2])["verified"])


def test_detached_worker_cannot_bypass_expired_dispatcher_lease(tmp_path):
    from test_task_queue import submit as enqueue
    from test_task_queue import worker

    pid, _, _ = setup(tmp_path, None)
    old = worker(tmp_path, pid)
    old.start_instance()
    tid = enqueue(old, pid, "hello")
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE agent_instances SET lease_until=0")
    detached = worker(tmp_path, pid)
    try:
        assert detached.claim() is None
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT pause_reason FROM agent_tasks WHERE current_turn_id=?", (tid,)
                ).fetchone()[0]
                == "restart"
            )
    finally:
        old.stop_instance()
        detached.stop_instance()


def test_reread_does_not_repeat_retired_search_input(tmp_path):
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "旧正文")
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            call("query", "search_files", query="旧正文"),
            append("write"),
            review("请追加到笔记.md"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("replace", "请追加到笔记.md"))
        observed(client, run, "completed")
    assert "旧正文" not in str(script.requests[-1])
    assert not any("旧正文" in str(m) for m in script.requests[-1]["messages"])


def test_bounded_search_always_reserves_answer_and_verification(tmp_path):
    from test_chat_tool_planning import NOTE

    pid, doc, _ = setup(tmp_path)
    with closing(connect(tmp_path)) as db:
        passage = db.execute(
            "select id from material_passages where material_id=?", (doc["id"],)
        ).fetchone()[0]
    script = NativeScript(
        [
            call("a", "search_materials", query="月标"),
            answer({"text": NOTE, "citations": [{"passage_id": passage, "quote": NOTE}]}),
            answer(
                {
                    "answers_question": True,
                    "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
                }
            ),
        ]
    )
    with chat_client(
        tmp_path,
        base(pid),
        [doc["id"]],
        script=script,
        gateway_options={"max_model_calls": 3, "turn_output_tokens": 60},
    ) as client:
        run = submit(client, base(pid), search(doc) | {"prompt": "按资料解释月标规程"})
        observed(client, run, "completed")
        assert output(client, run)["sources"][0]["passage_id"] == passage
    assert [r["max_tokens"] for r in script.requests] == [20, 20, 20]
    assert "tools" not in script.requests[1]


def test_separate_user_goal_can_repeat_an_append(tmp_path):
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    script = NativeScript([append("same"), review("请追加到笔记.md")] * 2)
    with chat_client(tmp_path, base(pid), script=script) as client:
        for key in ("one", "two"):
            observed(client, submit(client, base(pid), spec(key, "请追加到笔记.md")), "completed")
        assert client.get(item(pid, fid, 3)).text.count("增加") == 2


def test_declared_missing_goals_block_fabricated_completion(tmp_path):
    from test_goal_delivery import APPEND, PLAN
    from test_tool_effects import choice as approve
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, "笔记.md", "开始")
    script = NativeScript(
        [
            call("goals", "declare_goal", items=[APPEND, PLAN]),
            append("save"),
            review("追加一行"),
            review("追加一行"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("partial", "追加一行，再整理计划"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=approve(card)).raise_for_status()
        observed(client, run, "completed")
        assert "周二" not in output(client, run)["text"]
    assert facts(script.requests[-1])["missing"] == ["整理计划"]
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute(
                "SELECT reason FROM runtime_turns WHERE id=?", (run.rsplit("/", 1)[1],)
            ).fetchone()[0]
            == "partial"
        )


def test_reused_id_after_reopening_never_pairs_an_approval(tmp_path):
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    script = NativeScript(
        [
            call("id", "ask_user", **ask()["arguments"]),
            call("id", "write_file", operation="create", path="笔记.md", content="不能执行"),
            call("id", "write_file", operation="create", path="笔记.md", content="也不能执行"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("duplicate", "保存为笔记.md"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
    with chat_client(tmp_path, base(pid), script=script) as client:
        resume(tmp_path, pid)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        page = observed(client, run, "completed")
        assert page["reason"] == "partial" and page["usage"]["total_tokens"] == 54
        assert facts(script.requests[-1])["blocked"] == "proposal_format"
    assert len(script.requests[-1]["messages"]) == 2
    with closing(connect(tmp_path)) as db:
        assert db.execute("select count(*) from runtime_effects").fetchone()[0] == 0


def test_summary_grant_cites_only_the_reviewed_excerpt(tmp_path):
    from test_chat_tool_planning import set_web
    from test_chat_web_sources import LINK, PROMPT, QUOTE, ROW

    pid, _, _ = setup(tmp_path, None)
    requests = []
    script = NativeScript(
        [
            call("summary", "search_web_summaries", query="North Quay"),
            answer(dict(text=QUOTE, citations=[dict(web_id="web-1", quote=QUOTE)])),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda query: requests.append(query) or [ROW]
    ) as client:
        set_web(client, True)
        run = submit(client, base(pid), spec("summary", PROMPT, tools=["web"]))
        observed(client, run, "completed")
        source = output(client, run)["external_sources"][0]
        assert (source["url"], source["kind"], source["quote"]) == (LINK, "summary", QUOTE)
    assert requests == ["North Quay"]
    assert facts(script.requests[-1])["stage"] == "verify"


def test_scope_shrink_after_send_stops_new_calls_and_publication(tmp_path):
    from threading import Event

    from test_workspace_files import seed, set_access

    entered, release = Event(), Event()

    class Blocked(NativeScript):
        def __call__(self, request):
            result = super().__call__(request)
            if len(self.requests) == 2:
                entered.set()
                assert release.wait(10)
            return result

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "private.md", "旧内容。")
    script = Blocked(
        [
            call("read", "read_file", file_id=fid, version=1),
            answer(
                dict(
                    text="旧内容。",
                    citations=[dict(file_id=fid, version=1, offset=0, quote="旧内容。")],
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("scope", "请读文件"))
        try:
            assert entered.wait(5)
            set_access(client, pid, False)
        finally:
            release.set()
        observed(client, run, "interrupted")
    assert len(script.requests) == 2
    with closing(connect(tmp_path)) as db:
        row = db.execute(
            "SELECT result,file_sources FROM runtime_turns WHERE id=?", (run.rsplit("/", 1)[1],)
        ).fetchone()
        assert row["result"] is None and json.loads(row["file_sources"]) == []
        assert (
            db.execute("SELECT count(*) FROM runtime_call_attempts WHERE state='held'").fetchone()[
                0
            ]
            == 0
        )


def test_official_reasoning_is_only_in_the_ephemeral_pair(tmp_path):
    from test_native_gateway import route
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    thought = "SYNTHETIC-THOUGHT"
    script = NativeScript(
        [
            choice(proposal(call_id="r", name="list_files"), reasoning_content=thought),
            answer("目录中只有一份文件。"),
        ]
    )
    with chat_client(
        tmp_path, base(pid), script=script, gateway_options={"model": route(script, official=True)}
    ) as client:
        run = submit(client, base(pid), spec("thinking", "请列出文件"))
        observed(client, run, "completed")
    assistant, tool = script.requests[1]["messages"][-2:]
    assert assistant["reasoning_content"] == thought
    assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"] == "r"
    with closing(connect(tmp_path)) as db:
        assert all(thought not in line for line in db.iterdump())


def test_review_wait_uses_tool_and_consumes_the_users_own_reply(tmp_path):
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    script = NativeScript(
        [
            answer(
                dict(
                    text="需要澄清。",
                    citations=[],
                    review=dict(items=[dict(quote="教材", status="wait")], missing=[]),
                )
            ),
            call("ask", "ask_user", **ask()["arguments"]),
            answer("从第一章开始。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("wait", "帮我选择教材"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        observed(client, run, "completed")
        assert output(client, run)["text"] == "从第一章开始。"
    assert "先讲第一章" in str(facts(script.requests[-1]))


def test_amend_abandons_old_declaration_pending_write_and_approval(tmp_path):
    from threading import Event

    from test_goal_delivery import APPEND, PLAN
    from test_tool_effects import choice as approve
    from test_workspace_files import item, seed

    from study_route.runtime import task_commands
    from study_route.runtime.contracts import TaskCommand

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    sent = Event()

    class Edited(NativeScript):
        def __call__(self, request):
            result = super().__call__(request)
            if len(self.requests) == 3:
                sent.set()
            return result

    script = Edited(
        [
            call("goals", "declare_goal", items=[APPEND, PLAN]),
            append("pending"),
            answer("只整理计划。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("edit", "追加一行，再整理计划"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        with closing(connect(tmp_path)) as db, db:
            task = db.execute("SELECT * FROM agent_tasks WHERE project_id=?", (pid,)).fetchone()
            task_commands.apply(
                db,
                pid,
                TaskCommand(
                    task_id=task["id"],
                    expected_revision=task["revision"],
                    command_id="change",
                    kind="amend",
                    text="请只整理计划",
                ),
            )
        assert sent.wait(5), client.get(run).json()
        observed(client, run, "completed")
        assert client.post(run + "/tool-response", json=approve(card)).status_code == 409
        assert output(client, run)["text"] == "只整理计划。"
        assert client.get(item(pid, fid, 2)).status_code == 404
    updated = facts(script.requests[2])
    assert (
        updated["revision"] == 2 and updated["current"] == "请只整理计划" and not updated["items"]
    )
    assert len(script.requests[2]["messages"]) == 2 and not updated["tool_results"]


def test_no_progress_on_one_goal_still_allows_independent_work(tmp_path):
    from test_tool_waits import ask

    pid, doc, _ = setup(tmp_path)
    script = NativeScript(
        [
            call(
                "goal",
                "declare_goal",
                items=[
                    dict(quote="链表", kind="passages", check="passage:1"),
                    dict(quote="教材", kind="answer", check="询问"),
                ],
            ),
            call("a", "search_materials", query="链表"),
            call("b", "search_materials", query="单链表"),
            call("ask", "ask_user", **ask()["arguments"]),
        ]
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), search(doc) | {"prompt": "查询链表，再问我选哪一套教材"})
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["kind"] == "answer"
        client.post(run + "/cancel").raise_for_status()
    assert all(t["function"]["name"] != "search_materials" for t in script.requests[-1]["tools"])
    assert "blocked" in facts(script.requests[-1])


def test_retired_input_cannot_leave_a_derived_material_query_or_passage(tmp_path):
    from test_workspace_files import seed

    pid, doc, _ = setup(tmp_path, "海港独有的检索短语和私有结果。")
    fid = seed(tmp_path, pid, "笔记.md", "海港")
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            call("derived", "search_materials", query="海港"),
            append("save"),
            review("请追加到笔记.md"),
        ]
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), search(doc) | {"prompt": "请追加到笔记.md"})
        observed(client, run, "completed")
    assert "海港" in str(script.requests[2])
    assert len(script.requests) == 4
    assert "海港" not in str(script.requests[-1])
    assert "私有结果" not in str(script.requests[-1])


def test_empty_then_same_query_stops_without_a_third_decision(tmp_path):
    pid, doc, _ = setup(tmp_path)
    script = NativeScript(
        [call("a", "search_materials", query="链表"), call("b", "search_materials", query="链表")]
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(client, base(pid), search(doc))
        observed(client, run, "completed")
        assert output(client, run)["kind"] == "insufficient_evidence"
    assert len(script.requests) == 2


def test_web_receipt_stays_in_its_turn_and_only_partial_is_published(tmp_path):
    from dataclasses import replace

    from test_chat_tool_planning import set_web
    from test_chat_web_sources import PROMPT, QUOTE, ROW

    from study_route.runtime import task_budget
    from study_route.runtime.tool_budget import CHAT_LIMITS

    pid, _, _ = setup(tmp_path, None)
    script = NativeScript(
        [
            call("web", "search_web_summaries", query="North Quay"),
            answer(dict(text=QUOTE, citations=[dict(web_id="web-1", quote=QUOTE)], partial=True)),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    requests = []
    config = dict(
        script=script,
        gateway_options={"max_model_calls": 3},
        web=lambda q: requests.append(q) or [ROW],
    )
    with chat_client(tmp_path, base(pid), start_worker=False, **config) as client:
        set_web(client, True)
        run = submit(client, base(pid), spec("partial-web", PROMPT, tools=["web"]))
    tid = run.rsplit("/", 1)[1]
    with closing(connect(tmp_path)) as db, db:
        task_id = db.execute(
            "select id from agent_tasks where current_turn_id=?", (tid,)
        ).fetchone()[0]
        task_budget.configure(db, task_id, replace(CHAT_LIMITS, max_model_calls=6))
    with chat_client(tmp_path, base(pid), **config) as client:
        resume(tmp_path, pid)
        page = observed(client, run, "completed")
        assert output(client, run)["external_sources"][0]["quote"] == QUOTE
        assert "网页摘要" in output(client, run)["text"]
        assert page.get("reason") == "partial"
    assert requests == ["North Quay"] and "tools" not in script.requests[1]
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM agent_task_segments").fetchone()[0] == 0
        assert task_budget.remaining(db, task_id).max_model_calls == 3


def test_retired_declaration_keeps_only_the_independent_user_quote(tmp_path):
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    marker = "SYNTHETICCHECK991"
    fid = seed(tmp_path, pid, "笔记.md", marker)
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            call(
                "declare",
                "declare_goal",
                items=[
                    dict(quote="请追加", kind="answer", check=marker),
                    dict(quote="笔记.md", kind=marker, check="附件"),
                ],
            ),
            append("append"),
            review("请追加", "笔记.md", "请追加到笔记.md"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("declared", "请追加到笔记.md"))
        observed(client, run, "completed")
    assert marker in str(script.requests[2])
    assert len(script.requests) == 4
    assert marker not in str(script.requests[3:])
    assert facts(script.requests[3])["items"] == [dict(quote="请追加"), dict(quote="笔记.md")]


def test_historical_union_cannot_authorize_a_retired_paragraph(tmp_path):
    from test_chat_tool_planning import upload
    from test_workspace_files import seed

    marker = "海港孤立证据隐藏。"
    pid, doc, _ = setup(tmp_path, "月标永远可见。")
    with chat_client(tmp_path, base(pid), start_worker=False) as client:
        other = upload(client, pid, marker, "乙资料.txt")
    with closing(connect(tmp_path)) as db:
        bid = db.execute(
            "select id from material_passages where material_id=?", (other["id"],)
        ).fetchone()[0]
    fid = seed(tmp_path, pid, "笔记.md", "海港")
    prompt = "请追加到笔记.md"
    script = NativeScript(
        [
            call("independent", "search_materials", query="月标"),
            call("read", "read_file", file_id=fid, version=1),
            call("dependent", "search_materials", query="海港"),
            append("append"),
            answer(
                dict(
                    text="兹予说明。",
                    citations=[dict(passage_id=bid, quote=marker)],
                    review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
                )
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    docs = {d["id"]: d["version"] for d in (doc, other)}
    with chat_client(tmp_path, base(pid), list(docs), script=script) as client:
        run = submit(
            client,
            base(pid),
            search(doc) | dict(prompt=prompt, material_ids=list(docs), editions=docs),
        )
        page = observed(client, run, "completed")
        assert marker in str(script.requests[3]) and "月标永远可见" in str(script.requests[4])
        assert marker not in str(script.requests[4:]) and bid not in str(script.requests[4:])
        assert len(script.requests) == 5 and page["reason"] == "unverified_evidence"
        assert not output(client, run).get("sources")


def test_verification_fit_rechecks_the_file_slice_after_trimming(tmp_path, monkeypatch):
    from test_workspace_files import seed

    from study_route.activities import tool_steps

    pid, _, _ = setup(tmp_path, None)
    marker = "文件限定摘录。"
    fid = seed(tmp_path, pid, "笔记.md", marker)

    class SmallerWindow(NativeScript):
        def __call__(self, request):
            response = super().__call__(request)
            if len(self.requests) == 2:
                # Adding claims and citations must make the production fitter
                # drop the slice under this synthetic verification budget.
                size = len(tool_steps.encode_context(facts(self.requests[-1])))
                monkeypatch.setattr(tool_steps, "MAX_CONTEXT_CHARS", size)
            return response

    script = SmallerWindow(
        [
            call("read", "read_file", file_id=fid, version=1),
            answer(
                dict(text=marker, citations=[dict(file_id=fid, version=1, offset=0, quote=marker)])
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("trimmed", "读取笔记.md"))
        page = observed(client, run, "completed")
        assert len(script.requests) == 2 and page["reason"] == "unverified_evidence"
        assert not output(client, run).get("file_sources")


def test_two_call_budget_preserves_independent_work_without_collecting_evidence(tmp_path):
    from test_chat_tool_planning import set_web
    from test_chat_web_sources import PROMPT, ROW
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    requests = []
    script = NativeScript([call("list", "list_files"), answer("一份文件。")])
    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        gateway_options={"max_model_calls": 2},
        web=lambda q: requests.append(q) or [ROW],
    ) as client:
        set_web(client, True)
        run = submit(client, base(pid), spec("web-budget", PROMPT, tools=["web"]))
        observed(client, run, "completed")
        assert output(client, run)["text"] == "一份文件。"
    tools = {entry["function"]["name"] for entry in script.requests[0]["tools"]}
    assert "list_files" in tools and not tools.intersection(
        {"read_file", "search_web_summaries", "web_fetch"}
    )
    assert len(script.requests) == 2 and requests == []


def _correction_after_wait(tmp_path, reason):
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    items = [dict(quote="整理计划", status="done")]
    if reason != "omitted":
        items.append(dict(quote="教材", status=reason))
    draft = answer(dict(text="计划。", citations=[], review=dict(items=items, missing=[])))
    script = NativeScript(
        [
            call(
                "goals",
                "declare_goal",
                items=[dict(quote=q, kind="answer", check="解释") for q in ("整理计划", "教材")],
            ),
            draft,
            call("ask", "ask_user", **ask()["arguments"]),
            draft,
            review("整理计划", "教材"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("correction", "帮我整理计划和选择教材"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
    with chat_client(tmp_path, base(pid), script=script) as client:
        resume(tmp_path, pid)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        page = observed(client, run, "completed")
    assert facts(script.requests[3])["missing"] == ([] if reason == "wait" else ["教材"])
    assert len(script.requests) == 4 and page["reason"] == "partial"
    with closing(connect(tmp_path)) as db:
        drafts = db.execute(
            """SELECT checkpoint FROM runtime_calls WHERE turn_id=? AND step GLOB 'plan.*'
               AND json_type(checkpoint,'$.draft')='object' ORDER BY rowid""",
            (run.rsplit("/", 1)[1],),
        )
        assert ["correction" in json.loads(row[0]) for row in drafts] == [True, False]


def test_omitted_item_correction_survives_wait(tmp_path):
    _correction_after_wait(tmp_path, "omitted")


def test_status_missing_correction_survives_wait(tmp_path):
    _correction_after_wait(tmp_path, "missing")


def test_needs_input_correction_survives_wait(tmp_path):
    _correction_after_wait(tmp_path, "wait")


def test_plan_tool_only_asks_for_the_displayed_steps_and_reason():
    from study_route.tools.interaction_tools import definitions

    plan = next(d.spec() for d in definitions() if d.name == "update_plan")
    assert set(plan.parameters["properties"]) == {"steps", "reason"}
    assert "details" not in plan.description
    assert "StepDetail" not in plan.parameters.get("$defs", {})


@pytest.mark.parametrize("legacy_details", [False, True])
def test_repeat_plan_with_a_new_id_cannot_spend_the_remaining_actions(tmp_path, legacy_details):
    from test_workspace_files import seed

    def plan(cid, expected):
        details = [
            dict(id="look", expected=expected),
            dict(id="answer", parent="look", expected="回答"),
        ]
        args = dict(details=details) if legacy_details else {}
        return call(cid, "update_plan", steps=["列出文件", "回答"], **args)

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    script = NativeScript(
        [
            plan("first", "找到笔记"),
            plan("second", "列出已有笔记"),
            call("list", "list_files"),
            answer("一份文件。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("plan-duplicate", "列出文件"))
        observed(client, run, "completed")
        assert output(client, run)["text"] == "一份文件。"
    with closing(connect(tmp_path)) as db:
        assert db.execute("select count(*) from runtime_plans").fetchone()[0] == 1
    tools = {t["function"]["name"] for t in script.requests[2]["tools"]}
    assert "update_plan" not in tools and "list_files" in tools
    assert facts(script.requests[2])["blocked"] == "duplicate_plan"


def test_same_plan_after_progress_is_allowed(tmp_path):
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    script = NativeScript(
        [
            call("first", "update_plan", steps=["列出文件", "回答"]),
            call("list", "list_files"),
            call("second", "update_plan", steps=["列出文件", "回答"]),
            answer("一份文件。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("plan-progress", "列出文件"))
        observed(client, run, "completed")
    with closing(connect(tmp_path)) as db:
        assert db.execute("select count(*) from runtime_plans").fetchone()[0] == 2


def test_missing_correction_survives_a_new_segment(tmp_path):
    from dataclasses import replace

    from test_workspace_files import seed

    from study_route.runtime import task_budget
    from study_route.runtime.tool_budget import CHAT_LIMITS

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    script = NativeScript(
        [
            call("list", "list_files"),
            call(
                "declare",
                "declare_goal",
                items=[
                    dict(quote=q, kind="answer", check="说明") for q in ("列出文件", "整理计划")
                ],
            ),
            review("列出文件"),
            review("列出文件"),
            review("列出文件", "整理计划"),
        ]
    )
    config = dict(script=script, gateway_options=dict(max_model_calls=4))
    with chat_client(tmp_path, base(pid), start_worker=False, **config) as client:
        run = submit(client, base(pid), spec("segment-correction", "列出文件，再整理计划"))
    tid = run.rsplit("/", 1)[1]
    with closing(connect(tmp_path)) as db, db:
        task_id = db.execute(
            "select id from agent_tasks where current_turn_id=?", (tid,)
        ).fetchone()[0]
        task_budget.configure(db, task_id, replace(CHAT_LIMITS, max_model_calls=8))
    with chat_client(tmp_path, base(pid), **config) as client:
        resume(tmp_path, pid)
        assert observed(client, run, "completed")["reason"] == "continued"
        with closing(connect(tmp_path)) as db:
            latest = db.execute(
                "select current_turn_id from agent_tasks where id=?", (task_id,)
            ).fetchone()[0]
        page = observed(client, run.replace(tid, latest), "completed")
    assert facts(script.requests[3])["missing"] == ["整理计划"]
    assert facts(script.requests[3])["items"] == facts(script.requests[2])["items"]
    assert len(script.requests) == 4 and page["reason"] == "partial"
    with closing(connect(tmp_path)) as db:
        linked = db.execute(
            """SELECT turn_id FROM runtime_calls
            WHERE json_type(checkpoint,'$.correction_keys')='array'"""
        )
        assert [row[0] for row in linked] == [latest]


def test_verification_fit_rechecks_web_excerpt_after_trimming(tmp_path, monkeypatch):
    from test_chat_tool_planning import set_web
    from test_chat_web_sources import PROMPT, QUOTE, ROW

    from study_route.activities import tool_steps

    pid, _, _ = setup(tmp_path, None)
    fit = tool_steps.fit_packet

    def smaller(packet, stage, *, frozen=None):
        result = fit(packet, stage, frozen=frozen)
        if stage == "verify":
            hit = result["tool_results"][0]["data"]["hits"][0]
            hit["text"] = hit["text"][:5]
        return result

    monkeypatch.setattr(tool_steps, "fit_packet", smaller)
    script = NativeScript(
        [
            call("web", "search_web_summaries", query="North Quay"),
            answer(dict(text=QUOTE, citations=[dict(web_id="web-1", quote=QUOTE)])),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script, web=lambda q: [ROW]) as client:
        set_web(client, True)
        run = submit(client, base(pid), spec("trim-web", PROMPT, tools=["web"]))
        page = observed(client, run, "completed")
        assert len(script.requests) == 2 and page["reason"] == "unverified_evidence"
        assert not output(client, run).get("external_sources")


def test_many_missing_items_reordered_after_wait_are_still_one_problem(tmp_path):
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    first, second = "整理计划", "选择教材"
    script = NativeScript(
        [
            review("开始", missing=[first, second]),
            call("ask", "ask_user", **ask()["arguments"]),
            review("开始", missing=[second, first]),
            review("开始", first, second),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("same-missing", "开始整理计划，再选择教材"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        page = observed(client, run, "completed")
    assert facts(script.requests[2])["missing"] == [first, second]
    assert len(script.requests) == 3 and page["reason"] == "partial"
    assert "correction_keys" not in json.dumps(script.requests)
    with closing(connect(tmp_path)) as db:
        linked = db.execute(
            """SELECT step,json_array_length(checkpoint,'$.correction_keys')
            FROM runtime_calls WHERE json_type(checkpoint,'$.correction_keys') IS NOT NULL"""
        )
        assert [tuple(row) for row in linked] == [("plan.1", 1)]


def test_rewording_a_plan_cannot_replace_real_progress(tmp_path):
    from itertools import chain

    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    steps = [["列文件", end] for end in ("回答", "回答问题", "回答用户问题")]

    def offered(request):
        return {t["function"]["name"] for t in request["tools"]}

    class Rewording(NativeScript):
        def __call__(self, request):
            # A model keeps rewording the plan whenever the host offers that action.
            if len(self.requests) == 2 and "update_plan" in offered(json.loads(request.content)):
                self.replies = chain([call("third", "update_plan", steps=steps[2])], self.replies)
            return super().__call__(request)

    script = Rewording(
        [
            call("first", "update_plan", steps=steps[0]),
            call("second", "update_plan", steps=steps[1]),
            call("miss", "search_files", query="不存在的内容"),
            call("list", "list_files"),
            call("after", "update_plan", steps=steps[2]),
            answer("一份文件。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("plan-reword", "列出文件"))
        observed(client, run, "completed")
        assert output(client, run)["text"] == "一份文件。"
    with closing(connect(tmp_path)) as db:
        saved = db.execute("select steps from runtime_plans order by revision")
        assert [json.loads(row[0]) for row in saved] == steps
    assert len(script.requests) == 6
    assert facts(script.requests[2])["blocked"] == "plan_needs_progress"
    for request in script.requests[2:4]:
        assert "update_plan" not in offered(request) and "list_files" in offered(request)
    assert facts(script.requests[3])["tool_results"][-1]["status"] == "empty"
    assert "update_plan" in offered(script.requests[4])


def test_rejected_search_asks_once_and_only_uses_the_confirmed_terms(tmp_path):
    from test_public_search import mode
    from test_tool_waits import reply

    pid, _, _ = setup(tmp_path, None)
    requests = []
    script = NativeScript(
        [
            call("no", "search_web_summaries", query="PrivateMarker"),
            call("yes", "search_web_summaries", query="FastAPI"),
            call("again", "search_web_summaries", query="PrivateMarker"),
        ]
    )
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda q: requests.append(q) or []
    ) as client:
        mode(client, "public")
        run = submit(client, base(pid), spec("public", "请公开搜索官方网站。", web_requested=True))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert not requests and "PrivateMarker" not in str(card)
        assert card["questions"][0]["question_id"] == "public_terms"
        client.post(
            run + "/tool-response", json=reply(card, "public_terms", (), "FastAPI")
        ).raise_for_status()
        observed(client, run, "completed")
    assert requests == ["FastAPI"]
    first, after, again = script.requests
    assert [m["role"] for m in after["messages"]] == ["system", "user"]
    assert "PrivateMarker" not in str(after)
    assert facts(after)["tool_results"][0]["tool"] == "ask_user"
    assert again["messages"][-1]["tool_call_id"] == "yes"
    with closing(connect(tmp_path)) as db:
        row = db.execute("SELECT checkpoint FROM runtime_calls WHERE step='plan.0'").fetchone()
        assert json.loads(row[0])["items"][0]["rejected"] == "web_search_not_allowed"
        assert "PrivateMarker" not in row[0]
        assert db.execute("SELECT count(*) FROM runtime_waits").fetchone()[0] == 1


def test_hidden_search_cannot_start_a_clarification(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    requests = []
    script = NativeScript([call("no", "search_web_summaries", query="PrivateMarker")])
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda q: requests.append(q) or []
    ) as client:
        run = submit(client, base(pid), spec("private", "请解释当前问题。"))
        observed(client, run, "failed")
    assert not requests and len(script.requests) == 1
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM runtime_waits").fetchone()[0] == 0


def test_recovered_repeated_binding_failure_cannot_start_a_third_request(tmp_path, monkeypatch):
    from test_chat_support import _take_over

    from study_route import app

    pid, doc, _ = setup(tmp_path)
    script = NativeScript(
        [
            call("first", "search_materials", unexpected=True),
            call("changed", "search_materials", count=1),
            answer("unexpected"),
        ]
    )
    services = []
    new_service = app.TurnService

    def capture(*args, **kwargs):
        service = new_service(*args, **kwargs)
        services.append(service)
        return service

    monkeypatch.setattr(app, "TurnService", capture)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script, start_worker=False) as c:
        submit(c, base(pid), search(doc))
        (service,) = services
        owner = service.claim()
        initial = service.execute(owner)
        assert len(script.requests) == 2 and initial.completion_reason == "partial"
        current = _take_over(service, owner)
        recovered = service.execute(current)
        assert len(script.requests) == 2
        assert recovered == initial
        assert service.finish(current, recovered)


@pytest.mark.parametrize("required", [None, "配图", "按时间顺序", "讲义.md", "保存为成果.md"])
def test_required_delivery_survives_replanning(tmp_path, required):
    from test_goal_delivery import PLAN

    pid, _, _ = setup(tmp_path, None)
    prompt = "整理计划"
    items = [PLAN]
    if required:
        prompt += "，" + required
        kind = {"讲义.md": "file_slice", "保存为成果.md": "effect"}.get(required, "answer")
        items.append(
            dict(quote=required, kind=kind, check="create" if kind == "effect" else required)
        )
    script = NativeScript(
        [
            call("goals", "declare_goal", items=items),
            call("plan", "update_plan", steps=["整理计划", "配图"]),
            call("change", "update_plan", steps=["整理计划"]),
            review("整理计划"),
            review("整理计划"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("replan", prompt))
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
    assert facts(script.requests[3])["items"] == items
    if not required:
        assert not page.get("reason") and "周二" in text and len(script.requests) == 4
        return
    assert page["reason"] == "partial" and "周二" not in text
    if kind == "effect":
        assert len(script.requests) == 4 and not page["chat_runtime"].get("effects")
    else:
        assert len(script.requests) == 5 and facts(script.requests[-1])["missing"] == [required]
        if kind == "answer":
            assert "第 2 项的文字答复" in text and required not in text and "无需" in text
        else:
            assert "文件" in text and required not in text


@pytest.mark.parametrize("settled", [True, False])
def test_repair_only_unfinished_item(tmp_path, settled):
    from test_goal_delivery import APPEND, ORIGINAL, PLAN
    from test_group_execution import charges
    from test_tool_effects import choice as approve
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "起点")
    script = NativeScript(
        [
            call("goals", "declare_goal", items=[APPEND, PLAN]),
            append("first"),
            review("追加一行", missing=["追加", "计划", "整理计划"]),
            review("追加一行", "整理计划") if settled else review("追加一行", missing=["计划"]),
            review("追加一行", "整理计划"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("unfinished", ORIGINAL))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=approve(card)).raise_for_status()
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        assert client.get(item(pid, fid, 2)).raise_for_status().text == "起点增加"
        assert len(page["chat_runtime"]["effects"]) == 1
    assert facts(script.requests[3])["missing"] == ["整理计划"]
    assert len(script.requests) == 4 and [len(group) for group in charges(tmp_path)] == [1]
    assert page.get("reason") == (None if settled else "partial")
    assert ("周二" in text) == settled
    if not settled:
        assert "第 2 项的文字答复" in text and "整理计划" not in text and "回执" in text
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1


@pytest.mark.parametrize("remaining", [["教材", "计划"], ["整理计划"], ["整理计划", "另列时间"]])
def test_stalled_item_after_reordered_review_and_restart(tmp_path, remaining):
    from test_group_execution import charges
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    script = NativeScript(
        [
            review("开始", missing=["整理计划", "选择教材"]),
            call("ask", "ask_user", **ask()["arguments"]),
            review("开始", missing=remaining),
            review("开始", missing=["选择教材"]),
            review("开始", "整理计划", "选择教材", "另列时间"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("same-task", "开始整理计划，选择教材，另列时间"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert [len(group) for group in charges(tmp_path)] == [1]
    with chat_client(tmp_path, base(pid), script=script) as client:
        resume(tmp_path, pid)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        page = observed(client, run, "completed")
    assert page["reason"] == "partial"
    assert facts(script.requests[2])["missing"] == ["整理计划", "选择教材"]
    if "另列时间" in remaining:
        assert facts(script.requests[3])["missing"] == ["另列时间"]
        assert len(script.requests) == 4 and len(charges(tmp_path)) == 2
    else:
        assert len(script.requests) == 3 and len(charges(tmp_path)) == 1


def test_stalled_item_keeps_plan_paused_until_relevant_progress(tmp_path):
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    a, b = [seed(tmp_path, pid, key + ".md", "内容" + key) for key in "AB"]
    script = NativeScript(
        [
            call(
                "declare",
                "declare_goal",
                items=[dict(quote="B.md", kind="file_slice", check="B.md")],
            ),
            call("first", "update_plan", steps=["阅读全文", "解释"]),
            call("second", "update_plan", steps=["通读全文", "解释内容"]),
            call("other", "read_file", file_id=a, version=1),
            call("target", "read_file", file_id=b, version=1),
            review("B.md"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("relevant", "通读 B.md 再解释"))
        observed(client, run, "completed")
    offered = [
        {t["function"]["name"] for t in request.get("tools", ())} for request in script.requests
    ]
    assert "update_plan" not in offered[3] and "update_plan" not in offered[4]
    assert "update_plan" in offered[5]


def test_stalled_item_stops_without_an_independent_target(tmp_path):
    from test_group_execution import batch, charges, reads
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    goals = [dict(quote=q, kind="file_slice", check=q) for q in ("A.md", "B.md")]
    script = NativeScript(
        [
            batch(
                call("declare", "declare_goal", items=goals),
                call("done", "read_file", file_id=b, version=1),
            ),
            call("miss", "read_file", file_id=a),
            call("again", "read_file", file_id=a, version=-1),
            answer("不应再问"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("last-stall", "读 A.md 和 B.md"))
        assert observed(client, run, "completed")["reason"] == "partial"
    assert len(script.requests) == 3 and len(charges(tmp_path)) == 1
    assert reads(tmp_path) == [("read.1", b)]


def test_stalled_item_substring_can_be_an_independent_requirement(tmp_path):
    from test_group_execution import charges

    pid, _, _ = setup(tmp_path, None)
    items = [dict(quote=q, kind="answer", check="回答") for q in ("计划", "复习计划")]
    script = NativeScript(
        [
            call("declare", "declare_goal", items=items),
            review("复习计划"),
            review("计划"),
            review("计划", "复习计划"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("two", "先说明计划，再给出复习计划"))
        page = observed(client, run, "completed")
    assert not page.get("reason")
    assert [facts(r)["missing"] for r in script.requests[2:]] == [["计划"], ["复习计划"]]
    assert len(charges(tmp_path)) == 2


def test_stalled_item_all_reads_exhausted_together(tmp_path):
    from test_group_execution import batch, charges, reads
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    goals = [dict(quote=q, kind="file_slice", check=q) for q in ("A.md", "B.md")]
    script = NativeScript(
        [
            batch(
                call("declare", "declare_goal", items=goals),
                call("a1", "read_file", file_id=a),
                call("b1", "read_file", file_id=b),
            ),
            batch(call("b2", "read_file", file_id=b), call("a2", "read_file", file_id=a)),
            answer("不应再问"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("all", "读 A.md 和 B.md"))
        assert observed(client, run, "completed")["reason"] == "partial"
    assert len(script.requests) == 2 and not reads(tmp_path)
    assert [len(group) for group in charges(tmp_path)] == [2]


def test_stalled_item_same_operation_on_another_file_is_still_pending(tmp_path):
    from test_group_execution import batch, charges
    from test_tool_effects import choice as approve
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    a, b, c = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "ABC"]
    goals = [
        dict(quote="追加到A.md", kind="effect", check="append"),
        dict(quote="追加到B.md", kind="effect", check="append"),
        dict(quote="C.md", kind="file_slice", check="C.md"),
    ]
    script = NativeScript(
        [
            batch(
                call("declare", "declare_goal", items=goals),
                call("a", "write_file", operation="append", path="A.md", content="甲"),
            ),
            call("c1", "read_file", file_id=c),
            call("c2", "read_file", file_id=c),
            call("b", "write_file", operation="append", path="B.md", content="乙"),
            review("追加到A.md", "追加到B.md", missing=["C.md"]),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("write-two", "追加到A.md，追加到B.md，核对 C.md"))
        for target in ("A.md", "B.md"):
            card = observed(client, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["target"] == target
            response = approve(card) | {"command_id": target[0]}
            client.post(run + "/tool-response", json=response).raise_for_status()
        page = observed(client, run, "completed")
        assert page["reason"] == "partial" and len(page["chat_runtime"]["effects"]) == 2
        assert client.get(item(pid, a, 2)).text == "内容A甲"
        assert client.get(item(pid, b, 2)).text == "内容B乙"
    assert len(script.requests) == 5 and len(charges(tmp_path)) == 1


@pytest.mark.parametrize("repeat", ["same_read", "invalid_arguments", "unrelated_file", "stuck"])
def test_stalled_item_completed_file_never_blocks_its_sibling(tmp_path, repeat):
    from test_group_execution import batch, charges, reads
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    goals = [dict(quote=q, kind="file_slice", check=q) for q in ("A.md", "B.md")]
    target = seed(tmp_path, pid, "C.md", "丙") if repeat == "unrelated_file" else a
    args = {} if repeat in {"invalid_arguments", "unrelated_file"} else {"version": 1}
    script = NativeScript(
        [
            batch(
                call("declare", "declare_goal", items=goals),
                call("a", "read_file", file_id=a, version=1),
            ),
            call("a2", "read_file", file_id=target, **args),
            call("a3", "read_file", file_id=target, **args),
            *([call("a4", "read_file", file_id=a, **args)] if repeat == "stuck" else []),
            call("b", "read_file", file_id=b, version=1),
            review("A.md", "B.md"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("remaining", "读 A.md 和 B.md"))
        observed(client, run, "completed")
    assert [len(group) for group in charges(tmp_path)] == [1]
    if repeat == "unrelated_file":
        # Resolving B privately is not permission to disclose its identity.
        assert b not in json.dumps(script.requests[3])
    if repeat == "stuck":
        assert len(script.requests) == 4 and reads(tmp_path) == [("read.1", a)]
    else:
        assert reads(tmp_path) == [("read.1", a), ("read.2", b)]
        assert len(script.requests) == 5


def test_stalled_item_overlapping_missing_sets_restore_only_the_last_charge(tmp_path):
    from test_group_execution import charges
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    script = NativeScript(
        [
            review("开始", missing=["整理计划"]),
            review("开始", missing=["选择教材", "整理计划"]),
            call("question", "ask_user", **ask()["arguments"]),
            review("开始", missing=["选择教材"]),
            review("开始", "整理计划", "选择教材"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("overlap", "开始整理计划，选择教材"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        before = charges(tmp_path)
        assert [len(group) for group in before] == [1, 1]
        assert [facts(r)["missing"] for r in script.requests[1:]] == [["整理计划"], ["选择教材"]]
    with chat_client(tmp_path, base(pid), script=script) as client:
        resume(tmp_path, pid)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        assert observed(client, run, "completed")["reason"] == "partial"
    assert charges(tmp_path) == before and len(script.requests) == 4
    assert facts(script.requests[-1])["missing"] == ["选择教材"]


@pytest.mark.parametrize("independent", [False, True])
def test_stalled_item_excerpt_positions_after_takeover(tmp_path, independent):
    from test_group_execution import charges
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    prompt = "开始整理甲计划，整理乙计划" + ("，再列计划" if independent else "")
    script = NativeScript(
        [
            review("开始", missing=["整理甲计划", "整理乙计划"]),
            call("ask", "ask_user", **ask()["arguments"]),
            review("开始", missing=["计划"]),
            review("开始", "计划"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("positions", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        spent = charges(tmp_path)
        assert [len(group) for group in spent] == [1]
    with chat_client(tmp_path, base(pid), script=script) as client:
        resume(tmp_path, pid)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        page = observed(client, run, "completed")
    if independent:
        assert len(script.requests) == 4 and len(charges(tmp_path)) == 2
        assert facts(script.requests[-1])["missing"] == ["计划"]
    else:
        assert len(script.requests) == 3 and charges(tmp_path) == spent
        assert page["reason"] == "partial"


@pytest.mark.parametrize("complete", [True, False])
def test_repair_only_unfinished_reads(tmp_path, complete):
    from test_group_execution import charges, reads
    from test_workspace_files import seed

    pid, _, _ = setup(tmp_path, None)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    paths = ["A.md", "B.md"]
    goals = [dict(quote=q, kind="file_slice", check=q) for q in paths]
    script = NativeScript(
        [
            call("declare", "declare_goal", items=goals),
            review(missing=paths),
            call("a", "read_file", file_id=a, version=1, limit=10 if complete else 1),
            call("b", "read_file", file_id=b, version=1),
            review(*paths),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("pending-reads", "通读 A.md 和 B.md"))
        observed(client, run, "completed")
    assert facts(script.requests[2])["missing"] == paths
    assert facts(script.requests[3])["missing"] == (["B.md"] if complete else paths)
    assert reads(tmp_path) == [("read.1", a), ("read.2", b)]
    assert [len(group) for group in charges(tmp_path)] == [1]


@pytest.mark.parametrize(
    "quote,operation,other_tool",
    [
        ("追加到B.md", "append", False),
        ("删除文件B.md", "delete", False),
        ("删除记忆B.md", "delete", True),
    ],
)
def test_stalled_item_disabled_write_checks_remaining_area(tmp_path, quote, operation, other_tool):
    from test_group_execution import batch, charges, reads
    from test_workspace_files import item, seed

    pid, _, _ = setup(tmp_path, None)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    goals = [
        dict(quote="A.md", kind="file_slice", check="A.md"),
        dict(quote=quote, kind="effect", check=operation),
    ]
    script = NativeScript(
        [
            batch(
                call("declare", "declare_goal", items=goals),
                call("done", "read_file", file_id=a, version=1),
            ),
            call("bad", "write_file", operation="append", path="B.md"),
            call("again", "write_file", path="B.md", content="乙"),
            answer("暂未完成"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("write-disabled", "通读 A.md，" + quote, memory=True))
        page = observed(client, run, "completed")
        assert client.get(item(pid, b)).raise_for_status().text == "内容B"
        assert page["reason"] == "partial" and not page["chat_runtime"].get("effects")
    assert reads(tmp_path) == [("read.1", a)]
    assert len(script.requests) == (4 if other_tool else 3)
    assert len(charges(tmp_path)) == 1
    assert all("required_effects" not in facts(request) for request in script.requests)
    if other_tool:
        offered = {t["function"]["name"] for t in script.requests[-1]["tools"]}
        assert "write_file" not in offered and "write_memory" in offered


def test_gap_labels_follow_user_order_without_copying_quotes(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    items = [
        dict(quote="整理计划", kind="answer", check="安排"),
        dict(quote="讲义.md", kind="file_slice", check="讲义.md"),
        dict(quote="介绍", kind="answer", check="概况"),
    ]
    missing = ["整理计划", "讲义.md"]
    script = NativeScript(
        [
            call("goals", "declare_goal", items=items),
            review("介绍", missing=missing),
            review("介绍", missing=missing),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("order", "先介绍，通读讲义.md，再整理计划"))
        assert observed(client, run, "completed")["reason"] == "partial"
        text = output(client, run)["text"]
    assert len(script.requests) == 3 and facts(script.requests[-1])["missing"] == missing
    assert "第 2 项的文件内容核对、第 3 项的文字答复" in text
    assert not any(q in text for q in missing)
