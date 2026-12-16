"""Task commands exercised on real chat turns, fences and SQLite receipts."""

import hashlib
from contextlib import closing
from dataclasses import replace

import pytest
from test_chat_tool_planning import setup
from test_task_queue import submit, worker

from study_route.activities import tool_scope
from study_route.db import connect
from study_route.runtime import effects, gateway, interactions, store
from study_route.source_library import selection


def task(service, tid):
    with closing(service.open_db()) as db:
        return dict(
            db.execute("SELECT * FROM agent_tasks WHERE current_turn_id=?", (tid,)).fetchone()
        )


def command(service, tid, kind, **payload):
    from study_route.runtime.contracts import TaskCommand

    current = task(service, tid)
    return TaskCommand(
        task_id=current["id"],
        command_id=payload.pop("command_id", kind),
        expected_revision=current["revision"],
        kind=kind,
        **payload,
    )


def issue(service, pid, tid, kind, **payload):
    cmd = command(service, tid, kind, **payload)
    return service.task_command(pid, cmd)


def wait_for_write(service, pid):
    tid = submit(service, pid, "A")
    owner = service.claim()
    change = effects.Change(
        area="file",
        operation="overwrite",
        target="report.md",
        expected_version="1",
        content="new",
        effect_id=tid,
        digest=hashlib.sha256(b"new").hexdigest(),
    )
    with service._write() as db:
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation)
          VALUES(?,'write.1','prepared',?)""",
            (tid, owner.generation),
        )
        db.execute(
            """INSERT INTO runtime_effects(turn_id,step,effect_id,tool,version,binding,kind,draft)
          VALUES(?,'write.1',?,'write_file','1','{}','confirm',?)""",
            (tid, tid, change.model_dump_json()),
        )
    assert service.finish(owner, gateway.Outcome(wait={"kind": "decision"}, wait_step="write.1"))
    with closing(service.open_db()) as db:
        return tid, interactions.pending(db, store.snapshot(store.load(db, pid, tid)))


def swap_back(db, ports, pid):
    changed = replace(ports, model=replace(ports.model, base_url="http://127.0.0.1:8055/v1"))
    tool_scope.observe(db, changed)
    tool_scope.observe(db, ports)
    tool_scope.confirm(db, pid, ports, True, tool_scope.status(db, pid, ports)["revision"])


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("same", None),
        ("route", "authorization"),
        ("permission", "authorization"),
        ("pause", "user"),
        ("restart", "restart"),
        ("selection", "authorization"),
    ],
)
def test_preemption_rechecks_epoch(tmp_path, change, reason):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    service.start_instance()
    ports = service.capabilities["chat"].ports
    with service._write() as db:
        tool_scope.observe(db, ports)
        tool_scope.confirm(db, pid, ports, True, tool_scope.status(db, pid, ports)["revision"])
    a, card = wait_for_write(service, pid)
    b = submit(service, pid, "B")
    issue(service, pid, a, "prioritize", other_task_id=task(service, b)["id"])
    assert task(service, a)["pause_reason"] == "preempted"
    owner = service.claim()
    assert owner.turn_id == b
    with service._write() as db:
        if change == "route":
            swap_back(db, ports, pid)
        elif change == "permission":
            for enabled in (False, True):
                tool_scope.confirm(
                    db, pid, ports, enabled, tool_scope.status(db, pid, ports)["revision"]
                )
        elif change == "selection":
            selection.set_selection(db, pid, "one", "none", [])
            selection.set_selection(db, pid, "one", "inherit", [])
    if change == "pause":
        issue(service, pid, a, "pause")
    if change == "restart":
        service.stop_instance()
        service.start_instance()
    if change == "same":
        assert service.finish(owner, gateway.Outcome(reply={"text": "ok", "citations": []}))
    else:
        issue(service, pid, b, "cancel")
    current = task(service, a)
    assert current["pause_reason"] == reason
    assert bool(current["active"]) is (reason is None)
    assert current["state"] == "waiting_input"
    assert service.claim() is None
    with closing(connect(tmp_path)) as db:
        assert store.load(db, pid, a)["wait_id"] == card.wait_id
        assert interactions.responses(db, a) == {}
    service.stop_instance()


def test_old_confirmation_and_late_result(tmp_path):
    from chat_activity_client import chat_client
    from native_chat import NativeScript
    from test_tool_effects import choice

    from study_route.runtime.contracts import Conflict, ToolResponse

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, card = wait_for_write(service, pid)
    before = task(service, a)
    follow = submit(service, pid, "这个能先改一下吗")
    assert service.claim() is None
    explanation = issue(service, pid, a, "explain", text="为什么")
    assert explanation["explanation"] and len(explanation["explanation"]) < 160
    assert task(service, a)["goal_revision"] == before["goal_revision"]
    with closing(service.open_db()) as db:
        assert interactions.responses(db, a) == {}
    issue(service, pid, a, "amend", text="只解释，不要写文件")
    with pytest.raises(Conflict):
        service.tool_response(pid, a, ToolResponse(**choice(card.model_dump(), "reject")))
    current = task(service, a)
    assert current["goal_revision"] == 2 and current["goal"] == "只解释，不要写文件"
    owner = service.claim()
    assert owner.turn_id == a and owner.context.prompt == current["goal"]
    execution = service._gateway(owner)

    def invoke(_, before_send, on_usage, **kwargs):
        before_send()
        issue(service, pid, a, "cancel")
        on_usage({"total_tokens": 31})
        return {"text": "late"}

    with pytest.raises(Conflict):
        execution.model("plan.1", invoke)
    assert not service.finish(owner, gateway.Outcome(reply={"text": "late", "citations": []}))
    assert service.calls(pid, a).calls[-1].usage == {"total_tokens": 31}
    with closing(service.open_db()) as db:
        assert store.load(db, pid, a)["result"] is None
        assert (
            db.execute(
                "SELECT state FROM runtime_calls WHERE turn_id=? AND step='write.1'", (a,)
            ).fetchone()[0]
            == "canceled"
        )
    assert service.claim().turn_id == follow
    url = f"/api/projects/{pid}"
    with chat_client(tmp_path, url, script=NativeScript([]), start_worker=False) as client:
        assert (
            client.post(
                url + f"/runs/activity/{a}/tool-response", json=choice(card.model_dump())
            ).status_code
            == 409
        )


def test_command_receipts_concurrency_and_target(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from study_route.runtime.contracts import Conflict

    pid, _, foreign = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    c = submit(service, pid, "C", "other")
    owner = service.claim()
    with pytest.raises(Conflict):
        issue(service, pid, a, "prioritize", other_task_id=task(service, c)["id"])
    cmd = command(service, a, "pause")
    old = command(service, a, "amend", text="late")
    with ThreadPoolExecutor(2) as pool:
        first, second = list(pool.map(lambda _: service.task_command(pid, cmd), range(2)))
    assert first == second
    with pytest.raises(Conflict):
        service.task_command(pid, cmd.model_copy(update={"kind": "cancel"}))
    with pytest.raises(Conflict):
        service.task_command(pid, old)
    with pytest.raises(KeyError):
        service.task_command(foreign, cmd)
    assert not service.finish(owner, gateway.Outcome(reply={"text": "late", "citations": []}))
    issue(service, pid, a, "resume")
    assert service.task_command(pid, cmd) == first
    newer = service.claim()
    assert newer.turn_id == a and newer.generation > owner.generation
    assert not service.finish(owner, gateway.Outcome(reply={"text": "late", "citations": []}))


def test_handoff_waits_for_safe_boundary(tmp_path):
    from study_route.runtime.contracts import Conflict

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, b, c = [submit(service, pid, n) for n in "ABC"]
    owner = service.claim()
    issue(service, pid, a, "prioritize", other_task_id=task(service, c)["id"])
    assert service.claim() is None
    with pytest.raises(Conflict):
        service._gateway(owner).plan_state()
    assert not service.finish(owner, gateway.Outcome(reply={"text": "late", "citations": []}))
    other = service.claim()
    assert other.turn_id == c
    assert service.finish(other, gateway.Outcome(reply={"text": "ok", "citations": []}))
    assert service.claim().turn_id == a
    assert task(service, b)["active"] == 0


def test_scope_changes_block_send_and_implicit_regrant(tmp_path):
    from study_route.runtime.contracts import Conflict

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    ports = service.capabilities["chat"].ports
    with service._write() as db:
        tool_scope.observe(db, ports)
        tool_scope.confirm(db, pid, ports, True, tool_scope.status(db, pid, ports)["revision"])
    a = submit(service, pid, "A")
    owner = service.claim()
    sends = []

    def invoke(_, before_send, **kwargs):
        with service._write() as db:
            swap_back(db, ports, pid)
        before_send()
        sends.append("sent")
        return {"text": "late"}

    with pytest.raises(Conflict):
        service._gateway(owner).model("plan.1", invoke)
    assert sends == []
    assert not service.finish(owner, None)
    assert task(service, a)["pause_reason"] == "authorization"
    assert service.claim() is None
    with pytest.raises(Conflict):
        issue(service, pid, a, "resume")
    assert service.claim() is None


def test_wait_does_not_become_approval_on_resume(tmp_path):
    from test_tool_effects import choice

    from study_route.runtime.contracts import Conflict, ToolResponse

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, card = wait_for_write(service, pid)
    issue(service, pid, a, "pause")
    with pytest.raises(Conflict):
        service.tool_response(pid, a, ToolResponse(**choice(card.model_dump(), "reject")))
    issue(service, pid, a, "resume")
    assert service.claim() is None
    with closing(service.open_db()) as db:
        assert interactions.responses(db, a) == {}
    assert (
        service.tool_response(pid, a, ToolResponse(**choice(card.model_dump(), "reject"))).phase
        == "queued"
    )


def test_ambiguous_input_holds_write_until_user_chooses(tmp_path):
    from study_route.runtime import task_commands
    from study_route.runtime.contracts import Conflict

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, card = wait_for_write(service, pid)
    old = task(service, a)
    with service._write() as db:
        question = task_commands.clarify(db, pid, old["id"], old["revision"])
        assert "修改" in question and "新任务" in question
        assert interactions.responses(db, a) == {}
    assert task(service, a)["pause_reason"] == "user"
    with service._write() as db, pytest.raises(Conflict):
        task_commands.clarify(db, pid, old["id"], old["revision"])


def test_direct_cancel_is_published_before_another_claim(tmp_path):
    from study_route.runtime import task_commands

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, _ = wait_for_write(service, pid)
    b = submit(service, pid, "B")
    cmd = command(service, a, "cancel")
    with service._write() as db:
        receipt = task_commands.apply(db, pid, cmd)
    service.reap_expired()
    assert task(service, a)["state"] == "canceled"
    assert service.claim().turn_id == b
    assert service.task_command(pid, cmd) == receipt


def test_restart_and_explicit_resume_do_not_inherit_new_grants(tmp_path):
    from study_route.runtime import task_commands
    from study_route.runtime.contracts import Conflict
    from study_route.workspace_files import store as files

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    service.start_instance()
    a = submit(service, pid, "A")
    service.stop_instance()
    service.start_instance()
    assert service.claim() is None
    issue(service, pid, a, "resume")
    owner = service.claim()
    assert owner.turn_id == a
    issue(service, pid, a, "pause")
    assert not service.finish(owner, None)
    with service._write() as db:
        files.set_access(db, pid, False, 0)
        files.set_access(db, pid, True, 1)
        diff = task_commands.differences(db, task(service, a))
        assert diff["changes"] == ["files"]
    with pytest.raises(Conflict):
        issue(service, pid, a, "resume", command_id="regrant", selection={"digest": diff["digest"]})
    assert service.claim() is None
    service.stop_instance()


def test_cancel_priority_while_third_task_running(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, _ = wait_for_write(service, pid)
    b = submit(service, pid, "B")
    c = submit(service, pid, "C")
    issue(service, pid, a, "prioritize", other_task_id=task(service, b)["id"])
    issue(service, pid, b, "pause")
    owner = service.claim()
    assert owner.turn_id == c
    issue(service, pid, b, "cancel")
    assert not task(service, a)["active"]
    assert service.finish(owner, gateway.Outcome(reply={"text": "ok", "citations": []}))
    assert task(service, a)["active"]


def test_explicit_resume_rechecks_live_authority(tmp_path):
    from study_route.runtime.contracts import Conflict

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    issue(service, pid, a, "pause")
    cap = service.capabilities["chat"]
    service.capabilities["chat"] = replace(
        cap, ports=replace(cap.ports, allowed_projects=frozenset())
    )
    with pytest.raises(Conflict):
        issue(service, pid, a, "resume")
    assert task(service, a)["pause_reason"] == "user"


def test_library_selection_works_without_a_chat_runtime():
    import sqlite3

    from study_route.materials import library
    from study_route.source_library import catalog
    from study_route.turns import service

    with closing(sqlite3.connect(":memory:")) as db, db:
        db.row_factory = sqlite3.Row
        library.init_db(db)
        service.init_db(db)
        pid = catalog.bootstrap(db)
        lid = catalog.create(db, "One")
        selection.set_defaults(db, pid, [lid])
        selection.set_selection(db, pid, "standalone", "none", [])
        assert selection.effective(db, pid, "standalone") == set()
        assert selection.effective(db, pid, "other") == {lid}


def test_lost_scope_fences_staged_commit(tmp_path):
    from study_route.runtime.contracts import Conflict

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    owner = service.claim()
    draft = effects.Change(
        area="file",
        operation="create",
        target="report.md",
        content="new",
        effect_id=a,
        digest=hashlib.sha256(b"new").hexdigest(),
    )
    with service._write() as db:
        db.execute(
            "INSERT INTO runtime_calls(turn_id,step,state,generation) VALUES(?,'write.1','prepared',?)",
            (a, owner.generation),
        )
        db.execute(
            """INSERT INTO runtime_effects(turn_id,step,effect_id,tool,version,binding,kind,draft,staged,grant_digest)
                    VALUES(?,'write.1',?,'write_file','1','{}','apply',?,1,?)""",
            (a, a, draft.model_dump_json(), draft.approval_digest()),
        )
        db.execute("CREATE TABLE published(target TEXT)")
        selection.set_selection(db, pid, "one", "none", [])
    with service._write() as db:

        def save():
            db.execute("INSERT INTO published VALUES('report.md')")
            return {"version": "1"}

        with pytest.raises(Conflict):
            effects.commit_once(db, a, save)
        assert db.execute("SELECT count(*) FROM published").fetchone()[0] == 0
    assert not service.finish(owner, None)
    assert task(service, a)["pause_reason"] == "authorization"


def test_original_queue_order_after_overlapping_priority(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, _ = wait_for_write(service, pid)
    b, c, d = [submit(service, pid, name) for name in "BCD"]
    issue(service, pid, a, "prioritize", other_task_id=task(service, b)["id"])
    issue(service, pid, b, "pause")
    owner = service.claim()
    assert owner.turn_id == c
    issue(service, pid, c, "prioritize", other_task_id=task(service, d)["id"])
    assert not service.finish(owner, None)
    other = service.claim()
    assert other.turn_id == d
    issue(service, pid, b, "cancel")
    assert service.finish(other, gateway.Outcome(reply={"text": "ok", "citations": []}))
    assert task(service, a)["active"] and not task(service, c)["active"]
    issue(service, pid, a, "cancel")
    assert service.claim().turn_id == c


def test_cancel_during_handoff_still_runs_priority_first(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a, b, c = [submit(service, pid, name) for name in "ABC"]
    owner = service.claim()
    assert owner.turn_id == a
    issue(service, pid, a, "prioritize", other_task_id=task(service, c)["id"])
    issue(service, pid, a, "cancel")
    assert not service.finish(owner, None)
    assert service.claim().turn_id == c
    assert not task(service, b)["active"]


def test_sessionless_pause_releases_execution(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A", None)
    owner = service.claim()
    issue(service, pid, a, "pause")
    assert not service.finish(owner, None)
    assert not task(service, a)["active"]
    assert service.claim() is None


@pytest.mark.parametrize("kind", ["prioritize", "pause", "amend"])
@pytest.mark.parametrize("external", [False, True])
def test_completed_dispatch_after_intervention(tmp_path, kind, external):
    from study_route.runtime import ledger
    from study_route.runtime.contracts import Conflict

    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    owner = service.claim()
    calls = []
    if kind == "prioritize":
        b = submit(service, pid, "B")
        extra = {"other_task_id": task(service, b)["id"]}
    else:
        extra = {"text": "new goal"} if kind == "amend" else {}

    def remote(*args, **kwargs):
        if not external:
            kwargs["before_send"]()
        calls.append("sent")
        issue(service, pid, a, kind, **extra)
        assert service.claim() is None
        if not external:
            kwargs["on_usage"]({"total_tokens": 23})
        return {"text": "obsolete"}

    step = "external.1" if external else "plan.1"

    def dispatch(claim):
        execution = service._gateway(claim)
        if external:
            return execution.external(step, authorized=lambda _: True, invoke=remote)
        return execution.model(step, remote)

    with pytest.raises(Conflict):
        dispatch(owner)
    assert not service.finish(owner, None)
    assert task(service, a)["state"] == "interrupted"
    with closing(service.open_db()) as db:
        row = ledger.call(db, a, step)
        assert row["state"] == "completed" and row["checkpoint"] is None
        assert store.load(db, pid, a)["result"] is None
    if not external:
        assert service.calls(pid, a).calls[0].usage == {"total_tokens": 23}
    if kind == "prioritize":
        other = service.claim()
        assert other.turn_id == b
        assert service.finish(other, gateway.Outcome(reply={"text": "ok", "citations": []}))
    elif kind == "pause":
        issue(service, pid, a, "resume")
    resumed = service.claim()
    assert resumed.turn_id == a
    with pytest.raises(gateway.Failure, match=gateway.STAGE_SCOPE_CHANGED):
        dispatch(resumed)
    assert calls == ["sent"]


@pytest.mark.parametrize("timeout", [True, False])
def test_unconfirmed_dispatch_still_requires_reconciliation(tmp_path, timeout):
    pid, _, _ = setup(tmp_path, None)
    service = worker(tmp_path, pid)
    a = submit(service, pid, "A")
    owner = service.claim()

    def interrupted(_, before_send, **kwargs):
        before_send()
        issue(service, pid, a, "pause")
        if timeout:
            raise TimeoutError()
        return {"text": "late without usage"}

    from study_route.runtime.contracts import Conflict

    with pytest.raises(TimeoutError if timeout else Conflict):
        service._gateway(owner).model("plan.1", interrupted)
    assert not service.finish(owner, None)
    assert task(service, a)["state"] == "reconciliation_required"
    assert service.calls(pid, a).calls[0].state == "unknown"


@pytest.mark.parametrize("policy_changed", [True, False])
def test_incompatible_queue_head_is_skipped_only_after_revocation(tmp_path, policy_changed):
    pid, _, _ = setup(tmp_path, None)
    old = worker(tmp_path, pid)
    ports = old.capabilities["chat"].ports
    with old._write() as db:
        tool_scope.observe(db, ports)
        tool_scope.confirm(db, pid, ports, True, tool_scope.status(db, pid, ports)["revision"])
    a = submit(old, pid, "A")
    new = worker(tmp_path, pid)
    changed = replace(ports, model=replace(ports.model, base_url="http://127.0.0.1:8055/v1"))
    new.capabilities["chat"] = replace(new.capabilities["chat"], ports=changed)
    if policy_changed:
        with new._write() as db:
            tool_scope.observe(db, changed)
            tool_scope.confirm(
                db, pid, changed, True, tool_scope.status(db, pid, changed)["revision"]
            )
    b = submit(new, pid, "B")
    owner = new.claim()
    if policy_changed:
        assert owner and owner.turn_id == b
        assert task(old, a)["pause_reason"] == "authorization"
        assert old.claim() is None
    else:
        assert owner is None
        assert task(old, a)["pause_reason"] is None
        assert old.claim().turn_id == a
