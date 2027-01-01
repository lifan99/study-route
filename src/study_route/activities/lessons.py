"""A lesson can end at reading. Register source exposure separately from actual student answers."""

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from study_route.agent.model import ModelUnavailable
from study_route.evidence.adjudication import checked_quotes
from study_route.materials import library
from study_route.turns import questions, runs, store
from study_route.turns.basis import read_frozen_sources

from . import organizer, paths


class LessonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path_id: str | None = Field(default=None, min_length=1, max_length=128)
    objective_id: str = Field(min_length=1, max_length=128)
    material_ids: list[str] = Field(max_length=32)
    question_id: str | None = None
    session_id: str | None = Field(default=None, min_length=1, max_length=128)


class QuestionHint(LessonRequest):
    path_id: paths.Id
    question_id: paths.Id
    session_id: paths.Id
    editions: dict[paths.Id, paths.Id] = Field(max_length=32)


class Reference(BaseModel):
    passage_id: str
    quote: str


class Explanation(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    coverage: Literal["full", "partial", "missing"]
    gap: str = Field(max_length=600)
    sources: list[Reference] = Field(max_length=5)


def create_lesson(
    connect: Callable[[], sqlite3.Connection], model, project_id: str, req: LessonRequest
) -> dict:
    with closing(connect()) as conn:
        with conn:
            conn.execute("BEGIN")
            preferences = {"style": organizer.settings(conn, project_id)["style"]}
            # A withdrawal still invalidates an in-flight lesson, even without memory content.
            epoch = organizer.memory_epoch(conn, project_id)
            objective = questions.objective_for(
                conn, store.get_project(conn, project_id), req.objective_id
            )
            if req.path_id:
                paths.require_goal(conn, project_id, req.path_id, req.objective_id)
            if req.question_id and not questions.public_card(
                conn, req.objective_id, req.question_id
            ):
                raise KeyError("找不到本知识点的题卡")
            if set(req.material_ids) - {m["id"] for m in library.list_materials(conn, project_id)}:
                raise KeyError("讲解材料不在本项目中")
            course = conn.execute(
                "SELECT refs FROM course_basis WHERE path_id=?", (req.path_id,)
            ).fetchone()
            ref = json.loads(course[0]).get(req.objective_id) if course else None
            if ref:
                passages = library.read_passages(
                    conn,
                    project_id,
                    req.material_ids,
                    [
                        {
                            "id": ref["passage_id"],
                            "version": ref["version"],
                            "material_id": ref["material_id"],
                        }
                    ],
                    current_editions=False,
                    parser=ref.get("parser"),
                )
            else:
                passages = library.search(conn, project_id, req.material_ids, objective["goal"])
        if passages:
            if not callable(getattr(model, "compose", None)):
                raise ModelUnavailable("当前模型尚未配置讲解能力")
            reply = Explanation.model_validate(
                model.compose(
                    name="learning_lesson",
                    instructions="preferences 仅用于教学表达，不作判评或事实依据。请根据所给材料讲解目标，标出覆盖范围、未讲清的部分和逐字引用。",
                    schema=Explanation.model_json_schema(),
                    context={
                        "goal": objective["goal"],
                        "preferences": preferences,
                        "passages": [{"id": p["id"], "text": p["text"][:1600]} for p in passages],
                    },
                )
            )
            refs = checked_quotes(
                [r.model_dump() for r in reply.sources], {p["id"]: p for p in passages}
            )
            if (reply.coverage != "missing" and not refs) or (
                reply.coverage != "full" and not reply.gap.strip()
            ):
                raise ValueError("讲解缺少可核对的来源或未决部分")
            body = reply.model_dump() | {"sources": refs}
        else:
            body = {
                "text": "当前材料中没有找到本目标的讲解依据。",
                "coverage": "missing",
                "gap": objective["goal"],
                "sources": [],
            }
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if passages and organizer.memory_epoch(conn, project_id) != epoch:
                raise questions.SubmissionConflict("生成期间记忆设置已改变，请重试。")
            if body["sources"] and not read_frozen_sources(
                conn,
                project_id,
                req.material_ids,
                body["sources"],
                current_editions=ref is None,
                parser=ref.get("parser") if ref else None,
            ):
                raise questions.SubmissionConflict("讲解时材料版本已改变")
            lid = uuid4().hex
            session = req.session_id or uuid4().hex
            conn.execute(
                """INSERT INTO learning_lessons(id,project_id,objective_id,session_id,question_id,body)
                VALUES(?,?,?,?,?,?)""",
                (lid, project_id, req.objective_id, session, req.question_id, store.encode(body)),
            )
            if req.path_id:
                paths.require_goal(conn, project_id, req.path_id, req.objective_id)
                conn.execute("INSERT INTO lesson_paths VALUES(?,?)", (lid, req.path_id))
            return {"id": lid, "session_id": session, **body}


def display(conn, project_id: str, lesson_id: str, delivery: str) -> None:
    lesson = conn.execute(
        "SELECT opened_at FROM learning_lessons WHERE project_id=? AND id=?",
        (project_id, lesson_id),
    ).fetchone()
    if lesson is None:
        raise KeyError("找不到讲解")
    if delivery == "delivered" and lesson["opened_at"] is None:
        raise questions.SubmissionConflict("请先登记本次展示")
    column = "opened_at" if delivery == "uncertain" else "delivered_at"
    conn.execute(
        f"UPDATE learning_lessons SET {column}=coalesce({column},?) WHERE id=?",
        (time.time(), lesson_id),
    )


def source_key(source: dict) -> tuple | None:
    if not isinstance(source, dict):
        return None
    key = tuple(source.get(k) for k in ("material_id", "version", "parser_version", "passage_id"))
    return key if all(isinstance(v, str) for v in key) else None


def card_sources(conn, objective_id: str, card_id: str | None) -> set[tuple] | None:
    card = conn.execute(
        "SELECT grading,origin_turn_id FROM study_questions WHERE objective_id=? AND id=?",
        (objective_id, card_id),
    ).fetchone()
    if card is None:
        return set()
    sources = json.loads(card["grading"]).get("sources", [])
    if not sources and card["origin_turn_id"]:
        row = conn.execute(
            "SELECT result FROM study_turns WHERE id=?", (card["origin_turn_id"],)
        ).fetchone()
        basis = json.loads(row["result"]).get("issued_question") if row else None
        sources = basis.get("sources") if isinstance(basis, dict) else None
    if not isinstance(sources, list):
        return None
    keys = {source_key(s) for s in sources}
    return None if None in keys else keys


def bind_display(
    conn, project_id: str, objective_id: str, session_id: str | None, card_id: str
) -> None:
    keys = card_sources(conn, objective_id, card_id)
    if keys is None:
        return
    for row in conn.execute(
        """SELECT id,body FROM learning_lessons WHERE project_id=? AND objective_id=?
        AND session_id=? AND opened_at IS NOT NULL AND question_id IS NULL""",
        (project_id, objective_id, session_id or project_id),
    ):
        shown = json.loads(row["body"])["sources"]
        if shown and (not keys or any(source_key(s) in keys for s in shown)):
            conn.execute(
                "UPDATE learning_lessons SET question_id=? WHERE id=?", (card_id, row["id"])
            )


def prior_exposures(
    conn,
    project_id: str,
    objective_id: str,
    question_id: str | None,
    selected: list[str],
    session_id: str | None,
) -> dict:
    rows = conn.execute(
        """SELECT id,body,delivered_at FROM learning_lessons
        WHERE project_id=? AND objective_id=? AND question_id=? AND session_id=? AND opened_at IS NOT NULL""",
        (project_id, objective_id, question_id, session_id or project_id),
    )
    keys = card_sources(conn, objective_id, question_id)
    result = {}
    for row in rows:
        shown = json.loads(row["body"])
        refs = shown.get("sources", [])
        matches = [
            {"material_id": s["material_id"], "version": s["version"], "id": s["passage_id"]}
            for s in refs
            if keys is not None and (not keys or source_key(s) in keys)
        ]
        if shown.get("explicit_hint") or library.read_passages(conn, project_id, selected, matches):
            result[row["id"]] = "delivered" if row["delivered_at"] is not None else "uncertain"
    return result


def open_question_hint(conn: sqlite3.Connection, project_id: str, req: QuestionHint) -> dict:
    """Expose a published learning-path lesson after the learner opens this exact question."""
    if runs.project_busy(conn, project_id, time.time()):
        raise questions.SubmissionConflict("这份作答已开始处理，请等待下一道问题")
    issued = conn.execute(
        """SELECT 1 FROM study_issue_requests r JOIN issue_context c
        ON c.project_id=r.project_id AND c.request_id=r.request_id
        WHERE r.project_id=? AND r.objective_id=? AND r.question_id=? AND c.path_id=? AND c.session_id=?""",
        (project_id, req.objective_id, req.question_id, req.path_id, req.session_id),
    ).fetchone()
    if not issued:
        raise questions.SubmissionConflict("请先签领原题再查看提示")
    paths.require_goal(conn, project_id, req.path_id, req.objective_id)
    versions = {m["id"]: m["version"] for m in library.list_materials(conn, project_id)}
    if set(req.material_ids) != req.editions.keys() or any(
        versions.get(mid) != version for mid, version in req.editions.items()
    ):
        raise questions.SubmissionConflict("请重新确认本题材料版本")

    keys = card_sources(conn, req.objective_id, req.question_id)
    rows = conn.execute(
        """SELECT l.id,l.body,l.session_id,l.question_id FROM learning_lessons l
        JOIN lesson_paths p ON p.lesson_id=l.id WHERE l.project_id=? AND l.objective_id=?
        AND p.path_id=? AND (l.question_id IS NULL OR l.question_id=?)
        AND json_extract(l.body,'$.coverage') IN ('full','partial')
        ORDER BY (l.session_id=? AND l.question_id=?) DESC, l.rowid DESC""",
        (
            project_id,
            req.objective_id,
            req.path_id,
            req.question_id,
            req.session_id,
            req.question_id,
        ),
    )
    for row in rows:
        content = json.loads(row["body"])
        refs = content["sources"]
        if keys is None or (keys and not any(source_key(ref) in keys for ref in refs)):
            continue
        if not read_frozen_sources(conn, project_id, req.material_ids, refs):
            continue
        lid = row["id"]
        if row["session_id"] != req.session_id or row["question_id"] != req.question_id:
            # A different question/session owns its original exposure. Start a new receipt.
            lid = uuid4().hex
            conn.execute(
                """INSERT INTO learning_lessons(id,project_id,objective_id,session_id,question_id,body)
                VALUES(?,?,?,?,?,?)""",
                (lid, project_id, req.objective_id, req.session_id, req.question_id, row["body"]),
            )
            conn.execute("INSERT INTO lesson_paths VALUES(?,?)", (lid, req.path_id))
        display(conn, project_id, lid, "uncertain")
        return {"id": lid, "text": content["text"], "sources": refs}
    raise ValueError("当前题目没有与本次选材匹配的已存讲解。")
