"""Read ordinary conversations from the existing activity projection, without dispatch."""

from contextlib import closing
from uuid import uuid4

from fastapi import APIRouter, Query

from zhibu.activities import chat_trace, chat_visibility, jobs, learning_handoff
from zhibu.runtime.contracts import PublicVisibility
from zhibu.turns import questions, store


def history_routes(open_db, gateway, enabled, tutor, runtime) -> APIRouter:
    router = APIRouter()

    @router.post("/chats")
    def new_session(project_id: str):
        with closing(open_db()) as db:
            store.get_project(db, project_id)
        # Empty sessions need an address but no saved transcript or receipt.
        return {"session_id": uuid4().hex}

    @router.get("/chats")
    def sessions(project_id: str, before: int | None = Query(None, gt=0)):
        with closing(open_db()) as db:
            store.get_project(db, project_id)
            rows = db.execute(
                """SELECT json_extract(spec,'$.session_id') AS session_id,
                   CASE WHEN json_extract(spec,'$.session_id') IS NULL THEN id END AS legacy_id,
                   substr(json_extract(spec,'$.prompt'),1,60) AS title, max(rowid) AS position
                   FROM activity_runs WHERE project_id=? AND activity='chat'
                   GROUP BY session_id,legacy_id
                   HAVING (? IS NULL OR max(rowid)<?) ORDER BY position DESC LIMIT 41""",
                (project_id, before, before),
            ).fetchall()
        return {
            "sessions": [dict(row) for row in rows[:40]],
            "before": rows[39]["position"] if len(rows) > 40 else None,
        }

    @router.get("/learning-handoffs/{message_id}")
    def learning_target(project_id: str, session_id: str, message_id: str, path_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            item = learning_handoff.resolve(db, project_id, session_id, message_id, path_id)
            if not runtime.saved_visibility(db, project_id, message_id, []).answer_visible:
                raise questions.SubmissionConflict("学习目标已变化，请重新选择。")
            return learning_handoff.home(db, item)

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
            modern = gateway is not None and project_id in gateway.allowed_projects
            history = []
            for row in reversed(rows[:30]):
                job = jobs.view(row)
                editions = job["editions"]
                output = job["output"]
                read = (
                    runtime.saved_visibility(db, project_id, row["id"], output.get("sources", []))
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
                    visible=read.scope,
                    gateway=gateway,
                    engine=row["engine_version"],
                )
                # Model-generated questions have no published citations to check separately.
                show_question = read.answer_visible and retrieval["status"] != "unavailable"
                visible = (
                    show_question if output.get("kind") == "clarification" else read.answer_visible
                )
                history.append(
                    {
                        "id": row["id"],
                        **(
                            {"learning_handoff": output["learning_handoff"]}
                            if visible and output.get("learning_handoff")
                            else {}
                        ),
                        "request_id": row["request_id"],
                        "prompt": job["prompt"],
                        "state": job["workflow_state"],
                        "reason": row["reason"],
                        "retrieval": retrieval,
                        "text": output.get("text") if visible else None,
                        "sources": output.get("sources", []) if visible else [],
                        "web_sources": output.get("external_sources", []) if visible else [],
                        "clarifications": [
                            {
                                "question": c["question"] if show_question else "",
                                "answer": c["answer"],
                            }
                            for c in jobs._clarifications(db, row["id"])
                        ],
                        "notice": "本轮资料权限或版本已变更，原答复暂不可展示。"
                        if not visible
                        else "",
                        "editions": editions,
                        "engine": row["engine_version"],
                        "can_link": visible
                        and job["state"] == "completed"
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
                "can_send": "chat" in enabled
                and (
                    bool(gateway.model and gateway.model.enabled)
                    if modern
                    else getattr(tutor, "configured", True)
                ),
            }

    return router
