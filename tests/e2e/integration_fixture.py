"""One project crossing chat, tutoring, solving and research; synthetic model and sources."""

import json
import socket
import sys
import time
from pathlib import Path

import uvicorn
from migration_fixture import MigrationTutor

from study_route.app import create_app


class IntegratedTutor(MigrationTutor):
    def __init__(self, data: Path):
        self.data = data

    def compose(self, *, name, context, instructions, schema):
        def ref():
            return self.reference(context["passages"])

        if name == "activity_chat" and context.get("phase") == "verify_support":
            return {
                "answers_question": True,
                "checks": [
                    {"claim": i, "verdict": "supported", "sources": [0]}
                    for i, _ in enumerate(context["claims"])
                ],
            }
        if name == "activity_chat":
            source = ref()
            return {"text": "材料说明了观测应记录什么。", "sources": [source]}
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

    app = create_app(root, IntegratedTutor(root), research_sources={"papers": research})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
