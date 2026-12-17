"""Objective-scoped question cards and separate issuance receipts."""

import json
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from study_route.legacy_names import ID_NAMESPACE
from study_route.materials import formats, library

from .basis import issued_passages
from .question_schema import upgrade_v1


class SubmissionConflict(ValueError):
    """A request key, objective or question no longer matches what was shown."""


def initial_prompt(goal: str) -> str:
    return f"围绕「{goal}」，先用自己的话说说你目前的理解。"


def _id(parent_id: str, kind: str, origin: str | None = None) -> str:
    return uuid5(NAMESPACE_URL, json.dumps([ID_NAMESPACE, parent_id, kind, origin])).hex


def initialize_project(conn: sqlite3.Connection, project: dict) -> None:
    objective = _id(project["id"], "objective", project["goal"])
    conn.execute(
        "INSERT INTO study_objectives(id,project_id,goal) VALUES(?,?,?)",
        (objective, project["id"], project["goal"]),
    )
    publish(conn, objective, None, initial_prompt(project["goal"]))


def publish(conn: sqlite3.Connection, objective_id: str, origin: str | None, prompt: str) -> str:
    question_id = _id(objective_id, "question", origin)
    conn.execute(
        "INSERT INTO study_questions(id,objective_id,origin_turn_id,prompt) VALUES(?,?,?,?)",
        (question_id, objective_id, origin, prompt),
    )
    return question_id


def add_objective(conn: sqlite3.Connection, project: dict, goal: str) -> dict:
    goal = goal.strip()
    if not goal:
        raise ValueError("请填写学习目标")
    objective_id = _id(project["id"], "objective", goal)
    existing = conn.execute(
        "SELECT id FROM study_objectives WHERE id=?", (objective_id,)
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO study_objectives(id,project_id,goal) VALUES(?,?,?)",
            (objective_id, project["id"], goal),
        )
        publish(conn, objective_id, None, initial_prompt(goal))
    return {"id": objective_id, "goal": goal}


def list_objectives(conn: sqlite3.Connection, project_id: str) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT id,goal FROM study_objectives WHERE project_id=? ORDER BY rowid", (project_id,)
        )
    ]


def objective_for(
    conn: sqlite3.Connection, project: dict, objective_id: str | None = None
) -> sqlite3.Row:
    default_id = _id(project["id"], "objective", project["goal"])
    row = conn.execute(
        "SELECT id,goal,id=? AS is_default FROM study_objectives WHERE project_id=? AND id=?",
        (default_id, project["id"], objective_id or default_id),
    ).fetchone()
    if row is None or row["id"] != _id(project["id"], "objective", row["goal"]):
        raise SubmissionConflict("目标与当前项目或已发题卡不一致")
    return row


def public_card(conn: sqlite3.Connection, objective_id: str, question_id: str) -> dict | None:
    row = conn.execute(
        "SELECT id AS question_id,objective_id,question_type,prompt,public_fields "
        "FROM study_questions WHERE objective_id=? AND id=?",
        (objective_id, question_id),
    ).fetchone()
    if row is None:
        return None
    card = dict(row)
    fields = json.loads(card.pop("public_fields"))
    if card["question_type"] == "choice":
        card["options"] = fields["options"]
    return card


def practice_card(
    conn: sqlite3.Connection, objective_id: str, question_id: str | None
) -> sqlite3.Row | None:
    if not question_id:
        return None
    return conn.execute(
        "SELECT * FROM study_questions WHERE id=? AND objective_id=? AND purpose='practice'",
        (question_id, objective_id),
    ).fetchone()


def current_card(
    conn: sqlite3.Connection, objective_id: str, previous: sqlite3.Row | None
) -> dict | None:
    origin = None
    if previous is not None:
        result = json.loads(previous["result"])
        if result["next_action"] == "complete_goal":
            return None
        if result["next_action"] == "verify_in_new_situation":
            origin = previous["id"]
        elif previous["question_id"]:
            return public_card(conn, objective_id, previous["question_id"])
        else:
            return None  # An old, unbound question can only resume through the recovery path.
    return public_card(conn, objective_id, _id(objective_id, "question", origin))


def active_study_card(conn: sqlite3.Connection, project: dict, objective_id: str) -> dict | None:
    objective = objective_for(conn, project, objective_id)
    previous = latest_completed(conn, project["id"], objective)
    return current_card(conn, objective_id, previous)


def issue(
    conn: sqlite3.Connection,
    project: dict,
    request_id: str,
    objective_id: str,
    in_reply_to: str | None,
    question_id: str | None = None,
) -> dict:
    """Replay the same public card after a lost response, even after the workbench advances."""
    objective = objective_for(conn, project, objective_id)
    objective_for(conn, project)  # Detect an out-of-band change to the original project goal.
    receipt = conn.execute(
        "SELECT objective_id,in_reply_to,question_id,requested_question_id FROM study_issue_requests WHERE project_id=? AND request_id=?",
        (project["id"], request_id),
    ).fetchone()
    if receipt is not None:
        if (receipt["objective_id"], receipt["in_reply_to"], receipt["requested_question_id"]) != (
            objective_id,
            in_reply_to,
            question_id,
        ):
            raise SubmissionConflict("同一发题编号所对应的问题已改变")
        return public_card(conn, objective_id, receipt["question_id"])
    practice = practice_card(conn, objective_id, question_id)
    if practice is not None:
        if in_reply_to is not None:
            raise SubmissionConflict("练习题请按题号签领")
        card = public_card(conn, objective_id, question_id)
    else:
        previous = latest_completed(conn, project["id"], objective)
        if (previous["id"] if previous else None) != in_reply_to:
            raise SubmissionConflict("目标中已有新的问题，请刷新记录")
        card = current_card(conn, objective_id, previous)
        if question_id and (not card or question_id != card["question_id"]):
            raise SubmissionConflict("签领的题卡与目标不符")
    if card is None:
        raise SubmissionConflict("当前没有可签领的题卡")
    conn.execute(
        "INSERT INTO study_issue_requests(project_id,objective_id,request_id,in_reply_to,question_id,requested_question_id) VALUES(?,?,?,?,?,?)",
        (project["id"], objective_id, request_id, in_reply_to, card["question_id"], question_id),
    )
    return card


def latest_completed(
    conn: sqlite3.Connection, project_id: str, objective: sqlite3.Row
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM study_turns WHERE project_id=? AND (objective_id=? OR (objective_id IS NULL AND ?)) "
        "AND NOT EXISTS (SELECT 1 FROM study_questions q WHERE q.id=study_turns.question_id AND q.purpose='practice') "
        "AND state='completed' ORDER BY seq DESC LIMIT 1",
        (project_id, objective["id"], objective["is_default"]),
    ).fetchone()


def migrate(conn: sqlite3.Connection) -> None:
    """All DDL and backfills participate in the caller's transaction."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 2:
        return
    if version == 1:
        upgrade_v1(conn)
        return
    if version != 0:
        raise ValueError("学习库版本无法识别")
    conn.execute("""CREATE TABLE study_objectives (
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL UNIQUE REFERENCES projects(id), goal TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE study_questions (
        id TEXT PRIMARY KEY, objective_id TEXT NOT NULL REFERENCES study_objectives(id),
        origin_turn_id TEXT UNIQUE REFERENCES study_turns(id), prompt TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE study_issue_requests (
        objective_id TEXT NOT NULL REFERENCES study_objectives(id), request_id TEXT NOT NULL,
        in_reply_to TEXT REFERENCES study_turns(id), question_id TEXT NOT NULL REFERENCES study_questions(id),
        PRIMARY KEY(objective_id,request_id)
    )""")
    conn.execute(
        "ALTER TABLE study_turns ADD COLUMN question_id TEXT REFERENCES study_questions(id)"
    )
    conn.execute("ALTER TABLE study_turns ADD COLUMN submitted_at REAL")

    for project in conn.execute("SELECT * FROM projects"):
        initialize_project(conn, dict(project))
        _bind_legacy_questions(conn, project)
    conn.execute("PRAGMA user_version=1")
    upgrade_v1(conn)


def _bind_legacy_questions(conn: sqlite3.Connection, project: sqlite3.Row) -> None:
    pid, goal = project["id"], project["goal"]
    objective = _id(pid, "objective", goal)
    conn.execute(
        "UPDATE study_turns SET question_id=? WHERE project_id=? AND stage='initial' "
        "AND situation_id=? AND prompt=?",
        (_id(objective, "question"), pid, pid, initial_prompt(goal)),
    )
    for origin in conn.execute(
        "SELECT * FROM study_turns WHERE project_id=? AND state='completed' ORDER BY seq", (pid,)
    ):
        result = json.loads(origin["result"])
        prompt = result.get("transfer_prompt")
        if (
            result.get("next_action") != "verify_in_new_situation"
            or not isinstance(prompt, str)
            or not prompt.strip()
        ):
            continue
        turn = {"situation_id": origin["id"], "project_id": pid, "prompt": prompt}
        scope = result.get("model_context")
        if (
            not isinstance(scope, dict)
            or type(scope.get("first_seq")) is not int
            or not 1 <= scope["first_seq"] <= origin["seq"]
        ):
            continue
        selected = json.loads(origin["material_ids"])
        materials = [m for m in library.list_materials(conn, pid) if m["id"] in selected]
        editions = {m["id"]: m["version"] for m in materials}
        if (
            set(selected) != editions.keys()
            or scope.get("editions") != editions
            or scope.get("reader") != formats.reader_scope(materials)
        ):
            continue
        if not issued_passages(conn, turn, goal, selected):
            continue
        question_id = publish(conn, objective, origin["id"], prompt)
        conn.execute(
            "UPDATE study_turns SET question_id=? WHERE project_id=? AND stage='transfer' "
            "AND situation_id=? AND prompt=? AND seq>?",
            (question_id, pid, origin["id"], prompt, origin["seq"]),
        )
