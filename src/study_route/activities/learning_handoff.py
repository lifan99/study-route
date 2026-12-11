"""Bind a chat proposal to local learning records without issuing a question."""

import json
from uuid import uuid4

from study_route.turns import questions, store

from . import paths


def candidates(db, project, mode, *, path_id=None):
    pid = project["id"]
    for row in db.execute(
        "SELECT id,spec FROM learning_paths WHERE project_id=? AND (? IS NULL OR id=?)",
        (pid, path_id, path_id),
    ):
        path = row["id"]
        spec = json.loads(row["spec"])
        goals = {g["objective_id"] for g in paths.goals(spec)}
        if mode == "resume":
            pending = paths.pending_issues(db, pid, path)
        else:
            pending = ({"objective_id": oid, "session_id": None} for oid in goals)
        seen = set()
        for item in pending:
            oid = item["objective_id"]
            if oid not in goals:
                continue
            obj = questions.objective_for(db, project, oid)
            previous = questions.latest_completed(db, pid, obj)
            parent = previous["id"] if previous else None
            session = item["session_id"]
            if mode == "new":
                # Study progress is objective-wide, including issues from other paths.
                if db.execute(
                    """SELECT 1 FROM study_issue_requests WHERE project_id=? AND objective_id=?
                    UNION ALL SELECT 1 FROM study_turns WHERE project_id=? AND objective_id=?
                    UNION ALL SELECT 1 FROM objective_preferences WHERE path_id=? AND objective_id=?
                    AND state IN ('deferred','self_reported') LIMIT 1""",
                    (pid, oid, pid, oid, path, oid),
                ).fetchone():
                    continue
                card = questions.active_study_card(db, project, oid)
                if not card:
                    continue
                qid = card["question_id"]
            else:
                if not session:
                    continue
                qid = item["question_id"]
            paper = db.execute(
                """SELECT s.id FROM quiz_items i JOIN quiz_sets s ON i.quiz_id=s.id
                WHERE i.question_id=? AND s.project_id=? AND s.objective_id=?""",
                (qid, pid, oid),
            ).fetchone()
            if paper:
                parent = None
            issue_id = None
            if mode == "resume":
                if item["in_reply_to"] != parent or (session, qid, parent) in seen:
                    continue
                seen.add((session, qid, parent))
                issue_id = item["request_id"]
            yield {
                "mode": mode,
                "path_id": path,
                "path_name": spec["name"],
                "goal": obj["goal"],
                "objective_id": oid,
                "session_id": session,
                "question_id": qid,
                "parent_id": parent,
                "issue_id": issue_id,
                "paper_id": paper[0] if paper else None,
            }


def propose(db, pid, user_texts, intent):
    path = intent.get("path")
    topic = intent.get("topic")
    session = intent.get("session")
    if any(
        hint and not any(hint in text for text in user_texts) for hint in (path, topic, session)
    ):
        return None
    match = None
    for item in candidates(db, store.get_project(db, pid), intent["mode"]):
        if path and path not in (item["path_id"], item["path_name"]):
            continue
        if topic and topic not in (
            item["path_id"],
            item["path_name"],
            item["goal"],
            item["objective_id"],
        ):
            continue
        if session and item["session_id"] != session:
            continue
        if match is not None and match != item:
            return None
        match = item
    if match and match["mode"] == "new":
        match["session_id"] = uuid4().hex
    return match


def resolve(db, pid, chat, message, path):
    row = db.execute(
        """SELECT output FROM activity_runs WHERE project_id=? AND activity='chat'
        AND state='completed' AND json_extract(spec,'$.session_id')=? AND id=?""",
        (pid, chat, message),
    ).fetchone()
    saved = json.loads(row[0]).get("learning_handoff") if row else None
    if saved and saved["path_id"] == path:
        for item in candidates(db, store.get_project(db, pid), saved["mode"], path_id=path):
            if saved["mode"] == "new":
                item["session_id"] = saved["session_id"]
            if all(
                item[k] == saved[k]
                for k in (
                    "session_id",
                    "objective_id",
                    "question_id",
                    "parent_id",
                    "paper_id",
                    "issue_id",
                )
            ):
                return item
    raise questions.SubmissionConflict("学习目标已变化，请重新选择。")


def home(db, item):
    return {
        "path_id": item["path_id"],
        "paths": [{"id": item["path_id"], "name": item["path_name"]}],
        "next": {
            **{k: item[k] for k in ("objective_id", "session_id", "parent_id", "paper_id", "goal")},
            "reason": "answer_pending" if item["mode"] == "resume" else "new_round",
            "card": questions.public_card(db, item["objective_id"], item["question_id"]),
        },
        "last": None,
    }
