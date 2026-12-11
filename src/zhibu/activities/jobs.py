"""Project-bound activity runs with resumable, individually fenced steps and ordered progress."""

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from zhibu.agent.model import ModelUnavailable
from zhibu.materials import library
from zhibu.materials.ingest import prepare_material
from zhibu.runtime.contracts import ReasoningEffort
from zhibu.turns import questions, store

from . import book, media, progress, reading, research, solve
from .quiz import Identifier, Text

TOOLS = {
    "diagram": {"materials"},
    "audio": {"materials"},
    "chat": {"materials", "web"},
    "book": {"materials"},
    "solve": {"materials"},
    "research": {"materials", "web", "papers"},
}
MAX_STEP_CLAIMS = 64
LEASE_SECONDS = 180


class Denied(ValueError):
    """The workspace has not enabled this activity or its requested resource."""


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    activity: str = Field(min_length=1, max_length=32)
    request_id: Identifier
    prompt: Text
    material_ids: list[Identifier] = Field(default_factory=list, max_length=32)
    session_id: Identifier | None = None
    editions: dict[Identifier, Identifier] | None = Field(default=None, max_length=32)
    source: reading.Pointer | None = None
    web_requested: bool | None = Field(default=None, strict=True)
    import_id: Identifier | None = None
    parent_run_id: Identifier | None = None
    attachment_ids: list[Identifier] = Field(default_factory=list, max_length=5)
    tools: list[str] = Field(default_factory=lambda: ["materials"], max_length=6)
    objective_id: Identifier | None = None
    question_id: Identifier | None = None
    reasoning_effort: ReasoningEffort | None = None


class ClarificationAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    answer: Text
    after: int = Field(ge=0, strict=True)


def init_db(db: sqlite3.Connection) -> None:
    statements = [
        """CREATE TABLE IF NOT EXISTS artifact_editions(run_id TEXT REFERENCES activity_runs(id),revision INTEGER,output TEXT NOT NULL,content BLOB,PRIMARY KEY(run_id,revision))""",
        """CREATE TABLE IF NOT EXISTS activity_files(run_id TEXT PRIMARY KEY REFERENCES activity_runs(id),mime TEXT NOT NULL,content BLOB NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS activity_runs(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),request_id TEXT NOT NULL,
        activity TEXT NOT NULL,spec TEXT NOT NULL,editions TEXT NOT NULL,state TEXT NOT NULL,output TEXT NOT NULL DEFAULT '{}',
        owner TEXT,lease_until REAL,error TEXT,UNIQUE(project_id,request_id))""",
        """CREATE INDEX IF NOT EXISTS activity_chat_session
        ON activity_runs(project_id,json_extract(spec,'$.session_id')) WHERE activity='chat'""",
        """CREATE TABLE IF NOT EXISTS activity_events(run_id TEXT NOT NULL REFERENCES activity_runs(id),seq INTEGER NOT NULL,state TEXT NOT NULL,
        occurred_at REAL NOT NULL,PRIMARY KEY(run_id,seq))""",
        """CREATE TABLE IF NOT EXISTS chat_clarifications(
        run_id TEXT NOT NULL REFERENCES activity_runs(id), wait_seq INTEGER NOT NULL,
        question TEXT NOT NULL, answer TEXT NOT NULL, PRIMARY KEY(run_id,wait_seq))""",
        """CREATE TABLE IF NOT EXISTS activity_attachments(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),session_id TEXT NOT NULL,
        name TEXT NOT NULL,content TEXT NOT NULL,expires_at REAL NOT NULL)""",
    ]
    for s in statements:
        db.execute(s)
    db.execute("""CREATE TABLE IF NOT EXISTS activity_operation_views(
        run_id TEXT NOT NULL REFERENCES activity_runs(id), seq INTEGER NOT NULL,
        progress TEXT NOT NULL, activity TEXT NOT NULL, PRIMARY KEY(run_id,seq))""")
    db.execute("""CREATE TABLE IF NOT EXISTS activity_input_pins(
        run_id TEXT PRIMARY KEY REFERENCES activity_runs(id), question TEXT,
        attachment_digest TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS activity_continuations(
        run_id TEXT PRIMARY KEY REFERENCES activity_runs(id), pending TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS research_provider_pins(
        run_id TEXT PRIMARY KEY REFERENCES activity_runs(id), routes TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS activity_edition_states(
        run_id TEXT NOT NULL REFERENCES activity_runs(id), revision INTEGER NOT NULL,
        state TEXT NOT NULL, public_state TEXT NOT NULL, PRIMARY KEY(run_id,revision))""")
    if "user_edit" not in {r[1] for r in db.execute("PRAGMA table_info(activity_edition_states)")}:
        db.execute(
            "ALTER TABLE activity_edition_states ADD COLUMN user_edit INTEGER NOT NULL DEFAULT 0"
        )
    progress.init_db(db)


def attach(
    db: sqlite3.Connection, project_id: str, session_id: str | None, name: str, raw: bytes
) -> dict:
    store.get_project(db, project_id)
    _, passages, _ = prepare_material(raw, name)
    text = "\n".join(p.text for p in passages if p.evidence_use == "eligible")[:16000]
    if not text:
        raise ValueError("临时附件没有可读取的正文")
    sid = session_id or uuid4().hex
    aid = uuid4().hex
    expires = time.time() + 86400
    db.execute("DELETE FROM activity_attachments WHERE expires_at<=?", (time.time(),))
    db.execute(
        "INSERT INTO activity_attachments VALUES(?,?,?,?,?,?)",
        (aid, project_id, sid, name, text, expires),
    )
    return {"id": aid, "session_id": sid, "name": name, "expires_at": expires}


def attachment_text(db, project_id, req):
    result = []
    for aid in req.attachment_ids:
        row = db.execute(
            """SELECT name,content FROM activity_attachments WHERE id=? AND project_id=? AND session_id=? AND expires_at>?""",
            (aid, project_id, req.session_id, time.time()),
        ).fetchone()
        if row is None:
            raise KeyError("临时附件不可用")
        result.append(dict(row))
    return result


def event(db, run_id, state, public_state=None):
    db.execute(
        """INSERT INTO activity_events(run_id,seq,state,occurred_at,public_state)
           SELECT ?,coalesce(max(seq),0)+1,?,?,? FROM activity_events WHERE run_id=?""",
        (run_id, state, time.time(), public_state, run_id),
    )


def load(db, project_id, run_id):
    row = db.execute(
        "SELECT * FROM activity_runs WHERE id=? AND project_id=?", (run_id, project_id)
    ).fetchone()
    if row is None:
        raise KeyError("找不到此活动")
    return row


def view(row) -> dict:
    state = row["state"]
    spec = json.loads(row["spec"])
    output = json.loads(row["output"])
    # Waiting chats retain their search snapshot for resumption. Only verified quotes are public.
    output.pop("_chat_web_lookup", None)
    workflow_state, _ = progress.state(row, output)
    if workflow_state == "interrupted":
        state = workflow_state
    if row["activity"] == "chat" and state == "completed" and output.get("text"):
        output.setdefault("kind", "answer")
    return {
        **{
            key: spec.get(key)
            for key in (
                "prompt",
                "material_ids",
                "session_id",
                "import_id",
                "source",
                "parent_run_id",
                "objective_id",
                "question_id",
                "tools",
                "attachment_ids",
                "reasoning_effort",
            )
        },
        "id": row["id"],
        "activity": row["activity"],
        "editions": json.loads(row["editions"]),
        "state": state,
        "workflow_state": workflow_state,
        "output": output,
        "error": row["error"],
    }


def authorize(req, enabled, providers):
    if req.source and "web" in req.tools:
        raise Denied("阅读选段问答只使用绑定的原文，请新建普通问答以检索网页")
    if set(req.tools) & {"web", "papers"} - set(providers):
        raise Denied("请求的检索服务未在本工作区启用")
    if (
        req.activity not in enabled
        or req.activity not in TOOLS
        or set(req.tools) - TOOLS[req.activity]
    ):
        raise Denied("当前工作区未授权此活动或所选工具")
    if req.material_ids and "materials" not in req.tools:
        raise Denied("当前活动未获准读取材料")


def start(
    db,
    project_id: str,
    req: Request,
    enabled: set[str],
    providers,
    *,
    runtime_id=None,
) -> dict:
    if req.activity == "chat":
        raise Denied("请使用统一聊天入口")
    if req.reasoning_effort is not None:
        raise Denied("此问答入口不支持所选思考档位")
    project = store.get_project(db, project_id)
    row = db.execute(
        "SELECT * FROM activity_runs WHERE project_id=? AND request_id=?",
        (project_id, req.request_id),
    ).fetchone()
    saved = Request.model_validate_json(row["spec"]) if row else None
    authorize(req, enabled, providers)
    spec = req.model_dump_json(exclude_none=True)
    if row and saved != req:
        raise questions.SubmissionConflict("同一活动编号的内容或资料已改变")
    if req.import_id or req.parent_run_id or req.source:
        raise ValueError("此活动不接受聊天来源或追问")
    if row:
        return view(row)
    if req.objective_id:
        questions.objective_for(db, project, req.objective_id)
    if req.question_id and (
        not req.objective_id or not questions.public_card(db, req.objective_id, req.question_id)
    ):
        raise KeyError("活动所关联的题目不在当前目标中")
    selected = {m["id"]: m["version"] for m in library.list_materials(db, project_id)}
    if set(req.material_ids) - selected.keys():
        raise KeyError("所选资料不在当前项目中")
    attachment_text(db, project_id, req)
    editions = {mid: selected[mid] for mid in req.material_ids}
    if req.editions is not None and req.editions != editions:
        raise questions.SubmissionConflict("材料版本已改变，请重新选择材料")
    run_id = runtime_id or uuid4().hex
    db.execute(
        """INSERT INTO activity_runs(id,project_id,request_id,activity,spec,editions,state)
        VALUES(?,?,?,?,?,?,'queued')""",
        (run_id, project_id, req.request_id, req.activity, spec, store.encode(editions)),
    )
    if req.activity == "book":
        db.execute(
            "UPDATE activity_runs SET output=? WHERE id=?",
            (store.encode({"confirm_proposal": True}), run_id),
        )
    if runtime_id:
        db.execute("UPDATE activity_runs SET engine_version=2 WHERE id=?", (run_id,))
    else:
        event(db, run_id, "queued")
    return view(load(db, project_id, run_id))


def _selected_passage(db, project_id, source):
    if not source.passage_id:
        raise ValueError("需要明确的阅读选段")
    parser = source.parser or library.historical_parser(
        db, project_id, source.material_id, source.version, source.unit, source.passage_id
    )
    hits = library.read_passages(
        db,
        project_id,
        [source.material_id],
        [{"material_id": source.material_id, "version": source.version, "id": source.passage_id}],
        parser=parser,
    )
    if not hits or hits[0]["page"] != source.unit:
        raise ValueError("选段缺少可核对的版本、位置或正文")
    return hits


def _clarifications(db: sqlite3.Connection, run_id: str) -> list[dict]:
    return [
        dict(row)
        for row in db.execute(
            "SELECT question,answer FROM chat_clarifications WHERE run_id=? ORDER BY wait_seq",
            (run_id,),
        )
    ]


def check_scope(db, project_id, req, editions):
    current = {m["id"]: m["version"] for m in library.list_materials(db, project_id)}
    if any(mid not in current for mid in editions):
        raise Denied("所选资料已不可用")
    if any(current[mid] != version for mid, version in editions.items()):
        raise Denied("活动使用的来源已更新，请用当前资料重新发起")


def read_scope(db, project_id, req, editions, query):
    check_scope(db, project_id, req, editions)
    sources = []
    for mid in editions:
        hits = library.search(
            db, project_id, [mid], req.prompt, limit=3
        ) or library.eligible_excerpt(db, project_id, mid, limit=3)
        sources.extend(hits)
    return sources, attachment_text(db, project_id, req)


def request_clarification() -> tuple[str, dict]:
    # This question is displayed without a help receipt, so it contains no model-authored teaching.
    return "awaiting_answer", {
        "kind": "clarification",
        "text": "你希望核对哪一个概念或哪一句原文？",
        "sources": [],
    }


def step(model, req, output, sources, attachments, providers, renderer):
    context = {
        "prompt": req.prompt,
        "passages": [{"id": p["id"], "text": p["text"][:1600]} for p in sources],
        "attachments": attachments,
    }
    if req.activity in {"diagram", "audio"}:
        return media.advance(model, req.activity, context, output, sources, renderer)
    if req.activity == "solve":
        return solve.advance(model, context, output, sources)
    if req.activity == "research":
        return research.advance(model, context, output, sources, req.tools, providers)
    return book.step(model, context, output, sources)


def advance(
    connect: Callable[[], sqlite3.Connection],
    model,
    enabled,
    project_id,
    run_id,
    after: int | None,
    providers,
    renderer,
    *,
    automatic: bool = False,
) -> dict:
    owner = uuid4().hex
    with closing(connect()) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = load(db, project_id, run_id)
            if "engine_version" in row.keys() and row["engine_version"] == 2:
                raise questions.SubmissionConflict("此回合由统一运行入口推进")
            req = Request.model_validate_json(row["spec"])
            if req.activity == "chat":
                raise Denied("请使用统一聊天入口")
            cursor = progress.last_seq(db, run_id)
            if after is not None and after != cursor:
                if automatic:
                    raise questions.SubmissionConflict("活动已由其他操作推进")
                return view(row)
            if automatic and (row["state"] != "queued" or view(row)["state"] == "interrupted"):
                raise questions.SubmissionConflict("活动已停止排队")
            try:
                authorize(req, enabled, providers)
            except Denied:
                if not automatic:
                    raise
                db.execute(
                    """UPDATE activity_runs SET state='failed',reason='scope_changed',
                    error='活动所需权限已改变。' WHERE id=? AND state='queued'""",
                    (run_id,),
                )
                event(db, run_id, "failed")
                return view(load(db, project_id, run_id))
            if row["state"] == "completed" or (row["automatic"] and not automatic):
                return view(row)
            if view(row)["state"] in {
                "running",
                "canceled",
                "awaiting_confirmation",
                "awaiting_answer",
            }:
                raise questions.SubmissionConflict("活动正在执行、已取消或正在等待确认")
            claims = db.execute(
                "SELECT count(*) FROM activity_events WHERE run_id=? AND state='running'", (run_id,)
            ).fetchone()[0]
            if claims >= MAX_STEP_CLAIMS:
                if row["reason"] == "budget_exhausted":
                    raise questions.SubmissionConflict("活动已用完执行次数")
                db.execute(
                    """UPDATE activity_runs SET state='failed',reason='budget_exhausted',
                    error='活动已用完执行次数。',owner=NULL,lease_until=NULL WHERE id=?""",
                    (run_id,),
                )
                row = load(db, project_id, run_id)
                event(db, run_id, "failed", progress.state(row, json.loads(row["output"]))[0])
                return view(row)
            editions = json.loads(row["editions"])
            db.execute(
                "UPDATE activity_runs SET state='running',owner=?,lease_until=?,error=NULL,reason=NULL WHERE id=?",
                (owner, time.time() + LEASE_SECONDS, run_id),
            )
            event(db, run_id, "running")
        reason = error = None
        output = json.loads(row["output"])
        try:
            with db:
                db.execute("BEGIN")
                query = req.prompt
                if req.activity == "book" and "outline" in output:
                    title = output["outline"]["chapters"][book.next_index(output)]
                    check_scope(db, project_id, req, editions)
                    sources = library.search(
                        db, project_id, req.material_ids, title, limit=8, editions=editions
                    )
                    attachments = attachment_text(db, project_id, req)
                    if not sources:
                        sources, _ = read_scope(db, project_id, req, editions, query)
                        sources = sources[:8]
                else:
                    sources, attachments = read_scope(db, project_id, req, editions, query)

            def guard() -> None:
                current = load(db, project_id, run_id)
                if current["owner"] != owner or (current["lease_until"] or 0) <= time.time():
                    raise questions.SubmissionConflict("本次活动执行已停止")
                authorize(req, enabled, providers)
                if req.activity == "book":
                    check_scope(db, project_id, req, editions)

            with progress.claim_calls(db, run_id, owner, guard):
                guard()
                state, output = step(
                    model,
                    req,
                    output,
                    sources,
                    attachments,
                    providers,
                    renderer,
                )
        except questions.SubmissionConflict:
            raise
        except Denied:
            state, reason, error = "failed", "scope_changed", "活动所需权限已改变。"
        except media.VoiceUnavailable:
            state, reason, error = (
                "failed",
                "model_unavailable",
                "本机语音合成失败，请检查语音引擎后重试。",
            )
        except ModelUnavailable:
            state, reason, error = (
                "failed",
                "model_unavailable",
                "本轮所需的模型或服务暂不可用，请核对配置后重试。",
            )
        except (ValueError, KeyError, TypeError, IndexError):
            state, reason, error = (
                "failed",
                "invalid_output",
                "资料、模板或生成内容未通过核对，请检查选材后重试。",
            )
        except Exception:
            state, reason, error = "failed", "execution_failed", "活动执行失败，请检查配置后重试。"
        if req.activity == "solve" and state == "failed" and output.get("unresolved"):
            reason = output["stop_reason"]
            error = "解题未完成，已保留可用的步骤与未解决的条件。"
        with db:
            db.execute("BEGIN IMMEDIATE")
            claim = load(db, project_id, run_id)
            if claim["owner"] != owner or (claim["lease_until"] or 0) <= time.time():
                raise questions.SubmissionConflict("本次活动执行已被取消或接手")
            if state != "failed":
                try:
                    authorize(req, enabled, providers)
                    check_scope(db, project_id, req, editions)
                    attachment_text(db, project_id, req)
                    if req.source:
                        _selected_passage(db, project_id, req.source)
                except (ValueError, KeyError):
                    reason = "scope_changed"
                    state, error, output = (
                        "failed",
                        "生成期间资料范围已改变。",
                        json.loads(row["output"]),
                    )
            if (
                claims + 1 == MAX_STEP_CLAIMS
                and state not in {"completed", "canceled"}
                and not (req.activity == "solve" and output.get("unresolved"))
            ):
                state, reason, error = "failed", "budget_exhausted", "活动已用完执行次数。"
            artifact = output.pop("_file", None)
            lease = time.time() + LEASE_SECONDS if row["automatic"] and state == "queued" else None
            db.execute(
                """UPDATE activity_runs SET state=?,error=?,reason=?,output=?,owner=NULL,lease_until=? WHERE id=?""",
                (state, error, reason, store.encode(output), lease, run_id),
            )
            if artifact is not None:
                db.execute(
                    "INSERT INTO activity_files VALUES(?,?,?)",
                    (run_id, output["file_type"], artifact),
                )
            row = load(db, project_id, run_id)
            event(db, run_id, state, progress.state(row, output)[0])
            return view(row)


def transition(db, project_id, run_id, action, *, expected: int | None = None):
    row = load(db, project_id, run_id)
    if "engine_version" in row.keys() and row["engine_version"] == 2:
        raise questions.SubmissionConflict("此回合由统一运行入口推进")
    if row["automatic"] and action != "cancel" and expected is None:
        raise questions.SubmissionConflict("请先核对当前活动的阶段和事件序号")
    if expected is not None and expected != progress.last_seq(db, run_id):
        raise questions.SubmissionConflict("活动阶段已改变，请读取最新进度")
    if action == "cancel":
        if row["state"] == "canceled" or (row["automatic"] and row["state"] == "failed"):
            return view(row)
        if row["state"] == "completed" or row["reason"] == "budget_exhausted":
            raise questions.SubmissionConflict("活动已经结束")
        state = "canceled"
    elif action == "answer":
        if row["activity"] != "chat" or row["state"] != "awaiting_answer":
            raise questions.SubmissionConflict("没有待回答的澄清问题")
        state = "queued"
    elif action == "retry":
        previous = view(row)["state"]
        indices = []
        if previous == "completed" and row["activity"] in {"research", "book"}:
            output = json.loads(row["output"])
            if row["activity"] == "research":
                key, indices = "retry_indices", research.retry_indices(output)
            else:
                key, indices = "chapter_retries", book.retry_indices(output)
            if indices:
                db.execute(
                    "UPDATE activity_runs SET output=? WHERE id=?",
                    (store.encode(output | {key: indices}), run_id),
                )
        if not indices and (
            previous not in {"queued", "failed", "interrupted"}
            or (previous == "queued" and row["automatic"])
            or row["reason"] in {"budget_exhausted", "conditions_unresolved"}
        ):
            raise questions.SubmissionConflict("此活动当前无法重试")
        if previous == "interrupted":
            event(db, run_id, "interrupted")
        state = "queued"
    else:
        if row["state"] != "awaiting_confirmation":
            raise questions.SubmissionConflict("没有待确认的大纲")
        output = json.loads(row["output"])
        proposal = "proposal" in output and "outline" not in output
        if proposal != (action == "confirm-proposal"):
            raise questions.SubmissionConflict("确认阶段与当前教材不符")
        state = "queued"
    lease = time.time() + LEASE_SECONDS if row["automatic"] and state == "queued" else None
    db.execute(
        "UPDATE activity_runs SET state=?,owner=NULL,lease_until=?,reason=NULL,error=NULL WHERE id=?",
        (state, lease, run_id),
    )
    event(db, run_id, state)
    return view(load(db, project_id, run_id))


def accept_answer(
    db: sqlite3.Connection, project_id: str, run_id: str, body: ClarificationAnswer
) -> bool:
    """Accept one answer per waiting event. Caller owns the write transaction and dispatch."""
    row = load(db, project_id, run_id)
    if body.after > progress.last_seq(db, run_id):
        raise questions.SubmissionConflict("事件位置超出本次运行，请重新载入")
    answered = db.execute(
        "SELECT answer FROM chat_clarifications WHERE run_id=? AND wait_seq=?",
        (run_id, body.after),
    ).fetchone()
    if answered:
        if answered["answer"] != body.answer:
            raise questions.SubmissionConflict("这次澄清已经收到不同的回答")
        return False
    transition(db, project_id, run_id, "answer", expected=body.after)
    db.execute(
        "INSERT INTO chat_clarifications(run_id,wait_seq,question,answer) VALUES(?,?,?,?)",
        (run_id, body.after, json.loads(row["output"])["text"], body.answer),
    )
    enroll(db, run_id)
    return True


def drive(
    connect: Callable[[], sqlite3.Connection],
    model,
    enabled: set[str],
    project_id: str,
    run_id: str,
    after: int,
    providers: dict,
    renderer: Callable,
) -> None:
    """Continue only the sequence this worker was admitted to execute."""
    while True:
        try:
            job = advance(
                connect,
                model,
                enabled,
                project_id,
                run_id,
                after,
                providers,
                renderer,
                automatic=True,
            )
        except questions.SubmissionConflict:
            return
        if job["state"] != "queued":
            return
        # Each successfully owned step commits a claim event and a result event.
        after += 2


def enroll(db: sqlite3.Connection, run_id: str) -> None:
    """Lease an accepted queue item before dispatch so a crash can be observed."""
    db.execute(
        "UPDATE activity_runs SET automatic=1,lease_until=? WHERE id=? AND state='queued'",
        (time.time() + LEASE_SECONDS, run_id),
    )
