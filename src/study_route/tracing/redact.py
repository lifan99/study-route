"""Allow-list local call facts. No provider envelope or exception is serializable here."""

import base64
import hashlib
import json
import re
import unicodedata

from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL

_LABEL = re.compile(r"[\w.:-]{1,256}", re.ASCII)
# Compare structured field names independently of their values. Unify camel
# case and separator variants, including provider-specific prefixes.
_PRIVATE = re.compile(
    r"authorization|headers?|cookie|password|passwd|secret|token|credential|bearer|"
    r"(?:api|access|private|signing|auth|encryption)key|signature|reasoning|thought|thinking|"
    r"^key$|^auth$|^error|^exception|^stacktrace|密钥|密码|令牌|思维链"
)
_SENSITIVE = re.compile(
    r"(?i)(?:\b(?:basic|bearer)\s+\S+|(?:api[_ -]?key|access[_ -]?key|token|secret|password|"
    r"passwd|authorization|cookie|credential|signature|密钥|密码|令牌)[是为\s'\"\\:=_-]+\S+|"
    r"\b(?:sk-|gh[pousr]_|github_pat_|AKIA|xox[baprs]-)\S+|-----BEGIN .*PRIVATE KEY|"
    r"://[^/\s]+:[^/\s]+@|eyJ[\w-]+\.[\w-]+\.[\w-]+|<think\b|data:[^,]*;base64,)"
)
_ANSWER = (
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
)
_PACKET = (
    "stage",
    "prompt",
    "history",
    "tools",
    "tool_results",
    "passages",
    "previous_quotes",
    "memories",
    "goal",
    "question",
    "style",
    "attachments",
    "external_conversation",
    "clarification",
    "source_required",
    "selected_passage",
    "selected_materials",
    "searches",
    "may_clarify",
    "tool_protocol",
    "public_web",
    "resolved_question",
    "material_required",
    "claims",
    "citations",
    "web_evidence",
)


def _only(data, names):
    return {name: data[name] for name in names if name in data}


def sensitive(value: str) -> bool:
    """Match on a normalized copy and leave ordinary display text untouched."""
    return bool(_SENSITIVE.search(unicodedata.normalize("NFKC", value)))


def _private_field(key: str) -> bool:
    name = unicodedata.normalize("NFKC", key).casefold()
    return bool(_PRIVATE.search(re.sub(r"[\W_]", "", name))) or sensitive(key)


def _label(value):
    if not isinstance(value, str) or not _LABEL.fullmatch(value) or sensitive(value):
        raise ValueError("invalid trace label")
    return value


def _numbers(data, names):
    return {k: n for k, n in _only(data, names).items() if type(n) is int and n >= 0}


def _summary(data):
    out = _numbers(data, ("elapsed_ms", "goal_revision", "call_count"))
    if data.get("timeout_phase") in ("connect", "tls", "read", "write", "pool", "unknown"):
        out["timeout_phase"] = data["timeout_phase"]
    if isinstance(data.get("call_refs"), list):
        out["call_refs"] = [
            ref
            for ref in data["call_refs"]
            if isinstance(ref, str) and re.fullmatch("[0-9a-f]{64}", ref)
        ]
    if "call_ref" in data and re.fullmatch("[0-9a-f]{64}", data["call_ref"]):
        out["call_ref"] = data["call_ref"]
    if "pairs" in data:
        out["pairs"] = [ref for ref in data["pairs"] if re.fullmatch("[0-9a-f]{64}", ref)]
    if "usage" in data:
        out["usage"] = _numbers(
            data["usage"], ("prompt_tokens", "completion_tokens", "total_tokens")
        )
    for k, v in _only(data, ("action", "tool")).items():
        out[k] = _label(v)
    if "tools" in data:
        out["tools"] = [_label(name) for name in data["tools"]]
    for collection, fields in (
        ("tool_results", ("tool", "slot", "status")),
        ("passages", ("id", "material_id", "version", "sha256")),
    ):
        if collection not in data:
            continue
        out[collection] = []
        for item in data[collection]:
            record = {k: _label(v) for k, v in _only(item, fields).items()}
            if collection == "tool_results":
                record["refs"] = [_label(ref) for ref in item.get("refs", ())]
            else:
                record.update(_numbers(item, ("page", "length", "offset")))
            if isinstance(item.get("truncated"), bool):
                record["truncated"] = item["truncated"]
            out[collection].append(record)
    return out


def _binary(raw, mime):
    return {"type": mime, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def clean_detail(value):
    """Filter new snapshots and previously saved detail using the same rules."""
    if isinstance(value, dict):
        return {k: clean_detail(v) for k, v in value.items() if not _private_field(k)}
    if isinstance(value, list):
        return [clean_detail(v) for v in value]
    if isinstance(value, bytes):
        return _binary(value, "application/octet-stream")
    if isinstance(value, str):
        if value.startswith("data:"):
            header, sep, body = value.partition(",")
            if sep and re.fullmatch(r"data:[a-z0-9.+-]+/[a-z0-9.+-]+;base64", header):
                return _binary(base64.b64decode(body, validate=True), header[5:-7])
            return "[redacted]"
        if sensitive(value):
            return "[redacted]"
    return value


def packet_for(data):
    system, user = data["request"]["messages"]
    if (
        system["role"] != "system"
        or user["role"] != "user"
        or not isinstance(system["content"], str)
    ):
        raise ValueError("unexpected chat request")
    content = user["content"]
    packet = json.loads(content if isinstance(content, str) else content[0]["text"])
    if not isinstance(packet, dict):
        raise ValueError("unexpected chat packet")
    return packet


def _request(data):
    request = data["request"]
    system, user = request["messages"]
    content = user["content"]
    packet = _only(packet_for(data), _PACKET)
    if isinstance(content, list):
        if content[0]["type"] != "text":
            raise ValueError("unexpected media")
        images = []
        for part in content[1:]:
            image = clean_detail(part["image_url"]["url"])
            if not isinstance(image, dict):
                raise ValueError("unrecognized media")
            images.append(image)
        packet["media"] = images
    return _only(request, ("model", "temperature", "max_tokens", "stream")) | {
        "messages": [
            {"role": "system", "content": system["content"]},
            {"role": "user", "content": packet},
        ]
    }


def project_call(data: dict, *, detail: bool) -> dict:
    """Drop all fields on malformed input. Callers must independently prove access."""
    try:
        if "call_count" in data or "call_refs" in data:
            return _summary(_only(data, ("elapsed_ms", "usage", "call_count", "call_refs")))
        out = _summary(data)
        if (
            "pairs" in data
            or "call_ref" in data
            or "tools" in data.get("request", {})
            or "tool_calls" in data.get("response", {})
            or detail
            and "request" in data
            and packet_for(data).get("tool_protocol") == NATIVE_TOOL_PROTOCOL
        ):
            return out
        if detail and "request" in data:
            out["request"] = clean_detail(_request(data))
        if detail and "response" in data:
            out["response"] = clean_detail(_only(data["response"], _ANSWER))
        json.dumps(out, allow_nan=False)
        return out
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return {}
