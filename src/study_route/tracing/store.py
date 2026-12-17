"""Separate, expiring local traces. Each operation owns its short SQLite transaction."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, suppress
from copy import copy
from pathlib import Path

from study_route.db import has_database

from .calls import CallKey
from .redact import project_call

_DETAIL = 7 * 86400
_SUMMARY = 30 * 86400
_STATES = {"prepared", "blocked", "attempted", "response", "invalid", "unknown", "rejected"}


def _encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _digest(value):
    return hashlib.sha256(_encode(value).encode()).hexdigest()


def _private(path, directory):
    info = path.lstat()
    expected = 0o700 if directory else 0o600
    if (
        not (
            stat.S_ISDIR(info.st_mode)
            if directory
            else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        )
        or stat.S_IMODE(info.st_mode) != expected
        or info.st_uid != os.getuid()
    ):
        raise ValueError("追踪目录或文件权限不安全")


def _location(root, state_home):
    root = root.expanduser().absolute()
    base = (state_home or (Path.home() / ".local/state")).expanduser().absolute()
    directory = base / "study-route/traces" / _digest(str(root))
    if directory.resolve() != directory or root.resolve() != root:
        raise ValueError("追踪路径不允许链接")
    forbidden = [root]
    if eval_home := os.environ.get("STUDYROUTE_EVAL_HOME"):
        forbidden.append(Path(eval_home).expanduser().resolve())
    if (
        any(directory.is_relative_to(p) or p.is_relative_to(directory.parent) for p in forbidden)
        or any(part.lower() in {"backup", "backups", "evals"} for part in directory.parts)
        or any(has_database(p) for p in (directory, *directory.parents))
    ):
        raise ValueError("追踪目录必须与业务数据、备份和测评隔离")
    return directory / "trace.sqlite3"


class TraceStore:
    """Bind a sink with trace_view.sink_for_turn. Unbound writes fail closed."""

    _scope = None
    _enabled = None

    def __init__(
        self,
        root: Path,
        clock: Callable[[], int] = lambda: int(time.time()),
        *,
        state_home: Path | None = None,
        readonly: bool = False,
    ):
        self.root = root.absolute()
        self.clock = clock
        self.path = _location(root, state_home)
        self.readonly = readonly
        if readonly:
            with self._db():
                return
        self.path.parents[2].mkdir(parents=True, exist_ok=True, mode=0o700)
        for parent in (self.path.parents[1], self.path.parent):
            parent.mkdir(exist_ok=True, mode=0o700)
            _private(parent, True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS scopes(
                scope TEXT PRIMARY KEY, epoch INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS markers(
                ticket TEXT PRIMARY KEY, scope TEXT, turn TEXT, route TEXT, proof TEXT, expires INTEGER)""")
            db.execute("""CREATE TABLE IF NOT EXISTS events(
                scope TEXT, request TEXT, turn TEXT, step TEXT, generation INTEGER, attempt INTEGER,
                state TEXT, created INTEGER, summary TEXT, detail TEXT, proof TEXT, conflict INTEGER DEFAULT 0,
                PRIMARY KEY(scope,request,turn,step,generation,attempt,state))""")

    @contextmanager
    def _db(self):
        if self.path.resolve() != self.path:
            raise ValueError("追踪路径不允许链接")
        _private(self.path.parents[1], True)
        _private(self.path.parent, True)
        _private(self.path, False)
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.is_symlink():
                raise ValueError("追踪路径不允许链接")
            if sidecar.exists():
                try:
                    _private(sidecar, False)
                except FileNotFoundError:
                    pass  # Another writer has just committed.
        mode = "ro" if self.readonly else "rw"
        with (
            closing(
                sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=0.5)
            ) as db,
            db,
        ):
            db.execute("PRAGMA secure_delete=ON")
            db.row_factory = sqlite3.Row
            yield db

    def _bind(self, project, session, request, enabled, proof):
        sink = copy(self)
        sink._scope = _digest([project, session])
        sink._request = _digest(request)
        sink._enabled = enabled
        sink._proof = proof
        with self._db() as db:
            sink._epoch = sink._current(db)
        return sink

    def _current(self, db):
        row = db.execute("SELECT epoch FROM scopes WHERE scope=?", (self._scope,)).fetchone()
        return row[0] if row else 0

    @property
    def detail(self):
        return self._enabled is not None and self._enabled() is True

    def record(self, key: CallKey, state: str, data: dict) -> None:
        if not self._scope or state not in _STATES:
            return
        proof = None
        if (
            self.detail
            and state in ("attempted", "response")
            and ("request" in data or "response" in data)
        ):
            proof = self._proof(key, state, data)
        projected = project_call(data, detail=bool(proof))
        payload = projected.pop("request" if state == "attempted" else "response", None)
        projected.pop("response", None)
        projected.pop("request", None)
        detail = (
            _encode({"request" if state == "attempted" else "response": payload})
            if payload
            else None
        )
        identity = (self._scope, self._request, key.turn_id, key.step, key.generation, key.attempt)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._current(db) != self._epoch:
                return
            if detail and (
                not self.detail
                or state == "response"
                and not db.execute(
                    """SELECT 1 FROM events WHERE scope=? AND request=? AND turn=? AND step=?
                AND generation=? AND attempt=? AND state='attempted' AND detail IS NOT NULL
                AND proof=? AND created>?""",
                    (*identity, proof, self.clock() - _DETAIL),
                ).fetchone()
            ):
                detail = None
            db.execute(
                """INSERT INTO events(scope,request,turn,step,generation,attempt,state,
                created,summary,detail,proof) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT DO UPDATE SET conflict=1,summary='{}',detail=NULL,proof=NULL
                WHERE summary<>excluded.summary OR detail IS NOT excluded.detail OR proof IS NOT excluded.proof""",
                (
                    *identity,
                    state,
                    self.clock(),
                    _encode(projected),
                    detail,
                    proof if detail else None,
                ),
            )

    def marker_path(self, ticket):
        if not isinstance(ticket, str) or not re.fullmatch("[0-9a-f]{32}", ticket):
            raise ValueError("无效标记")
        return self.path.parent / f"marker-{ticket}.json"

    def issue(self, ticket, project, session, turn, route, proof, scene):
        scope = _digest([project, session])
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            created = db.execute(
                "SELECT min(created) FROM events WHERE scope=? AND turn=?", (scope, turn)
            ).fetchone()[0]
            if created is None or created + _SUMMARY <= self.clock():
                raise ValueError("追踪已清除或过期")
            db.execute(
                "INSERT INTO markers VALUES(?,?,?,?,?,?)",
                (
                    ticket,
                    scope,
                    turn,
                    route,
                    proof,
                    min(self.clock() + _DETAIL, created + _SUMMARY),
                ),
            )
            with os.fdopen(
                os.open(self.marker_path(ticket), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                "w",
                encoding="utf-8",
            ) as f:
                f.write(_encode(dict(scene, ticket=ticket)))

    def ticket(self, ticket):
        self.marker_path(ticket)
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM markers WHERE ticket=? AND expires>?", (ticket, self.clock())
            ).fetchone()
            if not row:
                raise ValueError("无效标记或标记已过期")
            return dict(row)

    def _forget(self, db, clause, args):
        for (ticket,) in db.execute(
            "DELETE FROM markers WHERE " + clause + " RETURNING ticket", args
        ):
            # A damaged sidecar must never block clearing the trace or revoking its ticket.
            with suppress(OSError, ValueError):
                self.marker_path(ticket).unlink(missing_ok=True)

    def clear(self, project: str, session: str) -> int:
        scope = _digest([project, session])
        with self._db() as db:
            db.execute(
                """INSERT INTO scopes VALUES(?,1) ON CONFLICT DO UPDATE SET epoch=epoch+1""",
                (scope,),
            )
            self._forget(db, "scope=?", (scope,))
            return db.execute("DELETE FROM events WHERE scope=?", (scope,)).rowcount

    def prune(self) -> int:
        now = self.clock()
        with self._db() as db:
            self._forget(db, "expires<=?", (now,))
            count = db.execute("DELETE FROM events WHERE created<=?", (now - _SUMMARY,)).rowcount
            return (
                count
                + db.execute(
                    """UPDATE events SET detail=NULL,proof=NULL
                WHERE detail IS NOT NULL AND created<=?""",
                    (now - _DETAIL,),
                ).rowcount
            )

    def _turns(self):
        with self._db() as db:
            return [tuple(row) for row in db.execute("SELECT DISTINCT scope,turn FROM events")]

    def _discard(self, scope, turn):
        with self._db() as db:
            self._forget(db, "scope=? AND turn=?", (scope, turn))
            return db.execute("DELETE FROM events WHERE scope=? AND turn=?", (scope, turn)).rowcount

    def still_current(self, project, session, turn, events) -> bool:
        """A long inspection must not release records that expired while rendering."""
        live = {
            (
                r["step"],
                r["generation"],
                r["attempt"],
                "unknown" if r["conflict"] else r["state"],
            ): r["detail"] is not None
            for r in self._events(project, session, turn)
        }
        for event in events:
            key = tuple(event[k] for k in ("step", "generation", "attempt", "state"))
            if key not in live or ("detail" in event and not live[key]):
                return False
        return True

    def _events(self, project, session, turn):
        now = self.clock()
        with self._db() as db:
            return db.execute(
                """SELECT request,step,generation,attempt,state,summary,conflict,
                CASE WHEN created>? THEN detail END AS detail,proof
                FROM events WHERE scope=? AND turn=? AND created>? ORDER BY rowid""",
                (now - _DETAIL, _digest([project, session]), turn, now - _SUMMARY),
            ).fetchall()
