"""Reading resources and chapter exercises use project-authorized locators and shared quizzes."""

import json
from contextlib import closing
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, Query, Response

from study_route.activities import authoring, editions, jobs, lessons, margins, quiz, reading
from study_route.materials import library
from study_route.materials.quotes import source_reference
from study_route.turns import questions, store


def reading_routes(open_db, tutor, enabled, root, runtime) -> APIRouter:
    r = APIRouter(prefix="/api/projects/{project_id}")

    @r.put("/reading")
    def remember(project_id: str, body: reading.Pointer):
        with closing(open_db()) as db, db:
            source = reading.check_pointer(db, project_id, body)
            db.execute(
                "INSERT INTO reading_places VALUES(?,?) ON CONFLICT(project_id) DO UPDATE SET source=excluded.source",
                (project_id, store.encode(source)),
            )
            return source

    @r.get("/reading")
    def resume(project_id: str):
        with closing(open_db()) as db:
            store.get_project(db, project_id)
            row = db.execute(
                "SELECT source FROM reading_places WHERE project_id=?", (project_id,)
            ).fetchone()
            return (
                reading.check_pointer(db, project_id, reading.Pointer.model_validate_json(row[0]))
                if row
                else None
            )

    @r.post("/reading/display")
    def display(project_id: str, body: reading.Display):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            questions.objective_for(db, store.get_project(db, project_id), body.objective_id)
            source = reading.check_pointer(db, project_id, body.source)
            hits = library.read_passages(
                db,
                project_id,
                [body.source.material_id],
                [
                    {
                        "id": body.source.passage_id,
                        "material_id": body.source.material_id,
                        "version": body.source.version,
                    }
                ],
            )
            if not hits:
                return {"id": None}
            refs = [source_reference(p) for p in hits]
            lid = uuid5(
                NAMESPACE_URL,
                store.encode(
                    [project_id, body.objective_id, body.session_id, source, body.open_id]
                ),
            ).hex
            db.execute(
                """INSERT INTO learning_lessons(id,project_id,objective_id,session_id,body)
                          VALUES(?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                (
                    lid,
                    project_id,
                    body.objective_id,
                    body.session_id,
                    store.encode({"sources": refs}),
                ),
            )
            lessons.display(db, project_id, lid, "uncertain")
            return {"id": lid}

    @r.post("/annotations", status_code=201)
    def annotate(project_id: str, body: reading.Margin):
        with closing(open_db()) as db, db:
            source = reading.check_pointer(db, project_id, body.source)
            aid = uuid4().hex
            db.execute(
                "INSERT INTO reading_annotations VALUES(?,?,?,?)",
                (aid, project_id, store.encode(source), body.text),
            )
            return {"id": aid, "text": body.text, "source": source}

    @r.post("/annotations/{aid}/relocate")
    def relocate(project_id: str, aid: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return margins.relocate(db, project_id, aid)

    @r.get("/materials/{mid}/versions/{version}/annotations.{fmt}")
    def export(project_id: str, mid: str, version: str, fmt: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            library.require_current(db, project_id, mid, version)
            content = margins.export(db, root, project_id, mid, version, fmt)
            return Response(
                content,
                media_type="application/pdf" if fmt == "pdf" else "text/markdown",
                headers={"Content-Disposition": f'attachment; filename="annotations.{fmt}"'},
            )

    @r.get("/reading/extensions")
    def extensions(project_id: str):
        with closing(open_db()) as db:
            store.get_project(db, project_id)
            return [
                {"id": "quiz", "method": "POST", "path": "reading/quizzes"},
                {"id": "note", "method": "POST", "path": "reading/extensions/note"},
            ]

    @r.post("/reading/extensions/note")
    def excerpt(project_id: str, body: reading.Margin):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            reading.check_pointer(db, project_id, body.source)
            text = margins.passage(db, project_id, body.source)
            if not text:
                raise ValueError("请选择原文段落")
            return reading.save_note(
                db,
                project_id,
                reading.Page(
                    title=body.text[:128], blocks=[reading.Block(text=text, source=body.source)]
                ),
            )

    @r.get("/annotations")
    def annotations(project_id: str):
        with closing(open_db()) as db:
            store.get_project(db, project_id)
            return [
                {"id": r[0], "source": json.loads(r[1]), "text": r[2], "relocation": r[3]}
                for r in db.execute(
                    """SELECT a.id,a.source,a.text,CASE WHEN m.version=json_extract(a.source,'$.version') THEN 'located' ELSE s.status END FROM reading_annotations a LEFT JOIN annotation_matches s ON s.id=a.id JOIN materials m ON m.id=json_extract(a.source,'$.material_id') WHERE a.project_id=? ORDER BY a.rowid""",
                    (project_id,),
                )
            ]

    @r.put("/activities/{book_id}/place")
    def remember_chapter(project_id: str, book_id: str, body: reading.BookPlace):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = jobs.load(db, project_id, book_id)
            if row["activity"] != "book" or body.chapter >= len(
                json.loads(row["output"]).get("chapters", [])
            ):
                raise ValueError("找不到这版教材的指定章节")
            db.execute(
                "INSERT INTO book_places VALUES(?,?) ON CONFLICT(book_id) DO UPDATE SET chapter=excluded.chapter",
                (book_id, body.chapter),
            )
            return body

    @r.get("/activities/{book_id}/place", response_model=reading.BookPlace)
    def resume_chapter(project_id: str, book_id: str):
        with closing(open_db()) as db:
            book = jobs.load(db, project_id, book_id)
            if book["activity"] != "book":
                raise KeyError("找不到教材")
            place = db.execute(
                "SELECT chapter FROM book_places WHERE book_id=?", (book_id,)
            ).fetchone()
            return {"chapter": place[0] if place else 0}

    @r.get("/notes")
    def notebook(project_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            store.get_project(db, project_id)
            return [
                reading.read_note(db, project_id, r[0])
                for r in db.execute(
                    "SELECT id FROM notes WHERE project_id=? ORDER BY rowid", (project_id,)
                )
            ]

    @r.post("/notes", status_code=201)
    def add(project_id: str, body: reading.Page):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return reading.save_note(db, project_id, body)

    @r.get("/notes/{nid}")
    def page(project_id: str, nid: str, revision: int | None = None):
        with closing(open_db()) as db:
            return reading.read_note(db, project_id, nid, revision)

    @r.put("/notes/{nid}")
    def edit(project_id: str, nid: str, body: reading.Edit):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return reading.save_note(db, project_id, body, nid, body.revision)

    @r.post("/notes/{nid}/rewrite")
    def rewrite(project_id: str, nid: str, body: reading.Rewrite):
        with closing(open_db()) as db:
            note = reading.read_note(db, project_id, nid, body.revision)
            if body.block >= len(note["blocks"]):
                raise ValueError("笔记块不存在")
            text = authoring.compose(
                tutor,
                "note_rewrite",
                "根据修改要求改写这一块笔记，保留原意。",
                {"text": note["blocks"][body.block]["text"], "instruction": body.instruction},
                reading.Rewritten,
            ).text
            note["blocks"][body.block]["text"] = text
            with db:
                db.execute("BEGIN IMMEDIATE")
                return reading.save_note(
                    db,
                    project_id,
                    reading.Page.model_validate(note),
                    nid,
                    body.revision,
                    "assistant",
                )

    @r.post(
        "/activities/{book_id}/chapters/{chapter}/quizzes",
        status_code=201,
        response_model=quiz.QuizSet,
    )
    def check(
        project_id: str,
        book_id: str,
        chapter: int,
        body: quiz.QuizRequest,
        revision: int | None = Query(None, ge=1),
    ):
        from study_route.activities.book_native import BookActivity
        from study_route.runtime.gateway import Failure

        if "book" not in enabled:
            raise jobs.Denied("教材功能未启用")
        with closing(open_db()) as db:
            row = jobs.load(db, project_id, book_id)
            view = editions.read(db, project_id, book_id, revision)
            chapters = view["output"].get("chapters", [])
            if row["activity"] != "book" or not 0 <= chapter < len(chapters):
                raise KeyError("找不到这一章")
            refs = chapters[chapter]["sources"]
            if not refs:
                raise ValueError("本章尚未生成，不能创建检查题")
        origin = {"book_id": book_id, "chapter": chapter}
        authorize = None
        if row["engine_version"] == 2:
            origin["revision"] = view["revision"]
            cap = runtime.capabilities.get("book")
            req = jobs.Request.model_validate_json(row["spec"])
            pinned = json.loads(row["editions"])

            def authorize(conn):
                if not isinstance(cap, BookActivity):
                    raise jobs.Denied("原教材执行实现未安装")
                try:
                    cap.authorize(conn, project_id, req, pinned)
                except Failure as exc:
                    raise jobs.Denied("教材来源或外发授权已改变") from exc

        return quiz.create_set(
            open_db, tutor, project_id, body, origin=origin, basis=refs, authorize=authorize
        )

    @r.post("/reading/quizzes", status_code=201, response_model=quiz.QuizSet)
    def practice(project_id: str, source: reading.Pointer, body: quiz.QuizRequest):
        with closing(open_db()) as db:
            reading.check_pointer(db, project_id, source)
            hits = library.read_passages(
                db,
                project_id,
                body.material_ids,
                [
                    {
                        "id": source.passage_id,
                        "material_id": source.material_id,
                        "version": source.version,
                    }
                ],
            )
            if not hits:
                raise ValueError("选段未取得判评资格")
            refs = [source_reference(p) | {"quote": p["text"]} for p in hits]
        return quiz.create_set(
            open_db,
            tutor,
            project_id,
            body,
            origin={"reading": source.model_dump(exclude_none=True)},
            basis=refs,
        )

    return r
