"""Queue and ownership for native chat. Mutations share the turn writer's transaction."""

import json
import os
import sqlite3
import time
from pathlib import Path
from uuid import uuid4

from .contracts import Conflict

INSTANCE_LEASE = 10.0
_PROCESS = uuid4().hex


def _process_identity(pid: int) -> str | None:
    # Linux start ticks and boot identity distinguish PID reuse. Never probe
    # with a signal. Without procfs trust only peers in this very process.
    if type(pid) is not int or pid <= 0:
        return None
    try:
        fields = (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        if fields[0] in {b"Z", b"X"}:
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}:{int(fields[19])}"  # starttime is field 22, state is field 3
    except (OSError, ValueError, IndexError):
        return _PROCESS if pid == os.getpid() else None


def migrate(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS agent_tasks(
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
        session_id TEXT, request_id TEXT NOT NULL, goal TEXT NOT NULL,
        goal_revision INTEGER NOT NULL DEFAULT 1, position INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued', pause_reason TEXT,
        active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1)),
        generation INTEGER NOT NULL DEFAULT 0,
        scope_turn_id TEXT NOT NULL REFERENCES runtime_gateway_scopes(turn_id),
        current_turn_id TEXT NOT NULL UNIQUE REFERENCES runtime_turns(id),
        UNIQUE(project_id,request_id))""")
    columns = {r[1] for r in db.execute("PRAGMA table_info(agent_tasks)")}
    for name, declaration in (
        ("revision", "INTEGER NOT NULL DEFAULT 1"),
        ("preempted_by", "TEXT REFERENCES agent_tasks(id)"),
        ("authority", "TEXT"),
        ("pending", "TEXT"),
        ("budget", "TEXT"),
        ("max_microunits", "INTEGER"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE agent_tasks ADD COLUMN {name} {declaration}")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_session_owner
        ON agent_tasks(project_id,session_id) WHERE active=1 AND session_id IS NOT NULL""")
    db.execute("""CREATE INDEX IF NOT EXISTS agent_queue
        ON agent_tasks(project_id,session_id,position)""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_task_turns(
        turn_id TEXT PRIMARY KEY REFERENCES runtime_turns(id),
        task_id TEXT NOT NULL REFERENCES agent_tasks(id))""")
    db.execute("CREATE INDEX IF NOT EXISTS agent_turns_by_task ON agent_task_turns(task_id)")
    # Keep the order of the original fitted windows even if a dependency row is lost.
    db.execute("""CREATE TABLE IF NOT EXISTS agent_task_inputs(
        turn_id TEXT NOT NULL REFERENCES agent_task_turns(turn_id),
        step TEXT NOT NULL, window_order INTEGER NOT NULL, parents TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(turn_id,step))""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_task_segments(
        turn_id TEXT PRIMARY KEY REFERENCES agent_task_turns(turn_id),
        task_id TEXT NOT NULL REFERENCES agent_tasks(id), progress TEXT NOT NULL,
        receipt TEXT NOT NULL, UNIQUE(task_id, receipt))""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_obligations(
        task_id TEXT NOT NULL REFERENCES agent_tasks(id), goal_revision INTEGER NOT NULL,
        items TEXT NOT NULL, PRIMARY KEY(task_id,goal_revision))""")
    db.execute("""CREATE TABLE IF NOT EXISTS agent_instances(
        id TEXT PRIMARY KEY, lease_until REAL NOT NULL, pid INTEGER NOT NULL, process TEXT NOT NULL)""")


def admit(
    db: sqlite3.Connection, pid: str, sid: str | None, request_id: str, tid: str, snapshot: dict
) -> str:
    """Use the existing receipt and authority pin. Never copy mutable scope into a task."""
    prior = db.execute(
        """SELECT a.id,a.session_id,a.scope_turn_id,t.prompt FROM agent_tasks a
           JOIN runtime_turns t ON t.id=a.scope_turn_id WHERE a.project_id=? AND request_id=?""",
        (pid, request_id),
    ).fetchone()
    if prior:
        if prior[1:] != (sid, tid, snapshot["prompt"]):
            raise Conflict("任务的会话或发送内容已改变")
        return prior["id"]
    task_id = uuid4().hex
    db.execute(
        """INSERT INTO agent_tasks(id,project_id,session_id,request_id,goal,position,
                                   scope_turn_id,current_turn_id)
           SELECT ?,?,?,?,?,coalesce(max(position),0)+1,?,? FROM agent_tasks
           WHERE project_id=? AND session_id IS ?""",
        (task_id, pid, sid, request_id, snapshot["prompt"], tid, tid, pid, sid),
    )
    db.execute("INSERT INTO agent_task_turns VALUES(?,?)", (tid, task_id))
    return task_id


def is_task_turn(db: sqlite3.Connection, tid: str) -> bool:
    return (
        db.execute("SELECT 1 FROM agent_task_turns WHERE turn_id=?", (tid,)).fetchone() is not None
    )


def snapshot(db: sqlite3.Connection, pid: str, task_id: str) -> dict:
    row = db.execute(
        "SELECT * FROM agent_tasks WHERE project_id=? AND id=?", (pid, task_id)
    ).fetchone()
    if not row:
        raise KeyError("找不到本项目的任务")
    return dict(row)


def revise(db: sqlite3.Connection, task_id: str, expected_revision: int, goal: dict) -> int:
    """Declare against a user revision. Only TaskCommand.amend may replace it."""
    task = db.execute(
        """SELECT goal,t.goal_revision,items FROM agent_tasks t
           LEFT JOIN agent_obligations o ON o.task_id=t.id AND o.goal_revision=t.goal_revision
           WHERE t.id=? AND t.pending IS NULL AND t.pause_reason IS NULL""",
        (task_id,),
    ).fetchone()
    if not task or task["goal_revision"] != expected_revision:
        raise Conflict("用户目标已改变")
    items = goal.get("items")
    if (
        goal.keys() != {"items"}
        or not isinstance(items, list)
        or not 1 <= len(items) <= 24
        or any(
            not isinstance(i, dict)
            or i.keys() != {"quote", "kind", "check"}
            or not all(isinstance(v, str) and v.strip() for v in i.values())
            or i["quote"] not in task["goal"]
            for i in items
        )
        or len({i["quote"] for i in items}) != len(items)
        or not all(i in items for i in json.loads(task["items"] or "[]"))
    ):
        raise Conflict("请核对必要成果与用户原话")
    db.execute(
        """INSERT INTO agent_obligations VALUES(?,?,?)
           ON CONFLICT(task_id,goal_revision) DO UPDATE SET items=excluded.items""",
        (task_id, expected_revision, json.dumps(items, ensure_ascii=False)),
    )
    return expected_revision


def authorized_start(db, task, *, include_editions=False):
    """The receipt remains anchored on the first turn, authority may move forward."""
    row = db.execute(
        """SELECT turn_id FROM agent_task_segments WHERE task_id=? AND progress='unblocked'
           AND (receipt LIKE 'consent:%' OR (? AND receipt LIKE 'editions:%'))
           ORDER BY rowid DESC LIMIT 1""",
        (task["id"], include_editions),
    ).fetchone()
    return row[0] if row else task["scope_turn_id"]


def handoffs(db, task):
    """Local entry points belong to one parent revision, including across segments."""
    return {
        tool: json.loads(receipt)
        for tool, receipt in db.execute(
            """SELECT json_extract(c.checkpoint,'$.tool'),json_extract(c.checkpoint,'$.handoff')
               FROM runtime_calls c JOIN agent_task_turns t USING(turn_id)
               WHERE t.task_id=? AND c.step GLOB 'interaction.*' AND c.state='completed'
               AND json_extract(c.checkpoint,'$.goal_revision')=?
               AND t.rowid >= (SELECT rowid FROM agent_task_turns WHERE turn_id=?)
               AND json_extract(c.checkpoint,'$.handoff.state')='ready' ORDER BY c.rowid""",
            (task["id"], task["goal_revision"], authorized_start(db, task)),
        )
    }


def goal(db: sqlite3.Connection, tid: str) -> dict:
    """Private assessment input. The original is immutable, amendments are full replacements."""
    from . import effects

    row = db.execute(
        """SELECT a.id,a.scope_turn_id,t.prompt,a.goal,a.goal_revision,o.items FROM agent_tasks a
           JOIN runtime_turns t ON t.id=a.scope_turn_id
           LEFT JOIN agent_obligations o ON o.task_id=a.id AND o.goal_revision=a.goal_revision
           WHERE a.current_turn_id=?""",
        (tid,),
    ).fetchone()
    if not row:
        raise Conflict("任务已改变")
    required, results = effects.obligations(db, row["id"], row["goal_revision"], row["goal"])
    writes = effects.task_writes(db, row["id"])
    return dict(
        handoffs={tool: r["refs"] for tool, r in handoffs(db, row).items()},
        task_id=row["id"],
        original=row["prompt"],
        original_allowed=False,
        current=row["goal"],
        revision=row["goal_revision"],
        items=json.loads(row["items"] or "[]"),
        needs_input=bool(writes.pending),
        write_attempted=writes.attempted,
        required_effects=required,
        effects=results,
    )


def claimable(db: sqlite3.Connection, tid: str) -> bool:
    """A task keeps first refusal through waits and fenced worker handovers."""
    return (
        db.execute(
            """SELECT 1 FROM agent_tasks a JOIN runtime_turns t ON t.id=a.current_turn_id
           WHERE t.id=? AND t.phase IN ('queued','interrupted')
             AND a.pause_reason IS NULL AND a.pending IS NULL AND a.state IN ('queued','interrupted')
             AND (a.active=1 OR a.session_id IS NULL OR NOT EXISTS (
               SELECT 1 FROM agent_tasks b
               WHERE b.project_id=a.project_id AND b.session_id=a.session_id
               AND (b.active=1 OR (b.position<a.position AND b.pause_reason IS NULL
                                   AND b.state IN ('queued','interrupted')))))""",
            (tid,),
        ).fetchone()
        is not None
    )


def transition(db: sqlite3.Connection, row: sqlite3.Row) -> None:
    """A queued answer or a safe worker retry keeps its existing session slot."""
    db.execute(
        """UPDATE agent_tasks SET revision=revision+(state<>:phase), state=:phase,
              pending=CASE WHEN :phase='running' THEN pending END,
              generation=generation+(:phase='running'),
              active=CASE WHEN :phase IN ('running','waiting_input','reconciliation_required') THEN 1
                        WHEN :phase IN ('queued','interrupted') THEN active ELSE 0 END,
              pause_reason=CASE WHEN :phase NOT IN ('completed','canceled','failed')
                                THEN pause_reason END
           WHERE current_turn_id=:id""",
        {"phase": row["phase"], "id": row["id"]},
    )


def instance_valid(db: sqlite3.Connection, instance: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM agent_instances WHERE id=? AND lease_until>?", (instance, time.time())
        ).fetchone()
        is not None
    )


def renew(db: sqlite3.Connection, instance: str, *, stopping: bool = False) -> list[sqlite3.Row]:
    """Inspect the old cohort before joining it. Only dispatchers hold these leases."""
    now = time.time()
    db.execute("DELETE FROM agent_instances WHERE lease_until<=?", (now,))
    if stopping:
        db.execute("DELETE FROM agent_instances WHERE id=?", (instance,))
    for key, pid, identity in db.execute("SELECT id,pid,process FROM agent_instances").fetchall():
        if identity != _process_identity(pid):
            db.execute("DELETE FROM agent_instances WHERE id=?", (key,))
    live = db.execute("SELECT 1 FROM agent_instances LIMIT 1").fetchone()
    if not stopping:
        db.execute(
            "INSERT OR REPLACE INTO agent_instances VALUES(?,?,?,?)",
            (instance, now + INSTANCE_LEASE, os.getpid(), _process_identity(os.getpid())),
        )
    if live:
        return []
    db.execute("""UPDATE agent_tasks SET pause_reason='restart', active=0,
        preempted_by=NULL, revision=revision+1
        WHERE (pause_reason IS NULL OR pause_reason='preempted') AND state IN ('queued','running','interrupted','waiting_input')""")
    return db.execute("""SELECT t.* FROM agent_tasks a JOIN runtime_turns t ON t.id=a.current_turn_id
        WHERE (a.pause_reason='restart' OR t.phase='running') AND t.phase IN ('queued','running','interrupted')""").fetchall()
