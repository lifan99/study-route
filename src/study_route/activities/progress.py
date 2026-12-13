"""Read project-authorized activity rows and their durable checkpoints as public progress."""

import json
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from study_route.agent.model import before_model_call, model_usage
from study_route.runtime import effects, interactions
from study_route.runtime import store as runtime_store
from study_route.runtime.contracts import Conflict
from study_route.runtime.gateway import Failure, GatewayCapability
from study_route.turns.questions import SubmissionConflict
from study_route.workflows import ChatRuntimeStatus, RunPage, make_page


def init_db(db: sqlite3.Connection) -> None:
    columns = {r[1] for r in db.execute("PRAGMA table_info(activity_runs)")}
    if "projected_state" not in columns:
        db.execute("ALTER TABLE activity_runs ADD COLUMN projected_state TEXT")
    if "automatic" not in columns:
        db.execute("ALTER TABLE activity_runs ADD COLUMN automatic INTEGER NOT NULL DEFAULT 0")
    if "reason" not in columns:
        db.execute("ALTER TABLE activity_runs ADD COLUMN reason TEXT")
    if "public_state" not in {r[1] for r in db.execute("PRAGMA table_info(activity_events)")}:
        db.execute("ALTER TABLE activity_events ADD COLUMN public_state TEXT")
    db.execute(
        """CREATE TABLE IF NOT EXISTS activity_usage(
        run_id TEXT NOT NULL REFERENCES activity_runs(id),owner TEXT NOT NULL,call INTEGER NOT NULL,
        counts TEXT NOT NULL,PRIMARY KEY(run_id,owner,call))"""
    )


def last_seq(db: sqlite3.Connection, run_id: str) -> int:
    return db.execute(
        "SELECT coalesce(max(seq),0) FROM activity_events WHERE run_id=?", (run_id,)
    ).fetchone()[0]


def state(row: sqlite3.Row, output: dict) -> tuple[str, str | None]:
    stored = row["state"]
    reason = row["reason"]
    if "engine_version" in row.keys() and row["engine_version"] == 2:
        if stored in {"awaiting_answer", "awaiting_confirmation"}:
            return "waiting", reason
        if row["projected_state"] is not None:
            return row["projected_state"], reason
        return stored, reason
    leased = stored == "running" or (stored == "queued" and row["automatic"])
    if leased and (row["lease_until"] or 0) <= time.time():
        return "interrupted", "worker_lost"
    if stored == "awaiting_answer":
        return "waiting", "clarification_required"
    if stored == "awaiting_confirmation":
        return "waiting", "confirm_outline" if "outline" in output else "confirm_proposal"
    if stored == "completed" and row["activity"] == "book":
        chapters = output.get("chapters", [])
        if any(chapter.get("gap") for chapter in chapters):
            return ("partial" if any(c["text"] for c in chapters) else "failed"), "chapter_gap"
    if stored == "completed" and row["activity"] == "research":
        sections = output.get("sections", [])
        if not any(
            s.get("text", "").strip() and (s.get("sources") or s.get("external_sources"))
            for s in sections
        ):
            return "failed", "missing_evidence"
        if any(s.get("gap") or s.get("unavailable") for s in sections):
            return "partial", "source_gap"
    if stored == "failed" and row["activity"] == "solve" and output.get("unresolved"):
        return ("partial" if output["steps"] else "failed"), reason
    if stored == "failed" and reason == "budget_exhausted" and has_checkpoint(output):
        return "partial", reason
    return stored, reason or {"canceled": "canceled", "failed": "failed"}.get(stored)


def has_checkpoint(output: dict) -> bool:
    # The marker set at book admission is not a submitted proposal.
    return any(key != "confirm_proposal" for key in output)


def interaction_visible(db, runtime, pid, tid, *, read=None) -> bool:
    """All progress, history and command receipts use the same current scope."""
    from . import tool_scope

    if runtime is None:
        return False
    cap = runtime.capabilities.get("chat")
    if not isinstance(cap, GatewayCapability) or not cap.ports.model:
        return False
    if read is None:
        turn = runtime_store.load(db, pid, tid)
        read = runtime.saved_visibility(db, pid, tid, json.loads(turn["sources"]))
    if not read.answer_visible:
        return False
    try:
        # The saved answer policy permits historical web citations. A live card
        # additionally needs the full dependency set to remain usable now.
        scope = tool_scope.pin(db, pid, tid, cap.ports.model.route_id)
        _, _, refs = tool_scope.require(db, scope, "resume", ())
        effects.check_pending(db, tid, scope, refs, cap.ports)
    except (Failure, Conflict):
        return False
    return True


def chat_status(db, turn, *, visible: bool, output: dict | None = None) -> ChatRuntimeStatus:
    from . import effect_visibility, memory

    snapshot = runtime_store.snapshot(turn)
    receipts = effects.receipts(db, snapshot.turn_id, local_only=not visible)
    for receipt in receipts or ():
        if "file_id" in receipt:
            view = effect_visibility.project(
                db,
                turn["project_id"],
                snapshot.turn_id,
                receipt["effect_id"],
                allow_details=visible,
            )
            if view["applied"]:
                receipt.pop("target", None)
                receipt.update(view)
        if "memory_id" in receipt:
            receipt["can_undo"] = memory.can_undo(db, turn["project_id"], receipt)
    return ChatRuntimeStatus(
        phase=snapshot.phase,
        allowed_actions=[
            action for action in snapshot.allowed_actions if visible or action != "tool-response"
        ],
        plan=interactions.progress(
            db, snapshot, learning_published=bool(output and output.get("learning_handoff"))
        )
        if visible
        else None,
        pending=interactions.pending(db, snapshot) if visible else None,
        effects=receipts,
    )


def page(db: sqlite3.Connection, row: sqlite3.Row, after: int, *, runtime=None) -> RunPage:
    run_id = row["id"]
    output = json.loads(row["output"])
    current, reason = state(row, output)
    counts = Counter()
    for (reported,) in db.execute("SELECT counts FROM activity_usage WHERE run_id=?", (run_id,)):
        counts.update(json.loads(reported))
    checkpoint = has_checkpoint(output)
    chat_runtime = None
    artifact_actions = None
    if "engine_version" in row.keys() and row["engine_version"] == 2:
        checkpoint = (
            checkpoint
            or db.execute(
                "SELECT 1 FROM runtime_calls WHERE turn_id=? AND state='completed'",
                (run_id,),
            ).fetchone()
            is not None
        )
        for (reported,) in db.execute("SELECT usage FROM runtime_calls WHERE turn_id=?", (run_id,)):
            counts.update(json.loads(reported))
        turn = runtime_store.load(db, row["project_id"], run_id)
        if turn["artifact"] is not None:
            artifact_actions = runtime_store.actions(turn)
        if row["activity"] == "chat":
            visible = interactions.present(db, run_id) and interaction_visible(
                db, runtime, row["project_id"], run_id
            )
            chat_runtime = chat_status(db, turn, visible=visible, output=output)
            if (
                runtime is not None
                and chat_runtime.allowed_actions
                and chat_runtime.phase != "reconciliation_required"
                and not runtime.can_resume_chat(db, turn)
            ):
                reason = "capability_changed"
                chat_runtime.allowed_actions = ["cancel"]
    end = last_seq(db, run_id)
    if after > end:
        raise SubmissionConflict("事件位置超出本次运行，请重新载入")
    events = db.execute(
        """SELECT seq,coalesce(public_state, CASE
           WHEN state='awaiting_confirmation' THEN 'waiting'
           WHEN seq=? AND state='completed' THEN ?
           ELSE state END) FROM activity_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT 100""",
        (end, current, run_id, after),
    )
    page = make_page(
        kind="activity",
        run_id=run_id,
        state=current,
        reason=reason,
        has_checkpoint=checkpoint,
        usage=counts,
        after=after,
        last_seq=end,
        events=events,
        chat_runtime=chat_runtime,
    )
    if artifact_actions is not None:
        page.engine_version = 2
        page.allowed_actions = artifact_actions
    return page


@contextmanager
def claim_calls(
    db: sqlite3.Connection, run_id: str, owner: str, guard: Callable[[], None]
) -> Iterator[None]:
    calls = 0

    def receipt(counts: dict[str, int]) -> None:
        nonlocal calls
        calls += 1
        # Commit the provider receipt even if cancellation fences the eventual result.
        with db:
            db.execute(
                "INSERT INTO activity_usage(run_id,owner,call,counts) VALUES(?,?,?,?)",
                (run_id, owner, calls, json.dumps(counts)),
            )

    token = model_usage.set(receipt)
    check_token = before_model_call.set(guard)
    try:
        yield
    finally:
        before_model_call.reset(check_token)
        model_usage.reset(token)
