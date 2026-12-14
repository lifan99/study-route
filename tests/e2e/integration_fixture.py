"""One project crossing chat, tutoring, solving and research; synthetic model and sources."""

import json
import socket
import sys
import time
from pathlib import Path

import uvicorn
from fastapi.testclient import TestClient
from migration_fixture import MigrationTutor
from native_chat import NativeResponder, from_passage
from test_agent_loop import call
from test_chat_tool_planning import counting_gateway
from test_runtime_kernel import BASE

from study_route.app import create_app
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL


class IntegratedTutor(MigrationTutor):
    def __init__(self, data: Path):
        self.data = data

    def compose(self, *, name, context, instructions, schema):
        def ref():
            return self.reference(context["passages"])

        if name == "solve_step" and "等待核对" in context["prompt"]:
            with (self.data / "solve-calls.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(context["current"]) + "\n")
            (self.data / "solve-entered").touch()
            deadline = time.monotonic() + 35
            while not (self.data / "solve-release").exists():
                if time.monotonic() > deadline:
                    raise TimeoutError("The test did not release the solver")
                time.sleep(0.02)
        if name == "research_plan":
            return {"task": "观测复核", "topics": ["待复核", "对照"]}
        if name == "research_section":
            refs = [ref()]
            refs.extend({"passage_id": p["id"], "quote": p["text"]} for p in context["external"])
            return {"text": "研究结论：" + context["topic"], "sources": refs, "gap": ""}
        return super().compose(name=name, context=context, instructions=instructions, schema=schema)


if __name__ == "__main__":
    root = Path(sys.argv[1])

    def research(topic):
        with (root / "research-calls.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(topic) + "\n")
        if topic == "待复核" and not (root / "provider-ready").exists():
            raise OSError("Controlled transient source failure")
        return [
            {"title": "合成外部来源", "url": "https://example.org/test", "text": "已复核观测条件。"}
        ]

    tutor = IntegratedTutor(root)
    with TestClient(create_app(root, tutor, research_sources={}), base_url=BASE) as api:
        pid = (
            api.post("/api/projects", json=dict(title="叶片观测", goal="解释叶片观测条件"))
            .raise_for_status()
            .json()["id"]
        )
        original = "同一株植物的两次叶片观测需要记录光照条件。"
        mat = (
            api.post(
                f"/api/projects/{pid}/materials", files={"file": ("观测.txt", original.encode())}
            )
            .raise_for_status()
            .json()
        )

    def respond(packet):
        if not packet["passages"]:
            return call("leaves", "search_materials", query="叶片")
        return from_passage(packet) | {"text": "材料说明了观测应记录什么。"}

    gate = counting_gateway(pid, [mat["id"]], NativeResponder(respond), {"local": 0})
    app = create_app(
        root,
        tutor,
        runtime_v2=True,
        chat_gateway=gate,
        chat_tool_protocol=NATIVE_TOOL_PROTOCOL,
        research_sources={"papers": research},
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(
            json.dumps(dict(base=f"http://127.0.0.1:{sock.getsockname()[1]}", pid=pid, mat=mat)),
            flush=True,
        )
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
