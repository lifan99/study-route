"""Native public topics, consent and provider traffic through ordinary chat."""

import json
from contextlib import closing
from threading import Event

import pytest
from chat_activity_client import chat_client, continue_after_restart, prepare_chat
from test_activity_runs import observed, submit
from test_chat_read_tools import request_tool
from test_chat_tool_planning import HIT, WEB_PROMPT, WEB_QUERY, ModelScript, set_web
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_tool_waits import reply

from study_route.activities import chat_web, research
from study_route.db import connect

SETTINGS = "/api/chat-settings"
PROMPT = "对照我选的教材和 FastAPI 官方文档，看看两边关于数据库连接的建议有什么差别。附上出处，把结果保存为工作区里的《连接管理.md》。"


def mode(api, name):
    revision = api.get(SETTINGS).raise_for_status().json()["revision"]
    return (
        api.put(SETTINGS, json={"web_mode": name, "revision": revision}).raise_for_status().json()
    )


def web(query):
    return request_tool("search_web_summaries", query=query)


def test_legacy_and_extended_grants(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    base = "/api/projects/" + pid
    with closing(connect(tmp_path)) as db, db:
        # Restore the pre-upgrade table, with a persisted boolean grant.
        db.execute("DROP TABLE chat_web_settings")
        db.execute(
            "CREATE TABLE chat_web_settings(singleton INTEGER PRIMARY KEY, enabled INTEGER NOT NULL, revision INTEGER NOT NULL)"
        )
        db.execute("INSERT INTO chat_web_settings VALUES(1,1,7)")
    sent = []
    script = ModelScript(lambda p, _: None if p["tool_results"] else web(WEB_QUERY))
    with chat_client(tmp_path, base, script=script, web=lambda q: sent.append(q) or [HIT]) as c:
        old = c.get(SETTINGS).raise_for_status().json()
        assert old["revision"] == 7 and old["web_mode"] == "summary"
        assert old["web_search_available"] and type(old["web_fetch_available"]) is bool
        mixed = spec("mixed", PROMPT, web_requested=True)
        assert c.post(base + "/runs/activity", json=mixed).status_code == 403
        run = submit(c, base, spec("old", WEB_PROMPT, tools=["web"]))
        observed(c, run, "completed")
        assert sent == [WEB_QUERY]
        history = base + "/chats/private-chat"
        sources = c.get(history).raise_for_status().json()["messages"][-1]["web_sources"]
        assert sources and script.stages == ["decide", "decide", "verify"]
        for invalid in (
            {},
            {"web_mode": "extended"},
            {"web_mode": None},
            {"web_mode": "public", "web_search_enabled": False},
        ):
            assert c.put(SETTINGS, json={"revision": 7, **invalid}).status_code == 422
        assert mode(c, "public")["revision"] == 8
        assert c.put(SETTINGS, json={"revision": 7, "web_mode": "public"}).status_code == 409
        assert mode(c, "public")["revision"] == 8
        assert set_web(c, False)["web_mode"] == "off"
        assert c.get(history).raise_for_status().json()["messages"][-1]["web_sources"] == sources
        assert set_web(c, True)["web_mode"] == "summary"
        assert mode(c, "public")["revision"] == 11
    with chat_client(tmp_path, base, script=script, web=lambda q: []) as c:
        assert c.get(SETTINGS).json()["web_mode"] == "public"


def test_search_correction_needs_visible_and_still_authorized_input():
    from study_route.tools.catalog import PublicSources

    question = dict(
        tool="ask_user",
        slot="interaction.1",
        status="ok",
        data=dict(
            questions=[chat_web.public_question()],
            answers=[dict(question_id="public_terms", text="FastAPI")],
        ),
    )
    packet = dict(public_web=True, prompt="请查官网。", tool_results=[question])
    terms = PublicSources(("FastAPI",))
    assert chat_web.can_correct_search(packet, terms, fetch=False)
    assert not chat_web.can_correct_search(packet, PublicSources(), fetch=True)
    assert not chat_web.can_correct_search(packet | {"public_web": False}, terms, fetch=True)
    assert not chat_web.can_correct_search(packet | {"tool_results": []}, terms, fetch=True)
    hit = dict(
        tool="search_web_summaries",
        slot="external.1",
        status="found",
        data={"hits": [{"id": "web-1"}]},
    )
    packet["tool_results"].append(hit)
    sources = PublicSources(terms.terms, {"web-1": "https://docs.example.org/start"})
    assert chat_web.can_correct_search(packet, sources, fetch=True)
    assert not chat_web.can_correct_search(packet, sources, fetch=False)
    assert not chat_web.can_correct_search(packet, terms, fetch=True)
    hit["data"] = {}  # Context trimming removed the link, even though its receipt survives.
    assert not chat_web.can_correct_search(packet, sources, fetch=True)


def test_only_verified_public_terms(tmp_path, monkeypatch):
    pid, _, doc = setup_library(tmp_path)
    base = "/api/projects/" + pid
    requests = []

    def fetch(url, params, *, method):
        requests.append((url, params, method))
        return json.dumps(
            {
                "results": [
                    {
                        "title": "SQLAlchemy documentation",
                        "url": "https://docs.example.org/intro",
                        "content": "Use a SQLAlchemy pool.",
                    }
                ]
            }
        ).encode()

    monkeypatch.setattr(research, "_fetch", fetch)
    steps = iter(
        [
            request_tool("search_materials", query="quartzsignal"),
            web("FastAPI"),
            web("SQLAlchemy"),
            None,
        ]
    )
    script = ModelScript(lambda *_: next(steps))
    with chat_client(
        tmp_path,
        base,
        script=script,
        web=research.Searxng("http://localhost:8088"),
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("mixed", PROMPT, web_requested=True))
        observed(c, run, "completed")
        assert [r[1]["q"] for r in requests] == ["FastAPI", "SQLAlchemy"]
        assert all(
            r == ("http://localhost:8088/search", {"q": r[1]["q"], "format": "json"}, "POST")
            for r in requests
        )
        assert "REV-TEXT" in str(script.packets[1])
        assert all(
            secret not in str(requests)
            for secret in ("REV-TEXT", "quartzsignal", "private33.txt", doc.material_id)
        )
        hits = [
            item["data"]["hits"][0]
            for item in script.packets[3]["tool_results"]
            if item["slot"].startswith("external.")
        ]
        assert hits[0]["id"] != hits[1]["id"] and "SQLAlchemy" in hits[0]["title"]
        assert "一旦本轮已有本地资料义务" not in script.systems[0]
        assert "https://docs.example.org" not in str(script.packets)


@pytest.mark.parametrize(
    "query,prompt,public,expected",
    [
        ("FastAPI", PROMPT, (), True),
        ("FastAPI 官方文档", PROMPT, (), True),
        ("连接管理.md", PROMPT, (), False),
        ("FastAPI.pdf", "请搜索 FastAPI.pdf", (), False),
        ("FastAPI", "请搜索 FastAPI.pdf", (), False),
        ("FastAPI", "请公开搜索 FastAPI", (), True),
        ("FastAPI", "请在网上搜索 FastAPI", (), True),
        ("FastAPI", "Please search the web for FastAPI.", (), True),
        ("FastAPI", "请查阅 FastAPI 官方文档", (), True),
        ("FastAPI 官方文档", "请查阅 FastAPI 官方文档，附上出处。", (), True),
        ("FastAPI 官方文档", "请查阅 FastAPI 官方文档，限定在附件里", (), False),
        ("FastAPI", "请搜索 FastAPI 官网页面.txt", (), False),
        ("FastAPI", "请搜索 FastAPI 官网，附上出处，限定在附件里", (), False),
        ("FastAPI", "请在附件中搜索 FastAPI 官网", (), False),
        ("FastAPI", "阅读 FastAPI.pdf 后搜索其他主题", (), False),
        ("FastAPI", "查找 MyFastAPI", (), False),
        ("FastAPI", "查找 My_FastAPI", (), False),
        ("FastAPI", "查找 FastAPI，密码是123456", (), False),
        ("FastAPI", "不要搜索 FastAPI", (), False),
        ("FastAPI", "请总结 FastAPI", (), False),
        ("FastAPI", "FastAPI", (), False),
        ("XYZ", "请对比 XYZ 和官网", (), False),
        ("SQLAlchemy", PROMPT, ("SQLAlchemy",), True),
        ("SQLAlchemy", PROMPT, ("See SQLAlchemy online.",), True),
        ("SQLAlchemy", PROMPT, ("private token: SQLAlchemy",), False),
        ("SQLAlchemy", PROMPT, ("A_SQLAlchemy",), False),
        ("SQLAlchemy FastAPI", PROMPT, ("SQLAlchemy",), False),
        ("sk-abcdefghijk", PROMPT, ("sk-abcdefghijk",), False),
    ],
)
def test_public_query_must_have_one_complete_public_origin(query, prompt, public, expected):
    assert chat_web.public_query(query, prompt, public) == (query if expected else None)


def test_private_only_clue_waits_for_public_phrase_and_replays_without_resend(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    base = "/api/projects/" + pid
    sent = []
    steps = iter(
        [
            web("quartzsignal"),
            web("FastAPI"),
            request_tool("ask_user", questions=[{"question_id": "other", "text": "还有要求吗？"}]),
            None,
        ]
    )
    script = ModelScript(lambda *_: next(steps))

    def provider(q):
        sent.append(q)
        return [HIT]

    with chat_client(tmp_path, base, script=script, web=provider) as c:
        mode(c, "public")
        run = submit(c, base, spec("private", "查询教材里的第一个术语"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert (
            not sent and "公开" in card["questions"][0]["text"] and "quartzsignal" not in str(card)
        )
        c.post(
            run + "/tool-response", json=reply(card, "public_terms", (), "FastAPI")
        ).raise_for_status()
        next_card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert sent == ["FastAPI"]
    with chat_client(tmp_path, base, script=script, web=provider) as c:
        continue_after_restart(c, base, run=run)
        c.post(
            run + "/tool-response", json=reply(next_card, "other", (), "没有")
        ).raise_for_status()
        observed(c, run, "completed")
        assert sent == ["FastAPI"]


def test_off_then_on_drops_inflight_results(tmp_path):
    base, _ = prepare_chat(tmp_path)
    started, release = Event(), Event()
    sent = []

    def provider(q):
        sent.append(q)
        started.set()
        assert release.wait(10)
        return [HIT]

    script = ModelScript(lambda *_: web("FastAPI"))
    with chat_client(tmp_path, base, script=script, web=provider) as c:
        mode(c, "public")
        run = submit(c, base, spec("revoke", PROMPT))
        try:
            assert started.wait(5)
            set_web(c, False)
            mode(c, "public")
        finally:
            release.set()
        observed(c, run, "interrupted")
        assert sent == ["FastAPI"] and script.stages == ["decide"]
        assert not c.get(base + "/chats/private-chat").json()["messages"][-1]["web_sources"]
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT checkpoint FROM runtime_calls WHERE step='external.1'"
                ).fetchone()[0]
                is None
            )


def test_model_saw_private_context_but_cannot_send_any_of_it(tmp_path):
    from test_chat_read_tools import Directory, definition

    from study_route.tools import ToolResult

    def read_private(bound, execution):
        saved = execution.read_tool(
            bound.slot, lambda *_: {"refs": [], "information": {"text": "FileMarker"}}
        )
        return ToolResult("read", information=saved["information"])

    base, _ = prepare_chat(tmp_path)
    finish = None
    steps = iter([finish, request_tool("private_fixture"), web("FastAPI"), web("FileMarker")])
    script = ModelScript(lambda *_: next(steps))
    sent = []
    with chat_client(
        tmp_path,
        base,
        script=script,
        private=True,
        web=lambda q: sent.append(q) or [HIT],
        chat_tool_definitions=(
            definition("private_fixture", Directory, read_private, "查看工作区文件"),
        ),
    ) as c:
        aid = (
            c.post(
                base + "/attachments?session_id=private-chat",
                files={"file": ("notes.txt", b"AttachmentMarker")},
            )
            .raise_for_status()
            .json()["id"]
        )
        c.post(
            base + "/organizer/memories",
            json={"source": "fixture", "text": "MemoryMarker", "enabled": True},
        ).raise_for_status()
        first = submit(c, base, spec("old", "HistoryMarker", attachment_ids=[aid]))
        observed(c, first, "completed")
        mode(c, "public")
        run = submit(c, base, spec("mixed", PROMPT, web_requested=True, attachment_ids=[aid]))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert "公开" in card["questions"][0]["text"]
        markers = ("FileMarker", "AttachmentMarker", "HistoryMarker", "MemoryMarker")
        assert all(marker in str(script.packets[-1]) for marker in markers)
        assert sent == ["FastAPI"]
        c.post(run + "/cancel").raise_for_status()


def test_revoked_web_preview_cannot_be_committed(tmp_path):
    from test_tool_effects import choice, propose, setup, writes

    base, options = setup(tmp_path, web("FastAPI"), propose())
    with chat_client(tmp_path, base, web=lambda q: [HIT], **options) as c:
        mode(c, "public")
        run = submit(c, base, spec("write", "公开搜索 FastAPI"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        set_web(c, False)
        mode(c, "public")
        assert not c.get(run).json()["chat_runtime"].get("pending")
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409
        assert not writes(tmp_path)


@pytest.mark.parametrize(
    "query,prompt",
    [
        ("FastAPI，我的代号是Quokka", "请搜索 FastAPI，我的代号是Quokka。"),
        ("Quokka 和 FastAPI", "我的代号是 Quokka 和 FastAPI 官方文档有什么关系"),
        ("Alice", "请搜索 Alice 的身份证明"),
        ("ABC", "请翻译这句命令，搜索 ABC"),
        ("FastAPI", "请不要联网搜索 FastAPI"),
    ],
)
def test_unrelated_private_prompt_slices_are_not_public_topics(query, prompt):
    assert chat_web.public_query(query, prompt, ()) is None


@pytest.mark.parametrize(
    "prompt",
    [
        "请在附件里搜索 Quokka 并告诉我出现次数",
        "请在附件里搜索 Quokka 官方文档",
        "请搜索 Quokka 官方文档在附件中出现的次数",
        "请阅读 Quokka 官方文档.pdf",
        "请阅读 Quokka 官方文档，限定在附件里",
        "请查阅 Quokka 官网，数一数原文中有几次",
        "请公开搜索 Quokka，限定在附件里",
        "在资料库中检索 Quokka",
        "请解释这句话的含义，公开搜索 Quokka",
        "教材里写着“公开搜索 Quokka”，含义是什么？",
        "搜索 Quokka",
        "Search for Quokka in my notes",
    ],
)
def test_local_or_unclear_search_waits_before_public_send(tmp_path, prompt):
    base, _ = prepare_chat(tmp_path)
    sent = []
    steps = iter([web("Quokka"), web("FastAPI"), None])
    script = ModelScript(lambda *_: next(steps))
    with chat_client(
        tmp_path,
        base,
        script=script,
        private=True,
        web=lambda q: sent.append(q) or [HIT],
    ) as c:
        aid = (
            c.post(
                base + "/attachments?session_id=private-chat",
                files={"file": ("notes.txt", b"Quokka in private notes.")},
            )
            .raise_for_status()
            .json()["id"]
        )
        mode(c, "public")
        run = submit(c, base, spec("local", prompt, attachment_ids=[aid]))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert sent == []
        assert "Quokka" not in str(card)
        assert card["questions"][0]["question_id"] == "public_terms"
        c.post(
            run + "/tool-response", json=reply(card, "public_terms", (), "FastAPI")
        ).raise_for_status()
        observed(c, run, "completed")
        assert sent == ["FastAPI"]


def test_optional_summary_with_pinned_scope_can_continue_after_private_material(tmp_path):
    from test_chat_tool_planning import setup

    pid, doc, _ = setup(tmp_path)
    url = "/api/projects/" + pid
    queries = []
    model = ModelScript(lambda *_: None)
    with chat_client(
        tmp_path, url, [doc["id"]], script=model, web=lambda q: queries.append(q)
    ) as c:
        mode(c, "summary")
        first = spec(
            "private",
            "先记住这节课",
            tools=["materials"],
            material_ids=[doc["id"]],
            editions={doc["id"]: doc["version"]},
        )
        observed(c, submit(c, url, first), "completed")
        current = c.get(url + "/chat-recipient").raise_for_status().json()
        selection = dict(mode="none", library_ids=[], memory=True, web_requested=True)
        following = spec(
            "new-topic",
            "再给我讲一个新的故事",
            tools=["materials"],
            selection=selection,
            recipient_revision=current["revision"],
        )
        # An explicit web request still cannot use summary search with private history.
        denied = c.post(url + "/runs/activity", json=following)
        assert denied.status_code == 403 and "不允许网页检索" in denied.json()["detail"]
        following["auto_summary"] = True
        following["request_id"] = "ordinary"
        turn = submit(c, url, following)
        observed(c, turn, "completed")
        assert queries == []
        assert all(
            tool["function"]["name"] not in {"search_web_summaries", "web_fetch"}
            for tool in model.requests[-1].get("tools", [])
        )


@pytest.mark.parametrize("setting", ["summary", "public", "off"])
@pytest.mark.parametrize("pinned", [False, True])
def test_automatic_summary_never_expands_after_a_settings_change(tmp_path, setting, pinned):
    from test_chat_tool_planning import setup

    pid, _, _ = setup(tmp_path)
    url = "/api/projects/" + pid
    sent = []
    eligible = setting == "summary"
    model = ModelScript(lambda p, _: web(WEB_QUERY) if eligible and not p["tool_results"] else None)
    with chat_client(tmp_path, url, script=model, web=lambda q: sent.append(q) or [HIT]) as c:
        mode(c, "summary")
        body = spec("limited", WEB_PROMPT, tools=["materials"], auto_summary=True)
        if pinned:
            body["selection"] = dict(mode="none", memory=True, web_requested=True)
            body["recipient_revision"] = c.get(url + "/chat-recipient").json()["revision"]
        if not eligible:
            mode(c, setting)
        observed(c, submit(c, url, body), "completed")
        tools = {
            tool["function"]["name"]
            for packet in model.requests
            for tool in packet.get("tools", [])
        }
        assert ("search_web_summaries" in tools) == eligible
        assert "web_fetch" not in tools
        assert sent == ([WEB_QUERY] if eligible else [])
        history = c.get(url + "/chats/private-chat").raise_for_status().json()
        assert bool(history["messages"][-1]["web_sources"]) == eligible
        # A retry under the same ID must not remove the ceiling.
        del body["auto_summary"]
        assert c.post(url + "/runs/activity", json=body).status_code == 409


@pytest.mark.parametrize(
    "conflict",
    [
        {"activity": "book"},
        {"tools": ["web"]},
        {"web_requested": True},
        {"web_requested": False},
        {"selection": {"mode": "selected", "library_ids": ["a"], "web_requested": True}},
        {"selection": {"mode": "none", "web_requested": False}},
        {"auto_summary": 1},
    ],
)
def test_automatic_summary_does_not_override_an_explicit_choice(conflict):
    from pydantic import ValidationError

    from study_route.activities.jobs import Request

    body = spec("conflict", WEB_PROMPT, auto_summary=True)
    with pytest.raises(ValidationError):
        Request.model_validate({**body, **conflict})
