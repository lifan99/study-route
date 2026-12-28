"""Unmodified chat worker and disposable data. Only model and web traffic are scripted."""

import os
import socket
import sys
from contextlib import closing
from pathlib import Path

import uvicorn
from fastapi.responses import JSONResponse
from native_chat import NativeResponder
from test_agent_loop import call
from test_chat_tool_planning import counting_gateway
from test_materials import pdf_bytes
from test_mixed_evidence import supported
from test_native_protocol import choice
from test_public_search import PROMPT
from test_tool_waits import ask
from test_web_fetch import OFFICIAL, Fake, page

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import editions
from study_route.source_library import catalog

BOOK = "Reuse connections in a pool."
BODY = "Use one session per request."
RESULT = "教材建议复用连接池中的连接。官网正文建议每个请求使用一个会话。"
CONFLICT = "对照我选的教材和 FastAPI 官方文档，附上出处，保存为《连接管理.md》。"
FAILED = "保存为《回执.md》。"
REVOKE = "请公开搜索 FastAPI"
NAME = "连接管理.md"
SUMMARY = {"title": "FastAPI", "url": OFFICIAL, "text": "Guide to database sessions."}
RECHECK = "我记不清速度的定义了，确认一下它包含什么？"
FOLLOWUP = "还是有点抽象，能再简单一点吗？"
LESSON = "我总把速度和速率弄混，帮我讲讲转弯的情况，再举个骑车的例子。把重点存到《物理复习.md》。"
FACT = "速度既有大小，也有方向。"
EXPLANATION = "转弯时，哪怕速率保持不变，方向变了，速度也就变了。"
EXAMPLE = "想象你匀速骑车绕过操场弯道，车把朝向一直在变，速度的方向也在变。"


def seed(root):
    create_app(root, research_sources={})
    with closing(connect(root)) as db, db:
        pid = catalog.home(db)
        lid = catalog.create(db, "数据库教材")
        pdf = pdf_bytes(*(["Neighbor page"] * 41 + [BOOK]))
        doc = editions.put(db, root, lid, "database.pdf", pdf)
    return pid, lid, doc


def seed_lesson(root):
    """The browser lesson has a separate library. Ordinary API tests need only the book."""
    with closing(connect(root)) as db, db:
        lesson = catalog.create(db, "物理课")
        path = Path(__file__).resolve().parents[2] / "examples/materials/速度与方向.pdf"
        return editions.put(db, root, lesson, path.name, path.read_bytes())


def pages():
    first = page(
        b"<title>FastAPI</title><p>Use one session per request.</p><a href='/related'>Sessions</a>"
    )
    next_page = page(b"<title>FastAPI Sessions</title><p>Use one session per request.</p>")
    return Fake(first, next_page, first)


def refs(packet):
    last_page = next(
        item["data"] for item in reversed(packet["tool_results"]) if item["tool"] == "web_fetch"
    )
    return [
        {"passage_id": packet["passages"][0]["id"], "quote": BOOK},
        {"web_id": last_page["id"], "quote": BODY},
    ]


def lesson(packet):
    assert packet["delivery"]["basis"] == "materials_only"
    assert not packet["public_web"] and not packet["memories"]
    assert not {"search_web_summaries", "read_memory"} & {t["name"] for t in packet["tools"]}
    if not packet["passages"]:
        return call("find", "search_materials", query="转弯时的速度")
    passage = next(p for p in packet["passages"] if FACT in p["text"])
    citations = [dict(passage_id=passage["id"], quote=FACT)]
    if not any(r["tool"] == "write_file" for r in packet["tool_results"]):
        return call(
            "save",
            "write_file",
            operation="create",
            path="物理复习.md",
            content="# 转弯时的速度\n- 速度既有大小，也有方向[1]。",
            citations=citations,
        )
    return dict(text="\n".join([FACT, EXPLANATION, EXAMPLE]), citations=citations)


def plan(packet):
    prompt = packet["prompt"]
    previous = packet["tool_results"]
    if prompt == FOLLOWUP:
        assert packet["current"] == FOLLOWUP
        assert packet["history"] == [{"prompt": LESSON}]
        assert (
            not packet.get("previous_quotes")
            and not packet["memories"]
            and not packet["public_web"]
        )
        assert (
            packet["delivery"]["basis"] == "materials_only" and not packet["delivery"]["operations"]
        )
        if not previous:
            assert not packet["passages"]
            return call("follow", "search_materials", query="速度方向")
        passage = next(p for p in packet["passages"] if FACT in p["text"])
        return dict(text=FACT, citations=[dict(passage_id=passage["id"], quote=FACT)])
    if prompt == RECHECK:
        if packet["delivery"]["basis"] == "auto":
            return dict(text="速度只表示快慢。", citations=[])
        assert packet["delivery"]["basis"] == "materials_only"
        assert not packet["public_web"] and not packet["memories"]
        if not packet["passages"]:
            return call("review", "search_materials", query="速度")
        passage = next(p for p in packet["passages"] if FACT in p["text"])
        return dict(text=FACT, citations=[dict(passage_id=passage["id"], quote=FACT)])
    if prompt == LESSON:
        return lesson(packet)
    if prompt == FAILED:
        if previous:
            return choice(finish="length", content="截断")
        return call("save", "write_file", operation="create", path="回执.md", content="已提交")
    if prompt == REVOKE:
        if previous:
            return call("wait", "ask_user", **ask()["arguments"])
        return call("query", "search_web_summaries", query="FastAPI")
    assert prompt in (PROMPT, CONFLICT)
    conflict = prompt == CONFLICT
    if not previous:
        if conflict:
            return call("confirm", "ask_user", **ask()["arguments"])
        return call(
            "steps",
            "update_plan",
            steps=["查询教材", "搜索官网", "阅读正文", "追读链接", "保存文件"],
        )
    if len(previous) == 1:
        return call("search", "search_materials", query="connections")
    if len(previous) == 2:
        return call("public", "search_web_summaries", query="FastAPI")
    if len(previous) == 3 or (len(previous) == 4 and not conflict):
        source = previous[-1]["data"]
        link = source["hits" if len(previous) == 3 else "links"][0]["id"]
        return call(f"fetch-{len(previous)}", "web_fetch", link_id=link)
    if previous[-1]["tool"] != "write_file":
        if not any(t["name"] == "write_file" for t in packet["tools"]):
            return dict(text="未能保存文件。", citations=[], partial=True)
        return call(
            "write",
            "write_file",
            operation="create",
            path=NAME,
            content=("甲版对比\n" if conflict else "") + RESULT,
            citations=refs(packet),
        )
    return dict(text=RESULT, citations=refs(packet))


def fixed_model():
    def review(packet):
        if packet["prompt"] in (RECHECK, FOLLOWUP):
            assert packet["claims"] == [FACT]
            return supported([0])
        if packet["prompt"] != LESSON:
            return supported([0], [1])
        assert packet["claims"] == [FACT, EXPLANATION, EXAMPLE]
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=[0, 1, 2],
            checks=[
                dict(claim=0, verdict="supported", sources=[0]),
                dict(claim=1, role="explanation", verdict="supported", premises=[0], sources=[]),
                dict(claim=2, role="example", verdict="supported", premises=[1], sources=[]),
            ],
        )

    return NativeResponder(plan, verify=review)


def serve(root, engine):
    if os.getenv("STUDYROUTE_SHARED_DEMO") == "1":
        app = create_app(root, research_sources={})
    else:
        pid, lid, doc = seed(root)
        source = seed_lesson(root)
        model = fixed_model()
        searches = {"local": 0}
        transport = pages()
        os.environ["STUDYROUTE_SEARXNG_URL"] = engine
        app = create_app(
            root,
            runtime_v2=True,
            chat_gateway=counting_gateway(
                pid, [doc.material_id, source.material_id], model, searches
            ),
            chat_web_transport=transport,
        )

        @app.middleware("http")
        async def evidence(request, call_next):
            if request.url.path != "/fixture":
                return await call_next(request)
            return JSONResponse(
                {
                    "project": pid,
                    "library": lid,
                    "material": doc.material_id,
                    "version": doc.version,
                    "stages": model.stages,
                    "protocol": [p["tool_protocol"] for p in model.packets],
                    "local": searches["local"],
                    "pages": transport.sent,
                    "prompts": [PROMPT, CONFLICT, FAILED, REVOKE],
                    "lesson": LESSON,
                    "recheck": RECHECK,
                    "followup": FOLLOWUP,
                }
            )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none"))
        server.run(sockets=[sock])


if __name__ == "__main__":
    serve(Path(sys.argv[1]), sys.argv[2])
