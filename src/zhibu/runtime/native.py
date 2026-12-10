"""A native capability owns its result type and writes it under the worker fence."""

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Generic, Literal, TypeVar

from . import store
from .contracts import Action, ActivitySubmission, ArtifactCommand, Conflict, Phase


@dataclass(frozen=True)
class Ownership:
    project_id: str
    turn_id: str
    generation: int

    def require_owner(self, db: sqlite3.Connection) -> None:
        if not store.owns(store.load(db, self.project_id, self.turn_id), self.generation):
            raise Conflict("执行权已失效")


@dataclass(frozen=True)
class Execution(Ownership):
    open_db: Callable[[], sqlite3.Connection]
    write: Callable[[], AbstractContextManager[sqlite3.Connection]]


class NativeResult:
    """An opaque result that only its registered capability can commit."""


Result = TypeVar("Result", bound=NativeResult)


class NativeCapability(ABC, Generic[Result]):
    version = 1
    replay_safe = True
    result_type: type[Result]

    @abstractmethod
    def supports_route(self, route: str) -> bool: ...

    @abstractmethod
    def execute(self, execution: Execution) -> Result: ...

    @abstractmethod
    def commit(
        self, db: sqlite3.Connection, owner: Ownership, result: Result
    ) -> tuple[Phase, str | None]: ...


@dataclass(frozen=True)
class Publication:
    """Public fields selected by the capability, separate from its private checkpoints."""

    phase: Phase
    artifact: dict
    reason: str | None = None
    actions: tuple[Action, ...] = ()
    public_state: Literal["partial", "failed"] | None = None


class ActivityCapability(NativeCapability[Result]):
    """Existing activity identity, with independent admission and pinned continuation."""

    can_continue: bool = True
    commands: frozenset[Action] = frozenset()

    @abstractmethod
    def reserve(
        self, db: sqlite3.Connection, pid: str, tid: str, request: ActivitySubmission
    ) -> str:
        """Validate scope, reserve the compatibility row and return its pinned route."""

    @abstractmethod
    def commit(self, db: sqlite3.Connection, owner: Ownership, result: Result) -> Publication: ...

    def prepare_command(self, db: sqlite3.Connection, row: sqlite3.Row, command: ArtifactCommand):
        """Validate the domain operation and persist its authorized continuation."""
        raise Conflict("此能力不接受该操作")
