"""Drive committed work independently of the submitting HTTP connection."""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread

from .contracts import Finish, Wait
from .gateway import Outcome
from .native import NativeResult
from .service import Claim, TurnService


def _wait_for_database(stop: Event, error: sqlite3.Error, turn_id: str | None) -> None:
    code = getattr(error, "sqlite_errorcode", 0) & 255
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        stop.wait(0.1)
        return
    # Exception text may contain record content, including text from a database trigger.
    logging.getLogger(__name__).warning(
        "SQLite %s, turn=%s", getattr(error, "sqlite_errorname", "unknown"), turn_id
    )
    stop.wait(1)


def _publish(
    service: TurnService,
    claim: Claim,
    decision: Finish | Wait | Outcome | NativeResult | None,
    stop: Event,
) -> None:
    """A database retry reuses the in-memory result only while the original fence holds."""
    while True:
        try:
            service.finish(claim, decision)
            return
        except sqlite3.Error as error:
            _wait_for_database(stop, error, claim.turn_id)
            if stop.is_set():
                return


def _execute(service: TurnService, claim: Claim, stop: Event) -> None:
    try:
        decision = service.execute(claim)
    except Exception:
        # A capability exception can contain student text. Only publish a stable code.
        decision = None
    _publish(service, claim, decision, stop)


def _drive(service: TurnService, stop: Event) -> None:
    active: dict[str, Thread] = {}
    try:
        while not stop.is_set():
            active = {tid: thread for tid, thread in active.items() if thread.is_alive()}
            try:
                service.reap_expired()
                claim = (
                    service.claim(frozenset(active))
                    if service.capabilities and len(active) < 2
                    else None
                )
            except sqlite3.Error as error:
                _wait_for_database(stop, error, None)
                continue
            if claim is None:
                stop.wait(0.1 if service.capabilities else 1.0)
                continue
            step = Thread(
                target=_execute,
                args=(service, claim, stop),
                name="study-route-turn-step",
                daemon=True,
            )
            active[claim.turn_id] = step
            step.start()
    finally:
        for step in active.values():
            step.join(timeout=0.3)


@contextmanager
def running(service: TurnService) -> Iterator[None]:
    """Reap even when admission is closed. Two slots isolate one blocked local step."""
    stop = Event()
    worker = Thread(
        target=_drive, args=(service, stop), name="study-route-turn-worker", daemon=True
    )
    service.start_instance()
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)
        service.stop_instance()
