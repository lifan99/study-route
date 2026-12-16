"""User interventions. The caller owns the same writer as the turn and its projection."""

import json
import sqlite3
from hashlib import sha256

from . import effects, ledger, store, task_budget, tasks
from .contracts import Conflict, TaskCommand

TERMINAL = {"completed", "canceled", "failed"}


def current(db, tid):
    row = db.execute("SELECT * FROM agent_tasks WHERE current_turn_id=?", (tid,)).fetchone()
    return dict(row) if row else None


def _authority(db, task):
    # The activity owns the domain projection. Only compare opaque epochs here.
    policy = dict(
        db.execute("SELECT * FROM agent_task_policy WHERE task_id=?", (task["id"],)).fetchone()
    )
    pin = ledger.scope(db, task["current_turn_id"])
    policy.update(route=pin["route_id"], limits=pin["limits_json"])
    return policy


def authority_changed(db, task):
    """Persistent policy changes only. Worker-local capabilities are irrelevant."""
    return _authority(db, task) != json.loads(task["authority"] or "{}")


def pause_revoked(db, task):
    _hold(db, task, "authorization")


def pin(db, tid):
    task = current(db, tid)
    db.execute(
        "UPDATE agent_tasks SET authority=? WHERE id=? AND authority IS NULL",
        (json.dumps(_authority(db, task)), task["id"]),
    )


def differences(db, task, ports=None):
    """Return only change categories and a token bound to this task and revision."""
    now = _authority(db, task)
    if ports:
        now["route"] = ports.route_id
    saved = json.loads(task["authority"] or "{}")
    changes = [key for key in now if now[key] != saved.get(key)]
    scope = ledger.scope(db, task["current_turn_id"])
    limits = ledger.pinned_limits(scope)
    if ports:
        if ports.dispatch_blocker(task["project_id"], {}) or scope["dispatch_blocker"]:
            changes.append("egress")
        limits = limits.restricted_by(ports.limits)
    tid = task["current_turn_id"]
    limits = task_budget.effective(db, tid, limits)
    _, calls, tokens = ledger.spent(db, tid)
    if (
        calls >= limits.max_model_calls
        or tokens >= limits.turn_output_tokens
        or not limits.stage_output_tokens
        or (task["state"] != "running" and task_budget.billing(db, task["id"])[2])
    ):
        changes.append("budget")
    digest = sha256(
        json.dumps([task["revision"], now, changes], sort_keys=True).encode()
    ).hexdigest()
    return {"changes": changes, "digest": digest}


def _check(db, task, ports=None):
    if task["pause_reason"] or task["pending"] or differences(db, task, ports)["changes"]:
        raise Conflict("任务已暂停或范围、额度已改变")


def require_input(db, tid):
    task = current(db, tid)
    if task:
        _check(db, task)
        if not task["active"]:
            raise Conflict("请先切回此任务")


def boundary(db: sqlite3.Connection, tid: str, generation: int) -> dict:
    """Read under the action's own lock. A rejected executor may only settle its calls."""
    task = current(db, tid)
    if (
        not task
        or not task["active"]
        or not store.owns(store.load(db, task["project_id"], tid), generation)
    ):
        raise Conflict("任务执行权已失效")
    if task["pending"] or task["pause_reason"]:
        raise Conflict("任务已暂停或目标已修订")
    # The last permitted call may still checkpoint and publish. Budget is
    # rechecked at handoff and again by the gateway before each new dispatch.
    if authority_changed(db, task):
        raise Conflict("任务授权已改变")
    return task


def _hold(db, task, reason, other=None):
    db.execute(
        """UPDATE agent_tasks SET pause_reason=?,preempted_by=?,revision=revision+1,
               active=CASE WHEN state='running' THEN active ELSE 0 END WHERE id=?""",
        (reason, other, task["id"]),
    )


def wait_for_model(db, tid):
    _hold(db, current(db, tid), "waiting_model")


def activate(db, task, ports=None):
    """At admission to the slot, compare a fresh view with the immutable original."""
    if task["pause_reason"] or task["pending"]:
        return False
    if differences(db, task, ports)["changes"]:
        pause_revoked(db, task)
        return False
    db.execute(
        "UPDATE agent_tasks SET active=1,revision=revision+1 WHERE id=? AND active=0", (task["id"],)
    )
    return True


def after_transition(db, tid, ports):
    """Transfer only after the outgoing owner has released its lease or reached a wait."""
    task = current(db, tid)
    if not task:
        return
    if task["state"] == "interrupted" and task["pause_reason"]:
        db.execute("UPDATE agent_tasks SET active=0 WHERE id=?", (task["id"],))
    elif task["state"] not in TERMINAL:
        return

    if not task["session_id"]:
        return
    session = task["project_id"], task["session_id"]
    if db.execute(
        "SELECT 1 FROM agent_tasks WHERE project_id=? AND session_id=? AND active=1", session
    ).fetchone():
        return
    # A cancellation can itself be the outgoing worker's safe handoff.
    if task["preempted_by"]:
        other = tasks.snapshot(db, task["project_id"], task["preempted_by"])
        if other["state"] in {"queued", "interrupted"} and activate(db, other, ports):
            return

    # Several displaced tasks may be eligible after overlapping interruptions.
    # Leave the others linked to their finished preemptor until the next release.
    waiting = db.execute(
        """SELECT a.* FROM agent_tasks a JOIN agent_tasks b ON b.id=a.preempted_by
           WHERE a.project_id=? AND a.session_id=? AND a.pause_reason='preempted'
             AND a.pending IS NULL AND b.state IN ('completed','canceled','failed')
           ORDER BY a.position""",
        session,
    ).fetchall()
    for parent in waiting:
        db.execute(
            "UPDATE agent_tasks SET pause_reason=NULL,preempted_by=NULL WHERE id=?", (parent["id"],)
        )
        if activate(db, current(db, parent["current_turn_id"]), ports):
            return


def clarify(db, pid, task_id, expected_revision):
    """An ambiguous follow-up touching a prepared write needs an explicit choice."""
    task = tasks.snapshot(db, pid, task_id)
    if task["revision"] != expected_revision:
        raise Conflict("任务已改变，请刷新后重试")
    if (
        task["active"]
        and not task["pending"]
        and db.execute(
            """SELECT 1 FROM runtime_effects e JOIN runtime_calls c USING(turn_id,step)
        WHERE e.turn_id=? AND c.state='prepared' AND e.kind IN ('preview','confirm','apply')""",
            (task["current_turn_id"],),
        ).fetchone()
    ):
        _hold(db, task, "user")
        return "你想了解当前操作、修改目标，还是另开新任务？"
    return None


PENDING = """SELECT * FROM agent_tasks WHERE pending='cancel'
              OR (pending='amend' AND state<>'running') LIMIT 32"""


def drain(db, publisher):
    """Also handle commands submitted by a connection without a projection."""
    for row in db.execute(PENDING).fetchall():
        synchronize(db, publisher, row)


def synchronize(db, publisher, task):
    """Publish a task-level cancellation or revoked wait through the existing turn log."""
    tid = task["current_turn_id"]
    row = store.load(db, task["project_id"], tid)
    if task["pending"] == "cancel":
        ledger.abandon(db, tid)
        store.transition(db, publisher, row, "canceled", reason="canceled")
    elif task["pending"] == "amend" and row["phase"] != "running":
        store.transition(db, publisher, row, "queued")


def interrupt(db, publisher, row):
    """At worker exit, settle unknown effects before another executor can take the slot."""
    task = current(db, row["id"])
    if not task:
        return tasks.is_task_turn(db, row["id"])
    if task["pending"] == "cancel":
        synchronize(db, publisher, task)
        return True
    if not task["pause_reason"] and authority_changed(db, task):
        pause_revoked(db, task)
    elif not task["pause_reason"] and not task["pending"]:
        return False
    if ledger.abandon(db, row["id"]):
        store.transition(
            db, publisher, row, "reconciliation_required", reason="external_result_unknown"
        )
    else:
        store.transition(db, publisher, row, "interrupted")
    return True


def _execute(db, task, cmd, ports, publisher):
    tid = task["current_turn_id"]
    state = task["state"]
    if cmd.kind == "explain":
        if state == "waiting_input":
            return {"explanation": "需要先核对你的选择，避免未经确认就继续操作。"}
        if task["pause_reason"]:
            return {"explanation": "任务已暂停。继续前会重新核对授权和剩余额度。"}
        return {"explanation": "先核对任务目标和已完成的操作，避免重复执行。"}
    if state in TERMINAL or task["pending"] == "cancel":
        raise Conflict("任务已结束")
    if cmd.kind == "clarify":
        question = clarify(db, task["project_id"], task["id"], cmd.expected_revision)
        if not question:
            raise Conflict("没有待澄清的操作")
        return {"explanation": question}
    if cmd.kind == "cancel":
        db.execute(
            "UPDATE agent_tasks SET pending='cancel',revision=revision+1 WHERE id=?", (task["id"],)
        )
        ledger.abandon(db, tid)
    elif state == "reconciliation_required":
        raise Conflict("请先核对未确定的操作")
    elif cmd.kind == "pause":
        _hold(db, task, "user")
    elif cmd.kind == "prioritize":
        other = tasks.snapshot(db, task["project_id"], cmd.other_task_id)
        if (
            not task["active"]
            or not task["session_id"]
            or task["session_id"] != other["session_id"]
            or other["active"]
            or other["state"] not in {"queued", "interrupted"}
        ):
            raise Conflict("只能切换到同一会话的排队任务")
        _check(db, task, ports)
        _check(db, other, ports)
        _hold(db, task, "preempted", other["id"])
        if state != "running":
            activate(db, other, ports)
    elif cmd.kind == "resume":
        if state == "running" or not task["pause_reason"] or task["pending"]:
            raise Conflict("任务尚不可继续")
        if db.execute(
            """SELECT 1 FROM agent_tasks WHERE project_id=? AND session_id=? AND active=1 AND id<>?""",
            (task["project_id"], task["session_id"], task["id"]),
        ).fetchone():
            raise Conflict("会话中已有执行任务")
        if task["pause_reason"] == "waiting_model" and (
            not getattr(ports, "native_tools", False)
            or not cmd.selection
            or not cmd.recipient_revision
        ):
            raise Conflict("请先选择支持工具的模型并确认授权")
        if cmd.has_task_options or (publisher and state == "interrupted"):
            if not publisher:
                raise Conflict("请从任务入口确认范围和额度")
            publisher.resume_options(db, task, cmd)
            task = tasks.snapshot(db, task["project_id"], task["id"])
        if differences(db, task, ports)["changes"]:
            raise Conflict("范围或额度已改变，请核对并重新授权")
        db.execute(
            """UPDATE agent_tasks SET pause_reason=NULL,preempted_by=NULL,active=1,
                   revision=revision+1 WHERE id=?""",
            (task["id"],),
        )
    elif cmd.kind == "amend":
        db.execute(
            """UPDATE agent_tasks SET goal=?,goal_revision=goal_revision+1,
                   pending='amend',revision=revision+1 WHERE id=?""",
            (cmd.text, task["id"]),
        )
        effects.discard(db, tid)
    if cmd.kind in {"cancel", "amend"}:
        db.execute(
            "UPDATE runtime_calls SET state='canceled' WHERE turn_id=? AND state='prepared'", (tid,)
        )
    return {}


def apply(
    db: sqlite3.Connection, pid: str, cmd: TaskCommand, *, publisher=None, ports=None, project=None
) -> dict:
    """The original scope turn anchors receipts even after a successor is admitted."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    task = tasks.snapshot(db, pid, cmd.task_id)
    key = (task["scope_turn_id"], "task", cmd.command_id)
    request = json.dumps(cmd.model_dump(), sort_keys=True, allow_nan=False)
    prior = db.execute(
        """SELECT request,receipt FROM runtime_commands
                       WHERE turn_id=? AND origin=? AND command_id=?""",
        key,
    ).fetchone()
    if prior:
        if prior["request"] != request:
            raise Conflict("命令编号已用于不同内容")
        receipt = json.loads(prior["receipt"])
        return project(db, task, receipt) if project else receipt
    if task["revision"] != cmd.expected_revision:
        raise Conflict("任务已改变，请刷新后重试")
    detail = _execute(db, task, cmd, ports, publisher)
    updated = tasks.snapshot(db, pid, cmd.task_id)
    if publisher and cmd.kind in {"cancel", "amend"}:
        synchronize(db, publisher, updated)
        updated = tasks.snapshot(db, pid, cmd.task_id)
    receipt = {k: updated[k] for k in ("revision", "goal_revision", "state", "pause_reason")}
    if updated["pending"]:
        receipt["pending"] = updated["pending"]
    receipt.update(task_id=cmd.task_id, command_id=cmd.command_id, kind=cmd.kind, **detail)
    result = project(db, updated, receipt) if project else receipt
    db.execute(
        "INSERT INTO runtime_commands VALUES(?,?,?,?,?)", (*key, request, json.dumps(receipt))
    )
    return result
