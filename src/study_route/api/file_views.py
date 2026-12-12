"""User management of local copies, independent of model access."""

from contextlib import closing
from dataclasses import asdict
from urllib.parse import quote

from fastapi import APIRouter, Form, Query, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from study_route.runtime.contracts import EffectPreview
from study_route.workspace_files import paths, store, writes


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


class FileVersion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: int = Field(ge=1, lt=2**63)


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

    @router.post("")
    def upload(
        project_id: str, file: UploadFile, path: str | None = Form(default=None)
    ) -> writes.FileReceipt:
        name = path if path is not None else file.filename or ""
        raw = file.file.read(paths.MAX_BYTES + 1)
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            intent = writes.prepare_upload(db, project_id, name, raw)
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return writes.finish_upload(db, intent)

    @router.post("/{file_id}/delete-preview")
    def deletion_preview(project_id: str, file_id: str, body: FileVersion) -> EffectPreview:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return writes.deletion_preview(db, project_id, file_id, body.version)

    @router.delete("/{file_id}")
    def delete(
        project_id: str,
        file_id: str,
        version: int = Query(ge=1, lt=2**63),
        approval: str = Query(pattern="^[0-9a-f]{32}$"),
    ) -> writes.FileReceipt:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            result = writes.delete(db, project_id, file_id, version, approval)
        writes.after_commit(open_db, approval)
        return result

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
