from chat_activity_client import chat_client, prepare_chat, search_index
from fastapi.testclient import TestClient
from test_chat_tool_planning import ModelScript
from test_quiz_workflow import TEXT, setup_quiz

from study_route.app import create_app


class ActivityAuthor:
    def __init__(self):
        self.contexts = []

    def compose(self, *, name, instructions, context, schema):
        self.contexts.append((name, context))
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
    from test_activity_runs import observed, submit

    url, req = prepare_chat(tmp_path)
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, req["material_ids"], script=script, private=True) as client:
        upload = (
            client.post(url + "/attachments", files={"file": ("note.txt", b"Synthetic attachment")})
            .raise_for_status()
            .json()
        )
        body = dict(
            activity="chat",
            request_id="note",
            prompt="index",
            session_id=upload["session_id"],
            attachment_ids=[upload["id"]],
            material_ids=req["material_ids"],
        )
        assert (
            client.post(url + "/activities", json=body | {"session_id": "wrong"}).status_code == 404
        )
        run = submit(client, url, body)
        observed(client, run, "completed")
        assert (
            client.get(run.replace("/runs/activity/", "/activities/")).json()["output"]["sources"][
                0
            ]["quote"]
            == TEXT
        )
        assert "Synthetic attachment" in str(script.packets[0]["attachments"])
        assert (
            len(client.get(url + "/materials").json()) == 1
            and client.get(url).json()["turns"] == []
        )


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
    monkeypatch.setenv("STUDYROUTE_ACTIVITIES", "book, chat")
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
    import json

    from test_activity_runs import observed, submit

    url, quiz = prepare_chat(tmp_path)
    script = ModelScript(lambda p, s: None)
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        (material,) = c.get(url + "/materials").json()
        mid, version = material["id"], material["version"]
        pointer = dict(
            material_id=mid,
            version=version,
            unit=1,
            passage_id=c.get(f"{url}/materials/{mid}/versions/{version}/units/1").json()["blocks"][
                0
            ]["id"],
        )
        spec = dict(
            activity="chat",
            objective_id=quiz["objective_id"],
            material_ids=[mid],
            editions={mid: version},
            source=pointer,
            session_id="reader",
        )
        parent = None
        for i in range(7):
            body = spec | {
                "request_id": str(i),
                "prompt": f"Clarify item {i}",
                "parent_run_id": parent,
            }
            run = submit(c, url, body)
            observed(c, run, "completed")
            parent = run.rsplit("/", 1)[1]
            detail = c.get(url + "/activities/" + parent).json()
            assert detail["output"]["sources"][0]["passage_id"] == pointer["passage_id"]
            packet = script.packets[-2]
            assert packet["goal"] == "index" and [p["id"] for p in packet["passages"]] == [
                pointer["passage_id"]
            ]
            # These short parent turns all fit. The limit applies to serialized
            # history together with its quotes, not to a fixed turn count.
            assert (
                sum(
                    len(json.dumps(x, ensure_ascii=False))
                    for x in (packet["history"], packet.get("previous_quotes", []))
                )
                <= 6000
            )
            assert [h["prompt"] for h in packet["history"]] == [
                f"Clarify item {j}" for j in range(i)
            ]
            assert submit(c, url, body) == run and script.plan_calls == i + 1
        assert (
            c.post(
                url + "/activities", json=body | {"request_id": "other", "session_id": "else"}
            ).status_code
            == 409
        )
        c.post(
            url + "/materials", files={"file": ("index.txt", b"Different edition.")}
        ).raise_for_status()
        assert (
            c.post(
                url + "/activities",
                json=spec | {"request_id": "stale", "prompt": "Continue", "parent_run_id": parent},
            ).status_code
            == 409
        )
        assert c.get(url).json()["turns"] == []


def test_chat_clarification_and_display_have_separate_write_boundaries(tmp_path):
    from test_activity_runs import observed, submit

    url, req = prepare_chat(tmp_path)

    def plan(packet, script):
        if packet["prompt"] == "which?":
            return {
                "tool": "ask_user",
                "arguments": {
                    "questions": [{"question_id": "detail", "text": "Which observation?"}]
                },
            }
        return search_index(packet, script)

    with chat_client(tmp_path, url, req["material_ids"], script=ModelScript(plan)) as c:
        qid = c.get(url).json()["question"]["question_id"]
        for prompt, state, status in [("which?", "waiting", 422), ("index", "completed", 200)]:
            run = submit(
                c,
                url,
                dict(
                    activity="chat",
                    session_id=prompt,
                    material_ids=req["material_ids"],
                    objective_id=req["objective_id"],
                    question_id=qid,
                    request_id=prompt,
                    prompt=prompt,
                ),
            )
            observed(c, run, state)
            route = run.replace("/runs/activity/", "/activities/") + "/display"
            opened = c.post(route, json={"delivery": "uncertain"})
            assert opened.status_code == status
            if status == 200:
                assert (
                    c.post(route, json={"delivery": "delivered"}).json()["id"]
                    == opened.json()["id"]
                )
        assert c.get(url).json()["turns"] == []


def test_chat_receipt_follows_the_viewer_and_preserves_an_earlier_attempt(tmp_path):
    from test_activity_runs import observed, submit
    from test_quiz_workflow import FixedAuthor

    with TestClient(
        create_app(tmp_path, FixedAuthor(), research_sources={}), base_url="http://localhost"
    ) as setup:
        url, req = setup_quiz(setup)
        card = (
            setup.post(url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]})
            .raise_for_status()
            .json()["questions"][0]
        )
    with chat_client(tmp_path, url, req["material_ids"]) as c:
        body = dict(
            activity="chat",
            objective_id=req["objective_id"],
            question_id=card["question_id"],
            session_id="author",
            prompt="index",
            material_ids=req["material_ids"],
            request_id="help",
        )
        run = submit(c, url, body)
        observed(c, run, "completed")
        route = run.replace("/runs/activity/", "/activities/")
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
        assert c.get(route).json()["output"]["sources"][0]["quote"] == TEXT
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
    url, req = prepare_chat(tmp_path)
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, req["material_ids"], script=script, private=True) as c:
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
        from test_activity_runs import observed

        run = url + "/runs/activity/" + job["id"]
        result = observed(c, run, "failed")
        native = url.replace("/api/projects/", "/api/v2/projects/") + "/turns/" + job["id"]
        assert c.get(native).json()["reason"] == "model_input_budget_exhausted"
        assert result["state"] == "failed" and not script.stages
        assert not c.get(url + "/activities/" + job["id"]).json()["output"]


def test_new_project_chat_pins_default_goal_and_replays_implicit_request(tmp_path):
    from test_activity_runs import observed

    url, req = prepare_chat(tmp_path)
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, req["material_ids"], script=script) as c:
        body = dict(
            activity="chat", request_id="default", prompt="index", material_ids=req["material_ids"]
        )
        created = c.post(url + "/activities", json=body).raise_for_status().json()
        assert created["objective_id"] == req["objective_id"]
        observed(c, url + "/runs/activity/" + created["id"], "completed")
        assert (
            c.post(url + "/activities", json=body).raise_for_status().json()["id"] == created["id"]
        )
        assert script.plan_calls == 2 and all(
            p["goal"] == "index" for p in script.packets if "stage" not in p
        )


def test_reading_keeps_original_parser_and_queued_chat_rejects_changed_passage(
    tmp_path, monkeypatch
):
    from test_activity_runs import observed

    from study_route.materials import library

    url, req = prepare_chat(tmp_path)
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, req["material_ids"], script=script, start_worker=False) as c:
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
    with chat_client(tmp_path, url, req["material_ids"], script=script) as c:
        from test_agent_loop import resume

        resume(tmp_path, url.rsplit("/", 1)[1])
        page = observed(c, url + "/runs/activity/" + job["id"], "failed")
        assert page["reason"] == "scope_changed" and not script.stages
        detail = c.get(url + "/activities/" + job["id"]).raise_for_status().json()
        assert detail["source"]["passage_id"] == first and not detail["output"]
