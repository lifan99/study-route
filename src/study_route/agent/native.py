"""Decode a single provider choice. Only the tool catalog can bind a proposal."""

import json
import math
from dataclasses import dataclass

from study_route.tools import ToolSpec


class ModelFailure(Exception):
    """A safe reason for the runtime. model_result_unknown requires reconciliation."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class NativeCall:
    call_id: str
    name: str
    arguments: dict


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


def _check_argument_depth(arguments: dict) -> None:
    # JSON decoding can accept deeper structures than a subsequent dataclass
    # copy or checkpoint comparison. Bound containers before any recursive use.
    pending = [(arguments, 1)]
    while pending:
        node, depth = pending.pop()
        if depth > 64:
            raise ModelFailure("model_output_invalid")
        children = node.values() if isinstance(node, dict) else node
        pending.extend((v, depth + 1) for v in children if isinstance(v, (list, dict)))


def decode(
    choice: dict, visible: tuple[ToolSpec, ...], seen: frozenset[str]
) -> NativeCall | NativeText:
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
    if message.get("server_tool_calls") or message.get("function_call") is not None:
        raise ModelFailure(invalid)
    calls = message.get("tool_calls")
    content = message.get("content")
    if finish == "stop" and (calls is None or calls == []):
        if not isinstance(content, str) or not content.strip():
            raise ModelFailure(invalid)
        return NativeText(content)
    if content is not None and not isinstance(content, str):
        raise ModelFailure(invalid)
    if finish != "tool_calls" or not isinstance(calls, list) or len(calls) != 1:
        raise ModelFailure(invalid)
    call = calls[0]
    if not isinstance(call, dict) or call.get("type") != "function":
        raise ModelFailure(invalid)
    call_id = call.get("id")
    if (
        not isinstance(call_id, str)
        or not call_id
        or not call_id.isprintable()
        or call_id.strip() != call_id
        or call_id in seen
    ):
        raise ModelFailure(invalid)
    function = call.get("function")
    if not isinstance(function, dict):
        raise ModelFailure(invalid)
    name = function.get("name")
    raw = function.get("arguments")
    if not isinstance(raw, str) or not any(spec.name == name for spec in visible):
        raise ModelFailure(invalid)
    try:
        arguments = json.loads(
            raw, object_pairs_hook=unique_fields, parse_float=_finite, parse_constant=_finite
        )
    except (ValueError, RecursionError):
        # Raise outside the handler so JSONDecodeError.doc cannot leak into error chains.
        arguments = None
    if not isinstance(arguments, dict):
        raise ModelFailure(invalid)
    _check_argument_depth(arguments)
    return NativeCall(call_id, name, arguments)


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


def messages(history: list[dict], pairs: list[tuple[NativeCall, dict]]) -> list[dict]:
    """Build complete pairs from host-authorized projections, never from prose."""
    result = list(history)
    for call, data in pairs:
        function = {
            "name": call.name,
            "arguments": json.dumps(call.arguments, ensure_ascii=False, allow_nan=False),
        }
        result.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": call.call_id, "type": "function", "function": function}],
            }
        )
        result.append(
            {
                "role": "tool",
                "tool_call_id": call.call_id,
                "content": json.dumps(data, ensure_ascii=False, allow_nan=False),
            }
        )
    return result


class NativeExchange:
    """Ephemeral, one task only. Never place this object in a checkpoint or a trace.

    Take the previous exchange before each request. Only a successful new
    single proposal may install a continuation, so a cancelled or malformed
    send cannot leave half a pair to be replayed on the next attempt.
    """

    def __init__(self) -> None:
        self._pending: tuple[tuple, list[dict], NativeCall, str | None] | None = None

    def take(self, scope: tuple | None, pair: tuple[NativeCall, dict] | None) -> list[dict]:
        pending, self._pending = self._pending, None
        if not pending or not scope or not isinstance(pair, tuple) or len(pair) != 2:
            return []
        previous, history, call, thought = pending
        if previous != scope or call != pair[0] or not isinstance(pair[1], dict):
            return []
        # Python equality conflates booleans and numbers. Pair only the same JSON values.
        if json.dumps(call.arguments, sort_keys=True) != json.dumps(
            pair[0].arguments, sort_keys=True
        ):
            return []
        result = messages(history, [(call, pair[1])])
        if thought is not None:
            result[-2]["reasoning_content"] = thought
        return result

    def remember(
        self, scope: tuple, history: list[dict], call: NativeCall, thought: str | None
    ) -> None:
        self._pending = scope, history, call, thought
