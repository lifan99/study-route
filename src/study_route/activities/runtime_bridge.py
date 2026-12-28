"""Project the new engine into the old activity records in the turn owner's transaction."""

import json
import sqlite3
import time

from study_route.runtime import interactions, tasks
from study_route.runtime.contracts import ActivitySubmission, Denied, Submission
from study_route.workflows import EVIDENCE_GAPS

from . import chat_context, learning_handoff
from .jobs import Request


def from_legacy(req: Request, *, structured: bool = False) -> Submission | ActivitySubmission:
    """Translate only the tool grant representable by a pinned material selection."""
    if structured:
        if req.source or req.parent_run_id or req.import_id or req.reasoning_effort:
            raise Denied("本活动未授权会话上下文")
        return ActivitySubmission(
            capability=req.activity,
            submission_id=req.request_id,
            prompt=req.prompt,
            session_id=req.session_id,
            objective_id=req.objective_id,
            question_id=req.question_id,
            editions=req.editions,
            material_ids=req.material_ids,
            tools=req.tools,
            attachment_ids=req.attachment_ids,
        )
    if req.activity == "chat":
        if set(req.tools) - {"materials", "web"} or (
            "web" in req.tools and req.web_requested is False
        ):
            raise Denied("本轮工具与网页许可不符")
        if req.material_ids and "materials" not in req.tools:
            raise Denied("本轮未授权检索资料")
        return Submission(
            capability="chat",
            submission_id=req.request_id,
            materials_requested="materials" in req.tools,
            attachment_ids=req.attachment_ids,
            import_id=req.import_id,
            web_requested=True if "web" in req.tools else req.web_requested,
            auto_summary=req.auto_summary,
            materials_only=req.materials_only,
            include_parent_question=req.include_parent_question,
            memory=req.memory,
            limits=req.limits,
            selection=req.selection,
            recipient_revision=req.recipient_revision,
            **req.model_dump(
                include={
                    "prompt",
                    "editions",
                    "material_ids",
                    "session_id",
                    "parent_run_id",
                    "objective_id",
                    "question_id",
                    "source",
                    "reasoning_effort",
                }
            ),
        )
    if any(
        (
            req.tools != (["materials"] if req.material_ids else []),
            req.session_id,
            req.source,
            req.import_id,
            req.parent_run_id,
            req.attachment_ids,
            req.objective_id,
            req.question_id,
        )
    ):
        raise Denied("本执行入口未授权所请求的工具或上下文")
    return Submission(
        capability=req.activity,
        submission_id=req.request_id,
        prompt=req.prompt,
        material_ids=req.material_ids,
        editions=req.editions,
    )


class ActivityProjection:
    source_constraints = staticmethod(chat_context.regrant_constraints)

    def __init__(self, *, web_route: str | None = None, chat_gateway=None):
        self.chat_gateway = chat_gateway
        self.web_route = web_route

    def prior(
        self, db: sqlite3.Connection, project_id: str, submission_id: str
    ) -> sqlite3.Row | None:
        if db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone() is None:
            raise KeyError("找不到本项目")
        return db.execute(
            """SELECT turn_id,engine_version FROM turn_run_aliases
            WHERE project_id=? AND kind='activity' AND submission_id=?""",
            (project_id, submission_id),
        ).fetchone()

    def reserve(
        self,
        db: sqlite3.Connection,
        project_id: str,
        turn_id: str,
        submission: Submission,
        editions: dict[str, str],
    ) -> None:
        spec = Request(
            activity=submission.capability,
            request_id=submission.submission_id,
            prompt=submission.prompt,
            attachment_ids=submission.attachment_ids,
            import_id=submission.import_id,
            web_requested=submission.web_requested,
            **(
                {
                    "memory": submission.memory,
                    "materials_only": submission.materials_only,
                    "include_parent_question": submission.include_parent_question,
                }
                if submission.capability == "chat"
                else {}
            ),
            tools=(
                ["materials"]
                if submission.material_ids
                or (submission.capability == "chat" and submission.materials_requested)
                else []
            )
            + (["web"] if submission.web_requested else []),
            session_id=submission.session_id,
            parent_run_id=submission.parent_run_id,
            objective_id=submission.objective_id,
            question_id=submission.question_id,
            reasoning_effort=submission.reasoning_effort,
            source=submission.source.model_dump() if submission.source else None,
            material_ids=submission.material_ids,
            editions=submission.editions,
        )
        if submission.capability == "chat":
            spec = chat_context.bind_goal(db, project_id, spec)
        db.execute(
            """INSERT INTO activity_runs(id,project_id,request_id,activity,spec,editions,state,engine_version)
                      VALUES(?,?,?,?,?,?,'queued',2)""",
            (
                turn_id,
                project_id,
                submission.submission_id,
                submission.capability,
                spec.model_dump_json(),
                json.dumps(editions),
            ),
        )

        if submission.capability == "chat":
            chat_context.freeze(
                db,
                project_id,
                turn_id,
                submission,
                spec,
                editions,
                web_route=self.web_route,
                gateway=self.chat_gateway,
                defer_history=tasks.is_task_turn(db, turn_id),
            )

    def continue_chat(self, db, tid, successor, editions=None):
        """Carry the grant forward. A new edition may invalidate prior chat quotes."""
        updated = json.dumps(editions) if editions is not None else None
        db.execute(
            """INSERT INTO activity_runs(id,project_id,request_id,activity,spec,editions,state,engine_version)
               SELECT ?,project_id,?,activity,json_set(spec,'$.request_id',?),coalesce(?,editions),'queued',2
               FROM activity_runs WHERE id=?""",
            (successor, successor, successor, updated, tid),
        )
        db.execute(
            """INSERT INTO runtime_chat_context
               SELECT ?,CASE WHEN ? IS NULL THEN parent END,memory,epoch,
               json_set(CASE WHEN ? IS NULL THEN context ELSE
                 json_set(json_remove(context,'$.history_binding','$.quote_owners'),
                          '$.editions',json(?),'$.library_pin.editions',json(?),
                          '$.history',json_array(),'$.history_ids',json_array(),'$.previous_quotes',json_array())
               END,'$.tool_scope.tid',?)
               FROM runtime_chat_context WHERE turn_id=?""",
            (successor, updated, updated, updated, updated, successor, tid),
        )
        db.execute(
            "INSERT INTO chat_epochs SELECT ?,epoch FROM chat_epochs WHERE run_id=?",
            (successor, tid),
        )

    def record_operation(self, db, row):
        from . import editions, jobs, progress

        run = jobs.load(db, row["project_id"], row["id"])
        page = progress.page(db, run, 0)
        activity = {}
        if row["capability"] == "chat":
            previous = db.execute(
                """SELECT e.legacy_seq,json_type(c.checkpoint,'$.handoff') AS handoff
                   FROM runtime_events e LEFT JOIN runtime_waits w USING(turn_id,wait_id)
                   LEFT JOIN runtime_calls c ON c.turn_id=e.turn_id AND c.step=w.step
                   WHERE e.turn_id=? AND e.phase='waiting_input' ORDER BY e.seq DESC LIMIT 1""",
                (row["id"],),
            ).fetchone()
            # Local handoff selectors stay in the wait receipt. Ordinary chat
            # clarifications can enter later model history, including across turns.
            if (
                previous
                and not previous["handoff"]
                and (pair := interactions.clarification(db, row["id"], previous[0]))
            ):
                db.execute(
                    "INSERT INTO chat_clarifications VALUES(?,?,?,?)",
                    (row["id"], previous[0], *pair),
                )
            page.chat_runtime = progress.chat_status(db, row, visible=True)
        else:
            activity = editions.read(db, row["project_id"], row["id"])
        db.execute(
            "INSERT INTO activity_operation_views VALUES(?,?,?,?)",
            (
                row["id"],
                progress.last_seq(db, row["id"]),
                page.model_dump_json(),
                json.dumps(activity, ensure_ascii=False),
            ),
        )

    def publish(self, db: sqlite3.Connection, row: sqlite3.Row) -> int:
        """Publish the domain edition and old cursor in the same transaction as the result."""
        if row["artifact"] is not None:
            return publish_artifact(db, row)
        phase, reason = row["phase"], row["reason"]
        if (
            row["capability"] == "chat"
            and phase == "running"
            and row["generation"] == 1
            and tasks.is_task_turn(db, row["id"])
            and not db.execute(
                "SELECT 1 FROM agent_task_segments WHERE turn_id=?", (row["id"],)
            ).fetchone()
        ):
            chat_context.bind_history(db, row["project_id"], row["id"], self.chat_gateway)
        text, question = row["result"], row["question"]
        state = {"waiting_input": "awaiting_answer", "reconciliation_required": "interrupted"}.get(
            phase, phase
        )
        public = "waiting" if phase == "waiting_input" else state
        output = {}
        if text is not None:
            kind = (
                "insufficient_evidence"
                if row["capability"] == "chat" and reason in EVIDENCE_GAPS
                else "answer"
            )
            output = {"kind": kind, "text": text, "sources": json.loads(row["sources"])}
            if external := json.loads(row["external_sources"]):
                output["external_sources"] = external
            if files := json.loads(row["file_sources"]):
                output["file_sources"] = files
            if phase == "completed" and reason == "learning_proposal":
                # Questions and other tools may precede the actual learning proposal.
                plan = json.loads(
                    db.execute(
                        """SELECT checkpoint FROM runtime_calls
                    WHERE turn_id=? AND step GLOB 'plan.*' AND state='completed'
                    ORDER BY rowid DESC LIMIT 1""",
                        (row["id"],),
                    ).fetchone()[0]
                )
                card = learning_handoff.propose(
                    db, row["project_id"], (row["prompt"], row["answer"] or ""), plan["learning"]
                )
                if card:
                    output["learning_handoff"] = card
                else:
                    output["text"] = (
                        "请指定已有路径中一个尚未签题的知识点，开始新一轮学习。"
                        if plan["learning"]["mode"] == "new"
                        else "请指定要继续的已有路径、知识点或待答会话，再试一次。"
                    )
        elif question is not None:
            output = {"kind": "clarification", "text": question}
        if row["capability"] == "chat" and phase == "queued" and row["answer"] is not None:
            # Keep the accepted clarification in the same historical projection used
            # by V1. Subsequent replays cannot create another answer for that wait.
            previous = db.execute(
                """SELECT seq FROM activity_events WHERE run_id=? AND state='awaiting_answer' ORDER BY seq DESC LIMIT 1""",
                (row["id"],),
            ).fetchone()
            if previous:
                prior = db.execute(
                    "SELECT output FROM activity_runs WHERE id=?", (row["id"],)
                ).fetchone()
                prior_output = json.loads(prior[0])
                if prior_output.get("kind") == "clarification":
                    db.execute(
                        "INSERT OR IGNORE INTO chat_clarifications VALUES(?,?,?,?)",
                        (row["id"], previous[0], prior_output["text"], row["answer"]),
                    )
        encoded = json.dumps(output, ensure_ascii=False)
        db.execute(
            "UPDATE activity_runs SET state=?,reason=?,output=? WHERE id=? AND engine_version=2",
            (state, reason, encoded, row["id"]),
        )
        if phase == "completed":
            db.execute(
                "INSERT INTO artifact_editions(run_id,revision,output) VALUES(?,1,?)",
                (row["id"], encoded),
            )
        return db.execute(
            """INSERT INTO activity_events(run_id,seq,state,occurred_at,public_state)
            SELECT ?,coalesce(max(seq),0)+1,?,?,? FROM activity_events WHERE run_id=? RETURNING seq""",
            (row["id"], state, time.time(), public, row["id"]),
        ).fetchone()[0]


def publish_artifact(db, row):
    """A structured domain result survives queue, claim, cancellation and reopening."""
    from . import jobs, progress

    phase = row["phase"]
    state = {
        "waiting_input": "awaiting_confirmation",
        "reconciliation_required": "interrupted",
    }.get(phase, phase)
    rid = row["id"]
    revision = row["artifact_revision"]
    # The domain creates a new edition only when it commits a result. Commands
    # and recovery events keep the latest human-edited compatibility projection.
    if (
        revision
        and not db.execute(
            "SELECT 1 FROM artifact_editions WHERE run_id=? AND revision=?", (rid, revision)
        ).fetchone()
    ):
        db.execute(
            "INSERT INTO artifact_editions(run_id,revision,output) VALUES(?,?,?)",
            (rid, revision, row["artifact"]),
        )
        db.execute("UPDATE activity_runs SET output=? WHERE id=?", (row["artifact"], rid))
    public_state = row["artifact_state"] if phase in {"failed", "completed"} else None
    db.execute(
        "UPDATE activity_runs SET state=?,reason=?,projected_state=? WHERE id=?",
        (state, row["reason"], public_state, rid),
    )
    run = jobs.load(db, row["project_id"], rid)
    public, _ = progress.state(run, json.loads(run["output"]))
    if revision:
        db.execute(
            "INSERT OR IGNORE INTO activity_edition_states(run_id,revision,state,public_state) VALUES(?,?,?,?)",
            (rid, revision, state, public),
        )
    jobs.event(db, rid, state, public)
    return progress.last_seq(db, rid)
