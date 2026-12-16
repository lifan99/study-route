"""Terminate child processes on either side of publication, before HTTP acknowledgement."""

import asyncio
import multiprocessing
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from functools import partial
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, LEGACY, REQUEST, app, finish, observed, project, urls

from study_route.activities.runtime_bridge import ActivityProjection
from study_route.app import create_app
from study_route.db import connect
from study_route.runtime.contracts import Capability, Finish, Submission
from study_route.runtime.service import TurnService


def hold_ack(root, pid, with_worker, pipe):
    application = app(root, finish)

    @application.middleware("http")
    async def hold(request, next_handler):
        response = await next_handler(request)
        if request.method == "POST" and request.url.path.endswith("/turns"):
            pipe.send(response.status_code)
            await asyncio.Event().wait()
        return response

    client = TestClient(application, base_url=BASE)
    # Without lifespan there is no dispatcher yet, but admission uses the same HTTP
    # and SQLite path. With lifespan the worker can finish while the ACK is held.
    with client if with_worker else nullcontext(client):
        client.post(urls(pid)[1] + "/turns", json=REQUEST)


@pytest.mark.parametrize("phase", ["queued", "completed"])
def test_kill_before_http_ack_then_resend_from_other_entry(tmp_path, phase):
    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
    ctx = multiprocessing.get_context("spawn")
    incoming, outgoing = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=hold_ack, args=(tmp_path, pid, phase == "completed", outgoing))
    proc.start()
    try:
        assert incoming.poll(15)
        assert incoming.recv() == 202
        deadline = monotonic() + 8
        with closing(connect(tmp_path)) as db:
            while monotonic() < deadline:
                run = db.execute("SELECT id,phase FROM runtime_turns").fetchone()
                if run and run["phase"] == phase:
                    break
                sleep(0.02)
            assert run is not None and run["phase"] == phase
            tid = run["id"]
        proc.kill()
        proc.join(10)
        assert proc.exitcode is not None and proc.exitcode != 0
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(10)
        incoming.close()
        outgoing.close()
    calls = []

    def resumed(context):
        calls.append(1)
        return finish(context)

    with TestClient(app(tmp_path, resumed), base_url=BASE) as c:
        old, new = urls(pid)
        assert (
            c.post(old + "/runs/activity", json=LEGACY).raise_for_status().json()["run_id"] == tid
        )
        assert observed(c, new + "/turns/" + tid, "completed")["text"] == "fixed result"
        history = c.get(new + "/turns/" + tid + "/events").raise_for_status().json()["events"]
        assert [e["phase"] for e in history] == ["queued", "running", "completed"]
        assert calls == ([1] if phase == "queued" else [])
        assert c.get(old + "/runs/activity/" + tid).json()["last_seq"] == 3
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute("SELECT count(*) FROM artifact_editions WHERE run_id=?", (tid,)).fetchone()[
                0
            ]
            == 1
        )


def test_changed_replay_safety_cannot_dispatch_pinned_work(tmp_path):
    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
    original = TurnService(
        partial(connect, tmp_path),
        ActivityProjection(),
        {"fixed": Capability(1, finish, True)},
        accepting=True,
        lease_seconds=10,
    )
    tid = original.admit(pid, Submission(**REQUEST)).turn_id
    changed = TurnService(
        partial(connect, tmp_path),
        ActivityProjection(),
        {"fixed": Capability(1, finish, False)},
        accepting=False,
        lease_seconds=10,
    )
    assert changed.claim() is None
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT phase,reason FROM runtime_turns WHERE id=?", (tid,)).fetchone()[
            :
        ] == ("reconciliation_required", "capability_changed")


def test_last_claim_cannot_publish_a_question_with_no_remaining_step(tmp_path):
    from study_route.runtime.contracts import Wait

    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
    core = TurnService(
        partial(connect, tmp_path),
        ActivityProjection(),
        {"fixed": Capability(1, finish, True)},
        accepting=True,
        lease_seconds=10,
    )
    tid = core.admit(pid, Submission(**REQUEST)).turn_id
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET generation=63 WHERE id=?", (tid,))
    claim = core.claim()
    assert claim.generation == 64
    assert core.finish(claim, Wait("unreachable"))
    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        view = c.get(urls(pid)[1] + "/turns/" + tid).raise_for_status().json()
        assert (view["phase"], view["reason"], view["allowed_actions"]) == (
            "failed",
            "budget_exhausted",
            [],
        )
        assert view["wait_id"] is None


def test_runtime_module_can_be_loaded_without_activity_tutoring_or_http():
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from study_route.runtime import service, worker; "
            "print(sorted(n for n in sys.modules if n.startswith(('study_route.activities', 'study_route.turns', "
            "'study_route.materials', 'study_route.agent','fastapi'))))",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert process.stdout.strip() == "[]"


def test_transient_publication_failure_retries_only_database_write(tmp_path, caplog):
    calls = []
    entered = Event()

    def step(context):
        calls.append(1)
        entered.set()
        return finish(context)

    with TestClient(app(tmp_path, step, safe=False, lease=10), base_url=BASE) as c:
        old, new = urls(project(c))
        with closing(connect(tmp_path)) as db, db:
            db.execute("""CREATE TRIGGER pause_publication BEFORE INSERT ON runtime_events
                WHEN NEW.phase='completed' BEGIN SELECT RAISE(ABORT,'private-synthetic-marker'); END""")
        tid = c.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"]
        assert entered.wait(5)
        try:
            deadline = monotonic() + 3
            while not any(tid in message for message in caplog.messages) and monotonic() < deadline:
                sleep(0.02)
            assert any(tid in message for message in caplog.messages)
            assert "private-synthetic-marker" not in caplog.text
            assert c.get(old + "/activities/" + tid).json()["state"] == "running"
        finally:
            with closing(connect(tmp_path)) as db, db:
                db.execute("DROP TRIGGER pause_publication")
        assert observed(c, new + "/turns/" + tid, "completed")["text"] == "fixed result"
        assert calls == [1]


def test_domain_write_and_both_event_streams_rollback_as_one(tmp_path):
    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
    service = TurnService(
        partial(connect, tmp_path),
        ActivityProjection(),
        {"fixed": Capability(1, finish, True)},
        accepting=True,
        lease_seconds=10,
    )
    tid = service.admit(pid, Submission(**REQUEST)).turn_id
    claim = service.claim()
    assert claim is not None
    with closing(connect(tmp_path)) as db, db:
        db.execute("""CREATE TRIGGER inject_event_failure BEFORE INSERT ON runtime_events
            WHEN NEW.phase='completed' BEGIN SELECT RAISE(ABORT,'synthetic fault'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic fault"):
        service.finish(claim, Finish("synthetic"))
    with closing(connect(tmp_path)) as db, db:
        assert db.execute("SELECT phase,last_seq FROM runtime_turns WHERE id=?", (tid,)).fetchone()[
            :
        ] == ("running", 2)
        assert db.execute("SELECT state,output FROM activity_runs WHERE id=?", (tid,)).fetchone()[
            :
        ] == ("running", "{}")
        assert (
            db.execute("SELECT count(*) FROM activity_events WHERE run_id=?", (tid,)).fetchone()[0]
            == 2
        )
        assert db.execute("SELECT count(*) FROM artifact_editions").fetchone()[0] == 0
        db.execute("DROP TRIGGER inject_event_failure")
    assert service.finish(claim, Finish("synthetic"))
    assert not service.finish(claim, Finish("duplicate"))
