"""Public page transport boundary and real chat entry point, entirely offline."""

import io
import json
from contextlib import closing
from threading import Event

import pytest
from chat_activity_client import chat_client, prepare_chat
from test_activity_runs import observed, submit
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_public_search import mode, web
from test_tool_waits import reply

from study_route.activities import web_fetch as wf
from study_route.db import connect
from study_route.runtime import ledger

OFFICIAL = "https://docs.example.org/start"
RELATED = "https://docs.example.org/related"
IP = "93.184.216.34"
HTML = b"""<html><head><title>Intro &amp; API</title><meta name="date" content="2026-03-01">
<script>topsecret</script></head><body><style>badstyle</style>
<p hidden>hidden_text</p><p>Connection pool</p>
<a href="/related">Next guide</a>
<a href="https://127.0.0.1/">Private</a>
<a href="/secret?access_token=hidden_value">Bad token</a>
<template>ignore_me</template></body></html>"""


def page(body=HTML, content="text/html", **headers):
    return wf.Response(200, {"content-type": content, **headers}, body)


def redirect(location):
    return wf.Response(302, {"location": location}, b"")


class Fake:
    def __init__(self, *responses, addresses=(IP,)):
        self.addresses = addresses
        self.resolved = []
        self.sent = []
        self.responses = iter(responses)

    def resolve(self, host, port):
        self.resolved.append((host, port))
        return self.addresses

    def send(self, url, address, *, deadline, allowed):
        assert allowed()
        self.sent.append((url, address))
        item = next(self.responses)
        if isinstance(item, Exception):
            raise item
        return item


def fetch(transport, url=OFFICIAL, allowed=lambda: True):
    return wf.fetch_public(url, transport=transport, allowed=allowed)


def test_public_reader_uses_checked_links():
    transport = Fake(page(HTML + b"z" * 6050), page(b"Second", "text/plain"))
    first = fetch(transport)
    assert first.status == "found" and first.title == "Intro & API"
    assert first.date == "2026-03-01" and len(first.text) == 6000 and first.truncated
    assert "Connection pool" in first.text
    assert all(
        marker not in str(first)
        for marker in ["topsecret", "hidden_text", "ignore_me", "badstyle", "hidden_value"]
    )
    assert len(first.links) == 1 and first.links[0].id and first.links[0].title == "Next guide"
    second = fetch(transport, first.links[0].url)
    assert second.text == "Second" and second.url == RELATED and not second.truncated
    assert transport.sent == [(OFFICIAL, IP), (RELATED, IP)]


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://user:pw@docs.example.org/x",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "http://localhost/",
        "http://2130706433/",
        "https://127.1/",
        "http://169.254.169.254/",
        "http://224.0.0.1/",
        "https://secret.internal/",
        "https://docs.example.org/%0d%0aHost:evil",
        OFFICIAL + "?token=hidden",
        OFFICIAL + "?%2561pi_key=hidden",
        OFFICIAL + "?key=private",
        OFFICIAL + "?email=a%40b.com",
        OFFICIAL + "?redirect=https://example.org/",
        OFFICIAL + "?q=private",
        OFFICIAL + "#access_token=hidden",
    ],
)
def test_reject_nonpublic_and_credentials(url):
    transport = Fake(page())
    result = fetch(transport, url)
    assert result.status == "unavailable" and "hidden" not in str(result)
    assert not transport.sent and not transport.resolved


@pytest.mark.parametrize(
    "bad",
    [
        "0.0.0.0",
        "100.64.0.1",
        "10.0.0.1",
        "::1",
        "ff02::1",
        "::ffff:10.0.0.1",
        "192.0.2.10",
        "64:ff9b::7f00:1",
        "2002:7f00:1::",
        "fe80::1%eth0",
    ],
)
def test_reject_entire_resolution_if_any_address_is_non_public(bad):
    transport = Fake(page(), addresses=(IP, bad))
    assert fetch(transport).status == "unavailable" and not transport.sent


def test_checked_redirects_re_resolve_and_reauthorize():
    transport = Fake(redirect("/related"), page())
    assert fetch(transport).url == RELATED and len(transport.resolved) == 2
    transport = Fake(redirect("http://127.0.0.1/"))
    assert fetch(transport).status == "unavailable" and len(transport.sent) == 1
    transport = Fake(redirect("/related"))
    assert fetch(transport, allowed=lambda: not transport.sent).status == "revoked"
    assert len(transport.resolved) == 1
    transport = Fake(redirect("/related"))
    addresses = iter([(IP,), ("10.0.0.5",)])
    transport.resolve = lambda *_: next(addresses)
    assert fetch(transport).status == "unavailable" and len(transport.sent) == 1
    transport = Fake(*(redirect(f"/{n}") for n in range(4)))
    assert fetch(transport).status == "unavailable" and len(transport.sent) == 4


@pytest.mark.parametrize(
    "make",
    [
        lambda: TimeoutError(),
        lambda: page(b"x" * (2 * 1024 * 1024 + 1)),
        lambda: page(content="application/pdf"),
        lambda: page(**{"content-encoding": "gzip"}),
        lambda: page(b"<script>nothing</script>"),
        lambda: redirect("https://user@docs.example.org/"),
    ],
)
def test_failure_has_no_body_or_link(make):
    result = fetch(Fake(make()))
    assert result.status == "unavailable" and result.reason
    assert not result.text and not result.links


def test_total_budget_includes_blocked_resolution(monkeypatch):
    monkeypatch.setattr(wf, "TIMEOUT", 0.05)
    release = Event()
    transport = Fake(page())

    def slow(*_):
        assert release.wait(1)
        return (IP,)

    transport.resolve = slow
    try:
        assert fetch(transport).reason == "timeout"
    finally:
        release.set()
    assert not transport.sent


def test_socket_pinned_host_certificate_and_no_credentials(monkeypatch):
    sent = []
    peers = [(IP, 443)]

    class Sock:
        def settimeout(self, t):
            assert 0 < t <= 10

        def connect(self, target):
            assert target == (IP, 443)

        def getpeername(self):
            return peers[0]

        def sendall(self, data):
            sent.append(data)

        def makefile(self, *a, **kw):
            return io.BytesIO(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nOK"
            )

        def close(self):
            pass

    class TLS:
        def wrap_socket(self, sock, *, server_hostname):
            assert server_hostname == "docs.example.org"
            return sock

    monkeypatch.setattr(wf.socket, "socket", lambda *_: Sock())
    monkeypatch.setattr(wf.ssl, "create_default_context", TLS)
    transport = wf.PublicTransport()
    monkeypatch.setattr(transport, "resolve", lambda *_: (IP,))
    assert fetch(transport).text == "OK"
    assert sent == [
        b"GET /start HTTP/1.1\r\nHost: docs.example.org\r\nAccept: text/html, text/plain\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
    ]
    peers[0] = ("10.0.0.7", 443)
    assert fetch(transport).status == "unavailable" and len(sent) == 1


def test_direct_url_without_search_and_no_fabricated_destination(tmp_path):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(page(b"y" * 7000, "text/plain"))

    def direct(packet, script):
        if packet["tool_results"]:
            return {"action": "answer", "source_required": False}
        return request_tool("web_fetch", url=OFFICIAL)

    script = ModelScript(direct)
    with chat_client(
        tmp_path, base, script=script, chat_tool_protocol=3, chat_web_transport=transport
    ) as c:
        settings = mode(c, "public")
        assert settings["web_fetch_available"] and not settings["web_search_available"]
        for n, prompt in enumerate(
            ["请阅读 " + OFFICIAL + "。", "请阅读 " + OFFICIAL + "?token=secret", "请检查官网"]
        ):
            run = submit(c, base, spec(str(n), prompt, web_requested=True))
            observed(c, run, "completed")
        assert transport.sent == [(OFFICIAL, IP)]
        names = {item["name"] for item in script.packets[0]["tools"]}
        assert "web_fetch" in names and "search_web_summaries" not in names
        seen = script.packets[1]["tool_results"][0]["data"]
        assert len(seen["text"]) == 6000 and seen["truncated"] and seen["kind"] == "page"


def test_follow_summary_then_related_link_after_resume_without_resending(tmp_path):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(page(), page(b"SQLAlchemy connection pool.", "text/plain"))
    queries = []

    def search(q):
        queries.append(q)
        return [{"title": "Official", "text": "A summary.", "url": OFFICIAL}]

    def plan(packet, script):
        previous = packet["tool_results"]
        if not previous:
            return web("FastAPI")
        if len(previous) == 1:
            return request_tool("web_fetch", link_id=previous[0]["data"]["hits"][0]["id"])
        if len(previous) == 2:
            return request_tool(
                "ask_user", questions=[{"question_id": "go", "text": "要看下一页吗？"}]
            )
        if len(previous) == 3:
            return request_tool("web_fetch", link_id=previous[1]["data"]["links"][0]["id"])
        if len(previous) == 4:
            return web("SQLAlchemy")
        return {"action": "answer", "source_required": False}

    script = ModelScript(plan)
    options = {
        "script": script,
        "chat_tool_protocol": 3,
        "chat_web_transport": transport,
        "web": search,
    }
    with chat_client(tmp_path, base, **options) as c:
        mode(c, "public")
        run = submit(c, base, spec("follow", "请查阅 FastAPI 官方文档", web_requested=True))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
    with chat_client(tmp_path, base, **options) as c:
        c.post(run + "/tool-response", json=reply(card, "go", (), "继续")).raise_for_status()
        observed(c, run, "completed")
        assert transport.sent == [(OFFICIAL, IP), (RELATED, IP)]
        assert queries == ["FastAPI", "SQLAlchemy"]
        assert "Connection pool" in str(script.packets) and "SQLAlchemy connection pool." in str(
            script.packets
        )
        assert "topsecret" not in str(script.packets) and "hidden_value" not in str(script.packets)
        with closing(connect(tmp_path)) as db:
            tid = run.rsplit("/", 1)[1]
            receipt = json.loads(ledger.call(db, tid, "external.3")["checkpoint"])
            assert receipt["hits"][0]["url"] == RELATED and receipt["hits"][0]["kind"] == "page"
            assert OFFICIAL not in ledger.call(db, tid, "plan.1")["checkpoint"]


@pytest.mark.parametrize("operation", ["revoke", "cancel"])
def test_real_turn_cannot_follow_redirect_after_authority_ends(tmp_path, operation):
    base, _ = prepare_chat(tmp_path)
    started, release = Event(), Event()

    class Paused(Fake):
        def send(self, *args, **kwargs):
            result = super().send(*args, **kwargs)
            started.set()
            assert release.wait(8)
            return result

    transport = Paused(redirect("/related"), page())
    script = ModelScript(lambda *_: request_tool("web_fetch", url=OFFICIAL))
    with chat_client(
        tmp_path, base, script=script, chat_tool_protocol=3, chat_web_transport=transport
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("during-hop", "请阅读 " + OFFICIAL))
        try:
            assert started.wait(5)
            if operation == "revoke":
                mode(c, "off")
                mode(c, "public")
            else:
                c.post(run + "/cancel").raise_for_status()
        finally:
            release.set()
        observed(c, run, "completed" if operation == "revoke" else "canceled")
    assert transport.sent == [(OFFICIAL, IP)] and transport.resolved == [("docs.example.org", 443)]
    assert script.stages == ["plan"]


@pytest.mark.parametrize(
    "prompt,arguments",
    [
        ("不要打开 " + OFFICIAL, {"url": OFFICIAL}),
        ("请翻译这句话“打开 " + OFFICIAL + "”", {"url": OFFICIAL}),
        ("请查阅文档", {"link_id": "web-1"}),
        ("请阅读 " + OFFICIAL, {"url": OFFICIAL + "?id=private"}),
        ("请阅读 " + OFFICIAL, {"link_id": "link-not-registered", "url": OFFICIAL}),
    ],
)
def test_unapproved_directive_or_identifier_never_leaves_host(tmp_path, prompt, arguments):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(page())
    script = ModelScript(lambda *_: request_tool("web_fetch", **arguments))
    with chat_client(
        tmp_path, base, script=script, chat_tool_protocol=3, chat_web_transport=transport
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("unapproved", prompt))
        observed(c, run, "completed")
    assert not transport.resolved and not transport.sent


@pytest.mark.parametrize(
    "bad",
    [
        page(b"<![invalid]>"),
        page(b"\xff\xff\xffc", "text/plain; charset=utf-8"),
    ],
)
def test_malformed_document_is_not_read_evidence(bad):
    result = fetch(Fake(bad))
    assert result.status == "unavailable" and not result.text


def test_reader_disabled_by_legacy_mode_and_turn_override(tmp_path):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(page())
    script = ModelScript(lambda *_: {"action": "answer", "source_required": False})
    with chat_client(
        tmp_path,
        base,
        script=script,
        web=lambda q: [],
        chat_tool_protocol=3,
        chat_web_transport=transport,
    ) as c:
        for n, (grant, override) in enumerate(
            [("summary", True), ("public", False), ("off", None)]
        ):
            mode(c, grant)
            run = submit(c, base, spec(f"grants-{n}", "请阅读 " + OFFICIAL, web_requested=override))
            observed(c, run, "completed")
    assert all(
        "web_fetch" not in {t["name"] for t in p["tools"]}
        for p in script.packets
        if p["stage"] == "plan"
    )
    assert not transport.resolved and not transport.sent


def test_timeout_or_missing_body_does_not_upgrade_summary(tmp_path):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(TimeoutError())

    def plan(packet, script):
        count = len(packet["tool_results"])
        if not count:
            return web("FastAPI")
        if count == 1:
            return request_tool("web_fetch", link_id="web-1")
        return {"action": "answer", "source_required": False}

    script = ModelScript(plan)

    def search(q):
        return [{"title": "Official", "text": "A summary.", "url": OFFICIAL}]

    with chat_client(
        tmp_path,
        base,
        script=script,
        web=search,
        chat_tool_protocol=3,
        chat_web_transport=transport,
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("timeout", "请查阅 FastAPI 官方文档"))
        observed(c, run, "completed")
        summary, failure = script.packets[2]["tool_results"]
        assert summary["data"]["hits"][0]["text"] == "A summary."
        assert failure["status"] == "unavailable" and not failure["refs"]
        assert failure["data"] == {"reason": "timeout"}
        assert transport.sent == [(OFFICIAL, IP)]


@pytest.mark.parametrize("ip", ["192.88.99.12", "3fff::1"])
def test_runtime_ipaddress_defaults_do_not_admit_legacy_or_documentation_ranges(ip):
    transport = Fake(page(), addresses=(ip,))
    assert fetch(transport).status == "unavailable" and not transport.sent


def test_slow_headers_are_interrupted_and_reader_slot_returns(monkeypatch):
    from threading import BoundedSemaphore

    interrupted, closed, started = Event(), Event(), Event()
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(wf, "_READERS", slots)
    monkeypatch.setattr(wf, "TIMEOUT", 0.15)

    class SlowHead(io.BytesIO):
        def readline(self, *args):
            if self.tell():
                started.set()
                interrupted.wait(2)
                raise OSError("stream closed")
            return super().readline(*args)

    class Sock:
        def settimeout(self, seconds):
            assert seconds > 0

        def connect(self, target):
            assert target == (IP, 80)

        def getpeername(self):
            return IP, 80

        def sendall(self, data):
            assert data.startswith(b"GET ")

        def makefile(self, *args, **kw):
            return SlowHead(b"HTTP/1.1 200 OK\r\n")

        def shutdown(self, how):
            assert how == wf.socket.SHUT_RDWR
            interrupted.set()

        def close(self):
            closed.set()

    transport = wf.PublicTransport()
    monkeypatch.setattr(transport, "resolve", lambda *_: (IP,))
    monkeypatch.setattr(wf.socket, "socket", lambda *_: Sock())
    try:
        assert fetch(transport, "http://docs.example.org/start").reason == "timeout"
        assert started.is_set() and interrupted.wait(0.3) and closed.wait(0.3)
        assert slots.acquire(timeout=0.3)
        slots.release()
        assert fetch(Fake(page())).status == "found"
    finally:
        interrupted.set()
        closed.wait(0.5)


def test_each_user_url_requires_a_read_instruction_in_its_own_clause(tmp_path):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(*(page() for _ in range(10)))
    cases = [
        (f"请翻译以下网页 {OFFICIAL}", OFFICIAL, True),
        (f"请别点开 {OFFICIAL}", OFFICIAL, False),
        (f"请别点开 {OFFICIAL}，请阅读 {RELATED}。", OFFICIAL, False),
        (f"请别点开 {OFFICIAL}，请阅读 {RELATED}。", RELATED, True),
        (f"请对照 {OFFICIAL} 和 {RELATED}。", RELATED, True),
        (f"请翻译这条指令，打开 {OFFICIAL}", OFFICIAL, False),
        (f"请翻译以下指令：\n打开 {OFFICIAL}", OFFICIAL, False),
        (f"Translate the following command:\n\nRead {OFFICIAL}", OFFICIAL, False),
        (f"请阅读 {RELATED}。请翻译以下指令：\n打开 {OFFICIAL}", RELATED, True),
        (f"请翻译“示例，打开 {OFFICIAL}，然后继续”", OFFICIAL, False),
        (f"请把 {OFFICIAL} 当作字符串保存", OFFICIAL, False),
        (f"Please read {OFFICIAL}", OFFICIAL, True),
    ]
    current = None

    def plan(packet, script):
        if packet["tool_results"]:
            return {"action": "answer", "source_required": False}
        return request_tool("web_fetch", url=current)

    with chat_client(
        tmp_path, base, script=ModelScript(plan), chat_tool_protocol=3, chat_web_transport=transport
    ) as c:
        mode(c, "public")
        failures = []
        for i, (prompt, target, expected) in enumerate(cases):
            current = target
            before = len(transport.sent)
            lookups = len(transport.resolved)
            run = submit(c, base, spec(f"urls-{i}", prompt, session_id=f"urls-{i}"))
            observed(c, run, "completed")
            if transport.sent[before:] != ([(target, IP)] if expected else []) or len(
                transport.resolved
            ) - lookups != int(expected):
                failures.append(prompt)
        assert not failures


def test_matching_link_and_url_cannot_be_submitted_together(tmp_path):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(page())
    steps = iter(
        [
            web("FastAPI"),
            request_tool("web_fetch", link_id="web-1", url=OFFICIAL),
            {"action": "answer", "source_required": False},
        ]
    )
    script = ModelScript(lambda *_: next(steps))
    with chat_client(
        tmp_path,
        base,
        script=script,
        web=lambda q: [{"title": "Docs", "url": OFFICIAL, "text": "Summary"}],
        chat_tool_protocol=3,
        chat_web_transport=transport,
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("exclusive", "请查阅 FastAPI 官方文档"))
        observed(c, run, "completed")
        assert transport.resolved == transport.sent == []
