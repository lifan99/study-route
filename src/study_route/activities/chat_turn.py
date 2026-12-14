"""Ordinary chat chooses bounded actions. The runtime owns every dispatch, receipt and publication."""

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from study_route.agent import vision as page_vision
from study_route.agent.completion import Review
from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from study_route.agent.turn_gateway import ModelFailure
from study_route.materials import library, turn_evidence
from study_route.runtime.contracts import (
    Conflict,
    Denied,
    Publication,
    ReasoningEffort,
    StepInput,
    Submission,
)
from study_route.runtime.gateway import STAGE_SCOPE_CHANGED, Execution, Failure, Outcome
from study_route.runtime.tool_budget import (
    CHAT_LIMITS,
    GENERAL_TOOL_PROTOCOL,
    NATIVE_TOOL_PROTOCOL,
    stage_cap,
)
from study_route.source_library import scope
from study_route.tools import (
    BindContext,
    BoundTool,
    ToolCatalog,
    ToolChannel,
    ToolConfigurationError,
    ToolInputInvalid,
    ToolRejected,
    TurnView,
)
from study_route.tools.interaction_tools import PlanUpdate
from study_route.tracing.calls import omit_plan_update

from . import chat_context, chat_evidence, chat_web, tool_scope, tool_steps
from .chat_support import (
    SupportReview,
    answer_claims,
    claims_file_content,
    matches_evidence,
    supported_claims,
)
from .research import Provider
from .turn_tools import TurnGateway

CHAT_STAGE_OUTPUT_TOKENS = CHAT_LIMITS.stage_output_tokens
TOOL_PLAN_NAMESPACE = "zhibu.chat.tool-plan"
TOOL_PLAN_ROUTE_PREFIX = "toolplan-"


def tool_execution_route(model_route: object, protocol: int) -> str:
    """Derive a namespaced route only from the operator model route and fixed revision.

    Credentials, consent, budgets, visible-tool lists and registration order are
    intentionally absent. A missing or disabled model route cannot gain eligibility.
    """
    if (
        type(protocol) is not int
        or not 1 <= protocol <= 1_000_000
        or not isinstance(model_route, str)
        or not model_route.strip()
        or model_route == "disabled"
    ):
        raise ToolConfigurationError("工具规划协议缺少可验证的模型执行路由")
    identity = f"{TOOL_PLAN_NAMESPACE}:{protocol}:{model_route}"
    return TOOL_PLAN_ROUTE_PREFIX + hashlib.sha256(identity.encode()).hexdigest()


_WEB_NO_EVIDENCE = "本轮未能取得可核对的网页内容。可以换个公开链接或稍后再试。"
_PAGE_MISSING = "无法读取指定页。请核对文件和页码，或在资料库中打开原件。"
_PAGE_NO_TEXT = "指定页没有可核对的文字。可以尝试看图或在资料库中打开原件。"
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


class _ToolPlan(_StageData):
    """A tool-planning reply. Tool names and parameters stay data, never a Literal."""

    learning: _LearningIntent | None = None
    action: Literal["answer", "use_tool", "clarify", "insufficient", "recommend_learning"]
    source_required: bool
    tool: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    arguments: dict[str, Any] | None = None
    question: str | None = Field(default=None, min_length=1, max_length=1000)
    resolved_question: str | None = Field(default=None, min_length=1, max_length=480)
    update_plan: PlanUpdate | None = None

    @model_validator(mode="after")
    def check_action(self):
        if (self.action == "recommend_learning") != (self.learning is not None) or (
            self.learning and self.source_required
        ):
            raise ValueError("learning intent does not match action")
        if (self.action == "use_tool") != (self.tool is not None) or (
            self.action == "use_tool"
        ) != (self.arguments is not None):
            raise ValueError("tool fields do not match action")
        if (self.action == "clarify") != (self.question is not None):
            raise ValueError("clarify fields do not match action")
        if self.action != "use_tool" and (self.tool is not None or self.arguments is not None):
            raise ValueError("non-tool action carries tool fields")
        if self.action not in {"clarify", "use_tool"} and self.question is not None:
            raise ValueError("non-clarify action carries a question")
        if self.action == "use_tool" and self.question is not None:
            raise ValueError("tool action cannot carry a question")
        return self


class _NormalizedToolPlan(_StageData):
    action: Literal[
        "answer", "use_tool", "clarify", "insufficient", "recommend_learning", "blocked"
    ]
    source_required: bool
    tool_protocol: int
    tool: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    tool_version: str | None = Field(default=None, pattern=r"^[1-9][0-9]*\.[0-9]+\.[0-9]+$")
    channel: ToolChannel | None = None
    binding_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    slot: str | None = Field(
        default=None, pattern=r"^(?:read|search|external|interaction|write)\.[1-9][0-9]*$"
    )
    arguments: dict[str, Any] | None = None
    question: str | None = Field(default=None, min_length=1, max_length=1000)
    resolved_question: str | None = Field(default=None, min_length=1, max_length=480)
    update_plan: PlanUpdate | None = None
    learning: _LearningIntent | None = None
    reason: (
        Literal[
            "budget_exhausted",
            "local_search_not_allowed",
            "tool_not_visible",
            "web_search_not_allowed",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def check_shape(self):
        if self.update_plan is not None and (
            self.tool_protocol != GENERAL_TOOL_PROTOCOL or self.tool == "update_plan"
        ):
            raise ValueError("unsupported plan update")
        if (self.binding_digest is not None) != (
            self.action == "use_tool" and self.tool_protocol == GENERAL_TOOL_PROTOCOL
        ):
            raise ValueError("unexpected or missing binding digest")
        tool_fields = (self.tool, self.tool_version, self.channel, self.slot)
        if self.action == "use_tool":
            if any(value is None for value in tool_fields) or self.reason is not None:
                raise ValueError("tool action is incomplete")
            if not isinstance(self.arguments, dict):
                raise ValueError("tool action needs arguments")
            if self.channel == "local" and not self.source_required:
                raise ValueError("material search needs a source obligation")
            if (
                self.channel == "external"
                and self.source_required
                and self.tool_protocol != GENERAL_TOOL_PROTOCOL
            ):
                raise ValueError("external tool cannot claim a local source obligation")
            if self.question is not None or self.learning is not None:
                raise ValueError("tool action cannot carry other actions")
        elif self.action == "blocked":
            if self.reason is None or any(value is not None for value in tool_fields):
                raise ValueError("blocked action shape is invalid")
            if self.arguments is not None:
                raise ValueError("blocked action cannot carry tool data")
        else:
            if any(value is not None for value in (*tool_fields, self.arguments)):
                raise ValueError("non-tool action carries tool data")
            if self.reason is not None:
                raise ValueError("non-tool action carries a block reason")
        if (self.action == "recommend_learning") != (self.learning is not None):
            raise ValueError("learning intent does not match action")
        if self.learning is not None and self.source_required:
            raise ValueError("learning intent cannot require sources")
        if (self.action == "clarify") != (self.question is not None):
            raise ValueError("clarify fields do not match action")
        if self.action != "clarify" and self.action != "use_tool" and self.question is not None:
            raise ValueError("non-clarify action carries a question")
        if self.action == "use_tool" and self.question is not None:
            raise ValueError("tool action carries a question")
        return self


class _Draft(_StageData):
    kind: Literal["answer"] = "answer"
    text: str = Field(min_length=1, max_length=2000)
    citations: list[chat_evidence.PassageCitation] = Field(max_length=5)
    partial: bool = False


class _WebDraft(_Draft):
    citations: list[chat_evidence.WebCitation] = Field(max_length=5)


class _MixedDraft(_Draft):
    citations: list[chat_evidence.Citation] = Field(max_length=5)


class _NativeDraft(_MixedDraft):
    review: Review | None = None


PlanIssue = Literal[
    "plan_shape",
    "plan_action",
    "plan_tool",
    "plan_source",
    "plan_fields",
    "plan_update",
    "plan_label",
    "plan_label_omitted",
]


def parse_tool_plan(raw: dict, packet: dict) -> tuple[dict | None, PlanIssue | None]:
    """Decode a proposal, never authorize it. Only fixed issue codes may leave the parser."""
    issue: PlanIssue | None = None
    try:
        plan = _ToolPlan.model_validate(raw)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        labels_only = all(
            e["type"] == "string_pattern_mismatch"
            and e["loc"][:2] in (("update_plan", "steps"), ("update_plan", "reason"))
            for e in errors
        )
        if not labels_only:
            field = next(iter(errors[0]["loc"]), None)
            return None, {
                "action": "plan_action",
                "tool": "plan_tool",
                "arguments": "plan_tool",
                "source_required": "plan_source",
                "update_plan": "plan_update",
                None: "plan_fields",
            }.get(field, "plan_shape")
        # A display-only caption may contain a file name. Do not copy it to
        # progress or invent titles. Revalidate the entire action from scratch.
        if (
            packet.get("tool_protocol") != GENERAL_TOOL_PROTOCOL
            or raw.get("action") != "use_tool"
            or raw.get("tool") == "update_plan"
            or not any(t.get("name") == raw.get("tool") for t in packet.get("tools", ()))
        ):
            return None, "plan_label"
        try:
            plan = _ToolPlan.model_validate({k: v for k, v in raw.items() if k != "update_plan"})
        except ValidationError:
            return None, "plan_fields"
        issue = "plan_label_omitted"
    if (
        "update_plan" in raw
        and not issue
        and (
            packet.get("tool_protocol") != GENERAL_TOOL_PROTOCOL
            or plan.tool == "update_plan"
            or plan.update_plan is None
        )
    ):
        return None, "plan_update"
    result = plan.model_dump()
    if plan.learning is None:
        result.pop("learning")
    return result, issue


def _validated(stage: str, raw: dict, packet: dict) -> dict:
    if stage == "plan":
        result, issue = parse_tool_plan(raw, packet)
        if result is None:
            raise Failure("model_output_invalid")
        if issue == "plan_label_omitted":
            omit_plan_update()
        return result
    if stage == "answer" and raw == {"kind": "insufficient"}:
        return raw
    draft_type = _WebDraft if packet.get("web_evidence") else _Draft
    if packet.get("tool_protocol") == GENERAL_TOOL_PROTOCOL:
        draft_type = _MixedDraft
    elif packet.get("tool_protocol") == NATIVE_TOOL_PROTOCOL:
        draft_type = _NativeDraft
    schema = {
        "answer": draft_type,
        "verify": SupportReview,
    }[stage]
    try:
        result = schema.model_validate(raw).model_dump()
    except ValidationError:
        raise Failure("model_output_invalid") from None
    return result


@dataclass(frozen=True)
class ChatGateway(TurnGateway):
    """Use existing source authority and citation validation for every ordinary-chat stage."""

    model: ChatStageModel | None = field(default=None, repr=False)
    web_provider: Provider | None = field(default=None, repr=False)
    web_accepting: bool = False
    vision: page_vision.Vision | None = field(default=None, repr=False)
    stage_output_tokens: int = CHAT_STAGE_OUTPUT_TOKENS
    # Four plans (two searches and one clarification), one answer and one review.
    turn_output_tokens: int = 6 * CHAT_STAGE_OUTPUT_TOKENS
    max_model_calls: int = 8
    max_searches: int = 2
    open_admission: bool = False
    shared_demo: bool = False
    all_model_projects: bool = False
    private_input_projects: frozenset[str] = frozenset()
    tool_protocol_version: int | None = None
    tool_catalog: ToolCatalog | None = field(default=None, repr=False)

    def __post_init__(self):
        super().__post_init__()
        ceiling = CHAT_LIMITS
        if self.tool_protocol_version not in (None, GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL):
            ceiling = replace(ceiling, max_external=1)
        object.__setattr__(self, "limits", self.limits.restricted_by(ceiling))
        if (self.tool_protocol_version is None) != (self.tool_catalog is None):
            raise ToolConfigurationError("工具规划协议与目录必须同时注入")
        if self.tool_protocol_version is not None:
            if self.model is None:
                raise ToolConfigurationError("工具规划协议需要已启用的模型路由")
            route = tool_execution_route(
                getattr(self.model, "route_id", None), self.tool_protocol_version
            )
            object.__setattr__(self, "route_id", route)

    def model_project(self, pid):
        return self.all_model_projects or pid in self.allowed_projects

    def admits_project(self, pid):
        return self.open_admission or self.model_project(pid)

    def dispatch_blocker(self, pid, editions):
        if not self.model_project(pid):
            return "egress_denied"
        return super().dispatch_blocker(
            pid, {} if isinstance(editions, library.LibraryEditions) else editions
        )

    @property
    def legacy_library_route(self):
        """The protocol-2 route for this exact operator-installed recipient."""
        return tool_execution_route(self.model.route_id, 2)

    def guard(self, db, pid, tid, *, check_memory=True, action="read"):
        verified, _ = self.checked_sources(db, pid, tid, check_memory=check_memory, action=action)
        return verified

    def checked_sources(self, db, pid, tid, *, check_memory=True, action="read"):
        """Return editions and the persisted authority used to verify this turn."""
        pinned = None
        policy = self.library_policy(db, pid)
        legacy_view = (
            action == "history"
            and not db.execute(
                "SELECT 1 FROM runtime_chat_context WHERE turn_id=? AND json_type(context,'$.tool_scope')='object'",
                (tid,),
            ).fetchone()
        )
        if (
            self.tool_protocol_version in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL)
            and not legacy_view
        ):
            pinned = tool_scope.pin(db, pid, tid, self.model.route_id)
            if pinned.demo != self.shared_demo or pinned.route != self.route_id:
                raise Failure("scope_changed")
            ctx, verified = tool_scope.checked(
                db,
                pinned,
                action,
                tool_scope.dependencies(db, tid),
                policy=policy,
                web_route=self.web_route,
                web_fetch=self.web_fetch_available,
            )
            if self.tool_protocol_version == NATIVE_TOOL_PROTOCOL and action in (
                "send",
                "resume",
                "publish",
            ):
                from . import learning_handoff

                learning_handoff.require_live(db, tid)
            if blocked := self.dispatch_blocker(
                pid, verified if verified is not None else ctx["editions"]
            ):
                raise Failure(blocked)
        else:
            if legacy_view and self.tool_protocol_version in (
                GENERAL_TOOL_PROTOCOL,
                NATIVE_TOOL_PROTOCOL,
            ):
                # Local snapshots may reopen a V2 pin. Execution still requires the
                # exact V3 ledger route, tool scope and current recipient revision.
                policy = replace(policy, route=self.legacy_library_route)
            ctx, verified = chat_context.checked_context(
                db, pid, tid, check_memory=check_memory, policy=policy
            )
            if ctx.get("tool_scope"):
                raise Failure("scope_changed")
        if (
            ctx.get("attachments") or ctx.get("external_conversation")
        ) and pid not in self.private_input_projects:
            raise Failure("egress_denied")

        if ctx.get("library_pin"):
            if (
                ctx["library_pin"].get("vision") != policy.vision
                and db.execute(
                    "SELECT 1 FROM runtime_calls WHERE turn_id=? AND step GLOB 'vision.*'", (tid,)
                ).fetchone()
            ):
                raise Failure("scope_changed")
            return verified, pinned
        return None, pinned

    def library_policy(self, db, pid):
        return scope.Policy(
            (
                tool_scope.status(db, pid, self)["enabled"]
                if self.tool_protocol_version in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL)
                else bool(self.model_project(pid) and self.model and self.model.enabled)
            ),
            self.route_id,
            page_vision.identity(db, self.vision),
        )

    def available_reasoning(self, project_id: str) -> tuple[ReasoningEffort, ...]:
        if not self.model_project(project_id):
            return ()
        return getattr(self.model, "reasoning_efforts", ())

    def pin(self, db: sqlite3.Connection, pid: str, req: Submission) -> dict[str, str]:
        if (
            req.reasoning_effort is not None
            and req.reasoning_effort not in self.available_reasoning(pid)
        ):
            raise Denied("当前对话模型不支持所选思考档位")
        if req.recipient_revision is not None or req.selection:
            status = tool_scope.status(db, pid, self)
            if status["revision"] != req.recipient_revision or not status["enabled"]:
                raise Conflict("请重新核对本任务的接收方")
        if req.selection and (
            not req.session_id
            or not req.selection.mode
            or req.source
            or req.attachment_ids
            or req.import_id
            or req.parent_run_id
            or req.material_ids
            or req.question_id
            or (not req.materials_requested and req.selection.mode != "none")
        ):
            raise Conflict("任务许可与当前聊天来源不一致")
        if req.source and (req.attachment_ids or req.import_id):
            raise Denied("阅读器选段只允许原版原段")
        if (
            self.tool_protocol_version in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL)
            and not tool_scope.status(db, pid, self)["enabled"]
            and (
                req.source
                or req.attachment_ids
                or req.import_id
                or req.material_ids
                or req.question_id
                or req.parent_run_id
            )
        ):
            raise Denied("请先核对聊天模型接收方并授权私人来源")
        explicit = super().pin(db, pid, req)
        if (
            req.web_requested
            and not chat_context.chat_settings.web_grant(
                db, route=self.web_route, fetch=self.web_fetch_available
            ).available
        ):
            raise Denied("本轮网页检索未获许可")
        if req.attachment_ids or req.import_id:
            if pid not in self.private_input_projects:
                raise Denied("该项目未授权将临时附件或导入对话发给聊天模型")
        if (
            not req.materials_requested
            or req.material_ids
            or req.source
            or req.attachment_ids
            or req.import_id
            or not req.session_id
        ):
            return explicit
        policy = self.library_policy(db, pid)
        try:
            frozen = scope.pin(db, pid, req.session_id, policy, choice=req.selection)
        except turn_evidence.ScopeChanged:
            raise Conflict("请选择会话许可范围内的资料库") from None
        if not frozen.grants:
            return explicit
        return scope.check(db, frozen, policy, "read")

    def read(self, db, pid, editions, refs, *, for_model):
        passages = super().read(db, pid, editions, refs, for_model=for_model)
        if for_model and isinstance(editions, library.LibraryEditions):
            for passage in passages:
                passage["library_location"] = {
                    key: passage[key] for key in ("material_id", "version", "page")
                }
        return passages

    def read_scope(self, db, pid, tid, editions):
        # pin() excludes reader selections from library turns. The host already
        # verified this scope in the current transaction.
        if isinstance(editions, library.LibraryEditions):
            return editions, None
        source = chat_context.load(db, pid, tid)["source"]
        if source is None:
            return editions, None
        mid = source["material_id"]
        return {mid: editions[mid]}, source["passage_id"]

    @property
    def web_route(self) -> str | None:
        return chat_web.route(self.web_provider) if self.web_accepting else None

    @property
    def web_fetch_available(self) -> bool:
        return bool(
            self.tool_protocol_version in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL)
            and self.web_accepting
            and self.tool_catalog.get("web_fetch")
        )

    def public_web(self, frozen: dict) -> bool:
        """Only a host-pinned expanded grant may continue past one summary."""
        return (frozen.get("web") or {}).get("mode") == "public"

    def web_authorized(self, db: sqlite3.Connection, pid: str, tid: str) -> bool:
        if (
            not self.model_project(pid)
            or not (self.web_route or self.web_fetch_available)
            or self.dispatch_blocker(pid, {}) is not None
        ):
            return False
        try:
            if self.tool_protocol_version in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL):
                authority = tool_scope.pin(db, pid, tid, self.model.route_id)
                tool_scope.checked(
                    db,
                    authority,
                    "external",
                    (),
                    policy=self.library_policy(db, pid),
                    web_route=self.web_route,
                    web_fetch=self.web_fetch_available,
                )
                return True
            pin = chat_context.load(db, pid, tid).get("web")
        except Failure:
            return False
        return chat_web.has_consent(db, pin, self.web_route)

    def publish_evidence(self, db, pid, tid, reply, passages) -> Publication:
        if self.tool_protocol_version in (
            GENERAL_TOOL_PROTOCOL,
            NATIVE_TOOL_PROTOCOL,
        ) and reply.get("citations"):
            pinned = tool_scope.pin(db, pid, tid, self.model.route_id)
            return chat_evidence.publish(db, pinned, reply)
        if reply.get("citations") and "web_id" in reply["citations"][0]:
            # Single-summary grants use the original protocol's receipt shape.
            if passages or chat_web.contains_model_link(reply["text"]):
                raise Failure("model_output_invalid")
            if not self.web_authorized(db, pid, tid):
                raise Failure("web_search_revoked")
            return Publication(
                reply["text"],
                [],
                chat_web.cited(reply["citations"], chat_web.completed_hits(db, tid)),
            )
        return Publication(*self.result(reply, passages))

    def result(self, reply: dict, passages: list[dict]) -> tuple[str, list[dict]]:
        # These two server-authored limitations may be published even when a search returned
        # passages. A model's uncited prose cannot take that path.
        if reply.get("kind") == "limitation" and reply["text"] in {
            _MISSING,
            _UNSUPPORTED,
            *_WEB_LIMITS.values(),
            page_vision.UNAVAILABLE,
            _PAGE_MISSING,
            _PAGE_NO_TEXT,
            _WEB_NO_EVIDENCE,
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
    if not context.get("material_required", context["source_required"]):
        return []
    if context.get("tool_protocol") == NATIVE_TOOL_PROTOCOL and "passages" in context:
        visible = {p["id"] for p in context["passages"]}
        passages = [p for p in passages if p["id"] in visible]
    selected = context["selected_passage"]
    if selected is None:
        return passages
    return [p for p in passages if p["id"] == selected]


def _model_passage(passage: dict) -> dict:
    visible = {"id": passage["id"], "text": passage["text"][:1600]}
    visible.update(passage.get("library_location", {}))
    locator = passage.get("locator") or {}
    sheet = locator.get("sheet")
    # A worksheet name can distinguish identical row labels. It is not part of the quote.
    if locator.get("kind") == "sheet" and isinstance(sheet, str) and sheet.strip():
        visible["sheet"] = sheet[:120]
    return visible


@dataclass(frozen=True)
class _ToolHost:
    catalog: ToolCatalog
    view: TurnView
    prompt: str
    required: bool
    prior: tuple[BoundTool, ...]
    results: list[dict]
    max_local_starts: int
    web_authorized: bool
    protocol: int
    authorized: Callable[[sqlite3.Connection], bool] | None

    max_actions: int = 12
    max_external: int = 1
    public_web: bool = False
    public_sources: chat_web.PublicSources | None = None

    def bind_context(self) -> BindContext:
        return BindContext(
            view=self.view,
            prompt=self.prompt,
            prior=self.prior,
            max_local_starts=self.max_local_starts,
            max_actions=self.max_actions,
            max_external=self.max_external,
            reuse_reads=self.protocol in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL),
            authorized=self.authorized,
            public_sources=self.public_sources,
        )


def _web_authorized_now(execution: Execution) -> bool:
    authorizer = getattr(execution.ports, "web_authorized", None)
    if authorizer is None:
        return False
    try:
        with closing(execution.open_db()) as db:
            db.execute("BEGIN")
            return bool(authorizer(db, execution.pid, execution.tid))
    except Failure:
        return False


def _tool_view(
    frozen: dict,
    state,
    searches: list[str],
    prior: tuple[BoundTool, ...],
    required: bool,
    clarification: dict | None,
    round_number: int,
    web_authorized: bool,
    public_web: bool,
) -> TurnView:
    remaining = max(0, state.remaining_searches)
    has_web = any(item.channel == "external" for item in prior)
    return TurnView(
        round=round_number,
        source_required=required,
        has_fixed_source=bool(frozen.get("source")),
        has_library=bool(frozen.get("library_ids")),
        material_count=len(state.editions),
        history_count=len(frozen.get("history", [])),
        previous_quote_count=len(frozen.get("previous_quotes", [])),
        searches=tuple(searches),
        remaining_searches=remaining,
        may_search_local=(bool(state.editions) and not frozen.get("source") and remaining > 0),
        may_resume_learning=bool(
            (frozen.get("tool_scope") or {}).get("private")
            and not frozen["tool_scope"].get("demo")
            and not frozen.get("source")
        ),
        may_use_memory=(frozen.get("tool_scope") or {}).get("memories") is not None,
        may_use_files=bool(
            (frozen.get("tool_scope") or {}).get("files") and not frozen.get("source")
        ),
        may_fetch_web=bool(
            public_web
            and web_authorized
            and not frozen.get("source")
            and (frozen.get("web") or {}).get("fetch")
        ),
        may_search_web=bool((frozen.get("web") or {}).get("route"))
        and (
            (public_web and web_authorized and not frozen.get("source"))
            or (
                bool(frozen.get("web"))
                and not frozen.get("editions")
                and not frozen.get("source")
                and not required
                and not searches
                and clarification is None
                and round_number == 0
                and not has_web
                and web_authorized
            )
        ),
        web_authorized=web_authorized,
        clarification=clarification is not None,
        has_prior_web=has_web,
    )


def _blocked_plan(reason: str, required: bool, protocol: int) -> dict:
    return _NormalizedToolPlan(
        action="blocked",
        source_required=required,
        tool_protocol=protocol,
        reason=reason,
    ).model_dump(exclude_none=True)


def _normalize_tool_plan(raw: dict, host: _ToolHost) -> dict:
    """Validate and bind a fresh plan before its checkpoint is written.

    `source_required` is the local-material obligation, not a demand that every fact
    carry a citation. A material search establishes it on the host side; an external web
    summary-only grant cannot be combined with such an obligation.
    """
    action = raw["action"]
    required = host.required or raw["source_required"]
    if action == "use_tool":
        definition = host.catalog.get(raw["tool"])
        if definition is None:
            return _blocked_plan("tool_not_visible", host.required, host.protocol)
        if not definition.visible(host.view):
            if definition.channel not in {"external", "local"}:
                return _blocked_plan("tool_not_visible", required, host.protocol)
            reason = (
                "web_search_not_allowed"
                if definition.channel == "external"
                else "local_search_not_allowed"
            )
            return _blocked_plan(
                reason, host.required or definition.channel == "local", host.protocol
            )
        if definition.channel == "local":
            if not host.view.may_search_local:
                return _blocked_plan("local_search_not_allowed", True, host.protocol)
        elif definition.channel == "external" and (
            (required and not host.public_web)
            or not (host.view.may_search_web or host.view.may_fetch_web)
        ):
            return _blocked_plan("web_search_not_allowed", host.required, host.protocol)
        try:
            bound = host.catalog.bind(definition, raw["arguments"], host.bind_context())
        except ToolRejected as exc:
            # A trusted adapter can request one safe clarification instead of sending.
            question = host.catalog.get("ask_user") if exc.question and host.public_web else None
            if (
                not question
                or not question.visible(host.view)
                or any(
                    item.tool == question.name and item.arguments == {"questions": [exc.question]}
                    for item in host.prior
                )
            ):
                return _blocked_plan(
                    exc.reason, host.required or definition.channel == "local", host.protocol
                )
            return _normalize_tool_plan(
                raw | {"tool": question.name, "arguments": {"questions": [exc.question]}}, host
            )
        except ToolInputInvalid:
            raise Failure("model_output_invalid") from None
        final_required = required or definition.channel == "local"
        plan = {
            "action": "use_tool",
            "source_required": final_required,
            "tool_protocol": host.protocol,
            **bound.plan_fields(),
        }
        if host.protocol == GENERAL_TOOL_PROTOCOL:
            if bound in host.prior or host.catalog.already_applied(bound, host.prior, host.results):
                return _NormalizedToolPlan(
                    action="answer", source_required=final_required, tool_protocol=host.protocol
                ).model_dump(exclude_none=True)
            plan["binding_digest"] = bound.digest()
        if raw.get("resolved_question") is not None:
            plan["resolved_question"] = raw["resolved_question"]
        return _NormalizedToolPlan.model_validate(plan).model_dump(exclude_none=True)
    final_required = required
    if action == "recommend_learning":
        # A plan that proposes learning never acquires a local source obligation; the
        # decision path still refuses it when the host already has one.
        final_required = False
    plan = {
        "action": action,
        "source_required": final_required,
        "tool_protocol": host.protocol,
    }
    for key in ("question", "resolved_question", "learning"):
        if raw.get(key) is not None:
            plan[key] = raw[key]
    return _NormalizedToolPlan.model_validate(plan).model_dump(exclude_none=True)


def _validate_saved_tool_plan(saved: dict, host: _ToolHost, execution: Execution) -> dict:
    """Re-check format, protocol, binding and current permission for a loaded plan."""
    try:
        plan = _NormalizedToolPlan.model_validate(saved).model_dump(exclude_none=True)
    except ValidationError:
        raise Failure("model_output_invalid") from None
    if plan["tool_protocol"] != host.protocol:
        raise Failure("model_output_invalid")
    if plan["action"] != "use_tool":
        return plan
    definition = host.catalog.get(plan["tool"])
    if definition is None:
        raise Failure("model_output_invalid")
    if plan["channel"] == "local":
        if host.view.has_fixed_source:
            raise Failure("model_output_invalid")
        slot = execution.call_state(plan["slot"])
        if (slot is None or slot["state"] != "completed") and not definition.visible(host.view):
            # A prepared local read may only continue inside the current physical budget.
            raise Failure(
                "budget_exhausted"
                if slot is not None and slot["attempts"] >= 1
                else "model_output_invalid"
            )
    elif plan["channel"] != "external":
        if not definition.visible(host.view):
            raise Failure("scope_changed")
    elif host.public_web and (
        not (host.view.may_search_web or host.view.may_fetch_web)
        or not definition.visible(host.view)
    ):
        raise Failure("scope_changed")
    elif host.view.has_fixed_source or (host.required and not host.public_web):
        raise Failure("model_output_invalid")
    try:
        host.catalog.restore(plan, host.bind_context())
    except (ToolInputInvalid, ToolRejected):
        raise Failure("model_output_invalid") from None
    return plan


def _audit_tool_slots(
    execution: Execution, catalog: ToolCatalog, protocol: int, prompt: str, *, public: bool = False
) -> None:
    """Reject an orphan slot, a borrowed slot or an unexplained protocol before execution."""
    prior: list[BoundTool] = []
    bound_slots: list[str] = []
    plans = execution.plan_checkpoints()
    for saved in plans:
        try:
            plan = _NormalizedToolPlan.model_validate(saved).model_dump(exclude_none=True)
        except ValidationError:
            raise Failure("model_output_invalid") from None
        if plan["tool_protocol"] != protocol:
            raise Failure("model_output_invalid")
        if plan["action"] != "use_tool":
            continue
        context = BindContext(
            view=TurnView(),
            prompt=prompt,
            prior=tuple(prior),
            max_local_starts=2,
            public_sources=chat_web.public_sources(execution, prior) if public else None,
            max_external=CHAT_LIMITS.max_external if protocol == GENERAL_TOOL_PROTOCOL else 1,
        )
        try:
            bound = catalog.restore(plan, context)
        except (ToolInputInvalid, ToolRejected):
            raise Failure("model_output_invalid") from None
        if bound.slot in bound_slots:
            raise Failure("model_output_invalid")
        if protocol == GENERAL_TOOL_PROTOCOL and bound.digest() != plan["binding_digest"]:
            raise Failure("model_output_invalid")
        bound_slots.append(bound.slot)
        prior.append(bound)
    actual = [row["step"] for row in execution.local_slots()]
    # A crash can leave only the last plan awaiting its first dispatch.
    pending = bool(plans and plans[-1]["action"] == "use_tool")
    if actual != bound_slots and not (pending and actual == bound_slots[:-1]):
        raise Failure("model_output_invalid")


def _tool_plan_stage(
    execution: Execution,
    step: str,
    stage: str,
    context: dict,
    host: _ToolHost,
    *,
    max_tokens: int,
    reasoning_effort: ReasoningEffort | None,
) -> dict:
    saved = execution.checkpoint(step)
    if saved is not None:
        return _validate_saved_tool_plan(saved, host, execution)

    def validator(inner_stage: str, raw: dict, packet: dict) -> dict:
        parsed = _validated(inner_stage, raw, packet)
        plan = _normalize_tool_plan(parsed, host)
        if parsed["update_plan"] is not None:
            if plan.get("tool") == "update_plan":
                raise Failure("model_output_invalid")
            plan["update_plan"] = parsed["update_plan"]
        return plan

    current_reads = set()
    if not context["source_required"]:
        for bound in host.prior:
            if bound.channel == "read":
                result = execution.checkpoint(bound.slot) or {}
                current_reads.update(ref["passage_id"] for ref in result.get("refs", []))

    return _stage(
        execution,
        step,
        stage,
        context,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        validator=validator,
        current_reads=current_reads,
    )


def _stage(
    execution: Execution,
    step: str,
    stage: str,
    context: dict,
    *,
    max_tokens: int,
    reasoning_effort: ReasoningEffort | None,
    validator: Callable[[str, dict, dict], dict] | None = None,
    current_reads: set[str] | None = None,
    parents: tuple[str, ...] = (),
    goal: dict | None = None,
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
        if current_reads and not context["source_required"]:
            shown = [p for p in passages if p["id"] in current_reads]
        packet = context | {"passages": [_model_passage(p) for p in shown]}
        # A live paragraph can contain several valid sentences. Identify the one originally
        # published only if that exact slice is in the current authorized model window.
        saved_quotes = packet.pop("previous_quotes", [])
        by_id = {p["id"]: p["text"] for p in packet["passages"]}
        previous = [q for q in saved_quotes if q["quote"] in by_id.get(q["passage_id"], "")]
        if previous and context["source_required"]:
            packet["previous_quotes"] = previous
        if context.get("tool_protocol") in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL):
            packet = tool_steps.fit_packet(packet, stage)
            if (
                goal is not None
                and stage == "verify"
                and not chat_evidence.in_window(packet, packet["citations"])
            ):
                raise Failure("uncited_answer")

            def record(db):
                tool_steps.record_inputs(db, execution.tid, step, packet, parents=parents)

            before_send = partial(before_send, record=record)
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
        return (validator or _validated)(stage, reply, packet)

    if goal is not None:
        return execution.model(
            step,
            invoke,
            max_tokens=max_tokens,
            authorized=lambda db: execution.review_goal(db) == goal,
        )
    if context.get("web_evidence") or any(
        o.get("slot", "").startswith("external.") for o in context.get("tool_results", ())
    ):
        authorized = partial(execution.ports.web_authorized, pid=execution.pid, tid=execution.tid)
        return execution.model(step, invoke, max_tokens=max_tokens, authorized=authorized)
    return execution.model(step, invoke, max_tokens=max_tokens)


def _file_evidence(packet):
    return any(
        o["data"].get("kind") == "file" and o["data"].get("text")
        for o in packet.get("tool_results", ())
    )


def _finish(
    execution: Execution,
    packet: dict,
    *,
    output_cap: int,
    reasoning_effort: ReasoningEffort | None,
    answer_policy: str,
    web_hits: list[dict] | None = None,
    draft: dict | None = None,
    goal: dict | None = None,
    parent: str | None = None,
) -> Outcome:
    general = execution.ports.tool_protocol_version in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL)
    material_required = packet["source_required"] and not web_hits
    public_hits = (
        list(chat_web.observations(packet))
        if general and (packet.get("public_web") or goal is not None)
        else []
    )
    passages = _eligible_passages(execution.passages(), packet)
    observations = [o["data"] for o in packet.get("tool_results", [])]
    if observations:
        issue = observations[-1].get("page_error")
        if issue:
            return _gap(_PAGE_NO_TEXT if issue == "no_text" else _PAGE_MISSING)
    text_only = [o for o in observations if o.get("status") == "vision_unavailable"]
    if text_only:
        if not passages or not any(o.get("passage_count") for o in text_only):
            return _gap(page_vision.UNAVAILABLE)
        packet = packet | {"source_required": True}
    if any(o.get("interpretation") and o.get("page_ref") for o in observations) and not passages:
        packet = packet | {"source_required": False}
    if packet["source_required"] and not passages and not web_hits:
        return _gap()
    file_evidence = general and _file_evidence(packet)
    # A failed native summary has no data payload. Preserve its verified
    # status even when the model follows up with an unsupported direct answer.
    web_failure = next(
        (
            item["status"]
            for item in reversed(packet.get("tool_results", ()))
            if item["slot"].startswith("external.")
            and item.get("status") in {"empty", "unavailable"}
        ),
        None,
    )
    web_gap = (
        (packet.get("public_web") or goal is not None)
        and not public_hits
        and (
            web_failure is not None
            or any(
                item["slot"].startswith("external.")
                and ("reason" in item["data"] or "hits" in item["data"])
                for item in packet.get("tool_results", ())
            )
        )
    )
    if (
        web_gap
        and not file_evidence
        and not passages
        and not packet.get("attachments")
        and not packet.get("external_conversation")
    ):
        if web_failure:
            return _web_gap(f"web_search_{web_failure}")
        return _gap(_WEB_NO_EVIDENCE)
    if public_hits or file_evidence:
        # Keep each body in tool_results once. Pure summary grants keep the
        # original web_evidence shape and spend exactly one external call.
        packet = packet | {"source_required": True, "material_required": material_required}
    if (
        execution.ports.tool_protocol_version == GENERAL_TOOL_PROTOCOL
        and execution.checkpoint("answer") is None
    ):
        state = execution.plan_state()
        output_cap = min(
            output_cap,
            stage_cap(
                state.limits,
                state.model_calls,
                state.reserved_tokens,
                "answer",
                verify=packet["source_required"],
            ),
        )
        if not output_cap:
            return _gap()
    draft = draft or _stage(
        execution,
        "answer",
        "answer",
        packet,
        max_tokens=output_cap,
        reasoning_effort=reasoning_effort,
    )
    if draft["kind"] == "insufficient":
        return _gap()
    if web_gap:
        # Attachments and imported conversations can be answered without formal
        # citations. Filter unverified web claims before that path can publish.
        available = {"material"} if passages else set()
        if file_evidence:
            available.add("file")
        retained = [
            claim
            for claim in answer_claims(draft["text"])
            if not chat_web.contains_model_link(claim) and matches_evidence(claim, available)
        ]
        if not retained:
            return _gap(_WEB_NO_EVIDENCE)
        draft = draft | {"text": "\n".join(retained)}
    if not packet["source_required"]:
        if any(o.get("kind") in {"file_list", "file_status", "file"} for o in observations) and any(
            claims_file_content(claim) for claim in answer_claims(draft["text"])
        ):
            return _gap(_UNSUPPORTED)
        if draft["citations"]:
            return _gap(_UNSUPPORTED)
        text = draft["text"] + ("\n" + _WEB_NO_EVIDENCE if web_gap else "")
        return Outcome(
            reply={"kind": "general", "text": text, "citations": []},
            completion_reason="partial" if goal is not None and web_gap else None,
        )

    # Normalize quotes against the same visible text that the model saw. Publication
    # independently reopens the original rows and rechecks the final reference identities.
    visible = [p | {"text": p["text"][:1600]} for p in passages]
    checked = None
    try:
        if general:
            text = draft["text"]
            if not draft["citations"] or (
                (web_hits or public_hits) and chat_web.contains_model_link(text)
            ):
                return _gap(_UNSUPPORTED)
            with closing(execution.open_db()) as db:
                db.execute("BEGIN")
                pinned = tool_scope.pin(
                    db, execution.pid, execution.tid, execution.ports.model.route_id
                )
                checked = chat_evidence.verify_refs(db, pinned, draft["citations"], action="send")
            if material_required and not checked.sources:
                return _gap(_UNSUPPORTED)
            if goal is not None and not chat_evidence.in_window(packet, checked.citations):
                return _gap(_UNSUPPORTED)
        elif web_hits:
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
    if checked is not None:
        citations = checked.citations
    elif web_hits:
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
        "verify." + parent if parent else "verify",
        "verify",
        packet | {"claims": claims, "citations": citations},
        parents=(parent,) if parent else (),
        goal=goal,
        max_tokens=output_cap,
        reasoning_effort=reasoning_effort,
    )
    if goal is not None:
        execution.require_settled()
    review = SupportReview.model_validate(decision)
    if not review.covers(len(claims), len(citations)):
        # A received but unusable review is not evidence that the claim was unsupported.
        raise Failure("model_output_invalid")
    supported = supported_claims(review, len(claims), len(citations))
    if checked is not None:
        levels = checked.levels()
        supported = {
            i: refs
            for i, refs in supported.items()
            if matches_evidence(claims[i], {levels[n] for n in refs})
        }
    if not supported:
        return _gap(_UNSUPPORTED)
    used = {i for indices in supported.values() for i in indices}
    if checked is not None and material_required and not any(levels[n] == "material" for n in used):
        return _gap(_UNSUPPORTED)
    partial = draft["partial"] or web_gap
    web_only = web_hits or (
        goal is not None and public_hits and not material_required and not file_evidence
    )
    limitation = _WEB_NO_EVIDENCE if web_gap else _WEB_PARTIAL if web_only else _PARTIAL
    if len(supported) < len(claims):
        text = "\n".join(claim for i, claim in enumerate(claims) if i in supported)
        partial = True
    return Outcome(
        reply={
            "text": ("当前无法看图，以下仅根据可读文字作答。\n" if text_only else "")
            + text
            + ("\n" + limitation if partial else ""),
            "citations": [citation for i, citation in enumerate(citations) if i in used],
            **(
                {"indices": sorted(used), "material_required": material_required} if general else {}
            ),
        },
        completion_reason="partial" if goal is not None and partial else None,
    )


def decide_tools(execution: Execution, request: StepInput, frozen: dict) -> Outcome:
    """The new route interprets only its own `use_tool` plans and fixed definitions."""
    ports = execution.ports
    catalog = ports.tool_catalog
    protocol = ports.tool_protocol_version
    if catalog is None or protocol is None:
        raise Failure("model_configuration")
    general = protocol == GENERAL_TOOL_PROTOCOL
    public_web = general and ports.public_web(frozen)
    _audit_tool_slots(execution, catalog, protocol, request.prompt, public=public_web)
    plan_cap = frozen.get("stage_output_cap", 384)
    response_cap = frozen.get("stage_output_cap", 768)
    reasoning_effort = frozen.get("reasoning_effort")
    answer_policy = frozen.get("answer_policy", "legacy")
    searches: list[str] = []
    first_visible_search = 0
    prior: list[BoundTool] = []
    observations: list[dict] = []
    clarification = None
    resolved_question = None
    required = frozen["source_required"] or bool(frozen["source"])
    round_number = 0
    while True:
        state = execution.plan_state()
        web_authorized = bool(frozen.get("web")) and _web_authorized_now(execution)
        view = _tool_view(
            frozen,
            state,
            searches,
            tuple(prior),
            required,
            clarification,
            round_number,
            web_authorized,
            public_web,
        )
        packet = {
            k: frozen[k]
            for k in (
                "history",
                "previous_quotes",
                "memories",
                "goal",
                "question",
                "style",
                "attachments",
                "external_conversation",
            )
            if k in frozen
        } | {
            "prompt": request.prompt,
            "clarification": clarification,
            "source_required": required,
            "selected_passage": frozen["source"]["passage_id"] if frozen["source"] else None,
            "selected_materials": len(state.editions),
            "searches": searches[first_visible_search:],
            "may_clarify": clarification is None,
            "tool_protocol": protocol,
            "tool_results": list(observations),
            "tools": [
                {
                    "name": spec.name,
                    "version": spec.version,
                    "description": spec.description,
                    "parameters": spec.parameters,
                }
                for spec in catalog.describe(view)
            ],
        }
        if public_web and web_authorized:
            packet["public_web"] = True
        if resolved_question is not None:
            packet["resolved_question"] = resolved_question
        local_slots = len({item.slot for item in prior if item.channel == "local"})
        host = _ToolHost(
            catalog=catalog,
            view=view,
            prompt=request.prompt,
            required=required,
            prior=tuple(prior),
            results=observations,
            max_local_starts=local_slots + state.remaining_searches,
            max_actions=len(prior) + state.remaining_actions,
            max_external=state.limits.max_external
            if public_web
            else min(1, state.limits.max_external),
            public_web=public_web,
            public_sources=chat_web.public_sources(execution, prior) if public_web else None,
            web_authorized=web_authorized,
            protocol=protocol,
            authorized=lambda db: execution.ports.web_authorized(db, execution.pid, execution.tid),
        )
        if (
            protocol == GENERAL_TOOL_PROTOCOL
            and execution.checkpoint(f"plan.{round_number}") is None
        ):
            plan_cap = stage_cap(
                state.limits,
                state.model_calls,
                state.reserved_tokens,
                "plan",
                # Explicit material IDs reserve review. A default library or web
                # grant alone does not require the learner to ask about a source.
                verify=bool(
                    required
                    or (state.editions and not view.has_library)
                    or _file_evidence(packet)
                    or (public_web and any(chat_web.observations(packet)))
                ),
            )
            if not state.remaining_actions:
                packet["tools"] = []
            if not plan_cap or (not state.remaining_actions and state.evidence_count):
                if (
                    not state.evidence_count
                    and (required or not observations)
                    and not (public_web and any(chat_web.observations(packet)))
                ):
                    return _gap()
                return _finish(
                    execution,
                    packet | {"source_required": required},
                    output_cap=response_cap,
                    reasoning_effort=reasoning_effort,
                    answer_policy=answer_policy,
                )
        plan = _tool_plan_stage(
            execution,
            f"plan.{round_number}",
            "plan",
            packet,
            host,
            max_tokens=plan_cap,
            reasoning_effort=reasoning_effort,
        )
        round_number += 1
        if plan.get("update_plan"):
            execution.update_plan(round_number, plan["update_plan"])
        if clarification is not None:
            updated = resolved_question or plan.get("resolved_question")
            if updated is not None:
                resolved_question = updated
                packet["resolved_question"] = updated
        required = required or plan["source_required"]
        packet["source_required"] = required
        if plan["action"] == "recommend_learning":
            if searches or required or frozen.get("question"):
                return _gap()
            return Outcome(
                reply={"kind": "general", "text": "请确认本次学习的目标。", "citations": []},
                completion_reason="learning_proposal",
            )
        if plan["action"] == "blocked":
            if plan["reason"] == "web_search_not_allowed":
                return _web_gap("web_search_not_allowed")
            if plan["reason"] == "tool_not_visible":
                return _gap()
            # A refused local continuation can still answer from earlier verified hits.
            packet["source_required"] = True
            return _finish(
                execution,
                packet,
                output_cap=response_cap,
                reasoning_effort=reasoning_effort,
                answer_policy=answer_policy,
            )
        if plan["action"] == "use_tool":
            try:
                bound = catalog.restore(plan, host.bind_context())
            except (ToolInputInvalid, ToolRejected):
                raise Failure("model_output_invalid") from None
            result = catalog.execute(bound, execution)
            prior.append(bound)
            if result.wait is not None:
                if not general or bound.channel not in {"interaction", "write"}:
                    raise Failure("model_output_invalid")
                return Outcome(wait=result.wait, wait_step=bound.slot)
            if result.search_query is not None:
                searches.append(result.search_query)
            if result.information is not None:
                try:
                    data = page_vision.observation(
                        execution, result.information, bound, request.prompt
                    )
                except Failure as exc:
                    if protocol != GENERAL_TOOL_PROTOCOL or exc.reason != "budget_exhausted":
                        raise
                    data = result.information | {"status": "vision_unavailable"}
                if data.get("page_ref") and data.get("passage_count"):
                    required = True
                result = replace(result, information=data)
                if not general:
                    observations.append({"tool": bound.tool, "data": data})
            if general and (bound.channel != "external" or public_web):
                if (
                    bound.channel == "external"
                    and (result.receipt or {}).get("status") == "revoked"
                ):
                    return _web_gap("web_search_revoked")
                if bound.channel == "local":
                    refs = execution.checkpoint(bound.slot) or []
                    result = replace(
                        result,
                        refs=tuple(r["passage_id"] for r in refs),
                        status="found" if refs else "empty",
                    )
                if (
                    bound.tool == "write_file"
                    and result.status == "applied"
                    and (result.receipt["operation"] in {"append", "overwrite", "delete"})
                ):
                    # Replayed checkpoints take the same path. Keep slots for binding,
                    # never restore an obsolete read, citation or derived model prose.
                    observations = tool_scope.after_file_change(observations, result.receipt)
                    frozen = frozen | {"history": [], "previous_quotes": []}
                    first_visible_search = len(searches)
                    resolved_question = None
                    if clarification:
                        clarification = {"answer": clarification["answer"]}
                observations.append(tool_steps.observe(bound, result))
                continue
            if result.receipt is None:
                continue
            receipt = result.receipt or {}
            status = receipt.get("status")
            if status != "found":
                return _web_gap(f"web_search_{status}")
            hits = receipt["hits"]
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
        if plan["action"] == "clarify":
            if clarification is not None:
                return _gap()
            question = plan["question"]
            if frozen.get("question") is not None:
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
    if execution.ports.tool_protocol_version == NATIVE_TOOL_PROTOCOL:
        from study_route.agent.loop import run

        return run(execution, request, frozen)
    return decide_tools(execution, request, frozen)


@dataclass(frozen=True)
class NativeWindow:
    """The authorized observations actually supplied to a decision or final review."""

    host: _ToolHost
    snapshot: dict
    packet: dict
    facts: tuple
    parents: tuple[str, ...]
    trimmed: bool

    @property
    def verify(self):
        return bool(
            self.packet["source_required"]
            or _file_evidence(self.packet)
            or any(chat_web.observations(self.packet))
        )


class NativeHost:
    """Activity adapters for a single execution. No provider call may hold a DB handle."""

    def __init__(self, execution, frozen):
        self.execution = execution
        self.frozen = frozen
        self.ports = execution.ports
        self.catalog = self.ports.tool_catalog
        self.model = self.ports.model

    def resume(self):
        from . import task_inputs

        ex = self.execution
        with closing(ex.open_db()) as db:
            db.execute("BEGIN")
            goal = ex.review_goal(db)
            history = ex.native_history(db, goal["task_id"])
            recovery = task_inputs.recover(db, goal["task_id"])
            return goal, history, recovery

    def scope_revision(self, goal):
        data = [
            goal["task_id"],
            goal["revision"],
            self.ports.route_id,
            self.frozen.get("tool_scope"),
            self.frozen.get("library_pin"),
            self.frozen.get("web"),
            self.frozen["editions"],
        ]
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def tools(self, state, prior, results, required, prompt):
        web = bool(self.frozen.get("web")) and _web_authorized_now(self.execution)
        public = self.ports.public_web(self.frozen)
        searches = [r.bound.arguments["query"] for r in results if r.bound.channel == "local"]
        view = _tool_view(
            self.frozen, state, searches, prior, required, None, len(prior), web, public
        )
        return _ToolHost(
            catalog=self.catalog,
            # Model may declare compound work on its first decision. Only accepted
            # requirements (including deterministic domain obligations) are binding.
            view=replace(view, compound=True),
            prompt=prompt,
            required=required,
            prior=prior,
            results=[r.observation for r in results],
            max_local_starts=sum(b.channel == "local" for b in prior) + state.remaining_searches,
            max_actions=len(prior) + state.remaining_actions,
            max_external=state.limits.max_external if public else min(1, state.limits.max_external),
            public_web=public,
            public_sources=chat_web.public_sources(self.execution, prior) if public else None,
            web_authorized=web,
            protocol=NATIVE_TOOL_PROTOCOL,
            authorized=lambda db: self.ports.web_authorized(
                db, self.execution.pid, self.execution.tid
            ),
        )

    def window(self, state, prior, results, required, missing, problem):
        from study_route.agent.completion import review_input

        from . import task_inputs

        ex = self.execution
        with closing(ex.open_db()) as db:
            db.execute("BEGIN")
            snapshot = ex.review_goal(db)
            recovery = task_inputs.recover(db, snapshot["task_id"])
            if recovery.pending or recovery.needs_revision:
                raise Failure("scope_changed")
        # A retired file can invalidate a search phrase, a summary or an earlier
        # question. Rebuild from live inputs, preserving only verified effects.
        results = [
            r
            for r in results
            if r.node in recovery.reused or (r.fact.kind == "effect" and r.fact.status == "applied")
        ]
        confirmed = {
            ref.removeprefix("effect:")
            for r in results
            if r.fact.kind == "effect"
            for ref in r.fact.refs
            if ref.startswith("effect:")
        }
        if confirmed != recovery.applied:
            raise Failure("external_result_unknown")
        host = self.tools(state, prior, results, required, snapshot["current"])
        packet = {
            k: self.frozen[k]
            for k in (
                "history",
                "previous_quotes",
                "memories",
                "goal",
                "question",
                "style",
                "attachments",
                "external_conversation",
            )
            if k in self.frozen
        } | dict(
            prompt=host.prompt,
            source_required=required,
            selected_passage=self.frozen["source"]["passage_id"] if self.frozen["source"] else None,
            selected_materials=len(state.editions),
            searches=list(host.view.searches),
            tool_protocol=host.protocol,
            tool_results=host.results,
            missing=list(missing),
            public_web=host.public_web and host.web_authorized,
        )
        if problem:
            packet["blocked"] = problem

        def review(facts):
            # Only validated declarations from live parent nodes can supply
            # model-generated fields. The private snapshot remains authoritative.
            declarations = [
                item
                for entry, fact in zip(results, facts, strict=True)
                if fact.kind == "goal" and fact.complete and entry.revision == snapshot["revision"]
                for item in entry.bound.arguments["items"]
            ]
            return review_input(snapshot, facts, declarations=declarations)

        original = review(tuple(r.fact for r in results))
        if original is None:
            raise Failure("egress_denied")
        packet.update(original)
        # Fit after adding the same capped originals the gateway reads at send time.
        passages = _eligible_passages(ex.passages(), packet)
        eligible = {
            ref.removeprefix("passage:")
            for result in results
            for ref in result.fact.refs
            if ref.startswith("passage:")
        }
        eligible.add(packet["selected_passage"])
        eligible.update(q["passage_id"] for q in packet.get("previous_quotes", ()))
        packet["passages"] = [_model_passage(p) for p in passages if p["id"] in eligible]
        quotes = packet.pop("previous_quotes", [])
        texts = {p["id"]: p["text"] for p in packet["passages"]}
        if quotes and required:
            packet["previous_quotes"] = [
                q for q in quotes if q["quote"] in texts.get(q["passage_id"], "")
            ]
        fitted, facts = tool_steps.fit_facts(packet, results)
        fitted.update(review(facts))
        if len(encode_context(fitted)) > MAX_CONTEXT_CHARS:
            raise Failure("model_input_budget_exhausted")
        parents = tuple(r.node for r in results if r.node in recovery.reused)
        return NativeWindow(
            host, snapshot, fitted, facts, parents, fitted != packet or len(parents) != len(results)
        )

    def decide(self, step, window, tools, seen, exchange, pair, normalize, cap, verify):
        ex = self.execution

        def invoke(passages, *, max_tokens, before_send, on_usage):
            def record(db):
                tool_steps.record_inputs(db, ex.tid, step, window.packet, parents=window.parents)

            try:
                proposal = self.model.decide(
                    dict(
                        facts=window.packet,
                        tools=tools,
                        requires_tools=bool(tools),
                        seen=seen,
                        scope_revision=self.scope_revision(window.snapshot),
                        exchange=exchange,
                        pair=None if window.trimmed else pair,
                        reasoning_effort=self.frozen.get("reasoning_effort"),
                    ),
                    max_tokens=max_tokens,
                    before_send=partial(before_send, record=record),
                    on_usage=on_usage,
                )
            except ModelFailure as exc:
                raise Failure(
                    "external_result_unknown"
                    if exc.reason == "model_result_unknown"
                    else exc.reason
                ) from None
            if proposal.get("state") == "waiting_model":
                raise Failure("model_configuration")
            return normalize(proposal)

        return ex.model(
            step,
            invoke,
            max_tokens=cap,
            verify=verify,
            authorized=lambda db: ex.review_goal(db) == window.snapshot,
        )

    def execute(self, bound, prompt):
        result = self.catalog.execute(bound, self.execution)
        if result.information and result.information.get("page_ref"):
            try:
                data = page_vision.observation(self.execution, result.information, bound, prompt)
            except Failure as exc:
                if exc.reason != "budget_exhausted":
                    raise
                data = result.information | {"status": "vision_unavailable"}
            result = replace(result, information=data)
        return result

    def finish(self, window, draft, step):
        try:
            outcome = _finish(
                self.execution,
                window.packet,
                output_cap=self.frozen["stage_output_cap"],
                reasoning_effort=self.frozen.get("reasoning_effort"),
                answer_policy=self.frozen["answer_policy"],
                draft=draft,
                parent=step,
                goal=window.snapshot,
            )
            # Recheck declined originals inside the final publication transaction.
            return replace(outcome, declined=window.snapshot.get("declined") or None)
        except Failure as exc:
            if exc.reason == "uncited_answer":
                return _gap(_UNSUPPORTED)
            raise

    def retire(self, results, receipt):
        self.frozen = self.frozen | {"history": [], "previous_quotes": []}
        projected = tool_scope.after_file_change([r.observation for r in results], receipt)
        return [
            replace(
                entry,
                fact=replace(
                    entry.fact, refs=(), data=item["data"], status=item["status"], complete=False
                ),
            )
            if item != entry.observation
            else entry
            for entry, item in zip(results, projected, strict=True)
        ]

    def historical(self, row, bound):
        """Read a previous segment's receipt. No replay of a tool or earlier approval."""
        from study_route.runtime import interactions
        from study_route.tools import ToolResult

        from . import effect_visibility

        tid = row["turn_id"]
        ex = self.execution
        with closing(ex.open_db()) as db:
            db.execute("BEGIN")
            ex.review_goal(db)
            self.ports.guard(db, ex.pid, tid, action="send")
            raw = json.loads(row["result"])
            if bound.channel == "write":
                receipt = raw["receipt"]
                if (
                    receipt.get("area") == "file"
                    and not effect_visibility.project(db, ex.pid, tid, row["effect_id"])["visible"]
                ):
                    raise Failure("scope_changed")
                return ToolResult(
                    "write", status=raw["status"], receipt=receipt, effect_id=row["effect_id"]
                )
            if bound.channel == "interaction":
                if "handoff" in raw:
                    if (
                        raw.get("binding") != bound.digest()
                        or raw.get("goal_revision")
                        != json.loads(row["checkpoint"])["goal_revision"]
                    ):
                        raise Failure("model_output_invalid")
                    return ToolResult("interaction", information=raw["handoff"])
                if raw.get("binding"):
                    args = bound.plan_arguments
                    binding = interactions.binding(
                        args if "steps" in raw else None,
                        args if "count" in raw else None,
                    )
                    if (
                        binding != raw["binding"]
                        or raw.get("goal_revision")
                        != json.loads(row["checkpoint"])["goal_revision"]
                    ):
                        raise Failure("model_output_invalid")
                    return ToolResult("interaction", information=raw)
                response = interactions.responses(db, tid).get(bound.slot)
                if response and response.get("kind") == "answer":
                    return ToolResult(
                        "interaction",
                        information={
                            "answers": response["answers"],
                            "questions": bound.arguments["questions"],
                        },
                    )
                return None
            if bound.channel == "local":
                return ToolResult(
                    "local",
                    refs=tuple(r["passage_id"] for r in raw),
                    search_query=bound.arguments["query"],
                )
            if bound.channel == "read":
                info = raw.get("information", {})
                return ToolResult(
                    "read",
                    information=info,
                    status=info.get("status", "ok"),
                    refs=tuple(r["passage_id"] for r in raw["refs"]),
                )
            return None
