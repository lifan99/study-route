"""Host-owned tool definitions. Model output never supplies scope, slots or authority.

The package deliberately has no imports from the chat activity, its context, jobs or the
application composition root. Callers inject trusted domain readers and executors.
"""

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, get_args

from pydantic import BaseModel, ValidationError

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VERSION = re.compile(r"^[1-9][0-9]*\.[0-9]+\.[0-9]+$")
ToolChannel = Literal["local", "read", "external", "interaction", "write"]
_CHANNELS = frozenset(get_args(ToolChannel))
_BLOCKED_REASONS = frozenset(
    {
        "budget_exhausted",
        "local_search_not_allowed",
        "tool_not_visible",
        "web_search_not_allowed",
    }
)


class ToolConfigurationError(ValueError):
    """A stable composition error, never shown to a learner as model output."""


class ToolRejected(ValueError):
    """A host-side refusal. The reason is safe for the turn's internal checkpoint."""

    def __init__(self, reason: str, *, question: dict | None = None):
        if reason not in _BLOCKED_REASONS:
            raise ToolConfigurationError("未知的工具拒绝原因")
        super().__init__(reason)
        self.reason = reason
        self.question = question


class ToolInputInvalid(ValueError):
    """Only names from the registered schema may be projected as missing fields."""

    def __init__(self, message: str, *, missing: tuple[str, ...] = (), missing_only: bool = False):
        super().__init__(message)
        self.missing = missing
        # Transient proof for the host. Normalization failures default to no replay.
        self.missing_only = missing_only


@dataclass(frozen=True)
class TurnView:
    """Only facts the host is willing to use when composing the visible tool set."""

    round: int = 0
    source_required: bool = False
    has_library: bool = False
    has_fixed_source: bool = False
    material_count: int = 0
    history_count: int = 0
    previous_quote_count: int = 0
    searches: tuple[str, ...] = ()
    remaining_searches: int = 0
    may_search_local: bool = False
    may_search_web: bool = False
    may_fetch_web: bool = False
    may_use_files: bool = False
    may_use_memory: bool = False
    web_authorized: bool = False
    clarification: bool = False
    has_prior_web: bool = False
    compound: bool = False
    may_resume_learning: bool = False
    neutral_question: str | None = None

    def __post_init__(self):
        for value in (
            self.round,
            self.material_count,
            self.history_count,
            self.previous_quote_count,
            self.remaining_searches,
        ):
            if type(value) is not int or value < 0:
                raise ToolConfigurationError("回合视图计数无效")
        for value in (
            self.source_required,
            self.has_fixed_source,
            self.may_search_local,
            self.may_search_web,
            self.may_fetch_web,
            self.may_use_files,
            self.may_use_memory,
            self.web_authorized,
            self.clarification,
            self.has_prior_web,
            self.compound,
            self.may_resume_learning,
        ):
            if type(value) is not bool:
                raise ToolConfigurationError("回合视图布尔字段无效")
        if not isinstance(self.searches, tuple) or not all(
            isinstance(item, str) for item in self.searches
        ):
            raise ToolConfigurationError("回合视图检索词无效")


@dataclass(frozen=True)
class PublicSources:
    terms: tuple[str, ...] = ()
    links: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BindContext:
    view: TurnView
    prompt: str
    prior: tuple["BoundTool", ...] = ()
    max_local_starts: int = 0
    authorized: Callable[[Any], bool] | None = None
    max_actions: int = 12
    max_external: int = 1
    reuse_reads: bool = False
    public_sources: PublicSources | None = None

    def __post_init__(self):
        if not isinstance(self.view, TurnView) or not isinstance(self.prompt, str):
            raise ToolConfigurationError("工具绑定上下文无效")
        if any(
            type(n) is not int or n < 0
            for n in (self.max_local_starts, self.max_actions, self.max_external)
        ):
            raise ToolConfigurationError("工具绑定预算无效")


@dataclass(frozen=True)
class BoundTool:
    tool: str
    version: str
    channel: ToolChannel
    slot: str
    arguments: dict[str, Any]
    plan_arguments: dict[str, Any]
    authorized: Callable[[Any], bool] | None = None

    @property
    def receipt_only(self) -> bool:
        return self.channel == "write" and self.plan_arguments.keys() == {"$discarded"}

    def digest(self) -> str:
        if self.receipt_only:
            return self.plan_arguments["$discarded"]
        canonical = json.dumps(
            self.plan_fields(), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def plan_fields(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "tool_version": self.version,
            "channel": self.channel,
            "slot": self.slot,
            "arguments": self.plan_arguments,
        }


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    channel: ToolChannel
    receipt: dict | None = None
    information: dict | None = None
    search_query: str | None = None
    status: str = "ok"
    refs: tuple[str, ...] = ()
    effect_id: str | None = None
    wait: dict | None = None


@dataclass(frozen=True)
class ToolFact:
    """Host-verified observation. Refs are dependencies, never grants or citations.

    Complete describes the end of this window, not coverage of earlier windows.
    """

    kind: str
    status: str
    refs: tuple[str, ...]
    data: dict
    complete: bool


def fields(data: dict, *names: str) -> dict:
    return {key: data[key] for key in names if key in data}


def effect_fact(result: ToolResult, *, matches: bool) -> ToolFact:
    """The committed target may differ from the proposal after save-as."""
    receipt = result.receipt or {}
    if result.status in {"rejected", "denied"}:
        return ToolFact("effect", result.status, (), {}, False)
    if (
        result.status != "applied"
        or not result.effect_id
        or result.effect_id != receipt.get("effect_id")
        or not matches
        or not receipt.get("target")
        or not receipt.get("operation")
        or type(receipt.get("version")) is not int
        or receipt["version"] < 1
    ):
        return ToolFact("effect", "invalid", (), {}, False)
    data = fields(receipt, "target", "version", "area", "operation", "duplicate")
    return ToolFact("effect", "applied", ("effect:" + result.effect_id,), data, True)


class ToolExecution(Protocol):
    """The narrow runtime methods a tool may consume; no project or slot can be supplied."""

    @property
    def tid(self) -> str: ...

    def local(
        self,
        step: str,
        start: Callable[[Any, str, Mapping[str, str]], list[dict]],
    ) -> list[dict]: ...

    def mutate(self, bound: BoundTool) -> dict: ...

    def read_tool(self, step: str, start: Callable) -> dict: ...

    def allows_external(self, authorized: Callable[[Any], bool]) -> bool: ...

    def external(
        self,
        step: str,
        *,
        authorized: Callable[[Any], bool],
        invoke: Callable[[], dict],
    ) -> dict: ...


@dataclass(frozen=True)
class WriteTool:
    """Trusted domain ports. Only the host can select a target version or call apply.

    scope returns the current (ToolScope, dependencies). draft and version must be
    read-only. stage may reserve a durable file intent before atomic publication.
    """

    scope: Callable
    draft: Callable
    version: Callable
    apply: Callable
    stage: Callable | None = None
    after_commit: Callable | None = None
    matches_receipt: Callable[[dict, dict, dict], bool] | None = None
    # Optional, local-only check after the user declined a proposed revision.
    unchanged: Callable | None = None


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    version: str
    description: str
    parameters: type[BaseModel]
    channel: ToolChannel
    visible: Callable[[TurnView], bool]
    normalize: Callable[[BaseModel, BindContext], dict[str, Any]]
    restore: Callable[[dict[str, Any], BindContext], dict[str, Any]]
    execute: Callable[[BoundTool, ToolExecution], ToolResult] | WriteTool
    project: Callable[[BoundTool, ToolResult], ToolFact] | None = None
    # Host scheduling only. This never enters ToolSpec or provider parameters.
    produces_evidence: bool = False

    def __post_init__(self):
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ToolConfigurationError("工具名称无效")
        if not isinstance(self.version, str) or not _VERSION.fullmatch(self.version):
            raise ToolConfigurationError("工具定义版本无效")
        if not isinstance(self.description, str) or not 1 <= len(self.description) <= 600:
            raise ToolConfigurationError("工具说明无效")
        if not isinstance(self.parameters, type) or not issubclass(self.parameters, BaseModel):
            raise ToolConfigurationError("工具参数必须是严格的模型")
        if self.channel not in _CHANNELS:
            raise ToolConfigurationError("工具通道无效")
        if type(self.produces_evidence) is not bool:
            raise ToolConfigurationError("工具证据标识无效")
        callbacks = (self.execute,)
        if isinstance(self.execute, WriteTool):
            if self.channel != "write":
                raise ToolConfigurationError("写入服务只能绑定到写入工具")
            writer = self.execute
            callbacks = (writer.scope, writer.draft, writer.version, writer.apply)
            for optional in (
                writer.stage,
                writer.after_commit,
                writer.matches_receipt,
                writer.unchanged,
            ):
                if optional is not None:
                    callbacks += (optional,)
        if self.project is not None:
            callbacks += (self.project,)
        for callback in (self.visible, self.normalize, self.restore, *callbacks):
            if not callable(callback):
                raise ToolConfigurationError("工具定义缺少受信回调")
        schema = self.parameters.model_json_schema()
        if (
            schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or not isinstance(schema.get("properties"), dict)
        ):
            raise ToolConfigurationError("工具参数模型必须禁止额外字段")

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            version=self.version,
            description=self.description,
            parameters=self.parameters.model_json_schema(),
        )


@dataclass(frozen=True)
class ToolCatalog:
    """An immutable, name-unique set. Registration order never owns a plan slot."""

    definitions: tuple[ToolDefinition, ...] = field(default_factory=tuple)

    def __post_init__(self):
        if not isinstance(self.definitions, tuple) or any(
            not isinstance(item, ToolDefinition) for item in self.definitions
        ):
            raise ToolConfigurationError("工具目录包含未知定义")
        names = [item.name for item in self.definitions]
        if len(names) != len(set(names)):
            raise ToolConfigurationError("工具名称重复")

    def get(self, name: str) -> ToolDefinition | None:
        return next((item for item in self.definitions if item.name == name), None)

    def describe(self, view: TurnView) -> tuple[ToolSpec, ...]:
        return tuple(item.spec() for item in self.definitions if item.visible(view))

    def _expected_slot(
        self,
        definition: ToolDefinition,
        context: BindContext,
        *,
        enforce_budget: bool = True,
    ) -> str:
        if enforce_budget and len(context.prior) >= context.max_actions:
            raise ToolRejected("budget_exhausted")
        starts = sum(prior.channel == definition.channel for prior in context.prior)
        if definition.channel == "external":
            if starts >= context.max_external:
                raise ToolRejected("web_search_not_allowed")
            return f"external.{starts + 1}"
        if definition.channel != "local":
            return f"{definition.channel}.{starts + 1}"
        if enforce_budget and starts >= context.max_local_starts:
            raise ToolRejected("budget_exhausted")
        return f"search.{starts + 1}"

    def bind(
        self,
        definition: ToolDefinition,
        raw_arguments: dict[str, Any],
        context: BindContext,
    ) -> BoundTool:
        if not definition.visible(context.view):
            raise ToolRejected("tool_not_visible")
        if not isinstance(raw_arguments, dict):
            raise ToolConfigurationError("工具参数必须是对象")
        try:
            parsed = definition.parameters.model_validate(raw_arguments, strict=True)
        except ValidationError as exc:
            missing = tuple(
                name
                for name, field in definition.parameters.model_fields.items()
                if field.is_required() and name not in raw_arguments
            )
            missing_only = bool(missing) and all(
                error["type"] == "missing" and len(error["loc"]) == 1 and error["loc"][0] in missing
                for error in exc.errors(
                    include_input=False, include_url=False, include_context=False
                )
            )
            raise ToolInputInvalid(
                "工具参数无效", missing=missing, missing_only=missing_only
            ) from None
        try:
            normalized = definition.normalize(parsed, context)
        except (ToolRejected, ToolInputInvalid):
            raise
        except (TypeError, ValueError):
            raise ToolConfigurationError("工具规范化失败") from None
        if not isinstance(normalized, dict):
            raise ToolConfigurationError("工具规范化结果必须是对象")
        return self._bound(definition, normalized, context, enforce_budget=True)

    def _bound(
        self,
        definition: ToolDefinition,
        plan_arguments: dict[str, Any],
        context: BindContext,
        *,
        enforce_budget: bool,
    ) -> BoundTool:
        try:
            raw = definition.restore(dict(plan_arguments), context)
            parsed = definition.parameters.model_validate(raw, strict=True)
            if definition.normalize(parsed, context) != plan_arguments:
                raise ToolInputInvalid("工具计划参数未规范化")
        except (ValidationError, KeyError, IndexError, TypeError):
            raise ToolInputInvalid("工具计划参数无效") from None
        # Only fresh decisions may resolve to an earlier read. Recovery must still
        # validate every recorded slot in order, even when the allowance shrank.
        if (
            enforce_budget
            and context.reuse_reads
            and definition.channel in {"read", "local", "external"}
        ):
            for prior in context.prior:
                if (prior.tool, prior.version, prior.plan_arguments) == (
                    definition.name,
                    definition.version,
                    plan_arguments,
                ):
                    return prior
        slot = self._expected_slot(definition, context, enforce_budget=enforce_budget)
        arguments = parsed.model_dump(mode="json")
        return BoundTool(
            tool=definition.name,
            version=definition.version,
            channel=definition.channel,
            slot=slot,
            arguments=arguments,
            plan_arguments=plan_arguments,
            authorized=context.authorized,
        )

    def restore(self, plan: dict[str, Any], context: BindContext) -> BoundTool:
        if not isinstance(plan, dict):
            raise ToolInputInvalid("工具计划不是对象")
        name, version = plan.get("tool"), plan.get("tool_version")
        definition = self.get(name) if isinstance(name, str) else None
        if (
            definition is None
            or definition.version != version
            or definition.channel != plan.get("channel")
        ):
            raise ToolInputInvalid("工具计划与固定定义不符")
        arguments = plan.get("arguments")
        if not isinstance(arguments, dict):
            raise ToolInputInvalid("工具计划参数无效")
        if definition.channel == "write" and arguments.keys() == {"$discarded"}:
            # A settled write has no recoverable parameters. The runtime will
            # accept only a matching, completed negative receipt for this slot.
            slot = self._expected_slot(definition, context, enforce_budget=False)
            if slot != plan.get("slot") or arguments["$discarded"] != plan.get("binding_digest"):
                raise ToolInputInvalid("操作回执与计划不符")
            return BoundTool(name, version, "write", slot, {}, arguments)
        bound = self._bound(definition, arguments, context, enforce_budget=False)
        if plan.get("slot") != bound.slot:
            raise ToolInputInvalid("工具计划槽与绑定不符")
        return bound

    def writer(self, name: str, version: str) -> WriteTool | None:
        definition = self.get(name)
        if (
            definition
            and definition.version == version
            and isinstance(definition.execute, WriteTool)
        ):
            return definition.execute
        return None

    def already_applied(
        self, bound: BoundTool, prior: tuple[BoundTool, ...], results: list[dict]
    ) -> bool:
        """Match only actual, same-turn writes. Tools define their own duplicate semantics."""
        if bound.channel != "write":
            return False
        writer = self.writer(bound.tool, bound.version)
        if not writer or not writer.matches_receipt:
            return False
        receipts = {
            r["slot"]: r["data"]
            for r in results
            if r["tool"] == bound.tool and r["status"] == "applied"
        }
        return any(
            (old.tool, old.version) == (bound.tool, bound.version)
            and not old.receipt_only
            and old.slot in receipts
            and writer.matches_receipt(bound.plan_arguments, old.plan_arguments, receipts[old.slot])
            for old in prior
        )

    def _definition(self, bound: BoundTool) -> ToolDefinition:
        definition = self.get(bound.tool)
        if definition is None or definition.version != bound.version:
            raise ToolConfigurationError("工具定义在执行时已改变")
        if definition.channel != bound.channel:
            raise ToolConfigurationError("工具通道已改变")
        return definition

    def fact(self, bound: BoundTool, result: ToolResult) -> ToolFact:
        """Apply a registered, pure projection. Never inspect model-supplied kind tags."""
        definition = self._definition(bound)
        if not isinstance(result, ToolResult) or result.channel != bound.channel:
            raise ToolConfigurationError("工具执行结果与通道不符")
        if result.wait is not None:
            return ToolFact("wait", "waiting", (), {}, False)
        if result.status in {"unavailable", "revoked", "invalid"}:
            return ToolFact("information", result.status, (), {}, False)
        if definition.project is None:
            # An extension must opt in to exposing any domain fields.
            return ToolFact("information", result.status, (), {}, False)
        return definition.project(bound, result)

    def execute(self, bound: BoundTool, execution: ToolExecution) -> ToolResult:
        definition = self._definition(bound)
        if bound.channel == "write":
            if not self.writer(bound.tool, bound.version):
                raise ToolConfigurationError("写入工具缺少受控写入服务")
            return ToolResult("write", **execution.mutate(bound))
        result = definition.execute(bound, execution)
        if not isinstance(result, ToolResult) or result.channel != bound.channel:
            raise ToolConfigurationError("工具执行结果与通道不符")
        return result
