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
    plan,
    seed,
)
from test_activity_runs import observed, submit
from test_chat_web_sources import spec
from test_general_agent_flow import select
from test_mixed_evidence import history
from test_public_search import PROMPT
from test_workspace_files import base, item

from study_route.activities import chat_turn
from study_route.runtime.gateway import Failure

REQUEST = {
    "action": "use_tool",
    "tool": "search_materials",
    "arguments": {"query": "connections"},
    "source_required": True,
}
PACKET = {"tool_protocol": 3, "tools": [{"name": "search_materials"}]}
BAD = {"steps": ["查询教材", "保存《连接管理.md》"]}


@pytest.mark.parametrize(
    "annotation",
    [BAD, {"steps": ["读取文件"], "reason": "read_file"}, {"steps": ["https://private.invalid"]}],
)
def test_unusable_caption_is_never_surfaced_or_needed_for_a_tool(annotation):
    raw = REQUEST | {"update_plan": annotation}
    result = chat_turn._validated("plan", raw, PACKET)
    assert result["arguments"] == REQUEST["arguments"]
    assert not result.get("update_plan")
    assert raw["update_plan"] == annotation
    assert chat_turn.parse_tool_plan(raw, PACKET) == (result, "plan_label_omitted")


@pytest.mark.parametrize(
    "change",
    [
        {"action": "invented"},
        {"slot": "search.9"},
        {"arguments": "unsafe"},
        {"question": "approve?"},
        {"tool": "update_plan"},
        {"source_required": "true"},
        {"update_plan": None},
        {"update_plan": ["查询教材"]},
        {"update_plan": {"steps": []}},
        {"update_plan": BAD | {"role": "host"}},
        {"update_plan": {"steps": [{"title": "read"}]}},
        {"update_plan": {"steps": ["x" * 81]}},
    ],
)
def test_malformed_or_unauthorized_shapes_are_still_rejected(change):
    with pytest.raises(Failure):
        chat_turn._validated("plan", REQUEST | {"update_plan": BAD} | change, PACKET)


def test_no_relaxation_for_another_protocol_or_missing_tool():
    for packet in [PACKET | {"tool_protocol": 2}, PACKET | {"tools": []}]:
        with pytest.raises(Failure):
            chat_turn._validated("plan", REQUEST | {"update_plan": BAD}, packet)


def test_invalid_caption_does_not_stop_a_real_multisource_delivery(tmp_path):
    pid, lid, doc = seed(tmp_path)
    script = fixed_model()

    def first(packet, context):
        action = plan(packet, context)
        if not packet["tool_results"]:
            action["update_plan"] = BAD
        return action

    script._plan = first
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda _: [SUMMARY], chat_web_transport=pages()
    ) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), spec("caption", PROMPT, tools=["materials"]))
        result = observed(c, run, "completed")
        message = history(c, base(pid))
        assert message["text"] == RESULT
        assert not result["chat_runtime"].get("plan")
        assert script.stages == ["plan"] * 6 + ["answer", "verify"]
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
        assert all(bit in saved_text for bit in [RESULT, BOOK, BODY])
        assert BAD["steps"][1] not in json.dumps(message, ensure_ascii=False)


def test_detail_trace_omits_only_the_discarded_annotation():
    from test_trace_calls import Capture

    from study_route.tracing import calls

    key = calls.CallKey("turn", "plan.0", 1, 1)
    for annotation in [BAD, {"steps": ["查询教材"]}]:
        sink = Capture("detail")
        with calls.bind_call(key, sink):
            calls.confirm_attempt(key)
            calls.attempted(b"{}")
            raw = REQUEST | {"update_plan": annotation}
            calls.received("response", {"total_tokens": 5}, json.dumps(raw))
            chat_turn._validated("plan", raw, PACKET)
        event = sink.events[-1][2]
        assert event["usage"]["total_tokens"] == 5
        assert event["response"]["tool"] == REQUEST["tool"]
        if annotation == BAD:
            assert "update_plan" not in event["response"]
        else:
            assert event["response"]["update_plan"] == annotation


def test_rejected_label_cannot_bypass_tool_input_validation(tmp_path):
    from test_chat_tool_planning import ModelScript

    pid, lid, _ = seed(tmp_path)
    invalid = REQUEST | {"arguments": {"query": 5}, "update_plan": BAD}
    script = ModelScript(lambda *_: invalid)
    with chat_client(tmp_path, base(pid), script=script) as c:
        select(c, base(pid), lid)
        run = submit(c, base(pid), spec("bad-args", PROMPT, tools=["materials"]))
        result = observed(c, run, "failed")
        assert result["reason"] == "model_output_invalid"
        assert script.stages == ["plan"]
        calls = (
            c.get(f"/api/v2/projects/{pid}/turns/{run.split('/')[-1]}/calls")
            .raise_for_status()
            .json()["calls"]
        )
        assert len(calls) == 1


def test_planner_examples_match_the_tools_on_the_wire(tmp_path):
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
    system = script.systems[0]
    assert "唯一例外" not in system
    examples = [
        json.loads(line.split("：", 1)[1])
        for line in system.splitlines()
        if line.startswith(("附带计划：", "公开关键词参数："))
    ]
    assert len(examples) == 2
    question, action = examples
    assert Questions.model_validate(question).model_dump() == {"questions": [public_question()]}
    checked, issue = chat_turn.parse_tool_plan(action, script.packets[0])
    assert (
        not issue
        and checked["action"] == "use_tool"
        and checked["update_plan"]["steps"][0] == "查询教材"
    )
    assert checked["tool"] == "search_materials" and checked["arguments"]["query"]
    assert all(word in system for word in ("文件名", "读取教材页", "查询目录", "reason"))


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
