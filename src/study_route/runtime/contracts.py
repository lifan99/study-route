"""Commands cross a process boundary. Capability code returns data and owns no write connection."""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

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
Action = Literal["answer", "cancel", "retry", "confirm-proposal", "confirm", "retry-partial"]
ReadScope = Literal["visible", "unavailable", "version_changed"]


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


class Submission(ActivityIdentity):
    materials_requested: bool = Field(default=True, strict=True)
    attachment_ids: list[Identifier] = Field(default_factory=list, max_length=5)
    import_id: Identifier | None = None
    web_requested: bool | None = Field(default=None, strict=True)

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
        if self.capability != "chat" and self.reasoning_effort is not None:
            raise ValueError("思考档位只用于普通对话")
        if self.capability != "chat" and self.model_fields_set & {
            "attachment_ids",
            "import_id",
            "web_requested",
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


class Answer(Command):
    action: Literal["answer"]
    wait_id: Identifier
    answer: Text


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
