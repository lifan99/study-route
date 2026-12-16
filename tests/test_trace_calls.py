"""Synthetic, synchronous HTTP model calls backed by the real turn ledger."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from hashlib import sha256
from threading import Barrier

import httpx
import pytest
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, project
from test_turn_gateway_http import isolated_app

from study_route.activities.runtime_bridge import ActivityProjection
from study_route.activities.turn_tools import TurnGateway
from study_route.agent.turn_gateway import ModelFailure, ModelGateway
from study_route.db import connect
from study_route.runtime import gateway, store
from study_route.runtime.contracts import Conflict, Submission
from study_route.runtime.service import TurnService
from study_route.tracing.calls import CallKey, bind_call


class Capture:
    def __init__(self, case):
        self.case = case
        self.detail = case != "summary"
        self.events = []
        self.requests = []

    def record(self, key, state, data):
        self.events.append((key, state, data))
        if self.case == "sink_raises":
            raise OSError("local storage unavailable")

    @property
    def states(self):
        return [state for _, state, _ in self.events]


@pytest.fixture
def capture(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as client:
        pid = project(client)
    open_db = partial(connect, tmp_path)
    ports = TurnGateway(
        model=ModelGateway(enabled=True, base_url=BASE, model="fixture"),
        allowed_projects=frozenset({pid}),
    )
    cap = gateway.GatewayCapability(ports)
    service = TurnService(
        open_db, ActivityProjection(), {"fixture": cap}, accepting=True, lease_seconds=30
    )

    def run(case, marker="local", barrier=None):
        sink = Capture(case)
        service.admit(pid, Submission(capability="fixture", submission_id=marker, prompt=marker))
        # Both threads may admit before one claims. Bind the marker to the actual claim.
        claim = service.claim()
        assert claim is not None
        tid = claim.turn_id
        marker = claim.context.prompt
        execution = gateway.Execution(
            open_db,
            service._write,
            cap,
            pid,
            tid,
            claim.generation,
            trace_sink=None if case == "disabled" else sink,
        )
        step = {"plan": "plan.0", "verify": "verify"}.get(case, "answer")
        sink.key = CallKey(tid, step, claim.generation, 1)
        sink.marker = marker

        def transport(request):
            sink.requests.append(json.loads(request.content))
            if barrier:
                barrier.wait(timeout=10)
            if case == "lost_receipt":
                raise httpx.ReadTimeout("lost")
            if case == "cancel_late_usage":
                service.legacy_command(pid, tid, "cancel")
            reply = {"text": marker, "citations": []}
            if case == "plan":
                reply = {
                    "action": "use_tool",
                    "tool": "search_materials",
                    "arguments": {"query": marker},
                }
            if case == "verify":
                reply = {
                    "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
                    "answers_question": True,
                }
            message = {"content": json.dumps(reply), "reasoning_content": "PRIVATE_REASONING"}
            if case == "invalid_content":
                message["content"] = "broken BODY_CANARY"
            choices = [] if case == "invalid" else [{"finish_reason": "stop", "message": message}]
            return httpx.Response(200, json={"choices": choices, "usage": {"total_tokens": 7}})

        model = ModelGateway(
            enabled=True,
            base_url=BASE,
            model="fixture",
            api_key="API_CANARY",
            transport=httpx.MockTransport(transport),
        )
        allowed = True

        def invoke(passages, **kwargs):
            nonlocal allowed
            allowed = case != "deny"
            packet = {
                "prompt": marker,
                "tools": [{"name": "search_materials", "version": "1.0.0"}],
                "tool_results": [
                    {
                        "tool": "search_materials",
                        "slot": "search.1",
                        "status": "ok",
                        "refs": [],
                        "data": {"text": "BODY_CANARY"},
                    }
                ],
                "passages": [
                    {"id": "p1", "text": marker, "page": 2, "version": "v1", "material_id": "m1"}
                ],
            }
            return model.request_json("instructions", packet, name="chat_" + step, **kwargs)

        def call():
            return execution.model(step, invoke, authorized=lambda _: allowed)

        if case == "deny":
            with pytest.raises(gateway.Failure, match="stage_scope_changed"):
                call()
        elif case in {"invalid", "invalid_content", "lost_receipt"}:
            with pytest.raises(ModelFailure) as failure:
                call()
            assert failure.value.reason == (
                "model_output_invalid" if case.startswith("invalid") else "model_result_unknown"
            )
        elif case == "cancel_late_usage":
            with pytest.raises(Conflict):
                call()
            sink.published = service.finish(
                claim, gateway.Outcome(reply={"text": marker, "citations": []})
            )
            with closing(open_db()) as db:
                view = store.snapshot(store.load(db, pid, tid))
                assert view.phase == "canceled" and view.text is None
        else:
            result = call()
            if case == "restore_completed":
                assert len(sink.requests) == 1 and result["text"] == marker
                sink.requests.clear()
                sink.events.clear()
                assert call() == result
            elif case not in ("plan", "verify"):
                assert result == {"text": marker, "citations": []}
        (sink.receipt,) = service.calls(pid, tid).calls
        return sink

    return run


def test_actual_packet_and_receipt_share_one_key(capture):
    sink = capture("ok")
    assert sink.states == ["prepared", "attempted", "response"]
    assert {key for key, _, _ in sink.events} == {sink.key}
    assert sink.key.attempt == sink.receipt.attempts == len(sink.requests) == 1
    assert sink.events[0][2] == {}
    assert sink.events[1][2]["request"] == sink.requests[0]
    data = sink.events[-1][2]
    assert data["response"] == {"text": "local", "citations": []}
    assert data["usage"] == {"total_tokens": 7}
    assert data["elapsed_ms"] >= 0
    assert all(
        secret not in repr(sink.events)
        for secret in ("API_CANARY", "PRIVATE_REASONING", "Authorization")
    )


def test_fence_blocks_before_content_or_send(capture):
    sink = capture("deny")
    assert sink.states == ["prepared", "blocked"]
    assert [data for _, _, data in sink.events] == [{}, {}]
    assert not sink.requests and sink.receipt.attempts == 0


def test_replay_skips_observation_and_transport(capture):
    sink = capture("restore_completed")
    assert sink.states == [] and not sink.requests
    assert sink.receipt.attempts == 1


def test_late_usage_does_not_grant_publication(capture):
    sink = capture("cancel_late_usage")
    assert sink.published is False
    assert sink.receipt.usage == {"total_tokens": 7}
    assert sink.receipt.state == "unknown"
    assert "response" not in sink.events[-1][2]


@pytest.mark.parametrize(
    ("case", "state"),
    [
        ("lost_receipt", "unknown"),
        ("invalid", "invalid"),
        ("invalid_content", "invalid"),
        ("sink_raises", "response"),
    ],
)
def test_observation_cannot_retry_or_mask_errors(capture, case, state):
    sink = capture(case)
    assert len(sink.requests) == sink.receipt.attempts == 1
    assert sink.states == ["prepared", "attempted", state]
    if case == "invalid":
        assert sink.events[-1][2]["usage"] == {"total_tokens": 7}


def test_summary_retains_actual_window_without_body(capture):
    sink = capture("summary", "PROMPT_CANARY")
    data = sink.events[1][2]
    assert data["tools"] == ["search_materials"]
    assert data["tool_results"] == [
        {"tool": "search_materials", "slot": "search.1", "status": "ok", "refs": []}
    ]
    assert data["passages"] == [
        {
            "id": "p1",
            "material_id": "m1",
            "version": "v1",
            "page": 2,
            "sha256": sha256(b"PROMPT_CANARY").hexdigest(),
            "length": 13,
        }
    ]
    assert "CANARY" not in repr(sink.events)
    assert "request" not in data and "response" not in sink.events[-1][2]


def test_planner_selection_is_distinct_from_tool_receipts(capture):
    sink = capture("plan")
    data = sink.events[-1][2]
    assert data["action"] == "use_tool" and data["tool"] == "search_materials"
    assert data["response"]["arguments"] == {"query": "local"}


def test_parallel_answer_keys_do_not_cross_turns(capture):
    barrier = Barrier(2)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(capture, "parallel", marker, barrier) for marker in ("first", "second")]
        results = [job.result() for job in jobs]
    assert len({sink.key.turn_id for sink in results}) == 2
    for sink in results:
        assert sink.states == ["prepared", "attempted", "response"]
        assert {key for key, _, _ in sink.events} == {sink.key}
        assert sink.events[1][2]["request"] == sink.requests[0]
        assert sink.events[-1][2]["response"]["text"] == sink.marker


def test_nested_binding_is_restored_after_exception():
    from study_route.tracing.calls import observe

    outer, inner = Capture("ok"), Capture("ok")
    key = CallKey("outer", "answer", 1, 1)
    with bind_call(key, outer):
        with pytest.raises(ValueError), bind_call(CallKey("inner", "answer", 2, 1), inner):
            observe("prepared")
            raise ValueError
        observe("blocked")
    observe("prepared")
    assert outer.events == [(key, "blocked", {})]
    assert inner.states == ["prepared"]


def test_verify_fields_come_from_public_output(capture):
    sink = capture("verify")
    reply = sink.events[-1][2]["response"]
    assert reply["answers_question"] is True
    assert reply["checks"] == [{"claim": 0, "verdict": "supported", "sources": [0]}]


def test_mismatched_attempt_is_unknown_and_body_free():
    from study_route.tracing.calls import attempted, confirm_attempt, received

    sink = Capture("ok")
    key = CallKey("turn", "answer", 1, 2)
    with bind_call(key, sink):
        confirm_attempt(CallKey("turn", "answer", 1, 1))
        attempted(b'{"prompt":"NO_BODY"}')
        received("response", {}, '{"text":"NO_BODY"}')
    assert sink.events == [(key, "unknown", {})]


def test_untraced_execution_does_not_inherit_an_outer_call(capture):
    from study_route.tracing.calls import confirm_attempt

    outer = Capture("ok")
    key = CallKey("outer", "answer", 1, 1)
    with bind_call(key, outer):
        confirm_attempt(key)
        inner = capture("disabled")
    assert len(inner.requests) == 1
    assert outer.events == inner.events == []


def test_trace_cannot_leak_nested_values():
    from native_chat import NativeScript
    from test_native_gateway import ANSWER, ask, follow, route, task
    from test_native_protocol import choice, proposal

    from study_route.tracing.calls import confirm_attempt
    from study_route.tracing.redact import project_call

    key, private_body, raw_args, reasoning = (
        "secret-key-fixture",
        "private-body",
        "raw-args",
        "thought-fixture",
    )
    call = proposal()
    call["id"] = "provider-id-only"
    call["function"]["arguments"] = json.dumps({"field": [{"input": raw_args, "key": key}]})
    script = NativeScript([choice(call, reasoning_content=reasoning), ANSWER])
    gateway = route(script, True)
    sink = Capture("detail")
    packet = task(facts={"prompt": private_body, "revision": 7, "tool_protocol": 4})
    for number in range(2):
        identity = CallKey("t", f"plan.{number}", 3, 1)
        with bind_call(identity, sink):
            reply = ask(gateway, packet, fence=partial(confirm_attempt, identity))
        if number == 0:
            packet = follow(packet, reply, {"text": private_body})
    projections = [project_call(data, detail=True) for _, _, data in sink.events]
    exported = repr([sink.events, projections])
    assert not any(x in exported for x in (key, private_body, raw_args, reasoning))
    assert "provider-id-only" not in exported
    assert projections[1]["tools"] == ["kb_files"] and projections[1]["goal_revision"] == 7
    assert projections[2]["action"] == "use_tool" and projections[2]["tool"] == "kb_files"
    assert projections[4]["pairs"] == [projections[2]["call_ref"]]
    assert projections[5]["action"] == "answer"
