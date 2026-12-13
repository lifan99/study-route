"""SQLite records for owned steps. Callers hold the write transaction for mutations."""

import json
import sqlite3
import time

from . import interactions, ledger, tasks
from .contracts import Action, Conflict, EventPage, EventRecord, Phase, Publisher, Snapshot

MAX_CLAIMS = 64


def migrate(db: sqlite3.Connection) -> None:
    from . import effects

    for statement in (
        """CREATE TABLE IF NOT EXISTS runtime_turns(
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id), capability TEXT NOT NULL,
            capability_version INTEGER NOT NULL, replay_safe INTEGER NOT NULL CHECK(replay_safe IN (0,1)),
            prompt TEXT NOT NULL, phase TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
            last_seq INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0, lease_until REAL,
            reason TEXT, wait_id TEXT, question TEXT, answer TEXT, result TEXT)""",
        """CREATE INDEX IF NOT EXISTS runtime_project ON runtime_turns(project_id)""",
        """CREATE INDEX IF NOT EXISTS runtime_work ON runtime_turns(phase,lease_until)""",
        """CREATE TABLE IF NOT EXISTS runtime_events(turn_id TEXT NOT NULL REFERENCES runtime_turns(id),
            seq INTEGER NOT NULL, phase TEXT NOT NULL, revision INTEGER NOT NULL, legacy_seq INTEGER NOT NULL,
            wait_id TEXT, PRIMARY KEY(turn_id,seq), UNIQUE(turn_id,legacy_seq))""",
        """CREATE TABLE IF NOT EXISTS runtime_commands(turn_id TEXT NOT NULL REFERENCES runtime_turns(id),
            origin TEXT NOT NULL, command_id TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT NOT NULL,
            PRIMARY KEY(turn_id,origin,command_id))""",
        """CREATE INDEX IF NOT EXISTS runtime_activity_command_key ON runtime_commands(command_id)
           WHERE origin='activity'""",
        """CREATE TABLE IF NOT EXISTS runtime_answers(turn_id TEXT NOT NULL REFERENCES runtime_turns(id),
            wait_id TEXT NOT NULL, answer TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY(turn_id,wait_id))""",
    ):
        db.execute(statement)
    columns = {r[1] for r in db.execute("PRAGMA table_info(runtime_turns)")}
    for column in ("sources", "external_sources", "file_sources"):
        if column not in columns:
            db.execute(f"ALTER TABLE runtime_turns ADD COLUMN {column} TEXT NOT NULL DEFAULT '[]'")
    if "native_route" not in columns:
        db.execute("ALTER TABLE runtime_turns ADD COLUMN native_route TEXT")
    for name, declaration in (
        ("artifact", "TEXT"),
        ("artifact_revision", "INTEGER"),
        ("artifact_actions", "TEXT"),
        ("artifact_state", "TEXT"),
        ("submission", "TEXT"),
        ("admission_receipt", "TEXT"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE runtime_turns ADD COLUMN {name} {declaration}")
    if "artifact_revision" not in {r[1] for r in db.execute("PRAGMA table_info(runtime_events)")}:
        db.execute("ALTER TABLE runtime_events ADD COLUMN artifact_revision INTEGER")
    ledger.migrate(db)
    interactions.migrate(db)
    effects.migrate(db)
    tasks.migrate(db)


def load(db: sqlite3.Connection, project_id: str, turn_id: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM runtime_turns WHERE project_id=? AND id=?", (project_id, turn_id)
    ).fetchone()
    if row is None:
        raise KeyError("找不到本项目的回合")
    return row


def owns(row: sqlite3.Row, generation: int) -> bool:
    """Check only under the write lock, including the deadline when no successor exists."""
    return (
        row["phase"] == "running"
        and row["generation"] == generation
        and row["lease_until"] > time.time()
    )


def actions(row: sqlite3.Row) -> list[Action]:
    phase = row["phase"]
    if row["artifact"] is not None and phase in {"waiting_input", "completed", "failed"}:
        offered = json.loads(row["artifact_actions"] or "[]")
        return offered + (["cancel"] if phase == "waiting_input" else [])
    if phase == "waiting_input":
        if row["reason"] == "tool_input_required":
            return ["tool-response", "cancel"]
        return ["answer", "cancel"]
    if phase == "failed":
        return (
            ["retry", "cancel"]
            if row["reason"] in {"execution_failed", "suggestion_invalid", "dispatch_not_started"}
            and row["generation"] < MAX_CLAIMS
            else []
        )
    if phase in {"queued", "running", "interrupted", "reconciliation_required"}:
        return ["cancel"]
    return []


def snapshot(row: sqlite3.Row) -> Snapshot:
    return Snapshot(
        turn_id=row["id"],
        phase=row["phase"],
        revision=row["revision"],
        last_seq=row["last_seq"],
        reason=row["reason"],
        wait_id=row["wait_id"],
        question=row["question"],
        text=row["result"],
        sources=json.loads(row["sources"]),
        external_sources=json.loads(row["external_sources"]),
        file_sources=json.loads(row["file_sources"]),
        artifact=json.loads(row["artifact"]) if row["artifact"] is not None else None,
        artifact_revision=row["artifact_revision"],
        allowed_actions=actions(row),
    )


def transition(
    db: sqlite3.Connection,
    projection: Publisher,
    row: sqlite3.Row,
    phase: Phase,
    *,
    reason: str | None = None,
    wait_id: str | None = None,
    question: str | None = None,
    text: str | None = None,
    sources: list[dict] | None = None,
    external_sources: list[dict] | None = None,
    file_sources: list[dict] | None = None,
) -> sqlite3.Row:
    """Commit state, the public event and its legacy cursor in the owner's transaction.

    Cursors belong to the reader protocol. A worker's fencing generation is independent.
    Only a validated completed step publishes the domain result through the projection.
    """
    updated = db.execute(
        """UPDATE runtime_turns SET phase=?,reason=?,revision=revision+1,
            last_seq=last_seq+1,wait_id=?,question=?,result=?,sources=?,external_sources=?,file_sources=?,
            artifact_actions=CASE WHEN ?='running' THEN NULL ELSE artifact_actions END,
            artifact_state=CASE WHEN ?='running' THEN NULL ELSE artifact_state END,
            lease_until=CASE WHEN ?='running' THEN lease_until END
            WHERE id=? RETURNING *""",
        (
            phase,
            reason,
            wait_id,
            question,
            text,
            json.dumps(sources or [], ensure_ascii=False),
            json.dumps(external_sources or [], ensure_ascii=False),
            json.dumps(file_sources or [], ensure_ascii=False),
            phase,
            phase,
            phase,
            row["id"],
        ),
    ).fetchone()
    if row["capability"] == "chat" and (
        phase == "canceled" or (phase == "failed" and "retry" not in actions(updated))
    ):
        from . import effects

        effects.discard(db, row["id"])
    if row["capability"] == "chat":
        tasks.transition(db, updated)
    legacy = projection.publish(db, updated)
    db.execute(
        """INSERT INTO runtime_events(turn_id,seq,phase,revision,legacy_seq,wait_id,artifact_revision)
           VALUES(?,?,?,?,?,?,?)""",
        (
            row["id"],
            updated["last_seq"],
            phase,
            updated["revision"],
            legacy,
            wait_id,
            updated["artifact_revision"],
        ),
    )
    return updated


def page(db: sqlite3.Connection, row: sqlite3.Row, after: int) -> EventPage:
    if not 0 <= after <= row["last_seq"]:
        raise Conflict("事件位置超出本次运行")
    events = [
        EventRecord(seq=e[0], phase=e[1])
        for e in db.execute(
            "SELECT seq,phase FROM runtime_events WHERE turn_id=? AND seq>? ORDER BY seq LIMIT 100",
            (row["id"], after),
        )
    ]
    cursor = events[-1].seq if events else after
    return EventPage(events=events, next_after=cursor, has_more=cursor < row["last_seq"])
