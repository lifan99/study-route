"""Local, project-owned study records and opt-in teaching preferences."""

import json
import sqlite3
from datetime import date
from typing import Literal
from urllib.parse import urlencode
from uuid import uuid4

from pydantic import BaseModel, Field

from study_route.activities import reading
from study_route.turns import store
from study_route.turns.questions import SubmissionConflict


class Entry(BaseModel):
    kind: Literal["task", "favorite", "log"]
    title: str = Field(min_length=1, max_length=500)
    note: str | None = Field(None, max_length=2000)
    day: date | None = None
    source: reading.Pointer | None = None
    activity_id: str | None = None
    revision: int | None = Field(None, ge=1)
    request_id: str | None = Field(None, min_length=1, max_length=128)


class Origin(BaseModel):
    source: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=4000)
    request_id: str | None = Field(None, min_length=1, max_length=128)


class Memory(Origin):
    enabled: bool = False


class Settings(BaseModel):
    style: Literal["standard", "questions", "examples"] = "standard"
    week_start: Literal[1, 7] = 1


def init_db(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS organizer_records(id TEXT PRIMARY KEY,project_id TEXT REFERENCES projects(id),category TEXT NOT NULL,request_id TEXT,spec TEXT NOT NULL,state TEXT NOT NULL,UNIQUE(project_id,category,request_id))"""
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS withdrawn_memory_requests(project_id TEXT REFERENCES projects(id), request_id TEXT NOT NULL, PRIMARY KEY(project_id,request_id))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS memory_epochs(project_id TEXT PRIMARY KEY REFERENCES projects(id),epoch INTEGER NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS chat_epochs(run_id TEXT PRIMARY KEY REFERENCES activity_runs(id),epoch INTEGER NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS teaching_preferences(project_id TEXT PRIMARY KEY REFERENCES projects(id),spec TEXT NOT NULL)"
    )


def memory_epoch(db: sqlite3.Connection, pid: str) -> int:
    row = db.execute("SELECT epoch FROM memory_epochs WHERE project_id=?", (pid,)).fetchone()
    return row[0] if row else 0


def invalidate_memory_history(db: sqlite3.Connection, pid: str) -> None:
    db.execute(
        "INSERT INTO memory_epochs VALUES(?,1) ON CONFLICT(project_id) DO UPDATE SET epoch=epoch+1",
        (pid,),
    )


def view(row: sqlite3.Row) -> dict:
    data = json.loads(row["spec"])
    if row["category"] == "references":
        data["original_json"] = json.dumps(data["item"], ensure_ascii=False, indent=2)
    return (
        data
        | {"id": row["id"], "state": row["state"]}
        | ({"enabled": row["state"] == "enabled"} if row["category"] == "memories" else {})
    )


def records(db: sqlite3.Connection, pid: str, category: str) -> list[dict]:
    return [
        view(row)
        for row in db.execute(
            "SELECT * FROM organizer_records WHERE project_id=? AND category=? ORDER BY rowid DESC",
            (pid, category),
        )
    ]


def record(db: sqlite3.Connection, pid: str, category: str, rid: str) -> dict:
    row = db.execute(
        "SELECT * FROM organizer_records WHERE project_id=? AND category=? AND id=?",
        (pid, category, rid),
    ).fetchone()
    if not row:
        raise KeyError("找不到项目内记录")
    return view(row)


def insert(db: sqlite3.Connection, pid: str, category: str, body: Entry | Origin) -> dict:
    from study_route.activities import editions

    store.get_project(db, pid)
    if (
        category == "memories"
        and body.request_id
        and db.execute(
            "SELECT 1 FROM withdrawn_memory_requests WHERE project_id=? AND request_id=?",
            (pid, body.request_id),
        ).fetchone()
    ):
        raise SubmissionConflict("原记忆已删除，该请求不能重放")
    existing = db.execute(
        "SELECT * FROM organizer_records WHERE project_id=? AND category=? AND request_id=?",
        (pid, category, body.request_id),
    ).fetchone()
    data = body.model_dump(mode="json", exclude_none=True)
    state = "active"
    if category == "entries":
        if body.kind == "task":
            state = "todo"
        if body.source and body.activity_id:
            raise ValueError("请选择一个交接对象")
        if body.source:
            p = reading.check_pointer(db, pid, body.source)
            data["source"] = p
            params = {k: p[k] for k in ("parser", "passage_id") if k in p}
            data["url"] = (
                f"/api/projects/{pid}/materials/{p['material_id']}/versions/{p['version']}/units/{p['unit']}/view?"
                + urlencode(params)
            )
        elif body.activity_id:
            revision = body.revision or (
                json.loads(existing["spec"]).get("revision") if existing else None
            )
            obj = editions.read(db, pid, body.activity_id, revision)
            if obj["state"] != "completed":
                raise ValueError("请选择已完成产物")
            data["revision"] = obj["revision"]
            data["url"] = (
                f"/api/projects/{pid}/activities/{body.activity_id}?revision={obj['revision']}"
            )
        elif body.kind != "task":
            raise ValueError("收藏和交接日志需要原对象")
    elif category == "memories":
        state = "enabled" if body.enabled else "disabled"
    spec = store.encode(data)
    if existing:
        if existing["spec"] != spec:
            raise SubmissionConflict("同一编号的记录内容有变化")
        return view(existing)
    rid = uuid4().hex
    db.execute(
        "INSERT INTO organizer_records VALUES(?,?,?,?,?,?)",
        (rid, pid, category, body.request_id, spec, state),
    )
    return record(db, pid, category, rid)


def settings(db: sqlite3.Connection, pid: str) -> dict:
    row = db.execute("SELECT spec FROM teaching_preferences WHERE project_id=?", (pid,)).fetchone()
    return json.loads(row[0]) if row else Settings().model_dump()


def context(db: sqlite3.Connection, pid: str) -> dict:
    values = db.execute(
        """SELECT spec FROM organizer_records WHERE project_id=? AND category='memories' AND state='enabled' ORDER BY rowid DESC LIMIT 8""",
        (pid,),
    )
    return {
        "style": settings(db, pid)["style"],
        "memories": [
            {"source": m["source"], "text": m["text"][:320]}
            for (raw,) in values
            for m in [json.loads(raw)]
        ],
    }
