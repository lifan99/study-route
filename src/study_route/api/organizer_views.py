from contextlib import closing
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, UploadFile
from pydantic import BaseModel

from study_route.activities import memory, references
from study_route.activities import organizer as org
from study_route.turns import store


class PreferencesUpdate(org.Settings):
    previous: org.Settings | None = None


class State(BaseModel):
    state: Literal["todo", "active", "done", "archived"]


def organizer_routes(open_db):
    r = APIRouter(prefix="/api/projects/{project_id}/organizer")

    @r.get("")
    def read(project_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            store.get_project(db, project_id)
            return {
                k: org.records(db, project_id, k) for k in ("entries", "imports", "references")
            } | {
                "settings": org.settings(db, project_id),
                "memories": memory.records(db, project_id),
            }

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

    @r.get("/memories")
    def memories(project_id: str) -> list[memory.Record]:
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return memory.records(db, project_id)

    @r.post("/memories", status_code=201)
    def preference(project_id: str, body: org.Memory) -> memory.Record:
        return add(project_id, "memories", body)

    def update(pid, category, rid, state):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            org.record(db, pid, category, rid)
            db.execute("UPDATE organizer_records SET state=? WHERE id=?", (state, rid))
            return org.record(db, pid, category, rid)

    @r.patch("/entries/{rid}")
    def change(project_id: str, rid: str, body: State):
        return update(project_id, "entries", rid, body.state)

    @r.patch("/memories/{rid}")
    def revise(project_id: str, rid: str, body: memory.Edit) -> memory.Record:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return memory.edit(db, project_id, rid, body)

    @r.delete("/memories/{rid}", status_code=204)
    def remove(
        project_id: str,
        rid: str,
        version: int = Query(ge=1),
        effect_id: str | None = Query(None, pattern="^[0-9a-f]{32}$"),
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            memory.remove(db, project_id, rid, version, effect_id)

    @r.put("/settings")
    def save(project_id: str, body: PreferencesUpdate):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            store.get_project(db, project_id)
            values = body.model_dump(exclude={"previous"})
            if body.previous is not None:
                current = org.settings(db, project_id)
                for key, before in body.previous.model_dump().items():
                    if values[key] == before:
                        values[key] = current[key]
                    elif current[key] not in (before, values[key]):
                        raise HTTPException(409, "同一项偏好已在其他页面更改，请核对后再保存。")
            saved = org.Settings.model_validate(values)
            db.execute(
                "INSERT INTO teaching_preferences VALUES(?,?) ON CONFLICT(project_id) DO UPDATE SET spec=excluded.spec",
                (project_id, saved.model_dump_json()),
            )
            return saved

    return r
