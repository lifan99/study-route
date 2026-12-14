"""Use a real temporary server with a tool-protocol chat model and loopback search."""

import os
import socket
import sys
from dataclasses import replace
from pathlib import Path

import uvicorn
from native_chat import NativeResponder
from test_agent_loop import call
from test_chat_tool_planning import counting_gateway

from study_route.app import create_app
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL


def plan(packet):
    if packet["tool_results"]:
        hits = packet["tool_results"][-1]["data"].get("hits", [])
        if hits:
            hit = hits[0]
            return dict(text=hit["text"], citations=[dict(web_id=hit["id"], quote=hit["text"])])
    elif "search_web_summaries" in {tool["name"] for tool in packet["tools"]}:
        return call("web", "search_web_summaries", query=packet["prompt"].rstrip("？"))
    return dict(text="离线固定回答。", citations=[])


if __name__ == "__main__":
    os.environ["ZHIBU_SEARXNG_URL"] = sys.argv[2]
    gateway = replace(
        counting_gateway("fixture", [], NativeResponder(plan), {"local": 0}),
        all_model_projects=True,
        open_admission=True,
    )
    app = create_app(
        Path(sys.argv[1]), chat_gateway=gateway, chat_tool_protocol=NATIVE_TOOL_PROTOCOL
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
