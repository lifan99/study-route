"""Turn-local progress and typed waits. Mutations share the caller's transaction."""

import hashlib
import json

from . import ledger
from .contracts import Conflict, PlanProgress, Snapshot, ToolResponse, WaitCard


def binding(plan, declaration):
    raw = json.dumps([plan, declaration], sort_keys=True, allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_plans(
      turn_id TEXT NOT NULL REFERENCES runtime_turns(id), revision INTEGER NOT NULL,
      step TEXT NOT NULL, steps TEXT NOT NULL, reason TEXT,
      PRIMARY KEY(turn_id,revision), UNIQUE(turn_id,step))""")
    if "details" not in {row[1] for row in db.execute("PRAGMA table_info(runtime_plans)")}:
        db.execute("ALTER TABLE runtime_plans ADD COLUMN details TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_waits(
      turn_id TEXT NOT NULL REFERENCES runtime_turns(id), step TEXT NOT NULL,
      wait_id TEXT NOT NULL UNIQUE, card TEXT NOT NULL, plan_revision INTEGER,
      PRIMARY KEY(turn_id,step))""")


def present(db, tid: str) -> bool:
    return bool(
        db.execute(
            """SELECT EXISTS(SELECT 1 FROM runtime_plans WHERE turn_id=?)
        OR EXISTS(SELECT 1 FROM runtime_waits WHERE turn_id=?)
        OR EXISTS(SELECT 1 FROM runtime_effects WHERE turn_id IN
          (SELECT ? UNION SELECT b.turn_id FROM agent_task_turns a
          JOIN agent_task_turns b USING(task_id) WHERE a.turn_id=?))""",
            (tid, tid, tid, tid),
        ).fetchone()[0]
    )


def _revision(db, tid):
    return db.execute("SELECT max(revision) FROM runtime_plans WHERE turn_id=?", (tid,)).fetchone()[
        0
    ]


def plan_details(db, tid, revision):
    row = db.execute(
        "SELECT details FROM runtime_plans WHERE turn_id=? AND revision=?", (tid, revision)
    ).fetchone()
    return json.loads(row[0]) if row and row[0] else []


def plan_revision(db, tid, slot):
    # Interaction slots count actions. The decision that created the plan can
    # be much later, after other tools and rejected proposals.
    decision = db.execute(
        """SELECT step FROM runtime_calls WHERE turn_id=? AND step GLOB 'plan.*'
        AND state='completed' AND json_extract(checkpoint,'$.slot')=? ORDER BY rowid DESC LIMIT 1""",
        (tid, slot),
    ).fetchone()
    if not decision:
        return int(slot.split(".")[1])
    return int(decision[0].split(".")[1]) + 1


def set_plan(db, tid: str, steps: list[str], revision: int, *, reason=None, details=None) -> int:
    """A decision may be replayed many times but can publish at most one plan."""
    step = f"plan.{revision - 1}"
    if details is None:
        details = [{"id": f"{revision}-{i}", "expected": text} for i, text in enumerate(steps)]
    saved = db.execute(
        "SELECT revision,steps,reason,details FROM runtime_plans WHERE turn_id=? AND step=?",
        (tid, step),
    ).fetchone()
    if saved:
        if (
            json.loads(saved["steps"]) != steps
            or saved["reason"] != reason
            or saved["details"]
            and json.loads(saved["details"]) != details
        ):
            raise Conflict("原计划已改变")
        return saved["revision"]
    version = (_revision(db, tid) or 0) + 1
    db.execute(
        "INSERT INTO runtime_plans(turn_id,revision,step,steps,reason,details) VALUES(?,?,?,?,?,?)",
        (
            tid,
            version,
            step,
            json.dumps(steps, ensure_ascii=False),
            reason,
            json.dumps(details, ensure_ascii=False),
        ),
    )
    return version


def park(db, tid: str, step: str, card: WaitCard) -> str:
    db.execute(
        "INSERT INTO runtime_waits VALUES(?,?,?,?,?)",
        (tid, step, card.wait_id, card.model_dump_json(), _revision(db, tid)),
    )
    return card.wait_id


def responses(db, tid: str) -> dict[str, dict]:
    return {
        step: json.loads(answer)
        for step, answer in db.execute(
            """SELECT w.step,a.answer FROM runtime_waits w JOIN runtime_answers a
           USING(turn_id,wait_id) WHERE w.turn_id=? ORDER BY w.rowid""",
            (tid,),
        )
    }


def pending(db, snapshot: Snapshot) -> WaitCard | None:
    if not snapshot.wait_id or snapshot.phase != "waiting_input":
        return None
    row = db.execute(
        "SELECT card FROM runtime_waits WHERE turn_id=? AND wait_id=?",
        (snapshot.turn_id, snapshot.wait_id),
    ).fetchone()
    if not row:
        return None
    payload = json.loads(row[0])
    if payload.get("kind") == "decision" and "preview" not in payload:
        return None
    card = WaitCard.model_validate(payload)
    if card.expected_revision != snapshot.revision or card.wait_id != snapshot.wait_id:
        raise Conflict("待答内容已改变")
    return card


def accept(db, snapshot: Snapshot, cmd: ToolResponse, *, ports=None) -> str:
    from . import task_commands

    task_commands.require_input(db, snapshot.turn_id)
    card = pending(db, snapshot)
    if not card or (card.wait_id, card.kind, card.expected_revision) != (
        cmd.wait_id,
        cmd.kind,
        cmd.expected_revision,
    ):
        raise Conflict("等待位置、类型或版本已改变")
    if cmd.kind == "decision":
        from . import effects

        decision = effects.decide(db, snapshot.turn_id, card.wait_id, cmd, ports=ports)
        return json.dumps(
            {
                "kind": cmd.kind,
                "choice": cmd.choice,
                "approval_digest": decision.change.approval_digest(),
            }
        )
    questions = {q.question_id: q for q in card.questions}
    if len(questions) != len(cmd.answers) or questions.keys() != {
        a.question_id for a in cmd.answers
    }:
        raise Conflict("请回答本组问题")
    for answer in cmd.answers:
        q = questions[answer.question_id]
        ids = set(answer.option_ids)
        if (
            len(ids) != len(answer.option_ids)
            or (len(ids) > 1 and not q.multiple)
            or not ids.issubset(o.option_id for o in q.options)
            or (answer.text and not q.allow_text)
            or (not ids and not answer.text)
        ):
            raise Conflict("回答与问题不匹配")
    payload = cmd.model_dump_json(include={"kind", "answers"})
    changed = db.execute(
        """UPDATE runtime_calls SET state='completed',checkpoint=coalesce(checkpoint,'{}')
        WHERE turn_id=? AND state='prepared' AND step=(
          SELECT step FROM runtime_waits WHERE turn_id=? AND wait_id=?)""",
        (snapshot.turn_id, snapshot.turn_id, cmd.wait_id),
    )
    if changed.rowcount != 1:
        raise Conflict("原问题已关闭")
    return payload


def clarification(db, tid, wait_seq):
    """Use option labels only in the human-readable legacy question/answer pair."""
    row = db.execute(
        """SELECT w.card,a.answer FROM runtime_waits w
       JOIN runtime_events e USING(turn_id,wait_id)
       JOIN runtime_answers a USING(turn_id,wait_id)
       WHERE w.turn_id=? AND e.legacy_seq=? AND json_extract(w.card,'$.kind')='answer'""",
        (tid, wait_seq),
    ).fetchone()
    if not row:
        return None
    card = WaitCard.model_validate_json(row[0])
    answers = {a["question_id"]: a for a in json.loads(row[1])["answers"]}
    lines = []
    for q in card.questions:
        answer = answers[q.question_id]
        labels = {o.option_id: o.label for o in q.options}
        selected = "、".join(labels[oid] for oid in answer["option_ids"])
        lines.append("；".join(filter(None, [selected, answer["text"]])))
    return "\n".join(q.text for q in card.questions), "\n".join(lines)


def _status(row, snapshot, data):
    state = row["state"] if row else None
    if state == "unknown":
        return "unknown"
    if state == "failed":
        return "failed"
    if state == "completed" and row["step"] != "answer":
        if isinstance(data, dict):
            if "handoff" in data:
                return "completed" if data["handoff"].get("state") == "ready" else "failed"
            status = data.get("status") or data.get("information", {}).get("status")
            if status == "unknown":
                return "unknown"
            if status in {
                "failed",
                "revoked",
                "unavailable",
                "denied",
                "rejected",
                "no_text",
                "vision_unavailable",
                "empty",
                "blocked",
            }:
                return "failed"
            if row["step"].startswith("write.") and (
                status != "applied" or not data.get("receipt", {}).get("effect_id")
            ):
                return "failed"
        return "completed"
    if state == "completed" and snapshot.phase == "completed":
        return "completed" if snapshot.reason is None else "failed"
    # An answer checkpoint alone cannot prove that verification or publication succeeded.
    return {
        "failed": "failed",
        "reconciliation_required": "unknown",
        "waiting_input": "running",
        "running": "running",
    }.get(snapshot.phase, "pending")


def _labels(db, tid, action, data):
    """Only exact, observable action labels can inherit a receipt. No substring guesses."""
    channel = action.get("channel")
    if action["action"] == "answer":
        return {"回答", "拟答", "组织答复", "回答问题", "整理回答", "生成回答"}
    if action.get("tool") == "resume_learning":
        return {"继续待答题", "继续原题", "继续练习", "继续待答会话"}
    if action["action"] == "recommend_learning":
        return {"推荐待答练习", "推荐学习"}
    if action["action"] == "clarify" or channel == "interaction":
        return {"选择教材", "询问教材", "选择章节", "询问章节", "询问用户", "澄清问题", "确认需求"}
    if channel == "local":
        return {"查询教材", "查阅教材", "检索教材", "查询资料", "检索资料", "查阅资料库"}
    if channel == "write":
        receipt = data.get("receipt") or {}
        area, operation = receipt.get("area"), receipt.get("operation")
        if not area:
            draft = db.execute(
                """SELECT json_extract(draft,'$.area'),json_extract(draft,'$.operation')
                   FROM runtime_effects WHERE turn_id=? AND step=?""",
                (tid, action["slot"]),
            ).fetchone()
            if not draft:
                return set()
            area, operation = draft
        if area == "file":
            if operation == "delete":
                return {"删除文件"}
            return {"保存文件", "写入文件", "保存结果", "保存工作区文件"} | {
                "create": {"创建文件", "新建文件"},
                "overwrite": {"覆盖文件"},
                "append": {"追加文件"},
            }.get(operation, set())
        if area in {"personal_memory", "workspace_memory"}:
            return {"删除记忆"} if operation == "delete" else {"保存记忆", "保存偏好"}
    if channel == "external":
        if any(hit.get("kind") == "page" for hit in data.get("hits", [])):
            return {"阅读正文", "查阅网页", "读取网页", "阅读网页", "追读链接"}
        return {"搜索官网", "搜索网页", "检索网页", "查询网页"}
    if channel == "read":
        info = data.get("information", {})
        kind = info.get("kind")
        if kind == "file" or (kind == "file_status" and "file_id" in action["arguments"]):
            return {"读取文件", "阅读文件", "读取工作区文件"}
        if kind in {"file_list", "file_status"}:
            return (
                {"搜索文件", "检索文件"}
                if "query" in action["arguments"]
                else {"列出文件", "文件目录"}
            )
        if kind == "preferences":
            return {"读取记忆", "读取偏好"}
        if info.get("page_ref") or info.get("page_error"):
            return {"读取教材页", "阅读教材", "阅读原页"}
        if "files" in info:
            return {"查询目录", "查阅资料库目录"}
    return set()


def progress(db, snapshot: Snapshot, *, learning_published: bool = False) -> PlanProgress | None:
    """Pair each current-plan step with at most one matching action receipt."""
    tid = snapshot.turn_id
    plan = db.execute(
        "SELECT * FROM runtime_plans WHERE turn_id=? ORDER BY revision DESC LIMIT 1", (tid,)
    ).fetchone()
    if not plan:
        return None
    labels = json.loads(plan["steps"])
    statuses = [None] * len(labels)
    for step, checkpoint in db.execute(
        """SELECT step,checkpoint FROM runtime_calls
        WHERE turn_id=? AND (step GLOB 'plan.*' OR step GLOB 'answer.*')
        AND state='completed' AND checkpoint IS NOT NULL ORDER BY rowid""",
        (tid,),
    ):
        if int(step.split(".")[1]) < int(plan["step"].split(".")[1]):
            continue
        action = json.loads(checkpoint)
        if "native_id" in action or "draft" in action:
            if action.get("blocked"):
                continue
            action["action"] = "answer" if "draft" in action else "use_tool"
        if action.get("channel") == "interaction" and "steps" in action["arguments"]:
            continue
        row = ledger.call(db, tid, action.get("slot", "answer"))
        data = json.loads(row["checkpoint"]) if row and row["checkpoint"] else {}
        candidates = _labels(db, tid, action, data)
        index = next(
            (i for i, label in enumerate(labels) if statuses[i] is None and label in candidates),
            None,
        )
        if index is None:
            continue
        if "draft" in action:
            status = (
                "completed"
                if snapshot.phase == "completed" and snapshot.reason is None
                else _status(None, snapshot, {})
            )
        elif action.get("action") == "clarify":
            status = (
                "completed"
                if db.execute("SELECT answer FROM runtime_turns WHERE id=?", (tid,)).fetchone()[0]
                else _status(None, snapshot, {})
            )
        elif action.get("action") == "recommend_learning" and snapshot.phase == "completed":
            status = "completed" if learning_published else "failed"
        else:
            status = _status(row, snapshot, data)
        statuses[index] = status
    return PlanProgress(
        revision=plan["revision"],
        reason=plan["reason"],
        steps=[
            {"text": label, "status": status or "pending"}
            for label, status in zip(labels, statuses, strict=True)
        ],
    )
