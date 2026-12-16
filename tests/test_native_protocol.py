"""Native proposals are untrusted data until the host binds a tool."""

import json

import pytest

from study_route.agent.model import (
    ModelUnavailable,
    _decode_native_reply,
    _decode_reply,
    model_usage,
)
from study_route.agent.native import NativeBatch, NativeCall, NativeText, decode
from study_route.agent.turn_gateway import ModelFailure
from study_route.tools import ToolSpec

specs = (
    ToolSpec("kb_files", "1.0.0", "List files", {"type": "object"}),
    ToolSpec("delete_file", "1.0.0", "Delete a file", {"type": "object"}),
)


def proposal(*, call_id="c1", name="kb_files", arguments="{}", kind="function"):
    return {
        "type": kind,
        "id": call_id,
        "function": {"name": name, "arguments": arguments},
    }


def choice(*calls, finish="tool_calls", content=None, **fields):
    message = {"role": "assistant", "content": content, **fields}
    if calls:
        message["tool_calls"] = list(calls)
    return {"index": 0, "finish_reason": finish, "message": message}


def test_single_proposal_or_plain_text():
    call = choice(proposal(), content="This must never be the answer.")
    prose = '{"action":"use_tool","tool":"kb_files","arguments":{}}'
    text = choice(finish="stop", content=prose)
    assert decode(call, specs, frozenset()) == NativeBatch(
        (NativeCall("c1", "kb_files", {}),), frozenset()
    )
    assert decode(text, specs, frozenset()) == NativeText(prose)
    malformed = [
        choice(proposal(call_id="")),
        choice(proposal(call_id=" ")),
        choice(proposal(arguments='{"a":1,"a":2}')),
        choice(proposal(arguments="[]")),
        choice(proposal(name="invisible")),
        choice(proposal(), finish="length"),
        choice(proposal(), role="user"),
        choice(proposal(), content={"action": "delete_file"}),
        choice(proposal(call_id="c1\n")),
        choice(proposal(call_id=" c1")),
        choice(proposal(call_id="c1\x00")),
        choice(proposal(), finish="function_call"),
        choice(proposal(), proposal(call_id="c1")),
        choice(proposal(kind="custom")),
        choice(proposal(), finish="stop", content="Not a fallback"),
        choice(proposal(), server_tool_calls=[{}]),
        choice(proposal(), function_call={"name": "delete_file"}),
        choice(finish="tool_calls", content="No call"),
    ]
    for bad in malformed:
        with pytest.raises(ModelFailure):
            decode(bad, specs, frozenset())


@pytest.mark.parametrize("name", ["kb_files", "delete_file"])
def test_reused_id_cannot_change_operation(name):
    with pytest.raises(ModelFailure) as failure:
        decode(choice(proposal(name=name)), specs, frozenset({"c1"}))
    assert failure.value.reason == "model_output_invalid"


@pytest.mark.parametrize(
    "arguments",
    [
        '{"private":{"a":1,"a":2}}',
        '{"private":[NaN]}',
        '{"private":Infinity}',
        '{"private":-Infinity}',
        '{"private":1e999}',
        '{"private":',
        {"private": True},
        None,
    ],
)
def test_strict_arguments_never_escape_in_errors(arguments):
    with pytest.raises(ModelFailure) as failure:
        decode(choice(proposal(arguments=arguments)), specs, frozenset())
    assert failure.value.reason == "model_output_invalid"
    assert "private" not in repr(failure.value)
    # JSONDecodeError.doc would retain the original private arguments.
    assert failure.value.__context__ is None


def test_tool_schema_is_left_to_binding():
    call = choice(proposal(arguments='{"other":[1.5,{"x":true}]}'))
    assert decode(call, specs, frozenset()).calls == (
        NativeCall("c1", "kb_files", {"other": [1.5, {"x": True}]}),
    )


def envelope(*choices):
    return bytearray(json.dumps({"choices": choices, "usage": {"total_tokens": 7}}), "utf-8")


def test_native_and_structured_completions_stay_separate():
    raw = envelope(choice(proposal()))
    assert _decode_native_reply(200, raw, specs, frozenset()) == (
        NativeBatch((NativeCall("c1", "kb_files", {}),), frozenset()),
        {"total_tokens": 7},
    )
    with pytest.raises(ModelUnavailable) as failure:
        _decode_reply(200, raw, strict=True)
    assert failure.value.reason == "model_output_invalid"


@pytest.mark.parametrize(
    ("status", "raw", "reason"),
    [
        (200, envelope(choice(proposal())), "model_output_invalid"),
        (200, envelope(choice(proposal(), finish="length")), "model_output_truncated"),
        (200, envelope(choice(proposal(), refusal="private")), "model_refused"),
        (
            200,
            envelope(choice(proposal(call_id="a")), choice(proposal(call_id="b"))),
            "model_output_invalid",
        ),
        (
            200,
            envelope(choice(proposal(call_id="c2"))).replace(b'"id":', b'"id":"private","id":'),
            "model_output_invalid",
        ),
        (202, envelope(choice(proposal())), "model_result_unknown"),
    ],
)
def test_usage_precedes_rejection(status, raw, reason):
    reports = []
    token = model_usage.set(reports.append)
    try:
        with pytest.raises(ModelUnavailable) as failure:
            _decode_native_reply(status, raw, specs, frozenset({"c1"}))
    finally:
        model_usage.reset(token)
    assert reports == [{"total_tokens": 7}]
    assert failure.value.usage == reports[0]
    assert failure.value.reason == reason
    assert "private" not in repr(failure.value)


@pytest.mark.parametrize("suffix", [b"", b"\xff}"], ids=["truncated", "invalid-encoding"])
def test_unreadable_envelope_does_not_retain_raw_arguments(suffix):
    raw = envelope(choice(proposal(arguments='{"value":"private"}')))[:-1] + suffix
    with pytest.raises(ModelUnavailable) as failure:
        _decode_native_reply(200, raw, specs, frozenset())
    assert failure.value.reason == "model_output_invalid"
    assert failure.value.__context__ is None
    assert "private" not in repr(failure.value)
