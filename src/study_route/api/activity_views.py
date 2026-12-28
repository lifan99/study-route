"""Local activity commands and ordered event recovery."""

import json
from contextlib import closing
from threading import Thread
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, File, HTTPException, Path, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field

from study_route.activities import chat_context, chat_trace, editions, jobs, lessons, progress
from study_route.activities.runtime_bridge import from_legacy
from study_route.runtime.contracts import ReasoningEffort, ToolResponse
from study_route.runtime.native import ActivityCapability
from study_route.runtime.service import TurnService
from study_route.turns import questions, store
from study_route.workflows import RunPage


class Display(BaseModel):
    open_id: str | None = Field(default=None, min_length=1, max_length=128)
    revision: int | None = Field(None, ge=1)
    index: int = Field(default=0, ge=0)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    delivery: Literal["uncertain", "delivered"]


class ChatReceipt(BaseModel):
    run_id: str
    task_id: str | None = None
    current_turn_id: str | None = None


def activity_routes(
    open_db, tutor, enabled, providers, renderer, runtime: TurnService
) -> APIRouter:
    r = APIRouter(prefix="/api/projects/{project_id}")

    from study_route.activities.chat_turn import ChatGateway
    from study_route.api.chat_history import history_routes
    from study_route.api.chat_tasks import task_routes
    from study_route.runtime.gateway import GatewayCapability

    chat = runtime.capabilities.get("chat")
    gateway = (
        chat.ports
        if isinstance(chat, GatewayCapability) and isinstance(chat.ports, ChatGateway)
        else None
    )

    def reasoning_efforts(project_id: str) -> tuple[ReasoningEffort, ...]:
        cap = runtime.capabilities.get("chat")
        if (
            "chat" in enabled
            and runtime.chat_accepting
            and isinstance(cap, GatewayCapability)
            and isinstance(cap.ports, ChatGateway)
        ):
            return cap.ports.available_reasoning(project_id)
        return ()

    @r.get("/capabilities")
    def capabilities(project_id: str):
        with closing(open_db()) as db:
            store.get_project(db, project_id)
        efforts = reasoning_efforts(project_id)
        native = {}
        if gateway and gateway.model:
            native["native_tools"] = gateway.native_tools
        return [
            {
                "name": name,
                "enabled": name in enabled,
                "tools": sorted(tools & {"materials", *providers}),
                **(native if name == "chat" else {}),
                **({"reasoning_efforts": efforts} if name == "chat" and efforts else {}),
            }
            for name, tools in jobs.TOOLS.items()
        ]

    @r.post("/attachments", status_code=201)
    async def attachment(
        project_id: str, file: Annotated[UploadFile, File()], session_id: str | None = None
    ):
        raw = await file.read(24 * 1024 * 1024 + 1)
        if len(raw) > 24 * 1024 * 1024:
            raise ValueError("附件过大")
        with closing(open_db()) as db, db:
            return jobs.attach(db, project_id, session_id, file.filename or "", raw)

    def start_legacy(db, project_id: str, body: jobs.Request) -> dict:
        return jobs.start(db, project_id, body, enabled, providers)

    @r.post("/activities", status_code=201)
    def start(project_id: str, body: jobs.Request):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            target = route(db, project_id, body, manual=True)
            if target != "legacy":
                turn = runtime.admit_locked(
                    db, project_id, from_legacy(body, structured=target == "artifact")
                )
            else:
                job = start_legacy(db, project_id, body)
                return visible_activity(
                    db, project_id, job, jobs.load(db, project_id, job["id"])["engine_version"]
                )
        return receipt_view(project_id, turn, "activity")

    def dispatch(project_id: str, page: RunPage) -> None:
        Thread(
            target=jobs.drive,
            args=(
                open_db,
                tutor,
                enabled,
                project_id,
                page.run_id,
                page.last_seq,
                providers,
                renderer,
            ),
            daemon=True,
        ).start()

    def pinned(project_id: str, run_id: str) -> bool:
        with closing(open_db()) as db:
            return jobs.load(db, project_id, run_id)["engine_version"] == 2

    def route(db, project_id, body, *, manual=False):
        if body.activity == "chat":
            return "runtime"
        prior = runtime.projection.prior(db, project_id, body.request_id)
        if prior:
            if prior["engine_version"] == 1:
                return "legacy"
            row = db.execute(
                "SELECT artifact FROM runtime_turns WHERE id=?", (prior["turn_id"],)
            ).fetchone()
            if row and row["artifact"] is not None:
                return "artifact"
            return "legacy" if manual else "runtime"

        # Once this project has adopted a structured activity, pausing admission or
        # removing its handler must never let a new operation run in the old executor.
        owned = (
            body.activity in runtime.activity_admissions
            or body.activity in runtime.paused_activities
            or db.execute(
                """SELECT 1 FROM runtime_turns WHERE project_id=? AND capability=?
               AND artifact IS NOT NULL LIMIT 1""",
                (project_id, body.activity),
            ).fetchone()
        )
        if owned:
            return "artifact"
        cap = runtime.capabilities.get(body.activity)
        if manual or cap is None or isinstance(cap, ActivityCapability):
            return "legacy"
        return "runtime"

    def receipt_view(project_id, turn, shape, after=0):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            saved = db.execute(
                """SELECT v.* FROM activity_operation_views v JOIN runtime_events e
                ON e.turn_id=v.run_id AND e.legacy_seq=v.seq
                WHERE e.turn_id=? AND e.seq=?""",
                (turn.turn_id, turn.last_seq),
            ).fetchone()
            if saved is None and shape == "activity":
                row = jobs.load(db, project_id, turn.turn_id)
                return visible_activity(db, project_id, jobs.view(row), row["engine_version"])
            if saved is None:
                return progress.page(
                    db, jobs.load(db, project_id, turn.turn_id), after, runtime=runtime
                )
            if shape == "activity":
                job = json.loads(saved["activity"])
                return visible_activity(db, project_id, job, 2)
            page = RunPage.model_validate_json(saved["progress"])
            progress.link_task(db, project_id, page)
            if page.chat_runtime and not progress.interaction_visible(
                db, runtime, project_id, turn.turn_id
            ):
                page.chat_runtime = page.chat_runtime.model_copy(
                    update={"plan": None, "pending": None, "effects": None}
                )
            # The event tail belongs to the receipt cursor, even if work advanced.
            if after:
                events = db.execute(
                    """SELECT seq,public_state AS state FROM activity_events WHERE run_id=?
                       AND seq>? AND seq<=? ORDER BY seq LIMIT 100""",
                    (turn.turn_id, after, page.last_seq),
                ).fetchall()
                from study_route.workflows import RunEvent

                page.events = [RunEvent(**dict(event)) for event in events]
                page.cursor = page.events[-1].seq if page.events else after
                page.has_more = page.cursor < page.last_seq
            return page

    @r.post("/runs/activity", status_code=202)
    def submit_run(project_id: str, body: jobs.Request) -> RunPage:
        turn = None
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            target = route(db, project_id, body)
            if target != "legacy":
                turn = runtime.admit_locked(
                    db, project_id, from_legacy(body, structured=target == "artifact")
                )
            else:
                existing = db.execute(
                    "SELECT 1 FROM activity_runs WHERE project_id=? AND request_id=?",
                    (project_id, body.request_id),
                ).fetchone()
                job = start_legacy(db, project_id, body)
                if existing is None:
                    jobs.enroll(db, job["id"])
                page = progress.page(db, jobs.load(db, project_id, job["id"]), 0)
        if turn is not None:
            return receipt_view(project_id, turn, "progress")
        if existing is None:
            dispatch(project_id, page)
        return page

    @r.get("/runs/activity/receipts/{request_id}", response_model_exclude_none=True)
    def chat_receipt(
        project_id: str,
        request_id: Annotated[str, Path(min_length=1, max_length=128)],
        response: Response,
    ) -> ChatReceipt:
        # Both engines register the submission before executing the activity. Read only this project.
        headers = {"Cache-Control": "no-store"}
        with closing(open_db()) as db:
            store.get_project(db, project_id)
            row = db.execute(
                """SELECT r.id,a.id AS task_id,a.current_turn_id FROM activity_runs r
                   LEFT JOIN agent_task_turns t ON t.turn_id=r.id
                   LEFT JOIN agent_tasks a ON a.id=t.task_id AND a.project_id=r.project_id
                   WHERE r.project_id=? AND r.request_id=? AND r.activity='chat'""",
                (project_id, request_id),
            ).fetchone()
        if row is None:
            raise HTTPException(404, "未找到这次聊天发送", headers=headers)
        response.headers.update(headers)
        return ChatReceipt(
            run_id=row["id"], task_id=row["task_id"], current_turn_id=row["current_turn_id"]
        )

    @r.get("/runs/activity/{run_id}")
    def read_run(project_id: str, run_id: str, after: int = Query(0, ge=0)) -> RunPage:
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return progress.page(db, jobs.load(db, project_id, run_id), after, runtime=runtime)

    @r.post("/runs/activity/{run_id}/cancel")
    def cancel_run(
        project_id: str,
        run_id: str,
        command_id: str | None = Query(None, min_length=1, max_length=128),
        after: int | None = Query(None, ge=0),
    ) -> RunPage:
        if pinned(project_id, run_id):
            turn = runtime.legacy_command(
                project_id, run_id, "cancel", terminal_ok=True, after=after, command_id=command_id
            )
            return receipt_view(project_id, turn, "progress")
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = jobs.load(db, project_id, run_id)
            if row["state"] not in {"completed", "failed", "canceled"}:
                jobs.transition(db, project_id, run_id, "cancel")
            return progress.page(db, jobs.load(db, project_id, run_id), 0)

    def authorize_continuation(row):
        if row["activity"] == "chat" and row["engine_version"] == 1:
            raise questions.SubmissionConflict("旧聊天不能继续，请新开对话")
        jobs.authorize(jobs.Request.model_validate_json(row["spec"]), enabled, providers)

    @r.post("/runs/activity/{run_id}/answer")
    def answer_run(project_id: str, run_id: str, body: jobs.ClarificationAnswer) -> RunPage:
        with closing(open_db()) as db:
            row = jobs.load(db, project_id, run_id)
            if row["engine_version"] != 2:
                authorize_continuation(row)
                raise questions.SubmissionConflict("没有待回答的澄清问题")
        runtime.legacy_command(project_id, run_id, "answer", after=body.after, answer=body.answer)
        return read_run(project_id, run_id, body.after)

    @r.post("/runs/activity/{run_id}/tool-response")
    def tool_response(project_id: str, run_id: str, body: ToolResponse) -> RunPage:
        turn = runtime.tool_response(project_id, run_id, body)
        return receipt_view(project_id, turn, "progress")

    @r.post("/runs/activity/{run_id}/{action}")
    def resume_run(
        project_id: str,
        run_id: str,
        action: Literal["retry", "confirm-proposal", "confirm"],
        after: int = Query(..., ge=0),
        artifact_revision: int | None = Query(None, ge=1),
        command_id: str | None = Query(None, min_length=1, max_length=128),
    ) -> RunPage:
        if pinned(project_id, run_id):
            turn = runtime.legacy_command(
                project_id,
                run_id,
                action,
                after=after,
                command_id=command_id,
                displayed_revision=artifact_revision,
            )
            return receipt_view(project_id, turn, "progress", after)
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = jobs.load(db, project_id, run_id)
            authorize_continuation(row)
            jobs.transition(db, project_id, run_id, action, expected=after)
            jobs.enroll(db, run_id)
            page = progress.page(db, jobs.load(db, project_id, run_id), after)
        dispatch(project_id, page)
        return page

    def visible_activity(db, project_id, job, engine, *, reason=None):
        if engine != 2 or job["activity"] != "chat":
            return job
        # A regeneration creates a new request. Preserve its source ceiling,
        # including an amendment, without returning history or expired grants.
        saved = chat_context.saved_constraints(db, project_id, job["id"])
        if saved and saved["materials_only"]:
            job["materials_only"] = True
        output = job["output"]
        show_trace = reason in ("unverified_evidence", "budget_exhausted")
        if not output and not show_trace:
            return job
        read = runtime.saved_visibility(
            db, project_id, job["id"], output.get("sources", []), output=output
        )
        if show_trace:
            job["reason"] = reason
            job["retrieval"] = chat_trace.process(
                db,
                project_id,
                job["id"],
                state=job["workflow_state"],
                visible=read.scope,
                gateway=gateway,
                engine=engine,
                reason=reason,
            )
        if output and not read.answer_visible:
            job["output"] = {
                "kind": "insufficient_evidence",
                "text": "本轮资料权限或版本已变更，原答复暂不可展示。",
                "sources": [],
            }
        return job

    @r.get("/activities")
    def activities(project_id: str):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            store.get_project(db, project_id)
            return [
                visible_activity(db, project_id, jobs.view(row), row["engine_version"])
                for row in db.execute(
                    "SELECT * FROM activity_runs WHERE project_id=? ORDER BY rowid DESC",
                    (project_id,),
                )
            ]

    @r.get("/activities/{run_id}")
    def read(project_id: str, run_id: str, revision: int | None = None):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            row = jobs.load(db, project_id, run_id)
            return visible_activity(
                db,
                project_id,
                editions.read(db, project_id, run_id, revision),
                row["engine_version"],
                reason=row["reason"],
            )

    @r.get("/activities/{run_id}/download")
    def download(project_id: str, run_id: str, request: Request, revision: int | None = None):
        from html import escape
        from urllib.parse import quote

        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            job = editions.read(db, project_id, run_id, revision)
            if (
                job["state"] != "completed"
                or job["workflow_state"] not in {"completed", "partial"}
                or job["activity"] not in {"book", "research"}
                or (job["activity"] == "book" and job["workflow_state"] != "completed")
            ):
                raise ValueError("教材或报告尚未成稿")
            out = job["output"]
            title = escape(out.get("outline", {}).get("title") or out.get("task") or job["prompt"])
            sections = []
            for part in out.get("chapters", out.get("sections", [])):
                citations = []
                for ref in part["sources"]:
                    url = f"{str(request.base_url).rstrip('/')}/api/projects/{quote(project_id, safe='')}/materials/{ref['material_id']}/versions/{ref['version']}/units/{ref['page']}/view?passage_id={ref['passage_id']}#p-{ref['passage_id']}"
                    citations.append(
                        f'<li><a href="{escape(url)}">{escape(ref["name"])} · {ref["page"]}</a> {escape(ref["quote"])} · {escape(ref["version"])}</li>'
                    )
                for ref in part.get("external_sources", []):
                    citations.append(
                        f'<li><a href="{escape(ref["url"])}">{escape(ref["title"])}</a> {escape(ref["quote"])}</li>'
                    )
                conflict = (
                    f"<p>来源冲突：{escape(part['conflict'])}</p>" if part.get("conflict") else ""
                )
                sections.append(
                    f"<section><h2>{escape(part['title'])}</h2><p>{escape(part['text'])}</p><p>{escape(part.get('gap', ''))}</p>{conflict}<ul>{''.join(citations)}</ul></section>"
                )
            page = f'<!doctype html><html lang="zh"><meta charset="utf-8"><title>{title}</title><style>body{{max-width:46em;margin:3em auto;font:1.1em/1.65 serif}}p{{white-space:pre-wrap}}li{{overflow-wrap:anywhere}}@media print{{section{{break-before:page}}}}</style><h1>{title}</h1>{"".join(sections)}</html>'
            return Response(
                page,
                media_type="text/html",
                headers={
                    "Content-Disposition": f'attachment; filename="{job["activity"]}-v{job["revision"]}.html"'
                },
            )

    @r.post("/activities/{run_id}/edits/preview")
    def preview(project_id: str, run_id: str, body: editions.Edit, revision: int | None = None):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return editions.preview(db, project_id, run_id, body, revision)

    @r.post("/activities/{run_id}/edits/apply")
    def apply(project_id: str, run_id: str, body: editions.Proposal):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return editions.apply(db, project_id, run_id, proposal=body, publisher=runtime)

    @r.post("/activities/{run_id}/edits/undo")
    def undo(project_id: str, run_id: str, revision: int):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return editions.apply(db, project_id, run_id, undo_revision=revision, publisher=runtime)

    @r.get("/activities/{run_id}/events")
    def events(project_id: str, run_id: str, after: int = Query(0, ge=0)):
        with closing(open_db()) as db:
            jobs.load(db, project_id, run_id)
            return [
                dict(row)
                for row in db.execute(
                    "SELECT seq,state,occurred_at FROM activity_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT 100",
                    (run_id, after),
                )
            ]

    @r.post("/activities/{run_id}/advance")
    def advance(project_id: str, run_id: str, after: int | None = Query(None, ge=0)):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            job = jobs.load(db, project_id, run_id)
            if job["engine_version"] == 2 and (
                job["activity"] == "chat"
                or db.execute(
                    "SELECT 1 FROM activity_input_pins WHERE run_id=?", (run_id,)
                ).fetchone()
            ):
                # A manual V1 client polling its next step observes the owned worker.
                return visible_activity(db, project_id, editions.read(db, project_id, run_id), 2)
        result = jobs.advance(
            open_db, tutor, enabled, project_id, run_id, after, providers, renderer
        )
        with closing(open_db()) as db:
            db.execute("BEGIN")
            return visible_activity(
                db, project_id, result, jobs.load(db, project_id, run_id)["engine_version"]
            )

    @r.post("/activities/{run_id}/display")
    def display(project_id: str, run_id: str, body: Display):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = jobs.load(db, project_id, run_id)
            spec = json.loads(row["spec"])
            viewed = visible_activity(
                db,
                project_id,
                editions.read(db, project_id, run_id, body.revision),
                row["engine_version"],
            )
            output = viewed["output"]
            parts = output.get(
                "steps", output.get("nodes", output.get("lines", output.get("chapters", [])))
            )
            if row["activity"] == "chat" and output.get("kind") == "answer":
                parts = [output]
            if not spec.get("objective_id") or body.index >= len(parts):
                raise ValueError("活动没有关联这道题的可展示步骤")
            part = parts[body.index]
            if row["activity"] == "book" and part.get("gap"):
                raise ValueError("本章尚未生成可展示的内容")
            session = spec.get("session_id") or project_id
            if (
                body.open_id
                or row["activity"] == "chat"
                or (row["activity"] == "book" and not spec.get("question_id"))
            ):
                session = body.session_id or session
            question_id = spec.get("question_id")
            if body.open_id:
                identity = store.encode(
                    ["open", run_id, body.index, viewed["revision"], session, body.open_id]
                )
                if question_id and not questions.practice_card(
                    db, spec["objective_id"], question_id
                ):
                    current = questions.active_study_card(
                        db, store.get_project(db, project_id), spec["objective_id"]
                    )
                    if not current or current["question_id"] != question_id:
                        # The original question is over. Attribute this opening by its sources.
                        question_id = None
            else:
                # Old clients replay the stable first-opening receipt for this edition.
                identity = run_id + "." + str(body.index)
                if session != (spec.get("session_id") or project_id):
                    identity = store.encode([run_id, body.index, session])
                if viewed["revision"] > 1:
                    identity = store.encode([identity, "revision", viewed["revision"]])
            lid = uuid5(NAMESPACE_URL, identity).hex
            db.execute(
                """INSERT INTO learning_lessons(id,project_id,objective_id,session_id,question_id,body)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                (
                    lid,
                    project_id,
                    spec["objective_id"],
                    session,
                    question_id,
                    store.encode(part | {"explicit_hint": bool(question_id)}),
                ),
            )
            lessons.display(db, project_id, lid, body.delivery)
            return {"id": lid, "delivery": body.delivery}

    @r.get("/activities/{run_id}/file")
    def artifact(project_id: str, run_id: str, revision: int | None = None):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            jobs.load(db, project_id, run_id)
            item = db.execute(
                "SELECT mime,content FROM activity_files WHERE run_id=?", (run_id,)
            ).fetchone()
            if revision is not None and revision != editions.latest(db, run_id):
                item = db.execute(
                    "SELECT f.mime,e.content FROM artifact_editions e JOIN activity_files f ON f.run_id=e.run_id WHERE e.run_id=? AND e.revision=?",
                    (run_id, revision),
                ).fetchone()
            if item is None:
                raise KeyError("活动文件尚未生成")
            return Response(content=item["content"], media_type=item["mime"])

    @r.post("/activities/{run_id}/cancel")
    def cancel(
        project_id: str,
        run_id: str,
        command_id: str | None = Query(None, min_length=1, max_length=128),
        after: int | None = Query(None, ge=0),
    ):
        if pinned(project_id, run_id):
            turn = runtime.legacy_command(
                project_id, run_id, "cancel", after=after, command_id=command_id
            )
            if turn.artifact is not None:
                return receipt_view(project_id, turn, "activity")
            with closing(open_db()) as db:
                db.execute("BEGIN")
                row = jobs.load(db, project_id, run_id)
                return visible_activity(db, project_id, jobs.view(row), row["engine_version"])
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            result = jobs.transition(db, project_id, run_id, "cancel")
            return visible_activity(db, project_id, result, 1)

    def confirm_book(
        project_id: str,
        run_id: str,
        action: str,
        after: int | None,
        command_id: str | None,
        artifact_revision: int | None,
    ) -> dict:
        if pinned(project_id, run_id):
            turn = runtime.legacy_command(
                project_id,
                run_id,
                action,
                after=after,
                command_id=command_id,
                displayed_revision=artifact_revision,
            )
            return receipt_view(project_id, turn, "activity")
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            result = jobs.transition(db, project_id, run_id, action, expected=after)
            row = jobs.load(db, project_id, run_id)
            page = progress.page(db, row, 0) if row["automatic"] else None
        if page:
            dispatch(project_id, page)
        return result

    @r.post("/activities/{run_id}/confirm-proposal")
    def confirm_proposal(
        project_id: str,
        run_id: str,
        after: int | None = Query(None, ge=0),
        artifact_revision: int | None = Query(None, ge=1),
        command_id: str | None = Query(None, min_length=1, max_length=128),
    ):
        return confirm_book(
            project_id, run_id, "confirm-proposal", after, command_id, artifact_revision
        )

    @r.post("/activities/{run_id}/confirm")
    def confirm(
        project_id: str,
        run_id: str,
        after: int | None = Query(None, ge=0),
        artifact_revision: int | None = Query(None, ge=1),
        command_id: str | None = Query(None, min_length=1, max_length=128),
    ):
        return confirm_book(project_id, run_id, "confirm", after, command_id, artifact_revision)

    r.include_router(task_routes(open_db, runtime))
    r.include_router(history_routes(open_db, gateway, enabled, tutor, runtime))
    return r
