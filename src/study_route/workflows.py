"""Shared public progress projection. Domain services own state and commit events."""

from collections.abc import Iterable, Mapping
from typing import Literal

from pydantic import BaseModel, model_serializer

from study_route.runtime.contracts import Action, Phase, PlanProgress, WaitCard
from study_route.turns.questions import SubmissionConflict

RunKind = Literal["study", "activity"]
RunState = Literal[
    "queued", "running", "waiting", "completed", "partial", "failed", "canceled", "interrupted"
]
EVIDENCE_GAPS = frozenset(
    {
        "missing_evidence",
        "unverified_evidence",
        "web_search_not_allowed",
        "web_search_revoked",
        "web_search_unavailable",
        "web_search_empty",
    }
)
PUBLIC_REASONS = {
    *EVIDENCE_GAPS,
    "waiting_model",
    "awaiting_confirmation",
    "confirm_proposal",
    "confirm_outline",
    "clarification_required",
    "tool_input_required",
    "interrupted",
    "worker_lost",
    "model_unavailable",
    "invalid_output",
    "budget_exhausted",
    "conditions_unresolved",
    "partial",
    "continued",
    "source_gap",
    "chapter_gap",
    "canceled",
    "material_changed",
    "scope_changed",
    "execution_failed",
    "external_result_unknown",
    "capability_changed",
    "invalid_model_reply",
    "model_disabled",
    "model_configuration",
    "suggestion_invalid",
    "dispatch_not_started",
    "model_output_truncated",
    "model_output_invalid",
    "model_refused",
    "model_request_rejected",
    "model_dispatch_unverified",
    "gateway_failed",
    "egress_denied",
    "model_input_invalid",
    "uncited_answer",
    "processing_failed",
    "failed",
}


class RunEvent(BaseModel):
    seq: int
    state: RunState


class ChatRuntimeStatus(BaseModel):
    phase: Phase
    allowed_actions: list[Action]
    plan: PlanProgress | None = None
    pending: WaitCard | None = None
    effects: list[dict] | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        return {k: v for k, v in handler(self).items() if v is not None}


class TaskView(BaseModel):
    task_id: str
    revision: int
    goal_revision: int
    original_turn_id: str
    goal: str | None = None
    current_turn_id: str
    state: str
    reason: str | None
    pause_reason: str | None
    active: bool
    position: int | None
    plan: list[dict]
    progress: list[dict]
    results: list[dict]
    missing: list[str]
    budget: dict
    scope_diff: list[str]
    scope_digest: str
    recipient_revision: str
    allowed: list[str]
    pending: WaitCard | None = None
    explanation: str | None = None


class TaskList(BaseModel):
    tasks: list[TaskView]


class RunPage(BaseModel):
    kind: RunKind
    run_id: str
    state: RunState
    reason: str | None
    has_checkpoint: bool
    usage: dict[str, int]
    events: list[RunEvent]
    cursor: int
    last_seq: int
    has_more: bool
    chat_runtime: ChatRuntimeStatus | None = None
    task_id: str | None = None
    current_turn_id: str | None = None
    engine_version: Literal[2] | None = None
    allowed_actions: list[Action] | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        if self.task_id is None:
            data.pop("task_id", None)
            data.pop("current_turn_id", None)
        if self.engine_version is None:
            data.pop("engine_version", None)
            data.pop("allowed_actions", None)
        return data


def make_page(
    *,
    kind: RunKind,
    run_id: str,
    state: RunState,
    reason: str | None,
    has_checkpoint: bool,
    usage: Mapping[str, object],
    after: int,
    last_seq: int,
    events: Iterable[tuple[int, RunState]],
    chat_runtime: ChatRuntimeStatus | None = None,
) -> RunPage:
    if after < 0 or after > last_seq:
        raise SubmissionConflict("事件位置超出本次运行，请重新载入")
    records = []
    cursor = after
    for seq, event_state in events:
        if seq != cursor + 1 or seq > last_seq or len(records) >= 100:
            raise ValueError("运行事件序号不连续")
        records.append(RunEvent(seq=seq, state=event_state))
        cursor = seq
    if cursor < last_seq and len(records) != 100:
        raise ValueError("运行事件页不完整")
    counts = {
        key: n
        for key, n in usage.items()
        if key in ("prompt_tokens", "completion_tokens", "total_tokens")
        and type(n) is int
        and n >= 0
    }
    return RunPage(
        kind=kind,
        run_id=run_id,
        state=state,
        reason=reason if reason in PUBLIC_REASONS else None,
        has_checkpoint=has_checkpoint,
        usage=counts,
        events=records,
        cursor=cursor,
        last_seq=last_seq,
        has_more=cursor < last_seq,
        chat_runtime=chat_runtime,
    )
