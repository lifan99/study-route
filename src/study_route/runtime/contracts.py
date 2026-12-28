"""Commands cross a process boundary. Capability code returns data and owns no write connection."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProvisionalUsage(dict[str, int]):
    """Counters observed in a non-final response, suitable for tracing only."""


ReasoningEffort = Literal["off", "low", "high", "max"]
Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Text = Annotated[str, Field(min_length=1, max_length=2000)]
Phase = Literal[
    "queued",
    "running",
    "waiting_input",
    "completed",
    "failed",
    "canceled",
    "interrupted",
    "reconciliation_required",
]
Action = Literal[
    "answer", "tool-response", "cancel", "retry", "confirm-proposal", "confirm", "retry-partial"
]
ReadScope = Literal["visible", "unavailable", "version_changed"]


@dataclass(frozen=True)
class Publication:
    text: str
    sources: list[dict]
    external_sources: list[dict] = field(default_factory=list)
    file_sources: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class PublicVisibility:
    scope: ReadScope = "visible"
    citations_valid: bool = True

    @property
    def answer_visible(self) -> bool:
        return self.scope == "visible" and self.citations_valid


PublicReader = Callable[[sqlite3.Connection, sqlite3.Row, list[dict]], PublicVisibility]


class Conflict(ValueError):
    """The supplied receipt, execution right or observed state no longer matches."""


class Denied(ValueError):
    """The workspace has not authorized admission to this capability."""


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SourceSelection(WireModel):
    material_id: Identifier
    version: Identifier
    unit: int = Field(ge=1)
    passage_id: Identifier
    parser: Identifier | None = None


class ActivityIdentity(WireModel):
    capability: Annotated[str, Field(min_length=1, max_length=32)]
    submission_id: Identifier
    prompt: Text
    material_ids: list[Identifier] = Field(default_factory=list, max_length=32)
    editions: dict[Identifier, Identifier] | None = Field(default=None, max_length=32)


MAX_CHAT_STAGE_TOKENS = 16_000
TaskCount = Annotated[int, Field(ge=0, le=65536, strict=True)]


class TaskLimits(WireModel):
    max_model_calls: TaskCount | None = None
    max_searches: TaskCount | None = None
    max_external: TaskCount | None = None
    max_actions: TaskCount | None = None
    stage_output_tokens: int | None = Field(
        default=None, ge=1, le=MAX_CHAT_STAGE_TOKENS, strict=True
    )
    turn_output_tokens: int | None = Field(default=None, ge=1, le=48000, strict=True)
    max_microunits: int | None = Field(default=None, ge=0, le=2**53 - 1, strict=True)

    @model_validator(mode="after")
    def explicit_amounts(self):
        if not self.model_fields_set or any(
            getattr(self, k) is None for k in self.model_fields_set
        ):
            raise ValueError("请明确指定要修改的额度")
        return self


class TaskSelection(WireModel):
    mode: Literal["none", "selected", "inherit"] | None = None
    library_ids: list[Identifier] = Field(default_factory=list)
    web_requested: bool = Field(default_factory=lambda: False, strict=True)
    memory: bool = Field(default_factory=lambda: False, strict=True)
    digest: Identifier | None = None

    @model_validator(mode="after")
    def consistent(self):
        if (self.mode == "selected") != bool(self.library_ids) or (
            not self.mode and not self.digest
        ):
            raise ValueError("请选择本任务可用的资料库")
        return self


class TaskOptions(WireModel):
    limits: TaskLimits | None = Field(default=None, exclude_if=lambda value: value is None)
    selection: TaskSelection | None = Field(default=None, exclude_if=lambda value: value is None)
    recipient_revision: Identifier | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def has_task_options(self):
        return (
            self.limits is not None
            or self.selection is not None
            or self.recipient_revision is not None
        )


class ChatRequestOptions(TaskOptions):
    web_requested: bool | None = Field(default=None, strict=True)
    # Optional on the wire so legacy submission digests are unchanged.
    materials_only: bool = Field(
        default_factory=lambda: False, strict=True, exclude_if=lambda value: not value
    )
    # Separate, one-question consent. This never turns on history or memory.
    include_parent_question: bool = Field(
        default_factory=lambda: False, strict=True, exclude_if=lambda value: not value
    )

    # The ceiling belongs to this message, including chats without a pinned library.
    auto_summary: bool = Field(
        default_factory=lambda: False, strict=True, exclude_if=lambda v: not v
    )

    def check_question_grant(self, session, parent, memory):
        if self.include_parent_question and (
            not session
            or not parent
            or not self.materials_only
            or memory
            or self.selection
            or self.web_requested
            or self.auto_summary
        ):
            raise ValueError("附上原问题仅适用于指定上一问、关闭记忆和联网的资料追问")

    @model_validator(mode="after")
    def summary_grant(self):
        if self.auto_summary and (
            self.web_requested is False
            or (
                self.selection
                and (not self.selection.web_requested or self.selection.mode != "none")
            )
        ):
            raise ValueError("自动摘要仅适用于不选库且已允许联网的聊天")
        return self


class Submission(ActivityIdentity, ChatRequestOptions):
    materials_requested: bool = Field(default=True, strict=True)
    attachment_ids: list[Identifier] = Field(default_factory=list, max_length=5)
    import_id: Identifier | None = None

    session_id: Identifier | None = None
    parent_run_id: Identifier | None = None
    objective_id: Identifier | None = None
    question_id: Identifier | None = None
    source: SourceSelection | None = None
    source_required: bool = Field(default=False, strict=True)
    memory: bool = Field(default=True, strict=True)
    reasoning_effort: ReasoningEffort | None = None

    @model_validator(mode="after")
    def chat_fields(self):
        if self.selection:
            if (not self.memory and self.selection.memory) or self.web_requested not in (
                None,
                self.selection.web_requested,
            ):
                raise ValueError("任务许可与本轮聊天选择冲突")
            self.memory = self.selection.memory
            self.web_requested = self.selection.web_requested
        if self.capability != "chat" and self.has_task_options:
            raise ValueError("只有聊天任务可以设置额度或许可")
        if self.capability != "chat" and self.reasoning_effort is not None:
            raise ValueError("思考档位只用于普通对话")
        if self.capability != "chat" and self.model_fields_set & {
            "attachment_ids",
            "import_id",
            "web_requested",
            "materials_only",
            "include_parent_question",
            "auto_summary",
            "materials_requested",
            "source_required",
            "source",
            "memory",
            "objective_id",
            "question_id",
            "parent_run_id",
            "session_id",
        }:
            raise ValueError("会话上下文字段只用于普通对话")
        self.check_question_grant(self.session_id, self.parent_run_id, self.memory)
        return self


class ActivitySubmission(ActivityIdentity):
    tools: list[Identifier] = Field(default_factory=lambda: ["materials"], max_length=6)
    attachment_ids: list[Identifier] = Field(default_factory=list, max_length=5)
    session_id: Identifier | None = None
    objective_id: Identifier | None = None
    question_id: Identifier | None = None


class Command(WireModel):
    command_id: Identifier
    expected_revision: int = Field(ge=1, strict=True)


class TaskCommand(Command, TaskOptions):
    task_id: Identifier
    kind: Literal["explain", "clarify", "amend", "pause", "resume", "prioritize", "cancel"]
    text: Text | None = None
    other_task_id: Identifier | None = None

    @model_validator(mode="after")
    def payload(self):
        if (self.kind == "prioritize") != (self.other_task_id is not None):
            raise ValueError("插队需要指定同会话的另一项任务")
        if self.kind == "amend" and self.text is None:
            raise ValueError("请提供修订后的完整目标")
        if self.kind not in {"amend", "explain"} and self.text is not None:
            raise ValueError("此命令不接受普通消息")
        if self.kind != "resume" and self.has_task_options:
            raise ValueError("只有明确继续时才能核对范围和额度")
        return self


class Answer(Command):
    action: Literal["answer"]
    wait_id: Identifier
    answer: Text


class WaitOption(WireModel):
    option_id: Identifier
    label: str = Field(min_length=1, max_length=100)
    recommendation: str | None = Field(default=None, min_length=1, max_length=200)


class WaitQuestion(WireModel):
    question_id: Identifier
    text: str = Field(min_length=1, max_length=300)
    options: list[WaitOption] = Field(default_factory=list, max_length=8)
    multiple: bool = Field(default=False, strict=True)
    allow_text: bool = Field(default=True, strict=True)

    @model_validator(mode="after")
    def unambiguous(self):
        if not self.options and not self.allow_text:
            raise ValueError("问题没有可用的回答方式")
        if len({o.option_id for o in self.options}) != len(self.options):
            raise ValueError("选项编号重复")
        return self


class Questions(WireModel):
    questions: list[WaitQuestion] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def unique_questions(self):
        if len({q.question_id for q in self.questions}) != len(self.questions):
            raise ValueError("问题编号重复")
        return self


class EffectPreview(BaseModel):
    # Whitespace in content and diffs is significant.
    model_config = ConfigDict(extra="forbid")
    effect_id: Identifier
    kind: Literal["preview", "confirm"]
    area: Literal["file", "workspace_memory", "personal_memory"]
    operation: Literal["create", "append", "overwrite", "delete"]
    target: str
    expected_version: str | None
    digest: str
    content: str
    diff: str | None
    save_as: str | None


class WaitCard(WireModel):
    wait_id: Identifier
    expected_revision: int = Field(ge=1, strict=True)
    kind: Literal["answer", "decision"]
    questions: list[WaitQuestion] | None = None
    preview: EffectPreview | None = None

    @model_validator(mode="after")
    def payload(self):
        if self.kind == "answer":
            if self.preview is not None or not self.questions:
                raise ValueError("请提供问题")
            Questions(questions=self.questions)
        elif self.questions is not None or not self.preview:
            raise ValueError("请提供预览")
        return self


class ToolAnswer(WireModel):
    question_id: Identifier
    option_ids: list[Identifier] = Field(default_factory=list, max_length=8)
    text: str = Field(default="", max_length=1000)


class ToolResponse(Command):
    wait_id: Identifier
    kind: Literal["answer", "decision"]
    answers: list[ToolAnswer] | None = Field(default=None, min_length=1, max_length=4)
    choice: Literal["approve", "reject", "save_as"] | None = None

    @property
    def action(self):
        return "tool-response"

    @model_validator(mode="after")
    def payload(self):
        if (self.kind == "answer") != (self.answers is not None) or (self.kind == "decision") != (
            self.choice is not None
        ):
            raise ValueError("普通追问和操作决定不能混用")
        return self


class ProgressStep(WireModel):
    text: str
    status: Literal["pending", "running", "completed", "failed", "unknown"]


class PlanProgress(WireModel):
    revision: int
    steps: list[ProgressStep]
    reason: str | None = None


class Stop(Command):
    action: Literal["retry", "cancel"]


class ArtifactCommand(Command):
    action: Literal["confirm-proposal", "confirm", "retry-partial"]
    artifact_revision: int = Field(ge=1, strict=True)
    wait_id: Identifier | None = None


TurnCommand = Annotated[Answer | Stop | ArtifactCommand, Field(discriminator="action")]


class Snapshot(BaseModel):
    turn_id: str
    phase: Phase
    revision: int
    last_seq: int
    reason: str | None
    wait_id: str | None
    question: str | None
    text: str | None
    sources: list[dict] = Field(default_factory=list)
    external_sources: list[dict] = Field(default_factory=list)
    file_sources: list[dict] = Field(default_factory=list)
    artifact: dict | None = None
    artifact_revision: int | None = None
    allowed_actions: list[Action]


class EventRecord(BaseModel):
    seq: int
    phase: Phase


class EventPage(BaseModel):
    events: list[EventRecord]
    next_after: int
    has_more: bool


@dataclass(frozen=True)
class StepInput:
    prompt: str
    answer: str | None


@dataclass(frozen=True)
class Finish:
    text: str


@dataclass(frozen=True)
class Wait:
    question: str


@dataclass(frozen=True)
class Capability:
    """Pin a trusted implementation version; only explicitly pure steps are safe to replay."""

    version: int
    step: Callable[[StepInput], Finish | Wait]
    replay_safe: bool = False


class Publisher(Protocol):
    def publish(self, db: sqlite3.Connection, row: sqlite3.Row) -> int: ...


class Projection(Publisher, Protocol):
    def source_constraints(
        self, db: sqlite3.Connection, project_id: str, turn_id: str
    ) -> dict[str, bool]: ...

    def record_operation(self, db: sqlite3.Connection, row: sqlite3.Row) -> None: ...

    def prior(
        self, db: sqlite3.Connection, project_id: str, submission_id: str
    ) -> sqlite3.Row | None: ...
    def reserve(
        self,
        db: sqlite3.Connection,
        project_id: str,
        turn_id: str,
        submission: Submission,
        editions: dict[str, str],
    ) -> None: ...
