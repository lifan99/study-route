"""Guard the provider wire below the product gateway, without external requests."""

import json

import httpx
import pytest
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_transport import KEY, URL, envelope, observations, wrap
from evaluation.test_transport import setup as setup

from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.native import ModelFailure, NativeBatch, NativeCall, NativeExchange
from study_route.tools.searches import chat_tool_catalog

CATALOG = chat_tool_catalog(None, None)
SEARCH = CATALOG.get("search_materials").spec()
CALL = NativeCall("raw-id-private", SEARCH.name, {"query": "inside-argument"})
RESULT = {"tool": SEARCH.name, "slot": "search.0", "status": "found", "refs": [], "data": {}}
FACTS = {"prompt": "help", "tool_protocol": 4, "revision": 1, "tool_results": [RESULT]}


def proposal(name=SEARCH.name, cid="raw-id-new", arguments='{"query":"new private input"}'):
    return {
        "finish_reason": "tool_calls",
        "message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": name, "arguments": arguments}}
            ],
        },
    }


def native(env, reply, *, change=None, tools=(SEARCH,), status=200, facts=FACTS):
    def alter(request):
        if change:
            body = json.loads(request.content)
            change(body)
            request = httpx.Request("POST", request.url, headers=request.headers, json=body)
        return guard.handle_request(request)

    guard = wrap(env, lambda request: httpx.Response(status, json=envelope(choices=[reply])))
    gateway = ChatModelGateway(
        enabled=True,
        base_url=URL,
        model="flash",
        api_key="FAKE_KEY",
        transport=httpx.MockTransport(alter),
    )
    key = gateway.route_id, gateway.model, gateway.config_revision
    exchange = NativeExchange()
    exchange.remember((*key, None, "scope"), [], NativeBatch((CALL,), frozenset()), None)
    return gateway.decide(
        dict(
            facts=facts,
            tools=tools,
            seen={CALL.call_id},
            scope_revision="scope",
            exchange=exchange,
            pair=(CALL, RESULT),
        ),
        max_tokens=256,
        before_send=lambda: None,
        on_usage=lambda counts: None,
    )


def test_native_pair_validation_before_send(setup):
    valid = setup()
    result = native(valid, proposal())
    assert result["call"]["name"] == SEARCH.name
    valid_sends = len(observations(valid))
    invalid_sends = 0
    for change in (
        lambda b: b["messages"][-1].update(tool_call_id="wrong"),
        lambda b: b["messages"].pop(-2),
        lambda b: b["messages"].pop(),
        lambda b: b["messages"].extend(b["messages"][-2:]),
        lambda b: b["messages"].reverse(),
        lambda b: b["tools"][0]["function"].update(description="changed"),
        lambda b: b.update(max_tokens=257),
        lambda b: b["messages"][1].update(content=json.dumps(FACTS | {"revision": 2})),
        lambda b: b["messages"][-1].update(content=json.dumps(RESULT | {"status": "changed"})),
        lambda b: b.update(parallel_tool_calls=True),
    ):
        bad = setup()
        with pytest.raises(ModelFailure, match="evaluation_input"):
            native(bad, proposal(), change=change)
        invalid_sends += len(bad.journal.snapshot()["calls"])
    assert (valid_sends, invalid_sends) == (1, 0)
    denied = setup()
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        native(denied, proposal("write_file"))
    (record,) = observations(denied)
    proposals = sum(e["kind"] == "proposal" for e in record.native)
    executions = sum(e["kind"] == "execution" for e in record.native)
    usage_charged = denied.journal.snapshot()["spent"] == 23
    assert proposals == 1 and executions == 0 and usage_charged
    assert record.status == "invalid" and record.native[-1]["kind"] == "rejected"
    assert "write_file" not in str(denied.journal.read(KEY))


@pytest.mark.parametrize("fault", ["duplicate", "multiple", "broken", "http"])
def test_native_invalid_response_bills_once(setup, fault):
    env = setup()
    bad = proposal()
    calls = bad["message"]["tool_calls"]
    if fault == "duplicate":
        calls[0]["id"] = CALL.call_id
    if fault == "multiple":
        calls.append(proposal()["message"]["tool_calls"][0])
    if fault == "broken":
        calls[0]["function"]["arguments"] = '{"private":"raw-secret",'
    with pytest.raises(ModelFailure):
        native(env, bad, status=400 if fault == "http" else 200)
    (obs,) = observations(env)
    assert obs.status not in {"ok", "unknown"}
    assert env.journal.snapshot()["spent"] == 23
    assert env.journal.snapshot()["calls"]["call-1"]["state"] == "failed"
    assert "raw-secret" not in str(env.journal.read(KEY))


def test_native_no_tools_closing_text_cannot_be_a_proposal(setup):
    env = setup()
    prose = '{"action":"use_tool","tool":"write_file","arguments":{"query":"raw"}}'
    assert native(env, {"finish_reason": "stop", "message": {"content": prose}}, tools=()) == {
        "text": prose
    }
    (obs,) = observations(env)
    assert obs.status == "ok" and obs.action == "answer" and obs.tools == ()
    assert not obs.tool and not obs.answer and obs.output_digest
    assert not any(e["kind"] == "proposal" for e in obs.native)
    assert "write_file" not in str(env.journal.read(KEY))


def test_trace_cannot_leak_nested_values(setup):
    env = setup()
    key, private_body, raw_args, reasoning = (
        "FAKE_KEY",
        "inside-argument",
        "raw-nested",
        "mind-private",
    )
    reply = proposal(arguments='{"query":"test","extra":{"key":"FAKE_KEY","items":["raw-nested"]}}')
    reply["message"]["reasoning_content"] = reasoning
    native(env, reply)
    (obs,) = observations(env)
    assert obs.tools == ("search_materials",) and obs.action == "use_tool"
    assert obs.arguments_digest and obs.output_digest
    assert obs.native[-1]["kind"] == "proposal" and len(obs.native[-1]["call_ref"]) == 64
    exported = json.dumps(env.journal.read(KEY))
    assert not any(x in exported for x in (key, private_body, raw_args, reasoning))
    assert not any(x in exported for x in (CALL.call_id, "raw-id-new", 'arguments"'))


def test_fixed_preflight_pins_all_native_checks_and_rejects_old_batches(case, root):
    from evaluation.fixed_model import fixed_profile

    from evals.journal import Journal
    from evals.preflight import issues
    from evals.profile import Manifest, _digest, freeze
    from evals.runner import execute
    from evals.transport import offline_guarded

    p = fixed_profile(case)
    assert not issues(case, p, "primary", fixed=True)
    for capability in ("round_trip", "direct_answer", "rejection", "usage", "cancellation"):
        changed = p.primary.model_copy(
            update={"capabilities": tuple(c for c in p.primary.capabilities if c != capability)}
        )
        assert capability in issues(
            case, p.model_copy(update={"primary": changed}), "primary", fixed=True
        )
    original = freeze(p, (case,), (KEY,), False)
    assert original.protocol == 4
    old = original.model_dump(mode="json", exclude={"fingerprint", "native_revision"}) | {
        "protocol": 3
    }
    old_manifest = Manifest.model_validate_json(json.dumps(old | {"fingerprint": _digest(old)}))
    journal = Journal.create(root, old_manifest, 0)
    assert Journal.open(root, journal.batch).manifest.protocol == 3
    with pytest.raises(ValueError):
        execute(
            journal,
            p,
            (case,),
            fixed=lambda *_: pytest.fail("legacy batch dispatched"),
            resuming=True,
        )
    with pytest.raises(ValueError):
        offline_guarded(URL, journal, p, case, lambda: None)


@pytest.mark.parametrize(
    "role,payload,result",
    [
        ("judge", {"criteria": "grade", "answer": "output"}, {"score": 1}),
        ("simulator", {"question": "yes?", "facts": "fact"}, {"answer": "yes"}),
    ],
)
def test_judge_and_simulator_keep_their_own_schema(setup, role, payload, result):
    from evals.transport import ask

    env = setup(role)
    bodies = []

    def serve(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=envelope(json.dumps(result)))

    assert ask(wrap(env, serve), env.profile, role, payload) == result
    (body,) = bodies
    assert len(body["messages"]) == 2 and json.loads(body["messages"][1]["content"]) == payload
    assert "tools" not in body and body["response_format"] == {"type": "json_object"}
    assert not observations(env)[0].native


@pytest.mark.parametrize(
    ("code", "headers", "reason"),
    [
        (400, {"content-type": "application/json"}, "model_request_rejected"),
        (400, {}, "model_request_rejected"),
        (400, {"content-type": "text/plain"}, "model_request_rejected"),
        (503, {}, "model_result_unknown"),
    ],
)
def test_failed_http_stream_keeps_independent_usage(setup, code, headers, reason):
    from evaluation.test_transport import Chunks, stage

    env = setup()
    raw = {"error": {"message": "untrusted body"}, "usage": envelope()["usage"]}
    stream = Chunks(json.dumps(raw).encode())
    transport = wrap(env, lambda _: httpx.Response(code, stream=stream, headers=headers))
    with pytest.raises(ModelFailure, match=reason):
        stage(transport)
    assert stream.closed == 1 and stream.reads == 1
    assert env.journal.snapshot()["spent"] == 23 and not env.journal.snapshot()["pending"]
    assert "untrusted body" not in str(env.journal.read(KEY))


@pytest.mark.parametrize("effort", ["off", "high"])
def test_reasoning_only_on_matching_authorized_pair(setup, effort):
    from dataclasses import replace

    url = "https://api.deepseek.com/v1"
    env = setup(change=dict(endpoint=url, model="deepseek-flash", reasoning_effort=effort))
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        chosen = proposal(cid=f"raw-{len(sent)}")
        chosen["message"]["reasoning_content"] = "private-thought"
        return httpx.Response(200, json=envelope(choices=[chosen]))

    model = ChatModelGateway(
        enabled=True,
        base_url=url,
        model="deepseek-flash",
        api_key="FAKE_KEY",
        transport=wrap(env, handler),
    )
    task = dict(
        facts=FACTS,
        tools=(SEARCH,),
        exchange=NativeExchange(),
        reasoning_effort=effort,
        scope_revision="first",
    )
    for n in range(3):
        env.ctx = replace(env.ctx, call_id=f"charge-{n}")
        reply = model.decide(task, max_tokens=80, before_send=lambda: None, on_usage=lambda x: None)
        task["pair"] = (NativeCall(**reply["call"]), RESULT)
        if n == 1:
            task["scope_revision"] = "changed"
    assert [len(r["messages"]) for r in sent] == [2, 4, 2]
    previous, result = sent[1]["messages"][2:]
    assert result["tool_call_id"] == previous["tool_calls"][0]["id"] == "raw-1"
    if effort == "off":
        assert all(r["thinking"] == {"type": "disabled"} for r in sent)
        assert "reasoning_content" not in previous
    else:
        assert previous["reasoning_content"] == "private-thought"
    assert "private-thought" not in str(env.journal.read(KEY))
    assert "raw-1" not in str(env.journal.read(KEY))


def test_projection_rejects_detailed_native_envelope_even_without_summary():
    from study_route.tracing.redact import project_call

    data = dict(
        request={
            "tools": [{"type": "function"}],
            "messages": [
                {"role": "system", "content": "rules"},
                {
                    "role": "user",
                    "content": json.dumps({"tool_protocol": 4, "prompt": "private-request"}),
                },
            ],
        },
        response={
            "tool_calls": [{"id": "private-id"}],
            "text": "private-response",
            "arguments": {"unsafe": "private-args"},
        },
    )
    assert "private" not in str(project_call(data, detail=True))


def test_empty_reply_does_not_escape_accounting(setup):
    from evaluation.test_transport import stage

    env = setup()
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        stage(wrap(env, lambda _: httpx.Response(200, content=b"")))
    assert observations(env)[0].status == "invalid"
    assert env.journal.snapshot()["pending"] == ["call-1"]


def test_edited_or_unbacked_history_is_never_forwarded(setup):
    env = setup()
    with pytest.raises(ModelFailure, match="evaluation_input"):
        native(env, proposal(), facts=FACTS | {"tool_results": []})
    assert not env.journal.snapshot()["calls"]


@pytest.mark.parametrize(
    "first", [b"x" * 65537, httpx.ReadTimeout("private")], ids=["oversized", "timeout"]
)
def test_unreadable_error_stream_keeps_the_original_rejection_and_hold(setup, first):
    from evaluation.test_transport import Chunks, stage

    env = setup()
    stream = Chunks(first, b"unused")
    with pytest.raises(ModelFailure, match="model_request_rejected"):
        stage(wrap(env, lambda _: httpx.Response(400, stream=stream)))
    assert stream.closed == 1 and stream.reads == 1
    assert env.journal.snapshot()["pending"] == ["call-1"]


def _group(
    env, *, change=None, results=None, feedback=None, reply=None, middle_args=None, middle=None
):
    read = CATALOG.get("read_file").spec()
    middle = middle or read
    if middle_args is None:
        middle_args = {"file_id": "b" * 32} if feedback else {"file_id": "b" * 32, "version": 1}
    calls = tuple(
        NativeCall(
            f"raw-{c}",
            middle.name if c == "B" else read.name,
            middle_args if c == "B" else {"file_id": c.lower() * 32, "version": 1},
        )
        for c in "ABC"
    )
    facts = FACTS | dict(
        tool_results=[
            RESULT
            if c == "B" and middle == SEARCH
            else dict(
                tool=read.name,
                slot=f"read.{n}",
                kind="file_slice",
                status="ok",
                refs=[],
                complete=True,
                data=dict(
                    kind="file",
                    file_id=c.lower() * 32,
                    version=1,
                    offset=0,
                    text=c,
                    next_offset=None,
                ),
            )
            for n, c in enumerate("ABC", 1)
            if not feedback or c != "B"
        ]
    )
    allowed = tuple(facts["tool_results"])
    paired = list(allowed)
    if feedback:
        allowed += (feedback,)
        paired.insert(1, feedback)
    if reply is None:
        reply = proposal()
        reply["message"]["tool_calls"] = [
            proposal(read.name, f"next-{c}", json.dumps({"file_id": c, "version": 1}))["message"][
                "tool_calls"
            ][0]
            for c in "DEF"
        ]
    guard = wrap(env, lambda request: httpx.Response(200, json=envelope(choices=[reply])))

    def alter(request):
        body = json.loads(request.content)
        if change:
            change(body)
        return guard.handle_request(
            httpx.Request("POST", request.url, headers=request.headers, json=body)
        )

    gateway = ChatModelGateway(
        enabled=True,
        base_url=URL,
        model="flash",
        api_key="FAKE_KEY",
        transport=httpx.MockTransport(alter),
    )
    exchange = NativeExchange()
    exchange.remember(
        (gateway.route_id, gateway.model, gateway.config_revision, None, "scope", "groups"),
        [],
        NativeBatch(calls, frozenset()),
        None,
    )
    return gateway.decide(
        dict(
            facts=facts,
            tools=(read, SEARCH) if middle == SEARCH else (read,),
            scope_revision="scope",
            exchange=exchange,
            registered=frozenset({read.name, middle.name, "write_file"}),
            seen={c.call_id for c in calls},
            pairs=tuple(zip(calls, results or paired, strict=True)),
            permitted_results=tuple(results or allowed),
        ),
        max_tokens=256,
        before_send=lambda: None,
        on_usage=lambda counts: None,
    )


def test_group_transport(setup):
    from evals import observations as observed

    env = setup()
    result = _group(env)
    assert [c["call_id"] for c in result["calls"]] == ["next-D", "next-E", "next-F"]
    (record,) = observations(env)
    response = record.model_dump()
    proposals = observed.proposals
    assert [p["ordinal"] for p in proposals(response)] == [0, 1, 2]
    assert len({p["call_ref"] for p in proposals(response)}) == 3
    assert len({p["arguments_digest"] for p in proposals(response)}) == 3
    assert record.tool is None and all(p["tool"] == "read_file" for p in proposals(response))
    assert record.status == "ok" and env.journal.snapshot()["spent"] == 23
    assert "raw-A" not in str(env.journal.read(KEY)) and "next-D" not in str(env.journal.read(KEY))
    charges = env.journal.snapshot()["calls"]

    def swap(body):
        messages = body["messages"]
        messages[-1], messages[-2] = messages[-2], messages[-1]

    invalid_sends = 0
    for change in (
        lambda b: b["messages"].pop(-2),
        swap,
        lambda b: b["messages"][2]["tool_calls"][1].update(id="raw-A"),
        lambda b: b["messages"][-1].update(content=b["messages"][-2]["content"]),
        lambda b: b["messages"][-1].update(
            content=b["messages"][-1]["content"].replace("1", "true")
        ),
        lambda b: b["messages"][2].update(reasoning_content="stale"),
        lambda b: b["messages"][1].update(content=json.dumps(FACTS)),
    ):
        bad = setup()
        with pytest.raises(ModelFailure, match="evaluation_input"):
            _group(bad, change=change)
        invalid_sends += len(bad.journal.snapshot()["calls"])
    assert invalid_sends == 0 and len(charges) == 1


def test_group_transport_checks_program_feedback_and_window_even_with_matching_wire(setup):
    feedback = dict(
        ordinal=1, status="not_executed", reason="invalid_arguments", missing=["version"]
    )
    env = setup()
    _group(env, feedback=feedback)
    assert observations(env)[0].status == "ok"
    for change in (
        dict(ordinal=0),
        dict(ordinal=True),
        dict(status="found"),
        dict(reason="invented"),
        dict(missing=["private"]),
        dict(secret="unsafe"),
    ):
        bad = setup()
        with pytest.raises(ModelFailure, match="evaluation_input"):
            _group(bad, feedback=feedback | change)
        assert not bad.journal.snapshot()["calls"]
    results = [
        dict(
            tool="read_file",
            slot=f"read.{n}",
            kind="file_slice",
            status="ok",
            refs=[],
            complete=True,
            data=dict(
                kind="file", file_id=c.lower() * 32, version=1, offset=0, text=c, next_offset=None
            ),
        )
        for n, c in enumerate("ABC", 1)
    ]
    for forged in (
        [results[0], results[2], results[1]],
        [results[0], results[0], results[2]],
        [*results[:2], results[2] | dict(data=dict(file_id="c" * 32, version=True, offset=0))],
    ):
        bad = setup()
        with pytest.raises(ModelFailure, match="evaluation_input"):
            _group(bad, results=forged)
        assert not bad.journal.snapshot()["calls"]


def test_group_duplicate_reply_id_never_proves_a_start(setup):
    env = setup()
    invalid = proposal("read_file")
    invalid["message"]["tool_calls"] *= 2
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        _group(env, reply=invalid)
    (obs,) = observations(env)
    assert obs.status == "invalid" and obs.native[-1]["kind"] == "rejected"
    assert len(env.journal.snapshot()["calls"]) == 1 and env.journal.snapshot()["spent"] == 23


def test_group_denial_keeps_other_positions_without_exposing_hidden_request(setup):
    from evals.observations import proposals

    env = setup()
    reply = proposal("read_file", "read-first")
    reply["message"]["tool_calls"].extend(
        proposal("write_file", "hidden-call")["message"]["tool_calls"]
    )
    assert _group(env, reply=reply)["denied"] == [1]
    (obs,) = observations(env)
    assert [p["tool"] for p in proposals(obs.model_dump())] == ["read_file", None]
    assert "write_file" not in str(env.journal.read(KEY)) and "hidden-call" not in str(
        env.journal.read(KEY)
    )
    assert obs.native[1]["denied"] and not obs.native[1].get("arguments_digest")


def test_group_feedback_must_correspond_to_an_actual_omission(setup):
    env = setup()
    feedback = dict(
        ordinal=1, status="not_executed", reason="invalid_arguments", missing=["version"]
    )
    with pytest.raises(ModelFailure, match="evaluation_input"):
        _group(env, feedback=feedback, middle_args={"file_id": "b" * 32, "version": 1})
    assert not env.journal.snapshot()["calls"]


def test_group_decodes_private_markers_in_later_arguments(setup):
    env = setup()
    with pytest.raises(ModelFailure, match="evaluation_marker"):
        _group(env, middle=SEARCH, middle_args={"query": 'bad"marker'})
    assert not env.journal.snapshot()["calls"]


def test_group_probe_reports_incomparable_without_second_charge(setup):
    from evals.probes import _decide, observed

    env = setup()
    batch = proposal(cid="alpha")
    batch["message"]["tool_calls"] += proposal(cid="beta")["message"]["tool_calls"]
    model = ChatModelGateway(
        enabled=True,
        base_url=URL,
        model="flash",
        api_key="FAKE_KEY",
        transport=wrap(env, lambda _: httpx.Response(200, json=envelope(choices=[batch]))),
    )
    _decide(
        model,
        dict(facts=FACTS, tools=(SEARCH,), pair=(CALL, RESULT), reasoning_effort=None),
        256,
        "scope",
    )
    (response,) = observations(env)
    assert observed({}, response.model_dump())["status"] == "skipped"
    assert len(env.journal.snapshot()["calls"]) == 1 and env.journal.snapshot()["spent"] == 23


def test_group_native_projection_never_accepts_incomplete_positions(setup):
    from evals.observations import proposals

    env = setup()
    _group(env)
    (obs,) = observations(env)
    for key in ("ordinal", "tool", "call_ref", "arguments_digest"):
        value = obs.model_dump()
        del value["native"][0][key]
        assert not proposals(value)


@pytest.mark.parametrize(
    "bad", [{"extra": "private"}, {"offset": "bad"}, {"version": 1, "extra": "private"}]
)
def test_group_guard_rejects_unsafe_parameters_even_if_authorized(setup, bad):
    env = setup()
    feedback = (
        None
        if "version" in bad
        else dict(ordinal=1, status="not_executed", reason="invalid_arguments", missing=["version"])
    )
    with pytest.raises(ModelFailure, match="evaluation_input"):
        _group(env, feedback=feedback, middle_args={"file_id": "b" * 32, **bad})
    assert not env.journal.snapshot()["calls"]


@pytest.mark.parametrize("change", [dict(file_id="d" * 32), dict(version=2), dict(offset=1)])
def test_group_read_target_rejects_other_authorized_file(setup, change):
    env = setup()
    with pytest.raises(ModelFailure, match="evaluation_input"):
        _group(env, middle_args=dict(file_id="b" * 32, version=1) | change)
    assert not env.journal.snapshot()["calls"]


@pytest.mark.parametrize(
    "fault",
    ["swap", "version", "page", "view", "listing", "file_shape", "wire_refs", None, "fallback"],
)
def test_group_page_and_file_bindings_before_send(setup, fault):
    from dataclasses import replace

    env = setup()
    env.ctx = replace(env.ctx, editions={"A": "v1", "B": "v2"})
    tool = "read_file" if fault == "file_shape" else "read_material_page"
    calls, results = [], []
    for number, mid in enumerate(("A", "B"), 1):
        args = dict(material_id=mid, page=number)
        if fault == "fallback":
            args["view"] = "image"
        if fault == "file_shape":
            args = dict(file_id=mid.lower() * 32, version=1)
        calls.append(NativeCall(mid, tool, args))
        page = dict(material_id=mid, version=f"v{number}", page=number, view="text")
        status = "vision_unavailable" if fault == "fallback" else "text"
        data = dict(page_ref=page, status=status, passage_count=1)
        if fault == "file_shape":
            data = dict(kind="file_list", files=[], **args, offset=0)
            status = "ok"
        results.append(
            dict(
                tool=tool,
                slot=f"read.{number}",
                kind="file_slice" if fault == "file_shape" else "material_page",
                data=data,
                status=status,
                refs=[],
                complete=status != "vision_unavailable",
            )
        )
    first, second = results
    if fault == "swap":
        first["data"], second["data"] = second["data"], first["data"]
    elif fault in ("version", "page", "view"):
        first["data"]["page_ref"][fault] = {"version": "v2", "page": 2, "view": "image"}[fault]
    elif fault == "wire_refs":
        first["refs"] = ["material:B"]
    elif fault == "listing":
        first.update(kind="directory", data=dict(files=[], total=0), status="empty")
    guard = wrap(env, lambda _: httpx.Response(200, json=envelope(choices=[proposal(tool)])))
    model = ChatModelGateway(
        enabled=True, base_url=URL, model="flash", api_key="FAKE_KEY", transport=guard
    )
    exchange = NativeExchange()
    exchange.remember(
        (model.route_id, model.model, model.config_revision, None, "scope", "groups"),
        [],
        NativeBatch(tuple(calls), frozenset()),
        None,
    )

    def send():
        return model.decide(
            dict(
                facts=FACTS | dict(tool_results=results),
                tools=(CATALOG.get(tool).spec(),),
                scope_revision="scope",
                exchange=exchange,
                registered=frozenset({tool}),
                seen={"A", "B"},
                pairs=tuple(zip(calls, results, strict=True)),
                permitted_results=tuple(results),
            ),
            max_tokens=256,
            before_send=lambda: None,
            on_usage=lambda counts: None,
        )

    if fault in (None, "fallback"):
        send()
        assert len(env.journal.snapshot()["calls"]) == 1
    else:
        with pytest.raises(ModelFailure, match="evaluation_input"):
            send()
        assert not env.journal.snapshot()["calls"]
