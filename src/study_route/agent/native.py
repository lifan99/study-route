"""Decode a single provider choice. Only the tool catalog can bind a proposal."""

import json
import math
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass

from study_route.tools import ToolSpec


class ModelFailure(Exception):
    """A safe reason for the runtime. model_result_unknown requires reconciliation."""

    def __init__(self, reason: str, *, issue: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.issue = issue


@dataclass(frozen=True)
class NativeCall:
    call_id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class NativeBatch:
    calls: tuple[NativeCall, ...]
    denied: frozenset[int]


Pairs = tuple[tuple[NativeCall, dict], ...]


@dataclass(frozen=True)
class NativeText:
    text: str


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate response field")
    return fields


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _check_argument_depth(raw: str) -> None:
    # Check the wire before decoding. Incomplete containers or trailing junk
    # must not turn a depth violation into a correctable JSON syntax error.
    depth = 0
    quoted = escaped = False
    for char in raw:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > 64:
                raise ModelFailure("model_output_invalid")
        elif char in "]}":
            depth = max(0, depth - 1)


def _arguments(raw: str) -> dict | None:
    """Only ordinary JSON syntax errors may be corrected. Never chain the source text."""
    _check_argument_depth(raw)
    try:
        arguments = json.loads(
            raw, object_pairs_hook=unique_fields, parse_float=_finite, parse_constant=_finite
        )
    except json.JSONDecodeError:
        return None
    except (ValueError, RecursionError):
        arguments = None
    if not isinstance(arguments, dict):
        raise ModelFailure("model_output_invalid")
    return arguments


def _batch(
    calls: list, visible: set[str], registered: frozenset[str], seen: frozenset[str]
) -> NativeBatch:
    known = visible | registered
    ids = set(seen)
    proposals = []
    denied = set()
    invalid = "model_output_invalid"
    for index, call in enumerate(calls):
        if (
            not isinstance(call, dict)
            or call.get("type") != "function"
            or call.keys() - {"type", "id", "function", "index"}
        ):
            raise ModelFailure(invalid)
        function = call.get("function")
        if not isinstance(function, dict) or function.keys() != {"name", "arguments"}:
            raise ModelFailure(invalid)
        name, raw = function["name"], function["arguments"]
        if not isinstance(name, str) or name not in known or not isinstance(raw, str):
            raise ModelFailure(invalid)
        arguments = _arguments(raw)
        cid = call.get("id")
        if cid is not None and (
            not isinstance(cid, str) or not cid.isprintable() or cid.strip() != cid
        ):
            raise ModelFailure(invalid)
        if not cid or cid in ids or arguments is None:
            # Finish validation so a later hard failure always takes priority.
            continue
        ids.add(cid)
        if name not in visible:
            denied.add(index)
            arguments = {}
        proposals.append(NativeCall(cid, name, arguments))
    if len(proposals) != len(calls):
        raise ModelFailure(invalid, issue="proposal/format")
    return NativeBatch(tuple(proposals), frozenset(denied))


def decode(
    choice: dict,
    visible: tuple[ToolSpec, ...],
    seen: frozenset[str],
    *,
    registered: frozenset[str] = frozenset(),
) -> NativeBatch | NativeText:
    invalid = "model_output_invalid"
    if not isinstance(choice, dict):
        raise ModelFailure(invalid)
    finish = choice.get("finish_reason")
    if finish == "length":
        raise ModelFailure("model_output_truncated")
    message = choice.get("message")
    if finish == "content_filter" or (isinstance(message, dict) and message.get("refusal")):
        raise ModelFailure("model_refused")
    if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
        raise ModelFailure(invalid)
    if (
        (choice.keys() | message.keys()) & {"action", "tool", "arguments", "tool_call_id"}
        or choice.keys() & {"tool_calls", "function_call", "server_tool_calls"}
        or message.get("server_tool_calls") not in (None, [])
        or message.get("function_call") is not None
    ):
        raise ModelFailure(invalid)
    calls = message.get("tool_calls")
    content = message.get("content")
    if finish == "stop" and (calls is None or calls == []):
        if not isinstance(content, str) or not content.strip():
            raise ModelFailure(invalid)
        return NativeText(content)
    if content is not None and not isinstance(content, str):
        raise ModelFailure(invalid)
    if finish != "tool_calls" or not isinstance(calls, list) or not calls:
        raise ModelFailure(invalid)
    return _batch(calls, {spec.name for spec in visible}, registered, seen)


def tool_options(visible: tuple[ToolSpec, ...], *, disable_parallel: bool) -> dict:
    """Publish only the authorized provider-facing fields for this step."""
    if not visible:
        return {}
    options = {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                },
            }
            for spec in visible
        ],
        "tool_choice": "auto",
    }
    if disable_parallel:
        options["parallel_tool_calls"] = False
    return options


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def messages(history: list[dict], pairs: Pairs) -> list[dict]:
    """One assistant proposal followed immediately by its ordered results."""
    if not pairs:
        return list(history)
    calls, results = [], []
    for call, data in pairs:
        calls.append(
            {
                "id": call.call_id,
                "type": "function",
                "function": {"name": call.name, "arguments": _json(call.arguments)},
            }
        )
        results.append({"role": "tool", "tool_call_id": call.call_id, "content": _json(data)})
    return [*history, {"role": "assistant", "content": None, "tool_calls": calls}, *results]


def permitted_history(history: list[dict], permitted_results: tuple[dict, ...]) -> list[dict]:
    """The host supplies the full current set, including safe no-slot feedback."""
    if (
        not history
        or not isinstance(permitted_results, tuple)
        or not all(isinstance(item, dict) for item in permitted_results)
    ):
        return []
    try:
        allowed = Counter(_json(item) for item in permitted_results)
        required = Counter(m["content"] for m in history if m["role"] == "tool")
    except (TypeError, ValueError, RecursionError):
        return []
    return history if required <= allowed else []


class NativeExchange:
    """Task-local continuation. Never place this object in a checkpoint or a trace."""

    def __init__(self) -> None:
        self._pending: tuple[tuple, list[dict], NativeBatch, str | None] | None = None

    def take(self, scope: tuple | None, pairs: Pairs | None) -> list[dict]:
        pending, self._pending = self._pending, None
        if not pending or not scope or not isinstance(pairs, tuple):
            return []
        previous, history, batch, thought = pending
        if previous != scope or len(pairs) != len(batch.calls):
            return []
        try:
            for call, pair in zip(batch.calls, pairs, strict=True):
                # Python equality alone conflates JSON numbers with booleans.
                if (
                    not isinstance(pair, tuple)
                    or len(pair) != 2
                    or not isinstance(pair[0], NativeCall)
                    or not isinstance(pair[1], dict)
                    or pair[1].get("tool", call.name) != call.name
                    or call != pair[0]
                    or _json(call.arguments) != _json(pair[0].arguments)
                ):
                    return []
            result = messages(history, pairs)
        except (TypeError, ValueError, RecursionError):
            return []
        if thought is not None:
            result[len(history)]["reasoning_content"] = thought
        return result

    def remember(
        self, scope: tuple, history: list[dict], batch: NativeBatch, thought: str | None
    ) -> None:
        self._pending = None
        if scope and batch.calls and not batch.denied:
            # The frozen proposals still contain mutable JSON dictionaries.
            self._pending = scope, deepcopy(history), deepcopy(batch), thought
