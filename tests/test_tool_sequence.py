"""Exercise protocol 3 via disposable ordinary-chat HTTP turns and fixed transports."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from pydantic import BaseModel, ConfigDict
from test_chat_read_tools import request_tool
from test_chat_tool_planning import (
    HIT,
    WEB_PROMPT,
    WEB_QUERY,
    ModelScript,
    calls,
    counting_gateway,
    loopback,
    set_web,
    setup,
    submit,
)
from test_runtime_kernel import observed

from study_route.activities.chat_turn import ChatGateway
from study_route.db import connect
from study_route.tools import ToolDefinition, ToolResult


class Args(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    key: str


def fixture_tool(channel, starts):
    def execute(bound, execution):
        key = bound.arguments["key"]

        def invoke():
            starts.append(key)
            return {"status": key, "private": "receipt-only"}

        if channel == "external":
            saved = execution.external(bound.slot, authorized=bound.authorized, invoke=invoke)
            return ToolResult(channel, receipt=saved, status=saved["status"], refs=("ref-" + key,))

        def read(*args):
            starts.append(key)
            return {"information": {"text": "x" * 12000, "page": 42}, "refs": []}

        saved = execution.read_tool(bound.slot, read)
        return ToolResult(channel, information=saved["information"], refs=("p42",))

    from study_route.tools.catalog import ToolFact

    def project(bound, result):
        return ToolFact("information", result.status, result.refs, result.information or {}, True)

    return ToolDefinition(
        "fixture_" + channel,
        "1.0.0",
        "固定离线工具",
        Args,
        channel,
        lambda view: channel != "external" or view.may_search_web,
        lambda args, ctx: args.model_dump(),
        lambda args, ctx: args,
        execute,
        project=project,
    )


def resume(api, url, wait):
    from chat_activity_client import answer_wait

    run = url.replace("/api/v2/", "/api/").replace("/turns/", "/runs/activity/")
    answer_wait(api, run, "继续").raise_for_status()


@pytest.mark.parametrize(
    "tamper", [None, "tool_version", "slot", "arguments.key", "step", "missing_slot"]
)
def test_continue_and_restore(tmp_path, monkeypatch, tamper):
    pid, _, _ = setup(tmp_path, None)
    starts = []
    # Only the server can select the expanded grant in this fixture.
    monkeypatch.setattr(ChatGateway, "public_web", lambda self, frozen: True, raising=False)
    extra = tuple(fixture_tool(ch, starts) for ch in ("external", "read"))
    plans = iter(
        [
            request_tool("fixture_external", key="empty"),
            request_tool("fixture_read", key="book"),
            request_tool("fixture_external", key="found"),
            {
                "tool": "ask_user",
                "arguments": {"questions": [{"question_id": "detail", "text": "继续吗？"}]},
            },
            None,
        ]
    )
    script = ModelScript(lambda *_: next(plans))
    with loopback(
        tmp_path, counting_gateway(pid, [], script, {}), web=lambda _: [], extra=extra
    ) as api:
        set_web(api, True)
        tid, url = submit(api, pid, prompt=WEB_PROMPT)
        wait = observed(api, url, "waiting_input")
        journal = calls(api, url)
        assert [c["step"] for c in journal["calls"] if not c["step"].startswith("plan.")] == [
            "external.1",
            "read.1",
            "external.2",
            "interaction.1",
        ]
        assert starts == ["empty", "book", "found"]
        results = script.packets[-1]["tool_results"]
        assert [r["status"] for r in results] == ["empty", "ok", "found"]
        # Extension IDs cannot grant access to a passage. A bounded projection
        # can still report the page number and a truncated text excerpt.
        assert not results[1]["refs"] and results[1]["data"]["page"] == 42
        assert len(results[1]["data"].get("text", "")) < 12000 and not results[1]["complete"]
        assert "receipt-only" not in json.dumps([journal, script.packets])
        run = url.replace("/api/v2/", "/api/").replace("/turns/", "/runs/activity/")
        card = api.get(run).json()["chat_runtime"]["pending"]
        if tamper:
            with closing(connect(tmp_path)) as db, db:
                if tamper == "step":
                    db.execute(
                        "UPDATE runtime_calls SET step='plan.7' WHERE turn_id=? AND step='plan.2'",
                        (tid,),
                    )
                elif tamper == "missing_slot":
                    db.execute(
                        "DELETE FROM runtime_calls WHERE turn_id=? AND step='external.1'", (tid,)
                    )
                else:
                    db.execute(
                        "UPDATE runtime_calls SET checkpoint=json_set(checkpoint,?,?) WHERE turn_id=? AND step='plan.2'",
                        ("$." + tamper, "2.0.0" if tamper == "tool_version" else "external.4", tid),
                    )
        if tamper == "step":
            from chat_activity_client import answer_wait

            run = url.replace("/api/v2/", "/api/").replace("/turns/", "/runs/activity/")
            assert not api.get(run).json()["chat_runtime"].get("pending")
            assert answer_wait(api, run, "继续", card=card).status_code == 409
            assert script.plan_calls == 4 and starts == ["empty", "book", "found"]
            return
        resume(api, url, wait)
        if tamper:
            assert observed(api, url, "failed")["reason"] == "model_output_invalid"
            assert script.plan_calls == 4
        else:
            observed(api, url, "completed")
            assert script.packets[-1]["tool_results"][:-1] == results
        assert starts == ["empty", "book", "found"]


def test_repeat_reuses_and_finishes(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    starts = []
    script = ModelScript(
        lambda p, _: None if p.get("blocked") else request_tool("fixture_read", key="same")
    )
    with loopback(
        tmp_path,
        counting_gateway(pid, [], script, {}),
        extra=(fixture_tool("read", starts),),
    ) as api:
        _, url = submit(api, pid)
        observed(api, url, "completed")
    assert starts == ["same"] and script.stages == ["decide"] * 3


def test_summary_rights_remain_single_use(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    script = ModelScript(
        lambda p, _: (
            None if p["tool_results"] else request_tool("search_web_summaries", query=WEB_QUERY)
        )
    )
    with loopback(tmp_path, counting_gateway(pid, [], script, {}), web=lambda _: [HIT]) as api:
        set_web(api, True)
        _, url = submit(api, pid, prompt=WEB_PROMPT)
        assert observed(api, url, "completed")["external_sources"]
    assert script.stages == ["decide", "decide", "verify"]


def test_greeting_does_not_require_web_evidence(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    script = ModelScript(lambda *_: None)
    gate = replace(counting_gateway(pid, [], script, {}), max_model_calls=2)
    with loopback(tmp_path, gate, web=lambda _: []) as api:
        set_web(api, True)
        _, url = submit(api, pid, prompt="你好")
        assert observed(api, url, "completed")["text"] == "离线固定回答。"
    assert script.stages == ["decide"]


def test_two_call_greeting_with_default_library(tmp_path):
    from test_library_revocation import setup_library
    from test_source_library_workflow import finish
    from test_source_library_workflow import submit as send_chat

    pid, _, _ = setup_library(tmp_path)
    base = f"/api/projects/{pid}"
    script = ModelScript(lambda *_: None)
    gate = replace(counting_gateway(pid, [], script, {}), max_model_calls=2)
    with loopback(tmp_path, gate) as api:
        tid = send_chat(api, base, "hello", prompt="你好")
        assert finish(api, base, tid)["text"] == "离线固定回答。"
    assert script.stages == ["decide"]
    assert script.packets[0]["selected_materials"] == 1


def test_packet_retains_question_and_newest_evidence():
    from study_route.activities.tool_steps import fit_packet
    from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context

    packet = {
        "prompt": "给我核对最新一页",
        "tools": [{"description": "x" * 600} for _ in range(12)],
        "history": ["earlier" * 750],
        "tool_results": [
            {"refs": [f"p{i}"], "data": {"page": i, "text": "y" * 3900}} for i in range(6)
        ],
        "passages": [{"text": "z" * 1600} for _ in range(5)],
    }
    fitted = fit_packet(packet, "plan")
    assert len(encode_context(fitted | {"stage": "plan"})) <= MAX_CONTEXT_CHARS
    assert fitted["prompt"] == packet["prompt"] and fitted["passages"] == packet["passages"]
    assert fitted["tool_results"][0] == {"refs": ["p0"], "data": {"page": 0}, "truncated": True}
    assert fitted["tool_results"][-1] == packet["tool_results"][-1]


@pytest.mark.parametrize("channel", ["write", "interaction"])
def test_new_channels_are_host_numbered_and_audited(channel):
    from study_route.runtime.gateway import Failure, validate_native_slots
    from study_route.tools import BindContext, ToolCatalog, TurnView

    tool = fixture_tool(channel, [])
    catalog = ToolCatalog((tool,))
    context = BindContext(view=TurnView(), prompt="")
    first = catalog.bind(tool, {"key": "first"}, context)
    second = catalog.bind(tool, {"key": "second"}, replace(context, prior=(first,)))
    assert (first.slot, second.slot) == (f"{channel}.1", f"{channel}.2")

    with pytest.raises(Failure, match="model_output_invalid"):
        validate_native_slots([], [("turn", first.slot)])


def test_observation_is_bounded_even_with_multiple_lists():
    from study_route.activities.tool_steps import fact_observation
    from study_route.agent.runtime import encode_context
    from study_route.tools import BoundTool

    bound = BoundTool("fixture_read", "1.0.0", "read", "read.1", {}, {})
    data = {f"field_{i}": ["x" * 3900] for i in range(50)}
    result = ToolResult("read", information=data, wait={"private": "secret"}, effect_id="secret")
    observation = fact_observation(bound, fixture_tool("read", []).project(bound, result))
    assert len(encode_context(observation)) <= 4096 and observation["truncated"]
    assert "secret" not in encode_context(observation)


@pytest.mark.parametrize("offset,total", [(0, 31), (12, 24)])
def test_directory_continuation_follows_visible_files(offset, total):
    from study_route.activities.tool_steps import fact_observation, fit_packet
    from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
    from study_route.tools import BoundTool
    from study_route.tools.library_tools import directory_fact

    args = {"offset": offset, "name": "课本"}
    bound = BoundTool("kb_files", "1.0.0", "read", "read.1", args, args)
    files = [
        {
            "id": str(i),
            "version": "v1",
            "name": "课本" + "甲" * 240,
            "relative_directory": "书" * 160,
        }
        for i in range(offset, offset + 12)
    ]
    info = {
        "files": files,
        "total": total,
        "next_offset": offset + 12 if offset + 12 < total else None,
    }
    observation = fact_observation(
        bound, directory_fact(bound, ToolResult("read", information=info))
    )
    page = observation["data"]
    assert 0 < len(page["files"]) < 12
    assert page["next_offset"] == offset + len(page["files"])
    assert page["name"] == "课本" and page["offset"] == offset
    assert page["files"] == files[: len(page["files"])]
    packet = {
        "prompt": "课本",
        "tool_results": [observation],
        "passages": [{"text": "x" * 1500} for _ in range(14)],
    }
    fitted = fit_packet(packet, "plan")
    assert len(encode_context(fitted | {"stage": "plan"})) <= MAX_CONTEXT_CHARS
    reduced = fitted["tool_results"][0]["data"]
    assert reduced["name"] == "课本" and reduced["offset"] == offset
    assert reduced["next_offset"] == offset + len(reduced["files"])
    assert 0 < len(reduced["files"]) < len(page["files"])


def test_repeated_external_after_last_start_keeps_result(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    starts = []
    monkeypatch.setattr(ChatGateway, "public_web", lambda self, frozen: True)
    script = ModelScript(
        lambda p, _: None if p.get("blocked") else request_tool("fixture_external", key="found")
    )
    gate = replace(counting_gateway(pid, [], script, {}), max_external=1)
    with loopback(
        tmp_path, gate, web=lambda _: [], extra=(fixture_tool("external", starts),)
    ) as api:
        set_web(api, True)
        _, url = submit(api, pid, prompt=WEB_PROMPT)
        assert observed(api, url, "completed")["text"] == "离线固定回答。"
    assert starts == ["found"] and script.stages == ["decide"] * 3
    (hit,) = script.packets[-1]["tool_results"]
    assert not hit["refs"] and hit["status"] == "found" and hit["slot"] == "external.1"


def test_directory_metadata_only_reports_no_room_instead_of_repeating_cursor():
    from study_route.activities.tool_steps import fit_packet

    item = {
        "tool": "kb_files",
        "status": "ok",
        "data": {
            "files": [{"id": "17", "name": "字" * 700}],
            "total": 18,
            "offset": 17,
            "name": "字",
            "next_offset": None,
        },
    }
    packet = {
        "prompt": "查目录",
        "tool_results": [item],
        "passages": [{"text": "x" * 1540} for _ in range(14)],
    }
    reduced = fit_packet(packet, "plan")["tool_results"][0]
    assert reduced["status"] == "model_input_budget_exhausted"
    assert reduced["data"]["files"] == [] and reduced["data"]["next_offset"] is None
    assert reduced["data"]["total"] == 18 and reduced["data"]["offset"] == 17
