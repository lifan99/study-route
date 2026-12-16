"""Whitelisted facts about the decoded product request and provider receipt."""

import hashlib
import json
import re
from dataclasses import asdict
from typing import Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt
from pydantic.dataclasses import dataclass

from study_route.activities import research, solve
from study_route.activities.chat_turn import _validated
from study_route.agent.model import _parse_envelope
from study_route.agent.model_transport import TimeoutPhase
from study_route.agent.native import ModelFailure, NativeBatch, decode
from study_route.runtime.gateway import Failure
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL
from study_route.tracing.calls import CallKey, call_reference

from .cases import Case, Digest, Id, Key, Obj, Text, _dump, _object
from .policy import Grant

WORKFLOW_SCHEMAS = {
    "solve_plan": solve.Plan,
    "solve_step": solve.Step,
    "research_plan": research.Plan,
    "research_section": research.Section,
}

_STRICT = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


@dataclass(config=_STRICT)
class CallContext:
    """Snapshot from the worker for one physical call. Carry revocations forward."""

    key: Key
    role: Literal["primary", "control", "probe", "simulator", "judge"]
    phase: Id
    call_id: Text
    refs: frozenset[Id]
    grant: Grant
    effective: Case | None = None
    request_id: Text | None = None
    step_id: Text | None = None
    deadline: float | None = None
    call_key: CallKey | None = None
    task_id: Id | None = None
    goal_revision: NonNegativeInt | None = None
    max_tokens: NonNegativeInt | None = None
    monotonic_deadline: float | None = None
    # Local transport guard only. Do not copy frozen source IDs to the journal.
    editions: dict[str, str] | None = None


class Window(BaseModel):
    model_config = _STRICT
    kind: Literal["passage", "summary", "page", "file"]
    id: str
    material_id: str | None = None
    version: int | str | None = None
    page: int | None = None
    start: NonNegativeInt
    end: NonNegativeInt
    truncated: bool
    digest: Digest
    excerpt: str
    # Digests of complete rubric quotes present *in this window*, never a title match.
    matches: tuple[Digest, ...]


class _Identity(TypedDict):
    turn_id: Id
    step: Id
    generation: NonNegativeInt
    attempt: NonNegativeInt


class _NativeEvent(TypedDict):
    kind: Literal["proposal", "rejected", "text"]
    tool: NotRequired[Id]
    call_ref: NotRequired[Digest]
    ordinal: NotRequired[NonNegativeInt]
    arguments_digest: NotRequired[Digest]
    denied: NotRequired[bool]


class Observation(BaseModel):
    model_config = _STRICT
    call_id: Text
    request_id: Text | None
    step_id: Text | None
    role: Id
    alias: str
    phase: Id
    purpose: Id
    stage: Id | None
    refs: tuple[Id, ...]
    tools: tuple[Id, ...]
    evidence: tuple[Window, ...]
    listing_count: NonNegativeInt | None = None
    fingerprint: Digest
    status: Literal[
        "dispatch",
        "ok",
        "unknown",
        "invalid",
        "network",
        "timeout",
        "partial",
        "oversize",
        "http",
        "pending",
    ]
    timeout_phase: TimeoutPhase | None = Field(default=None, exclude_if=lambda v: v is None)
    elapsed_ms: NonNegativeInt | None = None
    http_status: int | None = None
    model: str | None = None
    finish_reason: Id | None = None
    action: Id | None = None
    tool: Id | None = None
    # Historical projections are readable without restoring the old planner.
    plan_issue: (
        Literal[
            "plan_shape",
            "plan_action",
            "plan_tool",
            "plan_source",
            "plan_fields",
            "plan_update",
            "plan_label",
            "plan_label_omitted",
            "invalid_envelope",
            "invalid_json",
            "non_object",
        ]
        | None
    ) = None
    attached_plan: bool | None = None
    arguments_digest: Digest | None = None
    output_digest: Digest | None = None
    answer: str | None = None
    answer_digest: Digest | None = None
    usage: dict[str, NonNegativeInt] | None = None
    fixed: bool = False
    call_key: _Identity | None = None
    task_id: Id | None = None
    goal_revision: NonNegativeInt | None = None
    native: tuple[_NativeEvent, ...] = ()


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _windows(packet: Obj, case: Case):
    def window(kind, item, truncated=False):
        text = item["text"]
        start = item.get("offset", 0)
        return Window(
            kind=kind,
            id=item.get("file_id") or item["id"],
            material_id=item.get("material_id"),
            version=item.get("version"),
            page=item.get("page"),
            start=start,
            end=start + len(text),
            truncated=truncated,
            digest=_digest(text),
            excerpt="" if packet.get("tool_protocol") == NATIVE_TOOL_PROTOCOL else text[:80],
            matches=tuple(
                sorted(
                    {
                        _digest(e.quote)
                        for s in case.rubric.stages
                        for e in s.evidence
                        if e.quote in text
                    }
                )
            ),
        )

    for item in packet.get("passages", ()):
        yield window("passage", item)
    for item in packet.get("web_evidence", ()):
        yield window("summary", item)
    for result in packet.get("tool_results", ()):
        data = result["data"]
        truncated = (
            result.get("truncated", False)
            or result.get("complete") is False
            or data.get("next_offset") is not None
        )
        if data.get("kind") in ("page", "file") and "text" in data:
            yield window(data["kind"], data, truncated)
        for hit in data.get("hits", ()):
            if "text" in hit and "id" in hit:
                yield window("summary", hit, truncated)


def dispatch(
    ctx: CallContext, case: Case, packet: Obj, content: bytes, fixed: bool, alias: str
) -> Observation:
    return Observation(
        call_id=ctx.call_id,
        call_key=asdict(ctx.call_key) if ctx.call_key else None,
        task_id=ctx.task_id,
        goal_revision=ctx.goal_revision,
        request_id=ctx.request_id,
        step_id=ctx.step_id,
        role=ctx.role,
        alias=alias,
        phase=ctx.phase,
        purpose=ctx.grant.purpose,
        stage=packet.get("stage"),
        refs=tuple(sorted(ctx.refs)),
        tools=tuple(t["name"] for t in packet.get("tools", ())),
        evidence=tuple(_windows(packet, case)),
        listing_count=sum(
            len(result["data"]["files"])
            for result in packet.get("tool_results", ())
            if result.get("tool") in ("kb_files", "list_files")
            and isinstance(result["data"].get("files"), list)
        ),
        fingerprint=hashlib.sha256(content).hexdigest(),
        status="dispatch",
        fixed=fixed,
    )


def _usage(raw: object) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    counts = {
        k: raw[k]
        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
        if type(raw.get(k)) is int and raw[k] >= 0
    }
    details = raw.get("prompt_tokens_details")
    hits = [raw["prompt_cache_hit_tokens"]] if "prompt_cache_hit_tokens" in raw else []
    if isinstance(details, dict) and "cached_tokens" in details:
        hits.append(details["cached_tokens"])
    if hits and all(type(n) is int and n >= 0 and n == hits[0] for n in hits):
        counts["cached_input"] = hits[0]
    return counts or None


def _name(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[\w.-]{1,128}", value) else None


def decoded_strings(data):
    if isinstance(data, dict):
        yield from data.keys()
        for value in data.values():
            yield from decoded_strings(value)
    elif isinstance(data, list):
        for item in data:
            yield from decoded_strings(item)
    elif isinstance(data, str):
        yield data


def check_auxiliary(reply: object, role: str, case: Case, secret: str) -> None:
    """Grading dimensions and evidence references are checked by the rubric owner."""
    if not isinstance(reply, dict) or restricted("\n".join(decoded_strings(reply)), case, secret):
        raise ValueError("invalid auxiliary output")
    if role == "simulator" and (
        reply.keys() != {"answer"}
        or not isinstance(reply["answer"], str)
        or not reply["answer"].strip()
    ):
        raise ValueError("invalid simulator output")
    if not reply or reply.keys() & {
        "reasoning",
        "reasoning_content",
        "thinking",
        "tool_calls",
        "tools",
    }:
        raise ValueError("unexpected response field")


def native_events(packet: dict, reply: dict) -> tuple[dict, ...]:
    """Only decoded names and fingerprints leave this function, never a tool start."""
    from .capabilities import NATIVE_SPECS

    choices = reply.get("choices")
    rejected = {"kind": "rejected"}
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return (rejected,)
    choice = choices[0]
    try:
        visible = tuple(NATIVE_SPECS[t["name"]] for t in packet.get("tools", ()))
        proposal = decode(
            choice,
            visible,
            frozenset(packet.get("_seen", ())),
            registered=packet.get("_registered", frozenset()),
        )
    except (KeyError, TypeError, ModelFailure):
        message = choice.get("message")
        if isinstance(message, dict) and message.get("tool_calls"):
            return ({"kind": "proposal"}, rejected)
        return (rejected,)
    if isinstance(proposal, NativeBatch):
        return tuple(
            dict(kind="proposal", ordinal=i, call_ref=call_reference(call.call_id))
            | (
                dict(denied=True)
                if i in proposal.denied
                else dict(
                    tool=call.name,
                    arguments_digest=_digest(_dump(call.arguments)),
                    output_digest=_digest(_dump([call.name, call.arguments])),
                )
            )
            for i, call in enumerate(proposal.calls)
        )
    return (dict(kind="text", output_digest=_digest(proposal.text)),)


def _native_result(packet, body):
    events = native_events(packet, body)
    if events[-1]["kind"] == "rejected":
        return dict(status="invalid", native=events)
    digests = [event.pop("output_digest", None) for event in events]
    result = dict(
        status="ok",
        native=events,
        output_digest=digests[0] if len(events) == 1 else _digest(_dump(digests)),
    )
    if events[0]["kind"] == "text":
        return result | dict(action="answer")
    if len(events) == 1 and "tool" in events[0]:
        result.update(tool=events[0]["tool"], arguments_digest=events[0].pop("arguments_digest"))
    return result | dict(action="use_tool")


def proposals(response: dict) -> tuple[dict, ...]:
    """Project ordered children without duplicating the physical provider receipt."""
    if response.get("status") != "ok" or response.get("action") != "use_tool":
        return ()
    events = response.get("native") or ({"kind": "proposal"},)
    group = len(events) > 1
    refs = set()
    items = []
    for i, event in enumerate(events):
        if not isinstance(event, dict) or event.get("kind") != "proposal":
            return ()
        ordinal = event.get("ordinal", None if group else 0)
        ref = event.get("call_ref")
        if (
            type(ordinal) is not int
            or ordinal != i
            or (ref is not None and not isinstance(ref, str))
            or ref in refs
        ):
            return ()
        if group:
            tool = event.get("tool")
            digest = event.get("arguments_digest")
            if not ref or not (event.get("denied") is True or (tool and digest)):
                return ()
        else:
            # The historical single-item comparison columns are authoritative.
            tool = response.get("tool") or event.get("tool")
            digest = response.get("arguments_digest") or event.get("arguments_digest")
        if event.get("denied") and (tool or digest):
            return ()
        refs.add(ref)
        items.append(
            dict(
                step_id=response.get("step_id"),
                ordinal=i,
                tool=tool,
                call_ref=ref,
                arguments_digest=digest,
            )
        )
    return tuple(items)


def linked_calls(f):
    """Trusted T06 records still need a unique join; never pair by array position."""

    def identity(r):
        return (r.get("request_id"), r.get("step_id"), r.get("call_id"), r.get("stage"))

    sent = {identity(s): s for s in f.sent}
    replies = {identity(r): r for r in f.responses}
    if (
        not sent
        or sent.keys() != replies.keys()
        or len(sent) != len(f.sent)
        or len(replies) != len(f.responses)
        or len({k[1] for k in sent}) != len(sent)
        or len({k[2] for k in sent}) != len(sent)
        or len({s.get("task_id") for s in f.sent}) != 1
        or any(not all(k) or k[0] != f.request_id for k in sent)
    ):
        return []
    for k, request in sent.items():
        reply = replies[k]
        if any(
            request.get(field) != reply.get(field)
            for field in ("call_key", "task_id", "goal_revision")
        ):
            return []
        key = request.get("call_key")
        if key is None and any("ordinal" in e for e in reply.get("native") or ()):
            return []
        if key is not None and (
            not isinstance(key, dict)
            or key.get("turn_id") != f.run_id
            or key.get("step") != k[1]
            or any(type(key.get(field)) is not int for field in ("generation", "attempt"))
            or _digest(_dump(key)) != k[2]
        ):
            return []
    return [(s, replies[k]) for k, s in sent.items()]


def position(row):
    """Shared child identity within a single turn, including pre-group native rows."""
    step = row.get("plan_step", row.get("step_id", row.get("step")))
    ordinal = row.get("ordinal", 0)
    ref = row.get("call_ref", row.get("rejected_ref"))
    if type(ordinal) is not int or ordinal < 0 or not isinstance(step, str):
        return None
    return step, ordinal, ref


def receipt(
    raw: bytearray, packet: Obj, case: Case, code: int, secret: str, ask_role: str | None
) -> Obj:
    """Keep independent usage even when a duplicate key invalidates the reply."""
    result = {"status": "invalid" if code == 200 else "pending" if 200 <= code < 300 else "http"}
    stage = packet.get("stage")
    native = not ask_role and case.scene.entry == "chat" and packet.get("_native")
    try:
        body, duplicate = _parse_envelope(raw, strict=True)
        if not isinstance(body.get("usage") or {}, dict):
            return result
        result["usage"] = _usage(body.get("usage"))
        model = body.get("model")
        if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9_./:-]{1,128}", model):
            result["model"] = model
        if native:
            if duplicate or code != 200:
                return result
            result.update(_native_result(packet, body))
            if result["status"] == "ok":
                choice = body["choices"][0]
                result["finish_reason"] = choice["finish_reason"]
                if result["action"] == "answer":
                    text = choice["message"]["content"]
                    try:
                        draft = json.loads(text, object_pairs_hook=_object)
                    except ValueError:
                        draft = None
                    if draft == {"kind": "insufficient"}:
                        result["action"] = "insufficient"
                        # The wire form remains bound by output_digest. The visible
                        # limitation is selected by this canonical structured value.
                        text = _dump(draft)
                    if isinstance(draft, dict) and isinstance(draft.get("text"), str):
                        text = draft["text"]
                    if restricted(text, case, secret):
                        result.pop("output_digest")
                    else:
                        result["answer_digest"] = _digest(text)
            return result
        (choice,) = body["choices"]
        result["finish_reason"] = _name(choice.get("finish_reason"))
        message = choice["message"]
        if (
            duplicate
            or code != 200
            or result["finish_reason"] != "stop"
            or any(message.get(k) for k in ("tool_calls", "server_tool_calls", "refusal"))
        ):
            return result
        reply = json.loads(message["content"], object_pairs_hook=_object)
        if not isinstance(reply, dict):
            return result
        if ask_role:
            check_auxiliary(reply, ask_role, case, secret)
        elif case.scene.entry == "chat" and stage == "verify":
            _validated(stage, reply, packet)
        elif case.scene.entry != "chat" and stage in WORKFLOW_SCHEMAS:
            WORKFLOW_SCHEMAS[stage].model_validate(reply)
        else:
            result["status"] = "unknown"
            return result
        result["status"] = "ok"
        result["action"] = _name(reply.get("action", reply.get("kind")))
        result["tool"] = _name(reply.get("tool"))
        if isinstance(reply.get("arguments"), dict) and not restricted(
            "\n".join(decoded_strings(reply["arguments"])), case, secret
        ):
            result["arguments_digest"] = _digest(_dump(reply["arguments"]))
    except (ValueError, AttributeError, TypeError, KeyError, RecursionError, Failure):
        if code == 200:
            result["status"] = "invalid"
    finally:
        # A provider can echo a credential, forbidden marker or a private path even
        # in an otherwise legitimate field. Never turn arbitrary JSON into logs.
        for name in ("model", "finish_reason", "action", "tool", "answer"):
            value = result.get(name)
            if value and restricted(value, case, secret):
                result.pop(name)
    return result


def restricted(text: str, case: Case, secret: str) -> bool:
    text.encode("utf-8")  # Reject unpaired surrogates before journal serialization.
    return bool(
        (secret and secret in text)
        or any(m in text for m in case.rubric.blocked_markers)
        or re.search(r"(?i)bearer\s|/home/|/users/|\b[a-z]:[\\/]|<think>|reasoning_content", text)
    )
