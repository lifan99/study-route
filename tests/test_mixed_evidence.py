"""One real worker combines book and web evidence, with no real provider."""

import json
from contextlib import closing, contextmanager

import pytest
from chat_activity_client import chat_client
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
    steps = iter(
        (public + local if web_first else local + public)
        + [{"action": "answer", "source_required": True}]
    )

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
        chat_tool_protocol=3,
        chat_web_transport=transport,
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("compare", PROMPT, web_requested=True))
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
            script.stages[-2:] == ["answer", "verify"]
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
        c.put(
            base + "/chat-library-selection/private-chat", json={"mode": "none", "library_ids": []}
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
            "text": "网页摘要提到连接池。网页正文提到连接池。教材提到连接池。教材也提及复用。",
            "citations": [
                {"web_id": "web-1", "quote": QUOTE},
                {"passage_id": packet["passages"][0]["id"], "quote": QUOTE},
            ],
        }

    with mixed(
        tmp_path, answer=answer, verify=lambda p: supported([0], [0], [1], [0]), read=False
    ) as (c, base, snap, *_):
        result = c.get(snap).json()
        assert result["external_sources"][0]["kind"] == "summary"
        assert "网页摘要提到连接池" in result["text"] and "教材提到连接池" in result["text"]
        assert "网页正文" not in result["text"] and "复用" not in result["text"]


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
    steps = iter(
        [request_tool("web_fetch", url=OFFICIAL), {"action": "answer", "source_required": False}]
    )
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
        chat_tool_protocol=3,
        chat_web_transport=Fake(page(QUOTE.encode(), "text/plain")),
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("read", "请阅读 " + OFFICIAL))
        observed(c, run, "completed")
        msg = history(c, base)
        assert msg["web_sources"][0]["kind"] == "page" and not msg["sources"]
        assert script.stages == ["plan", "plan", "answer", "verify"]


def test_no_website_facts_after_page_failure(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    base = "/api/projects/" + pid
    steps = iter(
        [request_tool("web_fetch", url=OFFICIAL), {"action": "answer", "source_required": False}]
    )
    script = ModelScript(
        lambda *_: next(steps), answer=lambda p: {"text": "我已核对网页正文。", "citations": []}
    )
    with chat_client(
        tmp_path,
        base,
        script=script,
        chat_tool_protocol=3,
        chat_web_transport=Fake(page(b"", "text/plain")),
    ) as c:
        mode(c, "public")
        run = submit(c, base, spec("failed-page", "请阅读 " + OFFICIAL))
        observed(c, run, "completed")
        msg = history(c, base)
        assert msg["reason"] == "missing_evidence" and "我已核对" not in msg["text"]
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
