"""Local durable call identities; callers own the SQLite transaction and publication fence."""

import json
import sqlite3
from dataclasses import asdict, dataclass
from typing import Literal

from pydantic import BaseModel

from .contracts import Submission


@dataclass(frozen=True)
class Limits:
    """Token reservations bound output. Model-call and local-search counts have distinct units."""

    stage_output_tokens: int = 768
    turn_output_tokens: int = 1024
    max_model_calls: int = 1
    max_searches: int = 1
    max_external: int = 4
    max_actions: int = 12

    def __post_init__(self):
        if any(type(v) is not int or v < 0 or v > 65536 for v in asdict(self).values()):
            raise ValueError("网关预算超出范围")

    def restricted_by(self, live: "Limits") -> "Limits":
        return Limits(**{k: min(v, getattr(live, k)) for k, v in asdict(self).items()})


class Call(BaseModel):
    step: str
    state: Literal["prepared", "sent", "completed", "failed", "unknown", "canceled"]
    attempts: int
    max_tokens: int
    usage: dict[str, int]


class History(BaseModel):
    calls: list[Call]
    evidence: list[dict]


def migrate(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_gateway_scopes(
        turn_id TEXT PRIMARY KEY REFERENCES runtime_turns(id), selection TEXT NOT NULL,
        editions TEXT NOT NULL, limits_json TEXT NOT NULL, route_id TEXT NOT NULL, dispatch_blocker TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_calls(
        turn_id TEXT NOT NULL REFERENCES runtime_turns(id), step TEXT NOT NULL,
        state TEXT NOT NULL, generation INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        max_tokens INTEGER NOT NULL DEFAULT 0, usage TEXT NOT NULL DEFAULT '{}',
        checkpoint TEXT, PRIMARY KEY(turn_id,step))""")

    # An intentionally fenced response keeps its charge, never its body.
    # A legacy NULL alone cannot distinguish this from a lost checkpoint.
    if "invalidated" not in {row[1] for row in db.execute("PRAGMA table_info(runtime_calls)")}:
        db.execute(
            "ALTER TABLE runtime_calls ADD COLUMN invalidated INTEGER NOT NULL DEFAULT 0 CHECK(invalidated IN (0,1))"
        )

    db.execute("""CREATE TABLE IF NOT EXISTS runtime_call_attempts(
        turn_id TEXT NOT NULL REFERENCES runtime_turns(id), step TEXT NOT NULL,
        attempt INTEGER NOT NULL, state TEXT NOT NULL, max_tokens INTEGER NOT NULL,
        quote TEXT, reserved INTEGER, charged INTEGER, usage TEXT,
        PRIMARY KEY(turn_id,step,attempt))""")
    if "correction_keys" not in {
        row[1] for row in db.execute("PRAGMA table_info(runtime_call_attempts)")
    }:
        db.execute("ALTER TABLE runtime_call_attempts ADD COLUMN correction_keys TEXT")


def selection(req: Submission) -> str:
    # An omitted edition map asks the server to pin versions. Its receipt must stay
    # distinct from a different client assertion, and survive material replacement.
    fields = [req.material_ids, req.editions]
    if req.capability == "chat":
        fields.append(
            req.model_dump(
                include={
                    "attachment_ids",
                    "import_id",
                    "web_requested",
                    "materials_only",
                    "include_parent_question",
                    "auto_summary",
                    "materials_requested",
                    "session_id",
                    "parent_run_id",
                    "source",
                    "source_required",
                    "memory",
                    "objective_id",
                    "question_id",
                },
                mode="json",
            )
        )
        if req.has_task_options:
            fields[-1].update(
                req.model_dump(
                    include={"selection", "recipient_revision", "limits"},
                    exclude_none=True,
                    mode="json",
                )
            )
        # The old receipt format (and Auto) stays byte-identical.
        if req.reasoning_effort is not None:
            fields[-1]["reasoning_effort"] = req.reasoning_effort
    return json.dumps(fields, sort_keys=True, separators=(",", ":"))


def pin(
    db: sqlite3.Connection,
    tid: str,
    req: Submission,
    editions: dict,
    limits: Limits,
    route: str,
    dispatch_blocker: str | None,
) -> None:
    db.execute(
        "INSERT INTO runtime_gateway_scopes(turn_id,selection,editions,limits_json,route_id,dispatch_blocker) VALUES(?,?,?,?,?,?)",
        (
            tid,
            selection(req),
            json.dumps(editions),
            json.dumps(asdict(limits)),
            route,
            dispatch_blocker,
        ),
    )


def pinned_limits(row: sqlite3.Row) -> Limits:
    data = json.loads(row["limits_json"])
    data.setdefault("max_external", 1)
    return Limits(**data)


def scope(db: sqlite3.Connection, tid: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM runtime_gateway_scopes WHERE turn_id=?", (tid,)).fetchone()


def call(db: sqlite3.Connection, tid: str, step: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM runtime_calls WHERE turn_id=? AND step=?", (tid, step)
    ).fetchone()


def evidence_rows(db: sqlite3.Connection, tid: str, *, include_reads=True) -> list[sqlite3.Row]:
    """Search attempts and successful passage reads, in their actual execution order."""
    # Skip only proven empty reads (e.g. a directory listing). A broken receipt
    # must reach the same decoder as other evidence and fail the projection.
    return db.execute(
        """SELECT step,state,attempts,checkpoint FROM runtime_calls WHERE turn_id=?
           AND (step='search' OR step GLOB 'search.*'
                OR (? AND step GLOB 'read.*' AND state='completed'
                    AND CASE WHEN json_valid(checkpoint)
                             THEN json_type(checkpoint,'$.refs') IS NOT 'array'
                                  OR json_array_length(checkpoint,'$.refs')>0
                             ELSE 1 END))
           ORDER BY rowid""",
        (tid, include_reads),
    ).fetchall()


def evidence_refs(row: sqlite3.Row) -> list[dict]:
    if row["state"] != "completed":
        return []
    result = json.loads(row["checkpoint"])
    refs = result["refs"] if row["step"].startswith("read.") else result
    if not isinstance(refs, list) or not all(isinstance(ref, dict) for ref in refs):
        raise ValueError("无效的资料读取记录")
    return refs


def evidence(db: sqlite3.Connection, tid: str) -> list[dict]:
    """Keep the first position of each verified hit, including a pinned source or follow-up."""
    ordered = {}
    for row in evidence_rows(db, tid):
        for ref in evidence_refs(row):
            key = (ref["material_id"], ref["version"], ref["passage_id"])
            ordered.setdefault(key, ref)
    return list(ordered.values())


ACTION_CHANNELS = frozenset({"search", "read", "external", "interaction", "write"})


def is_action(step: str) -> bool:
    return step.partition(".")[0] in ACTION_CHANNELS


def action_slots(db: sqlite3.Connection, tid: str) -> list[dict]:
    rows = db.execute(
        "SELECT step,state,attempts FROM runtime_calls WHERE turn_id=? ORDER BY rowid", (tid,)
    )
    return [dict(row) for row in rows if row["step"] != "search.seed" and is_action(row["step"])]


def totals(db, tid=None, *, task_id=None, excluding=None):
    """Count all slots in one scan. Attempt detail replaces, never adds to, its slot summary."""
    turns = (
        "SELECT :tid"
        if task_id is None
        else """SELECT turn_id FROM agent_task_turns
        WHERE task_id=:task AND turn_id IS NOT :excluded"""
    )
    rows = db.execute(
        f"""WITH turns(turn_id) AS ({turns})
            SELECT step,attempts,max_tokens FROM runtime_calls c JOIN turns USING(turn_id)
               WHERE attempts>0 AND NOT EXISTS (SELECT 1 FROM runtime_call_attempts a
                     WHERE a.turn_id=c.turn_id AND a.step=c.step)
            UNION ALL
            SELECT step,count(*),sum(max_tokens) FROM runtime_call_attempts JOIN turns USING(turn_id)
               WHERE state<>'unsent' GROUP BY turn_id,step""",
        {"tid": tid, "task": task_id, "excluded": excluding},
    )
    searches = models = tokens = external = actions = 0
    for step, attempts, reserved in rows:
        if is_action(step):
            actions += 1
            channel = step.partition(".")[0]
            if channel == "search":
                searches += attempts
            elif channel == "external":
                external += attempts
        else:
            models += attempts
            tokens += reserved
    return searches, models, tokens, external, actions


def action_counts(db: sqlite3.Connection, tid: str) -> tuple[int, int]:
    """External starts and distinct tool actions. A seed has no start, retries reuse a slot."""
    return totals(db, tid)[3:]


def spent(db: sqlite3.Connection, tid: str) -> tuple[int, int, int]:
    """Physical searches, model sends and reserved output, including pre-crash debits."""
    return totals(db, tid)[:3]


def sent(db: sqlite3.Connection, tid: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM runtime_calls WHERE turn_id=? AND state='sent' LIMIT 1", (tid,)
        ).fetchone()
        is not None
    )


def abandon(db: sqlite3.Connection, tid: str) -> bool:
    """A durable send intent survives loss of its worker, including explicit cancellation."""
    dispatched = db.execute(
        """UPDATE runtime_calls SET state='unknown'
           WHERE turn_id=? AND state='sent'""",
        (tid,),
    ).rowcount
    return bool(
        dispatched
        or db.execute(
            "SELECT 1 FROM runtime_calls WHERE turn_id=? AND state='unknown' LIMIT 1", (tid,)
        ).fetchone()
    )


def history(db: sqlite3.Connection, tid: str, visible: list[dict]) -> History:
    rows = db.execute("SELECT * FROM runtime_calls WHERE turn_id=? ORDER BY rowid", (tid,))
    return History(
        calls=[
            Call(
                step=r["step"],
                state=r["state"],
                attempts=r["attempts"],
                max_tokens=r["max_tokens"],
                usage=json.loads(r["usage"]),
            )
            for r in rows
        ],
        evidence=visible,
    )
