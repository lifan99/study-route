"""Read ordinary conversations from the existing activity projection, without dispatch."""

from contextlib import closing
from uuid import uuid4

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from study_route.activities import chat_trace, chat_visibility, jobs, learning_handoff, progress
from study_route.agent import vision
from study_route.runtime import interactions
from study_route.runtime import store as runtime_store
from study_route.runtime.contracts import Conflict, PublicVisibility
from study_route.source_library import selection
from study_route.turns import questions, store


class ChatSession(BaseModel):
    session_id: str
    legacy_id: str | None = None
    title: str
    position: int
    empty: bool


class ChatPage(BaseModel):
    sessions: list[ChatSession]
    before: int | None
    # Distinguish first visit from an intentionally empty recent list.
    has_hidden: bool


def _session(db, project_id, session_id):
    # Called inside the same write transaction as the change. Neither a title
    # nor a client-side message count establishes that deletion is safe.
    row = db.execute(
        """SELECT h.state,
                  EXISTS(SELECT 1 FROM activity_runs a WHERE a.project_id=s.project_id
                    AND a.activity='chat' AND json_extract(a.spec,'$.session_id')=+s.session_id) AS used
             FROM session_libraries s LEFT JOIN hidden_chats h USING(project_id,session_id)
            WHERE s.project_id=? AND s.session_id=?""",
        (project_id, session_id),
    ).fetchone()
    if row is None:
        raise KeyError("找不到本工作区中的对话。")
    return row


class ChatOrigin(BaseModel):
    session_id: str
    first_id: str
    first_prompt: str
    last_id: str
    last_prompt: str


class ChatOrigins(BaseModel):
    discussions: list[ChatOrigin]
    before: int | None


def history_routes(open_db, gateway, enabled, tutor, runtime) -> APIRouter:
    router = APIRouter()

    @router.post("/chats")
    def new_session(project_id: str):
        sid = uuid4().hex
        with closing(open_db()) as db, db:
            selection.set_selection(db, project_id, sid, "inherit", [])
        return {"session_id": sid}

    @router.get("/chats")
    def sessions(
        project_id: str,
        before: int | None = Query(None, gt=0, le=2**63 - 1),
        archived: bool = False,
    ) -> ChatPage:
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            store.get_project(db, project_id)
            rows = db.execute(
                """SELECT s.session_id, s.position, last.rowid IS NULL AS empty,
                          coalesce(substr(json_extract(last.spec,'$.prompt'),1,60),'新聊天') AS title
                     FROM session_libraries s LEFT JOIN hidden_chats h USING(project_id,session_id)
                     LEFT JOIN activity_runs last ON last.rowid=(
                       SELECT a.rowid FROM activity_runs a
                        WHERE a.project_id=s.project_id AND a.activity='chat'
                          AND json_extract(a.spec,'$.session_id')=+s.session_id
                        ORDER BY a.rowid DESC LIMIT 1)
                    WHERE s.project_id=? AND h.state IS ? AND (? IS NULL OR s.position<?)
                    ORDER BY s.position DESC LIMIT 41""",
                (project_id, "archived" if archived else None, before, before),
            ).fetchall()
            hidden = db.execute(
                "SELECT 1 FROM hidden_chats WHERE project_id=? LIMIT 1", (project_id,)
            ).fetchone()
        return ChatPage(
            sessions=[ChatSession(**row) for row in rows[:40]],
            before=rows[39]["position"] if len(rows) > 40 else None,
            has_hidden=hidden is not None,
        )

    @router.delete("/chats", status_code=204)
    def delete_empty_chat(project_id: str, session_id: str = Query(min_length=1)) -> Response:
        key = (project_id, session_id)
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = _session(db, *key)
            if (
                row["used"]
                or db.execute(
                    "SELECT 1 FROM agent_tasks WHERE project_id=? AND session_id=? LIMIT 1", key
                ).fetchone()
            ):
                raise Conflict("对话已有消息或任务，请使用归档。")
            db.execute("DELETE FROM activity_attachments WHERE project_id=? AND session_id=?", key)
            db.execute("DELETE FROM session_libraries WHERE project_id=? AND session_id=?", key)
            db.execute(
                "DELETE FROM library_choice_revisions WHERE project_id=? AND session_id=?", key
            )
            db.execute("INSERT INTO hidden_chats VALUES(?,?,'deleted')", key)
        return Response(status_code=204)

    @router.put("/chat-archive", status_code=204)
    def archive_chat(
        project_id: str, archived: bool, session_id: str = Query(min_length=1)
    ) -> Response:
        key = (project_id, session_id)
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = _session(db, *key)
            if archived:
                if not row["used"]:
                    raise Conflict("空对话可以直接删除。")
                if db.execute(
                    """SELECT 1 FROM agent_tasks WHERE project_id=? AND session_id=?
                          AND (active OR state NOT IN ('completed','failed','canceled'))
                       UNION ALL
                       SELECT 1 FROM activity_runs WHERE project_id=? AND activity='chat'
                          AND json_extract(spec,'$.session_id')=?
                          AND state NOT IN ('completed','failed','canceled','partial') LIMIT 1""",
                    (*key, *key),
                ).fetchone():
                    raise Conflict("还有未结束的任务，请先完成或取消任务再归档。")
                db.execute("INSERT OR IGNORE INTO hidden_chats VALUES(?,?,'archived')", key)
            elif row["state"] == "archived":
                selection.touch_session(db, *key)
        return Response(status_code=204)

    @router.get("/chat-origins")
    def chat_origins(
        project_id: str, before: int | None = Query(None, gt=0, le=2**63 - 1)
    ) -> ChatOrigins:
        # The ordinary history reader exposes the student's own prompts even when
        # an answer is hidden. Do not copy answers, materials or model questions
        # into this index. Empty chats have no original question to return to.
        # Unary + removes SQLite's column affinity so both keys of the
        # activity_chat_session expression index can be used for each lookup.
        with closing(open_db()) as db:
            store.get_project(db, project_id)
            rows = db.execute(
                """SELECT s.session_id, first.id AS first_id, last.id AS last_id,
                          substr(json_extract(first.spec,'$.prompt'),1,91) AS first_prompt,
                          substr(json_extract(last.spec,'$.prompt'),1,91) AS last_prompt,
                          last.rowid AS position
                     FROM session_libraries s
                     JOIN activity_runs last ON last.rowid=(
                       SELECT a.rowid FROM activity_runs a
                        WHERE a.project_id=s.project_id AND a.activity='chat'
                          AND json_extract(a.spec,'$.session_id')=+s.session_id
                        ORDER BY a.rowid DESC LIMIT 1)
                     JOIN activity_runs first ON first.rowid=(
                       SELECT a.rowid FROM activity_runs a
                        WHERE a.project_id=s.project_id AND a.activity='chat'
                          AND json_extract(a.spec,'$.session_id')=+s.session_id
                        ORDER BY a.rowid LIMIT 1)
                    WHERE s.project_id=? AND (? IS NULL OR last.rowid<?)
                      AND NOT EXISTS (SELECT 1 FROM hidden_chats h
                           WHERE h.project_id=s.project_id AND h.session_id=s.session_id)
                    ORDER BY last.rowid DESC LIMIT 13""",
                (project_id, before, before),
            ).fetchall()
        return ChatOrigins(
            discussions=[ChatOrigin(**row) for row in rows[:12]],
            before=rows[11]["position"] if len(rows) > 12 else None,
        )

    @router.get("/learning-handoffs/{message_id}")
    def learning_target(
        project_id: str, session_id: str, message_id: str, path_id: str, receipt: str | None = None
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            item = learning_handoff.resolve(
                db, project_id, session_id, message_id, path_id, receipt=receipt
            )
            if not runtime.saved_visibility(db, project_id, message_id, []).answer_visible:
                raise questions.SubmissionConflict("学习目标已变化，请重新选择。")
            return learning_handoff.home(db, item)

    # A legacy ID such as "team/tasks" overlaps the task list of session "team".
    @router.get("/chat-history")
    @router.get("/chats/{session_id:path}")
    def messages(
        project_id: str,
        session_id: str,
        before: int | None = Query(None, gt=0),
        through: str | None = None,
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project = store.get_project(db, project_id)
            selection.check_not_deleted(db, project_id, session_id)
            default = questions.objective_for(db, project)["id"]
            scope = "project_id=? AND activity='chat' AND json_extract(spec,'$.session_id')=?"
            if through:
                anchor = db.execute(
                    f"SELECT rowid FROM activity_runs WHERE {scope} AND id=?",
                    (project_id, session_id, through),
                ).fetchone()
                if anchor is None:
                    raise KeyError("此会话中找不到原消息")
                before = anchor[0] + 1
            rows = db.execute(
                f"""SELECT rowid AS position,* FROM activity_runs WHERE {scope}
                   AND (? IS NULL OR rowid<?) ORDER BY rowid DESC LIMIT 31""",
                (project_id, session_id, before, before),
            ).fetchall()
            modern = gateway is not None
            history = []
            for row in reversed(rows[:30]):
                job = jobs.view(row)
                editions = job["editions"]
                output = job["output"]
                read = (
                    runtime.saved_visibility(
                        db, project_id, row["id"], output.get("sources", []), output=output
                    )
                    if row["engine_version"] == 2
                    else PublicVisibility(
                        chat_visibility.editions_visibility(db, project_id, editions)
                    )
                )
                retrieval = chat_trace.process(
                    db,
                    project_id,
                    row["id"],
                    state=job["workflow_state"],
                    reason=row["reason"],
                    visible=read.scope,
                    gateway=gateway,
                    engine=row["engine_version"],
                )
                # Model-generated questions have no published citations to check separately.
                show_question = read.answer_visible and retrieval["status"] != "unavailable"
                visible = (
                    show_question if output.get("kind") == "clarification" else read.answer_visible
                )
                status = {}
                structured = row["engine_version"] == 2 and interactions.present(db, row["id"])
                show_status = not structured
                if structured:
                    show_status = show_question and progress.interaction_visible(
                        db, runtime, project_id, row["id"], read=read
                    )
                    details = progress.chat_status(
                        db,
                        runtime_store.load(db, project_id, row["id"]),
                        visible=show_status,
                        runtime=runtime,
                        output=output,
                    )
                    # Keep safe controls (including cancel) without reviving earlier answers.
                    status = {"chat_runtime": details}
                handoff = output.get("learning_handoff") if visible else None
                if visible and not handoff and row["engine_version"] == 2:
                    handoff = learning_handoff.task_target(db, project_id, session_id, row["id"])
                history.append(
                    {
                        "id": row["id"],
                        **progress.task_link(db, project_id, row["id"]),
                        **status,
                        **({"learning_handoff": handoff} if handoff else {}),
                        "request_id": row["request_id"],
                        "prompt": job["prompt"],
                        "state": job["workflow_state"],
                        "reason": row["reason"],
                        "retrieval": retrieval,
                        "text": output.get("text") if visible else None,
                        "sources": output.get("sources", []) if visible else [],
                        "visual_sources": vision.sources(db, row["id"]) if visible else [],
                        "web_sources": output.get("external_sources", []) if visible else [],
                        "file_sources": output.get("file_sources", []) if visible else [],
                        "clarifications": [
                            {
                                "question": c["question"] if show_question else "",
                                "answer": c["answer"],
                            }
                            for c in jobs._clarifications(db, row["id"])
                            if show_status
                        ],
                        "notice": "本轮资料权限或版本已变更，原答复暂不可展示。"
                        if not visible
                        else "",
                        "editions": editions,
                        "engine": row["engine_version"],
                        "can_link": visible
                        and job["state"] == "completed"
                        and output.get("kind") == "answer"
                        and not (
                            job["attachment_ids"]
                            or job["import_id"]
                            or job["source"]
                            or job["question_id"]
                            or job["objective_id"] != default
                            or set(job["tools"] or ()) - {"materials"}
                        ),
                    }
                )
            return {
                "messages": history,
                "before": rows[29]["position"] if len(rows) > 30 else None,
                "modern": modern,
                "send_blocker": (
                    "当前项目未获聊天模型外发许可"
                    if gateway and not gateway.model_project(project_id)
                    else "聊天模型未配置或已暂停"
                    if gateway
                    and (
                        not gateway.model or not gateway.model.enabled or not runtime.chat_accepting
                    )
                    else "当前工作区未开放聊天"
                    if "chat" not in enabled
                    else None
                ),
                "can_send": runtime.chat_accepting
                and "chat" in enabled
                and (
                    gateway.dispatch_blocker(project_id, {}) is None
                    if modern
                    else getattr(tutor, "configured", True)
                ),
            }

    return router
