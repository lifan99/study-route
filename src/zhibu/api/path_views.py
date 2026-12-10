"""Project-local learning paths, learner preferences and source-backed lessons."""

import json
import time
from contextlib import closing
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter
from pydantic import BaseModel, Field

from zhibu.activities import lessons, paths, previews, reading, review
from zhibu.materials import library
from zhibu.turns import questions, store


class Course(BaseModel):
    name: paths.Id
    strategy: Literal["teach_first", "probe_first"] = "teach_first"
    material_ids: list[paths.Id] = Field(default_factory=list, max_length=16)
    note_id: paths.Id | None = None
    note_revision: int | None = Field(None, ge=1)


class Revision(BaseModel):
    spec: paths.PathSpec
    revision: int
    token: str = Field(pattern="^[0-9a-f]{64}$")


class Preference(BaseModel):
    state: Literal["self_reported", "deferred", "continue"]


class Display(BaseModel):
    delivery: Literal["uncertain", "delivered"]


def learning_routes(open_db, tutor) -> APIRouter:
    router = APIRouter(prefix="/api/projects/{project_id}")

    @router.get("/paths")
    def list_paths(project_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            store.get_project(db, project_id)
            active = db.execute(
                "SELECT path_id FROM active_paths WHERE project_id=?", (project_id,)
            ).fetchone()
            return {
                "active_path_id": active[0] if active else None,
                "paths": [
                    {"id": r[0], "name": json.loads(r[1])["name"]}
                    for r in db.execute(
                        "SELECT id,spec FROM learning_paths WHERE project_id=? ORDER BY rowid",
                        (project_id,),
                    )
                ],
            }

    @router.get("/learning-home")
    def learning_home(project_id: str, path_id: str | None = None):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project = store.get_project(db, project_id)
            options = [
                {"id": row["id"], "name": json.loads(row["spec"])["name"]}
                for row in db.execute(
                    "SELECT id,spec FROM learning_paths WHERE project_id=? ORDER BY rowid",
                    (project_id,),
                )
            ]
            if path_id is None:
                active = db.execute(
                    "SELECT path_id FROM active_paths WHERE project_id=?", (project_id,)
                ).fetchone()
                path_id = active[0] if active else None
            next_item = (
                review.queue(db, project_id, path_id, time.time())["next"] if path_id else None
            )
            target = None
            if next_item:
                oid = next_item["objective_id"]
                goal = questions.objective_for(db, project, oid)["goal"]
                qid = next_item.get("question_id")
                card = (
                    questions.public_card(db, oid, qid)
                    if qid
                    else questions.active_study_card(db, project, oid)
                )
                paper = db.execute(
                    """SELECT i.quiz_id FROM quiz_items i JOIN quiz_sets s ON s.id=i.quiz_id
                    WHERE i.question_id=? AND s.project_id=? AND s.objective_id=?""",
                    (qid, project_id, oid),
                ).fetchone()
                previous = questions.latest_completed(
                    db, project_id, questions.objective_for(db, project, oid)
                )
                target = {
                    "parent_id": previous["id"] if previous and not paper else None,
                    "objective_id": oid,
                    "goal": goal,
                    "reason": next_item["reason"],
                    "card": card,
                    "session_id": next_item.get("session_id"),
                    "paper_id": paper[0] if paper else None,
                }
            last = db.execute(
                """SELECT t.id,t.prompt,t.answer,t.result FROM study_turns t
                   JOIN attempt_paths a ON a.turn_id=t.id WHERE t.project_id=? AND a.path_id=?
                   AND t.state='completed' ORDER BY t.seq DESC LIMIT 1""",
                (project_id, path_id),
            ).fetchone()
            last_attempt = None
            if last:
                result = json.loads(last["result"])
                text = result.get("text")
                # Keep help that can change the next assessment in the existing hint flow.
                safe = result.get("help_kind") == "clarification" and not result.get("citations")
                last_attempt = {
                    "id": last["id"],
                    "prompt": last["prompt"],
                    "answer": last["answer"],
                    "status": result.get("status"),
                    "score": result.get("score"),
                    "feedback": text if safe else None,
                    "feedback_protected": bool(text and not safe),
                }
            return {"paths": options, "path_id": path_id, "next": target, "last": last_attempt}

    @router.post("/paths", status_code=201)
    def create(project_id: str, body: paths.PathSpec):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            store.get_project(db, project_id)
            pid = paths.save_path(db, project_id, body)
            return paths.path_view(db, project_id, pid)

    @router.post("/courses", status_code=201)
    def generate_course(project_id: str, body: Course):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            project = store.get_project(db, project_id)
            modules = []
            basis = {}

            def add_module(name, entries):
                goals = []
                for title, ref in entries:
                    oid = questions.add_objective(db, project, title)["id"]
                    if oid not in basis:
                        goals.append(paths.PathGoal(objective_id=oid, kind="concept"))
                        basis[oid] = ref
                if goals:
                    modules.append(paths.Module(name=name[:128], objectives=goals))

            for mid in dict.fromkeys(body.material_ids):
                hits = library.eligible_excerpt(db, project_id, mid)
                if not hits:
                    raise ValueError("所选材料缺少可核对的原文")
                add_module(
                    hits[0]["name"],
                    [
                        (
                            f"概括《{p['name'][:70]}》位置 {p['page']} 的第 {number} 个要点，并用原文核对。",
                            {
                                "material_id": mid,
                                "version": p["version"],
                                "unit": p["page"],
                                "passage_id": p["id"],
                                "parser": p["parser_version"],
                                "quote": p["text"][:320],
                            },
                        )
                        for number, p in enumerate(hits, 1)
                    ],
                )
            if body.note_id:
                note = reading.read_note(db, project_id, body.note_id, body.note_revision)
                entries = []
                for number, block in enumerate(note["blocks"], 1):
                    if block.get("source") and block["text"].strip():
                        ptr = reading.Pointer.model_validate(block["source"])
                        reading.check_pointer(db, project_id, ptr)
                        hits = library.read_passages(
                            db,
                            project_id,
                            [ptr.material_id],
                            [
                                {
                                    "id": ptr.passage_id,
                                    "version": ptr.version,
                                    "material_id": ptr.material_id,
                                }
                            ],
                            parser=ptr.parser,
                        )
                        if hits:
                            entries.append(
                                (
                                    f"解释《{note['title'][:70]}》第 {number} 条笔记，并核对原文。",
                                    block["source"]
                                    | {
                                        "quote": hits[0]["text"][:320],
                                        "note_id": body.note_id,
                                        "note_revision": note["revision"],
                                        "parser": hits[0]["parser_version"],
                                    },
                                )
                            )
                if not entries:
                    raise ValueError("笔记缺少有选段依据的内容")
                add_module(note["title"], entries)
            if not modules:
                raise ValueError("请选择材料或含引用的笔记")
            pid = paths.save_path(
                db,
                project_id,
                paths.PathSpec(name=body.name, strategy=body.strategy, modules=modules),
            )
            db.execute("INSERT INTO course_basis VALUES(?,?)", (pid, store.encode(basis)))
            return paths.path_view(db, project_id, pid)

    @router.post("/paths/{path_id}/preview")
    def preview(
        project_id: str, path_id: str, body: paths.PathSpec, expected_revision: int | None = None
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            current = paths.path_view(db, project_id, path_id)["revision"]
            if expected_revision is not None and expected_revision != current:
                raise questions.SubmissionConflict("打开编辑器后路径已改变，请刷新后核对")
            paths.validate_spec(db, project_id, body)
            spec = body.model_dump()
            return {
                "spec": spec,
                "revision": current,
                "token": previews.sign(db, ["path", project_id, path_id], current, spec),
            }

    @router.put("/paths/{path_id}")
    @router.post("/paths/{path_id}/apply")
    def apply(project_id: str, path_id: str, body: Revision):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = paths.path_view(db, project_id, path_id)["revision"]
            if previews.accept(
                db,
                ["path", project_id, path_id],
                body.revision,
                body.spec.model_dump(),
                body.token,
                current,
            ):
                paths.save_path(db, project_id, body.spec, path_id)
            elif current != body.revision + 1:
                raise questions.SubmissionConflict("路径在此次改纲后又已更新，请重新核对")
            return paths.path_view(db, project_id, path_id)

    @router.get("/paths/{path_id}")
    def get_path(project_id: str, path_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return paths.path_view(db, project_id, path_id)

    @router.get("/paths/{path_id}/queue")
    def review_queue(project_id: str, path_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return review.queue(db, project_id, path_id, time.time())

    @router.post("/paths/{path_id}/activate")
    def activate(project_id: str, path_id: str):
        with closing(open_db()) as db, db:
            paths.read_spec(db, project_id, path_id)
            db.execute(
                "INSERT INTO active_paths VALUES(?,?) ON CONFLICT(project_id) DO UPDATE SET path_id=excluded.path_id",
                (project_id, path_id),
            )
            return {"active_path_id": path_id}

    @router.post("/paths/{path_id}/objectives/{objective_id}/preference")
    def prefer(project_id: str, path_id: str, objective_id: str, body: Preference):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            paths.require_goal(db, project_id, path_id, objective_id)
            db.execute(
                """INSERT INTO objective_preferences VALUES(?,?,?) ON CONFLICT(path_id,objective_id)
                        DO UPDATE SET state=excluded.state""",
                (path_id, objective_id, body.state),
            )
            return paths.path_view(db, project_id, path_id)

    @router.post("/question-hints")
    def question_hint(project_id: str, body: lessons.QuestionHint):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return lessons.open_question_hint(db, project_id, body)

    @router.post("/lessons", status_code=201)
    def teach(project_id: str, body: lessons.LessonRequest):
        return lessons.create_lesson(open_db, tutor, project_id, body)

    @router.get("/lessons/{lesson_id}")
    def saved_lesson(project_id: str, lesson_id: str):
        with closing(open_db()) as db:
            row = db.execute(
                """SELECT id,session_id,body FROM learning_lessons WHERE project_id=? AND id=?
                    AND json_type(body,'$.coverage')='text'""",
                (project_id, lesson_id),
            ).fetchone()
            if not row:
                raise KeyError("找不到讲解")
            return {"id": row["id"], "session_id": row["session_id"], **json.loads(row["body"])}

    @router.post("/lessons/{lesson_id}/reopen")
    def reopen_lesson(project_id: str, lesson_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT l.*,lp.path_id FROM learning_lessons l JOIN lesson_paths lp ON lp.lesson_id=l.id
                    WHERE l.project_id=? AND l.id=?""",
                (project_id, lesson_id),
            ).fetchone()
            if not row:
                raise KeyError("找不到这条路径的讲解")
            paths.require_goal(db, project_id, row["path_id"], row["objective_id"])
            lid, session = uuid4().hex, uuid4().hex
            db.execute(
                "INSERT INTO learning_lessons(id,project_id,objective_id,session_id,body) VALUES(?,?,?,?,?)",
                (lid, project_id, row["objective_id"], session, row["body"]),
            )
            db.execute("INSERT INTO lesson_paths VALUES(?,?)", (lid, row["path_id"]))
            lessons.display(db, project_id, lid, "uncertain")
            return {"id": lid, "session_id": session, **json.loads(row["body"])}

    @router.post("/lessons/{lesson_id}/display")
    def expose(project_id: str, lesson_id: str, body: Display):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            lessons.display(db, project_id, lesson_id, body.delivery)
            return {"delivery": body.delivery}

    return router
