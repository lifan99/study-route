"""A progress caption must not defeat a valid action or authorize an invalid one."""

import json

import pytest
from chat_activity_client import chat_client
from e2e.general_tools_fixture import (
    BODY,
    BOOK,
    NAME,
    RESULT,
    SUMMARY,
    fixed_model,
    pages,
    refs,
    seed,
)
from native_chat import NativeResponder, NativeScript
from pydantic import ValidationError
from test_activity_runs import observed, submit
from test_agent_loop import call
from test_chat_web_sources import spec
from test_general_agent_flow import select
from test_mixed_evidence import history, supported
from test_native_gateway import ask, route, task
from test_public_search import PROMPT
from test_workspace_files import base, item

from study_route.agent.native import ModelFailure, NativeCall, NativeText, decode
from study_route.tools import ToolSpec
from study_route.tools.interaction_tools import NativePlan

SEARCH = ToolSpec("search_materials", "1.0.0", "Search", {"type": "object"})
BAD = {"steps": ["查询教材", "保存《连接管理.md》"]}


def annotated_search(annotation, query="connections", cid="search"):
    response = call(cid, "search_materials", query=query)
    response["message"]["content"] = json.dumps({"update_plan": annotation}, ensure_ascii=False)
    return response


@pytest.mark.parametrize(
    "annotation",
    [BAD, {"steps": ["读取文件"], "reason": "read_file"}, {"steps": ["https://private.invalid"]}],
)
def test_unusable_caption_is_never_surfaced_or_needed_for_a_tool(annotation):
    raw = annotated_search(annotation)
    assert decode(raw, (SEARCH,), frozenset()).calls == (
        NativeCall("search", "search_materials", {"query": "connections"}),
    )
    assert json.loads(raw["message"]["content"]) == {"update_plan": annotation}


@pytest.mark.parametrize(
    "fields",
    [
        {"action": "invented"},
        {"slot": "search.9"},
        {"arguments": "unsafe"},
        {"question": "approve?"},
        {"tool": "update_plan"},
        {"source_required": "true"},
        {"steps": None},
        {"steps": "查询教材"},
        {"steps": []},
        {"role": "host"},
        {"steps": [{"title": "read"}]},
        {"steps": ["x" * 81]},
        BAD,
        {"details": [{"id": "next", "parent": "missing", "expected": "结果"}]},
    ],
)
def test_malformed_or_unauthorized_shapes_are_still_rejected(fields):
    with pytest.raises(ValidationError):
        NativePlan.model_validate({"steps": ["查询教材"]} | fields)


def test_text_does_not_enable_a_hidden_or_missing_tool():
    from test_agent_loop import answer

    old = json.dumps(
        {
            "action": "use_tool",
            "tool": "search_materials",
            "arguments": {"query": "connections"},
            "update_plan": BAD,
        }
    )
    assert decode(answer(old), (SEARCH,), frozenset()) == NativeText(old)
    for choice in (annotated_search(BAD), call("plan", "update_plan", steps=["查询教材"])):
        with pytest.raises(ModelFailure):
            decode(choice, (), frozenset())


def test_invalid_caption_does_not_stop_a_real_multisource_delivery(tmp_path):
    pid, lid, doc = seed(tmp_path)

    def respond(packet):
        previous = packet["tool_results"]
        if not previous:
            return annotated_search(BAD)
        last = previous[-1]
        if last["tool"] == "search_materials":
            return call("summary", "search_web_summaries", query="FastAPI")
        if len(previous) in (2, 3):
            links = last["data"]["hits" if len(previous) == 2 else "links"]
            return call(f"page-{len(previous)}", "web_fetch", link_id=links[0]["id"])
        if last["tool"] != "write_file":
            return call(
                "save",
                "write_file",
                operation="create",
                path=NAME,
                content=RESULT,
                citations=refs(packet),
            )
        return dict(text=RESULT, citations=refs(packet))

    script = NativeResponder(respond, verify=lambda _: supported([0], [1]))
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda _: [SUMMARY], chat_web_transport=pages()
    ) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), spec("caption", PROMPT, tools=["materials"]))
        result = observed(c, run, "completed")
        message = history(c, base(pid))
        assert message["text"] == "文件已保存。\n" + RESULT
        assert not result["chat_runtime"].get("plan")
        assert script.stages == ["decide"] * 6 + ["verify"]
        assert [t["tool"] for t in script.packets[5]["tool_results"]] == [
            "search_materials",
            "search_web_summaries",
            "web_fetch",
            "web_fetch",
            "write_file",
        ]
        assert (
            message["sources"][0]["page"] == 42
            and message["sources"][0]["material_id"] == doc.material_id
        )
        assert message["web_sources"][0]["quote"] == BODY
        (saved,) = result["chat_runtime"]["effects"]
        assert saved["target"] == NAME and saved["version"] == 1
        saved_text = c.get(item(pid, saved["file_id"]) + "?download=true").raise_for_status().text
        assert saved_text.partition("\n\n参考出处 · 保存于 ")[0] == RESULT
        assert all(bit in saved_text for bit in [BOOK, BODY])
        assert BAD["steps"][1] not in json.dumps(message, ensure_ascii=False)


@pytest.mark.parametrize("annotation", [BAD, {"steps": ["查询教材"]}])
def test_detail_trace_includes_native_tool_but_no_private_caption(annotation):
    from functools import partial

    from test_trace_calls import Capture

    from study_route.tracing import calls
    from study_route.tracing.redact import project_call

    key = calls.CallKey("turn", "plan.0", 1, 1)
    sink = Capture("detail")
    script = NativeScript([annotated_search(annotation)])
    with calls.bind_call(key, sink):
        ask(route(script), task(tools=(SEARCH,)), fence=partial(calls.confirm_attempt, key))
    event = sink.events[-1][2]
    assert event["usage"]["total_tokens"] == 18
    assert project_call(event, detail=True)["tool"] == "search_materials"
    assert "update_plan" not in repr(sink.events)
    assert annotation["steps"][0] not in repr(sink.events)


def test_rejected_label_cannot_bypass_tool_input_validation(tmp_path):
    pid, lid, _ = seed(tmp_path)
    script = NativeScript([annotated_search(BAD, query=5, cid=cid) for cid in ("bad", "retry")])
    with chat_client(tmp_path, base(pid), script=script) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), spec("bad-args", PROMPT, tools=["materials"]))
        result = observed(c, run, "completed")
        assert result["reason"] == "partial"
        assert len(script.requests) == 2
        from test_agent_loop import facts

        assert facts(script.requests[1])["blocked"] == "invalid_arguments"
        calls = (
            c.get(f"/api/v2/projects/{pid}/turns/{run.split('/')[-1]}/calls")
            .raise_for_status()
            .json()["calls"]
        )
        assert len(calls) == 2 and all(row["step"].startswith("plan.") for row in calls)


def test_plan_and_public_question_are_separate_tools_on_the_wire(tmp_path):
    from study_route.activities.chat_web import public_question
    from study_route.runtime.contracts import Questions

    pid, lid, _ = seed(tmp_path)
    script = fixed_model()
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda _: [SUMMARY], chat_web_transport=pages()
    ) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), spec("examples", PROMPT, tools=["materials"]))
        observed(c, run, "completed")
    tools = {
        t["function"]["name"]: t["function"]["parameters"] for t in script.requests[0]["tools"]
    }
    assert {"ask_user", "update_plan", "search_materials"} <= tools.keys()
    instructions = script.requests[0]["messages"][0]["content"]
    assert "先调用 update_plan" in instructions
    assert "用 ask_user" in instructions and "同名" in instructions
    assert "只提交一次" in instructions and "不要并行试探" in instructions
    assert "用户明确要求追加" in instructions
    assert "已读完整范围" in instructions
    assert "steps" in tools["update_plan"]["required"]
    assert "questions" in tools["ask_user"]["required"]
    assert "query" in tools["search_materials"]["required"]
    assert "update_plan" not in tools["search_materials"]["properties"]
    assert Questions.model_validate({"questions": [public_question()]}).questions
    results = script.packets[2]["tool_results"]
    assert [r["tool"] for r in results] == ["update_plan", "search_materials"]
    assert results[0]["data"]["steps"][0] == "查询教材"
    assert script.packets[2]["searches"] == ["connections"]


def test_reusing_an_applied_receipt_requires_the_registered_writer_and_matching_slot():
    from dataclasses import replace

    from study_route.tools import BoundTool, ToolCatalog, file_tools

    # Matching belongs to the registered tool, never to the spelling of its name.
    original = next(d for d in file_tools.definitions(None) if d.name == "write_file")
    writer = replace(original, name="save_note")
    catalog = ToolCatalog((writer,))
    args = {"operation": "create", "path": "note.md", "content": "hello", "citations": []}
    prior = BoundTool(writer.name, writer.version, "write", "write.1", args, args)
    proposal = replace(prior, slot="write.2")
    receipt = {
        "slot": prior.slot,
        "tool": writer.name,
        "status": "applied",
        "data": {"operation": "create", "target": "note-2.md", "area": "file", "version": 1},
    }
    assert catalog.already_applied(proposal, (prior,), [receipt])
    for change in [{"status": "rejected"}, {"slot": "write.3"}, {"tool": "another"}, {"data": {}}]:
        assert not catalog.already_applied(proposal, (prior,), [receipt | change])
    assert not catalog.already_applied(
        proposal, (replace(prior, plan_arguments={"$discarded": "digest"}),), [receipt]
    )
    assert not catalog.already_applied(proposal, (replace(prior, version="90.2.1"),), [receipt])
    without = replace(writer, execute=replace(writer.execute, matches_receipt=None))
    assert not ToolCatalog((without,)).already_applied(proposal, (prior,), [receipt])
