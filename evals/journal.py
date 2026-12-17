"""Private, per-batch journal. Only physical transport receipts change spending."""

import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from study_route.db import default_data_dir, has_database
from study_route.legacy_names import LEGACY_NAME

from .cases import Key, Obj, _dump
from .profile import Manifest, _digest

_MARKER = ".studyroute-eval-v1"
_SCHEMA = """
CREATE TABLE batch (
    id TEXT PRIMARY KEY, manifest TEXT NOT NULL, cap INTEGER NOT NULL, budget_digest TEXT NOT NULL
);
CREATE TABLE events (
    attempt TEXT NOT NULL, event TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY(attempt,event)
);
CREATE TABLE calls (
    id TEXT PRIMARY KEY, amount INTEGER NOT NULL, state TEXT NOT NULL, actual INTEGER,
    attempt TEXT, role TEXT, phase TEXT
);
CREATE TABLE conflicts (
    id TEXT NOT NULL REFERENCES calls(id), actual INTEGER NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY(id,actual,state)
);
"""


def deadline_expired(
    deadline: float | None, monotonic_deadline: float | None, *, now: float
) -> bool:
    """A backward wall-clock adjustment must not extend the elapsed-time budget."""
    return (deadline is not None and now >= deadline) or (
        monotonic_deadline is not None and time.monotonic() >= monotonic_deadline
    )


def _private(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    expected = stat.S_IFDIR | 0o700 if directory else stat.S_IFREG | 0o600
    if (
        info.st_uid != os.getuid()
        or info.st_mode != expected
        or (not directory and info.st_nlink != 1)
    ):
        raise ValueError("unsafe evaluation storage")


def _root(root: Path, *, create: bool = False) -> None:
    parents = (*reversed(root.parents), root)
    if (
        not root.is_absolute()
        or ".." in root.parts
        or str(root) != os.environ.get("STUDYROUTE_EVAL_HOME")
        or any(p.is_symlink() for p in parents)
        or any((p / ".git").exists() or has_database(p) for p in parents)
        or root == Path.home()
        or root.is_relative_to(Path(__file__).resolve().parents[1])
        or root.is_relative_to(default_data_dir().resolve())
        or root.is_relative_to(Path.home() / ".local/share/study-route")
        or root.is_relative_to(Path.home() / ".local/share" / LEGACY_NAME)
    ):
        raise ValueError("unsafe evaluation home")
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    marker = root / _MARKER
    if create and not any(root.iterdir()):
        root.chmod(0o700)
        marker.touch(mode=0o600, exist_ok=False)
    _private(root, directory=True)
    if not marker.exists():
        raise ValueError("unmarked evaluation home")
    _private(marker)


def _money(amount: int) -> None:
    if type(amount) is not int or not 0 <= amount < 2**63:
        raise ValueError("expected nonnegative integer micro-yuan")


def _id(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing identifier")


def _balance(db: sqlite3.Connection) -> tuple[int, int, bool]:
    spent = held = 0
    paused = db.execute("SELECT 1 FROM conflicts LIMIT 1").fetchone() is not None
    for amount, actual in db.execute("SELECT amount,actual FROM calls WHERE state != 'not_sent'"):
        if actual is None:
            held += amount
        else:
            spent += actual
            paused |= actual > amount
    return spent, held, paused


@contextmanager
def _connect(directory: Path, *, write: bool = False, deadline: float | None = None):
    _root(directory.parent)
    _private(directory, directory=True)
    path = directory / "journal.sqlite3"
    _private(path)
    for suffix in ("-journal", "-wal", "-shm"):
        with suppress(FileNotFoundError):
            _private(path.with_name(path.name + suffix))
    # Optional monotonic deadline for a read-only replay. No detached reader survives a timeout.
    timeout = 10 if deadline is None else min(10, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=timeout)) as db, db:
        if deadline is not None:
            db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


@dataclass(frozen=True)
class Journal:
    directory: Path
    manifest: Manifest
    cap: int

    @property
    def batch(self) -> str:
        return self.directory.name

    @classmethod
    def create(cls, root: Path, manifest: Manifest, cap: int) -> "Journal":
        _money(cap)
        frozen = Manifest.model_validate_json(manifest.model_dump_json())
        _root(root, create=True)
        directory = root / uuid4().hex
        directory.mkdir(mode=0o700)
        (directory / "journal.sqlite3").touch(mode=0o600, exist_ok=False)
        journal = cls(directory, frozen, cap)
        with _connect(directory, write=True) as db:
            for statement in _SCHEMA.strip().rstrip(";").split(";"):
                db.execute(statement)
            db.execute(
                "INSERT INTO batch VALUES(?,?,?,?)",
                (journal.batch, frozen.model_dump_json(), cap, journal._budget_digest()),
            )
        return journal

    def _budget_digest(self):
        return _digest(["batch:budget", self.batch, self.manifest.fingerprint, self.cap])

    def _check_budget(self, db):
        # Older three-column batches remain readable for reports, never for dispatch.
        row = db.execute("SELECT * FROM batch WHERE id=?", (self.batch,)).fetchone()
        if "budget_digest" not in row.keys() or row["budget_digest"] != self._budget_digest():
            raise ValueError("missing or changed original budget")

    def require_budget(self):
        with self._transaction() as db:
            self._check_budget(db)

    @classmethod
    def open(cls, root: Path, batch: str) -> "Journal":
        if not re.fullmatch("[0-9a-f]{32}", batch):
            raise ValueError("invalid batch id")
        directory = root / batch
        with _connect(directory) as db:
            row = db.execute("SELECT manifest,cap FROM batch WHERE id=?", (batch,)).fetchone()
            if row is None:
                raise ValueError("batch mismatch")
            _money(row["cap"])
            return cls(directory, Manifest.model_validate_json(row["manifest"]), row["cap"])

    @contextmanager
    def _transaction(self, *, write: bool = False, deadline: float | None = None):
        with _connect(self.directory, write=write, deadline=deadline) as db:
            match = db.execute(
                "SELECT 1 FROM batch WHERE id=? AND cap=? AND json_extract(manifest,'$.fingerprint')=?",
                (self.batch, self.cap, self.manifest.fingerprint),
            ).fetchone()
            if not match:
                raise ValueError("batch identity or budget changed")
            yield db

    def _attempt(self, key: Key) -> str:
        if key not in self.manifest.keys and not (
            key.role in ("probe", "control")
            and any(
                k.case_id == key.case_id and k.revision == key.revision for k in self.manifest.keys
            )
        ):
            raise ValueError("attempt outside manifest")
        return _dump(asdict(key))

    def put(self, key: Key, event: str, value: Obj) -> None:
        """Append a sanitized event, e.g. node:<turn>:<command>:<step>:<stage>."""
        attempt = self._attempt(key)
        _id(event)
        if not isinstance(value, dict):
            raise ValueError("event must be a JSON object")
        payload = _dump(value)
        with self._transaction(write=True) as db:
            existing = db.execute(
                "SELECT value FROM events WHERE attempt=? AND event=?", (attempt, event)
            ).fetchone()
            if existing is None:
                db.execute("INSERT INTO events VALUES(?,?,?)", (attempt, event, payload))
            elif existing[0] != payload:
                raise ValueError("conflicting event")

    def read(self, key: Key) -> tuple[Obj, ...]:
        with self._transaction() as db:
            return tuple(
                {"event": event, "value": json.loads(value)}
                for event, value in db.execute(
                    "SELECT event,value FROM events WHERE attempt=? ORDER BY rowid",
                    (self._attempt(key),),
                )
            )

    def reserve(
        self,
        call: str,
        amount: int,
        *,
        key: Key | None = None,
        role: str | None = None,
        phase: str | None = None,
    ) -> bool:
        """Register one intent. The sender must also win mark_sent before I/O."""
        _id(call)
        _money(amount)
        for item in (role, phase):
            if item is not None:
                _id(item)
        attempt = self._attempt(key) if key is not None else None
        with self._transaction(write=True) as db:
            self._check_budget(db)
            spent, held, paused = _balance(db)
            # Metered runs have one owner. No subsequent dispatch until this
            # physical request has a receipt, even within the same attempt.
            if (
                self.manifest.profile.metered
                and db.execute(
                    "SELECT 1 FROM calls WHERE actual IS NULL AND state != 'not_sent' LIMIT 1"
                ).fetchone()
            ):
                return False
            allowed = not paused and spent + held + amount <= self.cap
            state = "registered" if allowed else "not_sent"
            cursor = db.execute(
                "INSERT INTO calls VALUES(?,?,?,NULL,?,?,?) ON CONFLICT(id) DO NOTHING",
                (call, amount, state, attempt, role, phase),
            )
            return allowed and cursor.rowcount == 1

    def registered(
        self, call: str, key: Key, role: str, phase: str, amount: int | None = None
    ) -> bool:
        """An exclusive restart may adopt only this exact, never handed-off reservation."""
        if role not in {"probe", "judge", "simulator"}:
            return False
        with self._transaction() as db:
            row = db.execute(
                """SELECT amount FROM calls WHERE id=? AND attempt=? AND role=? AND phase=?
                   AND state='registered' AND actual IS NULL""",
                (call, self._attempt(key), role, phase),
            ).fetchone()
            return (
                row is not None
                and (amount is None or row[0] == amount)
                and bool(
                    db.execute(
                        "SELECT 1 FROM events WHERE attempt=? AND event=?",
                        (self._attempt(key), "reconcile:registered:" + call),
                    ).fetchone()
                )
            )

    def mark_sent(
        self,
        call: str,
        *,
        deadline: float | None = None,
        monotonic_deadline: float | None = None,
        owner_alive: Callable[[], bool] | None = None,
    ) -> bool:
        """Claim the single handoff to transport. A crash after this point is pending."""
        _id(call)
        with self._transaction(write=True) as db:
            self._check_budget(db)
            spent, held, paused = _balance(db)
            if paused or spent + held > self.cap:
                return False
            # Acquiring the SQLite writer lock can itself cross the deadline.
            expired = deadline_expired(deadline, monotonic_deadline, now=time.time())
            detached = owner_alive is not None and not owner_alive()
            changed = db.execute(
                "UPDATE calls SET state=? WHERE id=? AND state='registered'",
                ("not_sent" if expired or detached else "pending", call),
            ).rowcount
        # Commit a released hold before reporting the block to the observer.
        if changed and expired:
            raise TimeoutError("evaluation deadline")
        if changed and detached:
            raise InterruptedError("evaluation driver stopped")
        return changed == 1

    def settle(self, call: str, actual: int | None, *, failed: bool = False) -> None:
        """Record a transport receipt. Unknown usage cannot cancel a hold or a known receipt."""
        _id(call)
        if actual is not None:
            _money(actual)
        with self._transaction(write=True) as db:
            row = db.execute("SELECT actual,state FROM calls WHERE id=?", (call,)).fetchone()
            if row is None or row["state"] not in ("pending", "unknown", "complete", "failed"):
                raise ValueError("no transport claim")
            state = "unknown" if actual is None else "failed" if failed else "complete"
            if row["actual"] is None:
                db.execute("UPDATE calls SET state=?,actual=? WHERE id=?", (state, actual, call))
                return
            if actual is None or (actual == row["actual"] and state == row["state"]):
                return
            db.execute("INSERT OR IGNORE INTO conflicts VALUES(?,?,?)", (call, actual, state))
        # Raise after commit so other connections see the pause and both receipts.
        raise ValueError("conflicting receipt")

    def snapshot(self, *, deadline: float | None = None) -> Obj:
        with self._transaction(deadline=deadline) as db:
            spent, held, paused = _balance(db)
            attempts = {self._attempt(key): [] for key in self.manifest.keys}
            for attempt, event, value in db.execute(
                "SELECT attempt,event,value FROM events ORDER BY rowid"
            ):
                attempts.setdefault(attempt, []).append(
                    {"event": event, "value": json.loads(value)}
                )
            calls = {}
            for row in db.execute("SELECT * FROM calls ORDER BY rowid"):
                item = dict(row)
                attempt = item.pop("attempt")
                if attempt is not None:
                    attempts.setdefault(attempt, [])
                item["key"] = json.loads(attempt) if attempt is not None else None
                item["conflicts"] = []
                calls[item.pop("id")] = item
            for call, amount, state in db.execute(
                "SELECT id,actual,state FROM conflicts ORDER BY rowid"
            ):
                calls[call]["conflicts"].append({"actual": amount, "state": state})
            pending = [
                call
                for call, item in calls.items()
                if item["actual"] is None and item["state"] != "not_sent"
            ]
            return {
                "version": 1,
                "batch": self.batch,
                "manifest": self.manifest.model_dump(mode="json"),
                "attempts": [
                    {"key": json.loads(key), "events": events} for key, events in attempts.items()
                ],
                "calls": calls,
                "cap": self.cap,
                "spent": spent,
                "held": held,
                "paused": paused or spent + held > self.cap,
                "pending": pending,
                "retryable": False,
            }
