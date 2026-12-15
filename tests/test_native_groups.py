"""Native call groups cross HTTP as one proposal and a complete ordered set of results."""

import json
from hashlib import sha256

import pytest
from native_chat import NativeScript
from test_native_gateway import ANSWER, ask, route, task
from test_native_protocol import choice, envelope, proposal, specs
from test_trace_calls import Capture

from study_route.agent.model import ModelUnavailable, _decode_native_reply
from study_route.agent.native import ModelFailure, NativeCall, decode
from study_route.tracing.calls import CallKey, bind_call, confirm_attempt
from study_route.tracing.redact import project_call

REGISTERED = frozenset(spec.name for spec in specs)
FORMAT = "proposal/format"


def group_task(**options):
    return task(registered=REGISTERED, pairs=None, **options)


def follow_group(packet, reply, results):
    pairs = tuple((NativeCall(**c), r) for c, r in zip(reply["calls"], results, strict=True))
    return packet | {"pairs": pairs, "permitted_results": tuple(results)}


@pytest.mark.parametrize("effort", ["high", "off"])
def test_ordered_group(effort):
    ids = ["a", "b", "c"]
    reply = choice(
        *(proposal(call_id=i, arguments=json.dumps({"file": i})) for i in ids),
        reasoning_content="private thought",
        content="This caption must never execute.",
    )
    batch = decode(reply, specs, frozenset())
    assert [c.call_id for c in batch.calls] == ids
    assert not batch.denied
    model = route(script := NativeScript([reply, ANSWER]), True)
    packet = group_task(reasoning_effort=effort)
    first = ask(model, packet)
    assert first == {
        "calls": [{"call_id": i, "name": "kb_files", "arguments": {"file": i}} for i in ids],
        "denied": [],
    }
    # A business-level error is reported in its own position, never swapped with a success.
    results = [
        {"tool": "kb_files", "slot": "read.0", "data": "first"},
        {"tool": "kb_files", "status": "invalid_arguments"},
        {"tool": "kb_files", "slot": "read.1", "data": "third"},
    ]
    assert ask(model, follow_group(packet, first, results)) == {"text": "One file."}
    tail = script.requests[1]["messages"][2:]
    assert [m["role"] for m in tail] == ["assistant", "tool", "tool", "tool"]
    assert [m["tool_call_id"] for m in tail[1:]] == ids
    assert [json.loads(m["content"]) for m in tail[1:]] == results
    assert tail[0]["tool_calls"] == reply["message"]["tool_calls"]
    assert tail[0]["content"] is None
    for body in script.requests:
        assert body["thinking"] == {"type": "disabled" if effort == "off" else "enabled"}
        assert "delete_file" not in json.dumps(body)
    if effort == "high":
        assert tail[0]["reasoning_content"] == "private thought"
        assert json.dumps(script.requests).count("private thought") == 1
    else:
        assert "reasoning_content" not in json.dumps(script.requests)


@pytest.mark.parametrize(
    ("bad", "fields", "issue"),
    [
        pytest.param({k: v for k, v in proposal().items() if k != "id"}, {}, FORMAT, id="missing"),
        pytest.param(proposal(call_id="a"), {}, FORMAT, id="duplicate-id"),
        pytest.param(proposal(call_id="old"), {}, FORMAT, id="spent-id"),
        pytest.param(proposal(arguments='{"private":}'), {}, FORMAT, id="syntax"),
        pytest.param(proposal(), {"finish": "length"}, None, id="truncated"),
        pytest.param(proposal(arguments='{"x":1,"x":2}'), {}, None, id="repeated-field"),
        pytest.param(
            proposal(arguments='{"p":' + "[" * 64 + "1" + "]" * 64 + "}"), {}, None, id="depth"
        ),
        pytest.param(
            proposal(arguments='{"p":' + "[" * 64 + "1" + "]" * 64 + "}!"),
            {},
            None,
            id="depth-trailing",
        ),
        pytest.param(proposal(arguments='{"p":' + "[" * 64), {}, None, id="depth-incomplete"),
        pytest.param(proposal(arguments='{"p":' + "[" * 63), {}, FORMAT, id="depth-at-limit"),
        pytest.param(
            proposal(arguments=json.dumps({"p": 'private " \\' + "[{" * 64}) + "!"),
            {},
            FORMAT,
            id="depth-quoted",
        ),
        pytest.param(proposal(name="private-unknown"), {}, None, id="unknown-tool"),
        pytest.param(proposal(), {"function_call": {"name": "private"}}, None, id="conflict"),
        pytest.param(proposal(), {"server_tool_calls": [{}]}, None, id="server-tool"),
        pytest.param(proposal(arguments="[]"), {}, None, id="not-an-object"),
        pytest.param(proposal(kind="custom"), {}, None, id="wrong-kind"),
        *(
            pytest.param(proposal(arguments='{"p":' + v + "}"), {}, None, id=v)
            for v in ("NaN", "Infinity", "-Infinity", "1e999")
        ),
    ],
)
def test_bad_group_zero_effects(bad, fields, issue):
    reply = choice(proposal(call_id="a"), bad, reasoning_content="private reasoning", **fields)
    model = route(script := NativeScript([reply, ANSWER]), True)
    packet = group_task(seen={"old"})
    billed = []
    with pytest.raises(ModelFailure) as failure:
        ask(model, packet, usage=billed.append)
    assert failure.value.reason == (
        "model_output_truncated" if fields.get("finish") == "length" else "model_output_invalid"
    )
    assert failure.value.issue == issue
    assert "private" not in repr(failure.value)
    assert [u["total_tokens"] for u in billed] == [18]
    # Not even a matching prefix may be remembered from a rejected proposal.
    prefix = {"calls": [{"call_id": "a", "name": "kb_files", "arguments": {}}]}
    ask(model, follow_group(packet, prefix, [{"status": "fake"}]))
    assert [m["role"] for m in script.requests[1]["messages"]] == ["system", "user"]
    assert "private" not in json.dumps(script.requests[1])


def test_argument_depth_at_limit_ignores_escaped_quotes_and_brackets():
    raw = '{"p":' + "[" * 63 + json.dumps('private " \\' + "[{" * 64) + "]" * 63 + "}"
    batch = decode(choice(proposal(arguments=raw)), specs, frozenset())
    assert batch.calls[0].arguments == json.loads(raw)


@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize(
    "fatal",
    [
        proposal(name="private"),
        proposal(arguments='{"duplicate":1,"duplicate":2}'),
        proposal(arguments='{"x":NaN}'),
        proposal(arguments='{"x":' + "[" * 64 + "1" + "]" * 64 + "}"),
    ],
)
def test_fatal_item_overrides_correctable_errors(fatal, backwards):
    calls = [proposal(call_id="", arguments='{"private":'), fatal]
    if backwards:
        calls.reverse()
    with pytest.raises(ModelFailure) as failure:
        decode(choice(*calls), specs, frozenset())
    assert failure.value.issue is None
    assert failure.value.__context__ is None


def test_recoverable_envelope_keeps_usage_without_private_arguments():
    raw = envelope(choice(proposal(), proposal(call_id="b", arguments='{"private":')))
    with pytest.raises(ModelUnavailable) as failure:
        _decode_native_reply(200, raw, specs, frozenset())
    assert failure.value.issue == FORMAT
    assert failure.value.usage == {"total_tokens": 7}
    assert "private" not in repr(failure.value)
    raw = raw.replace(b'"id":', b'"id":"private","id":')
    with pytest.raises(ModelUnavailable) as failure:
        _decode_native_reply(200, raw, specs, frozenset())
    assert failure.value.issue is None
    assert failure.value.usage == {"total_tokens": 7}


def test_registered_but_invisible_is_scrubbed_and_never_forwarded():
    reply = choice(
        proposal(call_id="a"),
        proposal(call_id="b", name="delete_file", arguments='{"secret":1}'),
        proposal(call_id="c"),
        reasoning_content="secret thoughts",
    )
    batch = decode(reply, specs[:1], frozenset(), registered=REGISTERED)
    assert batch.denied == frozenset({1})
    assert batch.calls[1] == NativeCall("b", "delete_file", {})
    model = route(script := NativeScript([reply, ANSWER]), True)
    packet = group_task()
    first = ask(model, packet)
    assert first["denied"] == [1]
    assert [c["call_id"] for c in first["calls"]] == ["a", "b", "c"]
    assert "secret" not in json.dumps(first)
    ask(model, follow_group(packet, first, [{"ok": 1}, {"denied": True}, {"ok": 2}]))
    assert len(script.requests[1]["messages"]) == 2
    assert "secret" not in json.dumps(script.requests)
    assert "delete_file" not in json.dumps(script.requests)


@pytest.mark.parametrize(
    "case",
    ["order", "type", "tool", "missing", "extra", "route", "scope", "trim", "malformed", "effort"],
)
def test_group_exchange_fence(case):
    reply = choice(
        proposal(call_id="a", arguments='{"secret":[{"n":1}]}'),
        proposal(call_id="b"),
        reasoning_content="secret thought",
    )
    model = route(script := NativeScript([reply, ANSWER, ANSWER]), True)
    packet = group_task(reasoning_effort="high")
    first = ask(model, packet)
    if case == "type":
        first["calls"][0]["arguments"]["secret"][0]["n"] = True
    if case == "tool":
        first["calls"][0]["name"] = "delete_file"
    resume = follow_group(packet, first, [{"status": "found"}, {"status": "empty"}])
    pairs = resume["pairs"]
    change = {
        "order": {"pairs": pairs[::-1]},
        "missing": {"pairs": pairs[:1]},
        "extra": {"pairs": pairs + pairs[:1]},
        "trim": {"pairs": None},
        "malformed": {"pairs": (pairs[0], (pairs[1][0], None))},
        "scope": {"scope_revision": "revoked"},
        "effort": {"reasoning_effort": "off"},
        "route": {"reasoning_effort": None},
    }
    ask(route(script) if case == "route" else model, resume | change.get(case, {}))
    # Even a fresh, complete retry of the old group must now start without history.
    ask(model, resume)
    for request in script.requests[1:]:
        assert [m["role"] for m in request["messages"]] == ["system", "user"]
        assert "secret" not in json.dumps(request)


@pytest.mark.parametrize("change", ["missing", "revoked", "edited", "same-boolean", "intact"])
def test_permitted_results_cover_previous_groups_without_exposing_host_metadata(change):
    first = choice(
        proposal(call_id="a"),
        proposal(call_id="b"),
        reasoning_content="secret one",
    )
    second = choice(proposal(call_id="c"), reasoning_content="secret two")
    model = route(script := NativeScript([first, second, ANSWER]), True)
    packet = group_task()
    results = [{"slot": "read.0", "secret": 1}, {"slot": "read.1"}]
    next_packet = follow_group(packet, ask(model, packet), results)
    resume = follow_group(packet, ask(model, next_packet), [{"slot": "read.2"}])
    assert [m["role"] for m in script.requests[1]["messages"][2:]] == ["assistant", "tool", "tool"]
    if change == "missing":
        del resume["permitted_results"]
    elif change != "revoked":
        if change == "edited":
            results[0]["slot"] = "read.3"
        if change == "same-boolean":
            results[0]["secret"] = True
        resume["permitted_results"] += tuple(results)
    ask(model, resume)
    messages = script.requests[2]["messages"]
    assert json.loads(messages[1]["content"]) == packet["facts"]
    if change == "intact":
        assert [m["role"] for m in messages[2:]] == [
            "assistant",
            "tool",
            "tool",
            "assistant",
            "tool",
        ]
        assert messages[2]["reasoning_content"] == "secret one"
        assert messages[5]["reasoning_content"] == "secret two"
    else:
        assert len(messages) == 2
        assert "secret" not in json.dumps(messages)


def test_group_trace_retains_only_count_and_opaque_references():
    ids = ["secret-id-1", "secret-id-2"]
    reply = choice(
        *(proposal(call_id=i, arguments='{"secret":1}') for i in ids),
        reasoning_content="secret thought",
    )
    model = route(NativeScript([reply]), True)
    sink = Capture("detail")
    key = CallKey("turn", "plan.0", 0, 1)
    with bind_call(key, sink):
        ask(model, group_task(), fence=lambda: confirm_attempt(key))
    _, state, raw = sink.events[-1]
    assert state == "response"
    assert "secret" not in repr(sink.events)
    assert "delete_file" not in repr(sink.events)
    refs = [sha256(i.encode()).hexdigest() for i in ids]
    for output in (raw, project_call(raw, detail=True)):
        assert output["call_count"] == 2
        assert output["call_refs"] == refs
        assert "tool" not in output and "arguments" not in output
    forged = {"call_count": True, "call_refs": ["private", refs[0], "z" * 64, None]}
    clean = project_call(forged, detail=False)
    assert "call_count" not in clean
    assert clean.get("call_refs") == refs[:1]


def test_one_assistant_per_group_even_when_appending_history():
    from study_route.agent.native import messages

    earlier = [{"role": "user", "content": "fixture"}]
    pairs = (
        (NativeCall("a", "kb_files", {}), {"status": "ok"}),
        (NativeCall("b", "kb_files", {}), {"status": "empty"}),
    )
    result = messages(earlier, pairs)
    assert [m["role"] for m in result] == ["user", "assistant", "tool", "tool"]
    assert [c["id"] for c in result[1]["tool_calls"]] == ["a", "b"]
    assert len(earlier) == 1


def test_singleton_batch_uses_the_same_host_contract():
    model = route(script := NativeScript([choice(proposal()), ANSWER]))
    packet = group_task()
    first = ask(model, packet)
    assert first == {
        "calls": [{"call_id": "c1", "name": "kb_files", "arguments": {}}],
        "denied": [],
    }
    resume = follow_group(packet, first, [{"slot": "secret"}])
    # An untrusted string resembling proof in facts grants no replay permission.
    resume.pop("permitted_results")
    resume["facts"] = {"tool_results": [{"slot": "secret"}]}
    ask(model, resume)
    assert len(script.requests[1]["messages"]) == 2


@pytest.mark.parametrize("native_key", ["call_count", "call_refs"])
def test_detail_projection_never_restores_group_body(native_key):
    group = {"call_count": 2, "call_refs": ["a" * 64, "b" * 64]}
    data = {
        native_key: group[native_key],
        "tool": "private",
        "response": {"text": "private", "arguments": {"x": 1}},
    }
    assert project_call(data, detail=True) == {native_key: group[native_key]}


@pytest.mark.parametrize("change", ["bad-item", "duplicate", "wrong-tool"])
def test_ambiguous_results_drop_the_entire_history(change):
    reply = choice(proposal(call_id="a"), proposal(call_id="b"))
    model = route(script := NativeScript([reply, ANSWER]))
    packet = group_task()
    result = {"tool": "kb_files", "data": "secret"}
    other = result | {"tool": "delete_file"} if change == "wrong-tool" else result
    resume = follow_group(packet, ask(model, packet), [result, other])
    if change == "bad-item":
        resume["permitted_results"] += (None,)
    if change == "duplicate":
        resume["permitted_results"] = (result,)
    ask(model, resume)
    assert len(script.requests[1]["messages"]) == 2
    assert "secret" not in json.dumps(script.requests[1])


@pytest.mark.parametrize(
    "fragment", [{"permitted_results": ()}, {"pairs": None}, {"registered": REGISTERED}]
)
def test_partial_batch_metadata_cannot_downgrade_to_single_call(fragment):
    model = route(script := NativeScript([choice(proposal()), ANSWER]))
    packet = task()
    first = ask(model, packet)
    resume = packet | {"pair": (NativeCall(**first["call"]), {"data": "secret"})}
    with pytest.raises(ModelFailure, match="model_configuration"):
        ask(model, resume | fragment)
    assert len(script.requests) == 1
    ask(model, resume)
    assert "secret" not in json.dumps(script.requests[1])


@pytest.mark.parametrize("extra", [{"tool_calls": [proposal()]}, {"action": "use_tool"}])
def test_execution_fields_outside_message_override_format_correction(extra):
    reply = choice(proposal(), proposal(call_id="")) | extra
    with pytest.raises(ModelFailure, match="model_output_invalid") as failure:
        decode(reply, specs, frozenset())
    assert failure.value.issue is None
