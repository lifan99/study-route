"""Paths group stable objectives. Only settled, explicitly linked attempts supply learning evidence."""

import json
import sqlite3
from collections.abc import Iterator
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field

from study_route.turns import questions

Id = Annotated[str, Field(min_length=1, max_length=128)]
Kind = Literal["memory", "concept", "procedure", "design"]


class PathInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PathGoal(PathInput):
    objective_id: Id
    kind: Kind
    prerequisites: list[Id] = Field(default_factory=list, max_length=64)
    required_visual_tasks: list[Id] = Field(default_factory=list, max_length=8)


class Module(PathInput):
    name: Id
    objectives: list[PathGoal] = Field(min_length=1, max_length=64)


class PathSpec(PathInput):
    name: Id
    strategy: Literal["teach_first", "probe_first"]
    timezone: Id = "Asia/Shanghai"
    desired_retention: float = Field(default=0.9, ge=0.7, le=0.99)
    modules: list[Module] = Field(min_length=1, max_length=32)


def init_db(conn: sqlite3.Connection) -> None:
    from . import previews

    previews.init_db(conn)
    statements = [
        """CREATE TABLE IF NOT EXISTS learning_paths(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),spec TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS active_paths(project_id TEXT PRIMARY KEY REFERENCES projects(id),path_id TEXT NOT NULL REFERENCES learning_paths(id))""",
        """CREATE TABLE IF NOT EXISTS objective_preferences(path_id TEXT NOT NULL REFERENCES learning_paths(id),objective_id TEXT NOT NULL REFERENCES study_objectives(id), state TEXT NOT NULL,PRIMARY KEY(path_id,objective_id))""",
        """CREATE TABLE IF NOT EXISTS attempt_paths(turn_id TEXT PRIMARY KEY REFERENCES study_turns(id),path_id TEXT NOT NULL REFERENCES learning_paths(id))""",
        """CREATE TABLE IF NOT EXISTS learning_lessons(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),objective_id TEXT NOT NULL REFERENCES study_objectives(id),
        session_id TEXT NOT NULL,question_id TEXT REFERENCES study_questions(id),body TEXT NOT NULL,opened_at REAL,delivered_at REAL)""",
        """CREATE TABLE IF NOT EXISTS lesson_paths(lesson_id TEXT PRIMARY KEY REFERENCES learning_lessons(id),path_id TEXT NOT NULL REFERENCES learning_paths(id))""",
        """CREATE INDEX IF NOT EXISTS lesson_exposures ON learning_lessons(project_id,objective_id,session_id,question_id)""",
        """CREATE TABLE IF NOT EXISTS unlinked_paths(turn_id TEXT PRIMARY KEY REFERENCES study_turns(id),requested_path_id TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS turn_sessions(turn_id TEXT PRIMARY KEY REFERENCES study_turns(id),session_id TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS issue_context(project_id TEXT NOT NULL,request_id TEXT NOT NULL,session_id TEXT,path_id TEXT REFERENCES learning_paths(id),issued_at REAL NOT NULL,after_seq INTEGER NOT NULL,
        PRIMARY KEY(project_id,request_id),FOREIGN KEY(project_id,request_id) REFERENCES study_issue_requests(project_id,request_id))""",
    ]
    statements.extend(
        [
            "CREATE TABLE IF NOT EXISTS path_versions(path_id TEXT PRIMARY KEY REFERENCES learning_paths(id),revision INTEGER NOT NULL)",
            "CREATE TRIGGER IF NOT EXISTS path_edited AFTER UPDATE OF spec ON learning_paths BEGIN INSERT INTO path_versions VALUES(new.id,2) ON CONFLICT(path_id) DO UPDATE SET revision=revision+1; END",
            "CREATE TABLE IF NOT EXISTS course_basis(path_id TEXT PRIMARY KEY REFERENCES learning_paths(id),refs TEXT NOT NULL)",
        ]
    )
    for statement in statements:
        conn.execute(statement)


def read_spec(conn: sqlite3.Connection, project_id: str, path_id: str) -> dict:
    row = conn.execute(
        "SELECT spec FROM learning_paths WHERE id=? AND project_id=?", (path_id, project_id)
    ).fetchone()
    if row is None:
        raise KeyError("找不到当前项目的路径")
    return json.loads(row["spec"])


def goals(spec: dict) -> list[dict]:
    return [g for m in spec["modules"] for g in m["objectives"]]


def course_reference(passage: dict) -> dict:
    """The persisted locator for a course objective, including its original excerpt."""
    return {
        "material_id": passage["material_id"],
        "version": passage["version"],
        "unit": passage["page"],
        "passage_id": passage["id"],
        "parser": passage["parser_version"],
        "quote": passage["text"][:320],
    }


def attempt_reference(conn: sqlite3.Connection, turn: sqlite3.Row) -> dict | None:
    """An objective may occur on several paths. Only its linked course can supply a reference."""
    oid = turn["objective_id"]
    row = conn.execute(
        """SELECT p.spec, r.value AS ref FROM attempt_paths a
           JOIN learning_paths p ON p.id=a.path_id
           JOIN course_basis b ON b.path_id=p.id
           JOIN json_each(b.refs) r ON r.key=?
           WHERE a.turn_id=? AND p.project_id=?
             AND CASE r.type WHEN 'object' THEN json_extract(r.value,'$.material_id') END
                 IN (SELECT value FROM json_each(?))""",
        (oid, turn["id"], turn["project_id"], turn["material_ids"]),
    ).fetchone()
    if row and any(g["objective_id"] == oid for g in goals(json.loads(row["spec"]))):
        return json.loads(row["ref"])
    return None


def save_path(
    conn: sqlite3.Connection, project_id: str, spec: PathSpec, path_id: str | None = None
) -> str:
    validate_spec(conn, project_id, spec)
    return write_path(conn, project_id, spec, path_id)


def validate_spec(conn, project_id, spec):
    data = spec.model_dump()
    entries = goals(data)
    known = {
        r[0]
        for r in conn.execute("SELECT id FROM study_objectives WHERE project_id=?", (project_id,))
    }
    graph = {g["objective_id"]: g["prerequisites"] for g in entries}
    if (
        len(graph) != len(entries)
        or not set(graph) <= known
        or any(set(deps) - graph.keys() for deps in graph.values())
    ):
        raise ValueError("路径中有重复或未知知识点或先修关系")
    try:
        tuple(TopologicalSorter(graph).static_order())
        ZoneInfo(spec.timezone)
    except (CycleError, ZoneInfoNotFoundError) as exc:
        raise ValueError("路径的先修关系成环或时区无效") from exc


def pending_questions(conn: sqlite3.Connection, project_id: str, path_id: str) -> Iterator[dict]:
    for row in pending_issues(conn, project_id, path_id):
        yield {
            "issue_id": row["request_id"],
            **{key: row[key] for key in ("question_id", "objective_id", "session_id")},
        }


def pending_issues(
    conn: sqlite3.Connection, project_id: str, path_id: str
) -> Iterator[sqlite3.Row]:
    rows = conn.execute(
        """SELECT r.request_id,r.in_reply_to,r.question_id,r.objective_id,c.session_id,q.purpose FROM study_issue_requests r
        JOIN study_questions q ON q.id=r.question_id JOIN issue_context c
        ON c.project_id=r.project_id AND c.request_id=r.request_id WHERE r.project_id=? AND c.path_id=?
        AND NOT EXISTS (SELECT 1 FROM study_turns t JOIN attempt_paths a ON a.turn_id=t.id WHERE t.question_id=r.question_id
        AND a.path_id=c.path_id AND t.seq>c.after_seq
        AND (SELECT session_id FROM turn_sessions WHERE turn_id=t.id) IS c.session_id
        AND t.state='completed') ORDER BY c.issued_at,c.rowid""",
        (project_id, path_id),
    )

    project = dict(
        conn.execute("SELECT id,goal FROM projects WHERE id=?", (project_id,)).fetchone()
    )
    for row in rows:
        if row["purpose"] == "study":
            # Another entry can advance this objective while its old issuance stays in the path history.
            current = questions.active_study_card(conn, project, row["objective_id"])
            if not current or current["question_id"] != row["question_id"]:
                continue
        yield row


def write_path(conn, project_id, spec, path_id):
    if path_id:
        previous = read_spec(conn, project_id, path_id)
        removed = {goal["objective_id"] for goal in goals(previous)} - {
            goal.objective_id for module in spec.modules for goal in module.objectives
        }
        if removed and any(
            card["objective_id"] in removed for card in pending_questions(conn, project_id, path_id)
        ):
            raise questions.SubmissionConflict("仍有待答题目，请先作答或保留对应知识点")
        conn.execute(
            "UPDATE learning_paths SET spec=? WHERE id=?", (spec.model_dump_json(), path_id)
        )
    else:
        path_id = uuid4().hex
        conn.execute(
            "INSERT INTO learning_paths VALUES(?,?,?)",
            (path_id, project_id, spec.model_dump_json()),
        )
        conn.execute(
            "INSERT INTO active_paths VALUES(?,?) ON CONFLICT(project_id) DO NOTHING",
            (project_id, path_id),
        )
    return path_id


def require_goal(
    conn: sqlite3.Connection, project_id: str, path_id: str, objective_id: str
) -> None:
    if not any(
        g["objective_id"] == objective_id for g in goals(read_spec(conn, project_id, path_id))
    ):
        raise ValueError("知识点不在这条路径中")


def path_view(conn: sqlite3.Connection, project_id: str, path_id: str) -> dict:
    spec = read_spec(conn, project_id, path_id)
    preferences = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT objective_id,state FROM objective_preferences WHERE path_id=?", (path_id,)
        )
    }
    last_lessons = {
        row["objective_id"]: row
        for row in conn.execute(
            """SELECT objective_id,id,body FROM (
                SELECT l.objective_id,l.id,l.body,row_number() OVER (
                    PARTITION BY l.objective_id ORDER BY l.opened_at DESC,l.rowid DESC
                ) AS position FROM learning_lessons l JOIN lesson_paths p ON p.lesson_id=l.id
                WHERE l.project_id=? AND p.path_id=? AND l.opened_at IS NOT NULL
            ) WHERE position=1""",
            (project_id, path_id),
        )
    }
    progress = {}
    for goal in goals(spec):
        oid = goal["objective_id"]
        rows = conn.execute(
            """SELECT t.id,t.question_id,t.result,t.stage,t.submitted_at,q.prompt,q.question_type,
                    q.public_fields,q.grading,q.origin_turn_id FROM study_turns t
             JOIN attempt_paths a ON a.turn_id=t.id JOIN study_questions q ON q.id=t.question_id
             WHERE t.project_id=? AND a.path_id=? AND t.objective_id=? AND t.question_id IS NOT NULL
             AND t.state='completed' ORDER BY t.submitted_at DESC,t.seq DESC""",
            (project_id, path_id, oid),
        )
        scores_by_question = {}
        qualitative = False
        evidence_ids = []
        visuals = set()
        for row in rows:
            result = json.loads(row["result"])
            independent = result.get("status") == "independent"
            # Retakes stay in history. Only the latest scored attempt on each distinct
            # card contributes to the five-card quantitative window.
            if result.get("score") in ("correct", "incorrect") and len(scores_by_question) < 5:
                grading = json.loads(row["grading"])
                source = {
                    "references": sorted(
                        {
                            (
                                ref.get("material_id", ""),
                                ref.get("version", ""),
                                ref.get("parser_version") or "",
                                ref.get("passage_id", ""),
                            )
                            for ref in grading.get("sources", [])
                        }
                    ),
                    "origin": grading.get("origin"),
                    "origin_turn": row["origin_turn_id"],
                }
                identity = (
                    row["question_type"],
                    row["prompt"],
                    json.dumps(json.loads(row["public_fields"]).get("options"), sort_keys=True),
                    json.dumps(source, sort_keys=True),
                )
                if identity not in scores_by_question:
                    scores_by_question[identity] = int(independent and result["score"] == "correct")
                    evidence_ids.append(row["id"])
            if (
                independent
                and row["stage"] == "transfer"
                and result.get("next_action") == "complete_goal"
            ):
                qualitative = True
                evidence_ids.append(row["id"])
            if independent and result.get("cell_check", {}).get("outcome") == "verified":
                visuals.add("read_cell")
        recent = list(reversed(scores_by_question.values()))
        evidence_ids.reverse()
        weights = (0.5, 0.7, 0.85, 0.95, 1.0)[-len(recent) :] if recent else ()
        score = (
            sum(s * w for s, w in zip(recent, weights, strict=True)) / sum(weights)
            if recent
            else 0.0
        )
        score = min(score, {1: 0.5, 2: 0.8}.get(len(recent), 1))
        passed = score >= 0.9 if goal["kind"] in ("memory", "procedure") else qualitative
        lesson = last_lessons.get(oid)
        progress[oid] = {
            "assessed_mastered": passed and set(goal["required_visual_tasks"]) <= visuals,
            "score": score,
            "last_lesson_id": lesson["id"] if lesson else None,
            "last_lesson_sources": json.loads(lesson["body"]).get("sources", []) if lesson else [],
            "qualitative_pass": qualitative,
            "visual_achievements": sorted(visuals),
            "evidence_ids": evidence_ids,
            "self_reported": preferences.get(oid) == "self_reported",
            "deferred": preferences.get(oid) == "deferred",
        }
    version = conn.execute(
        "SELECT revision FROM path_versions WHERE path_id=?", (path_id,)
    ).fetchone()
    basis = conn.execute("SELECT refs FROM course_basis WHERE path_id=?", (path_id,)).fetchone()
    return {
        "id": path_id,
        **spec,
        "progress": progress,
        "revision": version[0] if version else 1,
        "basis": json.loads(basis[0]) if basis else {},
    }
