"""The two existing formal-study transports share one admission transaction."""

from contextlib import closing
from threading import Thread

from fastapi import APIRouter, Query, Response

from study_route.turns import admission, projection, runs, service, store
from study_route.turns import native as study_native
from study_route.turns import review as study_review
from study_route.turns.admission import Submission
from study_route.workflows import RunPage

from . import schemas


def public_turn(turn: dict) -> dict:
    if turn["question_id"] and turn["next_action"] == "complete_goal":
        return turn
    # A failed initial read retains its original diagnostic locators. A transfer
    # would reveal its private pinned passages through those same locators.
    if turn["stage"] == "initial" and turn["state"] == "failed":
        return turn | {"support": []}
    return turn | {"support": [], "retrieved": []}


def study_routes(open_db, tutor, runtime, study, study_v2, has_native):
    router = APIRouter()

    def dispatch_study(project_id: str, run_id: str, owner: str) -> None:
        Thread(
            target=service.execute_background,
            args=(open_db, tutor, project_id, run_id, owner),
            daemon=True,
        ).start()

    @router.post("/api/projects/{project_id}/runs/study", status_code=202, response_model=RunPage)
    def start_study(project_id: str, body: Submission):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            run_id, owner, _ = admission.admit(
                db, runtime, study, study_v2, project_id, body, replay=True
            )
            page = runs.page(db, project_id, run_id)
        if owner is not None:
            dispatch_study(project_id, run_id, owner)
        return page

    @router.get("/api/projects/{project_id}/runs/study", response_model=RunPage | None)
    def current_study(
        project_id: str,
        objective_id: str,
        question_id: str,
        session_id: str | None = None,
        path_id: str | None = None,
        in_reply_to: str | None = None,
        submission_id: str | None = None,
    ):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            service.get_project(db, project_id)
            turn_id = projection.current(
                db,
                project_id,
                objective_id,
                question_id,
                session_id,
                path_id,
                in_reply_to,
                submission_id,
            )
            return runs.page(db, project_id, turn_id) if turn_id else None

    @router.get(
        "/api/projects/{project_id}/runs/study/{run_id}/attempt",
        response_model=study_review.AttemptReview,
    )
    def study_attempt(project_id: str, run_id: str):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            return study_review.saved(db, project_id, run_id)

    @router.get("/api/projects/{project_id}/runs/study/{run_id}", response_model=RunPage)
    def study_run(project_id: str, run_id: str, after: int = Query(0, ge=0)):
        with closing(open_db()) as db:
            db.execute("BEGIN")
            return runs.page(db, project_id, run_id, after)

    @router.post("/api/projects/{project_id}/runs/study/{run_id}/cancel", response_model=RunPage)
    def cancel_study(project_id: str, run_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if runs.load(db, project_id, run_id)["engine_version"] == 1:
                return runs.cancel(db, project_id, run_id)
            study_native.cancel(db, runtime, project_id, run_id)
            return runs.page(db, project_id, run_id)

    @router.post(
        "/api/projects/{project_id}/runs/study/{run_id}/retry",
        status_code=202,
        response_model=RunPage,
    )
    def retry_study(project_id: str, run_id: str, after: int = Query(ge=0)):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if runs.load(db, project_id, run_id)["engine_version"] == 2:
                study_native.retry(db, runtime, study, project_id, run_id, after)
                return runs.page(db, project_id, run_id, after)
            owner = service.retry(db, project_id, run_id, after)
            page = runs.page(db, project_id, run_id, after)
        if owner is not None:
            dispatch_study(project_id, run_id, owner)
        return page

    @router.post(
        "/api/projects/{project_id}/turns",
        response_model=schemas.Turn,
        responses={
            **(
                {
                    202: {
                        "model": schemas.Turn,
                        "description": "已接单，查询同一教学运行",
                        "headers": {"Location": {"schema": {"type": "string"}}},
                    }
                }
                if study_v2 or has_native
                else {}
            ),
            404: {"model": schemas.ApiError},
            409: {"model": schemas.ApiError},
            503: {"model": schemas.ApiError},
        },
    )
    def submit(project_id: str, body: Submission, response: Response):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tid, owner, engine = admission.admit(
                db, runtime, study, study_v2, project_id, body, replay=False
            )
        if engine == 2:
            turn = projection.wait_for_turn(open_db, tid)
            if turn["state"] == "running":
                response.status_code = 202
                response.headers["Location"] = f"/api/projects/{project_id}/runs/study/{tid}"
        elif owner:
            turn = service.execute(open_db, tutor, project_id, tid, owner)
        else:
            with closing(open_db()) as db:
                turn = store.saved_turn(db, tid)
        return public_turn(turn)

    return router
