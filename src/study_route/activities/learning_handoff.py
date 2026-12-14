"""Bind a chat proposal to local learning records without issuing a question."""

import json
from hashlib import sha256
from uuid import uuid4

from study_route.materials import library
from study_route.runtime import task_commands, tasks
from study_route.turns import questions, store

from . import lessons, paths, tool_scope


def _editions(db, pid, path, oid, qid):
    """Reopen the same local passage versions as the question, never model sources."""
    keys = lessons.card_sources(db, oid, qid)
    if keys is None:
        return None
    course = db.execute("SELECT refs FROM course_basis WHERE path_id=?", (path,)).fetchone()
    if course and (ref := json.loads(course[0]).get(oid)):
        keys.add((ref["material_id"], ref["version"], ref["parser"], ref["passage_id"]))
    if not keys:
        return {}
    hits = [dict(material_id=m, version=v, id=p) for m, v, _, p in keys]
    current = library.read_passages(db, pid, list({m for m, *_ in keys}), hits)
    if {(p["material_id"], p["version"], p["parser_version"], p["id"]) for p in current} != keys:
        return None
    return {m: v for m, v, _, _ in keys}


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
                qid = item["question_id"]
            paper = db.execute(
                """SELECT s.id FROM quiz_items i JOIN quiz_sets s ON i.quiz_id=s.id
                WHERE i.question_id=? AND s.project_id=? AND s.objective_id=?""",
                (qid, pid, oid),
            ).fetchone()
            if paper:
                parent = None
            issue_id = None
            editions = _editions(db, pid, path, oid, qid)
            if editions is None:
                continue
            if mode == "resume":
                if item["in_reply_to"] != parent:
                    continue
                issue_id = item["request_id"]
            yield {
                "mode": mode,
                "editions": editions,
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


def propose(db, pid, user_texts, intent, *, clarification=None):
    path = intent.get("path")
    topic = intent.get("topic")
    session = intent.get("session")
    if any(
        hint and not any(hint in text for text in user_texts) for hint in (path, topic, session)
    ):
        return None
    match = None
    for item in candidates(db, store.get_project(db, pid), intent["mode"]):
        if intent["mode"] == "resume" and not item["session_id"]:
            continue
        if clarification is not None and clarification not in (
            item["session_id"],
            item["path_id"],
            item["path_name"],
            item["goal"],
            item["objective_id"],
        ):
            continue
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


def _conflict():
    raise questions.SubmissionConflict("学习目标已变化，请重新选择。")


def pending_head(db, pid, path):
    """Skip expired issues without offering a new round for an entirely stale queue."""
    current = next(candidates(db, store.get_project(db, pid), "resume", path_id=path), None)
    if current:
        return {
            key: current[key] for key in ("issue_id", "objective_id", "session_id", "question_id")
        }
    if next(paths.pending_issues(db, pid, path), None):
        _conflict()
    return None


def issued(db, pid, path, issue_id):
    """The queue and both kinds of links are keyed by issuance, not just question."""
    for item in candidates(db, store.get_project(db, pid), "resume", path_id=path):
        if item["issue_id"] == issue_id:
            return item
    _conflict()


def _allowed(db, task):
    scope = tool_scope.stored_scope(db, tasks.authorized_start(db, task))
    return (
        scope.private
        and not scope.demo
        and task["state"] in {"running", "waiting_input", "completed"}
        and not task["pending"]
        and not task["pause_reason"]
        and not task_commands.authority_changed(db, task)
    )


def _receipt(task, item):
    # User-assigned issue IDs and local names must stay out of model packets.
    key = [task["id"], task["goal_revision"], item]
    token = sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return dict(
        state="ready", issue_id=item["issue_id"], next="answer_pending", refs=["issue:" + token]
    )


def resume(db, pid: str, task_id: str, item: dict) -> dict:
    """Recheck an exact local issuance under its owning task. Never issue or submit."""
    task = tasks.snapshot(db, pid, task_id)
    if not _allowed(db, task) or not item.get("session_id") or item.get("mode") != "resume":
        _conflict()
    current = issued(db, pid, item["path_id"], item["issue_id"])
    if current != item:
        _conflict()
    return _receipt(task, current)


def _reopen(db, task, receipt):
    pid = task["project_id"]
    row = db.execute(
        "SELECT path_id FROM issue_context WHERE project_id=? AND request_id=?",
        (pid, receipt["issue_id"]),
    ).fetchone()
    if not row:
        _conflict()
    item = issued(db, pid, row[0], receipt["issue_id"])
    if not _allowed(db, task) or receipt != _receipt(task, item):
        _conflict()
    return item


def dispatch(db, task, arguments, response):
    """A clarification only narrows the selection. It can never become an answer."""
    item = propose(
        db,
        task["project_id"],
        [task["goal"]],
        {"mode": "resume", **arguments},
        clarification=response["answers"][0]["text"] if response else None,
    )
    # A message has a single entry point. A later proposal must not silently
    # redirect an already published link, even if the path and question match.
    existing = tasks.handoffs(db, task).get("resume_learning")
    if existing and (not item or existing != _receipt(task, item)):
        return dict(state="unavailable", issue_id=None, next="select", refs=[])
    if not item:
        if response:
            return dict(state="unavailable", issue_id=None, next="select", refs=[])
        return {
            "wait": {
                "kind": "answer",
                "questions": [
                    {
                        "question_id": "learning_target",
                        "text": "请填写要继续的学习路径名、知识点或待答会话编号。这里仅选择原题，不提交答案。",
                    }
                ],
            }
        }
    return resume(db, task["project_id"], task["id"], item)


def require_live(db, tid):
    """Recheck before every subsequent send and in the publication transaction."""
    from study_route.runtime.gateway import Failure

    task = task_commands.current(db, tid)
    if task and (receipt := tasks.handoffs(db, task).get("resume_learning")):
        try:
            _reopen(db, task, receipt)
        except questions.SubmissionConflict:
            raise Failure("scope_changed") from None


def task_target(db, pid, chat, message):
    """Resolve a running or delivered task through its own verified action receipt."""
    task = task_commands.current(db, message)
    if not task or task["project_id"] != pid or task["session_id"] != chat:
        return None
    receipt = tasks.handoffs(db, task).get("resume_learning")
    if not receipt:
        return None
    try:
        item = _reopen(db, task, receipt)
        return item | {"receipt": receipt["refs"][0].removeprefix("issue:")}
    except questions.SubmissionConflict:
        return None


def resolve(db, pid, chat, message, path, *, receipt=None):
    if item := task_target(db, pid, chat, message):
        # A previous client may have bookmarked an unversioned first handoff.
        # After an amendment the message ID alone cannot identify an issuance.
        if item["path_id"] != path:
            _conflict()
        if receipt is None:
            if task_commands.current(db, message)["goal_revision"] != 1:
                _conflict()
        elif receipt != item["receipt"]:
            _conflict()
        return item
    if receipt is not None:
        _conflict()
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
            if all(saved.get(k, item[k]) == item[k] for k in ("goal", "editions")) and all(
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
    _conflict()


def home(db, item):
    return {
        "path_id": item["path_id"],
        "paths": [{"id": item["path_id"], "name": item["path_name"]}],
        "next": {
            **{
                k: item[k]
                for k in (
                    "objective_id",
                    "session_id",
                    "parent_id",
                    "paper_id",
                    "goal",
                    "issue_id",
                    "editions",
                )
            },
            "reason": "answer_pending" if item["mode"] == "resume" else "new_round",
            "card": questions.public_card(db, item["objective_id"], item["question_id"]),
        },
        "last": None,
    }
