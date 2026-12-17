"""One-shot model dispatch with connection ownership limited to a single execution."""

import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from ipaddress import ip_address
from typing import Literal

import httpx

TimeoutPhase = Literal["connect", "tls", "read", "write", "pool", "unknown"]


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def local_proxy(value: str) -> str:
    """Accept only a local, credential-free HTTP tunnel with an explicit port."""
    match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\]):([1-9][0-9]{0,4})/?", value)
    if not match or int(match[2]) > 65535:
        raise ValueError("invalid local model proxy")
    host = "127.0.0.1" if match[1] == "localhost" else match[1]
    return f"http://{host}:{match[2]}"


class HandshakeTimeout(httpx.ConnectTimeout):
    """HTTPX uses ConnectTimeout for both TCP and the TLS handshake."""


def timeout_phase(exc: httpx.TimeoutException) -> TimeoutPhase:
    if isinstance(exc, HandshakeTimeout):
        return "tls"
    if isinstance(exc, httpx.ConnectTimeout):
        return "connect"
    if isinstance(exc, httpx.ReadTimeout):
        return "read"
    if isinstance(exc, httpx.WriteTimeout):
        return "write"
    if isinstance(exc, httpx.PoolTimeout):
        return "pool"
    return "unknown"


class ModelTransport(httpx.HTTPTransport):
    def __init__(self, proxy: str | None = None):
        self.proxy_url = local_proxy(proxy) if proxy is not None else None
        super().__init__(
            trust_env=False,
            retries=0,
            proxy=self.proxy_url,
            limits=httpx.Limits(max_keepalive_connections=2, keepalive_expiry=30),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self.proxy_url and (request.url.scheme != "https" or is_loopback(request.url.host)):
            raise httpx.UnsupportedProtocol("local proxy requires remote TLS")
        # Attach the hook only after any outer evaluation guard has approved the
        # exact recipient. Never record trace data, addresses or headers.
        handshaking = False

        def trace(event, _info):
            nonlocal handshaking
            if event.endswith(".start_tls.started"):
                handshaking = True
            elif event.endswith(".start_tls.complete"):
                handshaking = False

        request.extensions["trace"] = trace
        try:
            return super().handle_request(request)
        except httpx.ConnectTimeout:
            if handshaking:
                raise HandshakeTimeout("model TLS timeout", request=request) from None
            raise
        finally:
            request.extensions.pop("trace", None)


class _Borrowed(httpx.BaseTransport):
    """HTTPX closes each short-lived client. Only its owner closes this pool."""

    def __init__(self, transport: httpx.BaseTransport):
        self.inner = transport

    def handle_request(self, request):
        return self.inner.handle_request(request)


class _Connections:
    def __init__(self):
        self.stack = ExitStack()
        self.pools: dict[tuple, _Borrowed] = {}


_scope: ContextVar[_Connections | None] = ContextVar("model_connections", default=None)


@contextmanager
def model_connections() -> Iterator[None]:
    """Fresh per execution. Never share a session, authorization or cookies."""
    owner = _Connections()
    token = _scope.set(owner)
    try:
        with owner.stack:
            yield
    finally:
        _scope.reset(token)


def for_request(
    transport: httpx.BaseTransport | None,
    *,
    base_url: str,
    model: str,
    local: bool,
    trust_env: bool | None,
) -> httpx.BaseTransport | None:
    # An injected transport already owns its policy, including fixed and live
    # evaluation. Preserve the existing environment policy of legacy callers.
    proxy = None
    if transport is None:
        if not local and (value := os.getenv("STUDYROUTE_MODEL_PROXY")):
            proxy = local_proxy(value)
        elif trust_env is not False and not local:
            return None
    scope = _scope.get()
    if scope is None:
        return transport if transport is not None else ModelTransport(proxy)
    key = base_url, model, proxy, id(transport)
    if key not in scope.pools:
        inner = transport if transport is not None else ModelTransport(proxy)
        scope.pools[key] = _Borrowed(scope.stack.enter_context(inner))
    return scope.pools[key]
