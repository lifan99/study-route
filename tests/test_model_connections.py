"""Exercise the model HTTP boundary with synthetic responses only."""

import json
import socket

import httpx
import pytest

from study_route.agent import model_transport as net
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.turn_gateway import ModelFailure
from study_route.tracing.redact import project_call

BASE = "https://api.deepseek.com/v1"
PROXY = "http://127.0.0.1:18123"


def decide(url=BASE, **kwargs):
    gateway = ChatModelGateway(
        enabled=True, base_url=url, model="deepseek-flash", api_key="fixture", **kwargs
    )
    return gateway.decide(
        {"facts": {"prompt": "Hello"}, "requires_tools": False},
        max_tokens=60,
        before_send=lambda: None,
        on_usage=lambda usage: None,
    )


@pytest.mark.parametrize(
    "address",
    [
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "https://example.invalid",
        "http://127.0.0.1:10?x",
        "http://user:pass@127.0.0.1:10",
        "http://127.0.0.1:10/path",
        "socks5://localhost:22",
        "http://127.0.0.1:33\n",
    ],
)
def test_invalid_proxy_never_falls_back(monkeypatch, address):
    monkeypatch.setenv("STUDYROUTE_MODEL_PROXY", address)

    def forbidden(*args):
        pytest.fail("invalid proxy must not send")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    with pytest.raises(ModelFailure, match="model_configuration"):
        decide()


def test_pool_is_scoped_and_does_not_share_client_cookies(monkeypatch):
    sent = []
    closed = []

    def reply(self, request):
        assert "cookie" not in request.headers
        assert "proxy-authorization" not in request.headers
        sent.append(self)
        return httpx.Response(
            200,
            headers={"set-cookie": "seen=yes"},
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}
                ]
            },
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    finish = httpx.HTTPTransport.__exit__

    def finish_pool(self, *args):
        finish(self, *args)
        closed.append(self)

    monkeypatch.setattr(httpx.HTTPTransport, "__exit__", finish_pool)
    monkeypatch.setenv("HTTPS_PROXY", "http://example.invalid:8080")
    monkeypatch.delenv("STUDYROUTE_MODEL_PROXY", raising=False)
    with net.model_connections():
        decide()
        decide()
        assert not closed and sent[0] is sent[1]
        assert sent[0].proxy_url is None
    assert closed == [sent[0]]
    monkeypatch.setenv("STUDYROUTE_MODEL_PROXY", PROXY)
    with pytest.raises(RuntimeError), net.model_connections():
        decide()
        decide()
        assert sent[2] is sent[3] and sent[2] is not sent[0] and sent[2].proxy_url == PROXY
        decide("http://127.0.0.1:18080/v1")
        assert sent[-1].proxy_url is None
        raise RuntimeError("cancel")
    assert len(closed) == 3 and set(closed) == set(sent)


@pytest.mark.parametrize(("scheme", "phase"), [("https", "tls"), ("http", "read")])
def test_real_silent_listener_distinguishes_handshake_from_read(scheme, phase):
    # A listening TCP socket completes connect but never replies to the client.
    # Exercise HTTPX's actual trace names without network access or credentials.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with httpx.Client(transport=net.ModelTransport(), timeout=0.5) as client:
            with pytest.raises(httpx.TimeoutException) as caught:
                client.head(f"{scheme}://127.0.0.1:{listener.getsockname()[1]}/")
        assert net.timeout_phase(caught.value) == phase


@pytest.mark.parametrize(
    "stage,fault,phase",
    [
        ("connection.connect_tcp.started", httpx.ConnectTimeout, "connect"),
        ("connection.start_tls.started", httpx.ConnectTimeout, "tls"),
        ("proxy.start_tls.started", httpx.ConnectTimeout, "tls"),
        ("http11.receive_response_headers.started", httpx.ReadTimeout, "read"),
        ("http11.send_request_headers.started", httpx.WriteTimeout, "write"),
    ],
)
def test_phase_is_safe_and_never_retries(monkeypatch, stage, fault, phase):
    from study_route.agent import model

    attempts = []
    traces = []

    def fail(self, request):
        attempts.append(1)
        request.extensions["trace"](stage, {"secret": "do not retain"})
        raise fault("fixture private detail")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fail)
    monkeypatch.setattr(model, "received", lambda *a, **k: traces.append((a, k)))
    with pytest.raises(ModelFailure, match="model_result_unknown"):
        decide()
    assert attempts == [1] and len(traces) == 1
    assert traces[0][1]["timeout_phase"] == phase
    assert "private" not in json.dumps(traces)
    assert project_call({"timeout_phase": phase}, detail=False) == {"timeout_phase": phase}
    assert not project_call({"timeout_phase": "raw header"}, detail=True)
