"""Host-owned tool definitions. Model output never supplies scope, slots or authority.

The package deliberately has no imports from the chat activity, its context, jobs or the
application composition root. Callers inject trusted domain readers and executors.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VERSION = re.compile(r"^[1-9][0-9]*\.[0-9]+\.[0-9]+$")
_CHANNELS = frozenset({"local", "external"})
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

    def __init__(self, reason: str):
        if reason not in _BLOCKED_REASONS:
            raise ToolConfigurationError("未知的工具拒绝原因")
        super().__init__(reason)
        self.reason = reason


class ToolInputInvalid(ValueError):
    """The model's tool name or arguments do not match the fixed definition."""


@dataclass(frozen=True)
class TurnView:
    """Only facts the host is willing to use when composing the visible tool set."""

    round: int = 0
    source_required: bool = False
    has_fixed_source: bool = False
    material_count: int = 0
    history_count: int = 0
    previous_quote_count: int = 0
    searches: tuple[str, ...] = ()
    remaining_searches: int = 0
    may_search_local: bool = False
    may_search_web: bool = False
    web_authorized: bool = False
    clarification: bool = False
    has_prior_web: bool = False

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
            self.web_authorized,
            self.clarification,
            self.has_prior_web,
        ):
            if type(value) is not bool:
                raise ToolConfigurationError("回合视图布尔字段无效")
        if not isinstance(self.searches, tuple) or not all(
            isinstance(item, str) for item in self.searches
        ):
            raise ToolConfigurationError("回合视图检索词无效")


@dataclass(frozen=True)
class BindContext:
    view: TurnView
    prompt: str
    prior: tuple["BoundTool", ...] = ()
    max_local_starts: int = 0
    authorized: Callable[[Any], bool] | None = None

    def __post_init__(self):
        if not isinstance(self.view, TurnView) or not isinstance(self.prompt, str):
            raise ToolConfigurationError("工具绑定上下文无效")
        if type(self.max_local_starts) is not int or self.max_local_starts < 0:
            raise ToolConfigurationError("工具绑定预算无效")


@dataclass(frozen=True)
class BoundTool:
    tool: str
    version: str
    channel: Literal["local", "external"]
    slot: str
    arguments: dict[str, Any]
    plan_arguments: dict[str, Any]
    web_span: tuple[int, int] | None = None
    authorized: Callable[[Any], bool] | None = None
    reused: bool = False

    def plan_fields(self) -> dict[str, Any]:
        fields = {
            "tool": self.tool,
            "tool_version": self.version,
            "channel": self.channel,
            "slot": self.slot,
        }
        if self.channel == "local":
            fields["arguments"] = self.plan_arguments
        else:
            fields["web_span"] = list(self.web_span or ())
        return fields

    def same_binding(self, other: "BoundTool") -> bool:
        if (self.tool, self.version, self.channel) != (other.tool, other.version, other.channel):
            return False
        if self.channel == "local":
            mine = self.plan_arguments.get("query")
            theirs = other.plan_arguments.get("query")
            return (
                isinstance(mine, str)
                and isinstance(theirs, str)
                and mine.casefold() == theirs.casefold()
            )
        return self.web_span is not None and self.web_span == other.web_span


@dataclass(frozen=True)
class ToolSpec:
    name: str
    version: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    channel: Literal["local", "external"]
    passages: tuple[dict, ...] = ()
    receipt: dict | None = None


class ToolExecution(Protocol):
    """The narrow runtime methods a tool may consume; no project or slot can be supplied."""

    def local(
        self,
        step: str,
        start: Callable[[Any, str, Mapping[str, str]], list[dict]],
    ) -> list[dict]: ...

    def external(
        self,
        step: str,
        *,
        authorized: Callable[[Any], bool],
        invoke: Callable[[], dict],
    ) -> dict: ...


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    version: str
    description: str
    parameters: type[BaseModel]
    channel: Literal["local", "external"]
    visible: Callable[[TurnView], bool]
    normalize: Callable[[BaseModel, BindContext], dict[str, Any]]
    restore: Callable[[dict[str, Any], BindContext], dict[str, Any]]
    execute: Callable[[BoundTool, ToolExecution], ToolResult]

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
        for callback in (self.visible, self.normalize, self.restore, self.execute):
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
class _Arguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=1, max_length=240)


def _canonical_query(value: str) -> str:
    return " ".join(value.split())


def _plan_arguments(definition: ToolDefinition, normalized: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(normalized, dict):
        raise ToolConfigurationError("工具规范化结果必须是对象")
    if definition.channel == "local":
        if set(normalized) != {"query"} or not isinstance(normalized["query"], str):
            raise ToolConfigurationError("本地工具必须只规范化 query")
        query = _canonical_query(normalized["query"])
        if not 1 <= len(query) <= 240:
            raise ToolInputInvalid("本地工具查询长度无效")
        return {"query": query}
    if set(normalized) != {"web_span"}:
        raise ToolConfigurationError("网页工具必须只规范化 web_span")
    try:
        return {"web_span": _span(normalized["web_span"])}
    except ToolConfigurationError as exc:
        raise ToolInputInvalid(str(exc)) from None


def _span(value: Any) -> list[int]:
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or type(value[0]) is not int
        or type(value[1]) is not int
        or not 0 <= value[0] < value[1]
    ):
        raise ToolConfigurationError("网页 span 无效")
    return [value[0], value[1]]


def _execution_arguments(
    definition: ToolDefinition, plan_arguments: dict[str, Any], context: BindContext
) -> dict[str, Any]:
    if definition.channel == "local":
        if set(plan_arguments) != {"query"}:
            raise ToolInputInvalid("本地工具计划参数无效")
        try:
            parsed = _Arguments.model_validate(plan_arguments)
        except ValidationError:
            raise ToolInputInvalid("本地工具计划参数无效") from None
        query = _canonical_query(parsed.query)
        if query != parsed.query:
            raise ToolInputInvalid("本地工具计划参数未规范化")
        return {"query": query}
    if set(plan_arguments) != {"web_span"}:
        raise ToolInputInvalid("网页工具计划参数无效")
    span = _span(plan_arguments["web_span"])
    restored = definition.restore({"web_span": span}, context)
    if set(restored) != {"query"} or not isinstance(restored["query"], str):
        raise ToolConfigurationError("网页工具恢复结果无效")
    return {"query": restored["query"]}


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
        plan_arguments: dict[str, Any],
        context: BindContext,
        *,
        enforce_budget: bool = True,
    ) -> tuple[str, bool]:
        candidate = BoundTool(
            tool=definition.name,
            version=definition.version,
            channel=definition.channel,
            slot="",
            arguments={},
            plan_arguments=plan_arguments,
            web_span=(
                tuple(plan_arguments["web_span"])
                if definition.channel == "external" and "web_span" in plan_arguments
                else None
            ),
        )
        for prior in context.prior:
            if candidate.same_binding(prior):
                return prior.slot, True
        if definition.channel == "external":
            if any(prior.channel == "external" for prior in context.prior):
                raise ToolRejected("web_search_not_allowed")
            return "external.1", False
        starts = len({prior.slot for prior in context.prior if prior.channel == "local"})
        if enforce_budget and starts >= context.max_local_starts:
            raise ToolRejected("budget_exhausted")
        return f"search.{starts + 1}", False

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
            parsed = definition.parameters.model_validate(raw_arguments)
        except ValidationError:
            raise ToolInputInvalid("工具参数无效") from None
        try:
            normalized = definition.normalize(parsed, context)
        except (ToolRejected, ToolInputInvalid):
            raise
        except (TypeError, ValueError):
            raise ToolConfigurationError("工具规范化失败") from None
        plan_arguments = _plan_arguments(definition, normalized)
        slot, reused = self._expected_slot(definition, plan_arguments, context)
        arguments = _execution_arguments(definition, plan_arguments, context)
        return BoundTool(
            tool=definition.name,
            version=definition.version,
            channel=definition.channel,
            slot=slot,
            arguments=arguments,
            plan_arguments=plan_arguments,
            web_span=(
                tuple(plan_arguments["web_span"]) if definition.channel == "external" else None
            ),
            authorized=context.authorized,
            reused=reused,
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
        if definition.channel == "local":
            raw = plan.get("arguments")
            if not isinstance(raw, dict) or set(raw) != {"query"}:
                raise ToolInputInvalid("本地工具计划参数无效")
            plan_arguments = {"query": raw.get("query")}
        else:
            plan_arguments = {"web_span": plan.get("web_span")}
        if definition.channel == "local" and (
            not isinstance(plan_arguments["query"], str)
            or _canonical_query(plan_arguments["query"]) != plan_arguments["query"]
        ):
            raise ToolInputInvalid("本地工具计划参数未规范化")
        if definition.channel == "external":
            try:
                plan_arguments["web_span"] = _span(plan_arguments["web_span"])
            except ToolConfigurationError:
                raise ToolInputInvalid("网页工具计划 span 无效") from None
        slot, reused = self._expected_slot(
            definition, plan_arguments, context, enforce_budget=False
        )
        if plan.get("slot") != slot:
            raise ToolInputInvalid("工具计划槽与绑定不符")
        arguments = _execution_arguments(definition, plan_arguments, context)
        return BoundTool(
            tool=definition.name,
            version=definition.version,
            channel=definition.channel,
            slot=slot,
            arguments=arguments,
            plan_arguments=plan_arguments,
            web_span=(
                tuple(plan_arguments["web_span"]) if definition.channel == "external" else None
            ),
            authorized=context.authorized,
            reused=reused,
        )

    def execute(self, bound: BoundTool, execution: ToolExecution) -> ToolResult:
        definition = self.get(bound.tool)
        if definition is None or definition.version != bound.version:
            raise ToolConfigurationError("工具定义在执行时已改变")
        result = definition.execute(bound, execution)
        if not isinstance(result, ToolResult) or result.channel != bound.channel:
            raise ToolConfigurationError("工具执行结果与通道不符")
        return result
