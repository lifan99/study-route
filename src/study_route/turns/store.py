"""Durable records for submissions, their evidence, and acknowledgement of displayed help."""

import json
import sqlite3
import time
from uuid import uuid4

from study_route.activities import paths

from . import questions

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    goal TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS study_turns (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL REFERENCES projects(id),
    submission_id TEXT NOT NULL,
    answer TEXT NOT NULL,
    material_ids TEXT NOT NULL,
    stage TEXT NOT NULL,
    prompt TEXT NOT NULL,
    situation_id TEXT NOT NULL,
    prior_help TEXT NOT NULL,
    in_reply_to TEXT,
    situation_delivered INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK (state IN ('running', 'failed', 'completed')),
    delivered INTEGER NOT NULL DEFAULT 0,
    owner TEXT,
    lease_until REAL NOT NULL DEFAULT 0,
    result TEXT NOT NULL DEFAULT '{}',
    run_editions TEXT,
    UNIQUE(project_id, submission_id)
);
CREATE TABLE IF NOT EXISTS study_run_events (
    turn_id TEXT NOT NULL REFERENCES study_turns(id),
    seq INTEGER NOT NULL,
    state TEXT NOT NULL,
    attempt INTEGER,
    PRIMARY KEY(turn_id, seq)
);
CREATE TABLE IF NOT EXISTS study_run_usage (
    turn_id TEXT NOT NULL REFERENCES study_turns(id),
    owner TEXT NOT NULL,
    call INTEGER NOT NULL,
    counts TEXT NOT NULL,
    PRIMARY KEY(turn_id, owner, call)
);
CREATE INDEX IF NOT EXISTS study_project_seq ON study_turns(project_id, seq);
CREATE TABLE IF NOT EXISTS hint_reviews (
    project_id TEXT NOT NULL REFERENCES projects(id),
    situation_id TEXT NOT NULL,
    prompt_turn_id TEXT NOT NULL REFERENCES study_turns(id),
    source_turn_id TEXT NOT NULL REFERENCES study_turns(id),
    delivered INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(prompt_turn_id, source_turn_id)
);
CREATE INDEX IF NOT EXISTS review_situation ON hint_reviews(project_id,situation_id);
"""

EMPTY_RESULT = {
    "text": "",
    "citations": [],
    "retrieved": [],
    "support": [],
    "sufficiency": None,
    "coverage": None,
    "usage": {},
    "help_kind": None,
    "status": None,
    "reason": None,
    "evidence_quote": "",
    "key_hint_ids": [],
    "next_action": None,
    "transfer_prompt": None,
    "error": None,
    "error_code": None,
}


def init_db(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    # executescript implicitly commits; the old schema and its upgrade must roll back together.
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)
    if "run_editions" not in {row[1] for row in conn.execute("PRAGMA table_info(study_turns)")}:
        conn.execute("ALTER TABLE study_turns ADD COLUMN run_editions TEXT")
    questions.migrate(conn)
    paths.init_db(conn)
    if "engine_version" not in {r[1] for r in conn.execute("PRAGMA table_info(study_turns)")}:
        conn.execute("ALTER TABLE study_turns ADD COLUMN engine_version INTEGER NOT NULL DEFAULT 1")
    conn.execute("""CREATE TABLE IF NOT EXISTS study_execution(
        turn_id TEXT PRIMARY KEY REFERENCES study_turns(id), identity TEXT NOT NULL,
        frozen TEXT NOT NULL, route_id TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS study_stage_receipts(
        turn_id TEXT NOT NULL REFERENCES study_execution(turn_id), step TEXT NOT NULL,
        input_digest TEXT NOT NULL, content TEXT, PRIMARY KEY(turn_id,step))""")


def get_project(conn: sqlite3.Connection, project_id: str) -> dict:
    row = conn.execute("SELECT id,title,goal FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise KeyError("找不到这个学习项目")
    return dict(row)


def create_project(conn: sqlite3.Connection, title: str, goal: str) -> dict:
    if not title.strip() or not goal.strip():
        raise ValueError("请填写项目名称和学习目标")
    project = {"id": uuid4().hex, "title": title.strip(), "goal": goal.strip()}
    conn.execute("INSERT INTO projects(id,title,goal) VALUES(:id,:title,:goal)", project)
    questions.initialize_project(conn, project)
    return project


def list_projects(conn: sqlite3.Connection) -> list[dict]:
    return [
        dict(row) for row in conn.execute("SELECT id,title,goal FROM projects ORDER BY rowid DESC")
    ]


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


_TURN_WITH_CARD = (
    "SELECT t.*, s.session_id,a.path_id AS learning_path_id,q.id AS next_question_id, coalesce(answered.purpose,'study') AS purpose FROM study_turns t "
    "LEFT JOIN turn_sessions s ON s.turn_id=t.id LEFT JOIN attempt_paths a ON a.turn_id=t.id "
    "LEFT JOIN study_questions answered ON answered.id=t.question_id "
    "LEFT JOIN study_questions q ON q.origin_turn_id=t.id AND q.purpose='study' "
)


def saved_turn(conn: sqlite3.Connection, turn_id: str) -> dict:
    row = conn.execute(_TURN_WITH_CARD + "WHERE t.id=?", (turn_id,)).fetchone()
    return turn_view(row)


def turn_view(row: sqlite3.Row) -> dict:
    result = EMPTY_RESULT | json.loads(row["result"])
    result.pop("model_context", None)  # Internal provenance for future model requests.
    result.pop("cell_check", None)  # Private measurement and target address.
    result.pop("issued_question", None)  # Private support may contain the answer.
    state = row["state"]
    if state == "running" and row["engine_version"] == 1 and row["lease_until"] <= time.time():
        state = "failed"
        result.update(error_code="interrupted", error="上次执行已中断，可重试这份原话。")
    return {
        "purpose": row["purpose"],
        "learning_path_id": row["learning_path_id"],
        "session_id": row["session_id"],
        "id": row["id"],
        "submission_id": row["submission_id"],
        "question_id": row["question_id"],
        "attempt_id": row["id"],
        "submitted_at": row["submitted_at"],
        "next_question_id": row["next_question_id"],
        "in_reply_to": row["in_reply_to"],
        "state": state,
        "answer": row["answer"],
        "material_ids": json.loads(row["material_ids"]),
        "stage": row["stage"],
        "prompt": row["prompt"],
        "delivery": "delivered" if row["delivered"] else "uncertain",
        **result,
    }


def current_question(project: dict, previous: sqlite3.Row | None) -> tuple[str, str, str]:
    if previous is None:
        return (
            "initial",
            questions.initial_prompt(project["goal"]),
            project["id"],
        )
    result = json.loads(previous["result"])
    if result["next_action"] == "verify_in_new_situation":
        return "transfer", result["transfer_prompt"], previous["id"]
    return previous["stage"], previous["prompt"], previous["situation_id"]


def snapshot(conn: sqlite3.Connection, project_id: str, objective_id: str | None = None) -> dict:
    project = get_project(conn, project_id)
    objective = questions.objective_for(conn, project, objective_id)
    rows = conn.execute(
        _TURN_WITH_CARD
        + "WHERE t.project_id=? AND (t.objective_id=? OR (t.objective_id IS NULL AND ?)) ORDER BY t.seq",
        (project_id, objective["id"], objective["is_default"]),
    ).fetchall()
    previous = next(
        (
            row
            for row in reversed(rows)
            if row["state"] == "completed" and row["purpose"] == "study"
        ),
        None,
    )
    stage, prompt, _ = current_question(dict(project, goal=objective["goal"]), previous)
    card = questions.current_card(conn, objective["id"], previous)
    return {
        "project": project,
        "question": card,
        "objective": {"id": objective["id"], "goal": objective["goal"]},
        "study_state": "completed"
        if previous and json.loads(previous["result"]).get("next_action") == "complete_goal"
        else ("awaiting_answer" if card else "recovery"),
        "in_reply_to": previous["id"] if previous is not None else None,
        "turns": [turn_view(row) for row in rows],
        "stage": stage,
        "prompt": card["prompt"] if card else prompt,
    }


def acknowledge(conn: sqlite3.Connection, project_id: str, turn_id: str) -> None:
    updated = conn.execute(
        "UPDATE study_turns SET delivered=1 WHERE id=? AND project_id=? AND state='completed'",
        (turn_id, project_id),
    )
    if not updated.rowcount:
        raise KeyError("找不到可确认展示的辅导回复")
