"""Loopback-only browser fixture. No live data or model is read."""

import json
import socket
import sys
from pathlib import Path
from threading import Lock, Thread
from time import monotonic, sleep

import httpx
import uvicorn
from chat_web_fixture import ChatTutor

from scripts.verify_chat_turn import fixed_response
from scripts.verify_turn_gateway import OFFLINE, local_api
from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.app import create_app


def main(artifacts: Path):
    root = artifacts / "workspace"
    journal = artifacts / "dispatches.jsonl"
    lock = Lock()

    def record(engine, stage):
        with lock, journal.open("a", encoding="utf-8") as log:
            print(json.dumps({"engine": engine, "stage": stage}), file=log)

    class LegacyTutor(ChatTutor):
        def compose(self, **kwargs):
            record("legacy", kwargs["name"])
            return super().compose(**kwargs)

    with local_api(root) as api:
        projects = {}
        for name in ("legacy", "v2"):
            reply = api.post("/api/projects", json={"title": name, "goal": "检验聊天恢复"})
            projects[name] = reply.raise_for_status().json()["id"]

    def transport(request):
        if request.method != "POST" or str(request.url) != OFFLINE + "/chat/completions":
            raise AssertionError("test model transport is loopback-only")
        packet = json.loads(json.loads(request.content)["messages"][-1]["content"])
        prompt, stage = packet["prompt"], packet["stage"]
        record("v2", stage)
        if "回执待核对" in prompt:
            raise httpx.ReadError("synthetic provider result lost", request=request)
        if stage == "plan":
            return fixed_response({"action": "answer", "source_required": False})
        if stage != "answer":
            raise AssertionError(stage)
        if any(label in prompt for label in ("取消后的回执", "关闭标签后完成")):
            (artifacts / "answer-started").touch()
            deadline = monotonic() + 20
            while not (artifacts / "release-answer").exists() and monotonic() < deadline:
                sleep(0.025)
            if not (artifacts / "release-answer").exists():
                raise AssertionError("test never released the fixed model")
        return fixed_response({"text": "这是固定模型的本轮回答。", "citations": []})

    model = ChatModelGateway(
        enabled=True,
        base_url=OFFLINE,
        model="fixed-chat",
        api_key="",
        transport=httpx.MockTransport(transport),
    )
    gate = ChatGateway(
        model=model, allowed_projects=frozenset({projects["v2"]}), model_materials={}
    )
    app = create_app(
        root,
        LegacyTutor(),
        enabled_activities={"chat"},
        research_sources={},
        runtime_v2=True,
        chat_gateway=gate,
    )
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none"))

    def stop():
        deadline = monotonic() + 240
        while not (artifacts / "stop").exists() and monotonic() < deadline:
            sleep(0.1)
        server.should_exit = True

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        ready = {"url": f"http://127.0.0.1:{sock.getsockname()[1]}", "projects": projects}
        (artifacts / "ready.json").write_text(json.dumps(ready), encoding="utf-8")
        Thread(target=stop, daemon=True).start()
        server.run(sockets=[sock])


if __name__ == "__main__":
    main(Path(sys.argv[1]))
