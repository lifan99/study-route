"""Use the real solve workflow, a loopback schema endpoint and independent worker processes."""

import json
import multiprocessing
from contextlib import closing
from threading import Event

import pytest
from e2e.study_provider import provider
from fastapi.testclient import TestClient
from test_agent import envelope
from test_quiz_workflow import TEXT, setup_quiz
from test_runtime_kernel import BASE, observed, urls

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.db import connect


def application(root, model, permits=lambda *_: True, **options):
    return create_app(
        root, model, solve_v2=True, activity_permits=permits, research_sources={}, **options
    )


def stage(name, packet):
    context = json.loads(packet["messages"][-1]["content"])
    if name == "solve_plan":
        return {"steps": ["first", "condition"]}
    if context["current"] == "condition":
        return {
            "text": "cannot use",
            "sources": [],
            "remaining": ["replacement"],
            "blocked": "conflict",
        }
    p = context["passages"][0]
    return {
        "text": context["current"] + " result",
        "remaining": [],
        "sources": [{"passage_id": p["id"], "quote": TEXT}],
    }


def seed(c):
    old, req = setup_quiz(c)
    card = c.get(old).json()["question"]
    spec = {
        "activity": "solve",
        "request_id": "original",
        "prompt": card["prompt"],
        "tools": ["materials"],
        "objective_id": card["objective_id"],
        "question_id": card["question_id"],
        "material_ids": req["material_ids"],
    }
    return old, spec


def crashed(root, endpoint, pipe):
    from unittest.mock import patch

    from study_route.activities.durable import Author

    compose = Author.compose

    def barrier(self, **kw):
        if kw["context"].get("current") == "condition":
            pipe.send("first step committed")
            pipe.recv()
        return compose(self, **kw)

    with patch.object(Author, "compose", barrier):
        model = OpenAICompatibleModel(base_url=endpoint, model="fixed")
        with TestClient(application(root, model, runtime_lease_seconds=1.2), base_url=BASE) as c:
            old, spec = seed(c)
            result = c.post(old + "/runs/activity", json=spec).raise_for_status().json()
            pipe.send((old, spec, result["run_id"]))
            multiprocessing.Event().wait(40)


def test_preserve_first_step_and_quote_after_process_exit(tmp_path):
    contexts = []

    def reply(name, packet):
        contexts.append(json.loads(packet["messages"][-1]["content"]).get("current", name))
        return 200, envelope(stage(name, packet))

    with provider(reply) as (model, calls):
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(target=crashed, args=(tmp_path, model._base_url, child))
        proc.start()
        try:
            values = []
            for _ in range(2):
                assert parent.poll(18), (values, calls)
                values.append(parent.recv())
            assert "first step committed" in values
            old, spec, tid = next(v for v in values if isinstance(v, tuple))
            proc.kill()
            proc.join(5)
            assert proc.exitcode and proc.exitcode < 0
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join()
            parent.close()
            child.close()
        with closing(connect(tmp_path)) as db:
            first = json.loads(
                db.execute("SELECT output FROM activity_runs WHERE id=?", (tid,)).fetchone()[0]
            )["steps"][0]
        assert first["sources"][0]["quote"] == TEXT
        new = urls(old.rsplit("/", 1)[1])[1]
        with TestClient(application(tmp_path, model), base_url=BASE) as c:
            done = observed(c, new + "/turns/" + tid, "completed")
            job = c.get(old + "/activities/" + tid).raise_for_status().json()
            assert job["prompt"] == spec["prompt"] and job["question_id"] == spec["question_id"]
            assert done["artifact"] == job["output"]
            assert job["output"]["steps"][0] == first
            assert job["output"]["plan"] == ["first", "replacement"]
            assert c.get(old + "/activities/" + tid, params={"revision": 2}).json()["output"][
                "steps"
            ] == [first]
            assert c.post(old + "/activities", json=spec).json()["id"] == tid
            assert c.get(old).json()["turns"] == []
            ledger = c.get(new + "/turns/" + tid + "/calls").json()["calls"]
            assert [call["state"] for call in ledger] == ["completed"] * 4
            assert all(
                call["attempts"] == 1 and call["usage"]["total_tokens"] == 287 for call in ledger
            )
        assert contexts == ["solve_plan", "first", "condition", "replacement"]


@pytest.mark.parametrize("change", ["cancel", "replace", "revoke", "unknown"])
def test_no_late_publish_or_duplicate_dispatch(tmp_path, change):
    entered, release = Event(), Event()
    grants = [False]

    def reply(name, packet):
        entered.set()
        assert release.wait(15)
        return (202 if change == "unknown" else 200), envelope({"steps": ["first"]})

    with (
        provider(reply) as (model, calls),
        TestClient(application(tmp_path, model, lambda *_: grants[0]), base_url=BASE) as c,
    ):
        old, spec = seed(c)
        new = urls(old.rsplit("/", 1)[1])[1]
        assert c.post(old + "/activities", json=spec).status_code == 403 and not calls
        grants[0] = True
        wire = dict(spec)
        wire["capability"] = wire.pop("activity")
        wire["submission_id"] = wire.pop("request_id")
        tid = c.post(new + "/turns", json=wire).raise_for_status().json()["turn_id"]
        try:
            assert entered.wait(8)
            if change == "cancel":
                c.post(old + "/runs/activity/" + tid + "/cancel").raise_for_status()
            elif change == "replace":
                c.post(
                    old + "/materials", files={"file": ("index.txt", b"New edition.")}
                ).raise_for_status()
            elif change == "revoke":
                grants[0] = False
        finally:
            release.set()
        url = new + "/turns/" + tid
        done = observed(c, url, "canceled" if change == "cancel" else "reconciliation_required")
        assert done["artifact"] == {}
        assert c.post(new + "/turns", json=wire).json()["turn_id"] == tid
        assert (
            c.post(old + "/runs/activity", json=spec | {"prompt": "different"}).status_code == 409
        )
        assert calls == ["solve_plan"]
