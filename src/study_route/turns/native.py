"""Evaluate and commit a formal teaching result under the shared worker fence."""

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

from study_route.agent.model import ModelUnavailable
from study_route.agent.routing import RoutedModel
from study_route.agent.runtime import (
    INVALID_ANSWER_EXCERPT,
    INVALID_SUGGESTION,
    OpenAICompatibleModel,
    TeachingPolicy,
)
from study_route.materials.quotes import source_reference
from study_route.runtime import ledger
from study_route.runtime.native import Execution, NativeCapability, NativeResult, Ownership

from . import questions, runs, service, store
from .basis import read_frozen_sources
from .context import TurnContext, input_digest
from .evaluation import evaluate
from .practice import grade_frozen, practice_basis
from .projection import usage
from .transport import MAX_MODEL_SENDS, StageTransport


def card_row(db, turn):
    row = db.execute(
        "SELECT * FROM study_questions WHERE objective_id=? AND id=?",
        (turn["objective_id"], turn["question_id"]),
    ).fetchone()
    return dict(row) if row else None


@dataclass(frozen=True)
class TeachingResult(NativeResult):
    result: dict | None = None
    reason: str | None = None
    invalid_step: str | None = None


def read_input(db, pid, tid):
    turn = runs.load(db, pid, tid)
    pin = db.execute("SELECT * FROM study_execution WHERE turn_id=?", (tid,)).fetchone()
    return turn, pin, json.loads(pin["frozen"])


def require_basis(db, turn, frozen):
    if input_digest(db, turn) != frozen["turn_digest"]:
        raise runs.MaterialChanged
    runs.require_editions(db, turn)
    objective = questions.objective_for(
        db, store.get_project(db, turn["project_id"]), turn["objective_id"]
    )
    if objective["goal"] != frozen["goal"] or card_row(db, turn) != frozen["card"]:
        raise runs.MaterialChanged
    selected = json.loads(turn["material_ids"])
    if "course_passage_id" in frozen:
        current = service.course_passage(db, turn, selected)
        if not current or current["id"] != frozen["course_passage_id"]:
            raise runs.MaterialChanged
    for p in frozen.get("context", {}).get("passages", []):
        refs = [source_reference(p) | {"quote": p["text"]}]
        if not read_frozen_sources(db, turn["project_id"], selected, refs):
            raise runs.MaterialChanged
    if "practice" not in frozen:
        previous = questions.latest_completed(db, turn["project_id"], objective)
        if (previous["id"] if previous else None) != turn["in_reply_to"]:
            raise runs.MaterialChanged
    if (
        "practice" in frozen
        and practice_basis(db, turn, frozen["card"], selected) != frozen["practice"]
    ):
        raise runs.MaterialChanged


class StudyCapability(NativeCapability[TeachingResult]):
    result_type = TeachingResult

    def __init__(self, model, permits):
        self.model = model.client("study") if isinstance(model, RoutedModel) else model
        self.permits = permits

    @property
    def route(self):
        if isinstance(self.model, OpenAICompatibleModel) and self.model.configured:
            return self.model.teaching_route
        return "unconfigured"

    def supports_route(self, route):
        if route in {"local", self.route}:
            return True
        return (
            isinstance(self.model, OpenAICompatibleModel)
            and self.model.configured
            and self.model.teaching_policy_for(route) is not None
        )

    def guard(self, db, execution, *, egress):
        execution.require_owner(db)
        turn, pin, frozen = read_input(db, execution.project_id, execution.turn_id)
        require_basis(db, turn, frozen)
        if not self.supports_route(pin["route_id"]):
            raise ModelUnavailable("教学路由已改变", reason="scope_changed")
        if egress and (
            not frozen["outbound_permitted"]
            or not self.permits(execution.project_id, json.loads(turn["run_editions"]))
        ):
            raise ModelUnavailable("教学外发授权已撤回", reason="egress_denied")
        return turn, pin, frozen

    def execute(self, execution: Execution):
        try:
            with closing(execution.open_db()) as db:
                db.execute("BEGIN")
                turn, pin, frozen = self.guard(db, execution, egress=False)
                # An older worker may have already prepared or saved the suggestion.
                resume_suggestion = (
                    execution.generation > 1
                    and ledger.call(db, execution.turn_id, "teaching_suggestion.1") is not None
                )
            if "practice" in frozen:
                result = grade_frozen(turn, frozen["card"], frozen["practice"])
            else:
                policy = (
                    self.model.teaching_policy_for(pin["route_id"])
                    if isinstance(self.model, OpenAICompatibleModel)
                    else None
                ) or TeachingPolicy()
                transport = StageTransport(execution, pin, self.guard, policy.suggestion_tokens)

                def ask(**kwargs):
                    if not isinstance(self.model, OpenAICompatibleModel):
                        raise ModelUnavailable("缺少可核对的教学模型", reason="model_configuration")
                    return OpenAICompatibleModel.reply(
                        self.model,
                        **kwargs,
                        stage_transport=transport,
                        teaching_policy=policy,
                        resume_suggestion=resume_suggestion,
                    )

                try:
                    result = evaluate(turn, frozen["goal"], TurnContext(**frozen["context"]), ask)
                except ModelUnavailable as exc:
                    if (
                        exc.reason in {INVALID_ANSWER_EXCERPT, INVALID_SUGGESTION}
                        and transport.suggestion
                    ):
                        return TeachingResult(
                            reason="invalid_output", invalid_step=transport.suggestion
                        )
                    raise
            return TeachingResult(result | frozen["provenance"])
        except runs.MaterialChanged:
            return TeachingResult(reason="material_changed")
        except ModelUnavailable as exc:
            reason = (
                exc.reason
                if exc.reason
                in {
                    "egress_denied",
                    "scope_changed",
                    "budget_exhausted",
                    "dispatch_not_started",
                    "model_output_invalid",
                    "model_configuration",
                }
                else "invalid_output"
            )
            return TeachingResult(reason=reason)

    def commit(self, db: sqlite3.Connection, execution: Ownership, outcome: TeachingResult):
        if outcome.invalid_step:
            execution.require_owner(db)
            changed = db.execute(
                """UPDATE runtime_calls SET state='failed'
                 WHERE turn_id=? AND step=? AND state='completed'""",
                (execution.turn_id, outcome.invalid_step),
            )
            if changed.rowcount and ledger.spent(db, execution.turn_id)[1] < MAX_MODEL_SENDS:
                return "failed", "suggestion_invalid"
        if outcome.reason:
            return "failed", outcome.reason
        try:
            sent = ledger.spent(db, execution.turn_id)[1] > 0
            turn, _, _ = self.guard(db, execution, egress=sent)
        except runs.MaterialChanged:
            return "failed", "material_changed"
        except ModelUnavailable as exc:
            return "failed", exc.reason
        result = outcome.result | {"usage": usage(db, turn["id"])}
        execution.require_owner(db)
        db.execute(
            "UPDATE study_turns SET state='completed',result=? WHERE id=? AND engine_version=2",
            (store.encode(result), turn["id"]),
        )
        if result.get("next_action") == "verify_in_new_situation":
            questions.publish(db, turn["objective_id"], turn["id"], result["transfer_prompt"])
        execution.require_owner(db)
        return "completed", None


def retry(db, runtime, cap, pid, tid, after):
    from study_route.runtime import store as runtime_store
    from study_route.runtime.contracts import Stop

    row = runtime_store.load(db, pid, tid)
    if row["last_seq"] != after or "retry" not in runtime_store.actions(row):
        raise questions.SubmissionConflict("这次执行不允许重试")
    turn, pin, frozen = read_input(db, pid, tid)
    if not cap.supports_route(pin["route_id"]) or not cap.permits(
        pid, json.loads(turn["run_editions"])
    ):
        raise questions.SubmissionConflict("教学路由或授权已改变")
    try:
        require_basis(db, turn, frozen)
    except runs.MaterialChanged:
        raise questions.SubmissionConflict("材料或题目已改变") from None
    if runs.project_busy(db, pid, time.time()):
        raise service.TurnBusy("项目正在处理另一份作答")
    later = db.execute(
        """SELECT 1 FROM study_turns WHERE project_id=? AND objective_id IS ?
        AND seq>? AND question_id IS ? LIMIT 1""",
        (pid, turn["objective_id"], turn["seq"], turn["question_id"]),
    ).fetchone()
    if later:
        raise questions.SubmissionConflict("已有后续作答")
    runtime.apply_native_command(
        db,
        row,
        Stop(action="retry", command_id=f"retry-{after}", expected_revision=row["revision"]),
    )


def cancel(db, runtime, pid, tid):
    from study_route.runtime import store as runtime_store
    from study_route.runtime.contracts import Stop

    row = runtime_store.load(db, pid, tid)
    if row["phase"] != "canceled":
        runtime.apply_native_command(
            db, row, Stop(action="cancel", command_id="cancel", expected_revision=row["revision"])
        )
