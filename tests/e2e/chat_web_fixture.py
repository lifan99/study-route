"""Use a real temporary server with a tool-protocol chat model and loopback search."""

import os
import socket
import sys
from dataclasses import replace
from pathlib import Path

import uvicorn
from test_chat_tool_planning import ModelScript, counting_gateway

from study_route.app import create_app


def plan(packet, script):
    if "search_web_summaries" in {tool["name"] for tool in packet["tools"]}:
        return {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": packet["prompt"].rstrip("？")},
            "source_required": False,
        }
    return {"action": "answer", "source_required": False}


if __name__ == "__main__":
    os.environ["ZHIBU_SEARXNG_URL"] = sys.argv[2]
    gateway = replace(
        counting_gateway("fixture", [], ModelScript(plan), {"local": 0}),
        all_model_projects=True,
        open_admission=True,
    )
    app = create_app(Path(sys.argv[1]), chat_gateway=gateway)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
