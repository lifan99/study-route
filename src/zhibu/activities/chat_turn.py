"""Ordinary chat chooses bounded actions. The runtime owns every dispatch, receipt and publication."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from zhibu.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from zhibu.agent.turn_gateway import ModelFailure
from zhibu.runtime.contracts import Denied, ReasoningEffort, StepInput, Submission
from zhibu.runtime.gateway import STAGE_SCOPE_CHANGED, Execution, Failure, Outcome

from . import chat_context, chat_web
from .chat_support import SupportReview, answer_claims, supported_claims
from .research import Provider
from .turn_tools import TurnGateway

CHAT_STAGE_OUTPUT_TOKENS = 8_000

_MISSING = "当前可核对的依据不足，无法确认所问内容。可以补充原文或缩小问题范围。"
_UNSUPPORTED = "这份回答的引句或结论未能通过原文核对，暂时无法确认。"
_PARTIAL = "其余部分在当前资料中缺少可核对的依据。"
_WEB_PARTIAL = "其余部分在网页摘要中缺少可核对的依据。"
_WEB_LIMITS = {
    "web_search_not_allowed": "这轮没有可用于网页检索的公开关键词。可以另发一条只包含公开信息的问题。",
    "web_search_revoked": "聊天的网页检索授权已变更，这轮不再使用网页结果。",
    "web_search_unavailable": "网页检索服务暂不可用，本轮未获得可核对的网页结果。",
    "web_search_empty": "本次网页检索没有找到可核对的摘要。可以换个问法，或补充原文。",
}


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


class _LearningIntent(_StageData):
    mode: Literal["resume", "new"]
    topic: str | None = Field(None, min_length=1, max_length=128)
    session: str | None = Field(None, min_length=1, max_length=128)
    path: str | None = Field(None, min_length=1, max_length=128)


class _Plan(_StageData):
    learning: _LearningIntent | None = None
    action: Literal[
        "answer", "search", "search_web", "clarify", "insufficient", "recommend_learning"
    ]
    source_required: bool
    query: str | None = Field(default=None, min_length=1, max_length=240)
    question: str | None = Field(default=None, min_length=1, max_length=1000)
    resolved_question: str | None = Field(default=None, min_length=1, max_length=480)

    @model_validator(mode="after")
    def check_action(self):
        if (self.action == "recommend_learning") != (self.learning is not None) or (
            self.learning and self.source_required
        ):
            raise ValueError("learning intent does not match action")
        if (self.action in {"search", "search_web"}) != (self.query is not None) or (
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


class _WebCitation(_StageData):
    web_id: str = Field(min_length=1, max_length=64)
    quote: str = Field(min_length=1, max_length=1200)


class _WebDraft(_StageData):
    kind: Literal["answer"] = "answer"
    text: str = Field(min_length=1, max_length=2000)
    citations: list[_WebCitation] = Field(max_length=5)
    partial: bool = False


def _validated(stage: str, raw: dict, packet: dict) -> dict:
    if stage == "answer" and raw == {"kind": "insufficient"}:
        return raw
    schema = {
        "plan": _Plan,
        "answer": _WebDraft if packet.get("web_evidence") else _Draft,
        "verify": SupportReview,
    }[stage]
    try:
        result = schema.model_validate(raw).model_dump()
    except ValidationError:
        raise Failure("model_output_invalid") from None
    if stage == "plan" and result["learning"] is None:
        del result["learning"]
    if stage == "plan" and result["action"] == "search_web":
        query = result.pop("query")
        result["web_span"] = (
            chat_web.phrase_span(packet["prompt"], query)
            if packet.get("may_search_web") and not result["source_required"]
            else None
        )
    return result


@dataclass(frozen=True)
class ChatGateway(TurnGateway):
    """Use existing source authority and citation validation for every ordinary-chat stage."""

    model: ChatStageModel | None = field(default=None, repr=False)
    web_provider: Provider | None = field(default=None, repr=False)
    web_accepting: bool = False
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

    @property
    def web_route(self) -> str | None:
        return chat_web.route(self.web_provider) if self.web_accepting else None

    def web_authorized(self, db: sqlite3.Connection, pid: str, tid: str) -> bool:
        if (
            pid not in self.allowed_projects
            or not self.web_route
            or self.dispatch_blocker(pid, {}) is not None
        ):
            return False
        try:
            pin = chat_context.load(db, pid, tid).get("web")
        except Failure:
            return False
        return chat_web.has_consent(db, pin, self.web_route)

    def publish_web(
        self, db: sqlite3.Connection, pid: str, tid: str, step: str, reply: dict
    ) -> tuple[str, list[dict]]:
        if step != chat_web.STEP:
            raise Failure("model_output_invalid")
        if not self.web_authorized(db, pid, tid):
            raise Failure("web_search_revoked")
        if chat_web.contains_model_link(reply["text"]):
            raise Failure("model_output_invalid")
        return reply["text"], chat_web.cited(reply["citations"], chat_web.completed_hits(db, tid))

    def result(self, reply: dict, passages: list[dict]) -> tuple[str, list[dict]]:
        # These two server-authored limitations may be published even when a search returned
        # passages. A model's uncited prose cannot take that path.
        if reply.get("kind") == "limitation" and reply["text"] in {
            _MISSING,
            _UNSUPPORTED,
            *_WEB_LIMITS.values(),
        }:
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


def _web_gap(reason: str) -> Outcome:
    return Outcome(
        reply={"kind": "limitation", "text": _WEB_LIMITS[reason], "citations": []},
        completion_reason=reason,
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
        return _validated(stage, reply, packet)

    if context.get("web_evidence"):
        authorized = partial(execution.ports.web_authorized, pid=execution.pid, tid=execution.tid)
        return execution.model(step, invoke, max_tokens=max_tokens, authorized=authorized)
    return execution.model(step, invoke, max_tokens=max_tokens)


def _finish(
    execution: Execution,
    packet: dict,
    *,
    output_cap: int,
    reasoning_effort: ReasoningEffort | None,
    answer_policy: str,
    web_hits: list[dict] | None = None,
) -> Outcome:
    passages = _eligible_passages(execution.passages(), packet)
    if packet["source_required"] and not passages and not web_hits:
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
        if web_hits:
            text = draft["text"]
            if chat_web.contains_model_link(text):
                return _gap(_UNSUPPORTED)
            verified_refs = chat_web.cited(draft["citations"], web_hits)
        else:
            text, verified_refs = execution.ports.result(draft, visible)
    except Failure as exc:
        if exc.reason not in {"model_output_invalid", "uncited_answer"}:
            raise
        return _gap(_UNSUPPORTED)
    if web_hits:
        citations = [
            {"web_id": citation["web_id"], "quote": checked["quote"]}
            for citation, checked in zip(draft["citations"], verified_refs, strict=True)
        ]
    else:
        citations = [
            {"passage_id": ref["passage_id"], "quote": ref["quote"]} for ref in verified_refs
        ]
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
            "text": text + ("\n" + (_WEB_PARTIAL if web_hits else _PARTIAL) if partial else ""),
            "citations": [citation for i, citation in enumerate(citations) if i in used],
        },
        external_step=chat_web.STEP if web_hits else None,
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
        if frozen.get("web") and not (clarification or required or searches or round_number):
            packet["may_search_web"] = True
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
        if plan["action"] == "recommend_learning":
            if searches or required or frozen.get("question"):
                return _gap()
            return Outcome(
                reply={"kind": "general", "text": "请确认本次学习的目标。", "citations": []},
                completion_reason="learning_proposal",
            )
        if plan["action"] == "search_web":
            query = chat_web.from_span(request.prompt, plan.get("web_span"))
            if not packet.get("may_search_web") or not query:
                return _web_gap("web_search_not_allowed")
            provider = execution.ports.web_provider
            if provider is None:
                return _web_gap("web_search_revoked")
            result = execution.external(
                chat_web.STEP,
                authorized=lambda db: execution.ports.web_authorized(
                    db, execution.pid, execution.tid
                ),
                invoke=partial(chat_web.lookup, provider, query),
            )
            if result["status"] != "found":
                return _web_gap(f"web_search_{result['status']}")
            hits = result["hits"]
            try:
                return _finish(
                    execution,
                    packet
                    | {
                        "source_required": True,
                        "web_evidence": [chat_web.model_hit(hit) for hit in hits],
                    },
                    output_cap=response_cap,
                    reasoning_effort=reasoning_effort,
                    answer_policy=answer_policy,
                    web_hits=hits,
                )
            except Failure as exc:
                if exc.reason == STAGE_SCOPE_CHANGED:
                    return _web_gap("web_search_revoked")
                raise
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
