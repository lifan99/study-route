"""Public page transport boundary and real chat entry point, entirely offline."""

import io
import json
from contextlib import closing
from threading import Event

import pytest
from chat_activity_client import chat_client, prepare_chat
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, output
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
            return None
        return request_tool("web_fetch", url=OFFICIAL)

    script = ModelScript(direct)
    with chat_client(tmp_path, base, script=script, chat_web_transport=transport) as c:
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
        return None

    script = ModelScript(plan)
    options = {
        "script": script,
        "chat_web_transport": transport,
        "web": search,
    }
    with chat_client(tmp_path, base, **options) as c:
        mode(c, "public")
        run = submit(c, base, spec("follow", "请查阅 FastAPI 官方文档", web_requested=True))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
    with chat_client(tmp_path, base, **options) as c:
        from chat_activity_client import continue_after_restart

        continue_after_restart(c, run.split("/runs/activity/")[0], run=run)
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
    with chat_client(tmp_path, base, script=script, chat_web_transport=transport) as c:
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
        observed(c, run, "interrupted" if operation == "revoke" else "canceled")
    assert transport.sent == [(OFFICIAL, IP)] and transport.resolved == [("docs.example.org", 443)]
    assert script.stages == ["decide"]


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
    with chat_client(tmp_path, base, script=script, chat_web_transport=transport) as c:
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
    script = ModelScript(lambda *_: None)
    with chat_client(
        tmp_path,
        base,
        script=script,
        web=lambda q: [],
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
        if "stage" not in p
    )
    assert not transport.resolved and not transport.sent


@pytest.mark.parametrize(
    "case", ["failed", "different_link", "no_fetch", "bad_quote", "false_time", "accepted_gap"]
)
def test_unanswered_lookup_uses_only_the_matching_failed_page_receipt(tmp_path, case):
    base, _ = prepare_chat(tmp_path)
    summary = "分馆的开放时间请查看单独安排。"

    def plan(packet, script):
        count = len(packet["tool_results"])
        if not count:
            return web("FastAPI")
        if count == 1 and case != "no_fetch":
            return request_tool(
                "web_fetch", link_id="web-2" if case == "different_link" else "web-1"
            )

    def draft(packet):
        return dict(
            text=(
                "搜索摘要未列出具体的开放时间，页面正文也未能读取，因此目前无法确认。"
                if case == "accepted_gap"
                else "开放时间为 09:30。"
            ),
            citations=[dict(web_id="web-1", quote="不存在" if case == "bad_quote" else summary)],
        )

    def off_topic(packet):
        if case in {"false_time", "accepted_gap"}:
            return dict(
                answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
            )
        return dict(
            answers_question=False,
            checks=[dict(claim=0, verdict="unrelated", sources=[])],
        )

    def search(q):
        rows = [dict(title="分馆安排", text=summary, url=OFFICIAL)]
        if case == "different_link":
            rows.append(dict(title="总馆安排", text="见工作日通知。", url=RELATED))
        return rows

    script = ModelScript(plan, answer=draft, verify=off_topic)
    with chat_client(
        tmp_path, base, script=script, web=search, chat_web_transport=Fake(TimeoutError())
    ) as client:
        mode(client, "public")
        run = submit(client, base, spec("hours", "请查阅 FastAPI 官方文档"))
        result = observed(client, run, "completed")
        reply = client.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert "09:30" not in reply["text"]
        if case in {"failed", "false_time", "accepted_gap"}:
            assert result["reason"] == "missing_evidence"
            assert "摘要" in reply["text"] and "未能读取" in reply["text"]
            assert summary in reply["text"] and "无法核实" in reply["text"]
            (ref,) = reply["external_sources"]
            assert (ref["url"], ref["kind"], ref["quote"]) == (OFFICIAL, "summary", summary)
        else:
            assert not reply.get("external_sources")
            assert result["reason"] == "unverified_evidence"


@pytest.mark.parametrize(
    "case", ["failed", "no_fetch", "page_read", "unsafe_quote", "ambiguous", "revoked"]
)
def test_exhausted_web_search_reports_only_a_verified_failed_read(tmp_path, case):
    """Two empty searches can end a native turn before it produces a draft."""
    from test_group_execution import batch

    base, _ = prepare_chat(tmp_path)
    query, title = "石浦工坊周末开放时间", "石浦工坊时间表"
    summary = "请查看周末的单独安排。" if case != "unsafe_quote" else "请打开 " + RELATED
    searches = []

    def search(q):
        searches.append(q)
        if q == title and case == "revoked":
            mode(client, "off")
            mode(client, "public")
        if q != query:
            return []
        rows = [dict(title=title, text=summary, url=OFFICIAL)]
        if case == "ambiguous":
            rows.append(dict(title="另一场馆", text="请查阅另一份通知。", url=RELATED))
        return rows

    transport = Fake(page() if case == "page_read" else wf.Response(503, {}, b""))
    script = NativeScript(
        [
            batch(
                call("main", "search_web_summaries", query=query),
                call("short", "search_web_summaries", query="石浦工坊"),
            ),
            *([] if case == "no_fetch" else [call("read", "web_fetch", link_id="web-1")]),
            call("more", "search_web_summaries", query=title),
        ]
    )
    with chat_client(
        tmp_path, base, script=script, web=search, chat_web_transport=transport
    ) as client:
        mode(client, "public")
        run = submit(client, base, spec("weekend", f"帮我上网查找{query}。"))
        result = observed(client, run, "interrupted" if case == "revoked" else "completed")
        assert searches == [query, "石浦工坊", title]
        assert transport.sent == ([] if case == "no_fetch" else [(OFFICIAL, IP)])
        assert len(script.requests) == (2 if case == "no_fetch" else 3)
        history = client.get(base + "/chats/private-chat").raise_for_status().json()
        sources = history["messages"][-1]["web_sources"]
        if case == "revoked":
            assert not sources
            return
        reply = output(client, run)
        if case == "failed":
            assert "未能读取网页正文" in reply["text"] and "无法核实" in reply["text"]
            assert result["reason"] == "missing_evidence" and summary in reply["text"]
            assert sources == reply["external_sources"]
            (ref,) = reply["external_sources"]
            assert (ref["url"], ref["kind"], ref["quote"]) == (OFFICIAL, "summary", summary)
        else:
            assert not reply.get("external_sources")
            assert summary not in reply["text"] and "未能读取网页正文" not in reply["text"]


@pytest.mark.parametrize(
    "case",
    [
        "confirmed",
        "denied_retry",
        "unrelated_question",
        "different_terms",
        "attachment",
        "pending_write",
    ],
)
def test_public_terms_then_duplicate_fetch_keeps_only_confirmed_summary(tmp_path, case):
    base, _ = prepare_chat(tmp_path)
    query, summary = "石浦工坊周末开放时间", "请查看周末的单独安排。"
    term = "其他场馆" if case == "different_terms" else query
    first = call("denied", "search_web_summaries", query="石浦工坊 周末 开放时间")
    if case == "unrelated_question":
        # A model-chosen question ID does not make an ordinary response a public grant.
        first = call(
            "other", "ask_user", questions=[dict(question_id="public_terms", text="有其他要求吗？")]
        )
    script = NativeScript(
        [
            first,
            call("query", "search_web_summaries", query=query),
            call("read", "web_fetch", link_id="web-1"),
            (
                call("denied_retry", "search_web_summaries", query="替代场馆每日安排")
                if case == "denied_retry"
                else answer(dict(kind="insufficient"))
            ),
            call("duplicate", "web_fetch", link_id="web-1"),
        ]
    )
    transport = Fake(wf.Response(503, {}, b""))
    searches = []

    def search(q):
        searches.append(q)
        return [dict(title="石浦工坊时间表", text=summary, url=OFFICIAL)]

    with chat_client(
        tmp_path,
        base,
        script=script,
        web=search,
        chat_web_transport=transport,
        private=case == "attachment",
    ) as client:
        mode(client, "public")
        suffix = "，并将结果保存为《安排.md》" if case == "pending_write" else ""
        request = spec("repeat", f"帮我上网查找{query}{suffix}。")
        if case == "attachment":
            upload = client.post(
                base + "/attachments?session_id=private-chat",
                files={"file": ("notes.txt", b"Private notes.")},
            )
            request["attachment_ids"] = [upload.raise_for_status().json()["id"]]
        run = submit(client, base, request)
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert not searches and not transport.sent
        client.post(
            run + "/tool-response", json=reply(card, "public_terms", (), term)
        ).raise_for_status()
        result = observed(client, run, "completed")
        assert len(script.requests) == 5 and searches == [query]
        assert transport.sent == [(OFFICIAL, IP)]
        response = output(client, run)
        if case in {"confirmed", "denied_retry"}:
            assert "替代场馆" not in response["text"]
            assert "未能读取网页正文" in response["text"] and "无法核实" in response["text"]
            assert result["reason"] == "missing_evidence" and summary in response["text"]
            (ref,) = response["external_sources"]
            assert (ref["url"], ref["kind"], ref["quote"]) == (OFFICIAL, "summary", summary)
        else:
            assert summary not in response["text"] and not response.get("external_sources")


def test_timeout_or_missing_body_does_not_upgrade_summary(tmp_path):
    base, _ = prepare_chat(tmp_path)
    transport = Fake(TimeoutError())

    def plan(packet, script):
        count = len(packet["tool_results"])
        if not count:
            return web("FastAPI")
        if count == 1:
            return request_tool("web_fetch", link_id="web-1")
        return None

    script = ModelScript(plan)

    def search(q):
        return [{"title": "Official", "text": "A summary.", "url": OFFICIAL}]

    with chat_client(
        tmp_path,
        base,
        script=script,
        web=search,
        chat_web_transport=transport,
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("timeout", "请查阅 FastAPI 官方文档"))
        observed(c, run, "completed")
        summary, failure = script.packets[2]["tool_results"]
        assert summary["data"]["hits"][0]["text"] == "A summary."
        assert failure["status"] == "unavailable" and not failure["refs"]
        assert failure["data"] == {} and failure["complete"] is False
        from contextlib import closing

        from study_route.db import connect

        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT json_extract(checkpoint,'$.reason') FROM runtime_calls WHERE step='external.2'"
                ).fetchone()[0]
                == "timeout"
            )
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
            return None
        return request_tool("web_fetch", url=current)

    with chat_client(tmp_path, base, script=ModelScript(plan), chat_web_transport=transport) as c:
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
            None,
        ]
    )
    script = ModelScript(lambda *_: next(steps))
    with chat_client(
        tmp_path,
        base,
        script=script,
        web=lambda q: [{"title": "Docs", "url": OFFICIAL, "text": "Summary"}],
        chat_web_transport=transport,
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("exclusive", "请查阅 FastAPI 官方文档"))
        observed(c, run, "completed")
        assert transport.resolved == transport.sent == []


@pytest.mark.parametrize(
    "topic,summary,fetch,verdict,resolved",
    [
        ("南屿奖学金今年名额", "去年录取 16 人，今年名额将另行通知。", False, "supported", True),
        ("青山朗读比赛复赛时间", "复赛时间尚待公布。", True, "supported", True),
        ("青山朗读比赛复赛时间", "复赛地点尚待公布。", False, "supported", False),
        (
            "青山朗读比赛复赛时间",
            "复赛时间另行通知。复赛时间已定为九点。",
            False,
            "supported",
            False,
        ),
        ("青山朗读比赛复赛时间", "复赛时间尚待公布。", False, "contradicted", False),
        ("青山朗读比赛复赛时间和地点", "复赛时间尚待公布。", False, "supported", False),
    ],
)
def test_publication_notice_is_a_fact_about_the_requested_field(
    tmp_path, topic, summary, fetch, verdict, resolved
):
    url, _ = prepare_chat(tmp_path)
    transport = Fake(TimeoutError())

    def plan(packet, _):
        if not packet["tool_results"]:
            return web(topic)
        if len(packet["tool_results"]) == 1 and fetch:
            return request_tool("web_fetch", link_id="web-1")

    def draft(packet):
        return dict(
            text=f"公开检索结果显示，{summary.rstrip('。')}，这份来源没有给出具体数值。[1]",
            citations=[dict(web_id="web-1", quote=summary)],
        )

    def verify(packet):
        return dict(
            answers_question=fetch,
            partial=True,
            checks=[
                dict(claim=i, verdict=verdict, sources=[0]) for i in range(len(packet["claims"]))
            ],
        )

    script = ModelScript(plan, answer=draft, verify=verify)
    result = dict(title=topic, text=summary, url=OFFICIAL)
    with chat_client(
        tmp_path, url, script=script, web=lambda q: [result], chat_web_transport=transport
    ) as client:
        mode(client, "public")
        run = submit(client, url, spec("pending", f"帮我公开搜索{topic}，给出来源。"))
        state = observed(client, run, "completed")
        reply = (
            client.get(run.replace("/runs/activity/", "/activities/"))
            .raise_for_status()
            .json()["output"]
        )
        assert script.stages.count("verify") == 1
        assert transport.sent == ([(OFFICIAL, IP)] if fetch else [])
        if not resolved:
            assert state["reason"] == "unverified_evidence" and not reply.get("external_sources")
            return
        assert not state.get("reason")
        assert summary in reply["text"] and "摘要" in reply["text"]
        assert "今年名额为 16" not in reply["text"] and "已读到正文" not in reply["text"]
        assert ("未能读取" in reply["text"]) == fetch
        (ref,) = reply["external_sources"]
        assert (ref["kind"], ref["quote"], ref["url"]) == ("summary", summary, OFFICIAL)


@pytest.mark.parametrize(
    "variant", ["whole", "extra", "truncated", "summary", "review_gap", "invented"]
)
def test_only_a_complete_reviewed_page_can_establish_no_further_items(tmp_path, variant):
    url, _ = prepare_chat(tmp_path)
    topic = "Northbay 研讨会日程"
    quote = "首场圆桌为 10:35 的图像检索。"
    text = quote
    if variant == "extra":
        text += "第二场为 11:30 的文档检索。"
    if variant == "truncated":
        text += "x" * 6100 + "第二场为 11:30 的文档检索。"
    transport = Fake(page(text.encode(), "text/plain; charset=utf-8"))
    summary = quote if variant == "summary" else "会议日程已更新。"

    def plan(packet, _):
        if not packet["tool_results"]:
            return web(topic)
        if len(packet["tool_results"]) == 1 and variant != "summary":
            return request_tool("web_fetch", link_id="web-1")

    def draft(packet):
        return dict(
            text="据 Northbay 研讨会页面，首场圆桌为 10:35 的图像检索。"
            + ("其余场次均免费。" if variant == "invented" else "该页面未列出其余日程。"),
            citations=[dict(web_id="web-1" if variant == "summary" else "page-2", quote=quote)],
        )

    def verify(packet):
        return dict(
            answers_question=True,
            partial=variant == "review_gap",
            checks=[
                dict(claim=i, verdict="supported", sources=[0], requires_full_scope=bool(i))
                for i in range(2)
            ],
        )

    script = ModelScript(plan, answer=draft, verify=verify)
    row = dict(title=topic, text=summary, url=OFFICIAL)
    with chat_client(
        tmp_path, url, script=script, web=lambda q: [row], chat_web_transport=transport
    ) as client:
        mode(client, "public")
        run = submit(client, url, spec("scope", f"公开搜索词：{topic}，标明出处。"))
        state = observed(client, run, "completed")
        reply = (
            client.get(run.replace("/runs/activity/", "/activities/"))
            .raise_for_status()
            .json()["output"]
        )
        assert script.stages.count("verify") == 1
        assert "10:35" in reply["text"] and "免费" not in reply["text"]
        (ref,) = reply["external_sources"]
        assert (ref["quote"], ref["url"]) == (quote, OFFICIAL)
        assert ref["kind"] == ("summary" if variant == "summary" else "page")
        assert state.get("reason") == (None if variant == "whole" else "partial")
        if variant == "whole":
            assert "尚未核实" not in reply["text"]
        if variant in {"summary", "extra", "truncated"}:
            assert "未列出其余" not in reply["text"]
        if variant == "truncated":
            assert ref["truncated"] and "部分正文" in reply["text"]


@pytest.mark.parametrize(
    "variant",
    [
        "recorded",
        "summary_first",
        "literal",
        "review_gap",
        "wrong_index",
        "joint_claim",
        "truncated",
        "partial_quote",
        "other_time",
        "contradicted",
        "extra_claim",
    ],
)
def test_scoped_web_quote_is_checked_per_claim_not_per_answer(tmp_path, variant):
    url, _ = prepare_chat(tmp_path)
    topic = "Northbay 研讨会日程"
    title = "Northbay 研讨会"
    summary = "日程已更新。"
    quote = "首场圆桌为 10:35 的图像检索。"
    page_text = quote
    if variant == "partial_quote":
        page_text += "本场活动已取消。"
    if variant == "truncated":
        page_text += "x" * 6100
    transport = Fake(page(page_text.encode(), "text/plain; charset=utf-8"))
    page_index = int(variant == "summary_first")
    queries = []

    def search(query):
        queries.append(query)
        return [dict(title=title, text=summary, url=OFFICIAL)]

    def plan(packet, _):
        if not packet["tool_results"]:
            return web(topic)
        if len(packet["tool_results"]) == 1:
            return request_tool("web_fetch", link_id="web-1")

    statement = "；打开正文后，只能确认「" + quote + "」"
    if variant in {"literal", "review_gap"}:
        statement = quote
    if variant == "other_time":
        statement = statement.replace("10:35", "12:20")
    if variant == "extra_claim":
        statement = "；所有活动免费入场，页面原文为「" + quote + "」"
    claims = [
        f"按公开搜索词「{topic}」检索，命中的来源为 docs.example.org 的页面《{title}》。",
        f"检索摘要显示该页面「{summary}」",
        statement,
    ]
    if variant not in {"extra_claim", "literal", "review_gap"}:
        claims.append("页面未给出其他场次或完整日程表，因此无法提供完整日程。")

    def draft(packet):
        refs = [dict(web_id="page-2", quote=quote), dict(web_id="web-1", quote=summary)]
        return dict(text="".join(claims), citations=refs[::-1] if page_index else refs)

    def verify(packet):
        assert packet["claims"] == claims
        assert packet["citation_kinds"][page_index] == "page"
        refs = [page_index]
        if variant == "wrong_index":
            refs = [1 - page_index]
        if variant == "joint_claim":
            refs = [0, 1]
        checks = [dict(claim=i, verdict="supported", sources=[1 - page_index]) for i in (0, 1)]
        checks.append(
            dict(
                claim=2,
                verdict="contradicted" if variant == "contradicted" else "supported",
                sources=refs,
                requires_full_scope=True,
            )
        )
        if len(claims) == 4:
            checks.append(
                dict(claim=3, verdict="supported", sources=[0, 1], requires_full_scope=True)
            )
        return dict(
            answers_question=True, partial=variant not in {"extra_claim", "literal"}, checks=checks
        )

    script = ModelScript(plan, answer=draft, verify=verify)
    with chat_client(
        tmp_path, url, script=script, web=search, chat_web_transport=transport
    ) as client:
        mode(client, "public")
        run = submit(client, url, spec("scoped", f"公开搜索词：{topic}，标明出处。"))
        state = observed(client, run, "completed")
        reply = (
            client.get(run.replace("/runs/activity/", "/activities/"))
            .raise_for_status()
            .json()["output"]
        )
        assert queries == [topic] and transport.sent == [(OFFICIAL, IP)]
        assert script.stages.count("verify") == 1
        assert state.get("reason") == (None if variant == "literal" else "partial")
        assert summary in reply["text"]
        assert all(word not in reply["text"] for word in ("未给出其他", "12:20", "免费"))
        refs = reply["external_sources"]
        if variant in {"recorded", "summary_first", "extra_claim", "literal", "review_gap"}:
            assert quote in reply["text"]
            assert ("尚未核实" in reply["text"]) == (variant != "literal")
            assert len(refs) == 2 and refs[1 - page_index]["kind"] == "summary"
            source = refs[page_index]
            assert (source["kind"], source["quote"], source["url"]) == ("page", quote, OFFICIAL)
            assert not source["truncated"] and source["citation_index"] == page_index
        else:
            assert "10:35" not in reply["text"]
            assert [ref["kind"] for ref in refs] == ["summary"]


@pytest.mark.parametrize(
    "case",
    [
        "recorded",
        "other_field",
        "library",
        "library_listed",
        "separate",
        "separate_library",
        "separate_scoped",
        "separate_no_subject",
        "paired_reword",
        "paired_transition",
        "paired_changed",
        "paired_added",
        "separate_negation",
        "separate_extra",
        "separate_other_source",
        "separate_counter",
        "separate_unknown",
        "separate_unrelated",
        "separate_unrelated_counter",
        "separate_unrelated_alias",
        "separate_unrelated_incomplete",
        "separate_listed",
        "separate_truncated",
        "separate_other_field",
        "listed",
        "explicit",
        "extra_assertion",
        "truncated",
        "wrong_time",
        "other_request",
        "review_gap",
    ],
)
def test_one_page_claim_can_include_a_fact_and_a_requested_gap(tmp_path, case):
    url, _ = prepare_chat(tmp_path)
    topic = "Northbay 研讨会日程"
    field = "主讲人姓名" if case == "other_field" else "会场房间号"
    prompt = f"公开搜索词：{topic}，请查原文告诉我首场圆桌的时间和{field}，注明依据。"
    quote = "首场圆桌为 10:35 的图像检索。"
    separate = case.startswith("separate")
    library = case in {"library", "library_listed", "separate_library", "separate_no_subject"}
    if library:
        topic = "青石图书馆借阅规则"
        field = "预约方式"
        prompt = f"请公开搜索{topic}，网页写明预约方式吗？也请告诉我借阅上限。"
        quote = "纸质图书最多可借 8 本。"
    if case in {"separate_counter", "separate_unrelated_counter"}:
        quote += "房 间 号为 B402。"
    if case == "separate_unrelated_alias":
        quote += "地点为 B402，房号 B402。"
    if case == "explicit":
        quote = "首场圆桌为 10:35 的图像检索，房间号为 B402。"
    body = quote
    if case == "library_listed":
        body += "预约方式为手机预约。"
    if case in {"listed", "separate_listed"}:
        body += "会场房间号为 B402。"
    if case in {"truncated", "separate_truncated"}:
        body += "x" * 6100
    transport = Fake(page(body.encode(), "text/plain; charset=utf-8"))
    queries = []
    steps = iter([web(topic), web(topic), request_tool("web_fetch", link_id="web-1"), None])

    def search(query):
        queries.append(query)
        return [dict(title=topic, text="页面已更新。", url=OFFICIAL)]

    def draft(packet):
        if separate:
            text = (
                "本页未列出预约方式。每人最多可借 8 本纸质图书。"
                if library
                else "Northbay 研讨会日程的原文写明：首场圆桌于 **10:35** 开始，主题为“图像检索”。"
                "原文没有提供会场房间号。"
            )
            if case == "separate_other_field":
                text = text.replace("会场房间号", "报名方式")
            if case == "separate_no_subject":
                text = text.replace("本页未列出", "未提到")
            gap = {
                "separate_scoped": "所查原文未注明会场房间号。",
                "separate_counter": "原文未注明会场房间号。",
                "separate_unknown": "所查原文未注明会场房间号。",
                "separate_unrelated": "原文未给出会场房间号。",
                "separate_unrelated_counter": "原文未给出会场房间号。",
                "separate_negation": "所查原文并非未注明会场房间号。",
                "separate_extra": "免费且所查原文未注明会场房间号。",
                "separate_other_source": "所查另一页原文未注明会场房间号。",
            }.get(case)
            if gap:
                text = "原文写明的首场圆桌时间是 10:35。" + gap
            return dict(
                text=text,
                partial=not gap,
                citations=[dict(web_id="page-2", quote=quote)],
            )
        fact = quote.rstrip("。").replace("图像检索", "“图像检索”")
        if case == "wrong_time":
            fact = fact.replace("10:35", "13:30")
        if case.startswith("paired_"):
            time = "09:30" if case == "paired_changed" else "10:35"
            fact = f"首场圆桌的时间为 {time}，主题为图像检索" + (
                "，免报名" if case == "paired_added" else ""
            )
        missing = "报名方式" if case == "other_request" else field
        gap = "原文正文未注明" + missing
        if case == "paired_transition":
            gap = "但原文未注明" + field
        if case == "extra_assertion":
            gap = "所有活动免费，" + gap
        return dict(
            text=f"本页未列出{field}，{fact}。" if library else f"原文记载，{fact}；{gap}。",
            citations=[dict(web_id="page-2", quote=quote)],
        )

    def verify(packet):
        if case.startswith("separate_unrelated"):
            return dict(
                answers_question=True,
                **({} if case.endswith("incomplete") else dict(partial=True, answer_basis=[])),
                checks=[
                    dict(claim=0, verdict="supported", sources=[0]),
                    dict(claim=1, verdict="unrelated", sources=[]),
                ],
            )
        if separate:
            assert len(packet["claims"]) == 2
            return dict(
                answers_question=True,
                partial=False,
                checks=[
                    dict(
                        claim=i,
                        verdict="unknown" if case == "separate_unknown" and i else "supported",
                        sources=[0],
                        requires_full_scope=i == int(not library),
                    )
                    for i in range(2)
                ],
                answer_basis=[0, 1],
            )
        assert len(packet["claims"]) == 1
        return dict(
            answers_question=True,
            partial=case == "review_gap",
            checks=[dict(claim=0, verdict="supported", sources=[0], requires_full_scope=True)],
            answer_basis=[0],
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    with chat_client(
        tmp_path, url, script=script, web=search, chat_web_transport=transport
    ) as client:
        mode(client, "public")
        run = submit(client, url, spec("paired", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert not queries
        client.post(
            run + "/tool-response", json=reply(card, "public_terms", (), topic)
        ).raise_for_status()
        state = observed(client, run, "completed")
        output = (
            client.get(run.replace("/runs/activity/", "/activities/"))
            .raise_for_status()
            .json()["output"]
        )
        assert queries == [topic] and transport.sent == [(OFFICIAL, IP)]
        assert script.stages.count("verify") == 1
        assert "13:30" not in output["text"] and "报名方式" not in output["text"]
        if separate:
            assert state.get("reason") == (None if case == "separate_scoped" else "partial")
            assert ("8 本" if library else "10:35") in output["text"]
            assert [ref["quote"] for ref in output["external_sources"]] == [quote]
            if case in {
                "separate",
                "separate_library",
                "separate_scoped",
                "separate_no_subject",
                "separate_unrelated",
                "separate_unrelated_incomplete",
            }:
                assert f"仅凭该页正文无法核实{field}" in output["text"]
                assert "未注明" not in output["text"]
            else:
                assert field not in output["text"]
            return
        if case in {
            "recorded",
            "other_field",
            "review_gap",
            "library",
            "paired_reword",
            "paired_transition",
        }:
            assert state.get("reason") == ("partial" if case == "review_gap" else None)
            assert quote in output["text"] and field in output["text"]
            assert "正文" in output["text"] and "无法核实" in output["text"]
            (ref,) = output["external_sources"]
            assert (ref["kind"], ref["quote"], ref["url"]) == ("page", quote, OFFICIAL)
        else:
            assert state.get("reason") == "unverified_evidence"
            assert field not in output["text"] and not output.get("external_sources")


@pytest.mark.parametrize("pending", [False, True])
def test_verified_summary_cannot_turn_a_prior_number_into_a_current_one(tmp_path, pending):
    url, _ = prepare_chat(tmp_path)
    topic = "服务营今年名额"
    summary = "去年录取 27 人，今年名额" + ("有待公示。" if pending else "为 30 人。")

    def draft(packet):
        return dict(
            text="据搜索摘要，今年名额为 " + ("27" if pending else "30") + " 人。",
            citations=[dict(web_id="web-1", quote=summary)],
        )

    script = ModelScript(
        lambda packet, _: None if packet["tool_results"] else web(topic), answer=draft
    )
    result = dict(title="服务营公告", text=summary, url=OFFICIAL)
    with chat_client(tmp_path, url, script=script, web=lambda q: [result]) as client:
        mode(client, "public")
        run = submit(client, url, spec("quota", f"请公开查询{topic}。"))
        state = observed(client, run, "completed")
        reply = (
            client.get(run.replace("/runs/activity/", "/activities/"))
            .raise_for_status()
            .json()["output"]
        )
        assert not state.get("reason")
        assert "今年名额为 27" not in reply["text"]
        assert ("有待公示" if pending else "今年名额为 30") in reply["text"]
        assert reply["external_sources"][0]["quote"] == summary


@pytest.mark.parametrize(
    "case",
    [
        "repeated",
        "review_gap",
        "aside",
        "joint",
        "inverted",
        "untagged",
        "extra",
        "truncated",
        "another_field",
        "space_fields",
        "summary_aside",
        "summary_gap",
        "disputed",
        "declared_gap",
        "joint_extra",
        "joint_gap",
    ],
)
def test_public_lookup_separates_page_result_from_search_commentary(tmp_path, case):
    url, _ = prepare_chat(tmp_path)
    topic = {"another_field": "青石展会安排和会场", "space_fields": "青石展会时间 地点"}.get(
        case, "BlueRock 青石展会安排"
    )
    title, summary = "青石展会", "安排已更新。"
    quote = "首场讲座为 14:15 的海洋生态。"
    text = quote
    if case in {"extra", "joint_extra"}:
        text += "这场讲座已取消。"
    if case == "truncated":
        text += "续" * 7000
    transport = Fake(page(text.encode(), "text/plain; charset=utf-8"))
    queries = []
    joint = case.startswith("joint") or case == "inverted"
    index = int(case != "inverted")

    def search(query):
        queries.append(query)
        return [dict(title=title, text=summary, url=OFFICIAL)]

    def plan(packet, _):
        if not packet["tool_results"]:
            return web(topic)
        if len(packet["tool_results"]) == 1:
            return request_tool("web_fetch", link_id="web-1")

    def draft(_):
        ref = dict(web_id="page-2", quote=quote)
        if joint:
            citations = [dict(web_id="web-1", quote=summary), ref]
            return dict(
                text="检索摘要显示安排已更新，页面正文写明首场讲座是 14:15 的海洋生态。页面未给出其余场次的安排。",
                citations=citations if index else citations[::-1],
            )
        return dict(
            text="青石展会的首场讲座安排在 14:15，主题为海洋生态。"
            + (
                "摘要只说安排已更新，未列出完整内容。"
                if case.startswith("summary_")
                else "目前检索到的信息中，只有这一条最具体。"
            ),
            citations=[ref],
            partial=case == "declared_gap",
        )

    def verify(packet):
        assert len(packet["claims"]) == 2
        recheck = "仅重做本次核验" in model.systems[-1]
        corrected = recheck and case not in {"repeated", "review_gap", "summary_gap"}
        return dict(
            answers_question=True,
            partial=not (joint or corrected) or case == "joint_gap",
            answer_basis=[0, 1] if joint else [0] if corrected else [],
            checks=[
                dict(claim=0, verdict="supported", sources=[0, 1] if joint else [0]),
                dict(claim=1, verdict="supported", sources=[index], requires_full_scope=True)
                if joint
                else dict(
                    claim=1,
                    verdict="contradicted" if case == "disputed" else "unknown",
                    sources=[],
                    supplemental=case != "untagged"
                    and not (case == "review_gap" and recheck)
                    and (not case.startswith("summary_") or corrected),
                ),
            ],
        )

    model = ModelScript(plan, answer=draft, verify=verify)
    prompt = f"公开搜索词：{topic}，标明出处。"
    with chat_client(
        tmp_path, url, script=model, web=search, chat_web_transport=transport
    ) as client:
        mode(client, "public")
        run = submit(client, url, spec("event", prompt))
        state = observed(client, run, "completed")
        result = output(client, run)
        assert queries == [topic] and transport.sent == [(OFFICIAL, IP)]
        retry = not joint and case not in {"untagged", "disputed"}
        assert model.stages.count("verify") == 1 + int(retry)
        assert "只有这一条" not in result["text"]
        assert "摘要只说" not in result["text"]
        if case in {"aside", "joint", "inverted", "summary_aside"}:
            assert not state.get("reason"), result
            assert "14:15" in result["text"] and "尚未核实" not in result["text"]
            assert any(
                s["quote"] == quote and s["kind"] == "page" and s["url"] == OFFICIAL
                for s in result["external_sources"]
            )
        else:
            assert state.get("reason") == "partial", result


@pytest.mark.parametrize(
    "case",
    [
        "merged_review",
        "separate_review",
        "review_unknown",
        "review_off_topic",
        "summary_conflict",
        "wrong_marker",
        "search_intro",
        "scoped_paraphrase",
        "scope_suffix",
        "summary_then_page",
        "page_then_summary",
        "wrong_page_marker",
        "wrong_summary_marker",
        "both_markers",
        "right_page_marker",
        "extra_tail",
        "front_assertion",
        "other_event",
        "changed_time",
        "changed_topic",
        "extra_inline",
        "extra_narrowed",
        "only_absence",
        "unreviewed",
        "counterevidence",
        "other_request",
        "extra_fact",
        "partial",
        "conflict",
    ],
)
def test_public_lookup_preserves_the_fact_inside_a_scope_claim(tmp_path, case):
    url, _ = prepare_chat(tmp_path)
    topic = "Northbay 研讨会日程"
    event, time, subject = "首场圆桌", "10:35", "图像检索"
    if case == "other_event":
        topic = "山城论坛议程"
        event, time, subject = "闭幕报告", "16:40", "材料科学"
    if case == "other_request":
        topic += "和会场"
    prompt = f"公开搜索词：{topic}，标明出处。"
    quote = f"{event}为 {time} 的{subject}。"
    body = quote + ("该安排已经取消。" if case == "counterevidence" else "")
    transport = Fake(page(body.encode(), "text/plain; charset=utf-8"))
    result = dict(title=topic.removesuffix("日程"), text="日程已更新。", url=OFFICIAL)

    def plan(packet, _):
        if not packet["tool_results"]:
            return web(topic)
        if len(packet["tool_results"]) == 1:
            return request_tool("web_fetch", link_id="web-1")

    intro = case == "search_intro"
    claims = [
        f"{topic}公开页面只有一条明确的日程信息：{event}于 {time} 举行，主题为{subject}。[1]",
        "该页面未列出其余议程或日期。",
    ]
    if intro:
        claims = [
            f"按公开搜索词“{topic}”检索，结果页面显示日程已有更新。",
            f"该页面正文只写明了{event}的时间和主题：{time} 的{subject}。",
            "页面未给出其他场次的安排。",
        ]
    if case == "changed_time":
        claims[0] = claims[0].replace(time, "11:15")
    if case == "changed_topic":
        claims[0] = claims[0].replace(subject, "文档检索")
    if case == "extra_fact":
        claims[1] = "其他场次均免费。"
    if case == "extra_inline":
        claims[0] = claims[0].replace(subject, subject + "并免费入场")
    if case == "extra_narrowed":
        claims[1] = f"所有场次免费，网页原文为「{quote}」"
    if case == "only_absence":
        claims = claims[1:]
    if case in {"merged_review", "summary_conflict"}:
        claims = [
            "检索到的 Northbay 研讨会页面显示「日程已更新」，正文仅注明首场圆桌为 10:35 的图像检索；"
            "其余议程未在所读页面正文中列出，因此无法提供完整日程。"
        ]
        if case == "summary_conflict":
            claims[0] = claims[0].replace("日程已更新", "日程已取消")
    if case == "separate_review":
        claims = [
            "已查到 Northbay 研讨会的部分日程：首场圆桌安排在 10:35，主题为“图像检索”。",
            "所读取页面未列出其余日程。[1]",
        ]
    if case == "wrong_marker":
        claims[0] = claims[0].replace("[1]", "[2]")

    citations = [dict(web_id="page-2", quote=quote)]
    if case in {"scope_suffix", "extra_tail", "front_assertion"}:
        claims = [
            f"公开检索“{topic}”后，页面正文只给出一项安排：{event}将于 {time} 进行{subject}；"
            "其他时段的日程，页面正文未列出。"
        ]
        if case == "extra_tail":
            claims[0] = claims[0].replace("未列出。", "未列出，所有场次均免费。")
        if case == "front_assertion":
            claims[0] = claims[0].replace("其他时段的日程", "其他场次均免费")
    if case in {
        "summary_then_page",
        "page_then_summary",
        "wrong_page_marker",
        "right_page_marker",
        "both_markers",
        "wrong_summary_marker",
    }:
        claims = [
            f"按公开搜索词「{topic}」检索，摘要仅显示日程已更新，未列出具体安排。",
            f"打开对应页面（标题为「{result['title']}」）后，正文只提到{quote[:-1]}，"
            "其余日程项未在该页正文中记载。",
        ]
        citations.insert(0, dict(web_id="web-1", quote=result["text"]))
        if case == "page_then_summary":
            citations.reverse()
        if case == "wrong_page_marker":
            claims[1] += "[1]"
        if case in {"both_markers", "wrong_summary_marker"}:
            claims[0] += "[1]" if case == "both_markers" else "[2]"
        if case in {"right_page_marker", "both_markers", "wrong_summary_marker"}:
            claims[1] += "[2]"

    def draft(_):
        return dict(text="".join(claims), citations=citations)

    positive = {
        "search_intro",
        "scoped_paraphrase",
        "other_event",
        "scope_suffix",
        "summary_then_page",
        "page_then_summary",
        "right_page_marker",
        "both_markers",
        "merged_review",
        "separate_review",
    }
    reduced = case in positive | {
        "review_unknown",
        "review_off_topic",
        "conflict",
        "partial",
        "unreviewed",
    }

    def verify(packet):
        # The new candidate must be verified, never promoted from the original verdict.
        if packet["claims"] == [quote]:
            assert reduced
            assert packet["citation_kinds"] == ["page"]
            assert packet["citations"] == [dict(web_id="page-2", quote=quote)]
            verdict = {"conflict": "contradicted", "review_unknown": "unknown"}.get(
                case, "supported"
            )
            return dict(
                answers_question=case != "review_off_topic",
                partial=case == "partial",
                answer_basis=[0] if case in positive or case == "partial" else [],
                checks=[dict(claim=0, verdict=verdict, sources=[0])],
            )
        assert packet["claims"] == claims
        if case == "merged_review":
            return dict(
                answers_question=False,
                partial=True,
                answer_basis=[],
                checks=[dict(claim=0, verdict="unknown", sources=[0])],
            )
        if case == "separate_review":
            return dict(
                answers_question=True,
                partial=True,
                answer_basis=[],
                checks=[
                    dict(claim=0, verdict="supported", sources=[0]),
                    dict(claim=1, verdict="supported", sources=[0], requires_full_scope=True),
                ],
            )
        if case in {"scope_suffix", "summary_then_page", "page_then_summary"}:
            page_index = int(case == "summary_then_page")
            return dict(
                answers_question=True,
                partial=False,
                answer_basis=[len(claims) - 1],
                checks=[
                    dict(
                        claim=i,
                        verdict="supported",
                        sources=[page_index if i == len(claims) - 1 else 1 - page_index],
                        requires_full_scope=i == len(claims) - 1,
                    )
                    for i in range(len(claims))
                ],
            )
        assert not reduced
        if case in {"wrong_page_marker", "wrong_summary_marker"}:
            return dict(
                answers_question=False,
                partial=True,
                answer_basis=[],
                checks=[dict(claim=i, verdict="unknown", sources=[]) for i in range(len(claims))],
            )
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=list(range(len(claims))),
            checks=[
                dict(claim=i, verdict="supported", sources=[0], requires_full_scope=True)
                for i in range(len(claims))
            ],
        )

    model = ModelScript(plan, answer=draft, verify=verify)
    with chat_client(
        tmp_path, url, script=model, web=lambda q: [result], chat_web_transport=transport
    ) as client:
        mode(client, "public")
        run = submit(client, url, spec("public-fact", prompt))
        state = observed(client, run, "completed")
        reply = output(client, run)
        assert transport.sent == [(OFFICIAL, IP)]
        assert model.stages.count("verify") == 1
        if case not in positive:
            assert state.get("reason"), reply
            assert "免费" not in reply["text"] and "11:15" not in reply["text"]
            return
        assert not state.get("reason"), reply
        assert quote in reply["text"]
        assert not any(s in reply["text"] for s in ("只有", "只写明", "其他场次", "未列出", "更新"))
        (ref,) = reply["external_sources"]
        assert "[2]" not in reply["text"]
        assert (ref["url"], ref["kind"], ref["quote"]) == (OFFICIAL, "page", quote)
        assert not ref["truncated"] and ref["citation_index"] == 0
