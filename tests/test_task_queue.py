"""Ordinary chat task ownership through real admission, claim and publication."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import partial
from threading import Barrier

from chat_activity_client import chat_client
from native_chat import NativeScript
from test_chat_tool_planning import counting_gateway, setup

from study_route.activities.runtime_bridge import ActivityProjection
from study_route.db import connect
from study_route.runtime import gateway
from study_route.runtime.contracts import Submission
from study_route.runtime.service import TurnService
from study_route.tools import ToolCatalog


def worker(root, pid, script=None):
    ports = replace(
        counting_gateway(pid, [], script or NativeScript([]), {"local": 0}),
        tool_catalog=ToolCatalog(),
    )
    cap = gateway.GatewayCapability(ports, version=2, workflow=lambda *_: gateway.Outcome())
    return TurnService(
        partial(connect, root),
        ActivityProjection(),
        {"chat": cap},
        accepting=True,
        lease_seconds=30,
    )


def submit(service, pid, name, session="one"):
    return service.admit(
        pid,
        Submission(
            capability="chat",
            prompt=name,
            session_id=session,
            submission_id=name,
        ),
    ).turn_id


def test_one_owner_per_session(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = f"/api/projects/{pid}"
    body = dict(activity="chat", prompt="A", session_id="one", request_id="A", tools=[])
    with chat_client(tmp_path, url, script=NativeScript([]), start_worker=False) as c:

        def send(**changes):
            return c.post(url + "/runs/activity", json=body | changes)

        a = send().raise_for_status().json()["run_id"]
        assert send().raise_for_status().json()["run_id"] == a
        assert send(session_id="two").status_code == 409
        assert send(prompt="changed").status_code == 409

    first, second = worker(tmp_path, pid), worker(tmp_path, pid)
    b = submit(first, pid, "B")
    c = submit(first, pid, "C", "two")
    assert {first.claim().turn_id, second.claim().turn_id} == {a, c}
    assert second.claim() is None
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM agent_tasks WHERE project_id=? AND session_id='one' AND active=1",
                (pid,),
            ).fetchone()[0]
            == 1
        )
        assert db.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 3
        assert (
            db.execute("SELECT phase FROM runtime_turns WHERE id=?", (b,)).fetchone()[0] == "queued"
        )


def test_same_hint_reselects_under_lock(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    submit(service, pid, "B")
    c = submit(service, pid, "C", "two")
    barrier = Barrier(2)
    write = service._write

    @contextmanager
    def synced(*args, **kwargs):
        barrier.wait(timeout=8)
        with write(*args, **kwargs) as db:
            yield db

    monkeypatch.setattr(service, "_write", synced)
    with ThreadPoolExecutor(2) as pool:
        claimed = list(pool.map(lambda _: service.claim(), range(2)))
    assert {item.turn_id if item else None for item in claimed} == {a, c}


def test_wait_keeps_slot_and_history_is_bound_only_on_claim(tmp_path):
    from study_route.activities import chat_context
    from study_route.runtime.contracts import Answer

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    b = submit(service, pid, "B")
    owner = service.claim()
    assert service.finish(owner, gateway.Outcome(question="what?"))
    assert service.claim() is None
    with closing(connect(tmp_path)) as db:
        row = db.execute("SELECT * FROM runtime_turns WHERE id=?", (a,)).fetchone()
    service.command(
        pid,
        a,
        Answer(
            action="answer",
            command_id="answer",
            expected_revision=row["revision"],
            wait_id=row["wait_id"],
            answer="that",
        ),
    )
    again = service.claim()
    assert again.turn_id == a and again.generation > owner.generation
    assert service.finish(again, gateway.Outcome(reply={"text": "done", "citations": []}))
    with closing(connect(tmp_path)) as db:
        assert chat_context.load(db, pid, b)["history"] == []
        assert service.claim().turn_id == b
        assert chat_context.load(db, pid, b)["history"] == [
            {
                "prompt": "A",
                "reply": "done",
                "clarifications": [{"question": "what?", "answer": "that"}],
            }
        ]


def test_sessionless_requests_run_independently(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    ids = {submit(service, pid, name, None) for name in ("X", "Y")}
    assert {service.claim().turn_id, service.claim().turn_id} == ids


def test_restart_needs_resume(tmp_path):
    from study_route.runtime import worker as dispatcher

    pid, _, _ = setup(tmp_path, None)
    old = worker(tmp_path, pid)
    old.start_instance()
    a = submit(old, pid, "A")
    b = submit(old, pid, "B")
    stale = old.claim()
    old.stop_instance()
    script = NativeScript([])
    new = worker(tmp_path, pid, script)
    claimed = []
    with dispatcher.running(new):
        assert new.claim() is None
        assert not old.finish(stale, gateway.Outcome(reply={"text": "late", "citations": []}))
        with closing(connect(tmp_path)) as db:
            rows = db.execute("SELECT current_turn_id,pause_reason FROM agent_tasks").fetchall()
            assert dict(rows) == {a: "restart", b: "restart"}
            claimed.extend(
                db.execute("SELECT turn_id FROM runtime_events WHERE phase='running' AND seq>2")
            )
    assert (claimed, len(script.requests)) == ([], 0)


def test_expired_last_instance_reconciles_sent_before_resume(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    old = worker(tmp_path, pid)
    old.start_instance()
    a = submit(old, pid, "A")
    b = submit(old, pid, "B", "two")
    owner = old.claim()
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE agent_instances SET lease_until=0")
        db.execute(
            "INSERT INTO runtime_calls(turn_id,step,state,generation) VALUES(?,'plan.1','sent',?)",
            (a, owner.generation),
        )
    new = worker(tmp_path, pid)
    new.start_instance()
    assert new.claim() is None
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute("SELECT state FROM runtime_calls WHERE turn_id=?", (a,)).fetchone()[0]
            == "unknown"
        )
        assert (
            db.execute("SELECT phase FROM runtime_turns WHERE id=?", (a,)).fetchone()[0]
            == "reconciliation_required"
        )
        assert (
            db.execute(
                "SELECT pause_reason FROM agent_tasks WHERE current_turn_id=?", (b,)
            ).fetchone()[0]
            == "restart"
        )


def test_live_peer_recovers_only_expired_turn_lease(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    old, new = worker(tmp_path, pid), worker(tmp_path, pid)
    old.start_instance()
    a = submit(old, pid, "A")
    submit(old, pid, "B")
    stale = old.claim()
    new.start_instance()
    old.stop_instance()
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (a,))
    new.reap_expired()
    current = new.claim()
    assert current.turn_id == a and current.generation > stale.generation
    assert new.claim() is None
    assert not old.finish(stale, None)


def _admit_and_wait(root, pid, pipe):
    from threading import Event

    service = worker(root, pid)
    service.start_instance()
    pipe.send(submit(service, pid, "before-crash"))
    Event().wait(30)


@contextmanager
def queued_child(tmp_path, pid):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    incoming, outgoing = ctx.Pipe(duplex=False)
    child = ctx.Process(target=_admit_and_wait, args=(tmp_path, pid, outgoing))
    child.start()
    try:
        assert incoming.poll(15)
        yield incoming.recv()
    finally:
        child.kill()
        child.join(10)
        incoming.close()
        outgoing.close()
    assert child.exitcode not in (None, 0)


def test_immediate_restart_after_kill_cannot_adopt_dead_lease(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    with queued_child(tmp_path, pid) as queued:
        tid = queued
    script = NativeScript([])
    with chat_client(tmp_path, f"/api/projects/{pid}", script=script) as client:
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT pause_reason FROM agent_tasks WHERE current_turn_id=?", (tid,)
                ).fetchone()[0]
                == "restart"
            )
        assert client.get(f"/api/v2/projects/{pid}/turns/{tid}").json()["phase"] == "queued"
    assert not script.requests


def test_expired_instance_cannot_claim_before_next_poll(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    service.start_instance()
    submit(service, pid, "expired")
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE agent_instances SET lease_until=0")
    assert service.claim() is None


def test_live_process_can_hand_off_without_a_restart(tmp_path):
    from pathlib import Path

    pid, _, _ = setup(tmp_path, None)
    with queued_child(tmp_path, pid) as tid:
        service = worker(tmp_path, pid)
        service.start_instance()
        if Path("/proc/sys/kernel/random/boot_id").is_file():
            assert service.claim().turn_id == tid
        else:
            assert service.claim() is None


def test_cancel_releases_slot_without_changing_pinned_scope(tmp_path):
    import pytest

    from study_route.runtime import ledger, tasks
    from study_route.runtime.contracts import Stop

    pid, _, other = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    b = submit(service, pid, "B")
    assert service.claim().turn_id == a
    with closing(connect(tmp_path)) as db:
        task_id = db.execute(
            "SELECT task_id FROM agent_task_turns WHERE turn_id=?", (b,)
        ).fetchone()[0]
        before = tasks.snapshot(db, pid, task_id)
        assert not tasks.claimable(db, b)
        assert before["scope_turn_id"] == b and before["position"] == 2
        frozen = dict(ledger.scope(db, before["scope_turn_id"]))
        with pytest.raises(KeyError):
            tasks.snapshot(db, other, task_id)
        service.command(pid, a, Stop(action="cancel", command_id="stop-A", expected_revision=2))
        assert tasks.claimable(db, b)
        assert service.claim().turn_id == b
        after = tasks.snapshot(db, pid, task_id)
        assert dict(ledger.scope(db, after["scope_turn_id"])) == frozen
        assert after["generation"] == 1 and after["active"] == 1


def test_blocked_admission_revision_is_stable_before_worker_starts(tmp_path):
    from test_task_api import base, command, listing, spec
    from test_task_api import submit as submit_chat

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    script = NativeScript([])
    options = dict(allowed_projects=frozenset(), open_admission=True)
    with chat_client(
        tmp_path, url, script=script, start_worker=False, gateway_options=options
    ) as client:
        submit_chat(client, url, spec("blocked", "你好"))
        (task,) = listing(client, url)
        assert task["pause_reason"] == "authorization"
        assert worker(tmp_path, pid, script).claim() is None
        command(client, url, task, "cancel").raise_for_status()
        assert not script.requests
