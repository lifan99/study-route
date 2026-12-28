"""OpenAI 兼容的单次请求。模型只返回建议，不能请求额外工具。"""

import json
import time
from collections.abc import Callable
from contextlib import ExitStack, closing
from contextvars import ContextVar
from typing import get_args
from urllib.parse import urlsplit

import httpx

from study_route.runtime.contracts import ProvisionalUsage, ReasoningEffort
from study_route.tools import ToolSpec
from study_route.tracing.calls import attempted, observe, received

from .model_transport import TimeoutPhase, for_request, is_loopback, timeout_phase
from .native import ModelFailure, NativeBatch, NativeText, decode

# A synchronous model request can report tokens before validation or a competing cancellation.
model_usage: ContextVar[Callable[[dict[str, int]], None] | None] = ContextVar(
    "model_usage", default=None
)

before_model_call: ContextVar[Callable[[], None] | None] = ContextVar(
    "before_model_call", default=None
)


def check_call_allowed() -> None:
    """Check the current claim before starting another model, provider or local renderer call."""
    if check := before_model_call.get():
        check()


class ModelUnavailable(Exception):
    """可展示给学习者的错误，避免在日志或 UI 中暴露响应正文。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "model_unavailable",
        issue: str | None = None,
        usage: dict[str, int] | None = None,
        timeout_phase: TimeoutPhase | None = None,
    ):
        super().__init__(message)
        self.timeout_phase = timeout_phase
        self.reason = reason
        self.issue = issue
        self.usage = usage or {}


def check_endpoint(base_url: str) -> None:
    try:
        address = urlsplit(base_url)
        host = address.hostname or ""
        valid = host and (
            address.scheme == "https" or (address.scheme == "http" and is_loopback(host))
        )
        valid = valid and not (
            address.username or address.password or address.query or address.fragment
        )
        _ = address.port
    except ValueError:
        valid = False
    if not valid:
        raise ModelUnavailable("模型地址无效。请配置 HTTPS 服务或本机 HTTP 回环地址。")


def endpoint_identity(base_url: str) -> tuple[str, str, int, str] | None:
    try:
        check_endpoint(base_url)
    except ModelUnavailable:
        return None
    address = urlsplit(base_url)
    host = address.hostname or ""
    port = address.port if address.port is not None else (443 if address.scheme == "https" else 80)
    path = address.path.rstrip("/")
    official = address.scheme == "https" and host == "api.deepseek.com" and port == 443
    if path not in {"", "/v1"} or not (is_loopback(host) or official):
        return None
    return address.scheme, host, port, path


_DEEPSEEK_REASONING_MODELS = frozenset({"deepseek-flash", "deepseek-v4-pro"})
_DEEPSEEK_REASONING_EFFORTS: tuple[ReasoningEffort, ...] = get_args(ReasoningEffort)


def provider_reasoning_efforts(base_url: str, model: str) -> tuple[ReasoningEffort, ...]:
    """Only send provider-specific thinking controls to an exact supported route."""
    endpoint = endpoint_identity(base_url)
    if (
        endpoint is not None
        and endpoint[1] == "api.deepseek.com"
        and model in _DEEPSEEK_REASONING_MODELS
    ):
        return _DEEPSEEK_REASONING_EFFORTS
    return ()


def _read_once(
    client: httpx.Client, request: httpx.Request, deadline: float
) -> tuple[int, bytearray | None]:
    """A lost response cannot establish whether the provider accepted or charged the request."""
    try:
        with closing(client.send(request, stream=True)) as response:
            if response.status_code in (401, 403):
                raise ModelUnavailable(
                    "模型服务认证失败。请核对服务端密钥和模型权限。",
                    reason="model_request_rejected",
                )
            if response.status_code == 429:
                raise ModelUnavailable(
                    "模型服务已限流或额度不足，请稍后重试。", reason="model_request_rejected"
                )
            if not response.is_success:
                uncertain = response.status_code == 408 or response.is_server_error
                raise ModelUnavailable(
                    f"模型服务返回 HTTP {response.status_code}。请核对模型配置后重试。",
                    reason="model_result_unknown" if uncertain else "model_request_rejected",
                )
            raw = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline:
                    raise ModelUnavailable(
                        "模型回复超时，请稍后重试。",
                        reason="model_result_unknown",
                        timeout_phase="read",
                    )
                if len(raw) + len(chunk) > 65536:
                    return response.status_code, None
                raw.extend(chunk)
            return response.status_code, raw
    except httpx.TimeoutException as exc:
        raise ModelUnavailable(
            "模型请求超时，请稍后重试。",
            reason="model_result_unknown",
            timeout_phase=timeout_phase(exc),
        ) from None
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise ModelUnavailable(
            "无法连接模型服务，请核对地址和网络后重试。", reason="model_result_unknown"
        ) from None


def _parse_envelope(raw: bytearray, *, strict: bool) -> tuple[dict, bool]:
    """Keep unambiguous billing fields even when duplicate keys invalidate a provider answer."""
    duplicate = False

    def fields(pairs: list[tuple[str, object]]) -> dict:
        nonlocal duplicate
        result = {}
        for name, value in pairs:
            if name in result:
                duplicate = True
                # No value wins a duplicate. A repeated usage object yields no
                # counters; a repeated counter leaves other unique counts readable.
                result[name] = None
            else:
                result[name] = value
        return result

    body = json.loads(raw, object_pairs_hook=fields if strict else None)
    if not isinstance(body, dict):
        raise ValueError
    return body, duplicate


def complete(
    *,
    base_url: str,
    model: str,
    api_key: str,
    messages: list[dict],
    schema: dict | None,
    name: str,
    max_tokens: int,
    deadline: float,
    transport: httpx.BaseTransport | None,
    require_final_200: bool = False,
    trust_env: bool | None = None,
    reasoning_effort: ReasoningEffort | None = None,
) -> tuple[str, dict[str, int]]:
    """Send once. A schema keeps the legacy wire format; JSON-object mode validates locally."""
    response_format = (
        {"type": "json_object"}
        if schema is None
        else {
            "type": "json_schema",
            "json_schema": {"name": name, "schema": schema, "strict": True},
        }
    )
    return send_once(
        base_url=base_url,
        model=model,
        api_key=api_key,
        messages=messages,
        options={"response_format": response_format},
        max_tokens=max_tokens,
        deadline=deadline,
        transport=transport,
        trust_env=trust_env,
        reasoning_effort=reasoning_effort,
        read_reply=lambda status, raw: _decode_reply(
            status, raw, strict=require_final_200 or schema is None
        ),
    )


def send_once[T](
    *,
    base_url: str,
    model: str,
    api_key: str,
    messages: list[dict],
    options: dict,
    max_tokens: int,
    deadline: float,
    transport: httpx.BaseTransport | None,
    trust_env: bool | None,
    reasoning_effort: ReasoningEffort | None,
    read_reply: Callable[[int, bytearray | None], tuple[T, dict[str, int]]],
) -> tuple[T, dict[str, int]]:
    """One fenced send for either a structured response or a native choice."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload = {
        **options,
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if reasoning_effort in provider_reasoning_efforts(base_url, model):
        payload.pop("temperature")
        payload["thinking"] = {"type": "disabled" if reasoning_effort == "off" else "enabled"}
        if reasoning_effort != "off":
            payload["reasoning_effort"] = reasoning_effort
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ModelUnavailable("模型回复超时，请稍后重试。", reason="model_configuration")
    with ExitStack() as resources:
        try:
            local = is_loopback(urlsplit(base_url).hostname or "")
            # Remote TLS negotiation shares the connect timeout. Allow for slow
            # handshakes without issuing a second request or extending the deadline.
            connect = min(5 if local else 10, remaining)
            client = resources.enter_context(
                httpx.Client(
                    timeout=httpx.Timeout(min(55, remaining), connect=connect),
                    transport=for_request(
                        transport, base_url=base_url, model=model, local=local, trust_env=trust_env
                    ),
                    trust_env=not local if trust_env is None else trust_env,
                    follow_redirects=False,
                )
            )
            request = client.build_request(
                "POST", base_url.rstrip("/") + "/chat/completions", json=payload, headers=headers
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
            raise ModelUnavailable(
                "无法连接模型服务，请核对地址和网络后重试。", reason="model_configuration"
            ) from None
        # A rejecting fence belongs to its transaction owner. Keep it outside
        # the network-error handler, immediately before the only send.
        observe("prepared")
        try:
            check_call_allowed()
        except Exception:
            observe("blocked")
            raise
        attempted(request.content)
        try:
            status, raw = _read_once(client, request, deadline)
            result = read_reply(status, raw)
        except ModelUnavailable as exc:
            state = {
                "model_result_unknown": "unknown",
                "model_request_rejected": "rejected",
            }.get(exc.reason, "invalid")
            received(state, exc.usage, timeout_phase=exc.timeout_phase)
            raise
        except Exception:
            received("unknown", {})
            raise
        received("response", result[1], result[0])
        return result


def _final_usage(body, usage, counts):
    """Accept a completed provider turn, independent of the quality of its answer."""
    choices = body.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return False
    choice = choices[0]
    if not isinstance(choice.get("message"), dict) or choice.get("finish_reason") not in (
        "stop",
        "length",
        "tool_calls",
        "content_filter",
    ):
        return False
    # Do not turn a contradictory or corrupt total into an omitted optional field.
    return usage.get("sent", True) is True and all(
        k not in usage or k in counts
        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
    )


def _read_choice(
    status: int, raw: bytearray | None, *, strict: bool
) -> tuple[dict, dict[str, int]]:
    # The synchronous JSON-object API specifies HTTP 200 for a completed response.
    # A 202 receipt can report cost before the result exists; only reconciliation
    # can resolve that dispatch. Legacy schema clients retain their 2xx handling.
    pending = strict and status != 200
    invalid_reason = "model_result_unknown" if pending else "model_output_invalid"
    if raw is None:
        raise ModelUnavailable("模型返回内容超过预算，请重试。", reason=invalid_reason)
    invalid = "模型未返回完整的判读，请重试。"
    try:
        body, duplicate = _parse_envelope(raw, strict=strict)
        usage = body.get("usage") or {}
        counts = {
            name: usage[name]
            for name in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(usage.get(name)) is int and usage[name] >= 0
        }
    except (ValueError, TypeError, AttributeError, RecursionError):
        # JSON and Unicode decoding errors retain the entire response in their context.
        counts = None
    if counts is None:
        raise ModelUnavailable(invalid, reason=invalid_reason)
    if strict and (body.get("status", "completed") != "completed" or body.get("error")):
        # A 200 response can itself acknowledge unfinished work. Never publish
        # its choices or make the unused part of its reservation available.
        pending = True
    if counts and (report := model_usage.get()):
        provisional = strict and (pending or duplicate or not _final_usage(body, usage, counts))
        report(ProvisionalUsage(counts) if provisional else counts)
    if pending:
        raise ModelUnavailable(
            "模型调用尚无最终回执，请核对。", reason="model_result_unknown", usage=counts
        )
    if duplicate:
        raise ModelUnavailable(invalid, reason="model_output_invalid", usage=counts)
    try:
        choices = body["choices"]
        if strict and len(choices) != 1:
            raise ValueError
        choice = choices[0]
        if not isinstance(choice, dict):
            raise ValueError
    except (ValueError, KeyError, IndexError, TypeError):
        raise ModelUnavailable(invalid, reason="model_output_invalid", usage=counts) from None
    return choice, counts


def _decode_native_reply(
    status: int,
    raw: bytearray | None,
    visible: tuple[ToolSpec, ...],
    seen: frozenset[str],
    on_reasoning: Callable[[str], None] | None = None,
    *,
    registered: frozenset[str] = frozenset(),
) -> tuple[NativeBatch | NativeText, dict[str, int]]:
    choice, counts = _read_choice(status, raw, strict=True)
    try:
        reply = decode(choice, visible, seen, registered=registered)
        if isinstance(reply, NativeBatch) and not reply.denied and on_reasoning is not None:
            thought = choice["message"].get("reasoning_content")
            if isinstance(thought, str):
                on_reasoning(thought)
        return reply, counts
    except ModelFailure as exc:
        raise ModelUnavailable(
            "模型未返回完整的判读，请重试。", reason=exc.reason, issue=exc.issue, usage=counts
        ) from None


def _decode_reply(
    status: int, raw: bytearray | None, *, strict: bool
) -> tuple[str, dict[str, int]]:
    choice, counts = _read_choice(status, raw, strict=strict)
    invalid = "模型未返回完整的判读，请重试。"
    try:
        if choice["finish_reason"] == "length":
            raise ModelUnavailable(invalid, reason="model_output_truncated", usage=counts)
        message = choice["message"]
        if choice["finish_reason"] == "content_filter" or message.get("refusal"):
            raise ModelUnavailable(invalid, reason="model_refused", usage=counts)
        if strict and (message.get("tool_calls") or message.get("server_tool_calls")):
            raise ValueError
        content = message["content"]
        if choice["finish_reason"] != "stop" or not isinstance(content, str):
            raise ValueError
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise ModelUnavailable(invalid, reason="model_output_invalid", usage=counts) from None
    return content, counts
