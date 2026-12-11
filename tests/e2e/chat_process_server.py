"""Serve only synthetic chat cases with an in-memory model transport."""

import json
import sys
from contextlib import closing
from pathlib import Path

import httpx

from scripts.verify_chat_turn import fixed_body, fixed_response
from scripts.verify_turn_gateway import OFFLINE, local_api
from study_route.activities import jobs
from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.db import connect

NOTE = "月标规程记载：纸轮的部件号是青七。"
FOREIGN = "月标规程记载：另一个项目的部件号是赤九。"


def respond(req):
    packet = json.loads(json.loads(req.content)["messages"][-1]["content"])
    prompt = packet["prompt"]
    action = "answer"
    if packet["stage"] == "plan":
        if "零命中" in prompt and not packet["searches"]:
            action = "search:无对应术语"
        elif "补查" in prompt and not packet["searches"]:
            action = "search:月标"
        elif "补查" in prompt and len(packet["searches"]) == 1 and not packet["clarification"]:
            action = "clarify"
        elif "补查" in prompt and len(packet["searches"]) == 1:
            action = "search:无对应术语"
    if packet["stage"] == "plan" and prompt in {
        "请继续会话 session-a 的待答题",
        "我想在演练路径开始新一轮",
    }:
        intent = (
            {"mode": "resume", "session": "session-a"}
            if "session-a" in prompt
            else {"mode": "new", "topic": "演练路径"}
        )
        return fixed_response(
            {"action": "recommend_learning", "source_required": False, "learning": intent}
        )
    body = fixed_body(packet, action)
    if packet["stage"] == "plan" and "沿用" in prompt:
        body["source_required"] = True
    return fixed_response(body)


def fixture(root: Path):
    receipt = root / "fixture.json"
    if receipt.exists():
        return json.loads(receipt.read_text())
    with local_api(root) as api:

        def make(title, text):
            pid = (
                api.post("/api/projects", json={"title": title, "goal": "解释纸轮编号"})
                .raise_for_status()
                .json()["id"]
            )
            doc = (
                api.post(
                    f"/api/projects/{pid}/materials", files={"file": ("规程.txt", text.encode())}
                )
                .raise_for_status()
                .json()
            )
            return pid, doc

        pid, doc = make("查证验收", NOTE)
        make("同名干扰项目", FOREIGN)
    with closing(connect(root)) as db, db:
        old = jobs.start(
            db,
            pid,
            jobs.Request(
                activity="chat",
                request_id="legacy-proof",
                prompt="旧版会话",
                session_id="legacy-proof",
            ),
            {"chat"},
            {},
        )
        db.execute(
            "UPDATE activity_runs SET state='completed',output=? WHERE id=?",
            (json.dumps({"kind": "answer", "text": "旧版留下的答复。", "sources": []}), old["id"]),
        )
    data = {"pid": pid, "doc": doc}
    receipt.write_text(json.dumps(data))
    return data


if __name__ == "__main__":
    root = Path(sys.argv[1])
    revoked = "--revoked" in sys.argv[2:]
    data = fixture(root)
    pid, doc = data["pid"], data["doc"]
    model = ChatModelGateway(
        enabled=True,
        base_url=OFFLINE,
        model="test-chat-process",
        transport=httpx.MockTransport(respond),
    )
    gate = ChatGateway(
        model=model,
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset() if revoked else frozenset({doc["id"]})},
    )
    with local_api(root, chat_gateway=gate) as client:
        print(json.dumps(data | {"url": str(client.base_url)}), flush=True)
        sys.stdin.readline()
