"""User management of local copies, independent of model access."""

from contextlib import closing
from dataclasses import asdict
from urllib.parse import quote

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from study_route.workspace_files import store


class AccessChoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    enabled: bool
    revision: int = Field(ge=0)


class Files(BaseModel):
    enabled: bool
    revision: int
    available: bool
    notice: str
    files: list[store.FileEntry]
    next_cursor: str | None


def file_routes(open_db):
    router = APIRouter(prefix="/api/projects/{project_id}/workspace-files")

    @router.get("")
    def listing(
        project_id: str,
        folder: str = "",
        cursor: str | None = Query(None, min_length=64, max_length=64),
    ) -> Files:
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            access = store.access(db, project_id)
            page = store.management_page(db, project_id, folder, cursor)
            return Files(**asdict(access), **asdict(page))

    @router.put("/access")
    def change_access(project_id: str, body: AccessChoice) -> store.FileAccess:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return store.set_access(db, project_id, body.enabled, body.revision)

    @router.get(
        "/{file_id}/versions/{version}",
        response_class=Response,
        responses={200: {"content": {"text/plain": {"schema": {"type": "string"}}}}},
    )
    def version_text(project_id: str, file_id: str, version: int, download: bool = False):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            path, text = store.download(db, project_id, file_id, version)
        name = quote(path.rsplit("/", 1)[-1], safe="")
        disposition = "attachment" if download else "inline"
        return Response(
            text,
            media_type="text/plain",
            headers={
                "Content-Disposition": f"{disposition}; filename*=UTF-8''{name}",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )

    return router
