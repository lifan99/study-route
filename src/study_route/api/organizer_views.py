from contextlib import closing
from typing import Literal

from fastapi import APIRouter, UploadFile
from pydantic import BaseModel

from study_route.activities import organizer as org
from study_route.activities import references
from study_route.turns import store


class State(BaseModel):
    state: Literal["todo", "active", "done", "archived"]


class Enabled(BaseModel):
    enabled: bool


def organizer_routes(open_db):
    r = APIRouter(prefix="/api/projects/{project_id}/organizer")

    @r.get("")
    def read(project_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            store.get_project(db, project_id)
            return {
                k: org.records(db, project_id, k)
                for k in ("entries", "imports", "memories", "references")
            } | {"settings": org.settings(db, project_id)}

    def add(pid, category, body):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return org.insert(db, pid, category, body)

    @r.post("/references", status_code=201)
    def import_references(project_id: str, source: str, file: UploadFile):
        body = references.read_file(source, file.file.read(512 * 1024 + 1))
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return references.save(db, project_id, body)

    @r.post("/entries", status_code=201)
    def entry(project_id: str, body: org.Entry):
        return add(project_id, "entries", body)

    @r.post("/imports", status_code=201)
    def imported(project_id: str, body: org.Origin):
        return add(project_id, "imports", body)

    @r.post("/memories", status_code=201)
    def memory(project_id: str, body: org.Memory):
        return add(project_id, "memories", body)

    def update(pid, category, rid, state):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = org.record(db, pid, category, rid)
            if category == "memories" and previous["enabled"] and state == "disabled":
                org.invalidate_memory_history(db, pid)
            db.execute("UPDATE organizer_records SET state=? WHERE id=?", (state, rid))
            return org.record(db, pid, category, rid)

    @r.patch("/entries/{rid}")
    def change(project_id: str, rid: str, body: State):
        return update(project_id, "entries", rid, body.state)

    @r.patch("/memories/{rid}")
    def enable(project_id: str, rid: str, body: Enabled):
        return update(project_id, "memories", rid, "enabled" if body.enabled else "disabled")

    @r.delete("/memories/{rid}", status_code=204)
    def remove(project_id: str, rid: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            original = org.record(db, project_id, "memories", rid)
            if original.get("request_id"):
                db.execute(
                    "INSERT INTO withdrawn_memory_requests VALUES(?,?)",
                    (project_id, original["request_id"]),
                )
            if original["enabled"]:
                org.invalidate_memory_history(db, project_id)
            if not db.execute(
                "DELETE FROM organizer_records WHERE project_id=? AND id=? AND category='memories'",
                (project_id, rid),
            ).rowcount:
                raise KeyError("找不到项目内记忆")

    @r.put("/settings")
    def save(project_id: str, body: org.Settings):
        with closing(open_db()) as db, db:
            store.get_project(db, project_id)
            db.execute(
                "INSERT INTO teaching_preferences VALUES(?,?) ON CONFLICT(project_id) DO UPDATE SET spec=excluded.spec",
                (project_id, body.model_dump_json()),
            )
            return body

    return r
