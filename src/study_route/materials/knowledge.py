"""Project-owned collections of existing materials and chat scope selections."""

import json
import time
from uuid import uuid4

from study_route.materials import library
from study_route.runtime.contracts import Conflict
from study_route.turns import store


def init_db(db):
    for statement in (
        """CREATE TABLE IF NOT EXISTS knowledge_libraries(
           id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
           name TEXT NOT NULL, UNIQUE(project_id,name))""",
        """CREATE TABLE IF NOT EXISTS knowledge_members(
           library_id TEXT NOT NULL REFERENCES knowledge_libraries(id), material_id TEXT NOT NULL
           REFERENCES materials(id), PRIMARY KEY(library_id, material_id))""",
        """CREATE TABLE IF NOT EXISTS knowledge_defaults(
           project_id TEXT NOT NULL REFERENCES projects(id), library_id TEXT NOT NULL
           REFERENCES knowledge_libraries(id), PRIMARY KEY(project_id,library_id))""",
        """CREATE TABLE IF NOT EXISTS chat_library_selections(
           project_id TEXT NOT NULL REFERENCES projects(id), session_id TEXT NOT NULL,
           mode TEXT NOT NULL, library_ids TEXT NOT NULL, position INTEGER NOT NULL, PRIMARY KEY(project_id,session_id))""",
    ):
        db.execute(statement)


def libraries(db, pid):
    store.get_project(db, pid)
    return [
        dict(row)
        for row in db.execute(
            "SELECT id,name FROM knowledge_libraries WHERE project_id=? ORDER BY name,id", (pid,)
        )
    ]


def create(db, pid, name):
    store.get_project(db, pid)
    if db.execute(
        "SELECT 1 FROM knowledge_libraries WHERE project_id=? AND name=?", (pid, name)
    ).fetchone():
        raise Conflict("此项目已有同名资料库")
    kid = uuid4().hex
    db.execute("INSERT INTO knowledge_libraries VALUES(?,?,?)", (kid, pid, name))
    return {"id": kid, "name": name}


def require_libraries(db, pid, ids):
    store.get_project(db, pid)
    count = db.execute(
        """SELECT count(*) FROM knowledge_libraries WHERE project_id=?
        AND id IN (SELECT value FROM json_each(?))""",
        (pid, json.dumps(ids)),
    ).fetchone()[0]
    if count != len(ids):
        raise KeyError("资料库重复或不属于当前项目")


def defaults(db, pid):
    return [
        row[0]
        for row in db.execute(
            "SELECT library_id FROM knowledge_defaults WHERE project_id=? ORDER BY library_id",
            (pid,),
        )
    ]


def set_defaults(db, pid, ids):
    require_libraries(db, pid, ids)
    db.execute("DELETE FROM knowledge_defaults WHERE project_id=?", (pid,))
    db.executemany("INSERT INTO knowledge_defaults VALUES(?,?)", ((pid, k) for k in ids))


def selection(db, pid, sid):
    store.get_project(db, pid)
    row = db.execute(
        "SELECT mode,library_ids FROM chat_library_selections WHERE project_id=? AND session_id=?",
        (pid, sid),
    ).fetchone()
    return (
        {"mode": row[0], "library_ids": json.loads(row[1])}
        if row
        else {"mode": "inherit", "library_ids": []}
    )


def set_selection(db, pid, sid, mode, ids):
    if (mode == "selected") != bool(ids):
        raise ValueError("请选择资料库，或明确选择继承或不用库")
    require_libraries(db, pid, ids)
    db.execute(
        """INSERT INTO chat_library_selections VALUES(?,?,?,?,?) ON CONFLICT(project_id,session_id)
               DO UPDATE SET mode=excluded.mode,library_ids=excluded.library_ids""",
        (pid, sid, mode, json.dumps(ids), time.time_ns() // 1000),
    )


def touch_session(db, pid, sid):
    if sid:
        db.execute(
            """INSERT INTO chat_library_selections VALUES(?,?,'inherit','[]',?)
                   ON CONFLICT(project_id,session_id) DO UPDATE SET position=excluded.position""",
            (pid, sid, time.time_ns() // 1000),
        )


def members(db, pid, ids):
    return [
        dict(row)
        for row in db.execute(
            """SELECT DISTINCT m.id,m.name,m.version,
        EXISTS(SELECT 1 FROM material_passages p
               JOIN material_passage_locations l ON l.passage_rowid=p.passage_rowid
               JOIN material_versions v ON v.material_id=p.material_id AND v.version=p.version
               WHERE p.material_id=m.id AND p.version=m.version AND p.evidence_use='eligible'
               AND l.parser_version=json_extract(?, '$.' || v.format)) AS ready
        FROM knowledge_members km JOIN knowledge_libraries k ON k.id=km.library_id
        JOIN current_materials m ON m.id=km.material_id AND m.project_id=k.project_id
        WHERE k.project_id=? AND k.id IN (SELECT value FROM json_each(?)) ORDER BY m.name,m.id""",
            (library._active_parsers(), pid, json.dumps(ids)),
        )
    ]


def member(db, pid, kid, mid, *, add):
    require_libraries(db, pid, [kid])
    if add:
        if not db.execute(
            "SELECT 1 FROM current_materials WHERE project_id=? AND id=?", (pid, mid)
        ).fetchone():
            raise KeyError("当前项目找不到该文件")
        db.execute("INSERT OR IGNORE INTO knowledge_members VALUES(?,?)", (kid, mid))
    else:
        db.execute("DELETE FROM knowledge_members WHERE library_id=? AND material_id=?", (kid, mid))


def effective_ids(db, pid, sid):
    choice = selection(db, pid, sid)
    return defaults(db, pid) if choice["mode"] == "inherit" else choice["library_ids"]


def turn_ids(db, pid, req):
    if (
        not req.materials_requested
        or req.material_ids
        or req.source
        or req.attachment_ids
        or req.import_id
        or req.session_id is None
    ):
        return []
    return effective_ids(db, pid, req.session_id)


def pinned_members(db, pid, ids):
    return {row["id"]: row["version"] for row in members(db, pid, ids) if row["ready"]}


def still_available(db, pid, sid, ids, editions):
    current = effective_ids(db, pid, sid)
    remaining = set(ids).intersection(current)
    return (
        set(ids) <= set(current)
        and editions.items() <= pinned_members(db, pid, sorted(remaining)).items()
    )
