"""Operator-owned trial registry. A slot names exactly one private database."""

import os
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..db import DATABASE, connect
from ..private_spaces import Space, _disable, _enabled, provision
from ..runtime import pilot_quota
from .auth import digest

NAME = re.compile(r"[a-z][a-z0-9_-]{0,30}")
HEX = "^[0-9a-f]{32}$"
SHA = "^[0-9a-f]{64}$"


class Member(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    slot: str = Field(pattern=HEX)
    login: str = Field(pattern=SHA)
    cap: int = Field(ge=0, lt=2**63)
    checkpoint: str | None = Field(default=None, pattern=SHA)


class Trial(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    trial: str = Field(pattern=HEX)
    total: int = Field(ge=0, lt=2**63)
    mode: Literal["offline", "deepseek-flash"]
    students: dict[str, Member]

    @model_validator(mode="after")
    def validate_allocations(self):
        slots = list(self.students.values())
        if not slots or any(not NAME.fullmatch(name) for name in self.students):
            raise ValueError("请指定独立的学生代号")
        if len({m.slot for m in slots}) != len(slots) or len({m.login for m in slots}) != len(
            slots
        ):
            raise ValueError("不能复用其他学生的登录或数据库")
        if sum(m.cap for m in slots) > self.total:
            raise ValueError("个人额度之和超过本次试用总额")
        return self

    def member(self, name: str) -> Member:
        if name not in self.students:
            raise ValueError("没有预分配给此人的空间")
        return self.students[name]

    def write(self, root: Path):
        body = self.model_dump_json(indent=2)
        Trial.model_validate_json(body)
        temp = root / f".{uuid4().hex}.new"
        try:
            with temp.open("x") as f:
                f.write(body + "\n")
                f.flush()
                os.fsync(f.fileno())
            temp.replace(root / "trial.json")
            directory = os.open(root, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temp.unlink(missing_ok=True)


def load(root: Path) -> Trial:
    path = root / "trial.json"
    if (
        any(
            p.is_symlink()
            for p in (path, root / "spaces", root / "revoked", root / "operator.lock")
        )
        or not (root / "revoked").is_dir()
    ):
        raise ValueError("请使用原试用目录")
    return Trial.model_validate_json(path.read_bytes())


@contextmanager
def exclusive(root: Path):
    """Never copy or replace an active database. Serving holds the same lock."""
    import fcntl

    with (root / "operator.lock").open("rb") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("试用服务或其他操作正在进行，请先停止后重试") from None
        yield load(root)


def provision_trial(
    root: Path, allocations: dict[str, int], total: int, *, mode="offline"
) -> dict[str, str]:
    codes = {k: secrets.token_urlsafe(18) for k in allocations}
    trial = Trial(
        trial=uuid4().hex,
        mode=mode,
        total=total,
        students={
            k: Member(slot=uuid4().hex, cap=v, login=digest(codes[k]))
            for k, v in allocations.items()
        },
    )
    root.mkdir(mode=0o700)
    (root / "operator.lock").touch(mode=0o600)
    (root / "spaces").mkdir(mode=0o700)
    (root / "revoked").mkdir(mode=0o700)
    for name, member in trial.students.items():
        space = root / "spaces" / member.slot
        provision(space, name)
        with closing(connect(space)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("ALTER TABLE private_owner ADD COLUMN trial_id TEXT")
            db.execute("UPDATE private_owner SET trial_id=?", (trial.trial,))
            pilot_quota.install(db, member.cap)
    trial.write(root)
    return codes


def inspect_space(trial: Trial, space: Space):
    member = trial.member(space.subject)
    enabled = _enabled(space)
    uri = (space.root / DATABASE).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        owner = db.execute("SELECT trial_id FROM private_owner WHERE singleton=1").fetchone()
        if not owner or owner[0] != trial.trial:
            raise ValueError("空间来自另一场试用")
        bill = pilot_quota.read(db)
        if bill["cap"] != member.cap:
            raise ValueError("个人额度与最初分配不符")
    return enabled, bill


def spaces(root: Path, trial: Trial):
    for name, member in trial.students.items():
        yield Space(name, root / "spaces" / member.slot)


def report(root: Path):
    trial = load(root)
    rows = {}
    for space in spaces(root, trial):
        enabled, usage = inspect_space(trial, space)
        rows[space.subject] = usage | {
            "enabled": enabled,
            "stop_requested": blocked(root, space.subject),
        }
    return dict(
        mode=trial.mode,
        total=trial.total,
        students=rows,
        allocated=sum(r["cap"] for r in rows.values()),
        charged=sum(r["charged"] for r in rows.values()),
        held=sum(r["held"] for r in rows.values()),
    )


def blocked(root: Path, name: str):
    return (root / "revoked" / name).exists()


def retire(space: Space):
    """An unused space may not have application tables yet."""
    with closing(connect(space.root)) as db, db:
        if not db.execute("PRAGMA table_info(chat_recipients)").fetchone():
            db.execute("UPDATE private_owner SET enabled=0 WHERE subject=?", (space.subject,))
            return
    _disable(space)


def request_stop(root: Path, name: str):
    """The marker fences login immediately. Only a database acknowledgement completes the stop."""
    trial = load(root)
    member = trial.member(name)
    (root / "revoked" / name).touch(mode=0o600, exist_ok=True)
    space = Space(name, root / "spaces" / member.slot)
    if not inspect_space(trial, space)[0]:
        return True
    try:
        with exclusive(root) as latest:
            space = Space(name, root / "spaces" / latest.member(name).slot)
            if inspect_space(latest, space)[0]:
                retire(space)
    except ValueError:
        # While serving, the gateway drains HTTP operations and revokes
        # queued tasks under its own lock. The operator can check status.
        return False
    return not inspect_space(latest, space)[0]
