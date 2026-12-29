"""Prepare the history and material evidence for a reserved turn in one read snapshot."""

import hashlib
import json
import sqlite3
from dataclasses import dataclass

from study_route.activities import paths
from study_route.materials import formats, library
from study_route.materials.quotes import source_reference

from .basis import issued_passages
from .readability import reading_limits


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def input_digest(db, turn):
    """Verify the stored business answer and its slot without copying the answer into runtime."""
    fields = {
        k: turn[k]
        for k in (
            "id",
            "project_id",
            "submission_id",
            "objective_id",
            "question_id",
            "in_reply_to",
            "answer",
            "stage",
            "prompt",
            "situation_id",
            "situation_delivered",
            "prior_help",
            "material_ids",
            "run_editions",
        )
    }
    association = db.execute(
        """SELECT s.session_id,a.path_id,u.requested_path_id
        FROM study_turns t LEFT JOIN turn_sessions s ON s.turn_id=t.id
        LEFT JOIN attempt_paths a ON a.turn_id=t.id LEFT JOIN unlinked_paths u ON u.turn_id=t.id
        WHERE t.id=?""",
        (turn["id"],),
    ).fetchone()
    return digest([fields, tuple(association)])


@dataclass(frozen=True)
class TurnContext:
    history: list[dict]
    passages: list[dict]
    question_in_scope: bool
    reading_issues: list[dict]
    course_path_id: str | None = None  # Older queued runs have no preferred source.

    def course_matches(self, conn: sqlite3.Connection, turn: sqlite3.Row) -> bool:
        if self.course_path_id is None:
            return True
        current = _course_passage(conn, turn, json.loads(turn["material_ids"]))
        return bool(self.passages) and current == (self.course_path_id, self.passages[0])


def _course_passage(
    conn: sqlite3.Connection, turn: sqlite3.Row, selected: list[str]
) -> tuple[str, dict] | None:
    """Resolve only the course linked to this attempt. An objective can occur on many paths."""
    if not selected:
        return None
    oid = turn["objective_id"]
    course = conn.execute(
        """SELECT a.path_id, p.spec, r.value AS ref FROM attempt_paths a
           JOIN study_turns t ON t.id=a.turn_id
           JOIN learning_paths p ON p.id=a.path_id AND p.project_id=t.project_id
           JOIN course_basis b ON b.path_id=p.id
           JOIN json_each(b.refs) r ON r.key=t.objective_id AND r.type='object'
           WHERE t.id=? AND t.project_id=? AND t.objective_id=? AND t.material_ids=?
             AND json_extract(r.value,'$.material_id') IN (SELECT value FROM json_each(t.material_ids))""",
        (turn["id"], turn["project_id"], oid, turn["material_ids"]),
    ).fetchone()
    if not course or not any(
        g["objective_id"] == oid for g in paths.goals(json.loads(course["spec"]))
    ):
        return None
    ref = json.loads(course["ref"])
    if not all(isinstance(ref.get(k), str) for k in ("material_id", "passage_id", "version")):
        return None
    # Unlike reopening a historical lesson, answering requires the active parser and edition.
    hit = {"id": ref["passage_id"], "version": ref["version"], "material_id": ref["material_id"]}
    passages = library.read_passages(conn, turn["project_id"], selected, [hit])
    if not passages:
        return None
    passage = passages[0]
    if (
        type(ref.get("unit")) is not int
        or ref["unit"] != passage["page"]
        or ref.get("parser") != passage["parser_version"]
        or ref.get("quote") != passage["text"][:320]
    ):
        return None
    return course["path_id"], passage


def _model_context(conn, turn, editions, reader):
    """Resume only the immediately preceding scope. Unmarked pre-upgrade turns stay local."""
    provenance = json.loads(turn["result"])
    if "model_context" not in provenance:  # Fresh submission; retries carry their own provenance.
        previous = conn.execute(
            "SELECT result FROM study_turns t WHERE project_id=? AND objective_id IS ? AND seq<? "
            "AND NOT EXISTS (SELECT 1 FROM study_questions q WHERE q.id=t.question_id AND q.purpose='practice') "
            "ORDER BY seq DESC LIMIT 1",
            (turn["project_id"], turn["objective_id"], turn["seq"]),
        ).fetchone()
        provenance = json.loads(previous["result"]) if previous else {}
    context = provenance.get("model_context")
    if (
        turn["question_id"]
        and isinstance(context, dict)
        and context.get("reader") == reader
        and context.get("editions") == editions
        and type(context.get("first_seq")) is int
        and 1 <= context["first_seq"] <= turn["seq"]
    ):
        return context
    return {"editions": editions, "first_seq": turn["seq"], "reader": reader}


def _history(conn, turn, first_seq):
    rows = conn.execute(
        """SELECT t.*, origin.seq AS prompt_origin
           FROM study_turns AS t LEFT JOIN study_turns AS origin ON origin.id=t.situation_id
           WHERE t.project_id=? AND t.situation_id=? AND t.question_id IS ? AND t.seq BETWEEN ? AND ?
             AND (t.state='completed' OR t.seq=?)
           ORDER BY t.seq DESC LIMIT 9""",
        (
            turn["project_id"],
            turn["situation_id"],
            turn["question_id"],
            first_seq,
            turn["seq"],
            turn["seq"],
        ),
    ).fetchall()
    history = []
    for row in reversed(rows):
        entry = {"stage": row["stage"]}
        # A transfer question can be reused locally after its source has been deselected.
        if row["stage"] == "initial" or (row["prompt_origin"] or 0) >= first_seq:
            entry["prompt"] = row["prompt"]
        if row["seq"] != turn["seq"]:
            if "prompt" not in entry:
                continue  # Neither the old question nor the answer to it may enter a later call.
            result = json.loads(row["result"])
            entry.update(
                answer=row["answer"],
                feedback=result["text"],
                help_kind=result["help_kind"],
                delivery="delivered" if row["delivered"] else "uncertain",
                citations=result["citations"],
                status=result["status"],
            )
        history.append(entry)
    return history


def prepare_context(
    conn: sqlite3.Connection,
    turn: sqlite3.Row,
    goal: str,
    selected: list[str],
    provenance: dict,
) -> TurnContext:
    """Read within the caller's snapshot. Keep known scope and sources even if a later read fails."""
    project_id = turn["project_id"]
    materials = [m for m in library.list_materials(conn, project_id) if m["id"] in selected]
    editions = {m["id"]: m["version"] for m in materials}
    model_context = _model_context(conn, turn, editions, formats.reader_scope(materials))
    provenance["model_context"] = model_context
    history = _history(conn, turn, model_context["first_seq"]) if turn["question_id"] else []
    question_in_scope = bool(history and "prompt" in history[-1])
    course_path_id = None
    if turn["stage"] == "initial" and question_in_scope:
        passages = library.search(conn, project_id, selected, f"{turn['answer']}\n{goal}")
        # Only shared study execution checks the model's material grant.
        # A lexical miss in the legacy engine must remain local.
        if turn["engine_version"] == 2 and (course := _course_passage(conn, turn, selected)):
            course_path_id, first = course
            passages = [first] + [p for p in passages if p["id"] != first["id"]][:4]
    else:
        passages = issued_passages(conn, turn, goal, selected) if question_in_scope else []
        question_in_scope = bool(passages)
        if not question_in_scope:
            # Prepare a fresh question using the goal alone. The old response stays local.
            provenance["model_context"] = {**model_context, "first_seq": turn["seq"]}
            passages = library.search(conn, project_id, selected, goal)
    provenance["retrieved"] = [source_reference(p) for p in passages]
    if turn["stage"] == "transfer" and question_in_scope:
        pinned = {p["material_id"] for p in passages}
        materials = [m for m in materials if m["id"] in pinned]
    issues = reading_limits(conn, project_id, materials, passages)
    return TurnContext(history, passages, question_in_scope, issues, course_path_id)
