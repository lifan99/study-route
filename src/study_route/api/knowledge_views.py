"""Local project administration. Only the host exposes model read operations."""

from contextlib import closing
from typing import Annotated, Literal

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from study_route.materials import knowledge
from study_route.runtime.contracts import Identifier


class Name(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)


class Libraries(BaseModel):
    model_config = ConfigDict(extra="forbid")
    library_ids: list[Identifier]


class Selection(Libraries):
    mode: Literal["inherit", "selected", "none"]


def knowledge_routes(open_db, upload_material, max_bytes):
    router = APIRouter(prefix="/api/projects/{project_id}")

    @router.get("/libraries")
    def index(project_id: str):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            return {
                "libraries": knowledge.libraries(db, project_id),
                "default_library_ids": knowledge.defaults(db, project_id),
            }

    @router.post("/libraries", status_code=201)
    def create(project_id: str, body: Name):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return knowledge.create(db, project_id, body.name)

    @router.put("/libraries/default")
    def defaults(project_id: str, body: Libraries):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            knowledge.set_defaults(db, project_id, body.library_ids)
            return body

    @router.get("/libraries/{kid}/files")
    def files(project_id: str, kid: str):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            knowledge.require_libraries(db, project_id, [kid])
            return [
                row | {"ready": bool(row["ready"])}
                for row in knowledge.members(db, project_id, [kid])
            ]

    @router.put("/libraries/{kid}/files/{mid}")
    def add(project_id: str, kid: str, mid: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            knowledge.member(db, project_id, kid, mid, add=True)
        return {"id": mid}

    @router.delete("/libraries/{kid}/files/{mid}")
    def remove(project_id: str, kid: str, mid: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            knowledge.member(db, project_id, kid, mid, add=False)
        return {"id": mid}

    @router.post("/libraries/{kid}/upload", status_code=201)
    def upload(
        project_id: str,
        kid: str,
        file: Annotated[UploadFile, File()],
        replace_version: str | None = None,
    ):
        raw = file.file.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise HTTPException(413, "每份材料最大为 24 MiB")
        with closing(open_db()) as db, db:
            knowledge.require_libraries(db, project_id, [kid])
            return upload_material(
                db, project_id, file.filename or "", raw, True, replace_version, library_id=kid
            )

    @router.get("/chat-library-selection/{sid}")
    def selection(project_id: str, sid: str):
        with closing(open_db()) as db:
            return knowledge.selection(db, project_id, sid)

    @router.put("/chat-library-selection/{sid}")
    def change(project_id: str, sid: str, body: Selection):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            knowledge.set_selection(db, project_id, sid, body.mode, body.library_ids)
        return body

    return router
