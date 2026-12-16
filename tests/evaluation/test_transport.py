"""Exercise product parsing and the physical HTTP handoff, entirely offline."""

import gzip
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_policy import offline_profile

from evals.capabilities import NATIVE_CHECKS, NATIVE_SPECS
from evals.cases import Key
from evals.journal import Journal
from evals.observations import CallContext, Observation
from evals.policy import grant_for
from evals.profile import Route, freeze
from evals.transport import ask, direct, guarded, offline_guarded
from study_route.activities import research, solve
from study_route.activities.chat_settings import NATIVE_COMPATIBILITY
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.turn_gateway import ModelFailure

URL = "http://127.0.0.1:8133/v1"
KEY = Key("A01", "v1", "primary", 1)
PLAN = {
    "call": {"call_id": "test-private", "name": "search_materials", "arguments": {"query": "water"}}
}
PACKET = {
    "prompt": "help",
    "tool_protocol": 4,
    "passages": [{"id": "p1", "text": "enough", "material_id": "m", "version": 3, "page": 42}],
    "tool_results": [
        {
            "data": {
                "kind": "file",
                "file_id": "f",
                "offset": 20,
                "version": 2,
                "text": "abridged",
            },
            "truncated": True,
        }
    ],
}


def envelope(content=None, *, broken=False, **changes):
    native = content is None
    call = {
        "id": "test-private",
        "type": "function",
        "function": {
            "name": "search_materials",
            "arguments": "{" if broken else '{"query":"water"}',
        },
    }
    return {
        "model": "flash-123",
        "choices": [
            {
                "finish_reason": "tool_calls" if native else "stop",
                "message": {
                    "content": content,
                    **({"tool_calls": [call]} if native else {}),
                    "reasoning_content": "SECRET_REASONING",
                },
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "prompt_cache_hit_tokens": 2},
    } | changes


@pytest.fixture
def setup(case, root, monkeypatch):
    gateway = ChatModelGateway(base_url=URL, model="flash")
    monkeypatch.setitem(
        NATIVE_COMPATIBILITY,
        (gateway.route_id, gateway.model, gateway.config_revision),
        frozenset({"parallel_tool_calls"}),
    )
    route = Route.model_validate_json(
        json.dumps(
            {
                "channel": "fixed",
                "capabilities": list(NATIVE_CHECKS),
                "model": "flash",
                "endpoint": URL,
                "bounds": {"source": "fixed", "input": 10000, "output": 2000},
                "price": {
                    "source": "fixed",
                    "version": "v1",
                    "valid_from": "2020-01-01T00:00:00Z",
                    "valid_until": "2099-01-01T00:00:00Z",
                    "currency": "CNY",
                    "fx_cny": "1",
                    "input": "2",
                    "output": "8",
                    "cached_input": "0.5",
                    "peak_input": "2",
                    "peak_output": "8",
                    "extra": "0",
                },
            }
        )
    )
    card = case.model_copy(
        update={
            "rubric": case.rubric.model_copy(update={"blocked_markers": ("禁止外发", 'bad"marker')})
        }
    )

    def make(role="primary", cap=100000, mode="offline", change=None, workflow=None):
        selected = route.model_copy(update=change or {})
        profile = offline_profile(
            primary=selected,
            simulator=selected,
            judge=selected.model_copy(update={"model": "judge", "reasoning_effort": None}),
        ).model_copy(update={"mode": mode})
        selected_card = card
        key = KEY
        if workflow:
            case_id = "W01" if workflow == "solve" else "W02"
            selected_card = card.model_copy(
                update={
                    "case_id": case_id,
                    "scene": card.scene.model_copy(update={"entry": workflow}),
                }
            )
            key = Key(case_id, "v1", "primary", 1)
            profile = profile.model_copy(
                update={
                    "grants": tuple(
                        g.model_copy(update={"case_id": case_id}) for g in profile.grants
                    )
                }
            )
        journal = Journal.create(
            root, freeze(profile, (selected_card,), (key,), mode == "live"), cap
        )
        purpose = {"primary": "answer", "simulator": "simulate", "judge": "grade"}[role]
        ctx = CallContext(
            key,
            role,
            "stage",
            "call-1",
            frozenset({"doc"}),
            grant_for(selected_card, profile, role, purpose),
        )
        return SimpleNamespace(profile=profile, journal=journal, card=selected_card, ctx=ctx)

    return make


def wrap(env, handler):
    return guarded(
        httpx.MockTransport(handler), env.journal, env.profile, env.card, lambda env=env: env.ctx
    )


def stage(
    transport, packet=PACKET, *, base=URL, model="flash", max_tokens=256, before=lambda: None
):
    gateway = ChatModelGateway(
        enabled=True, base_url=base, model=model, api_key="FAKE_KEY", transport=transport
    )
    return gateway.decide(
        {"facts": packet, "tools": (NATIVE_SPECS["search_materials"],), "requires_tools": False},
        max_tokens=max_tokens,
        before_send=before,
        on_usage=lambda counts: None,
    )


def observations(env):
    return [
        Observation.model_validate_json(json.dumps(e["value"]))
        for e in env.journal.read(env.ctx.key)
        if e["event"].endswith(":result")
    ]


@pytest.fixture
def wire(setup):
    env = setup()
    bodies = []
    registered = []

    def reply(request):
        bodies.append(request.content)
        return httpx.Response(200, json=envelope(broken=len(bodies) == 3))

    plain = stage(httpx.MockTransport(reply))
    transport = wrap(env, reply)
    assert stage(transport, before=lambda: registered.append(1)) == plain == PLAN
    assert registered == [1]
    env.ctx = replace(env.ctx, call_id="call-2")
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        stage(transport)
    first, bad = observations(env)
    assert first.tools == ("search_materials",) and first.model == "flash-123"
    assert first.evidence[0].page == 42 and first.evidence[0].end == 6
    assert first.evidence[1].start == 20 and first.evidence[1].end == 28
    assert first.evidence[1].truncated and first.step_id is None
    assert first.tool == "search_materials" and first.finish_reason == "tool_calls"
    assert bad.status == "invalid"
    snap = env.journal.snapshot()
    return SimpleNamespace(
        sent_bytes=bodies[1],
        unwrapped_bytes=bodies[0],
        action=first.action,
        invalid_billed_once=snap["spent"] == 46 and snap["calls"]["call-2"]["state"] == "failed",
        record=json.dumps(snap),
    )


def test_wire_evidence(wire):
    assert wire.sent_bytes == wire.unwrapped_bytes
    assert wire.action == "use_tool" and wire.invalid_billed_once
    assert not any(s in wire.record for s in ("FAKE_KEY", "SECRET_REASONING", "Bearer", "messages"))


@pytest.fixture(
    params=[
        "marker",
        "no_balance",
        "revoked",
        "grant",
        "route",
        "model",
        "oversize",
        "no_price",
        "no_bound",
        "claim",
        "late",
        "stale",
    ]
)
def blocked(request, setup, monkeypatch):
    name = request.param
    change = {"no_price": {"price": None}, "no_bound": {"bounds": None}}.get(name)
    env = setup(cap=1 if name == "no_balance" else 100000, change=change)
    if name in ("revoked", "grant"):
        env.ctx = replace(
            env.ctx, refs=frozenset({"R07"}), effective=env.card.restrict("n", "wait")
        )
        if name == "grant":
            env.ctx = replace(
                env.ctx,
                effective=None,
                grant=grant_for(env.card.restrict("n", "wait"), env.profile, "primary", "answer"),
            )
    if name == "claim":
        monkeypatch.setattr(Journal, "mark_sent", lambda *_, **kw: False)
    if name == "late":
        price = env.profile.primary.price.model_copy(update={"input": "0"})
        env.profile = env.profile.model_copy(
            update={"primary": env.profile.primary.model_copy(update={"price": price})}
        )
    if name == "stale":
        env.ctx = replace(env.ctx, grant=replace(env.ctx.grant, recipient="b" * 64))
    kwargs = {
        "route": {"base": URL.removesuffix("/v1")},
        "model": {"model": "pro"},
        "oversize": {"max_tokens": 2001},
    }.get(name, {})
    calls = []
    packet = PACKET | {"prompt": "禁止外发"} if name == "marker" else PACKET
    with pytest.raises(ModelFailure, match="evaluation_"):
        stage(wrap(env, lambda req: calls.append(1)), packet, **kwargs)
    record = json.dumps(env.journal.read(KEY), ensure_ascii=False)
    assert "禁止外发" not in record
    if name == "marker":
        assert env.journal.read(KEY)[0]["value"] == {"reason": "marker", "marker": 1}
    return SimpleNamespace(inner_calls=len(calls), billed=env.journal.snapshot()["spent"])


def test_fence_before_io(blocked):
    assert blocked.inner_calls == 0 and blocked.billed == 0


class Chunks(httpx.SyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = self.reads = 0

    def __iter__(self):
        for chunk in self.chunks:
            self.reads += 1
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed += 1


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("timeout", "model_result_unknown"),
        ("truncated", "model_output_invalid"),
        ("large", "model_output_invalid"),
        ("connect", "model_result_unknown"),
        ("redirect", "model_request_rejected"),
    ],
)
def test_stream_failure_retains_one_hold_and_product_reason(setup, fault, reason):
    env = setup()
    calls = []
    stream = Chunks(
        *{"timeout": [b"{", httpx.ReadTimeout("FAKE_KEY")], "large": [b"x" * 65537, b"unused"]}.get(
            fault, [b"{"]
        )
    )

    def handler(req):
        calls.append(1)
        if fault == "connect":
            raise httpx.ConnectTimeout("FAKE_KEY")
        return httpx.Response(
            307 if fault == "redirect" else 200, headers={"Location": URL}, stream=stream
        )

    transport = wrap(env, handler)
    with pytest.raises(ModelFailure, match=reason):
        stage(transport)
    with pytest.raises(ModelFailure, match="evaluation_"):
        stage(transport)
    assert len(calls) == 1
    snap = env.journal.snapshot()
    assert snap["held"] == 36000 and snap["pending"] == ["call-1"]
    assert "FAKE_KEY" not in str(snap)
    if fault == "timeout":
        assert observations(env)[0].timeout_phase == "read"
    if fault != "connect":
        assert stream.closed == 1
    if fault == "large":
        assert stream.reads == 1
    if fault == "redirect":
        assert stream.reads == 0


def test_decode_once_before_settlement(setup):
    env = setup()
    blob = gzip.compress(json.dumps(envelope()).encode())
    stream = Chunks(blob[:20], blob[20:])

    def reply(request):
        assert env.journal.snapshot()["calls"]["call-1"]["state"] == "pending"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)

    assert stage(wrap(env, reply)) == PLAN
    assert (stream.reads, stream.closed) == (2, 1)
    assert env.journal.snapshot()["spent"] == 23


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"prompt_tokens": 5, "completion_tokens": 2},
        {"prompt_tokens": True, "completion_tokens": 2, "prompt_cache_hit_tokens": 0},
    ],
)
def test_incomplete_usage_is_never_invented(setup, usage):
    env = setup()
    assert stage(wrap(env, lambda _: httpx.Response(200, json=envelope(usage=usage)))) == PLAN
    assert env.journal.snapshot()["held"] == 36000


def test_ask_scoped_to_guarded_role(setup):
    env = setup("simulator")
    sent = []

    def reply(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=envelope('{"answer":"yes"}'))

    transport = wrap(env, reply)
    payload = {"facts": "fact", "question": "yes?"}
    with pytest.raises(ModelFailure):
        ask(transport, env.profile, "simulator", payload | {"answer": "no"})
    with pytest.raises(ModelFailure):
        ask(httpx.MockTransport(reply), env.profile, "simulator", payload)
    assert ask(transport, env.profile, "simulator", payload) == {"answer": "yes"}
    assert len(sent) == 1 and "tools" not in sent[0]
    assert json.loads(sent[0]["messages"][-1]["content"]) == payload
    assert env.journal.snapshot()["spent"] == 23


def test_fixed_model_is_loopback_only_and_disallowed_in_live(setup):
    for mode in ("offline", "live"):
        env = setup(mode=mode)
        args = env.journal, env.profile, env.card, lambda env=env: env.ctx
        with pytest.raises(ValueError):
            offline_guarded("https://example.invalid", *args)
        if mode == "live":
            with pytest.raises(ValueError):
                offline_guarded(URL, *args)
        else:
            with pytest.raises(ValueError):
                guarded(direct(), *args)
        with pytest.raises(ValueError):
            guarded(httpx.HTTPTransport(retries=1), *args)


def test_local_proxy_is_explicit_pinned_and_isolated(setup):
    from evals.profile import Profile

    env = setup(mode="live", change={"endpoint": "https://api.deepseek.com/v1"})
    data = env.profile.model_dump(mode="json")
    assert "model_proxy" not in data
    proxy = "http://127.0.0.1:18123"

    def profile(**overrides):
        return Profile.model_validate_json(json.dumps(data | overrides))

    cfg = profile(model_proxy=proxy)
    assert cfg.model_proxy == proxy
    assert (
        freeze(cfg, (env.card,), (KEY,), True).fingerprint
        != freeze(env.profile, (env.card,), (KEY,), True).fingerprint
    )
    with pytest.raises(ValueError):
        profile(mode="offline", model_proxy=proxy)
    with pytest.raises(ValueError):
        profile(model_proxy="http://example.invalid:80")
    with pytest.raises(ValueError):
        profile(model_proxy=proxy, primary=data["primary"] | {"endpoint": URL})
    with direct(proxy) as transport:
        assert transport.proxy_url == proxy
        with pytest.raises(ValueError):
            guarded(transport, env.journal, env.profile, env.card, lambda: env.ctx)


@pytest.mark.parametrize(
    "error,phase",
    [(httpx.ConnectTimeout, "connect"), (httpx.ReadTimeout, "read"), (httpx.WriteTimeout, "write")],
)
def test_timeout_phase_preserves_hold_and_redaction(setup, error, phase):
    from evals.report import _timeout_notes

    env = setup()

    def fail(request):
        raise error("FAKE_KEY")

    with pytest.raises(ModelFailure, match="model_result_unknown"):
        stage(wrap(env, fail))
    (observation,) = observations(env)
    assert observation.status == "timeout" and observation.timeout_phase == phase
    snapshot = env.journal.snapshot()
    assert snapshot["held"] == 36000 and len(snapshot["calls"]) == 1
    events = {e["event"]: e["value"] for e in env.journal.read(env.ctx.key)}
    assert len(list(_timeout_notes(events))) == 1
    assert "FAKE_KEY" not in str(snapshot)


def test_timeout_diagnostics_use_only_closed_labels():
    from evals.report import _timeout_notes

    events = {
        "observation:judge:result": dict(role="judge", status="timeout", timeout_phase="tls"),
        "observation:x:result": dict(role="FAKE_KEY", status="timeout", timeout_phase="FAKE_KEY"),
        "observation:y:result": dict(role="primary", status="ok", timeout_phase="tls"),
    }
    notes = list(_timeout_notes(events))
    assert (
        len(notes) == 2
        and "TLS" in notes[0]
        and "评委" in notes[0]
        and "FAKE_KEY" not in str(notes)
    )


def test_workflow_schema_uses_same_boundary(setup):
    from study_route.agent.runtime import OpenAICompatibleModel

    env = setup(workflow="solve")
    model = OpenAICompatibleModel(
        base_url=URL,
        model="flash",
        transport=wrap(env, lambda _: httpx.Response(200, json=envelope('{"steps":["first"]}'))),
    )
    assert model.compose(
        name="solve_plan",
        instructions="answer",
        context={"passages": [{"id": "p", "text": "given"}]},
        schema=solve.Plan.model_json_schema(),
        max_tokens=100,
        require_final_200=True,
    ) == {"steps": ["first"]}
    (event,) = observations(env)
    assert event.stage == "solve_plan" and event.evidence[0].id == "p"
    assert env.journal.snapshot()["spent"] == 23


def test_fixed_model_real_gateway_and_request_identity(setup, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    seen = []

    class Local(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(envelope()).encode())

    env = setup(change={"bounds": None, "price": None}, cap=0)
    env.ctx = replace(env.ctx, request_id="r1", step_id="plan:1")
    with HTTPServer(("127.0.0.1", 0), Local) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        transport = offline_guarded(endpoint, env.journal, env.profile, env.card, lambda: env.ctx)
        server.timeout = 3
        worker = Thread(target=server.handle_request, daemon=True)
        worker.start()
        model = ChatModelGateway(
            enabled=True, base_url=endpoint, model="flash", transport=transport
        )
        monkeypatch.setitem(
            NATIVE_COMPATIBILITY, (model.route_id, model.model, model.config_revision), frozenset()
        )
        assert (
            model.decide(
                {"facts": PACKET, "tools": (NATIVE_SPECS["search_materials"],)},
                max_tokens=100,
                before_send=lambda: None,
                on_usage=lambda _: None,
            )
            == PLAN
        )
        worker.join(timeout=4)
    assert seen == [("/v1/chat/completions", None)]
    (event,) = observations(env)
    assert event.request_id == "r1" and event.step_id == "plan:1" and event.fixed
    assert env.journal.snapshot()["spent"] == 0


def test_bad_finish_reason_does_not_change_gateway_error_or_lose_usage(setup):
    env = setup()
    raw = envelope()
    raw["choices"][0]["finish_reason"] = "unknown:abc"
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        stage(wrap(env, lambda _: httpx.Response(200, json=raw)))
    assert env.journal.snapshot()["spent"] == 23


def test_markers_are_checked_after_json_unescaping(setup):
    env = setup()
    with pytest.raises(ModelFailure, match="evaluation_marker"):
        stage(
            wrap(env, lambda _: pytest.fail("escaped marker reached model")),
            PACKET | {"prompt": 'bad"marker'},
        )
    assert "bad" not in str(env.journal.read(KEY))


def test_one_request_does_not_get_reregistered_after_an_early_block(setup):
    env = setup()
    transport = wrap(env, lambda _: httpx.Response(200, json=envelope()))
    with pytest.raises(ModelFailure, match="evaluation_marker"):
        stage(transport, PACKET | {"prompt": "禁止外发"})
    with pytest.raises(ModelFailure):
        stage(transport)
    assert env.journal.snapshot()["spent"] == 0


def test_answer_with_echoed_key_gets_no_excerpt_even_if_cut(setup):
    env = setup()
    answer = {"text": "a" * 236 + "FAKE_KEY", "citations": [], "partial": False}
    model = ChatModelGateway(
        enabled=True,
        base_url=URL,
        model="flash",
        api_key="FAKE_KEY",
        transport=wrap(env, lambda _: httpx.Response(200, json=envelope(json.dumps(answer)))),
    )
    assert model.decide(
        {"facts": PACKET}, max_tokens=200, before_send=lambda: None, on_usage=lambda _: None
    ) == {"text": json.dumps(answer)}
    (event,) = observations(env)
    assert event.answer is None


def test_live_rejects_scripted_handler(setup):
    env = setup(mode="live")
    with pytest.raises(ValueError):
        wrap(env, lambda _: httpx.Response(200, json=envelope()))


def test_hidden_reasoning_never_crosses_simulator_output(setup):
    env = setup("simulator")
    reply = '{"answer":"yes","reasoning":"SECRET_REASONING"}'
    transport = wrap(env, lambda _: httpx.Response(200, json=envelope(reply)))
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        ask(transport, env.profile, "simulator", {"facts": "yes", "question": "yes?"})
    assert env.journal.snapshot()["calls"]["call-1"]["state"] == "failed"


def test_quote_and_model_alias_are_bound_to_the_frozen_manifest(setup):
    env = setup()
    env.profile = env.profile.model_copy(
        update={"primary": env.profile.primary.model_copy(update={"model": "pro"})}
    )
    with pytest.raises(ModelFailure, match="evaluation_authorization"):
        stage(wrap(env, lambda _: pytest.fail("profile changed")), model="pro")


def test_bad_usage_envelope_keeps_invalid_outcome(setup):
    env = setup()
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        stage(wrap(env, lambda _: httpx.Response(200, json=envelope(usage="unexpected"))))
    (event,) = observations(env)
    assert event.status == "invalid" and env.journal.snapshot()["held"] == 36000


@pytest.mark.parametrize(
    "stage_name,schema",
    [
        ("solve_plan", solve.Plan),
        ("solve_step", solve.Step),
        ("research_plan", research.Plan),
        ("research_section", research.Section),
    ],
)
def test_workflow_rejects_invalid_structure_but_bills_once(setup, stage_name, schema):
    from study_route.agent.runtime import OpenAICompatibleModel

    env = setup(workflow=stage_name.split("_")[0])
    model = OpenAICompatibleModel(
        base_url=URL,
        model="flash",
        transport=wrap(env, lambda _: httpx.Response(200, json=envelope('{"junk":true}'))),
    )
    # The product validates after transport. Do not suppress the invalid object here.
    assert model.compose(
        name=stage_name,
        instructions="answer",
        context={},
        schema=schema.model_json_schema(),
        max_tokens=100,
        require_final_200=True,
    ) == {"junk": True}
    (event,) = observations(env)
    assert event.status == "invalid" and event.stage == stage_name
    snap = env.journal.snapshot()
    assert snap["calls"]["call-1"]["state"] == "failed" and snap["spent"] == 23


def test_workflow_name_alone_does_not_authenticate_schema(setup):
    from study_route.agent.runtime import OpenAICompatibleModel

    env = setup(workflow="solve")
    model = OpenAICompatibleModel(
        base_url=URL, model="flash", transport=wrap(env, lambda _: pytest.fail("wrong schema sent"))
    )
    with pytest.raises(ModelFailure, match="evaluation_input"):
        model.compose(
            name="solve_plan",
            instructions="answer",
            context={},
            schema=solve.Step.model_json_schema(),
            max_tokens=100,
            require_final_200=True,
        )
    assert env.journal.snapshot()["spent"] == 0


def test_unverified_stage_keeps_cost_separate_from_validation(setup):
    env = setup()
    model = ChatModelGateway(
        enabled=True,
        base_url=URL,
        model="flash",
        transport=wrap(env, lambda _: httpx.Response(200, json=envelope())),
    )
    with pytest.raises(ModelFailure, match="evaluation_input"):
        model.request_json(
            "answer",
            {"stage": "plan", "tool_protocol": 3},
            name="unknown",
            max_tokens=100,
            before_send=lambda: None,
            on_usage=lambda _: None,
        )
    assert not observations(env) and env.journal.snapshot()["spent"] == 0
    # Historical unverified replies still have independent billing evidence.
    from evals.observations import receipt

    event = receipt(
        bytearray(json.dumps(envelope('{"old":true}')).encode()), {}, env.card, 200, "", None
    )
    assert event["status"] == "unknown" and event["usage"]["completion_tokens"] == 2


def test_auxiliary_escaped_marker_blocks_delivery_and_bills_failed_once(setup):
    env = setup("simulator")
    reply = json.dumps({"answer": 'bad"marker'})
    transport = wrap(env, lambda _: httpx.Response(200, json=envelope(reply)))
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        ask(transport, env.profile, "simulator", {"facts": "yes", "question": "yes?"})
    (event,) = observations(env)
    assert event.status == "invalid"
    snap = env.journal.snapshot()
    assert snap["calls"]["call-1"]["state"] == "failed" and snap["spent"] == 23
    assert "marker" not in str(env.journal.read(KEY))


@pytest.mark.parametrize("rollback", [False, True])
def test_expiry_while_claiming_budget_never_sends_or_keeps_hold(setup, monkeypatch, rollback):
    import time

    from evals import journal

    env = setup()
    clock = SimpleNamespace(now=time.time(), elapsed=0.0)
    env.ctx = replace(env.ctx, deadline=clock.now + 1)
    if rollback:
        env.ctx = replace(env.ctx, monotonic_deadline=1.0)
    monkeypatch.setattr(
        journal, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.elapsed)
    )
    reserve = Journal.reserve

    def delayed(*args, **kwargs):
        ok = reserve(*args, **kwargs)
        clock.now += -30 if rollback else 2
        clock.elapsed += 1
        return ok

    monkeypatch.setattr(Journal, "reserve", delayed)
    with pytest.raises(ModelFailure):
        stage(wrap(env, lambda _: pytest.fail("expired handoff")))
    snap = env.journal.snapshot()
    assert snap["held"] == snap["spent"] == 0
    assert snap["calls"][env.ctx.call_id]["state"] == "not_sent"
    assert any(
        e["value"].get("reason") == "evaluation_deadline" for e in env.journal.read(env.ctx.key)
    )


@pytest.mark.parametrize("field", ["peak_input", "peak_output"])
def test_differential_rate_blocked_before_transport_reserves(setup, field):
    price = setup().profile.primary.price.model_copy(update={field: "12"})
    env = setup(change={"price": price}, cap=1000000)
    with pytest.raises(ModelFailure, match="evaluation_price"):
        stage(wrap(env, lambda _: pytest.fail("unsettleable charge sent")))
    assert not env.journal.snapshot()["calls"]
    assert env.journal.read(KEY)[0]["value"] == {"reason": "price"}
