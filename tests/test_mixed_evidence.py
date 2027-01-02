"""One real worker combines book and web evidence, with no real provider."""

import json
from contextlib import closing, contextmanager

import pytest
from chat_activity_client import chat_client
from library_fixture import put_selection
from test_activity_runs import observed, submit
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_public_search import PROMPT, mode, web
from test_web_fetch import OFFICIAL, RELATED, Fake, page, redirect

from study_route.activities import tool_scope
from study_route.db import connect
from study_route.materials import editions
from study_route.runtime.gateway import Failure

QUOTE = "Use a connection pool."
SUMMARY = {"title": "FastAPI", "text": QUOTE, "url": OFFICIAL}


def supported(*refs):
    return {
        "answers_question": True,
        "checks": [
            {"claim": i, "verdict": "supported" if refs else "unknown", "sources": refs}
            for i, refs in enumerate(refs)
        ],
    }


@contextmanager
def mixed(root, *, web_first=False, answer=None, verify=None, read=True, book=True):
    pid, lid, _ = setup_library(root)
    with closing(connect(root)) as db, db:
        doc = editions.put(db, root, lid, "pool.pdf", pdf_bytes(*(["Neighbor"] * 41 + [QUOTE])))
    base = "/api/projects/" + pid
    local = (
        [request_tool("read_material_page", material_id=doc.material_id, page=42)] if book else []
    )
    public = [web("FastAPI")]
    if read:
        public.append(request_tool("web_fetch", link_id="web-1"))
    steps = iter((public + local if web_first else local + public) + [None])

    def draft(packet):
        return {
            "text": "网页正文提到连接池。教材也提到连接池。其他未获核实。",
            "citations": [
                {"web_id": "page-2", "quote": QUOTE},
                {"passage_id": packet["passages"][0]["id"], "quote": QUOTE},
                {"web_id": "web-1", "quote": QUOTE},
            ],
        }

    script = ModelScript(
        lambda *_: next(steps),
        answer=answer or draft,
        verify=verify or (lambda p: supported([0], [1], [])),
    )
    transport = Fake(
        redirect(RELATED),
        page(b"<title>Pool</title><p>Use a connection pool.</p><a href='/next'>More</a>"),
    )
    with chat_client(
        root,
        base,
        script=script,
        web=lambda q: [SUMMARY],
        chat_web_transport=transport,
    ) as c:
        mode(c, "public")
        run = submit(
            c, base, spec("compare", PROMPT.split("，把结果保存")[0] + "。", web_requested=True)
        )
        observed(c, run, "completed")
        tid = run.split("/")[-1]
        snap = base.replace("/api/", "/api/v2/") + "/turns/" + tid
        yield c, base, snap, doc, script


def history(c, base):
    return c.get(base + "/chats/private-chat").raise_for_status().json()["messages"][0]


@pytest.mark.parametrize("web_first", [False, True])
def test_mixed_order_and_distinct_refs(tmp_path, web_first):
    with mixed(tmp_path, web_first=web_first) as (c, base, snap, doc, script):
        result = c.get(snap).raise_for_status().json()
        assert result["file_sources"] == []
        (local,) = result["sources"]
        (remote,) = result["external_sources"]
        assert local["version"] == doc.version and local["page"] == 42
        assert local["quote"] == remote["quote"] == QUOTE
        assert local["citation_index"] == 1 and remote["citation_index"] == 0
        assert (
            remote["web_id"] == "page-2" and remote["kind"] == "page" and remote["url"] == RELATED
        )
        assert "其他未获核实" not in result["text"] and "缺少" in result["text"]
        assert (
            script.stages[-2:] == ["decide", "verify"]
            and [ref["quote"] for ref in script.packets[-1]["citations"]] == [QUOTE] * 3
        )
        assert "passage_id" in script.systems[-2] and "web_id" in script.systems[-2]
        assert "page-2" in str(script.packets[-1]) and RELATED not in str(script.packets)
        mode(c, "off")
        message = history(c, base)
        assert message["sources"] == [local] and message["web_sources"] == [remote]
        assert c.get(snap).json() == result
        tid = snap.split("/")[-1]
        assert c.get(base + "/activities/" + tid).json()["output"]["external_sources"] == [remote]
        put_selection(
            c,
            base + "/chat-library-selection/private-chat",
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()
        hidden = c.get(snap).json()
        assert hidden["text"] is None and not hidden["sources"] and not hidden["external_sources"]
        assert not history(c, base)["web_sources"]


@pytest.mark.parametrize(
    "wrong", ["web", "unread", "not_a_passage", "bad_quote", "no_book", "bad_url"]
)
def test_same_text_cannot_replace_missing_book(tmp_path, wrong):
    def answer(p):
        quote = {"web_id": "page-2", "quote": QUOTE}
        if wrong == "unread":
            quote["web_id"] = p["tool_results"][-1]["data"]["links"][0]["id"]
        elif wrong == "not_a_passage":
            quote = {"passage_id": "page-2", "quote": QUOTE}
        elif wrong == "bad_quote":
            quote = {"passage_id": p["passages"][0]["id"], "quote": "Not on page 42"}
        return {
            "text": "教材提到连接池。"
            + ("https://example.org/forged" if wrong == "bad_url" else ""),
            "citations": [quote],
        }

    with mixed(
        tmp_path, answer=answer, book=wrong != "no_book", verify=lambda p: supported([0])
    ) as (c, base, snap, *_):
        result = c.get(snap).json()
        assert result["reason"] in {"unverified_evidence", "missing_evidence"}
        assert not result["sources"] and not result["external_sources"]
        assert "教材提到连接池" not in result["text"] and "forged" not in str(history(c, base))


def test_summary_does_not_claim_body_or_support_textbook(tmp_path):
    def answer(packet):
        return {
            "text": "网页摘要提到连接池。网页正文提到连接池。教材提到连接池。教材也提及复用。官网正文提到连接池。",
            "citations": [
                {"web_id": "web-1", "quote": QUOTE},
                {"passage_id": packet["passages"][0]["id"], "quote": QUOTE},
            ],
        }

    with mixed(
        tmp_path, answer=answer, verify=lambda p: supported([0], [0], [1], [0], [0]), read=False
    ) as (c, base, snap, *_):
        result = c.get(snap).json()
        assert result["external_sources"][0]["kind"] == "summary"
        assert "网页摘要提到连接池" in result["text"] and "教材提到连接池" in result["text"]
        assert "网页正文" not in result["text"] and "复用" not in result["text"]
        assert "官网正文" not in result["text"]


def test_draft_write_and_history_verify_original_receipts(tmp_path):
    with mixed(tmp_path) as (c, base, snap, doc, script):
        from study_route.activities import chat_evidence

        tid = snap.split("/")[-1]
        with closing(connect(tmp_path)) as db, db:
            scope = tool_scope.ToolScope(
                **json.loads(
                    db.execute(
                        "SELECT context FROM runtime_chat_context WHERE turn_id=?", (tid,)
                    ).fetchone()[0]
                )["tool_scope"]
            )
            refs = script.packets[-1]["citations"][:2]
            checked = chat_evidence.verify_refs(db, scope, refs)
            with pytest.raises(Failure):
                chat_evidence.verify_refs(db, scope, [refs[0]])
            assert (
                checked.external_sources[0]["url"] == RELATED
                and checked.sources[0]["version"] == doc.version
            )
            for changed in [
                refs[0] | {"web_id": "link-forged"},
                refs[0] | {"url": OFFICIAL},
                refs[1] | {"page": 41},
                refs[1] | {"version": "wrong"},
            ]:
                with pytest.raises(Failure):
                    chat_evidence.verify_refs(db, scope, [changed])
        mode(c, "off")
        with closing(connect(tmp_path)) as db, db:
            with pytest.raises(Failure):
                chat_evidence.verify_refs(db, scope, refs)
            db.execute(
                "UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.hits[0].url','https://forged.example.org') WHERE step='external.2' AND turn_id=?",
                (tid,),
            )
        assert history(c, base)["text"] is None and not c.get(snap).json()["external_sources"]


def test_public_web_only_uses_page_without_local_obligation(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    base = "/api/projects/" + pid
    steps = iter([request_tool("web_fetch", url=OFFICIAL), None])
    script = ModelScript(
        lambda *_: next(steps),
        answer=lambda p: {
            "text": "正文提及连接池。",
            "citations": [{"web_id": "page-1", "quote": QUOTE}],
        },
    )
    with chat_client(
        tmp_path,
        base,
        script=script,
        chat_web_transport=Fake(page(QUOTE.encode(), "text/plain")),
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("read", "请阅读 " + OFFICIAL))
        observed(c, run, "completed")
        msg = history(c, base)
        assert msg["web_sources"][0]["kind"] == "page" and not msg["sources"]
        assert script.stages == ["decide", "decide", "verify"]


def test_no_website_facts_after_page_failure(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    base = "/api/projects/" + pid
    steps = iter([request_tool("web_fetch", url=OFFICIAL), None])
    script = ModelScript(
        lambda *_: next(steps), answer=lambda p: {"text": "我已核对网页正文。", "citations": []}
    )
    with chat_client(
        tmp_path,
        base,
        script=script,
        chat_web_transport=Fake(page(b"", "text/plain")),
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("failed-page", "请阅读 " + OFFICIAL))
        observed(c, run, "completed")
        msg = history(c, base)
        assert msg["reason"] == "web_search_unavailable" and "我已核对" not in msg["text"]
        assert not msg["web_sources"]


def test_cannot_swap_sources_in_history_projection(tmp_path):
    with mixed(tmp_path) as (c, base, snap, *_):
        tid = snap.split("/")[-1]
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE activity_runs SET output=json_set(output,'$.external_sources[0].url','https://forged.example.org') WHERE id=?",
                (tid,),
            )
        assert not history(c, base)["web_sources"]
        assert c.get(snap).json()["external_sources"][0]["url"] == RELATED


def test_discarding_first_claim_keeps_original_citation_numbers(tmp_path):
    def draft(packet):
        return {
            "text": "无关内容。教材建议使用连接池。全文也有同样建议。",
            "citations": [
                {"web_id": "web-1", "quote": QUOTE},
                {"passage_id": packet["passages"][0]["id"], "quote": QUOTE},
                {"web_id": "page-2", "quote": QUOTE},
            ],
        }

    with mixed(tmp_path, answer=draft, verify=lambda p: supported([], [1], [2])) as (
        c,
        base,
        snap,
        *_,
    ):
        msg = history(c, base)
        assert (
            msg["sources"][0]["citation_index"] == 1
            and msg["web_sources"][0]["citation_index"] == 2
        )
        assert msg["web_sources"][0]["kind"] == "page" and "无关内容" not in msg["text"]


def test_saved_mixed_sources_survive_search_route_change_but_not_recipient_revocation(tmp_path):
    from dataclasses import replace

    from fastapi.testclient import TestClient
    from test_chat_tool_planning import counting_gateway
    from test_runtime_kernel import BASE

    from study_route.app import create_app

    with mixed(tmp_path) as (c, base, snap, _, script):
        original = c.get(snap).json()
        assert original["sources"] and original["external_sources"]
        previous = c.get(base + "/chat-recipient").json()
    script.packets.clear()
    # Search provider removed. The same private receiver can still read the local result.
    with chat_client(tmp_path, base, script=script) as c:
        assert c.get(snap).json() == original
        assert history(c, base)["web_sources"] == original["external_sources"]
        assert history(c, base)["sources"] == original["sources"]
    pid = base.rsplit("/", 1)[-1]
    gate = counting_gateway(pid, [], script, {})
    changed = replace(gate, model=replace(gate.model, base_url="http://127.0.0.1:9999/v1"))
    with TestClient(
        create_app(
            tmp_path,
            runtime_v2=True,
            chat_gateway=changed,
            research_sources={},
        ),
        base_url=BASE,
    ) as c:
        now = c.get(base + "/chat-recipient").json()
        assert not now["enabled"] and now["revision"] != previous["revision"]
        for regrant in (False, True):
            if regrant:
                c.put(
                    base + "/chat-recipient", json={"enabled": True, "revision": now["revision"]}
                ).raise_for_status()
            assert c.get(snap).json()["text"] is None and not c.get(snap).json()["external_sources"]
            assert history(c, base)["text"] is None and not history(c, base)["web_sources"]
    assert not script.packets


@pytest.mark.parametrize("source", ["attachment", "import", "library"])
def test_failed_page_does_not_authorize_web_prose_or_links_beside_private_results(tmp_path, source):
    pid, _, _ = setup_library(tmp_path)
    base = "/api/projects/" + pid
    steps = iter(
        ([request_tool("search_materials", query="quartzsignal")] if source == "library" else [])
        + [
            request_tool("web_fetch", url=OFFICIAL),
            None,
        ]
    )

    def answer(packet):
        quotes = []
        if source == "library":
            quotes = [{"passage_id": packet["passages"][0]["id"], "quote": "REV-TEXT"}]
        return {
            "text": "文件中有 REV-TEXT。我已核对网页正文。官网正文提到连接池。https://forged.example.org/lie",
            "citations": quotes,
        }

    script = ModelScript(lambda *_: next(steps), answer=answer)
    with chat_client(
        tmp_path,
        base,
        script=script,
        private=True,
        chat_web_transport=Fake(page(b"", "text/plain")),
    ) as c:
        mode(c, "public")
        body = {}
        if source == "attachment":
            aid = (
                c.post(
                    base + "/attachments?session_id=private-chat",
                    files={"file": ("notes.txt", b"REV-TEXT")},
                )
                .raise_for_status()
                .json()["id"]
            )
            body["attachment_ids"] = [aid]
        if source == "import":
            body["import_id"] = (
                c.post(base + "/organizer/imports", json={"source": "test", "text": "REV-TEXT"})
                .raise_for_status()
                .json()["id"]
            )
        run = submit(c, base, spec("failed-page-mixed", "请阅读 " + OFFICIAL, **body))
        observed(c, run, "completed")
        msg = history(c, base)
        assert "REV-TEXT" in msg["text"] and not msg["web_sources"]
        assert "我已核对网页正文" not in msg["text"] and "forged" not in msg["text"]
        assert "官网正文" not in msg["text"]
        assert "未能取得" in msg["text"]
        assert bool(msg["sources"]) == (source == "library")


def test_internet_topic_is_not_an_attribution_to_a_website(tmp_path):
    pid, lid, _ = setup_library(tmp_path)
    base = "/api/projects/" + pid
    quote = "互联网采用分组交换。网站可以包含多个网页。"
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "网络教材.txt", quote.encode())
    steps = iter(
        [
            request_tool("read_material_page", material_id=doc.material_id, page=1),
            None,
        ]
    )
    script = ModelScript(
        lambda *_: next(steps),
        answer=lambda packet: {
            "text": quote + "我已联网搜索。根据官网，结论属实。",
            "citations": [{"passage_id": packet["passages"][0]["id"], "quote": quote}],
        },
    )
    with chat_client(tmp_path, base, script=script) as c:
        run = submit(c, base, spec("offline", "根据教材说明计算机网络原理", web_requested=False))
        observed(c, run, "completed")
        msg = history(c, base)
        assert all(
            sentence in msg["text"]
            for sentence in ("互联网采用分组交换。", "网站可以包含多个网页。")
        )
        assert "已联网" not in msg["text"] and "根据官网" not in msg["text"]
        assert not msg["web_sources"] and msg["sources"][0]["quote"] == quote


def test_native_answer_examples_fit_real_windows_before_and_during_repair(tmp_path):
    from native_chat import NativeResponder
    from test_agent_loop import call, facts
    from test_group_execution import batch
    from test_workspace_files import base, seed

    from study_route.activities.chat_evidence import in_window
    from study_route.activities.chat_turn import _NativeDraft

    pid, _, doc = setup_library(tmp_path)
    fid = seed(tmp_path, pid, "note.md", "甲乙丙")

    def decide(packet):
        results = packet["tool_results"]
        if not results:
            return batch(
                call("book", "read_material_page", material_id=doc.material_id, page=1),
                call("file", "read_file", file_id=fid, version=1, offset=1),
                call("query", "search_web_summaries", query="FastAPI"),
            )
        if len(results) == 3:
            return call("page", "web_fetch", link_id=results[-1]["data"]["hits"][0]["id"])
        passage = packet["passages"][0]
        local = dict(passage_id=passage["id"], quote=passage["text"])
        if len(script.requests) == 3:
            return dict(text="PRIVATE", citations=[local | dict(version=1)])
        file, summary, page_data = (r["data"] for r in results[1:])
        return dict(
            text=passage["text"],
            citations=[
                local,
                dict(web_id=summary["hits"][0]["id"], quote=QUOTE),
                dict(web_id=page_data["id"], quote="Connection pool"),
                dict(file_id=file["file_id"], version=file["version"], offset=2, quote="丙"),
            ],
        )

    script = NativeResponder(decide)
    with chat_client(
        tmp_path, base(pid), script=script, web=lambda _: [SUMMARY], chat_web_transport=Fake(page())
    ) as c:
        mode(c, "public")
        prompt = PROMPT.split("，把结果保存")[0] + "。"
        run = submit(c, base(pid), spec("format", prompt, web_requested=True))
        observed(c, run, "completed")
    _, _, normal, repair, verify = script.requests
    assert "tools" not in repair and "PRIVATE" not in str(repair)
    assert not any(
        t["function"]["name"] in repair["messages"][0]["content"] for t in normal["tools"]
    )
    assert facts(normal) == facts(repair)
    sources = facts(verify)["citations"]
    assert len(sources) == 4 and in_window(facts(repair), sources)
    for request in (normal, repair):
        instructions = request["messages"][0]["content"]
        samples = [
            line
            for line in instructions.splitlines()
            if line.startswith("{") and '"citations"' in line
        ]
        assert len(samples) == 1, "missing a complete JSON answer example"
        example = _NativeDraft.model_validate_json(samples[0])
        assert len(example.citations) == 3
        assert {frozenset(c.model_dump()) for c in example.citations} == {
            frozenset(c) for c in sources
        }
        assert all(key in instructions for key in ("passages[].id", "data.hits[].id", "data.id"))
