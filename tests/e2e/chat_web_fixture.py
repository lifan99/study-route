"""Serve the real chat API against a temporary store and a fixed structured-response model."""

import os
import socket
import sys
from pathlib import Path

import uvicorn

from study_route.app import create_app


class ChatTutor:
    configured = True
    status = "浏览器验收固定模型"

    def compose(self, *, name, context, instructions, schema):
        if name != "activity_chat":
            raise AssertionError(f"Unexpected model call: {name}")
        if context.get("phase") == "verify_support":
            return {
                "answers_question": True,
                "checks": [
                    {"claim": i, "verdict": "supported", "sources": [0]}
                    for i, _ in enumerate(context["claims"])
                ],
            }
        if context.get("external"):
            source = context["external"][0]
            return {
                "kind": "answer",
                "text": source["text"],
                "sources": [{"passage_id": source["id"], "quote": source["text"]}],
            }
        return {"kind": "answer", "text": "本轮没有引用网页。", "sources": []}


if __name__ == "__main__":
    os.environ["ZHIBU_SEARXNG_URL"] = sys.argv[2]
    app = create_app(Path(sys.argv[1]), ChatTutor())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
