"""Loopback research server with two synthetic sources."""

import json
import socket
import sys
from pathlib import Path

import uvicorn

from study_route.app import create_app


class Fixture:
    configured = True
    status = "固定模型"

    def compose(self, *, name, instructions, context, schema):
        if name == "research_plan":
            return {"task": context["prompt"], "topics": ["待核对记录", "试验结果"]}
        return {
            "text": "保留的研究结论：" + context["topic"],
            "sources": [{"passage_id": p["id"], "quote": p["text"]} for p in context["external"]],
            "gap": "",
            "conflict": "两份来源对结果的结论相反" if context["topic"] == "试验结果" else "",
            "follow_up": "样本范围" if context["topic"] == "试验结果" else None,
        }


if __name__ == "__main__":
    data = Path(sys.argv[1])

    def provider(name):
        def lookup(topic):
            with (data / "calls.jsonl").open("a") as f:
                f.write(json.dumps([name, topic]) + "\n")
            if topic == "待核对记录" and not (data / "recovered").exists():
                raise OSError("fixed outage")
            return [
                {
                    "url": f"https://example.org/{name}",
                    "title": name,
                    "text": "结果为正" if name == "web" else "结果为负",
                }
            ]

        return lookup

    app = create_app(data, Fixture(), research_sources={k: provider(k) for k in ("web", "papers")})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
