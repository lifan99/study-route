"""Product HTTP boundaries with synthetic projects and fixed in-memory models."""

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from test_app import pdf
from test_quiz_workflow import TEXT, FixedAuthor
from test_runtime_kernel import BASE, observed, project
from test_short_answer_flow import Tutor
from test_turn_gateway_http import isolated_app

from study_route.app import create_app
from study_route.db import connect


class ChatProject:
    def __init__(self, client, pid, root=None):
        self.root = root
        self.client = client
        self.pid = pid
        self.api = "/api/projects/" + pid

    def post(self, suffix, body):
        response = self.client.post(self.api + suffix, json=body)
        assert response.is_success, response.text
        return response.json()

    def seed(self, name, session=None):
        obj = self.post("/objectives", {"goal": name})["id"]
        path = self.post(
            "/paths",
            {
                "name": name,
                "strategy": "probe_first",
                "modules": [
                    {"name": "模块", "objectives": [{"objective_id": obj, "kind": "concept"}]}
                ],
            },
        )["id"]
        qid = self.client.get(self.api, params={"objective_id": obj}).json()["question"][
            "question_id"
        ]
        target = {
            "path_id": path,
            "objective_id": obj,
            "question_id": qid,
            "session_id": session,
            "in_reply_to": None,
        }
        if session:
            self.post("/questions", target | {"request_id": session})
        return target

    def send(self, prompt, clarification=None):
        tid = self.post(
            "/runs/activity",
            {
                "activity": "chat",
                "request_id": prompt,
                "prompt": prompt,
                "session_id": "conversation",
                "tools": [],
            },
        )["run_id"]
        url = "/api/v2/projects/" + self.pid + "/turns/" + tid
        if clarification or prompt == "继续学习":
            from chat_activity_client import answer_wait

            observed(self.client, url, "waiting_input")
            run = self.api + "/runs/activity/" + tid
            card = self.client.get(run).raise_for_status().json()["chat_runtime"]["pending"]
            assert card["questions"][0]["question_id"] == "learning_target"
            if clarification:
                answer_wait(self.client, run, clarification, card=card).raise_for_status()
            else:
                from test_task_api import command, listing

                (task,) = [
                    t
                    for t in listing(self.client, self.api, "conversation")
                    if t["current_turn_id"] == tid
                ]
                command(
                    self.client, self.api, task, "cancel", sid="conversation"
                ).raise_for_status()
                observed(self.client, url, "canceled")
                return card
        observed(self.client, url, "completed")
        if prompt.endswith("新一轮"):
            # New-round advice is a historical read/issuance contract. No native
            # action issues a question or makes a new-round recommendation.
            from study_route.activities import learning_handoff

            with closing(connect(self.root)) as db, db:
                target = learning_handoff.propose(db, self.pid, [prompt], {"mode": "new"})
                if target:
                    db.execute(
                        "UPDATE activity_runs SET output=json_set(output,'$.learning_handoff',json(?)) WHERE id=?",
                        (json.dumps(target), tid),
                    )
        messages = self.client.get(self.api + "/chats/conversation").json()["messages"]
        return next(m for m in messages if m["id"] == tid)

    def link(self, msg):
        return self.api + "/learning-handoffs/" + msg["id"]

    def upload(self, name, data):
        return (
            self.client.post(self.api + "/materials", files={"file": (name, data)})
            .raise_for_status()
            .json()["id"]
        )


@pytest.fixture
def setup_app(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as client:
        pid, other = project(client), project(client)
    from test_chat_tool_planning import ModelScript, counting_gateway

    requests = {
        "继续代数": {"topic": "代数"},
        "继续学习": {},
        "继续原练习 practice": {"session": "practice"},
        "我想回到学习": {},
        # An invented selector must never grant access to the original issue.
        "试试别的": {"topic": "代数"},
    }

    def respond(packet, script):
        assert all(
            secret not in json.dumps(packet, ensure_ascii=False)
            for secret in (
                "private-source",
                TEXT,
                "Turning changes velocity because direction changes.",
            )
        )
        prompt = packet["prompt"]
        if prompt in requests and not packet["tool_results"] and not packet.get("blocked"):
            return {"tool": "resume_learning", "arguments": requests[prompt]}
        text = (
            "尚未签题"
            if prompt.endswith("新一轮")
            else "请指定原题"
            if prompt == "试试别的"
            else "可继续原题。"
        )
        return {"text": text, "citations": []}

    script = ModelScript(respond)
    gate = counting_gateway(pid, [], script, {"local": 0})
    tutor = Tutor()
    tutor.compose = FixedAuthor().compose
    app = create_app(
        tmp_path,
        model=tutor,
        runtime_v2=True,
        enabled_activities={"chat"},
        research_sources={},
        chat_gateway=gate,
    )
    with TestClient(app, base_url=BASE) as client:
        yield ChatProject(client, pid, tmp_path), other, script.stages, tutor


def counts(root):
    tables = (
        "learning_paths",
        "study_issue_requests",
        "issue_context",
        "study_turns",
        "learning_lessons",
        "attempt_paths",
        "objective_preferences",
    )
    with closing(connect(root)) as db:
        return {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}


def test_plan_resolves_locally_without_a_learning_write(setup_app, tmp_path):
    app, other, stages, tutor = setup_app
    old = app.seed("代数", "original")
    newer = app.seed("private-source", "newer")
    before = counts(tmp_path)
    assert not app.send("普通问答").get("learning_handoff")
    stages.clear()
    msg = app.send("继续代数")
    card = msg["learning_handoff"]
    assert stages == ["decide", "decide"]
    assert all(card[k] == old[k] for k in ("path_id", "session_id", "question_id", "objective_id"))
    params = {"path_id": old["path_id"], "session_id": "conversation"}
    link = app.link(msg)
    assert app.client.get(link, params=params).json()["next"]["session_id"] == "original"
    invalid = [
        app.client.get(link, params=params | {"path_id": newer["path_id"]}),
        app.client.get(link.replace(app.pid, other), params=params),
        app.client.get(link.replace(app.pid, "missing"), params=params),
        app.client.get(link, params=params | {"session_id": "other-session"}),
    ]
    assert all(r.status_code == 409 and r.json() == invalid[0].json() for r in invalid)
    card = app.send("继续学习")
    assert not card.get("learning_handoff") and "请填写" in card["questions"][0]["text"]
    reply = app.send("试试别的")
    assert not reply.get("learning_handoff") and "请指定" in reply["text"]
    clarified = app.send("我想回到学习", "original")
    assert clarified["learning_handoff"]["session_id"] == "original"
    assert counts(tmp_path) == before and tutor.calls == 0


def test_new_round_validates_again_at_issuance(setup_app, tmp_path):
    app, _, _, tutor = setup_app
    old = app.seed("旧会话", "original")
    unavailable = app.send("新一轮")
    assert not unavailable.get("learning_handoff") and "尚未签题" in unavailable["text"]
    fresh = app.seed("新目标")
    before = counts(tmp_path)
    first, other = app.send("开始新一轮"), app.send("再开新一轮")

    def issue(message):
        target = message["learning_handoff"]
        assert target["path_id"] == fresh["path_id"]
        return fresh | {
            "request_id": message["id"],
            "session_id": target["session_id"],
            "handoff": {"chat": "conversation", "message": message["id"]},
        }

    request, competitor = issue(first), issue(other)
    assert request["session_id"] != competitor["session_id"]
    for key in ("session_id", "objective_id", "path_id", "question_id"):
        assert (
            app.client.post(app.api + "/questions", json=request | {key: old[key]}).status_code
            == 409
        )
    assert counts(tmp_path) == before
    result = app.post("/questions", request)
    assert app.post("/questions", request) == result
    assert app.client.post(app.api + "/questions", json=competitor).status_code == 409
    assert (
        app.client.get(
            app.link(first), params={"path_id": fresh["path_id"], "session_id": "conversation"}
        ).status_code
        == 409
    )
    assert counts(tmp_path) == before | {
        "issue_context": before["issue_context"] + 1,
        "study_issue_requests": before["study_issue_requests"] + 1,
    }
    assert tutor.calls == 0


def test_settled_study_question_invalidates_old_advice(setup_app, tmp_path):
    app, _, _, tutor = setup_app
    old = app.seed("代数", "original")
    app.seed("private-source", "newer")
    msg = app.send("继续代数")
    mid = app.upload("synthetic.pdf", pdf())
    turn = app.post(
        "/turns",
        old
        | {
            "submission_id": "settle-original",
            "answer": "Turning changes velocity because direction changes.",
            "material_ids": [mid],
        },
    )
    assert turn["state"] == "completed" and tutor.calls == 1
    settled = counts(tmp_path)
    assert (
        app.client.get(
            app.link(msg), params={"path_id": old["path_id"], "session_id": "conversation"}
        ).status_code
        == 409
    )
    assert not app.send("普通问答").get("learning_handoff")
    assert counts(tmp_path) == settled and tutor.calls == 1


def test_reissuing_same_quiz_question_does_not_revive_graded_issue(setup_app):
    app, _, _, _ = setup_app
    base = app.seed("index")
    doc = app.upload("index.txt", TEXT.encode())
    paper = app.post(
        "/quizzes",
        {
            "request_id": "paper",
            "objective_id": base["objective_id"],
            "material_ids": [doc],
            "count": 1,
            "difficulty": "medium",
            "question_types": ["choice"],
        },
    )
    exam = base | {"question_id": paper["questions"][0]["question_id"], "session_id": "practice"}
    app.post("/questions", exam | {"request_id": "practice-first"})
    msg = app.send("继续原练习 practice")
    params = {"path_id": base["path_id"], "session_id": "conversation"}
    assert app.client.get(app.link(msg), params=params).json()["next"]["paper_id"] == paper["id"]
    assert (
        app.post(
            "/turns", exam | {"submission_id": "graded", "answer": "A", "material_ids": [doc]}
        )["score"]
        == "correct"
    )
    app.post("/questions", exam | {"request_id": "practice-again"})
    assert app.client.get(app.link(msg), params=params).status_code == 409


def test_shared_quiz_item_settles_only_the_selected_session(setup_app):
    app, _, _, _ = setup_app
    base = app.seed("index")
    doc = app.upload("index.txt", TEXT.encode())
    paper = app.post(
        "/quizzes",
        {
            "request_id": "paper",
            "objective_id": base["objective_id"],
            "material_ids": [doc],
            "count": 1,
            "difficulty": "medium",
            "question_types": ["choice"],
        },
    )
    exam = base | {"question_id": paper["questions"][0]["question_id"]}
    for session in ("first", "practice"):
        app.post("/questions", exam | dict(request_id="issue-" + session, session_id=session))
    msg = app.send("继续原练习 practice")
    app.post(
        "/turns",
        exam
        | dict(session_id="first", submission_id="grade-first", answer="A", material_ids=[doc]),
    )
    params = {"path_id": base["path_id"]}
    manual = (
        app.client.get(app.api + "/learning-home", params=params).raise_for_status().json()["next"]
    )
    resumed = (
        app.client.get(app.link(msg), params=params | dict(session_id="conversation"))
        .raise_for_status()
        .json()["next"]
    )
    assert manual == resumed and resumed["issue_id"] == "issue-practice"
