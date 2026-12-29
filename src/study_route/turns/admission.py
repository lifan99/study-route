"""Freeze a formal submission in the same write transaction as its runtime job."""

import json
from dataclasses import asdict
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from study_route.runtime.service import TurnService

from . import questions, runs, service, store
from .context import digest, input_digest, prepare_context
from .native import StudyCapability, card_row
from .practice import practice_basis


class Submission(BaseModel):
    editions: dict[str, str] | None = Field(default=None, max_length=32)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    path_id: str | None = Field(default=None, min_length=1, max_length=128)
    question_id: str | None = Field(default=None, min_length=1, max_length=128)
    objective_id: str | None = Field(default=None, min_length=1, max_length=128)
    model_config = ConfigDict(extra="forbid")
    in_reply_to: str | None = Field(default=None, max_length=128)
    submission_id: str = Field(min_length=1, max_length=128)
    answer: str = Field(min_length=1, max_length=4096, pattern=r"\S")
    material_ids: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(max_length=32)


def identity(body):
    fields = body.model_dump()
    fields["material_ids"] = sorted(set(fields["material_ids"]))
    fields["reply_specified"] = "in_reply_to" in body.model_fields_set
    return "1:" + digest(fields)


def admit(
    db,
    runtime: TurnService,
    capability: StudyCapability,
    enabled: bool,
    pid: str,
    body: Submission,
    *,
    replay: bool,
):
    prior = db.execute(
        "SELECT id,engine_version FROM study_turns WHERE project_id=? AND submission_id=?",
        (pid, body.submission_id),
    ).fetchone()
    fields = body.model_dump(exclude_unset=True)
    if prior and prior["engine_version"] == 2:
        saved = db.execute(
            "SELECT identity FROM study_execution WHERE turn_id=?", (prior["id"],)
        ).fetchone()
        if saved["identity"] != identity(body):
            raise questions.SubmissionConflict("同一提交编号的作答上下文已改变")
        return prior["id"], None, 2
    if prior or not enabled:
        tid, owner = service.reserve(db, pid, **fields, replay=replay)
        return tid, owner, 1
    tid, _ = service.reserve(db, pid, **fields, replay=True, native=True)
    db.execute("UPDATE study_turns SET engine_version=2 WHERE id=?", (tid,))
    turn = runs.load(db, pid, tid)
    objective = questions.objective_for(db, store.get_project(db, pid), turn["objective_id"])
    card = card_row(db, turn)
    frozen = {
        "turn_digest": input_digest(db, turn),
        "goal": objective["goal"],
        "card": card,
        "provenance": {"retrieved": [], "model_context": None},
    }
    selected = json.loads(turn["material_ids"])
    route = "local"
    if card and card["purpose"] == "practice":
        frozen["practice"] = practice_basis(db, turn, card, selected)
    else:
        # Only V2 checks per-material model permission, including after a lexical miss.
        preferred = service.course_passage(db, turn, selected)
        ctx = prepare_context(
            db, turn, objective["goal"], selected, frozen["provenance"], preferred=preferred
        )
        if preferred and preferred in ctx.passages:
            frozen["course_passage_id"] = preferred["id"]
        frozen["context"] = asdict(ctx)
        if ctx.question_in_scope and ctx.passages:
            route = capability.route
    frozen["outbound_permitted"] = route == "local" or capability.permits(
        pid, json.loads(turn["run_editions"])
    )
    db.execute(
        "INSERT INTO study_execution VALUES(?,?,?,?)",
        (tid, identity(body), store.encode(frozen), route),
    )
    runtime.enqueue_native(db, pid, tid, "study", route)
    return tid, None, 2
