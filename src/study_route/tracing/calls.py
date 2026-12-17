"""Associate one final chat request with its existing durable dispatch receipt."""

import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from time import perf_counter_ns
from typing import Protocol

from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL

from .redact import project_call


@dataclass(frozen=True)
class CallKey:
    turn_id: str
    step: str
    generation: int
    attempt: int


class TraceSink(Protocol):
    """A scoped sink may opt into sensitive fields with detail=True before binding."""

    def record(self, key: CallKey, state: str, data: dict) -> None: ...


@dataclass
class _Call:
    key: CallKey
    sink: TraceSink
    detail: bool = False
    claimed: bool = False
    native: bool = False
    started: int = 0
    response: dict | None = None


_current: ContextVar[_Call | None] = ContextVar("trace_call", default=None)


@contextmanager
def bind_call(key: CallKey, sink: TraceSink | None) -> Iterator[None]:
    """Never release a response body until validation and the ownership check succeed."""
    if sink is None and _current.get() is None:
        yield
        return
    call = _Call(key, sink) if sink is not None else None
    if call:
        with suppress(Exception):
            call.detail = getattr(sink, "detail", False) is True
    token = _current.set(call)
    try:
        yield
    except BaseException as exc:
        if call and call.response is not None:
            # A cancellation, revocation or rejected stage can retain costs only.
            state = (
                "invalid" if getattr(exc, "reason", None) == "model_output_invalid" else "response"
            )
            observe(state, {k: call.response[k] for k in ("usage", "elapsed_ms")})
        raise
    else:
        if call and call.response is not None:
            observe("response", call.response)
    finally:
        _current.reset(token)


def observe(state: str, data: dict | None = None) -> None:
    if call := _current.get():
        with suppress(Exception):
            call.sink.record(call.key, state, data or {})


def confirm_attempt(key: CallKey) -> None:
    """An unmatched receipt cannot authorize attaching a payload to this key."""
    if call := _current.get():
        call.claimed = key == call.key


def _select(item: dict, fields: tuple[str, ...]) -> dict:
    return {name: item[name] for name in fields if name in item}


def _window(passage: dict) -> dict:
    text = passage["text"]
    return _select(passage, ("id", "material_id", "version", "page", "truncated")) | {
        "sha256": sha256(text.encode()).hexdigest(),
        "length": len(text),
    }


def call_reference(call_id: str) -> str:
    """Opaque provider IDs never leave the model boundary in clear text."""
    return sha256(call_id.encode()).hexdigest()


def _request(body: bytes, call: _Call) -> dict:
    # Decode the serialized body, not a mutable caller packet or an HTTP request.
    payload = json.loads(body)
    system, user, *history = payload["messages"]
    if system["role"] != "system" or user["role"] != "user":
        return {}
    content = user["content"]
    packet = json.loads(content if isinstance(content, str) else content[0]["text"])
    call.native = (
        "response_format" not in payload or packet.get("tool_protocol") == NATIVE_TOOL_PROTOCOL
    )
    data = {
        "tools": [t["function"]["name"] for t in payload.get("tools", [])]
        if call.native
        else [tool["name"] for tool in packet.get("tools", [])],
        "tool_results": [
            _select(item, ("tool", "slot", "status", "refs", "truncated"))
            for item in packet.get("tool_results", [])
        ],
        "passages": [_window(p) for p in packet.get("passages", [])],
    }
    if call.native:
        data["pairs"] = [call_reference(m["tool_call_id"]) for m in history if m["role"] == "tool"]
        data["goal_revision"] = packet.get("revision")
        # Even a detailed sink may only see the categorical projection.
        return project_call(data, detail=False)
    if call.detail:
        request = _select(
            payload,
            (
                "model",
                "temperature",
                "max_tokens",
                "response_format",
                "stream",
                "thinking",
                "reasoning_effort",
            ),
        )
        request["messages"] = [_select(m, ("role", "content")) for m in (system, user)]
        data["request"] = request
    return data


def attempted(body: bytes) -> None:
    call = _current.get()
    if not call:
        return
    if not call.claimed:
        observe("unknown")
        return
    data = {}
    with suppress(Exception):
        data = _request(body, call)
    observe("attempted", data)
    call.started = perf_counter_ns()


def omit_plan_update() -> None:
    """Remove rejected display data before even an opt-in detailed trace is released."""
    call = _current.get()
    if call and call.response:
        call.response.get("response", {}).pop("update_plan", None)


def received(
    state: str, usage: dict[str, int], content: object = None, *, timeout_phase: str | None = None
) -> None:
    """Only decoded outputs are eligible. Never accept a provider envelope."""
    call = _current.get()
    if not call or not call.started:
        return
    data = {"elapsed_ms": (perf_counter_ns() - call.started) // 1_000_000, "usage": dict(usage)}
    if state != "response":
        if timeout_phase:
            data["timeout_phase"] = timeout_phase
        observe(state, data)
        return
    call.response = data
    if call.native:
        from study_route.agent.native import NativeBatch, NativeText

        if isinstance(content, NativeBatch):
            if len(content.calls) == 1 and not content.denied:
                (item,) = content.calls
                data.update(
                    action="use_tool", tool=item.name, call_ref=call_reference(item.call_id)
                )
            else:
                data.update(
                    call_count=len(content.calls),
                    call_refs=[call_reference(item.call_id) for item in content.calls],
                )
        elif isinstance(content, NativeText):
            data["action"] = "answer"
        return
    with suppress(Exception):
        reply = json.loads(content)
        if isinstance(reply, dict):
            data.update(_select(reply, ("action", "tool")))
            if call.detail:
                data["response"] = _select(
                    reply,
                    (
                        "action",
                        "tool",
                        "arguments",
                        "source_required",
                        "question",
                        "text",
                        "citations",
                        "update_plan",
                        "resolved_question",
                        "learning",
                        "status",
                        "kind",
                        "partial",
                        "checks",
                        "answers_question",
                        "query",
                        "description",
                    ),
                )
