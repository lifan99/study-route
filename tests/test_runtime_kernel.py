"""A local-only fixed capability exercises the two real admission and read routes."""

import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from study_route.app import create_app
from study_route.db import connect

BASE = "http://127.0.0.1:8787"
REQUEST = {"capability": "fixed", "submission_id": "fixture-send", "prompt": "synthetic input"}
LEGACY = {
    "activity": "fixed",
    "request_id": "fixture-send",
    "prompt": "synthetic input",
    "tools": [],
}


def app(root, step, *, safe=True, enabled=True, lease=10):
    from study_route.runtime.contracts import Capability

    return create_app(
        root,
        runtime_v2=enabled,
        runtime_capabilities={"fixed": Capability(1, step, safe)},
        runtime_lease_seconds=lease,
    )


def finish(_):
    from study_route.runtime.contracts import Finish

    return Finish("fixed result")


def project(client):
    return (
        client.post("/api/projects", json={"title": "fixture", "goal": "fixture"})
        .raise_for_status()
        .json()["id"]
    )


def urls(pid):
    return "/api/projects/" + pid, "/api/v2/projects/" + pid


def observed(client, url, phase):
    deadline = monotonic() + 12
    while monotonic() < deadline:
        view = client.get(url).raise_for_status().json()
        if view["phase"] == phase:
            return view
        sleep(0.02)
    raise AssertionError(view)


def test_enabled_native_entry_checks_registered_capability(tmp_path):
    with TestClient(create_app(tmp_path, runtime_v2=True), base_url=BASE) as c:
        _, new = urls(project(c))
        assert c.post(new + "/turns", json=REQUEST).status_code == 403


def test_default_admission_closed(tmp_path):
    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        old, new = urls(project(c))
        assert c.post(new + "/turns", json=REQUEST).status_code == 404
        assert c.post(new + "/turns", json={}).status_code == 404
        assert c.post(old + "/runs/activity", json=LEGACY).status_code == 403


def test_both_admissions_share_result_and_old_read_projection(tmp_path):
    with TestClient(app(tmp_path, finish), base_url=BASE) as c, ThreadPoolExecutor(2) as pool:
        old, new = urls(project(c))
        first = pool.submit(c.post, old + "/runs/activity", json=LEGACY)
        second = pool.submit(c.post, new + "/turns", json=REQUEST)
        a, b = first.result().raise_for_status().json(), second.result().raise_for_status().json()
        tid = a["run_id"]
        assert b["turn_id"] == tid
        assert c.post(new + "/turns", json=REQUEST | {"prompt": "changed"}).status_code == 409
        assert c.post(
            old + "/runs/activity", json=LEGACY | {"material_ids": ["foreign"]}
        ).status_code in (403, 409, 422)
        url = new + "/turns/" + tid
        assert observed(c, url, "completed")["text"] == "fixed result"
        assert c.get(old + "/activities/" + tid).json()["output"]["text"] == "fixed result"
        assert c.get(new + "/runs/activity/" + tid).json()["engine_version"] == 2
        assert c.post(old + "/activities/" + tid + "/advance").status_code == 409
        assert (
            c.post(old + "/runs/activity/" + tid + "/cancel").raise_for_status().json()["state"]
            == "completed"
        )
        assert c.get(url + "/events?after_seq=99").status_code == 409
        assert c.get(url.replace(new, urls(project(c))[1])).status_code == 404
        assert c.post(old + "/runs/activity", json=LEGACY).json()["run_id"] == tid
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute("SELECT count(*) FROM artifact_editions WHERE run_id=?", (tid,)).fetchone()[
                0
            ]
            == 1
        )


def test_wait_slot_replays_after_restart_and_admission_rollback(tmp_path):
    from study_route.runtime.contracts import Finish, Wait

    def step(context):
        return Finish(context.answer) if context.answer else Wait("synthetic question")

    with TestClient(app(tmp_path, step), base_url=BASE) as c:
        old, new = urls(project(c))
        tid = c.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"]
        url = new + "/turns/" + tid
        wait = observed(c, url, "waiting_input")
        old_wait = c.get(old + "/runs/activity/" + tid).json()
        assert (old_wait["state"], old_wait["reason"]) == ("waiting", "clarification_required")
        old_cursor = old_wait["last_seq"]
        for endpoint, body in (
            ("answer", {"after": 2**63, "answer": "choice"}),
            ("retry?after=9223372036854775808", None),
        ):
            assert (
                c.post(old + "/runs/activity/" + tid + "/" + endpoint, json=body).status_code == 409
            )
    with TestClient(app(tmp_path, step, enabled=False), base_url=BASE) as c:
        assert c.get(url).json()["wait_id"] == wait["wait_id"]
        assert c.post(new + "/turns", json=REQUEST | {"submission_id": "fresh"}).status_code == 403
        command = {
            "action": "answer",
            "command_id": "first",
            "expected_revision": wait["revision"],
            "wait_id": wait["wait_id"],
            "answer": "synthetic choice",
        }
        assert c.post(url + "/commands", json=command | {"wait_id": "wrong"}).status_code == 409
        accepted = c.post(url + "/commands", json=command).raise_for_status().json()
        assert observed(c, url, "completed")["text"] == "synthetic choice"
        assert c.post(url + "/commands", json=command).json() == accepted
        reply = old + "/runs/activity/" + tid + "/answer"
        assert c.post(reply, json={"after": old_cursor, "answer": "synthetic choice"}).is_success
        assert c.post(reply, json={"after": old_cursor, "answer": "other"}).status_code == 409
        assert c.post(new + "/turns", json=REQUEST).json()["turn_id"] == tid


def child_with_claim(root, pipe, safe):
    from study_route.runtime.contracts import Finish

    def blocked(_):
        pipe.send("entered")
        pipe.recv()
        return Finish("late child")

    with TestClient(app(root, blocked, safe=safe, lease=0.8), base_url=BASE) as c:
        old, new = urls(project(c))
        tid = c.post(old + "/runs/activity", json=LEGACY).raise_for_status().json()["run_id"]
        pipe.send((new, tid))
        Event().wait(40)


@pytest.mark.parametrize("safe", [True, False])
def test_kill_process_with_claim_and_reopen_from_second_entry(tmp_path, safe):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=child_with_claim, args=(tmp_path, child, safe))
    proc.start()
    try:
        assert parent.poll(15)
        first = parent.recv()
        assert parent.poll(10)
        second = parent.recv()
        stored = next(item for item in (first, second) if isinstance(item, tuple))
        assert "entered" in (first, second)
        new, tid = stored
        proc.kill()
        proc.join(10)
        assert proc.exitcode is not None and proc.exitcode != 0
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(10)
        parent.close()
        child.close()
    calls = []

    def resumed(_):
        calls.append(1)
        return finish(_)

    with TestClient(app(tmp_path, resumed, safe=safe), base_url=BASE) as c:
        assert c.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"] == tid
        url = new + "/turns/" + tid
        done = observed(c, url, "completed" if safe else "reconciliation_required")
        events = c.get(url + "/events?after_seq=1").raise_for_status().json()["events"]
        assert [e["seq"] for e in events] == list(range(2, done["last_seq"] + 1))
        assert events[-1]["phase"] == done["phase"]
        if safe:
            assert done["text"] == "fixed result" and calls == [1]
            assert "interrupted" in [e["phase"] for e in events]
        else:
            assert not calls and "retry" not in done["allowed_actions"]
            assert (
                c.post(
                    url + "/commands",
                    json={
                        "action": "retry",
                        "command_id": "no",
                        "expected_revision": done["revision"],
                    },
                ).status_code
                == 409
            )
    with closing(connect(tmp_path)) as db:
        assert db.execute(
            "SELECT count(*) FROM artifact_editions WHERE run_id=?", (tid,)
        ).fetchone()[0] == int(safe)


def test_standby_opened_first_can_read_and_replay_later_admission(tmp_path):
    with TestClient(create_app(tmp_path), base_url=BASE) as standby:
        pid = project(standby)
        old, new = urls(pid)
        with TestClient(app(tmp_path, finish), base_url=BASE) as writer:
            tid = writer.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"]
            observed(writer, new + "/turns/" + tid, "completed")
        assert (
            standby.get(new + "/turns/" + tid).raise_for_status().json()["text"] == "fixed result"
        )
        assert (
            standby.get(new + "/turns/" + tid + "/events")
            .raise_for_status()
            .json()["events"][-1]["phase"]
            == "completed"
        )
        assert (
            standby.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"] == tid
        )
        assert (
            standby.post(new + "/turns", json=REQUEST | {"submission_id": "new"}).status_code == 403
        )
        assert standby.post(old + "/runs/activity", json=LEGACY).json()["run_id"] == tid


@pytest.mark.parametrize("safe, phase", [(False, "reconciliation_required"), (True, "interrupted")])
def test_reopen_without_original_handler_reaps_expired_work(tmp_path, safe, phase):
    from functools import partial

    from study_route.activities.runtime_bridge import ActivityProjection
    from study_route.runtime.contracts import Capability, Submission
    from study_route.runtime.service import TurnService

    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
    original = TurnService(
        partial(connect, tmp_path),
        ActivityProjection(),
        {"fixed": Capability(1, finish, safe)},
        accepting=True,
        lease_seconds=0.2,
    )
    tid = original.admit(pid, Submission(**REQUEST)).turn_id
    assert original.claim() is not None
    url = urls(pid)[1] + "/turns/" + tid
    with TestClient(create_app(tmp_path), base_url=BASE) as standby:
        state = observed(standby, url, phase)
        assert state["reason"] == ("worker_lost" if safe else "external_result_unknown")
    if safe:
        with TestClient(app(tmp_path, finish, enabled=False), base_url=BASE) as restored:
            assert observed(restored, url, "completed")["text"] == "fixed result"


def test_canceled_blocking_step_does_not_hold_up_next_turn_in_one_app(tmp_path):
    entered, release = Event(), Event()

    def fixed(context):
        if context.prompt == "blocked":
            entered.set()
            assert release.wait(18)
        return finish(context)

    with TestClient(app(tmp_path, fixed), base_url=BASE) as c:
        old, new = urls(project(c))
        first = c.post(new + "/turns", json=REQUEST | {"prompt": "blocked"}).json()["turn_id"]
        try:
            assert entered.wait(5)
            assert (
                c.post(old + "/runs/activity/" + first + "/cancel")
                .raise_for_status()
                .json()["state"]
                == "canceled"
            )
            second = c.post(new + "/turns", json=REQUEST | {"submission_id": "other"}).json()[
                "turn_id"
            ]
            assert observed(c, new + "/turns/" + second, "completed")["text"] == "fixed result"
        finally:
            release.set()


def test_expired_and_canceled_workers_cannot_publish(tmp_path):
    from study_route.runtime.contracts import Finish

    entered, release = Event(), Event()

    def late(_):
        entered.set()
        assert release.wait(15)
        return Finish("stale result")

    with TestClient(app(tmp_path, late, lease=0.6), base_url=BASE) as c:
        old, new = urls(project(c))
        tid = c.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"]
        try:
            assert entered.wait(5)
            with TestClient(app(tmp_path, finish), base_url=BASE) as other:
                assert observed(other, new + "/turns/" + tid, "completed")["text"] == "fixed result"
        finally:
            release.set()
    with TestClient(app(tmp_path, late), base_url=BASE) as c:
        entered.clear()
        release.clear()
        tid2 = c.post(new + "/turns", json=REQUEST | {"submission_id": "cancel"}).json()["turn_id"]
        try:
            assert entered.wait(5)
            assert c.post(old + "/runs/activity/" + tid2 + "/cancel").json()["state"] == "canceled"
        finally:
            release.set()
    with closing(connect(tmp_path)) as db:
        assert [tuple(row) for row in db.execute("SELECT run_id FROM artifact_editions")] == [
            (tid,)
        ]
        assert (
            "stale result"
            not in db.execute("SELECT output FROM activity_runs WHERE id=?", (tid,)).fetchone()[0]
        )
