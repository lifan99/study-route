"""One frozen edition set for the chat and every read-only adapter."""

import json
from dataclasses import asdict, dataclass

from study_route.materials.library import LibraryEditions
from study_route.materials.turn_evidence import ScopeChanged

from . import catalog, selection


@dataclass(frozen=True)
class Policy:
    enabled: bool
    route: str
    vision: str = ""


@dataclass(frozen=True)
class Pin:
    pid: str
    sid: str
    route: str
    grants: dict[str, int]
    owners: dict[str, str]
    editions: dict[str, str]
    vision: str = ""

    def dump(self):
        return asdict(self)


def _grants(db, pid, sid, ids):
    changes = dict(
        db.execute(
            """SELECT library_id, sum(generation) FROM library_revocations
        WHERE project_id=? AND session_id IN ('',?) GROUP BY library_id""",
            (pid, sid),
        )
    )
    return {k: changes.get(k, 0) for k in sorted(ids)}


def pin(db, pid, sid, policy, *, choice=None):
    ids = selection.effective(db, pid, sid) if policy.enabled else set()
    if choice and choice.mode != "inherit":
        requested = set(choice.library_ids)
        if not requested <= ids:
            raise ScopeChanged("所选资料库超出会话可用范围")
        ids = requested
    return _snapshot(db, pid, sid, policy, ids)


def refresh(db, frozen: Pin) -> Pin:
    """Recheck only the original grant, never widen it to session defaults."""
    ids = set(frozen.grants)
    if not ids <= selection.effective(db, frozen.pid, frozen.sid):
        raise ScopeChanged("所选资料库已不可用")
    policy = Policy(True, frozen.route, frozen.vision)
    current = _snapshot(db, frozen.pid, frozen.sid, policy, ids)
    if current.grants != frozen.grants or current.owners != frozen.owners:
        raise ScopeChanged("资料库授权或成员已改变")
    return current


def _snapshot(db, pid, sid, policy, ids):
    rows = db.execute(
        """SELECT id,library_id,version FROM current_materials
    WHERE library_id IN (SELECT value FROM json_each(?)) ORDER BY id""",
        (json.dumps(sorted(ids)),),
    ).fetchall()
    return Pin(
        pid,
        sid,
        policy.route,
        _grants(db, pid, sid, ids),
        {mid: lid for mid, lid, _ in rows},
        {mid: v for mid, _, v in rows},
        policy.vision,
    )


def check(db, frozen, policy, purpose):
    if purpose not in {"read", "send", "resume", "publish"}:
        raise ValueError("未知操作")
    if (
        not policy.enabled
        or frozen.route != policy.route
        or not frozen.grants.keys() <= catalog.allowed(db, frozen.pid)
        or _grants(db, frozen.pid, frozen.sid, frozen.grants) != frozen.grants
    ):
        raise ScopeChanged("资料库权限已更改")
    owners = dict(
        db.execute(
            """SELECT m.id,m.library_id FROM materials m
        JOIN json_each(?) j ON j.key=m.id JOIN material_versions v ON v.material_id=m.id AND v.version=j.value""",
            (json.dumps(frozen.editions),),
        )
    )
    if owners != frozen.owners or not set(owners.values()) <= frozen.grants.keys():
        raise ScopeChanged("原始资料版本已不可用")
    return LibraryEditions(frozen.editions, pin=frozen)


def local_editions(db, pid, editions):
    """Only authority for using local library material from a workspace."""
    if not editions:
        return False
    owners = dict(
        db.execute(
            """SELECT m.id,m.library_id FROM materials m JOIN json_each(?) j ON j.key=m.id
        JOIN material_versions v ON v.material_id=m.id AND v.version=j.value WHERE m.library_id IS NOT NULL""",
            (json.dumps(editions),),
        )
    )
    return owners.keys() == editions.keys() and set(owners.values()) <= catalog.allowed(db, pid)


def authorize_open(db, pid, mid, version, tid=None, *, evidence=None, page=None, passage_id=None):
    if not local_editions(db, pid, {mid: version}):
        raise KeyError("资料不可用")
    if tid is None:
        return
    frozen = load_pin(db, pid, tid)
    if not frozen or frozen.editions.get(mid) != version or not evidence:
        raise KeyError("资料不可用")
    if not any(
        ref.get("material_id") == mid
        and ref.get("version") == version
        and (page is None or ref.get("page") == page)
        and (passage_id is None or ref.get("passage_id") == passage_id)
        for ref in evidence(db, pid, tid)
    ):
        raise KeyError("该回合没有此处证据")


def load_pin(db, pid, tid):
    row = db.execute(
        """SELECT c.context FROM runtime_chat_context c JOIN activity_runs r
        ON r.id=c.turn_id WHERE c.turn_id=? AND r.project_id=?""",
        (tid, pid),
    ).fetchone()
    saved = json.loads(row[0]).get("library_pin") if row else None
    if saved and saved["pid"] == pid:
        return Pin(**saved)
    return None


def view_owner(db, pid, mid, version, tid=None, *, evidence=None, page=None, passage_id=None):
    """Select an exact library edition or retain the project reader's current-only contract."""
    if db.execute(
        "SELECT 1 FROM materials WHERE id=? AND library_id IS NOT NULL", (mid,)
    ).fetchone():
        authorize_open(
            db, pid, mid, version, tid, evidence=evidence, page=page, passage_id=passage_id
        )
        return LibraryEditions({mid: version})
    from study_route.materials.library import require_current

    require_current(db, pid, mid, version)
    return pid
