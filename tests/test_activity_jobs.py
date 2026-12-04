from fastapi.testclient import TestClient
from test_quiz_workflow import TEXT, setup_quiz

from zhibu.app import create_app


class ActivityAuthor:
    def __init__(self):
        self.contexts = []

    def compose(self, *, name, instructions, context, schema):
        if context.get("phase") == "verify_support":
            return {
                "answers_question": True,
                "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}]
                if context["claims"] == [TEXT]
                else [],
            }
        self.contexts.append((name, context))
        if name == "activity_chat":
            return {
                "text": TEXT,
                "sources": [{"passage_id": context["passages"][0]["id"], "quote": TEXT}],
            }
        if name == "book_outline":
            return {
                "title": "Index handbook",
                "chapters": ["Using a label", "Following an address"],
            }
        raise AssertionError(name)


def test_job_claim_progress_cancel_replay_and_material_boundaries(tmp_path):
    author = ActivityAuthor()
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as client:
        url, req = setup_quiz(client)
        body = {
            "request_id": "start",
            "activity": "book",
            "prompt": "index",
            "material_ids": req["material_ids"],
        }
        started = client.post(url + "/activities", json=body)
        assert started.status_code == 201, started.text
        job = started.json()
        assert job["state"] == "queued"
        job_url = url + "/activities/" + job["id"]
        first = client.post(job_url + "/advance").raise_for_status().json()
        assert first["state"] == "awaiting_confirmation"
        second = client.post(url + "/activities", json=body).raise_for_status().json()
        assert second["id"] == job["id"] and len(author.contexts) == 0
        assert client.post(url + "/activities", json=body | {"prompt": "other"}).status_code == 409
        events = client.get(job_url + "/events?after=1").json()
        assert [e["seq"] for e in events] == list(range(2, len(events) + 2))
        assert client.get(job_url + "/events?after=" + str(events[-1]["seq"])).json() == []
        canceled = client.post(job_url + "/cancel").raise_for_status().json()
        assert canceled["state"] == "canceled"
        assert client.post(job_url + "/advance").status_code == 409
        again = client.post(url + "/activities", json=body | {"request_id": "regenerate"}).json()
        assert again["id"] != job["id"]
        assert (
            client.post(
                url + "/activities", json=body | {"request_id": "forbidden", "tools": ["web"]}
            ).status_code
            == 403
        )
        other, foreign = setup_quiz(client)
        assert client.get(other + "/activities/" + job["id"]).status_code == 404
        assert (
            client.post(
                url + "/activities",
                json=body | {"request_id": "wrong", "material_ids": foreign["material_ids"]},
            ).status_code
            == 404
        )
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as client:
        assert client.get(job_url).json()["state"] == "canceled"
        assert client.get(url).json()["turns"] == []


def test_short_chat_can_use_ephemeral_attachment_without_importing_it(tmp_path):
    author = ActivityAuthor()
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as client:
        url, req = setup_quiz(client)
        upload = client.post(
            url + "/attachments", files={"file": ("note.txt", b"Synthetic attachment")}
        )
        assert upload.status_code == 201, upload.text
        attachment = upload.json()
        body = {
            "request_id": "talk",
            "activity": "chat",
            "prompt": "index",
            "material_ids": req["material_ids"],
            "session_id": attachment["session_id"],
            "attachment_ids": [attachment["id"]],
        }
        assert (
            client.post(url + "/activities", json=body | {"session_id": "wrong"}).status_code == 404
        )
        job = client.post(url + "/activities", json=body).raise_for_status().json()
        answer = (
            client.post(url + "/activities/" + job["id"] + "/advance").raise_for_status().json()
        )
        assert answer["state"] == "completed" and answer["output"]["sources"][0]["quote"] == TEXT
        assert "Synthetic attachment" in str(author.contexts[0][1]["attachments"])
        assert len(client.get(url + "/materials").json()) == 1
        assert client.get(url).json()["turns"] == []


def test_workbench_exposes_configured_tools_and_resumable_job_identity(tmp_path):
    with TestClient(
        create_app(tmp_path, ActivityAuthor(), research_sources={}), base_url="http://localhost"
    ) as client:
        url, req = setup_quiz(client)
        capabilities = {c["name"]: c for c in client.get(url + "/capabilities").json()}
        assert capabilities["research"]["tools"] == ["materials"]
        spec = {
            "request_id": "recover",
            "activity": "solve",
            "session_id": "local",
            "prompt": "index",
            "material_ids": req["material_ids"],
        }
        created = client.post(url + "/activities", json=spec).raise_for_status().json()
        recovered = client.get(url + "/activities/" + created["id"]).json()
        assert recovered["session_id"] == "local" and recovered["prompt"] == "index"
        assert recovered["material_ids"] == req["material_ids"]


def test_local_startup_can_limit_enabled_activities(tmp_path, monkeypatch):
    monkeypatch.setenv("ZHIBU_ACTIVITIES", "book, chat")
    with TestClient(
        create_app(tmp_path, ActivityAuthor(), research_sources={}), base_url="http://localhost"
    ) as c:
        url, req = setup_quiz(c)
        assert {row["name"] for row in c.get(url + "/capabilities").json() if row["enabled"]} == {
            "book",
            "chat",
        }
        assert (
            c.post(
                url + "/activities",
                json={
                    "request_id": "denied",
                    "activity": "audio",
                    "prompt": "index",
                    "material_ids": req["material_ids"],
                },
            ).status_code
            == 403
        )


def test_followup_uses_only_its_parent_chain_and_frozen_reading_selection(tmp_path):
    author = ActivityAuthor()
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as c:
        url, quiz = setup_quiz(c)
        [material] = c.get(url + "/materials").json()
        mid, version = material["id"], material["version"]
        blocks = c.get(f"{url}/materials/{mid}/versions/{version}/units/1").json()["blocks"]
        pointer = {"material_id": mid, "version": version, "unit": 1, "passage_id": blocks[0]["id"]}
        spec = {
            "activity": "chat",
            "objective_id": quiz["objective_id"],
            "material_ids": [mid],
            "editions": {mid: version},
            "source": pointer,
            "session_id": "reader",
        }
        parent = None
        for i in range(7):
            body = spec | {
                "request_id": str(i),
                "prompt": f"Clarify item {i}",
                "parent_run_id": parent,
            }
            job = c.post(url + "/activities", json=body).raise_for_status().json()
            parent = job["id"]
            route = url + "/activities/" + parent
            done = c.post(route + "/advance?after=1").raise_for_status().json()
            assert (
                done["state"] == "completed" and done["output"]["sources"][0]["version"] == version
            )
            assert c.post(route + "/advance?after=1").json() == done
            assert c.post(url + "/activities", json=body).json() == done
            assert len(author.contexts) == i + 1
            ctx = author.contexts[-1][1]
            assert ctx["goal"] == "index"
            assert [p["id"] for p in ctx["passages"]] == [pointer["passage_id"]]
            assert [h["prompt"] for h in ctx["history"]] == [
                f"Clarify item {j}" for j in range(max(0, i - 4), i)
            ]
        assert (
            c.post(
                url + "/activities", json=body | {"request_id": "other", "session_id": "else"}
            ).status_code
            == 409
        )
        assert (
            c.post(
                url + "/activities", json=body | {"request_id": "unbound", "source": None}
            ).status_code
            == 409
        )
        c.post(
            url + "/materials", files={"file": ("index.txt", b"Different edition.")}
        ).raise_for_status()
        stale = c.post(
            url + "/activities",
            json=spec | {"request_id": "stale", "prompt": "Continue", "parent_run_id": parent},
        )
        assert stale.status_code == 409
        assert c.get(url).json()["turns"] == []
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as c:
        assert c.get(route).json()["source"] == pointer
        assert c.get(route + "/events?after=1").json()[-1]["state"] == "completed"


def test_cancel_during_chat_generation_cannot_publish_late_answer(tmp_path):
    from threading import Event, Thread

    entered, finish = Event(), Event()

    class Delayed(ActivityAuthor):
        def compose(self, **kwargs):
            entered.set()
            assert finish.wait(10)
            return super().compose(**kwargs)

    with TestClient(create_app(tmp_path, Delayed()), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        job = c.post(
            url + "/activities",
            json={
                "activity": "chat",
                "prompt": "index",
                "request_id": "cancel",
                "material_ids": req["material_ids"],
            },
        ).json()
        route = url + "/activities/" + job["id"]
        responses = []
        worker = Thread(target=lambda: responses.append(c.post(route + "/advance")))
        worker.start()
        try:
            assert entered.wait(10)
            assert c.post(route + "/cancel").json()["state"] == "canceled"
        finally:
            finish.set()
            worker.join(10)
        assert responses[0].status_code == 409
        assert c.get(route).json()["output"] == {}
        assert c.get(route + "/file").status_code == 404
        assert c.get(url).json()["turns"] == []


def test_chat_clarification_and_display_have_separate_write_boundaries(tmp_path):
    class Tutor(ActivityAuthor):
        def compose(self, **kwargs):
            if kwargs["context"]["prompt"] == "which?":
                return {"kind": "clarification", "text": "Which observation?", "sources": []}
            return super().compose(**kwargs)

    with TestClient(create_app(tmp_path, Tutor()), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        qid = c.get(url).json()["question"]["question_id"]
        spec = {
            "activity": "chat",
            "session_id": "s",
            "material_ids": req["material_ids"],
            "objective_id": req["objective_id"],
            "question_id": qid,
        }
        for prompt, status in [("which?", 422), ("index", 200)]:
            job = c.post(
                url + "/activities", json=spec | {"request_id": prompt, "prompt": prompt}
            ).json()
            route = url + "/activities/" + job["id"]
            expected = "awaiting_answer" if prompt == "which?" else "completed"
            assert c.post(route + "/advance").json()["state"] == expected
            opened = c.post(route + "/display", json={"delivery": "uncertain"})
            assert opened.status_code == status
            if status == 200:
                assert (
                    c.post(route + "/display", json={"delivery": "delivered"}).json()["id"]
                    == opened.json()["id"]
                )
        assert c.get(url).json()["turns"] == []


def test_legacy_chat_receipt_follows_the_viewer_and_preserves_an_earlier_attempt(tmp_path):
    import json
    from contextlib import closing

    from test_quiz_workflow import FixedAuthor

    from zhibu.db import connect

    with TestClient(create_app(tmp_path, FixedAuthor()), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        card = c.post(
            url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]}
        ).json()["questions"][0]
        body = {
            "activity": "chat",
            "objective_id": req["objective_id"],
            "question_id": card["question_id"],
            "session_id": "author",
            "prompt": "index",
            "material_ids": req["material_ids"],
            "request_id": "legacy",
        }
        job = c.post(url + "/activities", json=body).raise_for_status().json()
        route = url + "/activities/" + job["id"]
        answer = {
            "answer": "A",
            "question_id": card["question_id"],
            "objective_id": req["objective_id"],
            "material_ids": req["material_ids"],
            "session_id": "viewer",
            "submission_id": "before",
        }
        first = c.post(url + "/turns", json=answer).raise_for_status().json()
        assert first["status"] == "independent"
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE activity_runs SET state='completed',output=? WHERE id=?",
                (json.dumps({"text": "Read the label.", "sources": []}), job["id"]),
            )
        assert c.post(url + "/activities", json=body).json()["output"]["kind"] == "answer"
        for delivery in ("uncertain", "delivered"):
            c.post(
                route + "/display", json={"delivery": delivery, "session_id": "viewer"}
            ).raise_for_status()
        assert c.post(url + "/turns", json=answer).json() == first
        assert (
            c.post(url + "/turns", json=answer | {"submission_id": "after"}).json()["status"]
            == "assisted"
        )
        assert (
            c.post(
                url + "/turns", json=answer | {"submission_id": "unseen", "session_id": "author"}
            ).json()["status"]
            == "independent"
        )


def test_chat_budget_rejects_oversized_attachments_before_generation(tmp_path):
    author = ActivityAuthor()
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        attachments = [
            c.post(url + "/attachments?session_id=s", files={"file": (name, b"test " * 3200)})
            .raise_for_status()
            .json()["id"]
            for name in ("one.txt", "two.txt")
        ]
        job = (
            c.post(
                url + "/activities",
                json={
                    "activity": "chat",
                    "session_id": "s",
                    "material_ids": req["material_ids"],
                    "attachment_ids": attachments,
                    "request_id": "budget",
                    "prompt": "index",
                },
            )
            .raise_for_status()
            .json()
        )
        result = c.post(url + "/activities/" + job["id"] + "/advance").raise_for_status().json()
        assert result["state"] == "failed" and "预算" in result["error"]
        assert result["output"] == {} and author.contexts == []


def test_new_project_chat_pins_default_goal_and_replays_implicit_request(tmp_path):
    author = ActivityAuthor()
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        spec = {
            "activity": "chat",
            "request_id": "default",
            "prompt": "index",
            "material_ids": req["material_ids"],
        }
        created = c.post(url + "/activities", json=spec).raise_for_status().json()
        assert created["objective_id"] == req["objective_id"]
        assert c.post(url + "/activities", json=spec).raise_for_status().json() == created
        done = c.post(url + "/activities/" + created["id"] + "/advance").raise_for_status().json()
        assert done["state"] == "completed" and author.contexts[0][1]["goal"] == "index"


def test_reading_and_saved_chat_reopen_original_parser_after_reindex(tmp_path, monkeypatch):
    from zhibu.materials import library

    author = ActivityAuthor()
    with TestClient(create_app(tmp_path, author), base_url="http://localhost") as c:
        url, req = setup_quiz(c)
        [material] = c.get(url + "/materials").json()
        mid, version = material["id"], material["version"]
        unit = f"{url}/materials/{mid}/versions/{version}/units/1"
        first = c.get(unit).json()["blocks"][0]["id"]
        pointer = {"material_id": mid, "version": version, "unit": 1, "passage_id": first}
        c.put(url + "/reading", json=pointer).raise_for_status()
        job = (
            c.post(
                url + "/activities",
                json={
                    "activity": "chat",
                    "prompt": "index",
                    "request_id": "parser",
                    "material_ids": [mid],
                    "source": pointer,
                },
            )
            .raise_for_status()
            .json()
        )
        signature = library.parser_version
        old_parser = signature("txt")
        monkeypatch.setattr(
            library, "parser_version", lambda fmt: "new-text" if fmt == "txt" else signature(fmt)
        )
        c.post(url + "/materials", files={"file": ("index.txt", TEXT.encode())}).raise_for_status()
        assert c.get(unit).json()["blocks"][0]["id"] != first
        resumed = c.get(url + "/reading").raise_for_status().json()
        assert resumed["passage_id"] == first and resumed["parser"] == old_parser
        answer = c.post(url + "/activities/" + job["id"] + "/advance").raise_for_status().json()
        assert (
            answer["state"] == "completed" and answer["output"]["sources"][0]["passage_id"] == first
        )
