"""An existing activity name served by an independent, non-grading capability."""

import json
import multiprocessing
from contextlib import closing
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, observed, project, urls

from study_route.activities import jobs
from study_route.app import create_app
from study_route.db import connect
from study_route.runtime.contracts import Denied
from study_route.runtime.native import ActivityCapability, NativeResult, Publication


@dataclass(frozen=True)
class Parts(NativeResult):
    parts: list[str]


class Fixture(ActivityCapability[Parts]):
    result_type = Parts
    commands = frozenset({"confirm-proposal"})

    def __init__(self, safe=True, pipe=None):
        self.replay_safe = safe
        self.pipe = pipe

    def supports_route(self, route):
        return route == "fixture.1"

    def reserve(self, db, pid, tid, request):
        if request.material_ids or request.tools:
            raise Denied("fixture has no data grant")
        spec = jobs.Request(
            activity=request.capability,
            request_id=request.submission_id,
            prompt=request.prompt,
            tools=[],
        )
        db.execute(
            """INSERT INTO activity_runs(id,project_id,request_id,activity,spec,editions,
                   state,engine_version) VALUES(?,?,?,?,?,'{}','queued',2)""",
            (tid, pid, spec.request_id, spec.activity, spec.model_dump_json()),
        )
        return "fixture.1"

    def execute(self, execution):
        if self.pipe:
            self.pipe.send("entered")
            self.pipe.recv()
        with closing(execution.open_db()) as db:
            row = db.execute(
                "SELECT output FROM activity_runs WHERE id=?", (execution.turn_id,)
            ).fetchone()
            return Parts(json.loads(row[0]).get("parts", []) + ["fixed"])

    def commit(self, db, owner, result):
        if len(result.parts) == 1:
            return Publication(
                "waiting_input", {"parts": result.parts}, "confirm_proposal", ("confirm-proposal",)
            )
        return Publication("completed", {"parts": result.parts})

    def prepare_command(self, db, row, command):
        assert command.action == "confirm-proposal"


def client(root, cap, admitting=True, lease=10):
    return TestClient(
        create_app(
            root,
            model=object(),
            research_sources={},
            activity_capabilities={"diagram": cap},
            activity_admissions=frozenset({"diagram"} if admitting else ()),
            paused_activities=frozenset(() if admitting else {"diagram"}),
            runtime_lease_seconds=lease,
        ),
        base_url=BASE,
    )


OLD = {"activity": "diagram", "request_id": "a", "prompt": "make parts", "tools": []}
NEW = {"capability": "diagram", "submission_id": "a", "prompt": "make parts", "tools": []}


def test_registered_legacy_identity_projects_structured_editions(tmp_path):
    with client(tmp_path, Fixture()) as c:
        old, new = urls(project(c))
        submitted = c.post(old + "/activities", json=OLD).raise_for_status().json()
        receipt = c.post(new + "/turns", json=NEW).raise_for_status().json()
        assert receipt["turn_id"] == submitted["id"] and receipt["last_seq"] == 1
        url = new + "/turns/" + submitted["id"]
        run = old + "/runs/activity/" + submitted["id"]
        view = old + "/activities/" + submitted["id"]
        wait = observed(c, url, "waiting_input")
    with client(tmp_path, Fixture(), admitting=False) as c:
        unused, _ = urls(project(c))
        for endpoint in ("/activities", "/runs/activity"):
            for target in (old, unused):
                assert (
                    c.post(target + endpoint, json=OLD | {"request_id": "fresh"}).status_code == 403
                )
        assert c.post(old + "/activities", json=OLD).json() == submitted
        assert c.post(old + "/runs/activity", json=OLD).json()["last_seq"] == 1
        assert c.post(new + "/turns", json=NEW).json() == receipt
        assert c.post(new + "/turns", json=NEW | {"prompt": "different"}).status_code == 409
        assert c.post(new + "/turns", json=NEW | {"submission_id": "fresh"}).status_code == 403
        cmd = {
            "action": "confirm-proposal",
            "artifact_revision": 1,
            "wait_id": wait["wait_id"],
            "expected_revision": wait["revision"],
            "command_id": "human",
        }
        assert c.post(url + "/commands", json=cmd | {"action": "confirm"}).status_code == 409
        assert c.post(url + "/commands", json=cmd | {"artifact_revision": 2}).status_code == 409
        params = {"after": wait["last_seq"], "command_id": "human"}
        old_receipt = c.post(run + "/confirm-proposal", params=params).raise_for_status().json()
        done = observed(c, url, "completed")
        replay = c.post(url + "/commands", json=cmd).raise_for_status().json()
        assert old_receipt["last_seq"] == replay["last_seq"] == wait["last_seq"] + 1
        assert c.post(run + "/confirm-proposal", params=params).json() == old_receipt
        assert c.post(url + "/commands", json=cmd | {"action": "confirm"}).status_code == 409
        assert done["artifact"] == c.get(view).json()["output"] == {"parts": ["fixed", "fixed"]}
        assert c.get(view, params={"revision": 1}).json()["output"] == wait["artifact"]
        assert c.get(url + "/calls").json()["calls"] == []
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM study_turns").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM artifact_editions").fetchone()[0] == 2


def child(root, safe, pipe):
    with client(root, Fixture(safe, pipe), lease=0.6) as c:
        old, new = urls(project(c))
        tid = c.post(old + "/runs/activity", json=OLD).raise_for_status().json()["run_id"]
        pipe.send((new, tid))
        multiprocessing.Event().wait(30)


@pytest.mark.parametrize(
    "safe,phase", [(True, "waiting_input"), (False, "reconciliation_required")]
)
def test_structured_process_loss(tmp_path, safe, phase):
    ctx = multiprocessing.get_context("spawn")
    parent, other = ctx.Pipe()
    proc = ctx.Process(target=child, args=(tmp_path, safe, other))
    proc.start()
    try:
        values = []
        for _ in range(2):
            assert parent.poll(15)
            values.append(parent.recv())
        assert "entered" in values
        new, tid = next(v for v in values if isinstance(v, tuple))
        proc.kill()
        proc.join(5)
        assert proc.exitcode and proc.exitcode < 0
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        parent.close()
        other.close()
    with client(tmp_path, Fixture(safe), admitting=False) as c:
        result = observed(c, new + "/turns/" + tid, phase)
        assert result["artifact"] == ({"parts": ["fixed"]} if safe else {})
        assert c.post(new + "/turns", json=NEW).json()["last_seq"] == 1


def test_racing_confirm_and_cancel_commit_one_operation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    with client(tmp_path, Fixture()) as c, ThreadPoolExecutor(2) as pool:
        old, new = urls(project(c))
        tid = c.post(old + "/runs/activity", json=OLD).raise_for_status().json()["run_id"]
        url = new + "/turns/" + tid
        wait = observed(c, url, "waiting_input")
        barrier = Barrier(2)

        def send(path, **kwargs):
            barrier.wait(5)
            return c.post(path, **kwargs)

        cmd = {
            "action": "confirm-proposal",
            "artifact_revision": 1,
            "wait_id": wait["wait_id"],
            "expected_revision": wait["revision"],
            "command_id": "next",
        }
        a = pool.submit(send, url + "/commands", json=cmd)
        b = pool.submit(
            send,
            old + "/activities/" + tid + "/cancel",
            params={"after": wait["last_seq"], "command_id": "stop"},
        )
        confirmed, canceled = a.result(), b.result()
        assert sorted([confirmed.status_code, canceled.status_code]) == [200, 409]
        observed(c, url, "completed" if confirmed.is_success else "canceled")
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM runtime_commands WHERE turn_id=?", (tid,)
                ).fetchone()[0]
                == 1
            )
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        another = c.post(new + "/turns", json=NEW | {"submission_id": "another"}).json()["turn_id"]
        another_url = new + "/turns/" + another
        next_wait = observed(c, another_url, "waiting_input")
        existing_key = "next" if confirmed.is_success else "stop"
        assert (
            c.post(
                another_url + "/commands",
                json={
                    "action": "cancel",
                    "command_id": existing_key,
                    "expected_revision": next_wait["revision"],
                },
            ).status_code
            == 409
        )
