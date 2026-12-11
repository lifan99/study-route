"""Read only the original response and feedback suitable for reopening a study session."""

import json

from pydantic import BaseModel

from . import runs


class AttemptReview(BaseModel):
    id: str
    prompt: str
    answer: str
    options: dict[str, str]
    status: str | None
    score: str | None
    feedback: str | None
    feedback_protected: bool


def review(db, row):
    result = json.loads(row["result"])
    text = result.get("text")
    safe = result.get("help_kind") == "clarification" and not result.get("citations")
    pin = db.execute("SELECT frozen FROM study_execution WHERE turn_id=?", (row["id"],)).fetchone()
    card = (json.loads(pin["frozen"]).get("card") or {}) if pin else {}
    options = json.loads(card.get("public_fields") or "{}").get("options", {})
    if card.get("question_type") == "concept":
        options = {"true": "正确", "false": "错误"}
    return AttemptReview(
        id=row["id"],
        prompt=row["prompt"],
        answer=row["answer"],
        options=options,
        status=result.get("status"),
        score=result.get("score"),
        feedback=text if safe else None,
        feedback_protected=bool(text and not safe),
    )


def saved(db, pid, tid):
    row = runs.load(db, pid, tid)
    if row["engine_version"] != 2:
        raise KeyError("找不到此教学执行回执")
    return review(db, row)
