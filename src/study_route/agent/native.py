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
    return NativeCall(call_id, name, arguments)
