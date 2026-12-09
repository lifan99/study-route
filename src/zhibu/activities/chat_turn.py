"""Ordinary chat chooses bounded actions. The runtime owns every dispatch, receipt and publication."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from zhibu.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from zhibu.agent.turn_gateway import ModelFailure
from zhibu.runtime.contracts import Denied, ReasoningEffort, StepInput, Submission
from zhibu.runtime.gateway import Execution, Failure, Outcome

from .chat_support import SupportReview, answer_claims, supported_claims
from .turn_tools import TurnGateway

CHAT_STAGE_OUTPUT_TOKENS = 8_000

_MISSING = "当前可核对的依据不足，无法确认所问内容。可以补充原文或缩小问题范围。"
_UNSUPPORTED = "这份回答的引句或结论未能通过原文核对，暂时无法确认。"
_PARTIAL = "其余部分在当前资料中缺少可核对的依据。"


class ChatStageModel(Protocol):
    enabled: bool
    route_id: str

    def stage(
        self,
        stage: str,
        packet: dict,
        *,
        max_tokens: int,
        before_send: Callable[[], None],
        on_usage: Callable[[dict[str, int]], None],
        reasoning_effort: ReasoningEffort | None = None,
    ) -> dict: ...


class _StageData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class _Plan(_StageData):
    action: Literal["answer", "search", "clarify", "insufficient"]
    source_required: bool
    query: str | None = Field(default=None, min_length=1, max_length=240)
    question: str | None = Field(default=None, min_length=1, max_length=1000)
    resolved_question: str | None = Field(default=None, min_length=1, max_length=480)

    @model_validator(mode="after")
    def check_action(self):
        if (self.action == "search") != (self.query is not None) or (
            (self.action == "clarify") != (self.question is not None)
        ):
            raise ValueError("action fields do not match")
        return self


class _Citation(_StageData):
    passage_id: str = Field(min_length=1, max_length=256)
    quote: str = Field(min_length=1, max_length=1600)


class _Draft(_StageData):
    kind: Literal["answer"] = "answer"
    text: str = Field(min_length=1, max_length=2000)
    citations: list[_Citation] = Field(max_length=5)
    partial: bool = False


def _validated(stage: str, raw: dict) -> dict:
    if stage == "answer" and raw == {"kind": "insufficient"}:
        return raw
    schema = {"plan": _Plan, "answer": _Draft, "verify": SupportReview}[stage]
    try:
        return schema.model_validate(raw).model_dump()
    except ValidationError:
        raise Failure("model_output_invalid") from None


@dataclass(frozen=True)
class ChatGateway(TurnGateway):
    """Use existing source authority and citation validation for every ordinary-chat stage."""

    model: ChatStageModel | None = field(default=None, repr=False)
    stage_output_tokens: int = CHAT_STAGE_OUTPUT_TOKENS
    # Four plans (two searches and one clarification), one answer and one review.
    turn_output_tokens: int = 6 * CHAT_STAGE_OUTPUT_TOKENS
    max_model_calls: int = 8
    max_searches: int = 2

    def available_reasoning(self, project_id: str) -> tuple[ReasoningEffort, ...]:
        if project_id not in self.allowed_projects:
            return ()
        return getattr(self.model, "reasoning_efforts", ())

    def pin(self, db: sqlite3.Connection, pid: str, req: Submission) -> dict[str, str]:
        if (
            req.reasoning_effort is not None
            and req.reasoning_effort not in self.available_reasoning(pid)
        ):
            raise Denied("当前对话模型不支持所选思考档位")
        return super().pin(db, pid, req)

    def result(self, reply: dict, passages: list[dict]) -> tuple[str, list[dict]]:
        # These two server-authored limitations may be published even when a search returned
        # passages. A model's uncited prose cannot take that path.
        if reply.get("kind") == "limitation" and reply["text"] in {_MISSING, _UNSUPPORTED}:
            return reply["text"], []
        # An implicit history may carry a previous source. A general answer chosen for
        # this prompt sees no old excerpts and cannot acquire a citation to that history.
        if reply.get("kind") == "general":
            return super().result(reply, [])
        return super().result(reply, passages)


def _gap(text: str = _MISSING) -> Outcome:
    return Outcome(
        reply={"kind": "limitation", "text": text, "citations": []},
        completion_reason="unverified_evidence" if text == _UNSUPPORTED else "missing_evidence",
    )


def _eligible_passages(passages: list[dict], context: dict) -> list[dict]:
    """A click binds to one original paragraph even when other saved references share its edition."""
    if not context["source_required"]:
        return []
    selected = context["selected_passage"]
    if selected is None:
        return passages
    return [p for p in passages if p["id"] == selected]


def _model_passage(passage: dict) -> dict:
    visible = {"id": passage["id"], "text": passage["text"][:1600]}
    locator = passage.get("locator") or {}
    sheet = locator.get("sheet")
    # A worksheet name can distinguish identical row labels. It is not part of the quote.
    if locator.get("kind") == "sheet" and isinstance(sheet, str) and sheet.strip():
        visible["sheet"] = sheet[:120]
    return visible


def _stage(
    execution: Execution,
    step: str,
    stage: str,
    context: dict,
    *,
    max_tokens: int,
    reasoning_effort: ReasoningEffort | None,
) -> dict:
    def invoke(
        passages: list[dict],
        *,
        max_tokens: int,
        before_send: Callable[[], None],
        on_usage: Callable[[dict[str, int]], None],
    ) -> dict:
        model = execution.ports.model
        if model is None:
            raise Failure("model_disabled")
        # Send bounded original text, its identity and, for a table, the sheet name.
        # Review sees the same authorized window as the writer, in first-hit order.
        shown = _eligible_passages(passages, context)
        packet = context | {"passages": [_model_passage(p) for p in shown]}
        # A live paragraph can contain several valid sentences. Identify the one originally
        # published only if that exact slice is in the current authorized model window.
        saved_quotes = packet.pop("previous_quotes", [])
        by_id = {p["id"]: p["text"] for p in packet["passages"]}
        previous = [q for q in saved_quotes if q["quote"] in by_id.get(q["passage_id"], "")]
        if previous:
            packet["previous_quotes"] = previous
        if len(encode_context(packet)) > MAX_CONTEXT_CHARS:
            raise Failure("model_input_budget_exhausted")
        try:
            reply = model.stage(
                stage,
                packet,
                max_tokens=max_tokens,
                before_send=before_send,
                on_usage=on_usage,
                **({"reasoning_effort": reasoning_effort} if reasoning_effort is not None else {}),
            )
        except ModelFailure as exc:
            raise Failure(
                "external_result_unknown" if exc.reason == "model_result_unknown" else exc.reason
            ) from None
        # A sent call's complete checkpoint contains only the bounded, validated domain response.
        return _validated(stage, reply)

    return execution.model(step, invoke, max_tokens=max_tokens)


def _finish(
    execution: Execution,
    packet: dict,
    *,
    output_cap: int,
    reasoning_effort: ReasoningEffort | None,
    answer_policy: str,
) -> Outcome:
    passages = _eligible_passages(execution.passages(), packet)
    if packet["source_required"] and not passages:
        return _gap()
    draft = _stage(
        execution,
        "answer",
        "answer",
        packet,
        max_tokens=output_cap,
        reasoning_effort=reasoning_effort,
    )
    if draft["kind"] == "insufficient":
        return _gap()
    if not packet["source_required"]:
        if draft["citations"]:
            return _gap(_UNSUPPORTED)
        return Outcome(reply={"kind": "general", "text": draft["text"], "citations": []})

    # Normalize quotes against the same visible text that the model saw. Publication
    # independently reopens the original rows and rechecks the final reference identities.
    visible = [p | {"text": p["text"][:1600]} for p in passages]
    try:
        text, verified_refs = execution.ports.result(draft, visible)
    except Failure as exc:
        if exc.reason not in {"model_output_invalid", "uncited_answer"}:
            raise
        return _gap(_UNSUPPORTED)
    citations = [{"passage_id": ref["passage_id"], "quote": ref["quote"]} for ref in verified_refs]
    claims = answer_claims(text, legacy=answer_policy == "legacy")
    if not 1 <= len(claims) <= 32:
        return _gap(_UNSUPPORTED)
    decision = _stage(
        execution,
        "verify",
        "verify",
        packet | {"claims": claims, "citations": citations},
        max_tokens=output_cap,
        reasoning_effort=reasoning_effort,
    )
    review = SupportReview.model_validate(decision)
    if not review.covers(len(claims), len(citations)):
        # A received but unusable review is not evidence that the claim was unsupported.
        raise Failure("model_output_invalid")
    supported = supported_claims(review, len(claims), len(citations))
    if not supported:
        return _gap(_UNSUPPORTED)
    used = {i for indices in supported.values() for i in indices}
    partial = draft["partial"]
    if len(supported) < len(claims):
        text = "\n".join(claim for i, claim in enumerate(claims) if i in supported)
        partial = True
    return Outcome(
        reply={
            "text": text + ("\n" + _PARTIAL if partial else ""),
            "citations": [citation for i, citation in enumerate(citations) if i in used],
        }
    )


def decide(execution: Execution, request: StepInput, frozen: dict) -> Outcome:
    """Replay the same decision path across waits and worker changes, using stable step identities.

    A confirmed source obligation only grows. Returning from a wait first replays the pre-wait
    decision, then adds the user's clarification to a fresh planning step.
    """
    # Older admissions only persisted the gateway ceiling. Preserve their original
    # per-action caps as well when resuming under a newer host configuration.
    plan_cap = frozen.get("stage_output_cap", 384)
    response_cap = frozen.get("stage_output_cap", 768)
    # A continued turn keeps the admitted profile; no reasoning option goes into prompt text.
    reasoning_effort = frozen.get("reasoning_effort")
    answer_policy = frozen.get("answer_policy", "legacy")
    searches: list[str] = []
    clarification = None
    resolved_question = None
    required = frozen["source_required"] or bool(frozen["source"])
    search_limit = min(2, execution.admitted_limits().max_searches) if not frozen["source"] else 0
    round_number = 0
    while True:
        packet = {
            k: frozen[k]
            for k in ("history", "previous_quotes", "memories", "goal", "question", "style")
            if k in frozen
        } | {
            "prompt": request.prompt,
            "clarification": clarification,
            "source_required": required,
            "selected_passage": frozen["source"]["passage_id"] if frozen["source"] else None,
            "selected_materials": len(frozen["editions"]),
            "searches": list(searches),
            "may_search": bool(frozen["editions"]) and len(searches) < search_limit,
            "may_clarify": clarification is None,
        }
        if resolved_question is not None:
            packet["resolved_question"] = resolved_question
        plan = _stage(
            execution,
            f"plan.{round_number}",
            "plan",
            packet,
            max_tokens=plan_cap,
            reasoning_effort=reasoning_effort,
        )
        round_number += 1
        if clarification is not None:
            # Save the first rewrite in the existing plan receipt. Later plans may change
            # search terms, but must not change what the user has already clarified.
            resolved_question = resolved_question or plan.get("resolved_question")
            if resolved_question is not None:
                packet["resolved_question"] = resolved_question
        required = required or plan["source_required"] or plan["action"] == "search"
        packet["source_required"] = required
        if plan["action"] == "clarify":
            if clarification is not None:
                return _gap()
            question = plan["question"]
            if frozen.get("question") is not None:
                # A wait has no teaching-help receipt. Its visible wording cannot reveal
                # an exercise solution; the resumed model must see what the learner saw.
                from .jobs import request_clarification

                _, neutral = request_clarification()
                question = neutral["text"]
            if request.answer is None:
                return Outcome(question=question)
            clarification = {"question": question, "answer": request.answer}
            continue
        if plan["action"] == "insufficient" and not (
            answer_policy == "review" and required and searches
        ):
            return _gap()
        # A stop after searching ends the search, not necessarily the answer. The writer
        # can use earlier hits or report that none support the question; empty hits cost no send.
        if plan["action"] == "search" and packet["may_search"]:
            query = " ".join(plan["query"].split())
            if query.casefold() not in {old.casefold() for old in searches}:
                searches.append(query)
                execution.search(f"search.{len(searches)}", query)
                continue
        return _finish(
            execution,
            packet,
            output_cap=response_cap,
            reasoning_effort=reasoning_effort,
            answer_policy=answer_policy,
        )


def workflow(execution: Execution, request: StepInput) -> Outcome:
    """Only server-frozen chat context is combined with the kernel's acknowledged user reply."""
    from . import chat_context

    with closing(execution.open_db()) as db:
        frozen = chat_context.load(db, execution.pid, execution.tid)
    return decide(execution, request, frozen)
