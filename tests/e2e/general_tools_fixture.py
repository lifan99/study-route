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


def seed(root):
    create_app(root, research_sources={})
    with closing(connect(root)) as db, db:
        pid = catalog.home(db)
        lid = catalog.create(db, "数据库教材")
        pdf = pdf_bytes(*(["Neighbor page"] * 41 + [BOOK]))
        doc = editions.put(db, root, lid, "database.pdf", pdf)
    return pid, lid, doc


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


def plan(packet):
    prompt = packet["prompt"]
    previous = packet["tool_results"]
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
    return NativeResponder(plan, verify=lambda _: supported([0], [1]))


def serve(root, engine):
    if os.getenv("STUDYROUTE_SHARED_DEMO") == "1":
        app = create_app(root, research_sources={})
    else:
        pid, lid, doc = seed(root)
        model = fixed_model()
        searches = {"local": 0}
        transport = pages()
        os.environ["STUDYROUTE_SEARXNG_URL"] = engine
        app = create_app(
            root,
            runtime_v2=True,
            chat_gateway=counting_gateway(pid, [doc.material_id], model, searches),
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
