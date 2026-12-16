"""Run the existing two confirmations and chapter compiler against versioned artifacts."""

import json

from study_route.materials import library
from study_route.runtime import gateway
from study_route.runtime.contracts import Conflict, Denied
from study_route.runtime.native import Publication

from . import book, jobs
from .durable import RetryActivity


class BookActivity(RetryActivity):
    name = "book"
    names = ("book_outline", "book_chapter")
    commands = frozenset({"confirm-proposal", "confirm", "retry-partial"})
    pending_key = "chapter_retries"
    retry_indices = staticmethod(book.retry_indices)

    def inputs(self, db, pid, req, editions, artifact):
        if "outline" in artifact:
            title = artifact["outline"]["chapters"][book.next_index(artifact)]
            sources = library.search(db, pid, req.material_ids, title, limit=8, editions=editions)
            if sources:
                return sources, jobs.attachment_text(db, pid, req)
        sources, attachments = super().inputs(db, pid, req, editions, artifact)
        return sources[:8] if "outline" in artifact else sources, attachments

    def prepare_command(self, db, row, command):
        if command.action == "retry-partial":
            return super().prepare_command(db, row, command)
        artifact = json.loads(row["artifact"])
        expected = "confirm" if "outline" in artifact else "confirm-proposal"
        if (
            row["phase"] != "waiting_input"
            or "proposal" not in artifact
            or expected != command.action
        ):
            raise Conflict("确认与当前教材阶段不符")
        run = jobs.load(db, row["project_id"], row["id"])
        try:
            self.authorize(
                db,
                row["project_id"],
                jobs.Request.model_validate_json(run["spec"]),
                json.loads(run["editions"]),
            )
        except gateway.Failure as exc:
            raise Denied("教材来源或外发授权已改变") from exc

    def step(self, author, context, artifact, sources, req, stages):
        phase, output = book.step(author, context, artifact, sources)
        if phase == "awaiting_confirmation":
            outline = "outline" in output
            return Publication(
                "waiting_input",
                output,
                "confirm_outline" if outline else "confirm_proposal",
                ("confirm",) if outline else ("confirm-proposal",),
            )
        if phase == "completed" and book.retry_indices(output):
            state = "partial" if any(c["text"] for c in output["chapters"]) else "failed"
            return Publication("completed", output, "chapter_gap", ("retry-partial",), state)
        return Publication(phase, output)
