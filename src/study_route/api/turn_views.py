"""Project-scoped views over both legacy run namespaces."""

import sqlite3
from collections.abc import Callable
from contextlib import closing

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from study_route.activities import jobs, progress
from study_route.runtime import ledger, store
from study_route.runtime.contracts import (
    ActivitySubmission,
    EventPage,
    Snapshot,
    Submission,
    TurnCommand,
)
from study_route.runtime.service import TurnService
from study_route.turns import runs
from study_route.workflows import RunKind, RunPage


class BridgedRun(BaseModel):
    engine_version: int
    progress: RunPage


def turn_routes(open_db: Callable[[], sqlite3.Connection], service: TurnService) -> APIRouter:
    def available(project_id: str) -> None:
        # A different process may admit work after this standby has started.
        if service.accepting or service.activity_admissions:
            return
        with closing(open_db()) as db:
            if (
                db.execute(
                    "SELECT 1 FROM runtime_turns WHERE project_id=? LIMIT 1", (project_id,)
                ).fetchone()
                is None
            ):
                raise HTTPException(404)

    router = APIRouter(prefix="/api/v2/projects/{project_id}", dependencies=[Depends(available)])

    @router.post("/turns", status_code=202)
    def submit(project_id: str, body: Submission | ActivitySubmission) -> Snapshot:
        return service.admit(project_id, body)

    @router.get("/turns/{turn_id}")
    def read(project_id: str, turn_id: str) -> Snapshot:
        with closing(open_db()) as db:
            db.execute("BEGIN")
            return service.public_snapshot(db, store.load(db, project_id, turn_id))

    @router.get("/turns/{turn_id}/calls")
    def calls(project_id: str, turn_id: str) -> ledger.History:
        return service.calls(project_id, turn_id)

    @router.get("/turns/{turn_id}/events")
    def events(project_id: str, turn_id: str, after_seq: int = Query(0, ge=0)) -> EventPage:
        with closing(open_db()) as db:
            db.execute("BEGIN")
            return store.page(db, store.load(db, project_id, turn_id), after_seq)

    @router.post("/turns/{turn_id}/commands")
    def command(project_id: str, turn_id: str, body: TurnCommand) -> Snapshot:
        return service.command(project_id, turn_id, body)

    @router.get("/runs/{kind}/{turn_id}")
    def read_run(
        project_id: str, kind: RunKind, turn_id: str, after: int = Query(0, ge=0)
    ) -> BridgedRun:
        with closing(open_db()) as db:
            db.execute("BEGIN")
            alias = db.execute(
                """SELECT engine_version FROM turn_run_aliases
                WHERE project_id=? AND kind=? AND turn_id=?""",
                (project_id, kind, turn_id),
            ).fetchone()
            if alias is None:
                raise KeyError("找不到本项目的回合")
            if kind == "study":
                page = runs.page(db, project_id, turn_id, after)
            else:
                page = progress.page(db, jobs.load(db, project_id, turn_id), after, runtime=service)
            return BridgedRun(engine_version=alias[0], progress=page)

    return router
