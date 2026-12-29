"""Serve synthetic chat, a published lesson and read-only historical examples."""

import json
import sys
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient
from migration_fixture import MigrationTutor
from native_chat import NativeResponder, from_passage
from test_activity_runs import observed, submit
from test_agent_loop import call
from test_chat_tool_planning import _verify_body, counting_gateway, loopback
from test_chat_web_sources import spec
from test_runtime_kernel import BASE

from study_route.activities import jobs, learning_handoff
from study_route.app import create_app
from study_route.db import connect

NOTE = "月标规程记载：纸轮的部件号是青七。"
DIRECT_READ = "请直接核对第一段的纸轮记录"
FOREIGN = "月标规程记载：另一个项目的部件号是赤九。"


def respond(packet):
    prompt = packet["prompt"]
    results = packet["tool_results"]
    if prompt == DIRECT_READ:
        if not results:
            return call("list", "kb_files")
        if len(results) == 1:
            (book,) = results[0]["data"]["files"]
            return call("read", "read_material_page", material_id=book["id"], page=1)
        return from_passage(packet) | {"text": "PRIVATE 这份草稿不能发布。"}
    if "零命中" in prompt and not results:
        return call("miss", "search_materials", query="无对应术语")
    if "补查" in prompt:
        if not results:
            return call("first", "search_materials", query="月标")
        if len(results) == 1:
            return call(
                "clarify",
                "ask_user",
                questions=[
                    dict(question_id="topic", text="请指明要核对的合成项目？", allow_text=True)
                ],
            )
        if len(results) == 2:
            return call("follow", "search_materials", query="无对应术语")
    if prompt == "请继续会话 session-a 的待答题":
        if not results:
            return call("resume", "resume_learning", session="session-a")
        return dict(text="可继续原题。", citations=[])
    if packet["passages"]:
        return from_passage(packet)
    if prompt == "合成常识":
        return dict(text=r"**离线固定回答**。设 $x=\frac{1}{2}$。", citations=[])
    return dict(text="离线固定回答。", citations=[])


def historical(db, pid, session, prompt):
    # A V1 history fixture predates the unified entry and cannot be admitted as a new task.
    spec = jobs.Request(activity="chat", request_id=session, prompt=prompt, session_id=session)
    db.execute(
        """INSERT INTO activity_runs(id,project_id,request_id,activity,spec,editions,state,output,engine_version)
           VALUES(?,?,?,'chat',?,'{}','completed',?,1)""",
        (
            session,
            pid,
            session,
            spec.model_dump_json(),
            json.dumps(dict(kind="answer", text="旧版留下的答复。", sources=[])),
        ),
    )
    jobs.event(db, session, "completed", "completed")


def fixture(root: Path):
    receipt = root / "fixture.json"
    if receipt.exists():
        return json.loads(receipt.read_text())
    with TestClient(create_app(root, MigrationTutor(), research_sources={}), base_url=BASE) as api:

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
        base = f"/api/projects/{pid}"

        def post(path, **values):
            return api.post(base + path, json=values).raise_for_status().json()

        goals = [
            post("/objectives", goal=g)["id"]
            for g in ("纸轮的部件号", "较新的目标", "未开始的目标")
        ]
        path = post(
            "/paths",
            name="演练路径",
            strategy="probe_first",
            modules=[
                dict(
                    name="合成模块",
                    objectives=[dict(objective_id=g, kind="concept") for g in goals],
                )
            ],
        )
        cards = [
            api.get(base, params={"objective_id": g}).raise_for_status().json()["question"]
            for g in goals
        ]
        for sid, card in zip(["session-a", "session-b"], cards[:2], strict=True):
            post(
                "/questions",
                request_id=sid,
                objective_id=card["objective_id"],
                question_id=card["question_id"],
                session_id=sid,
                path_id=path["id"],
                in_reply_to=None,
            )
        post("/lessons", objective_id=goals[0], path_id=path["id"], material_ids=[doc["id"]])
    with closing(connect(root)) as db, db:
        historical(db, pid, "legacy-proof", "旧版会话")
        prompt = "我想在演练路径开始新一轮"
        target = learning_handoff.propose(db, pid, [prompt], dict(mode="new", topic="演练路径"))
        assert target and target["question_id"] == cards[2]["question_id"]
    # Keep a real V2 receipt for the archived recommendation. V1 messages
    # without a runtime scope remain read-only and may not issue a question.
    gate = counting_gateway(pid, [doc["id"]], NativeResponder(respond), {"local": 0})
    with loopback(root, gate) as api:
        run = submit(api, base, spec("legacy-start", prompt, session_id="legacy-start"))
        observed(api, run, "completed")
    with closing(connect(root)) as db, db:
        db.execute(
            "UPDATE activity_runs SET output=json_set(output, '$.learning_handoff', json(?)) WHERE id=?",
            (json.dumps(target), run.split("/")[-1]),
        )
    data = {"pid": pid, "doc": doc, "path": path["id"], "cards": cards}
    receipt.write_text(json.dumps(data))
    return data


if __name__ == "__main__":
    root = Path(sys.argv[1])
    revoked = "--revoked" in sys.argv[2:]
    data = fixture(root)
    pid, doc = data["pid"], data["doc"]
    invalid_reviews = iter([[], [dict(claim=0, verdict="supported", sources=[1])]])

    def verify(packet):
        if packet["prompt"] != DIRECT_READ:
            return _verify_body(packet)
        assert len(packet["citations"]) == 1 and "PRIVATE" in packet["claims"][0]
        return dict(answers_question=True, checks=next(invalid_reviews))

    gate = counting_gateway(
        pid, [] if revoked else [doc["id"]], NativeResponder(respond, verify=verify), {"local": 0}
    )
    with loopback(root, gate) as client:
        print(json.dumps(data | {"url": str(client.base_url)}), flush=True)
        sys.stdin.readline()
