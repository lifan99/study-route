"""Preferences belong to a workspace or to the single user of this data root.

Only enabled, frozen record versions can reach a model. The management surface
is local and can also see disabled preferences. Callers own the transaction.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import TYPE_CHECKING, Literal, TypedDict
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from study_route.runtime import effects
from study_route.runtime.contracts import Conflict
from study_route.runtime.gateway import Failure
from study_route.turns import store

from . import organizer

if TYPE_CHECKING:
    from .tool_scope import ToolScope

Owner = Literal["workspace", "personal"]


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1)
    text: str | SkipJsonSchema[None] = Field(default=None, min_length=1, max_length=4000)
    enabled: bool | SkipJsonSchema[None] = None
    scope: Owner | SkipJsonSchema[None] = None

    @model_validator(mode="after")
    def change_required(self):
        if self.model_fields_set == {"version"} or any(
            getattr(self, key) is None for key in self.model_fields_set
        ):
            raise ValueError("请指定要修改的内容")
        return self


class Record(BaseModel):
    id: str
    text: str
    source: str
    enabled: bool
    state: Literal["enabled", "disabled"]
    scope: Owner
    version: int


class MemoryReceipt(TypedDict):
    memory_id: str
    version: int
    duplicate: bool


class Preference(BaseModel):
    memory_id: str
    version: int
    scope: Owner
    text: str


def _record(row):
    spec = json.loads(row["spec"])
    personal = row["project_id"] is None
    return Record(
        id=row["id"],
        text=spec["text"],
        source="本人" if personal else spec["source"],
        enabled=row["state"] == "enabled",
        state=row["state"],
        scope="personal" if personal else "workspace",
        version=spec.get("version", 1),
    )


# An unowned legacy row is never evidence of explicit personal sharing.
_VISIBLE = """SELECT * FROM organizer_records WHERE
    ((project_id=? AND category='memories')
    OR (project_id IS NULL AND category='personal_memories'))"""


def _category(owner):
    return "memories" if owner is not None else "personal_memories"


def _rows(db, pid, *, enabled=False):
    return db.execute(
        _VISIBLE + " AND (?=0 OR state='enabled') ORDER BY project_id IS NULL, rowid DESC",
        (pid, enabled),
    )


def records(db, pid):
    store.get_project(db, pid)
    return [_record(r) for r in _rows(db, pid)]


def _get(db, pid, rid):
    row = db.execute(
        _VISIBLE + " AND id=?",
        (pid, rid),
    ).fetchone()
    if not row:
        raise KeyError("没有这条记忆")
    return _record(row)


def _text(value):
    value = value.strip()
    if not value or "\0" in value:
        raise ValueError("请输入偏好内容")
    return value


def _key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split()).rstrip("。！!")


def _topic(text):
    # Only unambiguous answer settings are mutually exclusive. Arbitrary facts coexist.
    if re.search(
        r"(?:用|使用)(?:简体中文|繁体中文|中文|汉语|英语|英文|日语|日文|法语|德语)(?:来?(?:回答|回复|交流|解释)|$)",
        text,
    ):
        return "language"
    if re.search(r"(?:简短|简洁|详细|简要)(?:地)?(?:回答|回复|解释)", text):
        return "detail"
    return None


def _match(db, pid, owner, text, *, exclude=None):
    key = _key(text)
    topic = _topic(text)
    for record in records(db, pid):
        if record.id == exclude or record.scope != owner:
            continue
        if _key(record.text) == key or (topic and record.enabled and _topic(record.text) == topic):
            return record
    return None


def _withdraw(db, pid, rid):
    # Older workspace requests lived directly on the record. Leave the original
    # idempotency fence behind when a record is edited, moved or deleted.
    db.execute(
        """INSERT OR IGNORE INTO withdrawn_memory_requests
       SELECT project_id,request_id FROM organizer_records
       WHERE id=? AND project_id=? AND request_id IS NOT NULL""",
        (rid, pid),
    )


def invalidate(db, owner: str | None, memory_id: str) -> None:
    # Legacy lesson and chat projections only knew a workspace epoch. Personal
    # records have always been tracked by exact ID and version, across projects.
    if owner is not None and _get(db, owner, memory_id).enabled:
        organizer.invalidate_memory_history(db, owner)
    db.execute(
        "DELETE FROM organizer_records WHERE id=? AND category=? AND project_id IS ?",
        (memory_id, _category(owner), owner),
    )


def _spec(record):
    return store.encode({"text": record.text, "source": record.source, "version": record.version})


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def create(db, pid, body):
    store.get_project(db, pid)
    text = _text(body.text)
    owner = pid if body.scope == "workspace" else None
    source = body.source if owner else "本人"
    if body.request_id:
        key = _hash(store.encode([owner, body.request_id]))
        digest = _hash(store.encode([text, source, body.enabled]))
        receipt = db.execute("SELECT * FROM memory_requests WHERE request_key=?", (key,)).fetchone()
        if receipt:
            try:
                current = _get(db, pid, receipt["memory_id"])
            except KeyError:
                raise Conflict("原记忆已撤回") from None
            if receipt["digest"] != digest or receipt["version"] != current.version:
                raise Conflict("原操作或记忆已改变")
            return current
        if owner:
            if db.execute(
                "SELECT 1 FROM withdrawn_memory_requests WHERE project_id=? AND request_id=?",
                (pid, body.request_id),
            ).fetchone():
                raise Conflict("原记忆已删除，该请求不能重放")
            old = db.execute(
                "SELECT * FROM organizer_records WHERE project_id=? AND category='memories' AND request_id=?",
                (pid, body.request_id),
            ).fetchone()
            if old:
                prior = _record(old)
                if (prior.text, prior.source, prior.enabled) != (text, source, body.enabled):
                    raise Conflict("原操作已改变")
                return prior
    current = _match(db, pid, body.scope, text)
    if current:
        if _key(current.text) != _key(text) or current.enabled != body.enabled:
            raise Conflict("已有相关偏好，请核对当前版本后修改")
    else:
        current = Record(
            id=uuid4().hex,
            scope=body.scope,
            version=1,
            text=text,
            source=source,
            enabled=body.enabled,
            state="enabled" if body.enabled else "disabled",
        )
        db.execute(
            "INSERT INTO organizer_records VALUES(?,?,?,NULL,?,?)",
            (current.id, owner, _category(owner), _spec(current), current.state),
        )
    if body.request_id:
        db.execute(
            "INSERT INTO memory_requests VALUES(?,?,?,?)",
            (key, digest, current.id, current.version),
        )
    return current


def edit(db, pid, rid, body: Edit):
    store.get_project(db, pid)
    record = _get(db, pid, rid)
    if body.version != record.version:
        raise Conflict("记忆已改变，请刷新后重试")
    data = body.model_dump(exclude_none=True)
    new = record.model_copy(update=data)
    if body.text is not None:
        new.text = _text(body.text)
    new.state = "enabled" if new.enabled else "disabled"
    if new.scope == "personal":
        new.source = "本人"
    if new == record:
        return record
    # Older workspaces can already contain conflicting or identical entries.
    # Switching one off never introduces a conflict, even in such a workspace.
    disabling = (
        record.enabled and not new.enabled and new.scope == record.scope and new.text == record.text
    )
    if not disabling and _match(db, pid, new.scope, new.text, exclude=rid):
        raise Conflict("目标范围内已有相关偏好")
    _withdraw(db, pid, rid)
    if record.enabled and record.scope == "workspace":
        organizer.invalidate_memory_history(db, pid)
    new.version += 1
    owner = pid if new.scope == "workspace" else None
    db.execute(
        """UPDATE organizer_records SET state=?,spec=?,project_id=?,category=?,request_id=NULL
                  WHERE id=?""",
        (new.state, _spec(new), owner, _category(owner), rid),
    )
    return new


def can_undo(db, pid, receipt):
    """Project a committed creation in the current read snapshot. DELETE rechecks it."""
    if receipt["operation"] != "create" or receipt["duplicate"]:
        return False
    try:
        return _get(db, pid, receipt["memory_id"]).version == receipt["version"]
    except KeyError:
        return False


def remove(db, pid, rid, version, effect_id=None):
    store.get_project(db, pid)
    current = _get(db, pid, rid)
    if version != current.version:
        raise Conflict("记忆版本已改变")
    if effect_id:
        row = db.execute(
            """SELECT e.turn_id FROM runtime_effects e JOIN runtime_turns t ON t.id=e.turn_id
                          WHERE e.effect_id=? AND t.project_id=?""",
            (effect_id, pid),
        ).fetchone()
        if not row or not any(
            r.get("memory_id") == rid
            and r["effect_id"] == effect_id
            and r["version"] == version
            and r["operation"] == "create"
            and not r["duplicate"]
            for r in effects.receipts(db, row[0]) or ()
        ):
            raise Conflict("只能撤销本次新建的原版本")
    _withdraw(db, pid, rid)
    invalidate(db, pid if current.scope == "workspace" else None, rid)


def grant(db, pid):
    return {r.id: r.version for r in map(_record, _rows(db, pid, enabled=True))}


def _allowed(scope):
    if not scope.private or scope.demo or scope.memories is None:
        raise Failure("egress_denied")


def effective(db, scope: ToolScope, query: str, *, prompt: str | None = None) -> list[Preference]:
    """Prefer the user's request, then local rules, then personal defaults.

    Resolve collisions before ranking literal matches, then scope and recency.
    Limit both the count and the length of every disclosed preference.
    """
    _allowed(scope)
    needle = _key(query)
    instruction = query if prompt is None else prompt
    blocked = set() if re.match(r"(?:请)?(?:删除|删掉)", instruction) else {_topic(instruction)}
    seen = set()
    ranked = []
    for pref in map(_record, _rows(db, scope.pid, enabled=True)):
        if scope.memories.get(pref.id) != pref.version:
            continue
        topic = _topic(pref.text)
        key = _key(pref.text)
        if (topic and topic in blocked) or key in seen:
            continue
        seen.add(key)
        if topic:
            blocked.add(topic)
        ranked.append(
            (
                (needle not in key, pref.scope == "personal"),
                Preference(
                    memory_id=pref.id, version=pref.version, scope=pref.scope, text=pref.text[:320]
                ),
            )
        )
    return [p for _, p in sorted(ranked, key=lambda pair: pair[0])[:8]]


def saved_refs(db, tid):
    # Also bind the user prompt that triggered an addition. It must not be
    # rediscovered through history after the user undoes that addition.
    return {
        f"saved_memory:{r['memory_id']}:{r['version']}"
        for r in effects.receipts(db, tid) or ()
        if r.get("memory_id") and r["operation"] != "delete"
    }


def input_refs(packet, *, strict=False):
    refs = set()
    shown = list(packet.get("memories", ()))
    for item in packet.get("tool_results", ()):
        if item["data"].get("kind") == "preferences":
            shown.extend(item["data"].get("memories", ()))
    for pref in shown:
        refs.add("memory")
        if "memory_id" in pref and "version" in pref:
            refs.add(f"memory:{pref['memory_id']}:{pref['version']}")
        elif strict:
            raise Failure("scope_changed")
    return refs


def check_refs(db, scope, refs):
    for ref in refs:
        if not ref.startswith(("memory:", "saved_memory:")):
            continue
        _allowed(scope)
        kind, rid, number = ref.split(":")
        try:
            current = _get(db, scope.pid, rid)
        except KeyError:
            raise Failure("scope_changed") from None
        if (
            not current.enabled
            or str(current.version) != number
            or (kind == "memory" and scope.memories.get(rid) != current.version)
        ):
            raise Failure("scope_changed")


def _target(db, scope, area, text):
    _allowed(scope)
    owner = "personal" if area == "personal_memory" else "workspace"
    record = _match(db, scope.pid, owner, text)
    if record and (not record.enabled or scope.memories.get(record.id) != record.version):
        raise Failure("scope_changed")
    return record


def _revision(record):
    return f"{record.id}:{record.version}" if record else None


def version(db, scope, area, target):
    return _revision(_target(db, scope, area, target))


def draft(db, scope, arguments):
    _allowed(scope)
    area = arguments["scope"] + "_memory"
    op = arguments["operation"]
    text = arguments["text"]
    if op == "create":
        old = _target(db, scope, area, text)
    else:
        try:
            old = _get(db, scope.pid, arguments["memory_id"])
        except KeyError:
            raise Failure("scope_changed") from None
        if (
            old.scope != arguments["scope"]
            or old.version != arguments["version"]
            or not old.enabled
            or scope.memories.get(old.id) != old.version
        ):
            raise Failure("scope_changed")
    duplicate = old and _key(old.text) == _key(text)
    return effects.Change(
        area=area,
        operation=op,
        target=old.text if old else text,
        expected_version=_revision(old),
        content=old.text if duplicate else text,
        diff=f"-{old.text}\n+{text}" if old and not duplicate else None,
    )


def save(db, scope: ToolScope, change: effects.Change) -> MemoryReceipt:
    """Called inside effects.commit_once under the same transaction as the receipt."""
    old = _target(db, scope, change.area, change.target)
    if _revision(old) != change.expected_version:
        raise Conflict("记忆已改变")
    duplicate = False
    if change.operation == "delete":
        remove(db, scope.pid, old.id, old.version)
        record = old
    elif old:
        duplicate = old.text == change.content
        record = (
            old
            if duplicate
            else edit(db, scope.pid, old.id, Edit(version=old.version, text=change.content))
        )
    else:
        record = create(
            db,
            scope.pid,
            organizer.Memory(
                text=change.content,
                source="本人",
                enabled=True,
                scope="personal" if change.area == "personal_memory" else "workspace",
            ),
        )
    return {"memory_id": record.id, "version": record.version, "duplicate": duplicate}
