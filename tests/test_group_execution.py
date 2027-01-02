"""Native decisions through the public activity endpoint, worker and real task ledger."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from chat_activity_client import chat_client, continue_after_restart
from library_fixture import put_selection
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, facts, output, review
from test_chat_tool_planning import set_web, setup
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_native_protocol import choice
from test_runtime_kernel import observed as snapshot
from test_task_api import command, listing
from test_tool_effects import choice as approve
from test_tool_waits import ask, reply
from test_workspace_files import base, item, seed, set_access
from test_workspace_writes import NAME, PowerLoss, interrupt, manual_worker

from study_route.db import connect
from study_route.runtime import gateway, task_budget
from study_route.runtime.tool_budget import CHAT_LIMITS


def batch(*calls, **fields):
    return choice(*(c["message"]["tool_calls"][0] for c in calls), **fields)


def rows(root, sql):
    with closing(connect(root)) as db:
        return [tuple(r) for r in db.execute(sql)]


def reads(root):
    return rows(
        root,
        """SELECT step, json_extract(checkpoint, '$.information.file_id')
                         FROM runtime_calls WHERE step GLOB 'read.*' ORDER BY rowid""",
    )


def charges(root):
    return [
        json.loads(keys)
        for (keys,) in rows(
            root,
            """
      SELECT correction_keys FROM runtime_call_attempts
      WHERE state='settled' AND json_array_length(correction_keys)>0 ORDER BY rowid""",
        )
    ]


def plan(root, number=0):
    (result,) = rows(root, f"SELECT checkpoint FROM runtime_calls WHERE step='plan.{number}'")
    return json.loads(result[0])


@pytest.mark.parametrize("repair", [False, True])
def test_read_three_then_repair_middle(tmp_path, repair):
    pid, _, _ = setup(tmp_path, None)
    docs = {c: seed(tmp_path, pid, c + ".md", "复习" + c) for c in "ABC"}
    calls = [
        call(cid, "read_file", file_id=fid, **({} if repair and cid == "B" else {"version": 1}))
        for cid, fid in docs.items()
    ]
    script = NativeScript(
        [
            batch(*calls, content="额外说明，不是指令"),
            *([call("B2", "read_file", file_id=docs["B"], version=1)] if repair else []),
            answer(
                dict(
                    text="复习A、复习B、复习C。",
                    citations=[
                        dict(file_id=fid, version=1, offset=0, quote="复习" + cid)
                        for cid, fid in docs.items()
                    ],
                )
            ),
            answer(
                dict(
                    answers_question=True,
                    checks=[dict(claim=0, verdict="supported", sources=[0, 1, 2])],
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("three", "请读三份复习文件"))
        page = observed(c, run, "completed")
        assert {r["file_id"] for r in output(c, run)["file_sources"]} == set(docs.values())
    assert page["usage"]["total_tokens"] == (4 if repair else 3) * 18
    steps = reads(tmp_path)
    slots = [s for s, _ in steps]
    ids = [next(k for k, v in docs.items() if v == fid) for _, fid in steps]
    next_messages = script.requests[1]["messages"]
    assert [r["tool_call_id"] for r in next_messages[-3:]] == ["A", "B", "C"]
    results = [json.loads(r["content"]) for r in next_messages[-3:]]
    assert [r["data"]["file_id"] for r in results if "slot" in r] == [
        docs[k] for k in ("AC" if repair else "ABC")
    ]
    assert [r.get("slot") for r in results] == (["read.1", None, "read.2"] if repair else slots)
    assert [i["native_id"] for i in plan(tmp_path)["items"]] == ["A", "B", "C"]
    if repair:
        started_with_missing_version = ids
        assert started_with_missing_version == ["A", "C", "B"]
        assert results[1]["missing"] == ["version"] and results[1]["reason"] == "invalid_arguments"
        assert facts(script.requests[1])["tool_feedback"] == [results[1]]
        assert "arguments" not in plan(tmp_path)["items"][1]
        assert not facts(script.requests[2]).get("tool_feedback")
        assert [
            m["tool_call_id"] for m in script.requests[2]["messages"] if m["role"] == "tool"
        ] == ["A", "B", "C", "B2"]
        assert [len(keys) for keys in charges(tmp_path)] == [1]
    else:
        ids_without_error = ids
        assert ids_without_error == ["A", "B", "C"] and slots == ["read.1", "read.2", "read.3"]
        assert not charges(tmp_path)


def test_mixed_scope(tmp_path):
    pid, _, doc = setup_library(tmp_path)
    attempts = []
    script = NativeScript(
        [
            batch(
                call("secret", "search_web_summaries", query="HiddenMarker"),
                call("list", "kb_files"),
            ),
            answer("本地有一份文件。"),
        ]
    )
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda q: attempts.append(q) or []
    ) as c:
        run = submit(c, base(pid), spec("mixed", "列出本地文件"))
        observed(c, run, "completed")
        assert output(c, run)["text"] == "本地有一份文件。"
    disabled_network_starts = len(attempts)
    independent_directory_starts = len(reads(tmp_path))
    assert disabled_network_starts == 0 and independent_directory_starts == 1
    rebuilt_history = script.requests[1]["messages"]
    assert "search_web_summaries" not in json.dumps(rebuilt_history)
    assert "HiddenMarker" not in str(rebuilt_history) and len(rebuilt_history) == 2
    assert facts(script.requests[1])["tool_results"][0]["data"]["files"][0]["id"] == doc.material_id
    assert not charges(tmp_path)


def test_revoked_after_send_stops_group(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, "本地.md", "正文")

    class Revoked(NativeScript):
        def __call__(self, request):
            result = super().__call__(request)
            set_access(client, pid, False)
            return result

    script = Revoked(
        [batch(call("list", "list_files"), call("search", "search_files", query="正文"))]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("revoke", "查目录"))
        observed(client, run, "interrupted")
    assert len(script.requests) == 1 and not reads(tmp_path) and not charges(tmp_path)


@pytest.mark.parametrize("point", ["waiting", "receipt", "before_second"])
def test_group_resume_exactly_once(tmp_path, monkeypatch, point):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "起点")
    public = base(pid)
    if point == "before_second":
        script = NativeScript(
            [
                batch(call("list", "list_files"), call("lookup", "search_files", query="起点")),
                call("retry", "search_files", query="起点"),
                answer("完成"),
            ]
        )
        original = gateway.Execution.bind_item

        def crash(self, step, ordinal, child):
            if ordinal == 1:
                raise PowerLoss
            return original(self, step, ordinal, child)

        with manual_worker(tmp_path, pid, script, monkeypatch) as (client, service):
            run = submit(client, public, spec("interrupted", "查文件"))
            claim = service.claim()
            with monkeypatch.context() as m:
                m.setattr(gateway.Execution, "bind_item", crash)
                with pytest.raises(PowerLoss):
                    service.execute(claim)
        assert len(reads(tmp_path)) == 1
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (claim.turn_id,))
        with chat_client(tmp_path, public, script=script) as client:
            continue_after_restart(client, public, run=run)
            snapshot(
                client,
                run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/"),
                "completed",
            )
        assert len(reads(tmp_path)) == 2 and plan(tmp_path)["items"][1]["state"] == "skipped"
        assert facts(script.requests[1])["tool_results"][0]["slot"] == "read.1"
    else:
        prompt = ("追加到" if point == "receipt" else "请整理") + NAME
        script = NativeScript(
            [
                batch(
                    call("append", "write_file", operation="append", path=NAME, content="新增"),
                    call("later", "list_files"),
                ),
                review(prompt),
            ]
        )
        if point == "receipt":
            run = interrupt(tmp_path, pid, script, point, monkeypatch, prompt="追加到")
        else:
            with chat_client(tmp_path, public, script=script) as client:
                run = submit(client, public, spec("wait", prompt))
                card = observed(client, run, "waiting")["chat_runtime"]["pending"]
                assert len(script.requests) == 1 and not reads(tmp_path)
        with chat_client(tmp_path, public, script=script) as client:
            continue_after_restart(client, public, run=run)
            if point == "waiting":
                client.post(run + "/tool-response", json=approve(card)).raise_for_status()
            snapshot(
                client,
                run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/"),
                "completed",
            )
            assert client.get(item(pid, fid, 2)).text == "起点新增"
            append_count = rows(tmp_path, "SELECT count(*) FROM workspace_file_commits")[0][0]
            if point == "waiting":
                stale_card_accepted = client.post(
                    run + "/tool-response", json=approve(card) | {"command_id": "stale"}
                ).is_success
                assert append_count == 1 and stale_card_accepted is False
            assert append_count == 1 and not reads(tmp_path)
        assert facts(script.requests[1])["tool_results"][0]["status"] == "applied"
    assert len(script.requests[1]["messages"]) == 2
    assert facts(script.requests[1])["tool_feedback"][0]["reason"] == "interrupted"


@pytest.mark.parametrize("case", ["duplicate", "truncated", "fields", "budget", "amend"])
def test_group_recovery_boundary(tmp_path, case):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    first = call("id", "list_files")
    if case == "truncated":
        script = NativeScript([batch(first, call("next", "list_files"), finish="length")])
        with chat_client(tmp_path, url, script=script) as client:
            run = submit(client, url, spec("length", "列出文件"))
            observed(client, run, "failed")
        truncated_group_starts = len(reads(tmp_path))
        assert truncated_group_starts == 0
        assert not charges(tmp_path) and len(script.requests) == 1
        return
    if case == "amend":
        script = NativeScript(
            [
                batch(
                    call(
                        "save", "write_file", operation="overwrite", path="A.md", content="未授权"
                    ),
                    first,
                ),
                answer("只回答即可"),
            ]
        )
        with chat_client(tmp_path, url, script=script) as client:
            run = submit(client, url, spec("amend", "整理A.md"))
            card = observed(client, run, "waiting")["chat_runtime"]["pending"]
            (task,) = listing(client, url)
            command(client, url, task, "amend", text="只回答即可").raise_for_status()
            observed(client, run, "completed")
            assert client.post(run + "/tool-response", json=approve(card)).status_code == 409
            assert client.get(item(pid, a, 1)).text == "内容A"
        assert not reads(tmp_path) and not charges(tmp_path)
        assert len(script.requests[1]["messages"]) == 2 and "未授权" not in str(script.requests[1])
        return
    if case == "fields":
        script = NativeScript(
            [
                batch(call("A", "read_file", file_id=a), call("B", "read_file", file_id=b)),
                batch(
                    call("D", "read_file", file_id=b, version=1, offset=-1),
                    call("E", "read_file", file_id=a, version=1, limit=0),
                ),
                answer("不得继续"),
            ]
        )
    elif case == "duplicate":
        script = NativeScript(
            [
                batch(first, call("id", "search_files", query="不得重放")),
                call("valid", "list_files"),
                answer("两份文件。"),
            ]
        )
    else:
        script = NativeScript(
            [batch(first, call("extra", "search_files", query="内容")), answer("只查完目录。")]
        )
        with chat_client(tmp_path, url, script=script, start_worker=False) as client:
            run = submit(client, url, spec("budget", "列出文件"))
        with closing(connect(tmp_path)) as db, db:
            task_id = db.execute("SELECT id FROM agent_tasks").fetchone()[0]
            task_budget.configure(db, task_id, replace(CHAT_LIMITS, max_actions=1))
        with chat_client(tmp_path, url, script=script) as client:
            continue_after_restart(client, url, run=run)
            observed(client, run, "completed")
        assert len(reads(tmp_path)) == 1 and not charges(tmp_path)
        assert plan(tmp_path)["items"][1]["blocked"] == "budget_exhausted"
        assert facts(script.requests[1])["tool_feedback"][0]["reason"] == "budget_exhausted"
        return
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec(case, "请读两份文件"))
        page = observed(client, run, "completed")
    charged_corrections = len(charges(tmp_path))
    assert charged_corrections == 1
    if case == "fields":
        assert len(charges(tmp_path)[0]) == 2
        assert not reads(tmp_path) and len(script.requests) == 2 and page["reason"] == "partial"
        assert [r["missing"] for r in facts(script.requests[1])["tool_feedback"]] == [
            ["version"],
            ["version"],
        ]
    else:
        assert len(script.requests[1]["messages"]) == 2 and "不得重放" not in str(
            script.requests[1]
        )
        assert len(reads(tmp_path)) == 1 and page["usage"]["total_tokens"] == 54
        assert "不得重放" not in str(plan(tmp_path))


def test_same_resource_after_wait_does_not_get_a_second_correction(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    a = seed(tmp_path, pid, "A.md", "内容")
    script = NativeScript(
        [
            call("first", "read_file", file_id=a),
            call("question", "ask_user", **ask()["arguments"]),
            call("repeat", "read_file", file_id=a, version=1, offset=-1),
            answer("不得继续"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("repeat", "请读文件"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
    with chat_client(tmp_path, base(pid), script=script) as client:
        continue_after_restart(client, base(pid), run=run)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        assert observed(client, run, "completed")["reason"] == "partial"
    assert len(script.requests) == 3 and [len(keys) for keys in charges(tmp_path)] == [1]
    assert not reads(tmp_path)


def test_group_declare_refreshes_goal_and_write_requires_actual_results(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "真实内容")
    prompt = "请读 A.md，保存为结果.md"
    goal = dict(quote="A.md", kind="file_slice", check="A.md")
    script = NativeScript(
        [
            batch(
                call("goal", "declare_goal", items=[goal]),
                call("read", "read_file", file_id=fid, version=1),
                call(
                    "premature",
                    "write_file",
                    operation="create",
                    path="结果.md",
                    content="提前写入",
                ),
            ),
            call("save", "write_file", operation="create", path="结果.md", content="真实内容"),
            answer(
                dict(
                    text="真实内容。",
                    citations=[dict(file_id=fid, version=1, offset=0, quote="真实内容")],
                    review=dict(items=[dict(quote="A.md", status="done")], missing=[]),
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
        run = submit(client, base(pid), spec("declare", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert len(script.requests) == 2
        client.post(run + "/tool-response", json=approve(card)).raise_for_status()
        page = observed(client, run, "completed")
        (effect,) = page["chat_runtime"]["effects"]
        assert client.get(item(pid, effect["file_id"], 1)).text == "真实内容"
    actual = facts(script.requests[1])
    assert actual["items"] == [goal] and actual["tool_results"][1]["data"]["text"] == "真实内容"
    assert actual["tool_feedback"][0]["reason"] == "needs_results"
    assert "提前写入" not in json.dumps(plan(tmp_path), ensure_ascii=False)
    assert len(rows(tmp_path, "SELECT * FROM workspace_file_commits")) == 1


def test_group_format_repeats_stop_after_one_request(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    duplicate = batch(call("id", "list_files"), call("id", "list_files"))
    script = NativeScript([duplicate, duplicate, answer("不得继续")])
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("format", "列文件"))
        page = observed(client, run, "completed")
    assert page["reason"] == "partial" and len(script.requests) == 2 and not reads(tmp_path)
    assert len(charges(tmp_path)) == 1 and facts(script.requests[1])["blocked"] == "proposal_format"


def test_failed_middle_read_cannot_authorize_prewritten_tail(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "内容")
    script = NativeScript(
        [
            batch(
                call("read", "read_file", file_id=fid),
                call(
                    "save", "write_file", operation="create", path="结果.md", content="未读的摘要"
                ),
            ),
            call("fixed", "read_file", file_id=fid, version=1),
            answer("尚未保存"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("dependency", "请保存为结果.md"))
        observed(c, run, "completed")
    assert not rows(tmp_path, "SELECT step FROM runtime_effects")
    assert [i["reason"] for i in facts(script.requests[1])["tool_feedback"]] == [
        "invalid_arguments",
        "needs_results",
    ]
    assert reads(tmp_path) == [("read.1", fid)]


def test_no_correction_charge_for_an_answer_only_boundary(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "内容")
    script = NativeScript(
        [
            batch(call("read", "read_file", file_id=fid), call("list", "list_files")),
            answer("只查到目录。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script, gateway_options={"max_actions": 1}) as c:
        run = submit(c, base(pid), spec("last-action", "查询文件"))
        observed(c, run, "completed")
    assert "tools" not in script.requests[1]
    assert not charges(tmp_path)


def test_unknown_field_cannot_change_the_authorized_resource_key(tmp_path):
    pid, doc, _ = setup(tmp_path)
    fid = seed(tmp_path, pid, "A.md", "内容")
    script = NativeScript(
        [
            call("a", "read_file", file_id=fid),
            call("b", "read_file", file_id=fid, version=1, material_id=doc["id"]),
            answer("不得继续"),
        ]
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        run = submit(
            client,
            base(pid),
            spec(
                "conflict",
                "请读文件",
                tools=["materials"],
                material_ids=[doc["id"]],
                editions={doc["id"]: doc["version"]},
            ),
        )
        observed(client, run, "completed")
    assert len(script.requests) == 2 and len(charges(tmp_path)) == 1
    assert not reads(tmp_path)


def test_group_prerequisites_survive_wait_without_replaying_success(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    a = seed(tmp_path, pid, "A.md", "内容")
    script = NativeScript(
        [
            batch(
                call("one", "list_files"),
                call("missing", "read_file", file_id=a),
                call("question", "ask_user", **ask()["arguments"]),
                call("after", "list_files"),
            ),
            call("fixed", "read_file", file_id=a, version=1),
            answer("已找到。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("read-and-ask", "查目录后询问我"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert len(script.requests) == 1 and not charges(tmp_path)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        observed(client, run, "completed")
    assert len(script.requests[1]["messages"]) == 2
    assert reads(tmp_path) == [("read.1", None), ("read.2", a)]
    assert [len(keys) for keys in charges(tmp_path)] == [1]
    assert [f["reason"] for f in facts(script.requests[1])["tool_feedback"]] == [
        "invalid_arguments",
        "interrupted",
    ]


@pytest.mark.parametrize("followup", ["answer", "repeat", "mixed"])
def test_exhausted_external_keeps_only_the_observed_result_across_takeover(
    tmp_path, monkeypatch, followup
):
    from test_chat_support import _capture_services, _take_over
    from test_chat_tool_planning import ModelScript
    from test_chat_web_sources import QUOTE, ROW
    from test_public_search import mode, web

    pid, _, _ = setup_library(tmp_path) if followup == "mixed" else setup(tmp_path, None)
    requests = []
    first = web("FastAPI")
    last = None
    if followup == "repeat":
        last = web("FastAPI")
    elif followup == "mixed":
        # A local limit in the first group cannot close an independent web result.
        first = batch(
            call("local", "search_materials", query="quartzsignal"),
            call("other", "search_materials", query="another"),
            call("summary", "search_web_summaries", query="FastAPI"),
        )
        last = batch(
            call("hidden", "search_materials", query="HiddenMarker"),
            call("again", "search_web_summaries", query="FastAPI"),
        )
    steps = iter([first, web("PrivateMarker"), last])
    script = ModelScript(lambda *_: next(steps, None))
    services = _capture_services(monkeypatch)
    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        web=lambda q: requests.append(q) or [ROW],
        gateway_options={"max_external": 1, "max_searches": 1},
        start_worker=False,
    ) as client:
        mode(client, "public")
        run = submit(
            client, base(pid), spec("last-web", "请查阅 FastAPI 官方文档", web_requested=True)
        )
        (service,) = services
        owner = service.claim()
        original = service.execute(owner)
        assert original.reason is None
        current = _take_over(service, owner)
        restored = service.execute(current)
        assert service.finish(current, restored)
        page = observed(client, run, "completed")
        if followup != "answer":
            assert page["reason"] == "partial"
        else:
            assert output(client, run)["external_sources"][0]["quote"] == QUOTE
    assert requests == ["FastAPI"] and not charges(tmp_path)
    if followup == "mixed":
        assert script.packets[1]["tool_feedback"] == [
            dict(ordinal=1, status="not_executed", reason="budget_exhausted")
        ]
    assert script.stages == ["decide"] * 3 + (["verify"] if followup == "answer" else [])
    assert rows(
        tmp_path, "SELECT step FROM runtime_call_attempts WHERE step GLOB 'external.*'"
    ) == [("external.1",)]
    assert all(
        "search_web_summaries" not in {t["name"] for t in p["tools"]} for p in script.packets[1:3]
    )
    assert len(script.requests[2]["messages"]) == 2
    assert "PrivateMarker" not in str(script.requests) + str(plan(tmp_path, 1))
    packet = script.packets[2]
    assert packet["tool_feedback"] == [
        dict(ordinal=0, status="not_executed", reason="budget_exhausted")
    ]
    assert packet["tool_results"] == script.packets[1]["tool_results"]


def test_summary_only_grant_stays_hidden_after_last_external_start(tmp_path):
    from test_chat_tool_planning import HIT, WEB_PROMPT, WEB_QUERY, ModelScript
    from test_public_search import web

    pid, _, _ = setup(tmp_path, None)
    requests = []
    script = ModelScript(lambda *_: web(WEB_QUERY))
    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        web=lambda q: requests.append(q) or [HIT],
        gateway_options={"max_external": 1},
    ) as client:
        set_web(client, True)
        run = submit(client, base(pid), spec("single-web", WEB_PROMPT, tools=["web"]))
        assert observed(client, run, "failed")["reason"] == "model_output_invalid"
    assert requests == [WEB_QUERY] and len(script.requests) == 2
    assert plan(tmp_path, 1)["items"][0]["blocked"] == "tool_not_visible"
    assert not charges(tmp_path)


def test_granted_web_revoked_while_group_in_flight(tmp_path):
    from test_chat_web_sources import PROMPT

    pid, _, _ = setup(tmp_path, None)
    attempts = []

    class Revoked(NativeScript):
        def __call__(self, request):
            result = super().__call__(request)
            set_web(client, False)
            return result

    script = Revoked(
        [batch(call("web", "search_web_summaries", query="North Quay"), call("list", "list_files"))]
    )
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda q: attempts.append(q) or []
    ) as client:
        set_web(client, True)
        run = submit(client, base(pid), spec("withdraw", PROMPT, tools=["web"]))
        observed(client, run, "interrupted")
    assert any(t["function"]["name"] == "search_web_summaries" for t in script.requests[0]["tools"])
    assert (
        len(script.requests) == 1 and not reads(tmp_path) and not attempts and not charges(tmp_path)
    )


@pytest.mark.parametrize("second", ["missing_identity", "independent_progress"])
def test_correction_cannot_be_renewed_after_rearranging_the_group(tmp_path, second):
    pid, _, _ = setup(tmp_path, None)
    a = seed(tmp_path, pid, "A.md", "内容A")
    b = seed(tmp_path, pid, "B.md", "内容B")
    replies = [call("bad", "read_file", file_id=a)]
    if second == "missing_identity":
        replies.append(call("again", "read_file", version=1))
    else:
        replies.extend(
            [
                batch(
                    call("ok", "list_files"),
                    call("again", "read_file", file_id=a, version=1, offset=-1),
                ),
                batch(
                    call("new-id", "read_file", file_id=a, version=1),
                    call("other", "read_file", file_id=b, version=1),
                ),
            ]
        )
    script = NativeScript([*replies, answer("未完成。")])
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("renew", "核对文件"))
        observed(client, run, "completed")
    assert [len(keys) for keys in charges(tmp_path)] == [1]
    if second == "missing_identity":
        assert len(script.requests) == 2 and not reads(tmp_path)
    else:
        assert reads(tmp_path) == [("read.1", None), ("read.2", b)]


@pytest.mark.parametrize("unknown", [None, "f" * 32])
def test_resolved_anonymous_read_does_not_spend_another_files_repair(tmp_path, unknown):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    initial = {"version": 1} if unknown is None else {"file_id": unknown}
    script = NativeScript(
        [
            call("no-target", "read_file", **initial),
            batch(
                call("first", "read_file", file_id=a, version=1),
                call("question", "ask_user", **ask()["arguments"]),
            ),
            call("second", "read_file", file_id=b),
            call("second-fixed", "read_file", file_id=b, version=1),
            answer("已查看。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("resolved", "先看第一份文件，问我后再看第二份"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
    assert reads(tmp_path) == [("read.1", a)]
    with chat_client(tmp_path, url, script=script) as client:
        continue_after_restart(client, url, run=run)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        observed(client, run, "completed")
    first, second = [plan(tmp_path, n)["items"][0]["correction_key"] for n in (0, 2)]
    assert charges(tmp_path) == [[first], [second]] and first != second
    assert reads(tmp_path) == [("read.1", a), ("read.2", b)]
    assert len(script.requests) == 5
    if unknown:
        assert unknown not in str(plan(tmp_path))


@pytest.mark.parametrize("initially_unknown", [False, True])
@pytest.mark.parametrize("anonymous_first", [False, True])
def test_dropped_id_cannot_move_failure_to_a_repaired_file_on_takeover(
    tmp_path, initially_unknown, anonymous_first
):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    missing_a = call("one", "read_file", file_id=a)
    initial = (
        batch(call("no-id", "read_file", version=1), missing_a)
        if initially_unknown
        else batch(missing_a, call("two", "read_file", file_id=b))
    )
    repair = [
        call("done", "read_file", file_id=b, version=1),
        call("dropped", "read_file", version=1),
    ]
    if anonymous_first:
        repair.reverse()
    script = NativeScript(
        [
            initial,
            batch(*repair, call("question", "ask_user", **ask()["arguments"])),
            call("try-again", "read_file", file_id=a, version=1),
            answer("不得再次执行。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("dropped", "核对两份文件后问我"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
    assert reads(tmp_path) == [("read.1", b)]
    with chat_client(tmp_path, url, script=script) as client:
        continue_after_restart(client, url, run=run)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        page = observed(client, run, "completed")
    one, two = [item["correction_key"] for item in plan(tmp_path)["items"]]
    assert one != two and charges(tmp_path) == [sorted([one, two])]
    assert reads(tmp_path) == [("read.1", b)]
    assert plan(tmp_path, 2)["items"][0]["blocked"] == "correction_exhausted"
    assert len(script.requests) == 3 and page["reason"] == "partial"


def test_unverified_targets_share_only_their_original_action_and_omissions(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = NativeScript(
        [
            batch(call("no-id", "read_file", version=1), call("no-query", "search_files")),
            batch(
                call("guess", "read_file", file_id="e" * 32),
                call("blank", "search_files", query=""),
            ),
            answer("不得继续。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("fallback", "查找并读取文件"))
        observed(client, run, "completed")
    first, second = [[it["correction_key"] for it in plan(tmp_path, n)["items"]] for n in (0, 1)]
    assert len(set(first)) == 2 and first == second
    assert charges(tmp_path) == [sorted(first)] and not reads(tmp_path)
    assert len(script.requests) == 2


def test_anonymous_repair_keeps_original_omissions_across_new_review_and_wait(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = NativeScript(
        [
            review("开始", missing=["整理计划"]),
            call("no-id", "read_file", version=1),
            review("开始", missing=["选择教材"]),
            call("question", "ask_user", **ask()["arguments"]),
            call("guess", "read_file", file_id="e" * 32),
            answer("不得继续。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("original", "开始整理计划，再选择教材"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
    with chat_client(tmp_path, url, script=script) as client:
        continue_after_restart(client, url, run=run)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        observed(client, run, "completed")
    assert len(script.requests) == 5 and not reads(tmp_path)
    assert facts(script.requests[1])["missing"] == ["整理计划"]
    assert facts(script.requests[4])["missing"] == ["选择教材"]
    original = plan(tmp_path, 1)["items"][0]["correction_key"]
    assert plan(tmp_path, 4)["items"][0]["correction_key"] == original
    assert charges(tmp_path).count([original]) == 1


def test_anonymous_failure_identified_on_repair_stops_only_that_file(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    a, b = [seed(tmp_path, pid, k + ".md", "内容" + k) for k in "AB"]
    script = NativeScript(
        [
            call("no-id", "read_file", version=1),
            batch(call("fail-again", "read_file", file_id=a), call("list", "list_files")),
            batch(
                call("exhausted", "read_file", file_id=a, version=1),
                call("independent", "read_file", file_id=b, version=1),
            ),
            answer("只读到一份。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("identified", "看看两份文件"))
        observed(client, run, "completed")
    assert [len(keys) for keys in charges(tmp_path)] == [1]
    assert reads(tmp_path) == [("read.1", None), ("read.2", b)]
    assert plan(tmp_path, 2)["items"][0]["blocked"] == "correction_exhausted"


@pytest.mark.parametrize(
    "bad", [{"extra": "private"}, {"offset": "private"}, {"version": 1, "extra": "private"}]
)
def test_unsafe_arguments_drop_whole_group_but_keep_safe_feedback(tmp_path, bad):
    pid, _, _ = setup(tmp_path, None)
    a = seed(tmp_path, pid, "A.md", "内容A")
    b = seed(tmp_path, pid, "B.md", "内容B")
    script = NativeScript(
        [
            batch(
                call("valid", "list_files"),
                call("missing", "read_file", file_id=a),
                call("bad", "read_file", file_id=b, **bad),
                reasoning_content="private thought",
            ),
            answer("目录查完。"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("bad-field", "查目录并读两份文件"))
        observed(client, run, "completed")
    retry = script.requests[1]
    assert len(retry["messages"]) == 2 and "private" not in str(retry)
    assert reads(tmp_path) == [("read.1", None)] and "private" not in str(plan(tmp_path))
    assert [row["missing"] for row in facts(retry)["tool_feedback"]] == [
        ["version"],
        [] if "version" in bad else ["version"],
    ]
    assert len(charges(tmp_path)) == 1


@pytest.mark.parametrize("takeover", [False, True])
@pytest.mark.parametrize("other_file", [False, True])
def test_unresolved_read_survives_independent_receipt_and_answer(
    tmp_path, monkeypatch, takeover, other_file
):
    from test_chat_support import _capture_services, _take_over

    pid, _, _ = setup(tmp_path, None)
    a, b = [seed(tmp_path, pid, k + ".md", "复习" + k) for k in "AB"]
    replies = [
        call("bad", "read_file", file_id=a),
        batch(
            call("again", "read_file", file_id=a, version=1, offset=-1),
            call("ok", "read_file", file_id=b, version=1)
            if other_file
            else call("ok", "list_files"),
        ),
    ]
    if other_file:
        replies += [
            answer(
                dict(
                    text="复习B。", citations=[dict(file_id=b, version=1, offset=0, quote="复习B")]
                )
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    else:
        replies.append(answer("核对完成。"))
    script = NativeScript(replies)
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as client:
        prompt = "请读取 A.md 和 B.md" if other_file else "请读取 A.md"
        run = submit(client, base(pid), spec("unresolved", prompt))
        (service,) = services
        owner = service.claim()
        result = service.execute(owner)
        if takeover:
            owner = _take_over(service, owner)
            result = service.execute(owner)
        assert service.finish(owner, result)
        page = observed(client, run, "completed")
        saved = output(client, run)
    assert reads(tmp_path) == [("read.1", b if other_file else None)]
    assert len(script.requests) == len(replies) and len(charges(tmp_path)) == 1
    assert page["reason"] == "partial"
    assert (
        "文件" in saved["text"] and "未能读取" in saved["text"] and "核对完成" not in saved["text"]
    )
    if other_file:
        assert "复习B" in saved["text"] and [x["file_id"] for x in saved["file_sources"]] == [b]


@pytest.mark.parametrize("mixed", [False, True])
def test_only_available_repairs_are_offered_and_charged(tmp_path, mixed):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "内容")
    read = call("read", "read_file", file_id=fid)
    script = NativeScript(
        [
            batch(read, call("search", "search_files")) if mixed else read,
            call("directory", "list_files"),
            answer("核对完成。"),
        ]
    )
    with chat_client(
        tmp_path, base(pid), script=script, gateway_options={"max_model_calls": 3}
    ) as client:
        run = submit(client, base(pid), spec("last-read", "请读取 A.md"))
        page = observed(client, run, "completed")
        saved = output(client, run)
    retry = script.requests[1]
    offered = {spec["function"]["name"] for spec in retry["tools"]}
    assert "list_files" in offered and "read_file" not in offered
    expected = [[plan(tmp_path)["items"][1]["correction_key"]]] if mixed else []
    assert charges(tmp_path) == expected
    assert len(retry["messages"]) == 2 and "read_file" not in str(retry["messages"])
    assert [item.get("missing") for item in facts(retry).get("tool_feedback", [])] == (
        [["query"]] if mixed else []
    )
    if not mixed:
        assert facts(retry).get("blocked") != "invalid_arguments"
    assert reads(tmp_path) == [("read.1", None)]
    assert page["reason"] == "partial" and "未能读取" in saved["text"]


@pytest.mark.parametrize("matched_first", [False, True])
@pytest.mark.parametrize("takeover", [False, True])
def test_read_completed_in_same_group_needs_no_additional_repair(
    tmp_path, monkeypatch, matched_first, takeover
):
    from test_chat_support import _capture_services, _take_over

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "复习A")
    missing = call("missing", "read_file", file_id=fid)
    matched = call("matched", "read_file", file_id=fid, version=1)
    script = NativeScript(
        [
            batch(matched, missing) if matched_first else batch(missing, matched),
            answer(
                dict(
                    text="复习A。",
                    citations=[dict(file_id=fid, version=1, offset=0, quote="复习A")],
                )
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as client:
        run = submit(client, base(pid), spec("already-read", "请读取 A.md"))
        (service,) = services
        owner = service.claim()
        result = service.execute(owner)
        if takeover:
            owner = _take_over(service, owner)
            result = service.execute(owner)
        assert service.finish(owner, result)
        page = observed(client, run, "completed")
        saved = output(client, run)
    assert reads(tmp_path) == [("read.1", fid)] and not charges(tmp_path)
    assert page["reason"] is None and saved["text"] == "复习A。"
    assert "tool_feedback" not in facts(script.requests[1])
    assert "blocked" not in facts(script.requests[1]) and len(script.requests) == 3


def test_file_correction_identity_observes_frozen_grant(tmp_path):
    from study_route.activities import tool_scope
    from study_route.workspace_files import store

    pid, _, other = setup(tmp_path, None)
    a = seed(tmp_path, pid, "A.md", "甲")
    b = seed(tmp_path, other, "B.md", "乙")
    d = seed(tmp_path, pid, "D.md", "丁")
    with chat_client(tmp_path, base(pid), script=NativeScript([answer("你好")])) as client:
        run = submit(client, base(pid), spec("grant", "你好"))
        observed(client, run, "completed")
        c = seed(tmp_path, pid, "C.md", "丙")
        with closing(connect(tmp_path)) as db:
            scope = tool_scope.stored_scope(db, run.rsplit("/", 1)[1])
            assert store.scoped_file_id(db, scope, a) == a
            assert store.scoped_file_id(db, scope, b) is None
            assert store.scoped_file_id(db, scope, c) is None
            paths = {"A.md", "B.md", "C.md", "D.md"}
            assert store.scoped_file_ids(db, scope, paths) == {"A.md": a, "D.md": d}
            seed(tmp_path, pid, "D.md", "新版", version=2, file_id=d)
            assert store.scoped_file_ids(db, scope, paths) == {"A.md": a}
            set_access(client, pid, False)
            with pytest.raises(gateway.Failure, match="scope_changed"):
                store.scoped_file_id(db, scope, a)
            with pytest.raises(gateway.Failure, match="scope_changed"):
                store.scoped_file_ids(db, scope, paths)


@pytest.mark.parametrize("mixed", [False, True])
def test_answer_repair_takeover_uses_only_dispatched_feedback(tmp_path, monkeypatch, mixed):
    from test_chat_support import _capture_services, _take_over

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "内容")
    read = call("read", "read_file", file_id=fid)
    script = NativeScript(
        [
            batch(read, call("search", "search_files")) if mixed else read,
            answer(dict(text="PRIVATE", citations=[], bad=True)),
            answer(dict(text="声称完成。", citations=[])),
        ]
    )
    services = _capture_services(monkeypatch)
    send = gateway.Execution._send

    def interrupt(self, step, *args, **kwargs):
        if step == "answer.2":
            raise gateway.Failure("external_result_unknown")
        return send(self, step, *args, **kwargs)

    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        start_worker=False,
        gateway_options={"max_model_calls": 3},
    ) as client:
        run = submit(client, base(pid), spec("answer-repair", "请读取 A.md"))
        (service,) = services
        old = service.claim()
        with monkeypatch.context() as patch:
            patch.setattr(gateway.Execution, "_send", interrupt)
            assert service.execute(old).reason == "external_result_unknown"
        assert len(script.requests) == 2
        before = facts(script.requests[1])
        assert [item["missing"] for item in before.get("tool_feedback", [])] == (
            [["query"]] if mixed else []
        )
        current = _take_over(service, old)
        result = service.execute(current)
        assert result.reason is None
        assert service.finish(current, result)
        page = observed(client, run, "completed")
        saved = output(client, run)
    assert page["reason"] == "partial" and "未能读取" in saved["text"]
    assert len(script.requests) == 3 and "tools" not in script.requests[2]
    assert facts(script.requests[2]) == before
    assert "PRIVATE" not in str(script.requests) + str(saved) + str(plan(tmp_path, 1))
    assert not reads(tmp_path)
    assert [len(k) for k in charges(tmp_path)] == ([1, 1] if mixed else [1])


@pytest.mark.parametrize("takeover", [False, True])
@pytest.mark.parametrize("case", ["other", "same", "repair", "both", "wrong_repair"])
def test_material_repair_matches_only_the_requested_page(tmp_path, monkeypatch, takeover, case):
    from native_chat import NativeResponder, from_passage
    from test_chat_support import _capture_services, _take_over
    from test_materials import pdf_bytes

    from study_route.materials.editions import put

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = put(db, tmp_path, lid, "original.pdf", pdf_bytes("Alpha", "Beta"))

    def read(cid, page, **args):
        return call(cid, "read_material_page", material_id=doc.material_id, page=page, **args)

    def respond(packet):
        if not packet["tool_results"]:
            missing = read("bad", 1, view="PRIVATE")
            valid = read("read-two", 2)
            if case == "wrong_repair":
                return missing if len(script.requests) == 1 else valid
            if case == "same":
                return batch(valid, read("same", 2, view="PRIVATE"))
            if case == "both":
                return batch(missing, read("also-bad", 2, view="PRIVATE"), valid)
            return batch(missing, valid)
        if case == "repair" and len(packet["tool_results"]) == 1:
            return read("read-one", 1)
        return from_passage(packet)

    script = NativeResponder(respond)
    services = _capture_services(monkeypatch)
    with chat_client(
        tmp_path, base(pid), [doc.material_id], script=script, start_worker=False
    ) as client:
        run = submit(client, base(pid), spec("page-match", "请读指定页"))
        (service,) = services
        owner = service.claim()
        result = service.execute(owner)
        if takeover:
            owner = _take_over(service, owner)
            result = service.execute(owner)
        assert service.finish(owner, result)
        page = observed(client, run, "completed")
        saved = output(client, run)
    incomplete = case in ("other", "both", "wrong_repair")
    assert page["reason"] == ("partial" if incomplete else None)
    assert ("未能读取" in saved["text"]) is incomplete
    assert "Beta" in saved["text"]
    assert [src["page"] for src in saved["sources"]] == [2]
    assert "PRIVATE" not in str(plan(tmp_path)) + str(script.requests)
    assert [i["ordinal"] for i in script.packets[1].get("tool_feedback", [])] == (
        [] if case == "same" else [0]
    )
    assert [len(group) for group in charges(tmp_path)] == ([] if case == "same" else [1])
    decisions = 3 if case in ("repair", "wrong_repair") else 2
    assert script.stages == ["decide"] * decisions + ["verify"]
    assert [
        row[0]
        for row in rows(
            tmp_path,
            """
      SELECT json_extract(checkpoint, '$.information.page_ref.page') FROM runtime_calls
      WHERE step GLOB 'read.*' ORDER BY rowid""",
        )
    ] == ([2, 1] if case == "repair" else [2])


@pytest.mark.parametrize(
    "changed", [{}, {"page": 2}, {"page": 2**40}, {"page": 1, "extra": "PRIVATE"}]
)
def test_page_argument_changes_cannot_renew_the_material_repair(tmp_path, changed):
    from test_materials import pdf_bytes

    from study_route.materials.editions import put

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = put(db, tmp_path, lid, "original.pdf", pdf_bytes("Alpha", "Beta"))
    script = NativeScript(
        [
            call("bad", "read_material_page", material_id=doc.material_id, page=1, view="PRIVATE"),
            call(
                "again",
                "read_material_page",
                material_id=doc.material_id,
                view="PRIVATE",
                **changed,
            ),
            answer("不应继续"),
        ]
    )
    with chat_client(tmp_path, base(pid), [doc.material_id], script=script) as client:
        run = submit(client, base(pid), spec("page-limit", "请读第 1 页"))
        page = observed(client, run, "completed")
    assert page["reason"] == "partial" and len(script.requests) == 2
    first, second = [plan(tmp_path, n)["items"][0] for n in (0, 1)]
    assert first["correction_key"] == second["correction_key"]
    assert charges(tmp_path) == [[first["correction_key"]]]
    assert "PRIVATE" not in str((first, second, script.requests))
    assert not reads(tmp_path)


@pytest.mark.parametrize("change, after", [("replace", 1), ("replace", 2), ("revoke", 2)])
def test_material_repair_requires_the_original_authority(tmp_path, change, after):
    from study_route.materials.editions import put

    pid, lid, doc = setup_library(tmp_path)

    class ChangeScope(NativeScript):
        def __call__(self, request):
            result = super().__call__(request)
            if len(self.requests) == after:
                if change == "replace":
                    with closing(connect(tmp_path)) as db, db:
                        put(db, tmp_path, lid, "private33.txt", b"Replacement")
                else:
                    put_selection(
                        client,
                        base(pid) + "/chat-library-selection/private-chat",
                        json=dict(mode="none", library_ids=[]),
                    ).raise_for_status()
            return result

    script = ChangeScope(
        [
            call("bad", "read_material_page", material_id=doc.material_id, page=1, view="PRIVATE"),
            call("corrected", "read_material_page", material_id=doc.material_id, page=1),
        ]
    )
    with chat_client(tmp_path, base(pid), [doc.material_id], script=script) as client:
        run = submit(client, base(pid), spec("page-auth", "请读第 1 页"))
        if change == "replace":
            assert observed(client, run, "failed")["reason"] == "scope_changed"
        else:
            observed(client, run, "interrupted")
    assert len(script.requests) == after and not reads(tmp_path)
    assert [len(group) for group in charges(tmp_path)] == ([1] if after == 2 else [])
    assert all(
        value not in str(script.requests) for value in ("PRIVATE", "Replacement", "REV-TEXT")
    )


@pytest.mark.parametrize("takeover", [False, True])
@pytest.mark.parametrize("tail_first", [False, True])
@pytest.mark.parametrize("offset", [2, 8])
def test_terminal_slice_cannot_repair_a_missing_file_start(
    tmp_path, monkeypatch, offset, tail_first, takeover
):
    from test_chat_support import _capture_services, _take_over

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "甲乙丙")
    missing = call("start", "read_file", file_id=fid, offset=0)
    tail = call("tail", "read_file", file_id=fid, version=1, offset=offset)
    replies = [batch(tail, missing) if tail_first else batch(missing, tail)]
    if offset == 2:
        replies.extend(
            [
                answer(
                    dict(text="丙", citations=[dict(file_id=fid, version=1, offset=2, quote="丙")])
                ),
                answer(
                    dict(
                        answers_question=True,
                        checks=[dict(claim=0, verdict="supported", sources=[0])],
                    )
                ),
            ]
        )
    else:
        replies.append(answer("已读开头。"))
    script = NativeScript(replies)
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as client:
        run = submit(client, base(pid), spec("tail-only", "请读取 A.md 的开头和末尾"))
        (service,) = services
        owner = service.claim()
        result = service.execute(owner)
        if takeover:
            owner = _take_over(service, owner)
            result = service.execute(owner)
        assert service.finish(owner, result)
        page = observed(client, run, "completed")
        saved = output(client, run)
    ordinal = int(tail_first)
    assert [item["ordinal"] for item in facts(script.requests[1]).get("tool_feedback", [])] == [
        ordinal
    ]
    assert plan(tmp_path)["items"][ordinal]["correction_key"] in charges(tmp_path)[0]
    assert page["reason"] == "partial" and "未能读取" in saved["text"]
    assert "已读开头" not in saved["text"] and ("丙" in saved["text"]) == (offset == 2)
    assert reads(tmp_path) == [("read.1", fid)] and len(script.requests) == len(replies)


@pytest.mark.parametrize("related", [True, False])
def test_page_repair_rechecks_only_its_edition_at_dispatch(tmp_path, monkeypatch, related):
    from study_route.materials.editions import put

    pid, lid, doc = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        other = put(db, tmp_path, lid, "other.txt", b"Unrelated")
    script = NativeScript(
        [
            call("bad", "read_material_page", material_id=doc.material_id, page=1, view="PRIVATE"),
            answer("未读取。"),
        ]
    )
    send = gateway.Execution._send
    changed = []

    def replace_before_send(self, step, *args, **kwargs):
        if step == "plan.1":
            with closing(connect(tmp_path)) as db, db:
                name = "private33.txt" if related else "other.txt"
                changed.append(put(db, tmp_path, lid, name, b"Replacement").material_id)
        return send(self, step, *args, **kwargs)

    monkeypatch.setattr(gateway.Execution, "_send", replace_before_send)
    with chat_client(
        tmp_path, base(pid), [doc.material_id, other.material_id], script=script
    ) as client:
        run = submit(client, base(pid), spec("dispatch-page", "请读第 1 页"))
        if related:
            assert observed(client, run, "failed")["reason"] == "scope_changed"
        else:
            assert observed(client, run, "completed")["reason"] == "partial"
    assert changed == [doc.material_id if related else other.material_id]
    assert len(script.requests) == (1 if related else 2) and not reads(tmp_path)
    assert len(charges(tmp_path)) == (0 if related else 1)
    assert all(
        value not in str(script.requests) for value in ("PRIVATE", "Replacement", "REV-TEXT")
    )


@pytest.mark.parametrize("case", ["answer", "takeover", "write", "web", "group", "empty", "later"])
def test_last_local_search_only_allows_a_verified_answer(tmp_path, monkeypatch, case):
    from test_chat_support import _capture_services, _take_over
    from test_chat_tool_planning import NOTE, PROMPT, ModelScript

    pid, doc, _ = setup(tmp_path)
    hidden = call("hidden-id", "search_materials", query="PrivateMarker")
    if case == "web":
        hidden = call("hidden-id", "search_web_summaries", query="PrivateMarker")
    if case == "group":
        hidden = batch(hidden, call("another", "search_materials", query="Unpaired"))
    replies = [
        call("first", "search_materials", query="月标"),
        call("last", "search_materials", query="纸轮" if case != "empty" else "不存在的词"),
    ]
    if case == "later":
        replies.append(call("other", "list_files"))
    position = len(replies)
    replies.append(hidden)
    if case == "write":
        replies.append(
            call("write", "write_file", operation="create", path="X.md", content="未授权")
        )
    steps = iter(replies)
    script = ModelScript(lambda *_: next(steps, None))
    services = _capture_services(monkeypatch)
    request = spec(
        "last-local",
        PROMPT,
        tools=["materials"],
        material_ids=[doc["id"]],
        editions={doc["id"]: doc["version"]},
    )
    bind = gateway.Execution.bind_item

    def crash(self, step, ordinal, child):
        bind(self, step, ordinal, child)
        if step == "plan.2":
            raise PowerLoss

    with chat_client(tmp_path, base(pid), [doc["id"]], script=script, start_worker=False) as client:
        run = submit(client, base(pid), request)
        (service,) = services
        owner = service.claim()
        if case == "takeover":
            with monkeypatch.context() as patch:
                patch.setattr(gateway.Execution, "bind_item", crash)
                with pytest.raises(PowerLoss):
                    service.execute(owner)
            owner = _take_over(service, owner)
        result = service.execute(owner)
        assert service.finish(owner, result)
        if case in {"answer", "takeover"}:
            observed(client, run, "completed")
            assert output(client, run)["sources"][0]["quote"] == NOTE
            assert script.stages == ["decide"] * 4 + ["verify"]
        else:
            assert observed(client, run, "failed")["reason"] == "model_output_invalid"
    assert "search_materials" in {t["name"] for t in script.packets[1]["tools"]}
    assert "search_materials" not in {t["name"] for t in script.packets[position]["tools"]}
    assert rows(
        tmp_path, "SELECT step FROM runtime_call_attempts WHERE step GLOB 'search.*' ORDER BY step"
    ) == [("search.1",), ("search.2",)]
    assert not rows(tmp_path, "SELECT effect_id FROM runtime_effects")
    assert "PrivateMarker" not in str(script.requests) + str(plan(tmp_path, position))
    if case in {"answer", "takeover", "write"}:
        assert len(script.requests) == (4 if case == "write" else 5)
        assert "hidden-id" not in str(script.requests[3:])
        assert not script.requests[3].get("tools")
        assert [m["role"] for m in script.requests[3]["messages"]] == ["system", "user"]
        assert script.packets[3]["tool_feedback"] == [
            dict(ordinal=0, status="not_executed", reason="budget_exhausted")
        ]
        assert script.packets[3]["passages"] == script.packets[2]["passages"]
        assert not charges(tmp_path)
    else:
        assert len(script.requests) == position + 1
        assert plan(tmp_path, position)["items"][0]["blocked"] == "tool_not_visible"


def test_last_local_search_rechecks_consent_before_answer(tmp_path, monkeypatch):
    from study_route.source_library import selection

    pid, _, doc = setup_library(tmp_path)
    script = NativeScript(
        [
            call("first", "search_materials", query="quartzsignal"),
            call("hidden-id", "search_materials", query="PrivateMarker"),
            answer("不应发出"),
        ]
    )
    send = gateway.Execution._send

    def revoke(self, step, *args, **kwargs):
        if step == "answer.2":
            with closing(connect(tmp_path)) as db, db:
                selection.set_selection(db, pid, "private-chat", "none", [])
        return send(self, step, *args, **kwargs)

    monkeypatch.setattr(gateway.Execution, "_send", revoke)
    with chat_client(
        tmp_path, base(pid), [doc.material_id], script=script, gateway_options={"max_searches": 1}
    ) as client:
        run = submit(client, base(pid), spec("revoke-search", "请从资料中找出暗号"))
        observed(client, run, "interrupted")
    assert len(script.requests) == 2
    assert "REV-TEXT" in str(script.requests[1])
    assert "PrivateMarker" not in str(plan(tmp_path, 1))


@pytest.mark.parametrize(
    "case",
    [
        "answer",
        "takeover",
        "unrelated",
        "web",
        "write",
        "pending",
        "create",
        "delete",
        "remember",
        "unknown",
    ],
)
def test_hidden_group_after_library_lookup(tmp_path, monkeypatch, case):
    from test_chat_support import _capture_services, _take_over
    from test_chat_tool_planning import ModelScript

    from study_route.materials.editions import put

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "other.txt", b"Another document")
    second = {"web": "search_web_summaries", "write": "write_file"}.get(case, "search_materials")
    steps = iter(
        [
            batch(
                call("one", "search_materials", query="quartzsignal"),
                call("two", "search_materials", query="REV-TEXT"),
            ),
            call("list", "kb_files", name="other" if case == "unrelated" else ""),
            batch(
                call("hidden-one", "search_materials", query="PrivateMarker"),
                call("hidden-two", second, query="UnpairedMarker"),
            ),
        ]
    )
    script = ModelScript(lambda *_: next(steps, None))
    services = _capture_services(monkeypatch)
    if case == "unknown":
        from study_route.runtime import effects

        monkeypatch.setattr(effects, "declined_files", lambda *_: None)
    prompt = "根据资料查找暗号" + {
        "pending": "并保存为结果.md",
        "create": "并整理成文件",
        "delete": "并删除文件旧.md",
        "remember": "并记住我喜欢每次先看例子",
    }.get(case, "")
    bind = gateway.Execution.bind_item

    def crash(self, step, ordinal, child):
        bind(self, step, ordinal, child)
        if step == "plan.2" and ordinal == 1:
            raise PowerLoss

    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as client:
        if case == "write":
            set_access(client, pid, False)
        run = submit(client, base(pid), spec("hidden-group", prompt))
        (service,) = services
        owner = service.claim()
        if case == "takeover":
            with monkeypatch.context() as patch:
                patch.setattr(gateway.Execution, "bind_item", crash)
                with pytest.raises(PowerLoss):
                    service.execute(owner)
            owner = _take_over(service, owner)
        assert service.finish(owner, service.execute(owner))
        before = script.packets[2]
        assert before["passages"] and before["tool_results"][-1]["data"]["files"]
        assert not {second, "search_materials"} & {t["name"] for t in before["tools"]}
        if case in {"answer", "takeover"}:
            observed(client, run, "completed")
            assert output(client, run)["sources"][0]["quote"] == "quartzsignal REV-TEXT"
            assert script.stages == ["decide"] * 4 + ["verify"]
            final = script.requests[3]
            assert not final.get("tools")
            assert [m["role"] for m in final["messages"]] == ["system", "user"]
            assert script.packets[3]["passages"] == before["passages"]
            assert script.packets[3]["tool_results"] == before["tool_results"]
            assert script.packets[3]["tool_feedback"] == [
                dict(ordinal=i, status="not_executed", reason="budget_exhausted") for i in range(2)
            ]
            assert "hidden-one" not in str(script.requests[3:])
            assert "hidden-two" not in str(script.requests[3:])
        else:
            assert observed(client, run, "failed")["reason"] == "model_output_invalid"
            assert len(script.requests) == 3
    for marker in ("PrivateMarker", "UnpairedMarker"):
        assert marker not in str(script.requests) + str(plan(tmp_path, 2))
    assert not rows(tmp_path, "SELECT effect_id FROM runtime_effects")
    assert rows(
        tmp_path, "SELECT step FROM runtime_call_attempts WHERE step GLOB 'search.*' ORDER BY step"
    ) == [("search.1",), ("search.2",)]
    assert reads(tmp_path) == [("read.1", None)] and not charges(tmp_path)


@pytest.mark.parametrize("replay", [False, True])
def test_first_visible_search_limit_does_not_close_other_tools(replay):
    from types import SimpleNamespace

    from study_route.activities import task_inputs
    from study_route.agent import group_execution

    item = dict(ordinal=0, state="blocked", blocked="budget_exhausted", tool="search_materials")
    sibling = dict(ordinal=1, state="bound", tool="kb_files")
    node = task_inputs.key("turn", "plan.2")
    run = SimpleNamespace(
        ex=SimpleNamespace(tid="turn", checkpoint=lambda _: dict(items=[item, sibling])),
        calls=[SimpleNamespace(name=x["tool"]) for x in (item, sibling)],
        denied=frozenset(),
        offered={"search_materials", "kb_files"},
        number=3,
        reported_limits=set(),
        feedback=[],
        answer_only=False,
    )
    outcome, feedback = group_execution.blocked(run, node, item, step=None if replay else "plan.2")
    assert outcome is None and feedback["reason"] == "budget_exhausted"
    assert not run.answer_only


@pytest.mark.parametrize("save", [True, False])
@pytest.mark.parametrize("path", ["提纲.md", "摘录.md"])
def test_goal_repair_exhaustion_keeps_sources_and_still_requires_a_real_save(tmp_path, save, path):
    from native_chat import NativeResponder, from_passage

    pid, _, _ = setup_library(tmp_path)
    action = f"保存为《{path}》"
    prompt = f"摘录资料里的 quartzsignal，标注来源，{action}。"
    goal = dict(quote=action, kind="effect", check="create")
    steps = iter(
        [
            batch(
                call("g1", "declare_goal", items=[goal | {"quote": "未提供的敏感片段"}]),
                call("lookup", "search_materials", query="quartzsignal"),
            ),
            call("g2", "declare_goal", items=[goal | {"check": "错误动作"}]),
        ]
    )

    def respond(packet):
        if step := next(steps, None):
            return step
        source = from_passage(packet)
        if not save:
            return source | {"text": "文件已写入。"}
        if len(script.requests) == 3:
            return call(
                "save",
                "write_file",
                path=path,
                operation="create",
                content=source["text"] + "[1]。",
                citations=source["citations"],
            )
        return source

    script = NativeResponder(respond)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("goal-errors", prompt))
        if save:
            card = observed(client, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["target"] == path
            client.post(run + "/tool-response", json=approve(card)).raise_for_status()
        page = observed(client, run, "completed")
        if save:
            assert not page.get("reason"), output(client, run)
            (receipt,) = page["chat_runtime"]["effects"]
            assert receipt["target"] == path and receipt["can_open"]
            saved = client.get(item(pid, receipt["file_id"], 1)).raise_for_status().text
            assert "quartzsignal REV-TEXT[1]" in saved and "第 1 页" in saved
        else:
            assert page.get("reason") == "partial"
            assert not page["chat_runtime"].get("effects")
            assert "文件已写入" not in output(client, run)["text"]
    assert [len(keys) for keys in charges(tmp_path)] == [1]
    retry, resume = script.packets[1:3]
    assert retry["passages"] == resume["passages"] and resume["passages"]
    assert "declare_goal" in {tool["name"] for tool in retry["tools"]}
    for packet in script.packets[2:]:
        assert "declare_goal" not in {tool["name"] for tool in packet.get("tools", ())}
    assert "write_file" in {tool["name"] for tool in resume["tools"]}
    assert retry["tool_feedback"][0]["goal_issue"] == "quote"
    assert resume["tool_feedback"][0]["goal_issue"] == "effect_check"
    assert resume["tool_feedback"][0]["reason"] == "correction_exhausted"
    for i in (0, 1):
        assert "arguments" not in plan(tmp_path, i)["items"][0]
        assert len(script.requests[i + 1]["messages"]) == 2
    assert "未提供的敏感片段" not in str(script.requests)
    assert "错误动作" not in str(script.requests)
    assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(int(save),)]


@pytest.mark.parametrize("issue", ["items", "retain"])
def test_invalid_goal_does_not_remove_a_prior_read_requirement(tmp_path, issue):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, "课程.md", "未读内容")
    goal = dict(kind="file_slice", quote="课程.md", check="课程.md")
    bad = (
        {"kind": "私有草稿"}
        if issue == "items"
        else dict(quote="总结", kind="answer", check="概括")
    )
    script = NativeScript(
        [
            batch(
                call("register", "declare_goal", items=[goal]),
                call("bad", "declare_goal", items=[bad]),
            ),
            call("duplicate", "declare_goal", items=[goal, goal]),
            answer(
                dict(
                    text="已经全部读完。",
                    citations=[],
                    review=dict(items=[dict(quote="课程.md", status="done")], missing=[]),
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("keep-goal", "读完课程.md 后总结"))
        assert observed(client, run, "completed")["reason"] == "partial"
        assert "已经全部读完" not in output(client, run)["text"]
    assert len(script.requests) == 3 and not reads(tmp_path)
    assert facts(script.requests[1])["tool_feedback"][0]["goal_issue"] == issue
    assert facts(script.requests[2])["items"] == [goal]
    assert "私有草稿" not in str(script.requests)
    assert [len(keys) for keys in charges(tmp_path)] == [1]


@pytest.mark.parametrize("case", ["saved", "takeover", "unread", "reject"])
def test_empty_file_search_after_save_still_requires_verified_delivery(tmp_path, monkeypatch, case):
    from native_chat import NativeResponder, from_passage
    from test_chat_support import _take_over

    pid, _, _ = setup_library(tmp_path)
    prompt = "摘录资料里的 quartzsignal，标注来源，保存为《复习卡.md》。"
    initial = [
        call("source", "search_materials", query="quartzsignal"),
        call("list", "list_files"),
    ]
    if case == "unread":
        prompt += "另请读完课程.md。"
        goal = dict(kind="file_slice", quote="课程.md", check="课程.md")
        initial.append(call("register", "declare_goal", items=[goal]))

    def respond(packet):
        if len(script.requests) == 1:
            return batch(*initial)
        source = from_passage(packet)
        if len(script.requests) == 2:
            return call(
                "save",
                "write_file",
                path="复习卡.md",
                operation="create",
                content=source["text"] + "[1]。",
                citations=source["citations"],
            )
        if len(script.requests) == 3:
            return call("lookup", "search_files", query="quartzsignal")
        return source

    script = NativeResponder(respond)
    with manual_worker(tmp_path, pid, script, monkeypatch) as (client, service):
        run = submit(client, base(pid), spec("post-save", prompt))
        owner = service.claim()
        assert service.finish(owner, service.execute(owner))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["target"] == "复习卡.md"
        assert not rows(tmp_path, "SELECT 1 FROM workspace_file_commits")
        decision = "reject" if case == "reject" else "approve"
        client.post(run + "/tool-response", json=approve(card, decision)).raise_for_status()
        owner = service.claim()
        if case == "takeover":
            read = gateway.Execution.read_tool

            def interrupt_after_search(self, step, start):
                read(self, step, start)
                raise PowerLoss

            with monkeypatch.context() as m:
                m.setattr(gateway.Execution, "read_tool", interrupt_after_search)
                with pytest.raises(PowerLoss):
                    service.execute(owner)
            owner = _take_over(service, owner)
        assert service.finish(owner, service.execute(owner))
        page = observed(client, run, "completed")
        result = output(client, run)
        assert len(reads(tmp_path)) == 2
        assert [len(keys) for keys in charges(tmp_path)] == [1]
        if case == "reject":
            assert not page["chat_runtime"].get("effects") and "文件已保存" not in result["text"]
            assert not rows(tmp_path, "SELECT 1 FROM workspace_file_commits")
            assert script.stages == ["decide"] * 3
            return
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["target"] == "复习卡.md" and receipt["can_open"]
        saved = client.get(item(pid, receipt["file_id"], 1)).raise_for_status().text
        assert "quartzsignal REV-TEXT[1]" in saved and "第 1 页" in saved
        assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]
    assert script.stages[:4] == ["decide"] * 4, result
    resumed = script.packets[3]
    assert [r["status"] for r in resumed["tool_results"] if r["kind"] == "file_list"] == [
        "empty",
        "empty",
    ]
    offered = {tool["name"] for tool in resumed["tools"]}
    assert not {"write_file", "search_files"} & offered
    if case == "unread":
        assert resumed["items"] == [goal] and {"read_file", "list_files"} <= offered
        assert page["reason"] == "partial" and not result["sources"]
    else:
        assert script.stages == ["decide"] * 4 + ["verify"] and not page["reason"]
        assert result["text"] == "文件已保存。\nquartzsignal REV-TEXT"
        assert [source["quote"] for source in result["sources"]] == ["quartzsignal REV-TEXT"]
