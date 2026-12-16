"""Edition-bound structure views and explicit local image inspection."""

import json
from contextlib import closing
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, HTMLResponse

from study_route.agent import vision
from study_route.api import schemas
from study_route.api.unit_view import render_unit
from study_route.materials import formats, library, ocr, pages
from study_route.runtime import ledger
from study_route.source_library import scope

EDITION = "/api/projects/{project_id}/materials/{material_id}/versions/{version}"
Binary = {"schema": {"type": "string", "format": "binary"}}


def selection(
    left: schemas.Unit | None = None,
    top: schemas.Unit | None = None,
    right: schemas.Unit | None = None,
    bottom: schemas.Unit | None = None,
) -> schemas.Box | None:
    if left is None and top is None and right is None and bottom is None:
        return None
    if None in (left, top, right, bottom):
        raise ValueError("请指定完整的区域，或选择整页。")
    return schemas.ordered_box((left, top, right, bottom))


def link_issue(issue: dict) -> dict:
    if not issue.get("locator"):
        return issue
    data = json.dumps([issue["kind"], issue["locator"]], sort_keys=True, ensure_ascii=False)
    return issue | {"anchor": sha256(data.encode()).hexdigest()[:24]}


def source_reader(runtime):
    """The same live visibility and recorded evidence guard every turn-linked view."""

    def evidence(db, pid, tid):
        if runtime.saved_visibility(db, pid, tid, []).scope != "visible":
            return []
        return ledger.evidence(db, tid) + vision.sources(db, tid)

    return partial(scope.view_owner, evidence=evidence)


def material_routes(open_db, root: Path, view_owner) -> APIRouter:
    router = APIRouter(responses={404: {"model": schemas.ApiError}})

    @router.get(EDITION + "/provenance")
    def provenance(project_id: str, material_id: str, version: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            library.require_current(db, project_id, material_id, version)
            library.edition_info(db, project_id, material_id, version)
            source = db.execute(
                """SELECT s.kind,s.location,m.resource FROM source_members m JOIN material_sources s ON m.source_id=s.id WHERE m.material_id=? AND s.project_id=?""",
                (material_id, project_id),
            ).fetchone()
            captures = [
                r[0]
                for r in db.execute(
                    "SELECT digest FROM source_captures WHERE material_id=? AND version=? ORDER BY rowid DESC",
                    (material_id, version),
                )
            ]
            return (dict(source) if source else {"kind": "upload"}) | {"captures": captures}

    @router.get(EDITION + "/captures/{digest}")
    def capture(project_id: str, material_id: str, version: str, digest: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            library.require_current(db, project_id, material_id, version)
            row = db.execute(
                """SELECT c.content FROM source_captures c JOIN materials m ON m.id=c.material_id WHERE m.project_id=? AND m.id=? AND c.version=? AND c.digest=?""",
                (project_id, material_id, version, digest),
            ).fetchone()
            if not row:
                raise KeyError("找不到此版网页原件")
            return Response(
                bytes(row[0]),
                media_type="application/octet-stream",
                headers={
                    "Content-Disposition": 'attachment; filename="source.html"',
                    "X-Content-Type-Options": "nosniff",
                },
            )

    @router.get("/api/material-formats", response_model=schemas.MaterialFormats)
    def formats_available():
        return {
            "extensions": formats.supported_extensions(),
            "previews": {fmt: entry.preview for fmt, entry in formats.FORMATS.items()},
        }

    @router.get(
        EDITION + "/original",
        response_class=FileResponse,
        responses={200: {"content": {"application/octet-stream": Binary}}},
    )
    def original(project_id: str, material_id: str, version: str, turn_id: str | None = None):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project_id = view_owner(db, project_id, material_id, version, turn_id)
            path = library.resolve_original(db, root, project_id, material_id, version)
            info = library.edition_info(db, project_id, material_id, version)
        return FileResponse(path, media_type="application/octet-stream", filename=info["name"])

    @router.get(EDITION + "/pages/{page}/image", response_class=Response)
    def cited_image(
        project_id: str,
        material_id: str,
        version: str,
        turn_id: str,
        page: Annotated[int, PathParam(ge=1)],
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            owner = view_owner(db, project_id, material_id, version, turn_id, page=page)
            ref = {"material_id": material_id, "version": version, "page": page, "view": "image"}
            if not isinstance(owner, library.LibraryEditions) or ref not in vision.sources(
                db, turn_id
            ):
                raise FileNotFoundError
            return Response(pages.render_page(db, root, owner, ref), media_type="image/png")

    def unit_data(
        project_id: str,
        material_id: str,
        version: str,
        unit: Annotated[int, PathParam(ge=1)],
        parser: Annotated[str | None, Query(max_length=256)] = None,
        passage_id: Annotated[str | None, Query(max_length=256)] = None,
        issue: Annotated[str | None, Query(max_length=64)] = None,
        turn_id: str | None = None,
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            keys = (
                view_owner(
                    db, project_id, material_id, version, turn_id, page=unit, passage_id=passage_id
                ),
                material_id,
                version,
            )
            if passage_id and parser is None:
                parser = library.historical_parser(db, *keys, unit, passage_id)
            info = library.edition_info(db, *keys, parser=parser)
            info["turn_id"] = turn_id
            blocks = library.unit_contents(db, *keys, unit, parser=parser)
            issues = [
                link_issue(g)
                for g in library.page_issues(db, *keys, parser=parser)
                if g["page"] == unit
            ]
        if passage_id is not None and not any(b["id"] == passage_id for b in blocks):
            raise FileNotFoundError("原位置已失效。")
        if issue is not None and not any(g.get("anchor") == issue for g in issues):
            raise FileNotFoundError("待核位置已失效。")
        return info, {"unit": unit, "blocks": blocks, "issues": issues}, parser, passage_id, issue

    @router.get(EDITION + "/units/{unit}", response_model=schemas.MaterialUnit)
    def unit_json(data: Annotated[tuple, Depends(unit_data)]):
        return data[1]

    @router.get(EDITION + "/units/{unit}/view", response_class=HTMLResponse)
    def unit_html(
        data: Annotated[tuple, Depends(unit_data)], part: Annotated[int, Query(ge=1)] = 1
    ):
        return render_unit(*data, part=part)

    def image_path(
        project_id: str, material_id: str, version: str, turn_id: str | None = None
    ) -> Path:
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project_id = view_owner(db, project_id, material_id, version, turn_id)
            return library.resolve_original(
                db, root, project_id, material_id, version, preview="image"
            )

    @router.get(
        EDITION + "/image",
        response_class=Response,
        responses={200: {"content": {"image/png": Binary}}},
    )
    def image_preview(
        path: Annotated[Path, Depends(image_path)],
        box: Annotated[schemas.Box | None, Depends(selection)],
    ):
        from study_route.materials.images import preview_png

        return Response(preview_png(path, box), media_type="image/png")

    @router.post(
        EDITION + "/image/ocr",
        response_model=schemas.OcrPreview,
        responses={503: {"model": schemas.ApiError}},
    )
    def image_ocr(
        path: Annotated[Path, Depends(image_path)],
        box: Annotated[schemas.Box | None, Depends(selection)],
    ):
        from study_route.materials.images import recognize_region

        try:
            return {"text": recognize_region(path, box)}
        except ocr.OcrUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc

    return router
