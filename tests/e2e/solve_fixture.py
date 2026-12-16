"""Loopback-only WF-04 browser fixture. Only model outputs are scripted."""

import json
import socket
import sys
from pathlib import Path

import uvicorn

from study_route.app import create_app


class SolveFixture:
    configured = True
    status = "固定模型"

    def __init__(self, data: Path):
        self.data = data

    def compose(self, *, name, instructions, context, schema):
        with (self.data / "calls.jsonl").open("a") as f:
            f.write(json.dumps([context["prompt"], name, context.get("current")]) + "\n")
        if name == "solve_plan":
            return {"steps": ["核对原题", "使用旧条件", "输出旧结论"]}
        current = context["current"]
        if current == "使用旧条件" or ("预算" in context["prompt"] and "替代" in current):
            step = "替代条件乙" if current == "替代条件甲" else "替代条件甲"
            return {
                "text": "未执行的冲突步骤",
                "sources": [],
                "remaining": [step],
                "blocked": "题设里的条件互相矛盾",
            }
        return {"text": "已核对：" + current, "sources": [], "remaining": []}


if __name__ == "__main__":
    data = Path(sys.argv[1])
    app = create_app(data, SolveFixture(data), research_sources={})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
