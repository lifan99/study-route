"""A native capability owns its result type and writes it under the worker fence."""

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Generic, TypeVar

from . import store
from .contracts import Conflict, Phase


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
