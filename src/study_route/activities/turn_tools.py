"""Compose local project authority, the evidence-only retriever and the bounded model stage."""

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Protocol

from study_route.materials import turn_evidence
from study_route.materials.quotes import original_quote, source_reference
from study_route.runtime.contracts import Conflict, Denied, Submission
from study_route.runtime.gateway import Failure
from study_route.runtime.ledger import Limits


class AnswerModel(Protocol):
    route_id: str
    enabled: bool

    def answer(
        self,
        prompt: str,
        passages: list[dict],
        *,
        max_tokens: int,
        before_send: Callable[[], None],
        on_usage: Callable[[dict[str, int]], None],
    ) -> dict: ...


@dataclass(frozen=True)
class TurnGateway:
    """Server-installed authority. Local selection alone never grants transfer of original text."""

    model: AnswerModel | None = field(default=None, repr=False)
    allowed_projects: frozenset[str] = frozenset()
    model_materials: Mapping[str, frozenset[str]] = field(default_factory=dict)
    stage_output_tokens: int = 768
    turn_output_tokens: int = 1024
    max_model_calls: int = 1
    max_searches: int = 1
    max_external: int = 4
    max_actions: int = 12
    limits: Limits = field(init=False)
    route_id: str = field(init=False)

    def __post_init__(self):
        object.__setattr__(self, "allowed_projects", frozenset(self.allowed_projects))
        object.__setattr__(
            self,
            "model_materials",
            MappingProxyType({k: frozenset(v) for k, v in self.model_materials.items()}),
        )
        object.__setattr__(
            self,
            "limits",
            Limits(
                self.stage_output_tokens,
                self.turn_output_tokens,
                self.max_model_calls,
                self.max_searches,
                self.max_external,
                self.max_actions,
            ),
        )
        # Resume on the same operator-installed model route. Credentials may rotate;
        # neither a credential nor an endpoint from the HTTP submission is persisted.
        object.__setattr__(
            self, "route_id", self.model.route_id if self.model is not None else "disabled"
        )

    def admits_project(self, pid):
        return pid in self.allowed_projects

    def dispatch_blocker(self, pid: str, editions: dict) -> str | None:
        if self.model is None or not self.model.enabled:
            return "model_disabled"
        if not editions.keys() <= self.model_materials.get(pid, frozenset()):
            return "egress_denied"
        return None

    def pin(self, db: sqlite3.Connection, pid: str, req: Submission) -> dict[str, str]:
        if not self.admits_project(pid):
            raise Denied("该项目未开放工具与模型网关")
        if len(req.material_ids) != len(set(req.material_ids)):
            raise Conflict("所选资料编号重复")
        try:
            return turn_evidence.pin_scope(db, pid, req.material_ids, req.editions)
        except turn_evidence.ScopeChanged:
            raise Conflict("所选资料不在当前项目或已换版") from None

    def read(
        self, db: sqlite3.Connection, pid: str, editions: dict, refs: list[dict], *, for_model: bool
    ) -> list[dict]:
        if not self.admits_project(pid):
            raise Failure("scope_changed")
        try:
            passages = turn_evidence.read_evidence(db, pid, editions, refs)
        except turn_evidence.ScopeChanged:
            raise Failure("scope_changed") from None
        if for_model and (blocked := self.dispatch_blocker(pid, editions)):
            raise Failure(blocked)
        return [p | {"id": p["passage_id"]} for p in passages]

    def search(self, db: sqlite3.Connection, pid: str, editions: dict, prompt: str) -> list[dict]:
        if not self.admits_project(pid):
            raise Failure("scope_changed")
        try:
            return turn_evidence.search(db, pid, editions, prompt)
        except turn_evidence.ScopeChanged:
            raise Failure("scope_changed") from None

    def answer(
        self,
        prompt: str,
        passages: list[dict],
        *,
        max_tokens: int,
        before_send: Callable[[], None],
        on_usage: Callable[[dict[str, int]], None],
    ) -> dict:
        from study_route.agent.turn_gateway import ModelFailure

        if self.model is None:
            raise Failure("model_disabled")
        try:
            return self.model.answer(
                prompt, passages, max_tokens=max_tokens, before_send=before_send, on_usage=on_usage
            )
        except ModelFailure as error:
            reason = (
                "external_result_unknown"
                if error.reason == "model_result_unknown"
                else error.reason
            )
            raise Failure(reason) from None

    def result(self, reply: dict, passages: list[dict]) -> tuple[str, list[dict]]:
        """Only freshly verified passage identities and contiguous original quotes are publishable."""
        if not isinstance(reply, dict):
            raise Failure("model_output_invalid")
        text, citations = reply.get("text"), reply.get("citations")
        if (
            not isinstance(text, str)
            or not 0 < len(text.strip()) <= 16000
            or not isinstance(citations, list)
            or len(citations) > 16
        ):
            raise Failure("model_output_invalid")
        if passages and not citations:
            raise Failure("uncited_answer")
        by_id = {p["passage_id"]: p for p in passages}
        sources = []
        for citation in citations:
            if (
                not isinstance(citation, dict)
                or not isinstance(citation.get("passage_id"), str)
                or not isinstance(citation.get("quote"), str)
            ):
                raise Failure("model_output_invalid")
            passage = by_id.get(citation["passage_id"])
            proposed = citation["quote"]
            quote = (
                original_quote(passage["text"], proposed)
                if passage and 0 < len(proposed) <= 1600
                else None
            )
            if quote is None:
                raise Failure("model_output_invalid")
            # The checkpoint excerpt is available only via a current authorized read.
            # Immutable historical answers retain just their adopted quotation and identity.
            sources.append(source_reference(passage) | {"quote": quote})
        return text, sources
