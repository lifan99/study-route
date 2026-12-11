"""WF-01 activity API. Only the model transport is simulated."""

import json
import time
from contextlib import closing
from threading import Event

import httpx
from test_activity_jobs import ActivityAuthor
from test_app import api
from test_quiz_workflow import TEXT, setup_quiz
from test_solve_research import Writer

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.db import connect


def observed(client, endpoint, state):
    deadline = time.monotonic() + 5
    while True:
        page = client.get(endpoint).raise_for_status().json()
        if page["state"] == state:
            return page
        assert page["state"] in {"queued", "running"} and time.monotonic() < deadline, page
        time.sleep(0.01)


def submit(client, url, spec):
    response = client.post(url + "/runs/activity", json=spec)
    assert response.status_code == 202, response.text
    return url + "/runs/activity/" + response.json()["run_id"]


def test_book_replays_wait_and_confirms_only_the_observed_stage_after_reopen(tmp_path):
    class Author(ActivityAuthor):
        def compose(self, **kw):
            if kw["name"] == "book_chapter":
                return {
                    "text": kw["context"]["chapter"],
                    "sources": [{"passage_id": kw["context"]["passages"][0]["id"], "quote": TEXT}],
                }
            return super().compose(**kw)

    author = Author()
    with api(tmp_path, author) as client:
        url, quiz = setup_quiz(client)
        spec = dict(
            request_id="book",
            activity="book",
            prompt="private book",
            material_ids=quiz["material_ids"],
        )
        endpoint = submit(client, url, spec)
        proposal = observed(client, endpoint, "waiting")
        assert proposal["has_checkpoint"] and proposal["usage"] == {}
        assert [e["state"] for e in proposal["events"]] == ["queued", "running", "waiting"]
        assert submit(client, url, spec) == endpoint
        assert (
            client.post(url + "/runs/activity", json=spec | {"prompt": "changed"}).status_code
            == 409
        )
        assert client.get(endpoint + "?after=4").status_code == 409
        assert client.get(endpoint + "?after=3").json()["events"] == []
        other, _ = setup_quiz(client)
        foreign = endpoint.replace(url, other)
        for action in ("cancel", "retry?after=3", "confirm-proposal?after=3"):
            assert client.post(foreign + "/" + action).status_code == 404
        assert client.get(foreign).status_code == 404
        assert client.post(endpoint + "/confirm?after=3").status_code == 409
    with api(tmp_path, author) as client:
        assert client.get(endpoint).json() == proposal
        client.post(endpoint + "/confirm-proposal?after=3").raise_for_status()
        outline = observed(client, endpoint, "waiting")
        assert outline["last_seq"] > 3
        assert client.post(endpoint + "/confirm?after=3").status_code == 409
        assert client.post(endpoint + "/confirm-proposal?after=3").status_code == 409
        client.post(endpoint + "/confirm?after=" + str(outline["last_seq"])).raise_for_status()
        done = observed(client, endpoint, "completed")
        assert all(s not in json.dumps(done) for s in ("private book", TEXT))
        details = client.get(endpoint.replace("/runs/activity/", "/activities/")).json()
        assert [c["title"] for c in details["output"]["chapters"]] == [
            "Using a label",
            "Following an address",
        ]
        assert submit(client, url, spec) == endpoint
        assert client.get(endpoint).json() == done


def test_actual_http_usage_survives_failed_validation_retry_and_canceled_late_output(tmp_path):
    entered, release = Event(), Event()
    attempts = []

    def respond(request):
        context = json.loads(json.loads(request.content)["messages"][1]["content"])
        attempts.append(context["prompt"])
        if len(attempts) == 1:
            raw = '{"text":"private wrong data"}'
        else:
            entered.set()
            assert release.wait(10)
            raw = json.dumps({"steps": ["late output"]})
        return httpx.Response(
            200,
            json={
                "usage": {"total_tokens": 11},
                "choices": [{"finish_reason": "stop", "message": {"content": raw}}],
            },
        )

    model = OpenAICompatibleModel(
        base_url="http://localhost/v1", model="controlled", transport=httpx.MockTransport(respond)
    )
    with api(tmp_path, model) as client:
        url, quiz = setup_quiz(client)
        spec = dict(
            request_id="meter",
            activity="solve",
            prompt="private index prompt",
            material_ids=quiz["material_ids"],
        )
        endpoint = submit(client, url, spec)
        failed = observed(client, endpoint, "failed")
        assert failed["usage"] == {"total_tokens": 11} and not failed["has_checkpoint"]
        assert "private" not in json.dumps(failed)
        after = str(failed["last_seq"])
        try:
            client.post(endpoint + "/retry?after=" + after).raise_for_status()
            assert entered.wait(5)
            assert client.get(endpoint).json()["state"] == "running"
            assert submit(client, url, spec) == endpoint
            assert client.post(endpoint + "/retry?after=" + after).status_code == 409
            stop = client.post(endpoint + "/cancel").raise_for_status().json()
            assert stop["state"] == "canceled"
        finally:
            release.set()
        deadline = time.monotonic() + 5
        while client.get(endpoint).json()["usage"] != {"total_tokens": 22}:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        latest = client.get(endpoint).json()
        assert (latest["state"], latest["last_seq"]) == ("canceled", stop["last_seq"])
        assert client.post(endpoint + "/cancel").json() == latest
        assert client.post(endpoint + "/retry?after=" + str(latest["last_seq"])).status_code == 409
        assert (
            client.get(endpoint.replace("/runs/activity/", "/activities/")).json()["output"] == {}
        )
        assert len(attempts) == 2


def test_legacy_committed_step_and_expired_owner_resume_without_repeating_work(tmp_path):
    with api(tmp_path, Writer()) as client:
        url, quiz = setup_quiz(client)
        spec = dict(
            request_id="legacy", activity="solve", prompt="index", material_ids=quiz["material_ids"]
        )
        job = client.post(url + "/activities", json=spec).json()["id"]
        details = url + "/activities/" + job
        client.post(details + "/advance").raise_for_status()
        before = client.post(details + "/advance").json()["output"]["steps"]
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE activity_runs SET state='running',owner='lost',lease_until=0 WHERE id=?",
                (job,),
            )
            db.execute(
                "INSERT INTO activity_events(run_id,seq,state,occurred_at) VALUES(?,6,'running',0)",
                (job,),
            )
    with api(tmp_path, Writer()) as client:
        endpoint = url + "/runs/activity/" + job
        old = client.get(endpoint).json()
        assert old.get("state") == "interrupted" and old["has_checkpoint"]
        assert client.get(details).json()["output"]["steps"] == before
        client.post(endpoint + "/retry?after=6").raise_for_status()
        done = observed(client, endpoint, "completed")
        assert done["usage"] == {} and done["run_id"] == job
        output = client.get(details).json()["output"]["steps"]
        assert output[:1] == before and [s["title"] for s in output] == [
            "Find label",
            "Read address",
        ]


def test_completed_report_with_source_gaps_projects_partial(tmp_path):
    class LocalReport(Writer):
        def compose(self, **kw):
            if kw["name"] == "research_section" and kw["context"]["topic"] == "Lookup":
                return {
                    "text": "A usable result",
                    "gap": "",
                    "sources": [{"passage_id": kw["context"]["passages"][0]["id"], "quote": TEXT}],
                }
            return super().compose(**kw)

    with api(tmp_path, LocalReport()) as client:
        url, quiz = setup_quiz(client)
        endpoint = submit(
            client,
            url,
            dict(
                request_id="report",
                activity="research",
                prompt="index",
                material_ids=quiz["material_ids"],
            ),
        )
        result = observed(client, endpoint, "partial")
        assert result["reason"] and result["has_checkpoint"]
        assert (
            client.get(endpoint.replace("/runs/activity/", "/activities/"))
            .json()
            .get("workflow_state")
            == "partial"
        )
        assert result["events"][-1]["state"] == "partial"
        assert (
            client.get(
                endpoint.replace("/runs/activity/", "/activities/") + "/download"
            ).status_code
            == 200
        )


def test_retry_budget_is_durable_across_a_full_event_page(tmp_path):
    with api(tmp_path, Writer()) as client:
        url, quiz = setup_quiz(client)
        job = client.post(
            url + "/activities",
            json=dict(
                request_id="budget",
                activity="solve",
                prompt="index",
                material_ids=quiz["material_ids"],
            ),
        ).json()["id"]
        endpoint = url + "/runs/activity/" + job
        with closing(connect(tmp_path)) as db, db:
            db.executemany(
                "INSERT INTO activity_events(run_id,seq,state,occurred_at) VALUES(?,?,?,0)",
                [(job, i, "running" if i % 2 == 0 else "failed") for i in range(2, 128)],
            )
            db.execute("UPDATE activity_runs SET state='failed' WHERE id=?", (job,))
        client.post(endpoint + "/retry?after=127").raise_for_status()
        stopped = observed(client, endpoint, "partial")
        assert stopped["reason"] == "budget_exhausted" and stopped["has_checkpoint"]
        assert stopped["has_more"] and stopped["cursor"] == 100
        tail = client.get(endpoint + "?after=100").json()
        assert [e["seq"] for e in tail["events"]] == list(range(101, tail["last_seq"] + 1))
        assert client.post(endpoint + "/retry?after=" + str(tail["last_seq"])).status_code == 409
        assert (
            client.get(endpoint.replace("/runs/activity/", "/activities/")).json()["output"][
                "steps"
            ]
            == []
        )


def test_expired_claim_cannot_publish_after_reporting_interruption_without_a_takeover(tmp_path):
    from threading import Thread

    entered, finish = Event(), Event()

    class Slow(Writer):
        def compose(self, **kw):
            entered.set()
            assert finish.wait(10)
            return super().compose(**kw)

    with api(tmp_path, Slow()) as client:
        url, quiz = setup_quiz(client)
        spec = dict(
            request_id="expired",
            activity="solve",
            prompt="private",
            material_ids=quiz["material_ids"],
        )
        job = client.post(url + "/activities", json=spec).json()["id"]
        legacy = url + "/activities/" + job
        endpoint = url + "/runs/activity/" + job
        replies = []
        worker = Thread(target=lambda: replies.append(client.post(legacy + "/advance")))
        worker.start()
        try:
            assert entered.wait(5)
            running = client.get(endpoint).json()
            assert (
                client.post(endpoint + "/retry?after=" + str(running["last_seq"])).status_code
                == 409
            )
            with closing(connect(tmp_path)) as db, db:
                db.execute("UPDATE activity_runs SET lease_until=0 WHERE id=?", (job,))
            interrupted = client.get(endpoint).json()
            assert interrupted["state"] == "interrupted"
        finally:
            finish.set()
            worker.join(5)
        assert replies[0].status_code == 409
        assert client.get(endpoint).json() == interrupted
        assert client.get(legacy).json()["output"] == {}
        assert client.get(url).json()["turns"] == []


def test_old_report_without_usable_sources_replays_only_its_verifiable_state(tmp_path):
    with api(tmp_path, Writer()) as client:
        url, quiz = setup_quiz(client)
        spec = dict(
            request_id="old-report",
            activity="research",
            prompt="private",
            material_ids=quiz["material_ids"],
        )
        job = client.post(url + "/activities", json=spec).json()["id"]
        endpoint = url + "/runs/activity/" + job
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE activity_runs SET state='completed',output=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "sections": [
                                {
                                    "title": "Question",
                                    "text": "",
                                    "gap": "No data",
                                    "sources": [],
                                    "external_sources": [],
                                }
                            ]
                        }
                    ),
                    job,
                ),
            )
            db.execute("DELETE FROM activity_events WHERE run_id=?", (job,))
        legacy = endpoint.replace("/runs/activity/", "/activities/")
        assert client.get(legacy + "/download").status_code == 422
        detail = client.get(legacy).json()
        assert (
            detail["workflow_state"] == "failed"
            and detail["output"]["sections"][0]["gap"] == "No data"
        )
        assert client.get(url + "/activities").json()[0]["workflow_state"] == "failed"
        page = client.get(endpoint).json()
        assert page["state"] == "failed" and page["reason"] == "missing_evidence"
        assert page["has_checkpoint"] and page["events"] == [] and page["last_seq"] == 0
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "INSERT INTO activity_events(run_id,seq,state,occurred_at) VALUES(?,1,'completed',0)",
                (job,),
            )
        page = client.get(endpoint).json()
        assert page["events"] == [{"seq": 1, "state": "failed"}]
        assert page["usage"] == {}


def test_cancel_between_research_tools_stops_the_next_provider_and_author(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    from study_route.app import create_app

    entered, release = Event(), Event()
    calls = []

    def papers(topic):
        calls.append("papers")
        entered.set()
        assert release.wait(8)
        return []

    def web(topic):
        calls.append("web")
        return []

    class Researcher(Writer):
        def compose(self, **kw):
            calls.append(kw["name"])
            return super().compose(**kw)

    app = create_app(tmp_path, Researcher(), research_sources={"papers": papers, "web": web})
    with TestClient(app, base_url="http://localhost") as c, ThreadPoolExecutor(1) as pool:
        url, quiz = setup_quiz(c)
        spec = dict(
            request_id="research",
            activity="research",
            prompt="index",
            material_ids=quiz["material_ids"],
            tools=["materials", "papers", "web"],
        )
        job = c.post(url + "/activities", json=spec).json()["id"]
        legacy = url + "/activities/" + job
        plan = c.post(legacy + "/advance").json()["output"]
        task = pool.submit(c.post, legacy + "/advance")
        try:
            assert entered.wait(5)
            assert c.post(url + "/runs/activity/" + job + "/cancel").json()["state"] == "canceled"
        finally:
            release.set()
        assert task.result().status_code == 409
        assert c.get(legacy).json()["output"] == plan
        assert calls == ["research_plan", "papers"]


def test_legacy_advance_between_automatic_steps_does_not_strand_the_queue(tmp_path, monkeypatch):
    from study_route.activities import jobs

    entered, release, worker_done = Event(), Event(), Event()
    original = jobs.drive

    def delayed(*args):
        entered.set()
        assert release.wait(8)
        try:
            original(*args)
        finally:
            worker_done.set()

    monkeypatch.setattr(jobs, "drive", delayed)
    with api(tmp_path, Writer()) as c:
        url, quiz = setup_quiz(c)
        spec = dict(
            request_id="two-entries",
            activity="solve",
            prompt="index",
            material_ids=quiz["material_ids"],
        )
        endpoint = submit(c, url, spec)
        try:
            assert entered.wait(5)
            c.post(
                endpoint.replace("/runs/activity/", "/activities/") + "/advance"
            ).raise_for_status()
        finally:
            release.set()
        assert worker_done.wait(5)
        assert c.get(endpoint).json()["state"] == "completed"


def test_queued_run_reports_revoked_permission_and_rejects_out_of_range_cursor(
    tmp_path, monkeypatch
):
    from fastapi.testclient import TestClient

    from study_route.activities import jobs
    from study_route.app import create_app

    enabled = {"solve"}
    original = jobs.drive
    finished = Event()

    def revoked(*args):
        enabled.clear()
        try:
            original(*args)
        finally:
            finished.set()

    monkeypatch.setattr(jobs, "drive", revoked)
    app = create_app(tmp_path, Writer(), enabled_activities=enabled, research_sources={})
    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as c:
        url, quiz = setup_quiz(c)
        endpoint = submit(
            c,
            url,
            dict(
                request_id="revoked",
                activity="solve",
                prompt="index",
                material_ids=quiz["material_ids"],
            ),
        )
        assert finished.wait(4)
        page = c.get(endpoint).json()
        assert (page["state"], page["reason"], page["has_checkpoint"]) == (
            "failed",
            "scope_changed",
            False,
        )
        assert c.get(endpoint + "?after=" + str(2**64)).status_code == 409


def test_orphaned_automatic_queue_requires_retry_after_dispatch_lease_expires(
    tmp_path, monkeypatch
):
    from study_route.activities import jobs

    with api(tmp_path, Writer()) as c:
        url, quiz = setup_quiz(c)
        with monkeypatch.context() as startup:
            startup.setattr(jobs, "drive", lambda *args: None)
            endpoint = submit(
                c,
                url,
                dict(
                    request_id="orphan",
                    activity="solve",
                    prompt="index",
                    material_ids=quiz["material_ids"],
                ),
            )
            job = endpoint.rsplit("/", 1)[1]
            cursor = c.get(endpoint).json()["last_seq"]
            assert c.post(endpoint + "/retry?after=" + str(cursor)).status_code == 409
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE activity_runs SET lease_until=0 WHERE id=?", (job,))
    with api(tmp_path, Writer()) as c:
        assert c.get(endpoint).json()["state"] == "interrupted"
        assert (
            c.post(endpoint.replace("/runs/activity/", "/activities/") + "/advance").json()["state"]
            == "interrupted"
        )
        assert c.get(endpoint).json()["last_seq"] == cursor
        c.post(endpoint + "/retry?after=" + str(cursor)).raise_for_status()
        assert observed(c, endpoint, "completed")["has_checkpoint"]


def test_old_confirmation_continues_an_automatically_run_book(tmp_path):
    with api(tmp_path, ActivityAuthor()) as c:
        url, quiz = setup_quiz(c)
        endpoint = submit(
            c,
            url,
            dict(
                request_id="book-confirm",
                activity="book",
                prompt="index",
                material_ids=quiz["material_ids"],
            ),
        )
        waiting = observed(c, endpoint, "waiting")
        legacy = endpoint.replace("/runs/activity/", "/activities/")
        assert c.post(legacy + "/confirm-proposal").status_code == 409
        assert c.post(legacy + "/confirm-proposal?after=0").status_code == 409
        c.post(legacy + "/confirm-proposal?after=" + str(waiting["last_seq"])).raise_for_status()
        outline = observed(c, endpoint, "waiting")
        assert outline["reason"] == "confirm_outline"


def test_legacy_advance_cannot_restart_an_automatic_failure_without_explicit_retry(tmp_path):
    from study_route.agent.model import ModelUnavailable

    class Flaky(Writer):
        available = False

        def compose(self, **kw):
            if not self.available:
                raise ModelUnavailable("unavailable")
            return super().compose(**kw)

    author = Flaky()
    with api(tmp_path, author) as c:
        url, quiz = setup_quiz(c)
        endpoint = submit(
            c,
            url,
            dict(
                request_id="old-retry",
                activity="solve",
                prompt="index",
                material_ids=quiz["material_ids"],
            ),
        )
        failed = observed(c, endpoint, "failed")
        author.available = True
        legacy = endpoint.replace("/runs/activity/", "/activities/")
        assert c.post(legacy + "/cancel").raise_for_status().json()["state"] == "failed"
        assert c.get(endpoint).json() == failed
        for suffix in ("", "?after=" + str(failed["last_seq"])):
            assert (
                c.post(legacy + "/advance" + suffix).raise_for_status().json()["state"] == "failed"
            )
            assert c.get(endpoint).json() == failed
        c.post(endpoint + "/retry?after=" + str(failed["last_seq"])).raise_for_status()
        assert observed(c, endpoint, "completed")["has_checkpoint"]


def test_revoked_activity_does_not_publish_the_returning_solve_plan(tmp_path):
    from fastapi.testclient import TestClient

    from study_route.app import create_app

    entered, release = Event(), Event()

    class Delayed(Writer):
        def compose(self, **kw):
            entered.set()
            assert release.wait(8)
            return super().compose(**kw)

    enabled = {"solve"}
    app = create_app(tmp_path, Delayed(), enabled_activities=enabled, research_sources={})
    with TestClient(app, base_url="http://localhost") as c:
        url, quiz = setup_quiz(c)
        endpoint = submit(
            c,
            url,
            dict(
                request_id="revoked-late",
                activity="solve",
                prompt="private index",
                material_ids=quiz["material_ids"],
            ),
        )
        try:
            assert entered.wait(4)
            enabled.clear()
        finally:
            release.set()
        failure = observed(c, endpoint, "failed")
        assert failure["reason"] == "scope_changed" and not failure["has_checkpoint"]
        assert c.get(endpoint.replace("/runs/activity/", "/activities/")).json()["output"] == {}
        assert c.get(url).json()["turns"] == []


def test_stopped_diagram_does_not_start_a_local_render_after_model_returns(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from test_learning_media import MediaAuthor

    from study_route.activities import media

    entered, finish, rendered = Event(), Event(), Event()

    class Late(MediaAuthor):
        def compose(self, **kw):
            entered.set()
            assert finish.wait(8)
            return super().compose(**kw)

    def renderer(*args):
        rendered.set()
        return b"fixture"

    monkeypatch.setattr(media, "render_diagram", renderer)
    with api(tmp_path, Late()) as c, ThreadPoolExecutor(1) as pool:
        url, quiz = setup_quiz(c)
        spec = dict(
            request_id="render",
            activity="diagram",
            prompt="index",
            material_ids=quiz["material_ids"],
        )
        job = c.post(url + "/activities", json=spec).json()["id"]
        legacy = url + "/activities/" + job
        request = pool.submit(c.post, legacy + "/advance")
        try:
            assert entered.wait(5)
            c.post(url + "/runs/activity/" + job + "/cancel").raise_for_status()
        finally:
            finish.set()
        assert request.result().status_code == 409
        assert not rendered.is_set() and c.get(legacy + "/file").status_code == 404


def test_chat_disabled_at_startup_rejects_new_work(tmp_path, monkeypatch):
    from chat_activity_client import chat_client, prepare_chat
    from test_chat_tool_planning import ModelScript, answer_plan

    url, _ = prepare_chat(tmp_path)
    script = ModelScript(answer_plan)
    monkeypatch.setenv("ZHIBU_ACTIVITIES", "book")
    with chat_client(tmp_path, url, script=script) as c:
        capabilities = c.get(url + "/capabilities").raise_for_status().json()
        assert next(cap["enabled"] for cap in capabilities if cap["name"] == "chat") is False
        response = c.post(
            url + "/runs/activity",
            json=dict(activity="chat", request_id="disabled", prompt="Synthetic general question"),
        )
        assert response.status_code == 403, response.text
        assert c.get(url + "/activities").raise_for_status().json() == []
        assert script.stages == []


def test_cancel_inflight_chat_does_not_publish_returning_answer(tmp_path, monkeypatch):
    from chat_activity_client import chat_client, prepare_chat
    from test_chat_tool_planning import ModelScript, answer_plan

    from study_route.runtime.service import TurnService

    url, _ = prepare_chat(tmp_path)
    entered, release, settled = Event(), Event(), Event()
    finish = TurnService.finish

    def observe_finished(service, claim, result):
        value = finish(service, claim, result)
        settled.set()
        return value

    monkeypatch.setattr(TurnService, "finish", observe_finished)

    def answer(packet):
        entered.set()
        assert release.wait(8)
        return {"text": "CANCELED-ANSWER", "citations": []}

    script = ModelScript(answer_plan, answer=answer)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(
            c,
            url,
            dict(activity="chat", request_id="canceled", prompt="Synthetic general question"),
        )
        try:
            assert entered.wait(5)
            stopped = c.post(run + "/cancel").raise_for_status().json()
            assert stopped["state"] == "canceled"
        finally:
            release.set()
        assert settled.wait(5)
        page = observed(c, run, "canceled")
        assert page["last_seq"] == stopped["last_seq"]
        assert not c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert c.get(url).json()["turns"] == []
        assert script.stages == ["plan", "answer"]
