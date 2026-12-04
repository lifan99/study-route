"""OpenAI 兼容的单次请求。模型只返回建议，不能请求额外工具。"""

import json
import time
from collections.abc import Callable
from contextvars import ContextVar
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx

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

    def __init__(self, message: str):
        super().__init__(message)
        self.usage: dict[str, int] = {}


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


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


def complete(
    *,
    base_url: str,
    model: str,
    api_key: str,
    messages: list[dict],
    schema: dict,
    name: str,
    max_tokens: int,
    deadline: float,
    transport: httpx.BaseTransport | None,
) -> tuple[str, dict]:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": name, "schema": schema, "strict": True},
        },
        "stream": False,
    }
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ModelUnavailable("模型回复超时，请稍后重试。")
    check_call_allowed()
    try:
        with (
            httpx.Client(
                timeout=httpx.Timeout(min(55, remaining), connect=min(5, remaining)),
                transport=transport,
                trust_env=not is_loopback(urlsplit(base_url).hostname or ""),
                follow_redirects=False,
            ) as client,
            client.stream(
                "POST", base_url.rstrip("/") + "/chat/completions", json=payload, headers=headers
            ) as response,
        ):
            if response.status_code in (401, 403):
                raise ModelUnavailable("模型服务认证失败。请核对服务端密钥和模型权限。")
            if response.status_code == 429:
                raise ModelUnavailable("模型服务已限流或额度不足，请稍后重试。")
            if not response.is_success:
                raise ModelUnavailable(
                    f"模型服务返回 HTTP {response.status_code}。请核对模型配置后重试。"
                )
            raw = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline:
                    raise ModelUnavailable("模型回复超时，请稍后重试。")
                if len(raw) + len(chunk) > 65536:
                    raise ModelUnavailable("模型返回内容超过预算，请重试。")
                raw.extend(chunk)
    except httpx.TimeoutException:
        raise ModelUnavailable("模型回复超时，请稍后重试。") from None
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise ModelUnavailable("无法连接模型服务，请核对地址和网络后重试。") from None

    counts = {}
    try:
        body = json.loads(raw)
        usage = body.get("usage") or {}
        counts = {
            name: usage[name]
            for name in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(usage.get(name)) is int and usage[name] >= 0
        }
        if counts and (report := model_usage.get()):
            report(counts)
        choice = body["choices"][0]
        content = choice["message"]["content"]
        if choice["finish_reason"] != "stop" or not isinstance(content, str):
            raise ValueError
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        exc = ModelUnavailable("模型未返回完整的判读，请重试。")
        exc.usage = counts
        raise exc from None
    return content, counts
