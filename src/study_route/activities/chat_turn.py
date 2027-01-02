"""Ordinary chat chooses bounded actions. The runtime owns every dispatch, receipt and publication."""

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import pairwise
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from study_route.agent import learning
from study_route.agent import vision as page_vision
from study_route.agent.completion import (
    Delivery,
    Review,
    _file_complete,
    applied_file,
    confirmed_files,
    created_file,
    declined_delivery,
    receipt_text,
    refusal_only,
    reviewed_answer,
    save_status,
    saved_answer_blocker,
    selected_field,
    single_edit,
    single_file_refusal,
    standalone_question,
    verify_edit,
)
from study_route.agent.native import unique_fields
from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from study_route.agent.turn_gateway import ModelFailure
from study_route.legacy_names import ID_NAMESPACE
from study_route.materials import library, turn_evidence
from study_route.runtime import corrections
from study_route.runtime.contracts import (
    Conflict,
    Denied,
    Publication,
    ReasoningEffort,
    StepInput,
    Submission,
)
from study_route.runtime.gateway import Execution, Failure, Outcome
from study_route.runtime.tool_budget import (
    CHAT_LIMITS,
    NATIVE_TOOL_PROTOCOL,
)
from study_route.source_library import scope
from study_route.tools import (
    BindContext,
    BoundTool,
    ToolCatalog,
    ToolConfigurationError,
    TurnView,
)
from study_route.workspace_files import store as file_store
from study_route.workspace_files import writes

from . import chat_context, chat_evidence, chat_web, tool_scope, tool_steps
from .chat_support import (
    SupportReview,
    answer_claims,
    check_missing_field,
    cited_page_reply,
    claims_absence,
    claims_file_content,
    comparison_context,
    comparison_heading,
    comparison_location,
    comparison_prompt,
    conflicts_with_scope,
    covers_scope,
    definition_delta,
    extra_source_note,
    literal_comparison,
    literal_material_topic,
    matches_evidence,
    names_one_file,
    optional_comment,
    ordered_excerpt_list,
    page_followup,
    postfix_supported,
    quoted_terms,
    requested_page,
    shared_entry,
    single_request,
    supplied_notes,
    supported_claims,
    supports_file_omission,
    teaching_content,
)
from .research import Provider
from .turn_tools import TurnGateway

CHAT_STAGE_OUTPUT_TOKENS = CHAT_LIMITS.stage_output_tokens
TOOL_PLAN_NAMESPACE = f"{ID_NAMESPACE}.chat.tool-plan"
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
_ANSWER_INVALID = "回答格式未通过检查，暂不展示结论。"
_REVIEW_INVALID = "回答未能通过核验，暂不展示结论。"
_PARTIAL = "缺少足够的依据，其余部分尚未核实。"
SAVED_UNVERIFIED = "文件已保存。文件内容和答复是否满足全部要求尚未核实。"
_UNREAD = "部分文件未能读取，相关内容尚未核实。"
_WEB_PARTIAL = "其余部分在网页摘要中缺少可核对的依据。"
_WEB_PAGE_PARTIAL = "已核对网页正文，所问的其余部分尚未核实。"
_WEB_LIMITS = {
    "web_search_not_allowed": "这轮没有可用于网页检索的公开关键词。可以另发一条只包含公开信息的问题。",
    "web_search_revoked": "聊天的网页检索授权已变更，这轮不再使用网页结果。",
    "web_search_unavailable": "网页检索服务暂不可用，本轮未获得可核对的网页结果。",
    "web_search_empty": "本次网页检索没有找到可核对的摘要。可以换个问法，或补充原文。",
}


class ChatStageModel(Protocol):
    enabled: bool
    route_id: str

    def decide(self, packet: dict, **kwargs) -> dict: ...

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


class _NativeDraft(_StageData):
    kind: Literal["answer"] = "answer"
    text: str = Field(min_length=1, max_length=2000)
    citations: list[chat_evidence.Citation] = Field(max_length=5)
    partial: bool = False
    review: Review | None = None


def _validated(stage: str, raw: dict, packet: dict) -> dict:
    """Accept only a final answer or the separate citation review."""
    if stage not in ("answer", "verify") or packet.get("tool_protocol") != NATIVE_TOOL_PROTOCOL:
        raise Failure("model_output_invalid")
    if stage == "answer" and raw == {"kind": "insufficient"}:
        return raw
    schema = _NativeDraft if stage == "answer" else SupportReview
    try:
        result = schema.model_validate(raw).model_dump(exclude_unset=stage == "verify")
    except ValidationError:
        raise Failure("model_output_invalid", stage=f"{stage}_shape") from None
    return result


@dataclass(frozen=True)
class ChatGateway(TurnGateway):
    """Use existing source authority and citation validation for every ordinary-chat stage."""

    model: ChatStageModel | None = field(default=None, repr=False)
    web_provider: Provider | None = field(default=None, repr=False)
    web_accepting: bool = False
    vision: page_vision.Vision | None = field(default=None, repr=False)
    stage_output_tokens: int = CHAT_STAGE_OUTPUT_TOKENS
    # Aggregate output ceiling applies even if a task uses all eight calls.
    turn_output_tokens: int = CHAT_LIMITS.turn_output_tokens
    max_model_calls: int = 8
    max_searches: int = 2
    open_admission: bool = False
    shared_demo: bool = False
    all_model_projects: bool = False
    # The invited service has no implicit recipient, even for a text-only turn.
    require_confirmation: bool = False
    private_input_projects: frozenset[str] = frozenset()
    tool_catalog: ToolCatalog | None = field(default=None, repr=False)

    def __post_init__(self):
        super().__post_init__()
        object.__setattr__(self, "limits", self.limits.restricted_by(CHAT_LIMITS))
        if self.tool_catalog is not None:
            if self.model is None:
                raise ToolConfigurationError("工具规划协议需要已启用的模型路由")
            route = tool_execution_route(
                getattr(self.model, "route_id", None), NATIVE_TOOL_PROTOCOL
            )
            object.__setattr__(self, "route_id", route)

    @property
    def native_tools(self):
        from study_route.agent.chat_model import supports_native

        model = self.model
        return bool(
            model
            and supports_native(
                model.route_id, getattr(model, "model", ""), getattr(model, "config_revision", "")
            )
        )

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

    @property
    def history_routes(self):
        """Never use a historical route to claim, resume or send a turn."""
        return self.legacy_library_route, tool_execution_route(self.model.route_id, 3)

    def guard(self, db, pid, tid, *, check_memory=True, action="read"):
        verified, _ = self.checked_sources(db, pid, tid, check_memory=check_memory, action=action)
        return verified

    def _pre_scope_history(self, db, pid, tid):
        """Only positively identified pre-grant records can use the local legacy reader."""
        row = db.execute(
            """SELECT t.capability_version,g.route_id,
                      CASE WHEN json_valid(c.checkpoint)
                           THEN json_extract(c.checkpoint,'$.tool_protocol') END
                 FROM runtime_turns t JOIN runtime_gateway_scopes g ON g.turn_id=t.id
                 LEFT JOIN runtime_calls c ON c.turn_id=t.id AND c.step='plan.0' AND c.state='completed'
                WHERE t.id=? AND t.project_id=? AND t.capability='chat'
                  AND NOT EXISTS(SELECT 1 FROM agent_task_turns WHERE turn_id=t.id)""",
            (tid, pid),
        ).fetchone()
        if not row:
            return False
        version, route, protocol = row
        if not isinstance(route, str) or not route:
            return False
        if version == 1:
            return not route.startswith(TOOL_PLAN_ROUTE_PREFIX) and protocol is None
        if version != 2 or route in (self.route_id, self.history_routes[1]):
            return False
        # V2 also allowed local source-free history after operator configuration
        # changed. Its old model route is opaque, so require the first receipt.
        return (route == self.legacy_library_route and protocol is None) or (
            route.startswith(TOOL_PLAN_ROUTE_PREFIX) and protocol == 2
        )

    def checked_sources(self, db, pid, tid, *, check_memory=True, action="read"):
        """Return editions and the persisted authority used to verify this turn."""
        pinned = None
        policy = self.library_policy(db, pid)
        if action != "history" or not self._pre_scope_history(db, pid, tid):
            pinned = tool_scope.pin(db, pid, tid, self.model.route_id)
            if pinned.demo != self.shared_demo:
                raise Failure("scope_changed")
            if pinned.route != self.route_id:
                if action != "history" or pinned.route != self.history_routes[1]:
                    raise Failure("scope_changed")
                policy = replace(policy, route=pinned.route)
            ctx, verified = tool_scope.checked(
                db,
                pinned,
                action,
                () if action == "history" else tool_scope.dependencies(db, tid),
                policy=policy,
                web_route=self.web_route,
                web_fetch=self.web_fetch_available,
            )
            if action in (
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
            # V2 snapshots had no tool scope. Only local history may open them.
            policy = replace(policy, route=self.legacy_library_route)
            ctx, verified = chat_context.checked_context(
                db, pid, tid, check_memory=check_memory, policy=policy
            )
            if "tool_scope" in ctx:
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

    def refresh_materials(self, db, task):
        from . import task_inputs

        pid, tid = task["project_id"], task["current_turn_id"]
        if editions := self._refreshed_editions(db, pid, tid):
            return editions, task_inputs.reusable_passages(db, task, editions)
        return None

    def _refreshed_editions(self, db, pid, tid):
        """Only an explicit resume can follow replacements within the same library grant."""
        frozen = scope.load_pin(db, pid, tid)
        if not frozen or not frozen.editions:
            return None
        try:
            current = scope.refresh(db, frozen)
            if current.editions == frozen.editions:
                return None
            ctx, verified = chat_context.checked_context(
                db, pid, tid, policy=self.library_policy(db, pid), purpose="resume"
            )
            if ctx.get("source") or verified != frozen.editions:
                raise Failure("scope_changed")
            return current.editions
        except (scope.ScopeChanged, Failure) as exc:
            raise Conflict("资料范围已改变，请核对并重新授权") from exc

    def library_policy(self, db, pid):
        return scope.Policy(
            tool_scope.status(db, pid, self)["enabled"],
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
        if self.require_confirmation and req.recipient_revision is None:
            raise Denied("请先确认此课程的模型接收方")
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
        if not tool_scope.status(db, pid, self)["enabled"] and (
            req.source
            or req.attachment_ids
            or req.import_id
            or req.material_ids
            or req.question_id
            or req.parent_run_id
        ):
            raise Denied("请先核对聊天模型接收方并授权私人来源")
        explicit = super().pin(db, pid, req)
        if (
            req.web_requested
            and not req.auto_summary
            and not chat_context.materials_only(db, pid, req)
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
        return bool(self.web_accepting and self.tool_catalog and self.tool_catalog.get("web_fetch"))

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
        except Failure:
            return False

    def publish_evidence(self, db, pid, tid, reply, passages) -> Publication:
        if reply.get("citations"):
            pinned = tool_scope.pin(db, pid, tid, self.model.route_id)
            return chat_evidence.publish(db, pinned, reply)
        return Publication(*self.result(reply, passages))

    def result(self, reply: dict, passages: list[dict]) -> tuple[str, list[dict]]:
        # These server-authored limitations may be published even when a search returned
        # passages. A model's uncited prose cannot take that path.
        if reply.get("kind") == "limitation" and reply["text"] in {
            _MISSING,
            _UNREAD,
            _UNSUPPORTED,
            _ANSWER_INVALID,
            _REVIEW_INVALID,
            SAVED_UNVERIFIED,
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


def delivery_outcome(delivery: Delivery) -> Outcome:
    return Outcome(
        reply=dict(kind="general", text=delivery.text, citations=[]),
        completion_reason=delivery.reason,
    )


def _gap(text: str = _MISSING) -> Outcome:
    return Outcome(
        reply={"kind": "limitation", "text": text, "citations": []},
        completion_reason="unverified_evidence" if text == _UNSUPPORTED else "missing_evidence",
    )


def missing_evidence(packet: dict) -> Outcome:
    if learning.empty_material_scope(packet):
        return _gap("本轮没有可核对的资料。请选择包含原文的资料库，或先添加资料再试。")
    return _gap()


def unread() -> Outcome:
    return Outcome(
        reply=dict(kind="limitation", text=_UNREAD, citations=[]),
        completion_reason="partial",
    )


def unverified(reason: str) -> Outcome:
    """Only a server-selected limitation can end a failed delivery."""
    text = _ANSWER_INVALID if reason == "answer_shape" else _REVIEW_INVALID
    return Outcome(
        reply=dict(kind="limitation", text=text, citations=[]),
        completion_reason="unverified_evidence",
    )


def _digest(packet: dict) -> str:
    # Canonical object keys, but preserve all ordered claims, citations and evidence.
    return hashlib.sha256(json.dumps(packet, sort_keys=True, allow_nan=False).encode()).hexdigest()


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
            reuse_reads=True,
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
    neutral_question = None
    if frozen.get("question") is not None:
        from .jobs import request_clarification

        _, neutral = request_clarification()
        neutral_question = neutral["text"]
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
        may_use_memory=not frozen.get("materials_only")
        and (frozen.get("tool_scope") or {}).get("memories") is not None,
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
        neutral_question=neutral_question,
    )


def _stage(
    execution: Execution,
    step: str,
    stage: str,
    context: dict,
    *,
    max_tokens: int,
    reasoning_effort: ReasoningEffort | None,
    parents: tuple[str, ...],
    goal: dict,
    repair: dict | None = None,
    correction_keys: tuple[str, ...] = (),
) -> tuple[dict, dict | None]:
    sent_digest = None
    sent_packet = None

    def review_packet(passages):
        # Send bounded original text, its identity and, for a table, the sheet name.
        # Review sees the same authorized window as the writer, in first-hit order.
        shown = _eligible_passages(passages, context)
        packet = context | {"passages": [_model_passage(p) for p in shown]}
        # A live paragraph can contain several valid sentences. Identify the one originally
        # published only if that exact slice is in the current authorized model window.
        saved_quotes = packet.pop("previous_quotes", [])
        by_id = {p["id"]: p["text"] for p in packet["passages"]}
        previous = [q for q in saved_quotes if q["quote"] in by_id.get(q["passage_id"], "")]
        if previous and context["source_required"]:
            packet["previous_quotes"] = previous
        packet = tool_steps.fit_packet(packet, stage)
        if any(
            r.get("kind") == "question" and not r.get("complete")
            for r in packet.get("tool_results", ())
        ):
            raise Failure("uncited_answer")
        if not chat_evidence.in_window(packet, packet["citations"]):
            raise Failure("uncited_answer")

        if len(encode_context(packet)) > MAX_CONTEXT_CHARS:
            raise Failure("model_input_budget_exhausted")
        return packet

    def invoke(passages, *, max_tokens, before_send, on_usage):
        nonlocal sent_digest, sent_packet
        model = execution.ports.model
        if model is None:
            raise Failure("model_disabled")
        sent_packet = packet = review_packet(passages)
        sent_digest = _digest(packet)
        if repair is not None and repair["review_digest"] != sent_digest:
            raise Failure("scope_changed")

        def record(db):
            tool_steps.record_inputs(db, execution.tid, step, packet, parents=parents)

        def invalid(stage, reason):
            # No unchecked verdicts survive. Coverage and syntax are the same
            # single opportunity for this answer, even after process recovery.
            return dict(
                review_error=stage,
                review_digest=sent_digest,
                issue=dict(stage=stage, reason=reason, used=int(repair is not None)),
            )

        try:
            reply = model.stage(
                stage,
                packet if repair is None else packet | {"repair_review": repair["review_error"]},
                max_tokens=max_tokens,
                before_send=partial(before_send, record=record),
                on_usage=on_usage,
                **({"reasoning_effort": reasoning_effort} if reasoning_effort is not None else {}),
            )
        except ModelFailure as exc:
            if exc.issue == "json/shape" and exc.reason == "model_output_invalid":
                return invalid("verify_shape", exc.reason)
            if repair is not None and exc.reason in {
                "model_refused",
                "model_output_truncated",
                "model_output_invalid",
            }:
                raise Failure(exc.reason, stage="verify_shape", used=1) from None
            raise Failure(
                "external_result_unknown" if exc.reason == "model_result_unknown" else exc.reason,
                stage="verify_shape" if exc.reason == "model_output_invalid" else None,
            ) from None
        try:
            result = _validated(stage, reply, packet)
        except Failure as exc:
            if exc.stage != "verify_shape":
                raise
            return invalid("verify_shape", exc.reason)
        review = SupportReview.model_validate(result)
        if not review.covers(len(packet["claims"]), len(packet["citations"])):
            return invalid("verify_coverage", "incomplete")
        # An aside can obscure whether the retained facts answer the
        # request (e.g. an unsupported description of the search summary
        # next to a cited page). Recheck coverage once, never infer success
        # from an optional label. A second partial review remains partial.
        if (
            repair is None
            and review.answers_question
            and review.partial
            and not review.answer_basis
            and any(c.verdict == "supported" for c in review.checks)
            and any(
                c.verdict == "unknown"
                and (
                    c.supplemental
                    or (
                        packet.get("citation_kinds") == ["page"]
                        and "摘要" in packet["claims"][c.claim]
                        and "摘要" not in packet["current"]
                    )
                )
                and not c.sources
                and not c.requires_full_scope
                for c in review.checks
            )
        ):
            return invalid("verify_coverage", "incomplete")
        return result | {"review_digest": sent_digest}

    result = execution.model(
        step,
        invoke,
        max_tokens=max_tokens,
        authorized=lambda db: execution.review_goal(db) == goal,
        correction_keys=correction_keys,
    )
    execution.require_settled()
    if "review_error" in result and (
        result["review_error"] not in ("verify_shape", "verify_coverage")
        or result.keys() - {"issue"} != {"review_error", "review_digest"}
    ):
        raise Failure("model_output_invalid")
    if sent_digest is None and "review_digest" in result:
        # A completed slot bypasses invoke. Validate its original inputs before
        # reusing either the verdict or a saved correction request.
        sent_packet = review_packet(execution.passages(for_model=True))
        sent_digest = _digest(sent_packet)
        if sent_digest != result["review_digest"]:
            raise Failure("scope_changed")
    return result, sent_packet


def _file_evidence(packet):
    return any(
        o["data"].get("kind") == "file" and o["data"].get("text")
        for o in packet.get("tool_results", ())
    )


def _requested_document(db, editions, source, current, *, comparison):
    mid, name = source["material_id"], source["name"]
    if editions.get(mid) != source["version"]:
        return False
    if mid in current or len(editions) == 1:
        return True
    if name not in current:
        # A comparison may name the documents without their extensions. Require
        # an explicit, unambiguous title inside the same authorized catalog.
        if not comparison or not isinstance(editions, library.LibraryEditions):
            return False
        stem, _, ext = name.rpartition(".")
        if (
            not stem
            or not ext
            or not re.search(
                r"(?:^|[《“、，和与及跟拿\s]|核对|对一下|对照|比对|比较|对比)"
                + re.escape(stem)
                + r"(?=$|[》”、，。和与及\s]|(?:逐项)?(?:比对|核对|比较|对照|对比))",
                current,
            )
        ):
            return False
        matches = library.file_page(db, editions, stem, 0)
        exact = [f["id"] for f in matches["files"] if f["name"].rsplit(".", 1)[0] == stem]
        return matches["next_offset"] is None and exact == [mid]
    if isinstance(editions, library.LibraryEditions):
        matches = library.file_page(db, editions, name, 0)
        exact = [f["id"] for f in matches["files"] if f["name"] == name]
        return matches["next_offset"] is None and exact == [mid]
    return True


def _reviewed_file(db, pinned, packet, source) -> str | None:
    """A quote proves its slice. An omission needs the entire pinned version in this review."""
    path, fid, version = source["path"], source["file_id"], source["version"]
    if path not in packet["current"]:
        return None
    return _read_entire_file(db, pinned, packet, path, fid, version)


def _read_entire_file(db, pinned, packet, path, fid, version):
    slices = sorted(
        (data["offset"], data["text"])
        for item in packet["tool_results"]
        if not item.get("truncated")
        and (data := item["data"]).get("kind") == "file"
        and (data["path"], data["file_id"], data["version"]) == (path, fid, version)
    )
    try:
        original = file_store.Validation(pinned).verify(db, fid, version, want_text=True)
    except FileNotFoundError:
        return None
    end = 0
    for offset, fragment in slices:
        if offset > end or not original.startswith(fragment, offset):
            return None
        end = max(end, offset + len(fragment))
    return original if end == len(original) else None


def _reviewed_sources(
    execution, packet, sources, page, *, pinned_materials=None
) -> dict[int, dict]:
    """Check full coverage separately for each distinct pinned edition."""
    if not packet or packet.get("selected_passage"):
        return {}
    shown = {p["id"]: p["text"] for p in packet["passages"]}
    covered = {}
    groups = {}
    files = []
    for source in sources:
        if "file_id" in source:
            files.append(source)
        elif page is None or source["page"] == page:
            groups.setdefault(source["material_id"], []).append(source)
    with closing(execution.open_db()) as db:
        db.execute("BEGIN")
        pinned = tool_scope.pin(db, execution.pid, execution.tid, execution.ports.model.route_id)
        ctx, verified, _ = tool_scope.require(db, pinned, "publish", ())
        editions = verified if verified is not None else ctx["editions"]
        owner = verified if verified is not None else execution.pid
        for source in files:
            if body := _reviewed_file(db, pinned, packet, source):
                covered[source["citation_index"]] = source | {"body": body}
        for group in groups.values():
            first = group[0]
            if len({(s["version"], s["parser_version"]) for s in group}) != 1:
                continue
            if not _requested_document(
                db,
                editions,
                first,
                packet["current"],
                comparison=len(groups) > 1
                or bool(files)
                or bool(pinned_materials is not None and supplied_notes(packet["current"])),
            ):
                continue
            if pinned_materials is not None:
                pinned_materials.add(first["material_id"])
            if contents := _reviewed_passages(db, owner, first, page, shown):
                covered.update((s["citation_index"], s | {"contents": contents}) for s in group)
    return covered


def _reviewed_passages(db, owner, source, page, shown) -> dict[str, str]:
    """Keep the exact verified texts in memory for counterevidence checks."""
    contents = {}
    mid, version, parser = source["material_id"], source["version"], source["parser_version"]
    if not parser:
        return {}
    try:
        info = library.edition_info(db, owner, mid, version, parser=parser)
        pages = range(1, info["pages"] + 1) if page is None else (page,)
        if not pages or len(pages) > len(shown) or info.get("historical"):
            return {}
        issues = library.page_issues(db, owner, mid, version, parser=parser)
        if any(issue.get("page") in (None, page) or page is None for issue in issues):
            return {}
        for number in pages:
            blocks = library.unit_contents(db, owner, mid, version, number, parser=parser)
            if any(b["evidence_use"] != "eligible" for b in blocks):
                return {}
            expected = {b["id"]: b["text"] for b in blocks}
            if not covers_scope(expected, shown):
                return {}
            contents.update(expected)
    except (FileNotFoundError, KeyError, ValueError):
        return {}
    return contents


def _comparison_excerpts(packet, reviewed, materials, files, basis):
    """Reopen the original paragraph and consecutive file rows, never join unrelated fragments."""
    # split_pair has already checked the source identities.
    if any(not f.get("body") for f in files):
        return None
    source = materials[0]
    full = next((p["text"] for p in reviewed["passages"] if p["id"] == source["passage_id"]), None)
    if not full or len(full) > 1600:
        return None
    rows = sorted(files, key=lambda f: f["offset"])
    first = rows[0]
    body = first["body"]
    file = dict(file_id=first["file_id"], version=first["version"])
    separators = []
    for left, right in pairwise(rows):
        end = left["offset"] + len(left["quote"])
        if body[end : right["offset"]] != "\n":
            return None
        separators.append(file | dict(offset=end, quote="\n"))
    last = rows[-1]
    excerpt = body[first["offset"] : last["offset"] + len(last["quote"])]
    if len(excerpt) > 1600:
        return None
    refs = [
        dict(passage_id=source["passage_id"], quote=full),
        file | dict(offset=first["offset"], quote=excerpt),
    ]
    if not all(chat_evidence.in_window(p, refs) for p in (packet, reviewed)):
        # Each published quote needs its own read receipt. Compare across reads
        # only if both windows also show every intervening newline.
        refs[1:] = [file | dict(offset=r["offset"], quote=r["quote"]) for r in rows]
        if not all(chat_evidence.in_window(p, refs + separators) for p in (packet, reviewed)):
            return None
    text = literal_comparison(
        reviewed["current"],
        source | {"quote": full},
        first | {"quote": excerpt},
        basis,
        reviewed["passages"],
        adopted=[s["quote"] for s in materials],
    )
    if text:
        return text, refs
    return None


def _comparison_proof(packet, materials, file, claims, core, supported):
    """Find one complete passage that proves the comparison without any side notes."""
    matches = []
    body = (file or {}).get("body") or ""
    for source in materials:
        refs = {source["citation_index"]}
        if file:
            refs.add(file["citation_index"])
        direct = [i for i in sorted(core) if set(supported[i]) <= refs]
        if len(direct) < 2 or {n for i in direct for n in supported[i]} != refs:
            continue
        # Never discard substantive evidence, even when the model says it is
        # only context. All visible passages still enter the contradiction check.
        if any(
            not comparison_heading(other["quote"], body)
            for other in materials
            if other is not source
        ):
            continue
        basis = "\n".join(claims[i] for i in direct)
        result = literal_comparison(packet["current"], source, file, basis, packet["passages"])
        if result:
            matches.append((result, refs))
    return matches[0] if len(matches) == 1 else None


def _same_comparison(packet, path):
    # Previous quotes are pooled. Never use a different passage to settle
    # a follow-up; only a page clarification can intervene after the file.
    if len({ref["passage_id"] for ref in packet.get("previous_quotes", ())}) != 1:
        return False
    prompt = comparison_prompt(packet.get("history", []))
    return bool(prompt and names_one_file(prompt, path))


def _presence_evidence(db, pinned, packet, checked):
    """Cross-check a positive lookup against an adopted, still visible passage."""
    editions = {(s["file_id"], s["version"], s["path"]) for s in checked.file_sources}
    if len(editions) > 1 or len(checked.sources) > 1 or checked.external_sources:
        return None
    if len({q["passage_id"] for q in packet.get("previous_quotes", ())}) != 1:
        return None
    prior = comparison_prompt(packet.get("history", []))
    if not prior:
        return None
    pasted = supplied_notes(prior)
    if editions:
        ((fid, version, path),) = editions
        if not _same_comparison(packet, path):
            return None
        body = _read_entire_file(db, pinned, packet, path, fid, version)
        if not body or (pasted and pasted != body.rstrip("\n")):
            return None
        label = f"《{path}》"
        # A formula and its legend can be separate citations to one file.
        # Match whole entries within each slice, never across their boundaries.
        slices = [
            (f["quote"], checked.citations[f["citation_index"]]) for f in checked.file_sources
        ]
    elif pasted and checked.sources and not _file_evidence(packet):
        # The user's own text can establish presence in the supplied copy,
        # never a claim about the contents or version of a workspace file.
        body = pasted
        slices = [(pasted, None)]
        label = "你提供的原文"
    else:
        return None
    choices = {}
    current = checked.citations[checked.sources[0]["citation_index"]] if checked.sources else None
    for ref in packet.get("previous_quotes", ()):
        # A later question may cite just the definition within the original
        # sentence. Never substitute a different passage or a different fact.
        if current and (
            ref["passage_id"] != current["passage_id"] or current["quote"] not in ref["quote"]
        ):
            continue
        if not chat_evidence.in_window(packet, [ref]):
            continue
        for quote, file_ref in slices:
            value = shared_entry(
                packet["current"], body, quote, ref["quote"], visible=packet["passages"]
            )
            if value and (not current or value in current["quote"]):
                choices.setdefault(value, [file_ref, ref] if file_ref else [ref])
    if len(choices) != 1:
        return None
    ((value, refs),) = choices.items()
    evidence = chat_evidence.verify_refs(db, pinned, refs, action="send")
    return _entry_answer(label, value, evidence.citations)


def _entry_answer(label, value, refs):
    return Outcome(
        reply=dict(
            text=f"这一项没有漏。{label}和所引资料都写明了“{value}”。",
            citations=refs,
            indices=list(range(len(refs))),
            material_required=True,
        )
    )


def _previous_page(db, execution, packet, pinned, checked, *, quote):
    """A pooled history quote may belong to an older turn. Require the immediate parent."""
    from . import jobs

    parent, visible = db.execute(
        """SELECT parent, json_extract(context, '$.history_ids[#-1]')
        FROM runtime_chat_context WHERE turn_id=?""",
        (execution.tid,),
    ).fetchone()
    if not parent:
        return None
    if (
        parent != visible
        or not packet.get("history")
        or not packet["history"][-1].get("reply")
        or len(checked.citations) != 1
        or len(checked.sources) != 1
    ):
        return _gap(_UNSUPPORTED)
    previous = json.loads(jobs.load(db, execution.pid, parent)["output"] or "{}")
    # Multiple excerpts from one workspace file version still leave
    # only the single material quotation with a page of its own.
    files = previous.get("file_sources", ())
    if (
        previous.get("text") != packet["history"][-1]["reply"]
        or len(previous.get("sources", ())) != 1
        or previous.get("external_sources")
        or len({(f["file_id"], f["version"], f["path"]) for f in files}) > 1
        or any("page" in f or "locator" in f for f in files)
    ):
        return _gap(_UNSUPPORTED)
    # An excerpt may be shorter on a follow-up. Reopen the *entire*
    # previous quote so shortening a condition never changes its meaning.
    (old,) = previous["sources"]
    (current,) = checked.citations
    original = current | {"quote": old["quote"]}
    if (
        current["quote"] not in old["quote"]
        or original not in packet.get("previous_quotes", ())
        or not chat_evidence.in_window(packet, [original])
    ):
        return _gap(_UNSUPPORTED)
    # Compare at the original position, then publish the sole citation at index zero.
    checked = chat_evidence.verify_refs(
        db, pinned, [original], action="send", indices=[old.get("citation_index")]
    )
    if checked.sources != [old]:
        return _gap(_UNSUPPORTED)
    text = cited_page_reply(checked.sources[0], quote=quote)
    if not text:
        return _gap(_UNSUPPORTED)
    return Outcome(
        reply=dict(text=text, citations=checked.citations, indices=[0], material_required=True)
    )


def _published_file(ex, db, goal, effect):
    if ex.review_goal(db) != goal:
        raise Failure("scope_changed")
    proof = next(
        (p for p in writes.committed(db, ex.tid) if p["effect_id"] == effect["effect_id"]), None
    )
    if (
        not proof
        or proof["project_id"] != ex.pid
        or proof["operation"] != effect["operation"]
        or proof["path"] != effect["target"]
        or proof["version"] != effect["version"]
    ):
        return None
    writes.check_published(db, proof)
    return proof


def _saved_excerpt(ex, goal, sources, claims, scoped, review, reviewed):
    """Report a committed citation, never the stronger claim about the entire source."""
    effects = goal.get("effects", ())
    if (
        len(effects) != 1
        or effects[0]["operation"] != "create"
        or goal.get("declined")
        or not reviewed
        or not review.partial
        or any(c.verdict == "contradicted" for c in review.checks)
    ):
        return None
    (source,) = sources
    quote = source["quote"]
    if not any(quote in claims[i] for i in scoped):
        return None
    if not any(
        p["id"] == source["passage_id"] and quote in p["text"] for p in reviewed["passages"]
    ):
        return None
    with closing(ex.open_db()) as db:
        db.execute("BEGIN")
        proof = _published_file(ex, db, goal, effects[0])
        if not proof or json.loads(proof["sources"]) != sources:
            return None
    return f"文件引用的原文为「{quote}」"


def _partial_from_read_pages(draft: dict, passages: list[dict], facts: tuple) -> bool:
    """Only admit a draft to normal review. Search hits and earlier quotes are not page reads."""
    if not draft.get("partial") or not draft["citations"]:
        return False
    last = facts[-1]
    missing = last.data.get("page_ref")
    if last.kind != "material_page" or not missing or missing["view"] != "text":
        return False
    # The fitted host facts retain passage IDs that are hidden in the public tool results.
    read = {
        ref
        for fact in facts
        if fact.kind == "material_page" and fact.status == "text"
        for ref in fact.refs
    }
    eligible = {
        p["id"]
        for p in passages
        if "passage:" + p["id"] in read
        and p["material_id"] == missing["material_id"]
        and p["version"] == missing["version"]
        and p["page"] != missing["page"]
    }
    return all(c.get("passage_id") in eligible for c in draft["citations"])


def _finish(
    execution: Execution,
    packet: dict,
    *,
    facts: tuple,
    output_cap: int,
    reasoning_effort: ReasoningEffort | None,
    answer_policy: str,
    draft: dict,
    goal: dict,
    parent: str,
    receipt: Delivery | None = None,
    unread: bool = False,
    prior: tuple[BoundTool, ...] = (),
) -> Outcome:
    def source_gap(reason: str):
        execution.record_issue(parent, "source", reason)
        return _gap(_UNSUPPORTED)

    material_required = packet["source_required"]
    public_hits = list(chat_web.observations(packet))
    passages = _eligible_passages(execution.passages(), packet)
    observations = [o["data"] for o in packet.get("tool_results", [])]
    page_error = observations[-1].get("page_error") if observations else None
    if page_error:
        if page_error != "no_text":
            return _gap(_PAGE_MISSING)
        if not _partial_from_read_pages(draft, passages, facts):
            return _gap(_PAGE_NO_TEXT)
    text_only = [o for o in observations if o.get("status") == "vision_unavailable"]
    if text_only:
        if not passages or not any(o.get("passage_count") for o in text_only):
            return _gap(page_vision.UNAVAILABLE)
        packet = packet | {"source_required": True}
    if (
        not learning.exclusive(packet)
        and any(o.get("interpretation") and o.get("page_ref") for o in observations)
        and not passages
    ):
        packet = packet | {"source_required": False}
    if packet["source_required"] and not passages:
        return missing_evidence(packet)
    file_evidence = _file_evidence(packet)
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
    web_gap = not public_hits and (
        web_failure is not None
        or any(
            item["slot"].startswith("external.")
            and ("reason" in item["data"] or "hits" in item["data"])
            for item in packet.get("tool_results", ())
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
        packet = packet | {"source_required": True, "material_required": material_required}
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
        if (
            not packet.get("attachments")
            and not packet.get("external_conversation")
            and learning.attributes_to_material(draft["text"])
        ):
            return source_gap("missing")
        # A default library makes tools available even in ordinary conversation.
        # Only actual directory or page observations can imply an uncited lookup.
        if any(
            item.get("kind") in {"directory", "material_page"}
            for item in packet.get("tool_results", ())
        ) and claims_absence(draft["text"]):
            return source_gap("missing")
        if any(o.get("kind") in {"file_list", "file_status", "file"} for o in observations) and any(
            claims_file_content(claim) for claim in answer_claims(draft["text"])
        ):
            return source_gap("missing")
        if draft["citations"]:
            return source_gap("invalid")
        return delivery_outcome(
            reviewed_answer(
                goal,
                draft,
                draft["text"],
                absence_verified=False,
                review_gap=web_gap,
                limitation=_WEB_NO_EVIDENCE if web_gap else _PARTIAL,
                receipt=receipt,
                unread=_UNREAD if unread else None,
            )
        )

    # Normalize quotes against the same visible text that the model saw. Publication
    # independently reopens the original rows and rechecks the final reference identities.
    try:
        text = draft["text"]
        if public_hits and chat_web.contains_model_link(text):
            return source_gap("invalid" if draft["citations"] else "missing")
        with closing(execution.open_db()) as db:
            db.execute("BEGIN")
            pinned = tool_scope.pin(
                db, execution.pid, execution.tid, execution.ports.model.route_id
            )
            proposed = draft["citations"]
            if learning.exclusive(packet) and (
                not proposed or any("passage_id" not in ref for ref in proposed)
            ):
                return source_gap("missing")
            if not proposed:
                if (
                    answer_policy == "review_citations"
                    and material_required
                    and file_evidence
                    and not (public_hits or web_gap or receipt or unread or draft["partial"])
                    and standalone_question(goal, draft)
                    and (pair := chat_evidence.explicit_entry(packet))
                ):
                    file, ref, title = pair
                    checked = chat_evidence.verify_refs(db, pinned, [file, ref], action="send")
                    source = checked.sources[0]
                    path = checked.file_sources[0]["path"]
                    ctx, editions, _ = tool_scope.require(db, pinned, "send", ())
                    if (
                        title in {source["name"], source["name"].rsplit(".", 1)[0]}
                        and _requested_document(
                            db,
                            editions if editions is not None else ctx["editions"],
                            source,
                            packet["current"],
                            comparison=True,
                        )
                        and _read_entire_file(
                            db, pinned, packet, path, file["file_id"], file["version"]
                        )
                        and chat_evidence.in_window(packet, checked.citations)
                    ):
                        return _entry_answer(f"《{path}》", ref["quote"], checked.citations)
                return source_gap("missing")
            if answer_policy == "review_citations":
                proposed = chat_evidence.normalize_file_quotes(packet, proposed)
            checked = chat_evidence.verify_refs(db, pinned, proposed, action="send")
            if answer_policy == "review_citations" and checked.sources and file_evidence:
                aligned = chat_evidence.align_comparison(packet, checked.citations, text)
                if aligned != checked.citations:
                    checked = chat_evidence.verify_refs(db, pinned, aligned, action="send")
            in_window = chat_evidence.in_window(packet, checked.citations)
            if (
                in_window
                and material_required
                and not page_error
                and not (receipt or unread)
                and standalone_question(goal, draft)
            ):
                # A page-only lookup is answered from the published record.
                # The model's uncertainty cannot change its recorded location.
                if request := page_followup(goal["current"]):
                    location = _previous_page(
                        db, execution, packet, pinned, checked, quote=request == "quote"
                    )
                    if location:
                        return location
                elif not draft["partial"] and (
                    evidence := _presence_evidence(db, pinned, packet, checked)
                ):
                    return evidence
        if material_required and not checked.sources:
            return source_gap("missing")
        if not in_window:
            return source_gap("outside_window")
    except Failure as exc:
        if exc.reason not in {"model_output_invalid", "uncited_answer"}:
            execution.record_issue(parent, "source", "unavailable")
            raise
        return source_gap("invalid")
    citations = checked.citations
    join_citations = answer_policy == "review_citations"
    if join_citations and len(checked.sources) == 1 and not checked.external_sources:
        text = comparison_location(goal["current"], text, checked.sources[0], checked.file_sources)
    claims = answer_claims(
        text,
        legacy=answer_policy == "legacy",
        join_items=join_citations or answer_policy == "review_lists",
        join_citations=join_citations,
    )
    if not 1 <= len(claims) <= 32:
        execution.record_issue(parent, "answer_shape", "claim_count")
        return _gap(_UNSUPPORTED)
    levels = checked.levels()
    # A citation instruction isn't a second question. Bind it to the
    # original search receipt and the exact page supplied to both stages.
    lookup_page = None
    excerpt = None
    if (
        "page" in levels.values()
        and not (
            receipt
            or unread
            or material_required
            or file_evidence
            or passages
            or web_gap
            or draft["partial"]
        )
        and standalone_question(goal, draft)
    ):
        lookup_page = chat_web.single_lookup_page(checked.external_sources, packet, prior)
        if (
            join_citations
            and lookup_page is not None
            and set(levels.values()) <= {"page", "summary"}
        ):
            page = next(s for s in checked.external_sources if s["citation_index"] == lookup_page)
            excerpt = chat_web.lookup_quote(page, packet, prior, claims, levels=levels)
            if excerpt:
                # Number the retained page once for review, publication and
                # replay. Keep the full search/fetch receipts in the packet.
                checked = chat_evidence.CheckedRefs(
                    citations=[citations[lookup_page]],
                    sources=[],
                    file_sources=[],
                    external_sources=[page | {"citation_index": 0}],
                )
                citations = checked.citations
                levels = checked.levels()
                lookup_page = 0
                text = excerpt
                claims = [excerpt]
    context = packet | {"claims": claims, "citations": citations}
    if checked.external_sources:
        # Bind to verified citations in review order, not search or fetch order.
        context["citation_kinds"] = [levels[i] for i in range(len(citations))]
    review_step = "verify." + parent
    check = partial(
        _stage,
        execution,
        stage="verify",
        context=context,
        parents=(parent,),
        goal=goal,
        max_tokens=output_cap,
        reasoning_effort=reasoning_effort,
    )
    decision, reviewed = check(review_step)
    for used_repair in (0, 1):
        if "review_error" in decision:
            if used_repair:
                return unverified("verify")
            review = None
            repair = decision
        else:
            digest = decision.pop("review_digest", None)
            review = SupportReview.model_validate(decision)
            if not review.covers(len(claims), len(citations)):
                execution.record_issue(review_step, "verify_coverage", "incomplete", used_repair)
                return unverified("verify")
            # Revisit a disputed file excerpt only with the original inputs.
            # A second unknown still removes the claim and leaves the gap.
            if used_repair or not (
                digest
                and levels == {0: "file"}
                and standalone_question(goal, draft)
                and not draft.get("partial")
                and review.unresolved_basis()
            ):
                break
            repair = dict(review_error="verify_coverage", review_digest=digest)

        key = corrections.key(goal["task_id"], goal["revision"], "verify", "", "invalid")
        target = review_step + ".repair"
        # A spent key only permits replay of this repair's own receipt.
        if key in execution.spent_corrections() and not execution.checkpoint(
            target, correction_key=key
        ):
            if review is None:
                return unverified("verify")
            break
        try:
            decision, reviewed = check(target, repair=repair, correction_keys=(key,))
        except Failure as exc:
            # Keep a valid first review if the gateway denies the optional call.
            if review is None or exc.reason != "budget_exhausted":
                raise
            execution.require_settled()
            break
        if review is not None:
            execution.record_issue(review_step, "verify_coverage", "incomplete", 0)
        review_step = target
    if lookup_page is not None:
        page = next(s for s in checked.external_sources if s["citation_index"] == lookup_page)
        if not chat_web.whole_page(page, packet, reviewed):
            if excerpt:
                return unverified("verify")
            lookup_page = None
    if (
        levels == {0: "summary"}
        and len(public_hits) == 1
        and not (receipt or unread or material_required or file_evidence or passages)
        and standalone_question(goal, draft)
        and all(postfix_supported(claims[item.claim], item.sources) for item in review.checks)
    ):
        result = chat_web.summary_result(
            checked.external_sources[0], packet, reviewed, prior, review
        )
        if result:
            answer, reason = result
            return Outcome(
                reply=dict(text=answer, citations=citations, indices=[0], material_required=False),
                completion_reason=reason,
            )

    def deliver(text, used, *, absence_verified=False, review_gap=False, limitation=_PARTIAL):
        delivery = reviewed_answer(
            goal,
            draft,
            ("当前无法看图，以下仅根据可读文字作答。\n" if text_only else "") + text,
            absence_verified=absence_verified,
            review_gap=review_gap or web_gap,
            limitation=limitation,
            receipt=receipt,
            unread=_UNREAD if unread else None,
        )
        return Outcome(
            reply={
                "text": delivery.text,
                "citations": [citation for i, citation in enumerate(citations) if i in used],
                "indices": sorted(used),
                "material_required": material_required,
            },
            completion_reason=delivery.reason,
        )

    supported = supported_claims(review, len(claims), len(citations))
    originals = {p["id"]: p["text"] for p in passages}
    literal_topics = set()
    for i, refs in list(supported.items()):
        if join_citations and not postfix_supported(claims[i], refs):
            del supported[i]
        elif not matches_evidence(claims[i], {levels[n] for n in refs}):
            if (
                material_required
                and not (public_hits or file_evidence or _FILE_REPORT.search(claims[i]))
                and len(refs) == 1
                and literal_material_topic(claims[i], citations[refs[0]], originals)
            ):
                literal_topics.add(i)
            else:
                del supported[i]
    scoped = {
        item.claim
        for item in review.checks
        if item.claim in supported
        and (
            item.requires_full_scope
            or claims_absence(
                claims[item.claim],
                (
                    (citations[n]["quote"], originals[citations[n]["passage_id"]])
                    for n in item.sources
                    if levels[n] == "material"
                ),
                current=reviewed["current"] if reviewed and len(item.sources) == 1 else "",
            )
        )
    }
    confirmed_delta = False
    narrowed_page = False
    field_answered = False
    verified_pair = None
    all_cited = len({n for refs in supported.values() for n in refs}) == len(citations)
    direct_comparison = (
        reviewed
        and len(checked.sources) == len(citations)
        and len({s["passage_id"] for s in checked.sources}) == 1
        and supplied_notes(reviewed["current"])
        and all_cited
        and any(c.verdict == "unknown" for c in review.checks)
    )
    split_pair = (
        len(checked.file_sources) > 1
        and len({s["passage_id"] for s in checked.sources}) == 1
        and len({(s["file_id"], s["version"]) for s in checked.file_sources}) == 1
    )
    literal_candidate = (
        reviewed
        and review.answers_question
        and all_cited
        and "partial" in review.model_fields_set
        and not review.partial
        and not (draft["partial"] or receipt or unread or web_gap or public_hits)
        and len({(s["material_id"], s["version"]) for s in checked.sources}) == 1
        and (split_pair or len(checked.file_sources) <= 1)
        and not checked.external_sources
        and (
            checked.file_sources
            or (len(checked.sources) == 1 and supplied_notes(reviewed["current"]))
        )
        and len(set(review.answer_basis)) >= 2
        and not any(check.verdict == "contradicted" for check in review.checks)
        and (
            split_pair
            or all(
                originals.get(s["passage_id"], "").strip() == s["quote"].strip()
                for s in checked.sources
            )
        )
    )
    comparative = False
    if scoped or direct_comparison or literal_candidate:
        page = requested_page(goal["current"])
        indices = {i for claim in scoped for i in supported[claim]}
        if direct_comparison or literal_candidate:
            indices.update(range(len(citations)))
        sources = [
            s for s in checked.sources + checked.file_sources if s["citation_index"] in indices
        ]
        pinned_materials = set()
        covered = _reviewed_sources(
            execution, reviewed, sources, page, pinned_materials=pinned_materials
        )
        pages = {s["citation_index"]: s for s in checked.external_sources if s["kind"] == "page"}
        comparative = (
            review.answers_question
            and reviewed
            and not reviewed.get("selected_passage")
            and checked.sources
            and checked.sources[0]["material_id"] in pinned_materials
            and not checked.external_sources
            and standalone_question(goal, draft)
            and all_cited
            and not (receipt or unread)
        )
        if comparative:
            others = [s for s in checked.file_sources if s["citation_index"] not in indices]
            if others:
                covered.update(_reviewed_sources(execution, reviewed, others, None))
            comparison = checked.sources + [
                covered.get(s["citation_index"], s) for s in checked.file_sources
            ]
            # Compare the complete target to the quoted list before assessing
            # absence across an entire document. Only publish the bounded,
            # independently reconstructed comparison, never the draft's extras.
            if (
                literal_candidate
                and (scoped or len(supported) < len(claims))
                and (core := set(review.answer_basis)) <= supported.keys()
                and {n for i in core for n in supported[i]} == set(levels)
            ):
                if split_pair:
                    basis = "\n".join(claims[i] for i in sorted(core))
                    pair = _comparison_excerpts(
                        packet, reviewed, checked.sources, comparison[len(checked.sources) :], basis
                    )
                    if pair:
                        answer, citations = pair
                        return deliver(answer, set(range(len(citations))))
                else:
                    file = comparison[-1] if checked.file_sources else None
                    proof = _comparison_proof(
                        reviewed, checked.sources, file, claims, core, supported
                    )
                    if proof:
                        return deliver(*proof)
            passage = next(
                (
                    p["text"]
                    for p in reviewed["passages"]
                    if p["id"] == checked.sources[0]["passage_id"]
                ),
                "",
            )
            if (
                len(checked.sources) == len(citations)
                and len({s["passage_id"] for s in checked.sources}) == 1
                and review.answer_basis
            ):
                for check in review.checks:
                    i = check.claim
                    if not (i in scoped or check.verdict == "unknown" and not check.sources):
                        continue
                    # Only a single, actually published excerpt can prove this
                    # fact. Never assemble an artificial quote from fragments.
                    matches = [
                        (s["citation_index"], note)
                        for s in checked.sources
                        if (not check.sources or s["citation_index"] in check.sources)
                        and (note := quoted_terms(reviewed["current"], s, claims[i]))
                    ]
                    if len(matches) == 1:
                        ((index, note),) = matches
                        claims[i] = note
                        supported[i] = [index]
                        scoped.discard(i)
                        text = "\n".join(claims)
        for i in sorted(scoped):
            if (
                comparative
                and i in review.answer_basis
                and (
                    difference := definition_delta(
                        claims[i],
                        reviewed["current"],
                        comparison,
                        cited=supported[i],
                        passage=passage,
                    )
                )
            ):
                claims[i] = difference
                text = "\n".join(claims)
                confirmed_delta = True
                continue
            # A summary supporting another sentence cannot attest to a whole page.
            ids = supported[i]
            if len(ids) == 1 and ids[0] in pages:
                checked_page = chat_web.scoped_page_claim(
                    pages[ids[0]],
                    packet,
                    reviewed,
                    claims[i],
                    allow_outline=any(
                        j not in scoped
                        and (
                            len(citations) == 1
                            or (ids[0] == lookup_page and set(refs) == set(levels))
                        )
                        for j, refs in supported.items()
                    ),
                )
                if not checked_page:
                    del supported[i]
                    continue
                claims[i], narrowed = checked_page
                narrowed_page |= narrowed
                text = "\n".join(claims)
                continue
            refs = [covered[n] for n in supported[i] if n in covered]
            if (
                len(refs) != len(supported[i])
                or conflicts_with_scope(reviewed["current"], refs)
                or conflicts_with_scope(claims[i], refs, page)
            ):
                del supported[i]
                continue
            if any("file_id" in ref for ref in refs):
                if not supports_file_omission(claims[i], refs):
                    del supported[i]
                continue
            if len({ref["material_id"] for ref in refs}) != 1:
                continue
            # Both supported sentences must share the same adopted material and quote.
            companion = ""
            if (
                len(supported) == 2
                and len(citations) == 1
                and all(ids == [0] for ids in supported.values())
                and all(c.claim in supported or c.verdict == "unrelated" for c in review.checks)
                and standalone_question(goal, draft)
            ):
                companion = next(claims[j] for j in supported if j != i)
            evidence = check_missing_field(
                claims[i],
                reviewed["current"],
                refs[0]["contents"],
                [ref["quote"] for ref in refs],
                companion=companion,
            )
            if evidence.text is None:
                del supported[i]
                continue
            if ref := evidence.citation:
                # Publication will revalidate the original identity and quote.
                # Adopt only evidence already in the writer's authorized window.
                if not chat_evidence.in_window(packet, [ref]) or (
                    len(citations) == 5 and ref not in citations
                ):
                    del supported[i]
                    continue
                if ref not in citations:
                    levels[len(citations)] = "material"
                    citations.append(ref)
                # A wholly replaced claim has no use for the original citation.
                prior = [] if evidence.text == ref["quote"] else supported[i]
                supported[i] = [*prior, citations.index(ref)]
                claims[i] = evidence.text
                text = "\n".join(claims)
            if evidence.verified_pair:
                verified_pair = evidence.verified_pair
            field_answered |= evidence.answered
    teaching = teaching_content(
        review,
        claims,
        supported,
        packet.get("delivery", {}),
        citations,
        operation_claims={i for i, claim in enumerate(claims) if _FILE_REPORT.search(claim)},
    )
    supported = teaching.visible
    labels = teaching.labels | {i: "资料原文" for i in literal_topics if i in supported}
    if labels:
        for i, label in labels.items():
            if labels.get(i - 1) != label and not claims[i].startswith(label):
                claims[i] = f"【{label}】{claims[i]}"
        text = "\n".join(claims)
        verified_pair = None
    if not supported:
        # A scoped claim can fail without invalidating the exact quotation
        # attached to the published file. Do not override an incomplete review.
        if receipt and scoped and levels == {0: "material"} and not (unread or web_gap):
            excerpt = _saved_excerpt(
                execution, goal, checked.sources, claims, scoped, review, reviewed
            )
            if excerpt:
                execution.record_issue(review_step, "verdict", "partial", used_repair)
                return deliver(
                    excerpt,
                    {0},
                    review_gap=True,
                    limitation="文件内容和答复是否满足全部要求尚未核实。",
                )
        verdict = "unsupported" if review.answers_question else "off_topic"
        execution.record_issue(review_step, "verdict", verdict, used_repair)
        return _gap(_UNSUPPORTED)
    used = {i for indices in supported.values() for i in indices}
    if material_required and not any(levels[n] == "material" for n in used):
        execution.record_issue(review_step, "verdict", "unsupported", used_repair)
        return _gap(_UNSUPPORTED)
    used_kinds = {levels[n] for n in used}
    limitation = _PARTIAL
    if web_gap:
        limitation = _WEB_NO_EVIDENCE
    elif "page" in used_kinds and used_kinds <= {"page", "summary"}:
        limitation = (
            "本次只读到部分正文，其余内容尚未核实。"
            if any(
                not chat_web.whole_page(s, packet, reviewed)
                for s in checked.external_sources
                if s["kind"] == "page" and s["citation_index"] in used
            )
            else _WEB_PAGE_PARTIAL
        )
    elif used_kinds == {"summary"}:
        limitation = _WEB_PARTIAL
    # The reviewer judges the retained answer, then the host may still reject
    # additional claims on provenance or scope grounds. Neither can erase a gap.
    removed = [check for check in review.checks if check.claim not in supported]
    material_count = len({s["material_id"] for s in checked.sources if s["citation_index"] in used})
    file_count = len(
        {(citations[i]["file_id"], citations[i]["version"]) for i in used if levels[i] == "file"}
    )
    # Only replace the entire draft if both facts survived source checks.
    # An unrelated comment is not a third requirement. A rejected fact is.
    if verified_pair and len(supported) == 2:
        text = verified_pair
        removed = []
        field_answered = True
    else:
        verified_pair = None
    review_gap = narrowed_page or (review.partial and not verified_pair)
    if excerpt and (review.answer_basis != [0] or "partial" not in review.model_fields_set):
        review_gap = True
    if removed:
        review_gap |= len(used) != len(citations) or not (
            review.retained_answer(
                supported,
                single_request=(
                    standalone_question(goal, draft) and single_request(goal["current"])
                )
                or (lookup_page is not None and levels == {0: "page"}),
            )
            or (
                confirmed_delta
                and set(review.answer_basis) <= supported.keys()
                and all(
                    c.verdict == "unrelated"
                    or (
                        c.requires_full_scope
                        and c.verdict == "supported"
                        and set(c.sources) <= used
                        and all(levels[n] == "material" for n in c.sources)
                        and extra_source_note(
                            claims[c.claim], goal["current"], checked.sources[0]["name"]
                        )
                    )
                    for c in removed
                )
            )
            or all(
                optional_comment(
                    claims[check.claim], check, material_count=material_count, file_count=file_count
                )
                for check in removed
            )
        )
    # Keep the unsupported claim out of the answer. A fully quoted page
    # can sometimes name the exact field we couldn't establish, without
    # reclassifying the reviewer's rejected claim as a verified fact.
    if (
        len(claims) == 2
        and len(removed) == 1
        and removed[0].verdict == "unrelated"
        and not removed[0].sources
        and levels == {0: "page"}
        and standalone_question(goal, draft)
        and not (receipt or unread or web_gap)
    ):
        if notice := chat_web.requested_field_notice(
            checked.external_sources[0], packet, reviewed, claims[removed[0].claim]
        ):
            limitation = notice
            review_gap = True
    if packet.get("delivery", {}).get("examples") == "requested" and not teaching.has_example:
        review_gap = True
        limitation = "你要求的自拟例子还没能提供。"
    if review_gap:
        execution.record_issue(review_step, "verdict", "partial", used_repair)
    if removed:
        kept = {i: claims[i] for i in supported}
        # Supply context only for a later verified comparison. This cannot
        # change the review, its gap, or the set of citations being published.
        if (
            review_gap
            and reviewed
            and len(removed) == 1
            and len(used) == len(citations)
            and not (scoped or unread or web_gap or goal.get("declined"))
        ):
            check = removed[0]
            basis = (
                supported[i] for i in review.answer_basis if i in supported and i > check.claim
            )
            context_line = comparison_context(
                check, claims[check.claim], basis, checked.sources, originals, reviewed
            )
            if context_line:
                kept[check.claim] = context_line
        text = "\n".join(kept[i] for i in sorted(kept))
    return deliver(
        text,
        used,
        absence_verified=field_answered
        and not page_error
        and not removed
        and all_cited
        and used_kinds == {"material"},
        review_gap=review_gap,
        limitation=limitation,
    )


def workflow(execution: Execution, request: StepInput) -> Outcome:
    """Only server-frozen chat context is combined with the kernel's acknowledged user reply."""
    from . import chat_context

    with closing(execution.open_db()) as db:
        frozen = chat_context.load(db, execution.pid, execution.tid)
    from study_route.agent.loop import run

    return run(execution, request, frozen)


@dataclass(frozen=True)
class NativeWindow:
    """The authorized observations actually supplied to a decision or final review."""

    host: _ToolHost
    snapshot: dict
    packet: dict
    facts: tuple
    parents: tuple[str, ...]
    trimmed: bool
    permitted_feedback: tuple[dict, ...] = ()
    feedback_keys: frozenset[str] = frozenset()
    repair_materials: frozenset[str] = frozenset()
    file_targets: dict[str, str] = field(default_factory=dict)

    @property
    def digest(self):
        return _digest(self.packet)

    @property
    def answer_key(self):
        return corrections.key(
            self.snapshot["task_id"], self.snapshot["revision"], "answer", "", "shape"
        )

    def field_value(self, results, field):
        """Only an intact, visible answer to this goal can establish a user's choice."""
        return selected_field(field, results, self.snapshot["revision"], window=self)

    @property
    def saved_target(self):
        """Report a proven creation even when the model named the wrong operation."""
        if self.verify and self.snapshot.get("required_effects"):
            effect = applied_file(self.snapshot, self.facts)
            if effect and (
                effect["operation"] == "create"
                or (
                    effect["operation"] == "overwrite"
                    and self.snapshot["required_effects"][0]["operation"] == "create"
                )
            ):
                return effect["target"]
        return None

    @property
    def verify(self):
        return bool(
            self.packet["source_required"]
            or _file_evidence(self.packet)
            or any(chat_web.observations(self.packet))
        )


def exhausted_search(window: NativeWindow) -> Outcome | None:
    """Only a public search and a verified failure can replace a generic stop."""
    packet = window.packet
    hits = list(chat_web.observations(packet))
    if (
        not packet["public_web"]
        or window.trimmed
        or len(hits) != 1
        or window.snapshot.get("needs_input")
        or window.snapshot.get("declined") != {}
        or not standalone_question(window.snapshot, {})
        or any(
            packet.get(k) for k in ("missing", "passages", "attachments", "external_conversation")
        )
        # Neither an unexecuted rewording nor a duplicate fetch changes the
        # one authorized result. Never cite the rejected proposal itself.
        or any(
            item.get("status") != "not_executed"
            or item.get("reason") not in {"duplicate_read", "web_search_not_allowed"}
            for item in window.permitted_feedback
        )
        or not chat_web.only_public_lookup(packet, window.host.prior)
    ):
        return None
    hit = hits[0]
    citation = dict(web_id=hit["id"], quote=hit["text"])
    text = chat_web.failed_page_notice(packet, window.host.prior, **citation)
    if not text:
        return None
    # Publication checks the original receipt and the exact text previously sent.
    return Outcome(
        reply=dict(text=text, citations=[citation], indices=[0], material_required=False),
        completion_reason="missing_evidence",
    )


# For a refusal or a batch of files, use the reconciled outcome of the writes.
# Keep independent prose, including a plan the user chose not to save.
_FILE_REPORT = re.compile(
    r"(?:已|未|没|取消|拒绝|无法|成功)[^。！？\n]{0,16}"
    r"(?:另存|保存|写入|追加|创建|新建|覆盖(?=\s*(?:$|[，。！？；,;《]|原件|原文件|文件|旧版|"
    r"[^。！？\n]{1,100}\.(?:md|txt|csv|json)\b)))"
    r"|(?:另存|保存|覆盖|写入|追加|创建|新建)(?:成功|完成|失败|了)"
    r"|(?:文件|文档|副本|》)[^。！？\n]{0,12}(?:(?:已|未|没|成功)生成|生成(?:成功|完成|失败|了))"
    r"|(?:已|未|没有|没能|成功)生成[^。！？\n]{0,12}(?:文件|文档|副本|《)"
    r"|(?:原件|原文件)(?:未变|没变|不变)|\b(?:saved|overwritten|written)\b",
    re.I,
)


def _confirmed_summary(text: str, count: int) -> bool:
    # A bare successful count has no other path, content or operation to verify.
    numbers = [str(count)]
    if count < 10:
        numbers.append("零一两三四五六七八九"[count])
    quantity = "|".join(numbers)
    return bool(re.fullmatch(rf"(?:全部|所有|(?:{quantity})[份个])文件[都均]?已保存[。！]?", text))


def _file_report(clause: str, confirmed: tuple[str, ...]) -> bool:
    if _FILE_REPORT.search(clause):
        return True
    # The second clause can omit the verb, e.g. "A saved, B failed".
    # A failed exercise or review is not a failed write.
    status = re.fullmatch(r"《?([^《》]+?)》?(?:成功|失败)了?[，。！？；,;]?", clause.strip())
    return bool(status and any(status[1] in (path, path.rsplit(".", 1)[0]) for path in confirmed))


# Direct status reports only. A lesson can legitimately discuss "saved" or
# quote a success message, including how to save a file.
_SAVE_ASSERTION = re.compile(
    r"^(?:(?:我|本次|系统)?已(?:经)?(?:帮你|为你)?(?:把|将)?[^，。！？；\n]{0,22}?"
    r"(?:另存|保存|写入|覆盖|(?:生成|创建)了?(?:文件|文档|副本|《))(?!的)"
    r"|(?:文件|文档|记录|笔记|提纲|副本|《[^》]+》)已(?:经)?(?:另存|保存|写入|创建)(?!的)"
    r"|(?:另存|保存|写入|覆盖)(?:成功|完成)(?!的)"
    r"|(?:I(?: have|['’]ve)? |(?:the |your )?(?:file|document|copy|outline) "
    r"(?:has been |was |is )?)(?:saved|written|overwritten)\b)",
    re.I,
)


# An introductory acknowledgement left alone is not a teaching claim.
_REPORT_LEAD = re.compile(
    r"(?:好[的啊]?|没问题|当然|顺便(?:说一下)?|另外|(?:除)?此[之以]?外|ok(?:ay)?|sure|done|also)[，,；;]?",
    re.I,
)


def _without_reports(claim: str, confirmed: tuple[str, ...] | None) -> str:
    # Keep adjacent teaching clauses. In ordinary chat only remove positive
    # assertions. After a refusal or a batch, the host owns all status reports.
    parts = []
    for clause in re.finditer(r"[^，,；;]*[，,；;]+|[^，,；;]+$", learning.mask_quotes(claim)):
        words = clause[0].lstrip(" \t-*#_")
        if confirmed is None:
            report = _SAVE_ASSERTION.match(words)
        else:
            report = _file_report(words, confirmed)
        if not report:
            parts.append(claim[clause.start() : clause.end()])
        elif parts and _REPORT_LEAD.fullmatch(parts[-1].strip()):
            parts.pop()
    body = "".join(parts).strip()
    if body != claim and body.endswith(("，", ",", "；", ";")):
        body = body[:-1] + "。"
    return body


def _content_only(draft, target, *, declined=False, confirmed=(), status=None):
    """Let the verified receipt speak for the operation, preserving independent content."""
    if draft.get("kind") != "answer":
        return draft
    text = draft["text"]
    copy_target = status.copy_target if status else None
    if copy_target or not (target or declined or confirmed):
        claims = answer_claims(text, join_items=True)
        retained = [body for claim in claims if (body := _without_reports(claim, None))]
        if retained == claims:
            # The copy name is a new outcome. Supply it even when the model
            # omitted the operation entirely. Cited answers get it after review.
            if copy_target and not target and copy_target not in text:
                return draft | {"text": status.text + "\n" + text}
            return draft
        if status and not target:
            retained.insert(0, status.text)
        return draft | {"text": "\n".join(retained)} if retained else {"kind": "insufficient"}
    if confirmed and _confirmed_summary(text, len(confirmed)):
        return draft
    if declined or confirmed:
        claims = answer_claims(text, join_items=True)
        retained = [body for claim in claims if (body := _without_reports(claim, confirmed))]
        if retained == claims:
            return draft
        if confirmed:
            retained.insert(0, f"已核实保存 {len(confirmed)} 份文件。")
        if not retained:
            return {"kind": "insufficient"}
        return draft | {"text": "\n".join(retained)}
    # Other filenames, qualifiers and additional claims still require verification.
    phrases = ["文件已保存", "已保存"]
    if target:
        phrases.extend((f"已保存为《{target}》", f"已保存《{target}》"))
    for phrase in phrases:
        for mark in ("。", "，", "\n"):
            if text.startswith(phrase + mark):
                body = text[len(phrase) + 1 :].strip()
                return draft | {"text": body} if body else {"kind": "insufficient"}
    return draft


def _receipt_summary(window: NativeWindow, raw: dict) -> str | None:
    if (
        raw.get("kind") != "answer"
        or "text" in raw
        or raw.get("citations") != []
        or raw.get("partial", False) is not False
        or window.verify
    ):
        return None
    goal = window.snapshot
    try:
        review = Review.model_validate(raw.get("review"))
    except ValidationError:
        return None
    expected = goal.get("items") or goal.get("required_effects", ())
    quotes = {item.quote for item in review.items}
    if (
        review.revision != goal["revision"]
        or review.missing
        or len(quotes) != len(review.items)
        or len(quotes) != len(expected)
        or any(item.status != "done" for item in review.items)
    ):
        return None
    # With no declaration the single checked quote may include final punctuation.
    if quotes != {item["quote"] for item in expected} and (
        goal.get("items") or quotes != {goal.get("current", goal["original"])}
    ):
        return None
    return receipt_text(goal, window.facts)


def _draft(window: NativeWindow, text: str, *, repair: bool = False) -> dict:
    """Keep plain chat as prose. The correction must be a strict final answer."""
    plan = dict(
        tool_protocol=NATIVE_TOOL_PROTOCOL,
        goal_revision=window.snapshot["revision"],
        source_required=window.packet["source_required"],
    )
    duplicate = False

    def fields(pairs):
        nonlocal duplicate
        try:
            return unique_fields(pairs)
        except ValueError:
            # An example of an action in ordinary prose remains inert text.
            # Never use this lossy parse as an answer or a correction.
            duplicate = True
            return dict(pairs)

    try:
        parsed = json.loads(text, object_pairs_hook=fields)
        structured = isinstance(parsed, dict) and (
            parsed.get("kind") in ("answer", "insufficient")
            or "text" in parsed
            or "citations" in parsed
        )
    except json.JSONDecodeError:
        parsed = None
        structured = re.match(r'^\s*\{\s*"', text) is not None
    except (ValueError, RecursionError):
        raise Failure("model_output_invalid", stage="native") from None
    if not repair and not structured:
        parsed = {"text": text, "citations": []}
    elif duplicate:
        raise Failure("model_output_invalid", stage="native")
    elif isinstance(parsed, dict) and (summary := _receipt_summary(window, parsed)):
        parsed["text"] = summary
    try:
        draft = _validated("answer", parsed, plan)
    except Failure as exc:
        if exc.stage != "answer_shape":
            raise
        # Same atomic receipt as other normalized proposals, with no failed
        # draft, validation details or arbitrary model text.
        return plan | dict(
            answer_error="format",
            window_digest=window.digest,
            issue=dict(stage=exc.stage, reason=exc.reason, used=int(repair)),
        )
    return plan | {"draft": draft}


def _copied_body(args) -> bool | None:
    """Compare literal excerpts only. A paraphrase needs the ordinary content review."""
    quotes = [c["quote"] for c in args["citations"]]
    body = args["content"].strip()
    for index, text in enumerate(quotes, 1):
        if not body:
            return False
        if not body.startswith(text):
            # A different excerpt in this position contradicts the declared order.
            return False if body.startswith(tuple(quotes)) else None
        body = body[len(text) :].removeprefix(f"[{index}]").lstrip("。. \n\t\r")
    return True if not body else None


def incomplete_copy(window, results):
    """A self-review cannot override an observable omission in a committed copy."""
    for entry in results:
        if (
            entry.bound.tool == "write_file"
            and entry.fact.status == "applied"
            and entry.revision == window.snapshot["revision"]
            and entry.node in window.parents
            and entry.bound.arguments["operation"] == "create"
        ):
            args = entry.bound.arguments
            citations = args["citations"]
            if (
                citations
                and all("file_id" in c for c in citations)
                and chat_evidence.in_window(window.packet, citations)
                and _copied_body(args) is False
            ):
                return True
    return False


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

    def resource(self, call, state):
        """Identify a correction by an in-scope server ID, never by arbitrary model text."""
        mid = call.arguments.get("material_id")
        if call.name == "read_material_page" and isinstance(mid, str) and mid in state.editions:
            return "material:" + mid
        fid = call.arguments.get("file_id")
        files = (self.frozen.get("tool_scope") or {}).get("files")
        if call.name == "read_file" and files and isinstance(fid, str):
            ex = self.execution
            with closing(ex.open_db()) as db:
                db.execute("BEGIN")
                ex.review_goal(db)
                grant = tool_scope.pin(db, ex.pid, ex.tid, self.model.route_id)
                if target := file_store.scoped_file_id(db, grant, fid):
                    return "file:" + target
        return None

    @staticmethod
    def _page_target(mid, version, page, offset):
        target = dict(material_id=mid, version=version, page=page)
        # Keep historical page targets unchanged for reads starting at the first passage.
        if offset != 0:
            target["offset"] = offset
        return _digest(target)

    def page_targets(self, data, *, correcting):
        """Only after feedback can a verified read supply a missing page or offset."""
        ref = data["page_ref"]
        page, offset = ref["page"], data.get("offset", 0)
        return {
            self._page_target(ref["material_id"], ref["version"], p, start)
            for p in ((page, None) if correcting else (page,))
            for start in ((offset, None) if correcting else (offset,))
        }

    def rejected_page(self, call, state):
        """A page can narrow what counts as a receipt, never enlarge the repair budget."""
        mid = call.arguments.get("material_id")
        if (
            call.name != "read_material_page"
            or not isinstance(mid, str)
            or mid not in state.editions
        ):
            return None
        page = call.arguments.get("page")
        offset = call.arguments.get("offset", 0)
        # An invalid offset is unknown. It must not alias a valid first read.
        if type(offset) is not int or offset < 0:
            offset = None
        version = state.editions[mid]
        ex = self.execution
        with closing(ex.open_db()) as db:
            db.execute("BEGIN")
            editions = self.ports.guard(db, ex.pid, ex.tid, action="send")
            if not editions or editions.get(mid) != version:
                raise Failure("scope_changed")
            chat_context.check_current_editions(db, editions, {mid})
            if type(page) is int and page >= 1:
                try:
                    info = library.edition_info(db, editions, mid, version)
                except FileNotFoundError:
                    raise Failure("scope_changed") from None
                if page <= info["pages"]:
                    return self._page_target(mid, version, page, offset)
        # A missing or unverifiable number cannot identify a sibling's page.
        return self._page_target(mid, version, None, offset)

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
            authorized=lambda db: self.ports.web_authorized(
                db, self.execution.pid, self.execution.tid
            ),
        )

    def window(
        self,
        state,
        prior,
        results,
        required,
        missing,
        problem,
        feedback=(),
        sent_feedback=0,
        *,
        resolve_files=False,
    ):
        from study_route.agent.completion import operation_states, review_input

        from . import task_inputs

        ex = self.execution
        with closing(ex.open_db()) as db:
            db.execute("BEGIN")
            snapshot = ex.review_goal(db)
            recovery = task_inputs.recover(db, snapshot["task_id"])
            if recovery.pending or recovery.needs_revision:
                raise Failure("scope_changed")
            # Only an exhausted read needs this private identity map. Never include
            # it in the model packet or persist it across authorization changes.
            file_targets = {}
            if resolve_files and (self.frozen.get("tool_scope") or {}).get("files"):
                paths = {
                    i["check"]
                    for i in snapshot["items"]
                    if i["kind"] == "file_slice" and i["check"] == i["quote"]
                }
                if paths:
                    grant = tool_scope.pin(db, ex.pid, ex.tid, self.model.route_id)
                    file_targets = file_store.scoped_file_ids(db, grant, paths)
        # A retired file can invalidate a search phrase, a summary or an earlier
        # question. Rebuild from live inputs, preserving only verified effects.
        original_count = len(results)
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
            tool_protocol=NATIVE_TOOL_PROTOCOL,
            tool_results=host.results,
            missing=list(missing),
            public_web=host.public_web and host.web_authorized,
        )
        if problem:
            packet["blocked"] = problem
        # Earlier feedback can still authorize a complete in-memory pair.
        # Only newly settled gaps belong in this decision's instructions.
        allowed_feedback = tuple(item for node, item, _ in feedback if node in recovery.reused)
        fresh = [
            (item, key) for node, item, key in feedback[sent_feedback:] if node in recovery.reused
        ]
        if fresh:
            packet["tool_feedback"] = [item for item, _ in fresh]

        def review(facts):
            # Only validated declarations from live parent nodes can supply
            # model-generated fields. The private snapshot remains authoritative.
            declarations = [
                item
                for entry, fact in zip(results, facts, strict=True)
                if fact.kind == "goal" and fact.complete and entry.revision == snapshot["revision"]
                for item in entry.bound.arguments["items"]
            ]
            view = review_input(snapshot, facts, declarations=declarations)
            # Preserve the exact input digest for older suspended answer reviews.
            if view is not None and "materials_only" in self.frozen:
                view["delivery"] = learning.delivery_view(
                    current=view["current"],
                    required=required,
                    strict=self.frozen["materials_only"],
                    selected_passage=bool(self.frozen["source"]),
                    operations=operation_states(snapshot, facts),
                )
            return view

        original = review(tuple(r.fact for r in results))
        if original is None:
            raise Failure("egress_denied")
        packet.update(original)
        # Fit after adding the same capped originals the gateway reads at send time.
        passages = _eligible_passages(ex.passages(for_model=True), packet)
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
        fitted, facts = tool_steps.fit_facts(packet, results, frozen=self.frozen)
        fitted.update(review(facts))
        if len(encode_context(fitted)) > MAX_CONTEXT_CHARS:
            raise Failure("model_input_budget_exhausted")
        parents = tuple(r.node for r in results if r.node in recovery.reused)
        trimmed = (
            fitted != packet
            or len(parents) != original_count
            or len(allowed_feedback) != len(feedback)
            or any(result.get("truncated") for result in fitted["tool_results"])
        )
        feedback_keys = frozenset(key for _, key in fresh if key)
        return NativeWindow(
            host,
            snapshot,
            fitted,
            facts,
            parents,
            trimmed,
            allowed_feedback,
            feedback_keys,
            file_targets=file_targets,
        )

    def decide(
        self,
        step,
        window,
        tools,
        seen,
        exchange,
        pairs,
        normalize,
        cap,
        verify,
        *,
        correction_keys: tuple[str, ...] = (),
        tool_budget: tuple[int, int] | None = None,
        repair: bool = False,
        completion: bool = False,
    ):
        ex = self.execution

        def invoke(passages, *, max_tokens, before_send, on_usage):
            if repair:
                live = [_model_passage(p) for p in _eligible_passages(passages, window.packet)]
                expected = window.packet["passages"]
                if live != expected:
                    raise Failure("scope_changed")

            def record(db):
                # A rejected read may have no directory or passage dependencies.
                # Recheck its own edition in the same transaction as dispatch.
                if window.repair_materials:
                    chat_context.check_current_editions(
                        db, self.frozen["editions"], window.repair_materials
                    )
                tool_steps.record_inputs(db, ex.tid, step, window.packet, parents=window.parents)

            try:
                proposal = self.model.decide(
                    dict(
                        facts=window.packet,
                        # Scheduling hints are not part of the immutable evidence window.
                        tool_budget=tool_budget,
                        report_save=bool(window.saved_target),
                        repair_answer=repair,
                        completion=completion,
                        tools=tools,
                        requires_tools=bool(tools),
                        seen=seen,
                        scope_revision=self.scope_revision(window.snapshot),
                        exchange=exchange,
                        registered=frozenset(t.name for t in self.catalog.definitions)
                        if tools
                        else frozenset(),
                        pairs=None if window.trimmed else pairs,
                        permitted_results=(
                            *window.packet["tool_results"],
                            *window.permitted_feedback,
                        ),
                        reasoning_effort=self.frozen.get("reasoning_effort"),
                    ),
                    max_tokens=max_tokens,
                    before_send=partial(before_send, record=record),
                    on_usage=on_usage,
                )
            except ModelFailure as exc:
                if tools and exc.issue == "proposal/format":
                    # Only the gateway can settle this attempt. The loop requires
                    # that settlement before offering a fresh decision.
                    return normalize({"proposal_error": "format"})
                raise Failure(
                    "external_result_unknown"
                    if exc.reason == "model_result_unknown"
                    else exc.reason,
                    stage="native",
                ) from None
            if not tools and "text" not in proposal:
                raise Failure("model_output_invalid", stage="native")
            if proposal.get("state") == "waiting_model":
                raise Failure("model_configuration")
            plan = normalize(proposal)
            # Keep a reference to the goal instead of a second copy of its
            # original text in both first drafts and corrected answers.
            if review := plan.get("draft", {}).get("review"):
                current = window.snapshot["current"]
                for item in review["items"]:
                    quote = item["quote"]
                    start = current.find(quote)
                    if start >= 0:
                        item["quote"] = [start, start + len(quote)]
            return plan

        return ex.model(
            step,
            invoke,
            max_tokens=cap,
            verify=verify,
            authorized=lambda db: ex.review_goal(db) == window.snapshot,
            correction_keys=correction_keys,
        )

    def completion_window(self, window: NativeWindow, results) -> NativeWindow | None:
        """Keep only complete, requested files or the originals of a proven delivery."""
        goal = window.snapshot
        items = goal["items"]
        if (
            not window.packet["review_required"]
            or window.packet["source_required"]
            or goal.get("declined")
            or goal.get("needs_input")
            or any(item["kind"] not in {"answer", "effect", "file_slice"} for item in items)
        ):
            return None
        requested = [item for item in items if item["kind"] == "file_slice"]
        paths = {item["quote"] for item in requested}
        if not paths and not goal["effects"]:
            return None
        if any(not _file_complete(item, window.facts) for item in requested):
            return None
        sources = [
            result
            for result in window.packet["tool_results"]
            if result["kind"] == "file_slice" and (not paths or result["data"].get("path") in paths)
        ]
        if not sources or any(not r["data"].get("text") for r in sources):
            return None
        # Every answered question of this revision must survive the live window.
        # Do not reconstruct missing text from private bindings or old decisions.
        questions = [r for r in window.packet["tool_results"] if r["kind"] == "question"]
        expected = [
            r for r in results if r.fact.kind == "question" and r.revision == goal["revision"]
        ]
        if len(questions) != len(expected) or any(
            not q["complete"] or q["status"] != "ok" or q != original.observation
            for q, original in zip(questions, expected, strict=True)
        ):
            return None
        # The option labels explain a user's selection. A model's previous
        # recommendation is not part of that selection or a source of evidence.
        clarifications = []
        for result in questions:
            data = result["data"]
            prompts = [
                dict(
                    question_id=q["question_id"],
                    text=q["text"],
                    options=[
                        dict(option_id=o["option_id"], label=o["label"]) for o in q["options"]
                    ],
                )
                for q in data["questions"]
            ]
            clarifications.append(
                result | {"data": dict(questions=prompts, answers=data["answers"])}
            )
        packet = dict(
            prompt=goal["current"],
            current=goal["current"],
            revision=goal["revision"],
            items=[{"quote": item["quote"]} for item in items],
            review_required=True,
            source_required=False,
            selected_passage=None,
            passages=[],
            tool_protocol=NATIVE_TOOL_PROTOCOL,
            tool_results=sources,
        )
        if goal["effects"]:
            # A declaration can cover only the save clause. Ask for the current
            # request as well, without changing the user's registered obligations.
            whole = {"quote": goal["current"]}
            if whole not in packet["items"]:
                if len(items) == 24:  # No free item in Review.
                    return None
                packet["items"].append(whole)
            delivery = self._confirmed_create(window, results, sources)
            if delivery is None:
                return None
            packet["tool_results"] = delivery
        packet["tool_results"] = [*clarifications, *packet["tool_results"]]
        if len(encode_context(packet)) > MAX_CONTEXT_CHARS:
            return None
        return replace(window, packet=packet, permitted_feedback=(), feedback_keys=frozenset())

    def literal_delivery(self, window, results):
        """Read back the exact version locally, without extending model access."""
        from study_route.runtime.file_requests import DefinitionInsertion, FieldRequest, LiteralEdit

        goal = window.snapshot
        if not (single := single_edit(goal, window.facts)):
            return None
        expected, effect = single
        if window.packet["source_required"] and not isinstance(expected, DefinitionInsertion):
            return None
        entry = next(
            (r for r in results if r.fact.refs == ("effect:" + effect["effect_id"],)), None
        )
        # A read of the prior version may have retired the proposal's parent.
        # Compare the applied edit locally only. Do not restore its old inputs.
        if (
            not entry
            or entry.fact not in window.facts
            or entry.revision != goal["revision"]
            or entry.bound.tool != "write_file"
        ):
            return None
        args = entry.bound.arguments
        if isinstance(expected, FieldRequest):
            if args.get("citations") or effect["operation"] not in {"create", "overwrite"}:
                return None
            value = window.field_value(results, expected)
            if effect["operation"] == "overwrite" and entry.matched_field:
                value = args["content"]
            if not value:
                return None
            expected = LiteralEdit("create", expected.path, value)
        if expected.path is not None and args["path"] != expected.path:
            return None
        if expected.operation != "create" and args["path"] != effect["target"]:
            return None
        ex = self.execution
        with closing(ex.open_db()) as db:
            db.execute("BEGIN")
            proof = _published_file(self.execution, db, goal, effect)
            if not proof:
                return None
            previous = None
            if expected.operation == "overwrite":
                previous = writes.previous_digest(db, proof, sole_target=expected.path is None)
            try:
                _, text = file_store.download(db, ex.pid, proof["file_id"], proof["version"])
            except FileNotFoundError:
                raise Failure("scope_changed") from None
        return delivery_outcome(
            verify_edit(
                expected,
                proof["path"],
                args["content"],
                text,
                previous_digest=previous,
                sources=tuple(json.loads(proof["sources"]))
                if isinstance(expected, DefinitionInsertion)
                else (),
            )
        )

    def _published_creation(self, window, results):
        """Recheck one receipt against the bound write, visible quotes and published version."""
        goal = window.snapshot
        (effect,) = goal["effects"]
        entry = next(
            (r for r in results if r.fact.refs == ("effect:" + effect["effect_id"],)),
            None,
        )
        if (
            not entry
            or entry.revision != goal["revision"]
            or entry.node not in window.parents
            or entry.bound.tool != "write_file"
        ):
            return None
        args = entry.bound.arguments
        if (
            args["operation"] != "create"
            or args["path"] != effect["target"]
            or not chat_evidence.in_window(window.packet, args["citations"])
        ):
            return None
        with closing(self.execution.open_db()) as db:
            db.execute("BEGIN")
            if not _published_file(self.execution, db, goal, effect):
                return None
        return entry

    def _confirmed_create(self, window, results, sources):
        """Compare the bound body locally. Its generated reference footer is never evidence."""
        if not created_file(window.snapshot, window.facts):
            return None
        entry = self._published_creation(window, results)
        if not entry:
            return None
        args = entry.bound.arguments
        # Require an exact copy of each complete input in citation order, allowing
        # only its reference marker, separator and whitespace outside the originals.
        citations = args["citations"]
        if len(citations) != len(sources):
            return None
        # Read order does not determine the order the user requested. Present
        # the actual delivery order so the reviewer can compare it to the request.
        originals = {(r["data"]["file_id"], r["data"]["version"]): r for r in sources}
        ordered = []
        for citation in citations:
            result = originals.pop((citation.get("file_id"), citation.get("version")), None)
            if not result or not result["complete"] or result["data"]["offset"] != 0:
                return None
            if citation["quote"] != result["data"]["text"]:
                return None
            ordered.append(result)
        copied = _copied_body(args)
        if copied is False:
            return None
        if copied is None and not ordered_excerpt_list(
            args["content"],
            args["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0],
            [c["quote"] for c in citations],
        ):
            return None
        return [*ordered, entry.observation]

    def repair_answer(
        self, window: NativeWindow, step: str, key: str, *, completion: bool = False
    ) -> dict:
        """Rebuild only from the authorized facts. Never reuse a failed exchange."""
        return self.decide(
            step,
            window,
            (),
            frozenset(),
            None,
            None,
            lambda proposal: _draft(window, proposal["text"], repair=True),
            self.frozen["stage_output_cap"],
            window.verify,
            correction_keys=(key,),
            repair=True,
            completion=completion,
        )

    def execute(self, bound, prompt, node):
        result = self.catalog.execute(bound, self.execution)
        if result.information and result.information.get("page_ref"):

            def record(db, step):
                ref = result.information["page_ref"]
                refs = (f"slot:{bound.slot}", f"edition:{ref['material_id']}:{ref['version']}")
                tool_scope.remember_inputs(db, self.execution.tid, step, refs, parents=(node,))

            try:
                data = page_vision.observation(
                    self.execution, result.information, bound, prompt, record=record
                )
            except Failure as exc:
                if exc.reason != "budget_exhausted":
                    raise
                data = result.information | {"status": "vision_unavailable"}
            result = replace(result, information=data)
        return result

    def review_saved_answer(self, window, results, draft, step, *, used):
        """Only a published, cited creation can resolve a discrepancy in self-review."""
        if not window.verify or not window.snapshot.get("effects"):
            return None
        reason = saved_answer_blocker(window.snapshot, window.facts, draft)
        if reason == "effect_unproven":
            # A stale or mismatched receipt must keep the original completion issue.
            return None
        if reason is None:
            entry = self._published_creation(window, results)
            if not entry:
                reason = "publication_mismatch"
            else:
                refs = entry.bound.arguments["citations"]
                if sorted(map(_digest, refs)) != sorted(map(_digest, draft["citations"])):
                    reason = "citation_mismatch"
        if reason is not None:
            self.execution.record_issue(step, "saved_review", reason, used)
            return None
        return self.finish(window, draft, step)

    def finish(self, window, draft, step, *, unread=False, unsaved=None):
        saved = window.saved_target
        # A user's approval proves the action even if the original wording
        # could not be parsed. It does not close other pending work or change
        # the planning tool set.
        if window.verify and not window.snapshot.get("required_effects"):
            if effect := applied_file(window.snapshot, window.facts):
                saved = effect["target"]
        refusal = declined_delivery(window.snapshot, window.facts)
        # The host settles only the write status. Independent prose and cited
        # answers still go through the normal publication checks.
        confirmed = (
            () if window.verify or refusal else confirmed_files(window.snapshot, window.facts)
        )
        status = (
            save_status(window.snapshot, window.facts)
            if not refusal and (saved or not window.verify)
            else None
        )
        body = _content_only(
            draft, saved, declined=bool(refusal), confirmed=confirmed, status=status
        )
        if body["kind"] == "insufficient" and (gap := refusal or unsaved):
            # Removing the model's false receipt can leave no prose to review.
            # Preserve the independently established operation outcome.
            if refusal:
                gap = refusal_only(window.snapshot, refusal, window.packet.get("delivery", {}))
            return replace(
                delivery_outcome(gap),
                answer_step=step,
                declined=window.snapshot["declined"] if refusal else None,
            )
        try:
            outcome = _finish(
                self.execution,
                window.packet,
                facts=window.facts,
                output_cap=self.frozen["stage_output_cap"],
                reasoning_effort=self.frozen.get("reasoning_effort"),
                answer_policy=self.frozen["answer_policy"],
                draft=body,
                parent=step,
                goal=window.snapshot,
                receipt=Delivery(status.text) if saved and status else refusal or unsaved,
                unread=unread,
                prior=window.host.prior,
            )
        except Failure as exc:
            if exc.reason == "uncited_answer":
                self.execution.record_issue(step, "source", "outside_window")
                outcome = _gap(_UNSUPPORTED)
            elif (
                exc.reason == "budget_exhausted"
                and refusal
                and single_file_refusal(window.snapshot)
            ):
                # The review or its optional correction did not fit. Never
                # retry or publish the draft to compensate for the missing check.
                self.execution.require_settled()
                outcome = unverified("verify")
            else:
                raise
        # A failed review does not erase an independently verified decision.
        if saved and outcome.reply and not outcome.reply.get("citations"):
            outcome = replace(outcome, reply=outcome.reply | {"text": SAVED_UNVERIFIED})
        elif refusal and outcome.reply and outcome.reply.get("kind") == "limitation":
            # Only host-owned text, never promote rejected model prose.
            outcome = delivery_outcome(Delivery(refusal.text + "\n" + _UNSUPPORTED, "partial"))
        # Recheck declined originals inside the final publication transaction.
        return replace(outcome, answer_step=step, declined=window.snapshot.get("declined") or None)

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
        """Read a completed receipt. No replay of a tool or earlier approval."""
        from study_route.runtime import interactions
        from study_route.tools import ToolResult

        from . import effect_visibility

        tid = row["turn_id"]
        ex = self.execution
        with closing(ex.open_db()) as db:
            db.execute("BEGIN")
            ex.review_goal(db)
            raw = json.loads(row["result"])
            previous = (
                scope.load_pin(db, ex.pid, tid)
                if tid != ex.tid and not row.get("before_consent")
                else None
            )
            viewer = None
            if previous and previous.editions != self.frozen["editions"]:
                # The decision window and its result have different dependencies.
                # A search can have been issued before the first sight of a retired page.
                if bound.channel not in ("local", "read", "write"):
                    return None
                from . import task_inputs

                if bound.channel != "write" and not task_inputs.current_result(
                    raw, self.frozen["editions"]
                ):
                    return None
                viewer = tool_scope.stored_scope(db, ex.tid)
                task_inputs.check_decision(db, viewer, tid, row["step"])
            else:
                self.ports.guard(db, ex.pid, tid, action="send")
            if bound.channel == "write":
                receipt = raw["receipt"]
                if (
                    receipt.get("area") == "file"
                    and not effect_visibility.project(
                        db, ex.pid, tid, row["effect_id"], viewer=viewer
                    )["visible"]
                ):
                    raise Failure("scope_changed")
                return ToolResult(
                    "write",
                    status=raw["status"],
                    receipt=receipt,
                    effect_id=row["effect_id"],
                    refs=("declined:" + row["effect_id"],)
                    if raw.get("declined") and raw["status"] == "rejected"
                    else (),
                )
            if bound.channel == "interaction":
                if "handoff" in raw:
                    if (
                        raw.get("binding") != bound.digest()
                        or raw.get("goal_revision")
                        != json.loads(row["checkpoint"])["goal_revision"]
                    ):
                        raise Failure("model_output_invalid")
                    if wait := raw["handoff"].get("wait"):
                        if tid != ex.tid or bound.tool != "resume_learning":
                            raise Failure("model_output_invalid")
                        return ToolResult("interaction", wait=wait)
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
            if bound.channel == "external":
                if tid != ex.tid:
                    return None
                if not self.ports.web_authorized(db, ex.pid, tid):
                    raise Failure("scope_changed")
                return ToolResult(
                    "external",
                    receipt=raw,
                    status=raw["status"],
                    information={"reason": raw["reason"]} if "reason" in raw else {},
                )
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
