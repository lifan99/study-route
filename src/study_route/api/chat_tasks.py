"""Session task controls. The runtime owns command replay and the SQLite writer."""

from collections.abc import Callable
from contextlib import closing

from fastapi import APIRouter, Response

from study_route.activities import progress
from study_route.api.schemas import ApiError
from study_route.runtime.contracts import Conflict, TaskCommand
from study_route.runtime.service import TurnService
from study_route.workflows import TaskList, TaskView


def task_routes(open_db: Callable, runtime: TurnService) -> APIRouter:
    r = APIRouter(responses={404: {"model": ApiError}})
    path = "/chats/{session_id}/tasks"

    # The query form addresses legacy IDs containing "/" without matching chat history.
    @r.get("/chat-tasks")
    @r.get(path)
    def list_tasks(project_id: str, session_id: str, response: Response) -> TaskList:
        response.headers["Cache-Control"] = "no-store"
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            if not db.execute(
                "SELECT 1 FROM session_libraries WHERE project_id=? AND session_id=?",
                (project_id, session_id),
            ).fetchone():
                raise KeyError("找不到本项目中的会话")
            rows = db.execute(
                """SELECT * FROM agent_tasks WHERE project_id=? AND session_id=?
                   ORDER BY active DESC,state IN ('completed','failed','canceled'),position""",
                (project_id, session_id),
            )
            return TaskList(tasks=[progress.task_view(db, runtime, dict(task)) for task in rows])

    @r.post("/chat-tasks/{task_id}/commands", responses={409: {"model": ApiError}})
    @r.post(path + "/{task_id}/commands", responses={409: {"model": ApiError}})
    def send_command(
        project_id: str, session_id: str, task_id: str, body: TaskCommand, response: Response
    ) -> TaskView:
        response.headers["Cache-Control"] = "no-store"
        if task_id != body.task_id:
            raise Conflict("命令与目标任务不一致")

        def project(db, task, receipt):
            # The immutable command acknowledgement contains no prompts, drafts,
            # filenames or source IDs. GET rebuilds all live details under current grants.
            if "view" not in receipt:
                view = progress.task_view(db, runtime, task, acknowledgement=True)
                view.explanation = receipt.get("explanation")
                receipt["view"] = view.model_dump(mode="json")
            return receipt["view"]

        result = runtime.task_command(project_id, body, session_id=session_id, project=project)
        return TaskView.model_validate(result)

    return r
