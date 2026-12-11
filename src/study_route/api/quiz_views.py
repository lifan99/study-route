"""Quiz creation, the saved question bank, and attempts with a settled incorrect result."""

from contextlib import closing

from fastapi import APIRouter, UploadFile

from study_route.activities import bank, quiz
from study_route.turns import store


def quiz_routes(open_db, tutor) -> APIRouter:
    routes = APIRouter(prefix="/api/projects/{project_id}")

    @routes.post("/bank/{objective_id}/preview")
    async def preview(project_id: str, objective_id: str, file: UploadFile):
        raw = await file.read(2 * 1024**2 + 1)
        with closing(open_db()) as db:
            return bank.preview(db, project_id, objective_id, file.filename or "", raw)

    @routes.post("/bank/{objective_id}/confirm")
    def confirm(project_id: str, objective_id: str, body: bank.Import):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return bank.confirm(db, project_id, objective_id, body)

    @routes.get("/bank/{objective_id}/recall")
    def recall(project_id: str, objective_id: str):
        with closing(open_db()) as db:
            return bank.recall(db, project_id, objective_id)

    @routes.post("/quizzes", status_code=201, response_model=quiz.QuizSet)
    def create(project_id: str, body: quiz.QuizRequest):
        return quiz.create_set(open_db, tutor, project_id, body)

    @routes.get("/quizzes", response_model=list[quiz.QuizSet])
    def sets(project_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            store.get_project(db, project_id)
            return [
                quiz.read_set(db, project_id, row["id"])
                for row in db.execute(
                    "SELECT id FROM quiz_sets WHERE project_id=? ORDER BY rowid DESC", (project_id,)
                )
            ]

    @routes.get("/quizzes/{quiz_id}", response_model=quiz.QuizSet)
    def get_set(project_id: str, quiz_id: str):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            return quiz.read_set(db, project_id, quiz_id)

    @routes.get("/practice/mistakes", response_model=list[dict[str, str]])
    def mistakes(project_id: str):
        with closing(open_db()) as db:
            store.get_project(db, project_id)
            return [
                dict(row)
                for row in db.execute(
                    """SELECT t.id AS attempt_id,t.question_id,
                t.objective_id,t.prompt,t.answer,i.quiz_id FROM study_turns t
                JOIN quiz_items i ON i.question_id=t.question_id
                WHERE t.project_id=? AND t.state='completed' AND json_extract(t.result,'$.score')='incorrect'
                ORDER BY t.seq DESC""",
                    (project_id,),
                )
            ]

    return routes
