"""Unmodified chat worker and disposable data. Only model and web traffic are scripted."""

import os
import socket
import sys
from contextlib import closing
from pathlib import Path

import uvicorn
from fastapi.responses import JSONResponse
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript, counting_gateway
from test_materials import pdf_bytes
from test_mixed_evidence import supported
from test_public_search import PROMPT, web
from test_tool_waits import ask
from test_web_fetch import OFFICIAL, Fake, page
from test_workspace_writes import write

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
FINISH = {"action": "answer", "source_required": False}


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


def plan(packet, _script):
    prompt = packet["prompt"]
    previous = packet["tool_results"]
    if prompt == FAILED:
        return FINISH if previous else write(path="回执.md", content="已提交")
    if prompt == REVOKE:
        return ask() if previous else web("FastAPI")
    if prompt not in (PROMPT, CONFLICT):
        return FINISH
    conflict = prompt == CONFLICT
    if conflict and not previous:
        return ask()
    step = len(previous) - int(conflict)
    if step == 0:
        decision = request_tool("search_materials", query="connections")
        if not conflict:
            decision["update_plan"] = {
                "steps": ["查询教材", "搜索官网", "阅读正文", "追读链接", "保存文件"]
            }
    elif step == 1:
        decision = web("FastAPI")
    elif step in (2, 3) and len(previous) < 4:
        source = previous[-1]["data"]
        link = source["hits" if step == 2 else "links"][0]["id"]
        decision = request_tool("web_fetch", link_id=link)
    elif len(previous) == 4:
        decision = write(
            path=NAME, content=("甲版对比\n" if conflict else "") + RESULT, citations=refs(packet)
        )
    else:
        decision = FINISH
    return decision | {"source_required": True}


def answer(packet):
    if packet["prompt"] == FAILED:
        return {"malformed": "failure after commit"}
    if packet["prompt"] in (PROMPT, CONFLICT):
        return {"text": RESULT, "citations": refs(packet)}
    return {"text": "普通回答。", "citations": []}


def fixed_model():
    return ModelScript(plan, answer=answer, verify=lambda _: supported([0], [1]))


def serve(root, engine):
    if os.getenv("ZHIBU_SHARED_DEMO") == "1":
        app = create_app(root, research_sources={})
    else:
        pid, lid, doc = seed(root)
        model = fixed_model()
        searches = {"local": 0}
        transport = pages()
        os.environ["ZHIBU_SEARXNG_URL"] = engine
        app = create_app(
            root,
            runtime_v2=True,
            chat_gateway=counting_gateway(pid, [], model, searches),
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
