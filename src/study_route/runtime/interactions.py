"""Turn-local progress and typed waits. Mutations share the caller's transaction."""

import json

from . import ledger
from .contracts import Conflict, PlanProgress, Snapshot, ToolResponse, WaitCard


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_plans(
      turn_id TEXT NOT NULL REFERENCES runtime_turns(id), revision INTEGER NOT NULL,
      step TEXT NOT NULL, steps TEXT NOT NULL, reason TEXT,
      PRIMARY KEY(turn_id,revision), UNIQUE(turn_id,step))""")
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_waits(
      turn_id TEXT NOT NULL REFERENCES runtime_turns(id), step TEXT NOT NULL,
      wait_id TEXT NOT NULL UNIQUE, card TEXT NOT NULL, plan_revision INTEGER,
      PRIMARY KEY(turn_id,step))""")


def present(db, tid: str) -> bool:
    return bool(
        db.execute(
            """SELECT EXISTS(SELECT 1 FROM runtime_plans WHERE turn_id=?)
        OR EXISTS(SELECT 1 FROM runtime_waits WHERE turn_id=?)
        OR EXISTS(SELECT 1 FROM runtime_effects WHERE turn_id=?)""",
            (tid, tid, tid),
        ).fetchone()[0]
    )


def _revision(db, tid):
    return db.execute("SELECT max(revision) FROM runtime_plans WHERE turn_id=?", (tid,)).fetchone()[
        0
    ]


def set_plan(db, tid: str, steps: list[str], revision: int, *, reason=None) -> int:
    """A decision may be replayed many times but can publish at most one plan."""
    step = f"plan.{revision - 1}"
    saved = db.execute(
        "SELECT revision,steps,reason FROM runtime_plans WHERE turn_id=? AND step=?", (tid, step)
    ).fetchone()
    if saved:
        if json.loads(saved["steps"]) != steps or saved["reason"] != reason:
            raise Conflict("原计划已改变")
        return saved["revision"]
    version = (_revision(db, tid) or 0) + 1
    db.execute(
        "INSERT INTO runtime_plans VALUES(?,?,?,?,?)",
        (tid, version, step, json.dumps(steps, ensure_ascii=False), reason),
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
        """UPDATE runtime_calls SET state='completed',checkpoint='{}'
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


def _status(row, snapshot):
    state = row["state"] if row else None
    if state == "unknown":
        return "unknown"
    if state == "failed":
        return "failed"
    if state == "completed" and row["step"] != "answer":
        data = json.loads(row["checkpoint"] or "{}")
        if isinstance(data, dict):
            if data.get("status") == "unknown":
                return "unknown"
            if data.get("status") in {"failed", "revoked", "unavailable", "denied", "rejected"}:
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


def progress(db, snapshot: Snapshot, *, learning_published: bool = False) -> PlanProgress | None:
    """Match visible steps to dispatched operations. Never infer success from a plan."""
    tid = snapshot.turn_id
    plan = db.execute(
        "SELECT * FROM runtime_plans WHERE turn_id=? ORDER BY revision DESC LIMIT 1", (tid,)
    ).fetchone()
    if not plan:
        return None
    statuses = []
    for step, checkpoint in db.execute(
        """SELECT step,checkpoint FROM runtime_calls
        WHERE turn_id=? AND step GLOB 'plan.*' AND state='completed' ORDER BY rowid""",
        (tid,),
    ):
        if int(step.split(".")[1]) < int(plan["step"].split(".")[1]):
            continue
        action = json.loads(checkpoint)
        if action.get("tool") == "update_plan":
            continue
        if action.get("action") == "clarify":
            status = (
                "completed"
                if db.execute("SELECT answer FROM runtime_turns WHERE id=?", (tid,)).fetchone()[0]
                else _status(None, snapshot)
            )
        elif action.get("action") == "recommend_learning":
            # The planning decision publishes a local handoff without an answer call.
            # A completed turn can also contain a fallback asking for a clearer target.
            if snapshot.phase == "completed":
                status = "completed" if learning_published else "failed"
            else:
                status = _status(None, snapshot)
        elif action.get("action") in {"blocked", "insufficient"}:
            status = "failed"
        else:
            status = _status(ledger.call(db, tid, action.get("slot", "answer")), snapshot)
        statuses.append(status)
    labels = json.loads(plan["steps"])
    return PlanProgress(
        revision=plan["revision"],
        reason=plan["reason"],
        steps=[
            {"text": label, "status": statuses[i] if i < len(statuses) else "pending"}
            for i, label in enumerate(labels)
        ],
    )
