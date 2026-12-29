"""Workspace defaults and persistent conversation choices."""

import json
import time

from study_route.turns import store

from .catalog import allowed


def _advance(db, pid, sid):
    db.execute(
        """INSERT INTO library_choice_revisions VALUES(?,?,1)
        ON CONFLICT(project_id,session_id) DO UPDATE SET revision=revision+1""",
        (pid, sid),
    )


def choice_etag(db, pid, sid):
    """Read both revisions in the same transaction as the choice itself."""
    revisions = dict(
        db.execute(
            """SELECT session_id, revision FROM library_choice_revisions
           WHERE project_id=? AND session_id IN (?, '')""",
            (pid, sid),
        )
    )
    return f'"{revisions.get(sid, 0)}-{revisions.get("", 0)}"'


def defaults(db, pid):
    return [
        r[0]
        for r in db.execute(
            "SELECT library_id FROM library_defaults WHERE project_id=? ORDER BY rowid", (pid,)
        )
    ]


def require_libraries(db, pid, ids):
    if not set(ids) <= allowed(db, pid):
        raise ValueError("资料库不在工作区可用范围内")


def set_defaults(db, pid, ids):
    require_libraries(db, pid, ids)
    if set(ids) != set(defaults(db, pid)):
        _advance(db, pid, "")
    db.execute("DELETE FROM library_defaults WHERE project_id=?", (pid,))
    db.executemany(
        "INSERT INTO library_defaults VALUES(?,?)", ((pid, lid) for lid in dict.fromkeys(ids))
    )


def selection(db, pid, sid):
    store.get_project(db, pid)
    check_not_deleted(db, pid, sid)
    row = db.execute(
        "SELECT mode,library_ids FROM session_libraries WHERE project_id=? AND session_id=?",
        (pid, sid),
    ).fetchone()
    if not row:
        return {"mode": "inherit", "library_ids": []}
    return {"mode": row[0], "library_ids": json.loads(row[1])}


def effective(db, pid, sid):
    choice = selection(db, pid, sid)
    ids = defaults(db, pid) if choice["mode"] == "inherit" else choice["library_ids"]
    return set(ids) & allowed(db, pid)


def set_selection(db, pid, sid, mode, ids, *, confirm_close=False):
    if mode not in ("selected", "none", "inherit") or (mode == "selected") != bool(ids):
        raise ValueError("指定资料库时请选择至少一个库")
    require_libraries(db, pid, ids)
    before = selection(db, pid, sid)
    # A confirmed close must also supersede delayed writes based on an earlier
    # "none". Other no-op updates must not invalidate running task policies.
    if (
        before["mode"] != mode
        or before["library_ids"] != list(dict.fromkeys(ids))
        or (confirm_close and mode == "none")
    ):
        _advance(db, pid, sid)
    # Removal is durable even when the very same selection is granted again.
    # Explicit choices revoke removed libraries. Editing workspace defaults alone
    # intentionally leaves already running turns pinned to the earlier defaults.
    keep = set(defaults(db, pid) if mode == "inherit" else ids)
    if mode != "inherit" or selection(db, pid, sid)["mode"] == "selected":
        for lid in allowed(db, pid) - keep:
            _invalidate(db, pid, sid, lid)
    db.execute(
        """INSERT INTO session_libraries VALUES(?,?,?,?,?) ON CONFLICT(project_id,session_id)
        DO UPDATE SET mode=excluded.mode,library_ids=excluded.library_ids""",
        (pid, sid, mode, json.dumps(list(dict.fromkeys(ids))), time.time_ns() // 1000),
    )


def check_not_deleted(db, pid, sid):
    # A stale tab must not recreate a deleted session with broader default grants.
    if (
        sid
        and db.execute(
            "SELECT 1 FROM hidden_chats WHERE project_id=? AND session_id=? AND state='deleted'",
            (pid, sid),
        ).fetchone()
    ):
        raise KeyError("此对话已删除，请新建对话。")


def touch_session(db, pid, sid):
    if sid:
        check_not_deleted(db, pid, sid)
        db.execute(
            "DELETE FROM hidden_chats WHERE project_id=? AND session_id=? AND state='archived'",
            (pid, sid),
        )
        db.execute(
            """INSERT INTO session_libraries VALUES(?,?,'inherit','[]',?)
        ON CONFLICT(project_id,session_id) DO UPDATE SET position=excluded.position""",
            (pid, sid, time.time_ns() // 1000),
        )


def _invalidate(db, pid, sid, lid):
    db.execute(
        """INSERT INTO library_revocations VALUES(?,?,?,1)
       ON CONFLICT(project_id,session_id,library_id) DO UPDATE SET generation=generation+1""",
        (pid, sid, lid),
    )


def observe_model_policy(db, policy_for, *, previous_routes=()):
    """A later grant must never bring an earlier, explicitly revoked call back."""
    for pid, route in db.execute("SELECT project_id,route FROM library_model_routes").fetchall():
        policy = policy_for(db, pid)
        if policy.enabled and route in (policy.route, *previous_routes):
            continue
        withdraw_model_policy(db, pid)


def withdraw_model_policy(db, pid):
    for lid in allowed(db, pid):
        _invalidate(db, pid, "", lid)
    db.execute("DELETE FROM library_model_routes WHERE project_id=?", (pid,))


def revoke(db, pid, lid):
    _invalidate(db, pid, "", lid)
    if lid in defaults(db, pid):
        _advance(db, pid, "")
    db.execute("DELETE FROM library_defaults WHERE project_id=? AND library_id=?", (pid, lid))
    rows = db.execute(
        "SELECT session_id,library_ids FROM session_libraries WHERE project_id=? AND mode='selected'",
        (pid,),
    ).fetchall()
    for sid, raw in rows:
        ids = json.loads(raw)
        if lid in ids:
            ids.remove(lid)
            set_selection(db, pid, sid, "selected" if ids else "none", ids)
