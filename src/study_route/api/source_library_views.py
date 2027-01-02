"""Personal management operations are deliberately separate from workspace reads."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

from study_route.api.schemas import ApiError
from study_route.api.unit_view import render_unit
from study_route.materials import editions, library, pages
from study_route.runtime.contracts import Identifier
from study_route.source_library import catalog, folders, management, selection


class Name(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120)


class Ids(BaseModel):
    model_config = ConfigDict(extra="forbid")
    library_ids: list[Identifier]


class Access(Ids):
    default_library_ids: list[Identifier]


class Choice(Ids):
    mode: Literal["none", "selected", "inherit"]


class Folder(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: str


IfMatch = Annotated[str, Header(alias="If-Match")]
SELECTION_ERRORS = {412: {"model": ApiError}, 428: {"model": ApiError}}


async def require_selection_version(request: Request):
    # Check before FastAPI turns a missing required header into a generic 422
    # or picks one value from several headers with the same name.
    versions = request.headers.getlist("if-match")
    if not versions:
        raise HTTPException(428, "缺少选库版本，本次未保存。请重新读取并核对选库。")
    if len(versions) != 1:
        raise HTTPException(412, "只能提交一个选库版本，请重新读取并核对选库。")


def source_library_routes(open_db, root: Path, max_bytes: int) -> APIRouter:
    router = APIRouter(prefix="/api")
    personal = "/source-libraries"
    item = personal + "/{lid}"
    project = "/projects/{project_id}"
    # This prefix has no child routes. Old session IDs may contain slashes.
    choice = project + "/chat-library-selection/{sid:path}"

    @router.get("/workspace-default")
    def initial():
        with closing(open_db()) as db:
            return {"project_id": catalog.home(db)}

    @router.get(personal)
    def index():
        with closing(open_db()) as db:
            return [
                dict(r)
                for r in db.execute("""SELECT l.id,l.name,count(m.id) AS file_count
                FROM source_libraries l LEFT JOIN materials m ON m.library_id=l.id GROUP BY l.id ORDER BY l.name,l.id""")
            ]

    @router.post(personal, status_code=201)
    def create(body: Name):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return {"id": catalog.create(db, body.name), "name": body.name}

    @router.get(item + "/files")
    def files(lid: str):
        with closing(open_db()) as db:
            if lid not in catalog.all_ids(db):
                raise KeyError(lid)
            return editions.list_files(db, lid)

    def owned_edition(db, lid, mid, version):
        if not db.execute(
            "SELECT 1 FROM materials WHERE library_id=? AND id=?", (lid, mid)
        ).fetchone():
            raise KeyError(mid)
        return library.LibraryEditions({mid: version}), mid, version

    @router.get(item + "/files/{mid}/versions/{version}/original", response_class=FileResponse)
    def owner_original(lid: str, mid: str, version: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            keys = owned_edition(db, lid, mid, version)
            path = library.resolve_original(db, root, *keys)
            return FileResponse(
                path,
                filename=library.edition_info(db, *keys)["name"],
                media_type="application/octet-stream",
            )

    @router.get(
        item + "/files/{mid}/versions/{version}/units/{page}/view", response_class=HTMLResponse
    )
    def owner_view(
        lid: str, mid: str, version: str, page: int, part: Annotated[int, Query(ge=1)] = 1
    ):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            keys = owned_edition(db, lid, mid, version)
            info = library.edition_info(db, *keys)
            info["page_image"] = library.FORMATS[info["format"]].preview in ("image", "pdf")
            blocks = library.unit_contents(db, *keys, page)
            issues = [i for i in library.page_issues(db, *keys) if i["page"] == page]
            return render_unit(
                info,
                {"unit": page, "blocks": blocks, "issues": issues},
                None,
                None,
                None,
                part=part,
            )

    @router.get(
        item + "/files/{mid}/versions/{version}/units/{page}/image", response_class=Response
    )
    def owner_image(lid: str, mid: str, version: str, page: int):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            keys = owned_edition(db, lid, mid, version)
            if not 1 <= page <= library.edition_info(db, *keys)["pages"]:
                raise FileNotFoundError("没有对应页图")
            ref = {"material_id": mid, "version": version, "page": page}
            return Response(
                pages.render_page(db, root, keys[0], ref),
                media_type="image/png",
                headers={"Cache-Control": "no-store"},
            )

    @router.post(item + "/files")
    def upload(
        lid: str, files: Annotated[list[UploadFile], File()], paths: Annotated[list[str], Form()]
    ):
        if len(paths) != len(files):
            raise ValueError("每个文件都需要相对路径")
        results = []
        with closing(open_db()) as db:
            if lid not in catalog.all_ids(db):
                raise KeyError(lid)
            for file, path in zip(files, paths, strict=True):
                try:
                    data = file.file.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        raise ValueError("每份材料最大为 24 MiB")
                    with db:
                        written = editions.put(db, root, lid, path, data)
                    results.append(dict(path=path, **asdict(written)))
                except (ValueError, OSError, sqlite3.Error) as exc:
                    results.append(
                        dict(
                            path=path,
                            status="failed",
                            detail=str(exc)
                            if isinstance(exc, ValueError)
                            else "写入失败，请刷新后重试",
                        )
                    )
        return results

    @router.get(item + "/impact")
    def impact(lid: str, mid: str | None = None):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            return management.impact(db, lid, mid)

    def erase(lid, mid, body):
        with closing(open_db()) as db:
            try:
                return {"status": management.delete(db, root, lid, mid, body.confirmed)}
            except management.StaleImpact as exc:
                raise HTTPException(409, str(exc)) from exc

    @router.delete(item + "/files/{mid}")
    def delete_file(lid: str, mid: str, body: Confirm):
        return erase(lid, mid, body)

    @router.delete(item)
    def delete_library(lid: str, body: Confirm):
        return erase(lid, None, body)

    @router.post(item + "/rebuild")
    def rebuild(lid: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            management.rebuild_library(db, lid)
            return {"status": "rebuilt"}

    def access_snapshot(db, project_id):
        ids = catalog.allowed(db, project_id)
        result = {
            "home": project_id == catalog.home(db),
            "library_ids": sorted(ids),
            "libraries": [
                dict(r)
                for r in db.execute("SELECT id,name FROM source_libraries ORDER BY name,id")
                if r["id"] in ids
            ],
            "default_library_ids": selection.defaults(db, project_id),
        }
        # Session revisions can stay unchanged when only non-default access changes.
        digest = hashlib.sha256(json.dumps([project_id, result]).encode()).hexdigest()
        return result, f'"{digest}"'

    def access_response(db, project_id, response):
        result, tag = access_snapshot(db, project_id)
        response.headers["Cache-Control"] = "no-store"
        response.headers["ETag"] = tag
        return result

    @router.get(project + "/library-access")
    def access(project_id: str, response: Response):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return access_response(db, project_id, response)

    @router.put(
        project + "/library-access",
        dependencies=[Depends(require_selection_version)],
        responses=SELECTION_ERRORS,
    )
    def assign(project_id: str, body: Access, response: Response, if_match: IfMatch):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            _, current = access_snapshot(db, project_id)
            if if_match != current:
                raise HTTPException(412, "工作区选库已变更，本次未保存。请重新核对。")
            catalog.assign(db, project_id, body.library_ids)
            selection.set_defaults(db, project_id, body.default_library_ids)
            return access_response(db, project_id, response)

    def choice_response(db, project_id, sid, response):
        result = selection.selection(db, project_id, sid)
        response.headers["Cache-Control"] = "no-store"
        response.headers["ETag"] = selection.choice_etag(db, project_id, sid)
        return result

    @router.get(choice)
    def get_selection(project_id: str, sid: Identifier, response: Response):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return choice_response(db, project_id, sid, response)

    @router.put(
        choice, dependencies=[Depends(require_selection_version)], responses=SELECTION_ERRORS
    )
    def set_choice(
        project_id: str, sid: Identifier, body: Choice, response: Response, if_match: IfMatch
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if if_match != selection.choice_etag(db, project_id, sid):
                raise HTTPException(412, "选库已变更，请核对最新选择。")
            selection.set_selection(
                db, project_id, sid, body.mode, body.library_ids, confirm_close=True
            )
            return choice_response(db, project_id, sid, response)

    @router.get(item + "/folders")
    def bindings(lid: str):
        folders.require_local()
        with closing(open_db()) as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id,path FROM library_folders WHERE library_id=?", (lid,)
                )
            ]

    @router.post(item + "/folders")
    def bind_folder(lid: str, body: Folder):
        folders.require_local()
        with closing(open_db()) as db, db:
            if lid not in catalog.all_ids(db):
                raise KeyError(lid)
            return {"id": folders.bind(db, lid, Path(body.path))}

    @router.delete(item + "/folders/{binding_id}")
    def unbind(lid: str, binding_id: str):
        folders.require_local()
        with closing(open_db()) as db, db:
            db.execute("DELETE FROM library_folders WHERE library_id=? AND id=?", (lid, binding_id))
            return {"status": "unlinked"}

    @router.post(item + "/folders/{binding_id}/sync")
    def synchronize(lid: str, binding_id: str):
        folders.require_local()
        with closing(open_db()) as db:
            return folders.sync_folder(db, root, lid, binding_id)

    return router
