"""Turn-local write proposals, immutable decisions and idempotent publication."""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from . import interactions, ledger, store
from .contracts import Conflict, EffectPreview, ToolResponse


class ToolScope(Protocol):
    """Structural boundary. The activity owns the concrete, validated scope."""

    pid: str
    tid: str


class Change(BaseModel):
    """Private domain draft. IDs, dependencies, span and digest are assigned by the host."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    area: Literal["file", "workspace_memory", "personal_memory"]
    operation: Literal["create", "append", "overwrite", "delete"]
    target: str = Field(min_length=1)
    content: str = ""
    expected_version: str | None = None
    diff: str | None = None
    save_as: str | None = None
    effect_id: str = ""
    digest: str = ""
    instruction_span: tuple[int, int] | None = None
    refs: tuple[str, ...] = ()

    def approval_digest(self) -> str:
        """Bind the user's decision to the full effective draft, including save-as and refs."""
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


@dataclass(frozen=True)
class Decision:
    kind: Literal["apply", "preview", "confirm", "deny"]
    change: Change


def migrate(db):
    # The draft is private. Only the redacted receipt goes to the call ledger.
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_effects(
        turn_id TEXT NOT NULL, step TEXT NOT NULL, effect_id TEXT NOT NULL UNIQUE,
        tool TEXT NOT NULL, version TEXT NOT NULL, binding TEXT NOT NULL,
        kind TEXT NOT NULL, draft TEXT NOT NULL, staged INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(turn_id,step), FOREIGN KEY(turn_id,step) REFERENCES runtime_calls(turn_id,step))""")


# Accept a narrow set of direct imperatives. An uncertain affirmative can still
# become a preview. In particular, a quoted imperative is never a delete request.
_INDIRECT = re.compile(
    r"""["'“”‘’「」『』\x60>\n:：?？]|不要|不用|不必|(?<!差)别|禁止|取消|拒绝|如果|假如|是否|能否|假设|示例|例如|引用|原文|转述|写着|提到|指令|命令|摘录|要求我|说过|假装"""
)
_PREFIX = r"(?:请)?(?:帮我)?(?:把(?:结果|结论|对比结果|内容|这段话))?"
_TEMPORARY = re.compile(r"本次|这次|这一轮|本轮|临时|暂时|仅限今天|这一次")


def _instruction(prompt: str, change: Change) -> tuple[int, int] | None:
    if _INDIRECT.search(prompt):
        return None
    text = prompt.rstrip("。！! ")
    target = re.escape(change.target)
    name = rf"(?:《{target}》|{target})"
    if change.operation == "delete":
        pattern = rf"(?:请)?(?:帮我)?(?:删除|删掉)(?:文件|记忆)?\s*{name}"
    elif change.area != "file":
        # An exact preference is required. A model summary cannot substitute
        # for the user's words or lift a workspace instruction to personal scope.
        preference = re.fullmatch(
            r"(?:请)?(?:记住|以后都?|今后都?|我一直|所有工作区|个人偏好|全局)([^，。；]+)", text
        )
        if not preference or change.content not in {text, preference[1]}:
            return None
        if change.area == "personal_memory" and (
            re.search("本项目|该项目|本工作区|这个工作区|当前工作区", text)
            or not re.search("以后都|今后都|所有工作区|个人偏好|全局|我一直", text)
        ):
            return None
        return preference.span()
    elif change.operation == "append":
        pattern = rf"{_PREFIX}追加(?:到|至)\s*{name}(?:末尾)?"
    elif change.operation == "create":
        pattern = (
            rf"{_PREFIX}(?:(?:保存为|新建|创建|写入)(?:工作区(?:里的|中的)?)?(?:文件)?\s*{name}"
            r"|整理为文件，保存在这里|(?:整理|保存|写)成文件|保存为文件|保存在这里)"
        )
    else:
        return None
    match = re.fullmatch(pattern, text)
    if match is None and change.area == "file" and change.operation in {"create", "append"}:
        # An explicit final request can follow the user’s comparison question.
        match = re.search(rf"(?<=[，。；]){pattern}\Z", text)
        # An earlier destination cannot be replaced by a generic final clause.
        if match and re.search(
            r"保存|创建|新建|写入|追加|\.(?:md|txt|csv|json)\b", text[: match.start()], re.I
        ):
            return None
    return match.span() if match else None


def _rejected(db, tid, change):
    return db.execute(
        """SELECT 1 FROM runtime_effects e JOIN runtime_waits w USING(turn_id,step)
           JOIN runtime_answers a USING(turn_id,wait_id)
           WHERE e.turn_id=? AND json_extract(a.answer,'$.choice')='reject'
           AND json_extract(e.draft,'$.area')=? AND json_extract(e.draft,'$.target')=?
           AND json_extract(e.draft,'$.operation')=?""",
        (tid, change.area, change.target, change.operation),
    ).fetchone()


def propose(db, scope: ToolScope, change: Change) -> Decision:
    turn = store.load(db, scope.pid, scope.tid)
    if change.operation == "create" and change.expected_version is not None:
        change = change.model_copy(update={"operation": "overwrite"})
    prompt = turn["prompt"]
    span = _instruction(prompt, change)
    change = change.model_copy(
        update={
            "effect_id": uuid4().hex,
            "instruction_span": span,
            "digest": hashlib.sha256(change.content.encode()).hexdigest(),
            "save_as": change.save_as
            if change.area == "file" and change.operation == "overwrite"
            else None,
        }
    )
    memory = change.area != "file"
    if _rejected(db, scope.tid, change):
        return Decision("deny", change)
    if memory and (
        _TEMPORARY.search(prompt)
        or not json.loads(ledger.scope(db, scope.tid)["selection"])[-1]["memory"]
    ):
        return Decision("deny", change)
    if change.operation != "create" and not change.expected_version:
        return Decision("deny", change)
    if change.operation == "delete":
        return Decision("confirm" if span else "deny", change)
    if change.operation == "overwrite" or (memory and change.operation == "append"):
        return Decision("confirm", change)
    # One open-ended instruction to create a file never grants a batch of writes.
    if (
        span
        and not db.execute(
            """SELECT 1 FROM runtime_effects WHERE turn_id=? AND kind='apply'
           AND json_extract(draft,'$.instruction_span')=json(?)""",
            (scope.tid, json.dumps(span)),
        ).fetchone()
    ):
        return Decision("apply", change)
    return Decision("preview", change)


def _draft(row) -> Change:
    change = Change.model_validate_json(row["draft"])
    if (
        change.effect_id != row["effect_id"]
        or change.digest != hashlib.sha256(change.content.encode()).hexdigest()
    ):
        raise Conflict("操作内容已改变")
    return change


def preview(db, tid, step):
    row = db.execute(
        "SELECT * FROM runtime_effects WHERE turn_id=? AND step=?", (tid, step)
    ).fetchone()
    if not row or row["kind"] not in {"preview", "confirm"}:
        raise Conflict("没有可确认的操作")
    card = EffectPreview(
        kind=row["kind"], **_draft(row).model_dump(exclude={"instruction_span", "refs"})
    )
    return {"kind": "decision", "preview": card}


def _selected(change, choice):
    if choice != "save_as":
        return change
    if not change.save_as or change.save_as == change.target:
        raise Conflict("没有可用的另存路径")
    return change.model_copy(
        update={
            "operation": "create",
            "target": change.save_as,
            "expected_version": None,
            "save_as": None,
            "diff": None,
        }
    )


def _read(db, callback, *args):
    """Even a defective draft or version adapter cannot write before approval."""
    db.execute("PRAGMA query_only=ON")
    try:
        return callback(db, *args)
    finally:
        db.execute("PRAGMA query_only=OFF")


def _check(db, writer, scope, refs, change):
    if change.refs != refs or _rejected(db, scope.tid, change):
        raise Conflict("本轮的授权已改变")
    if _read(db, writer.version, scope, change.area, change.target) != change.expected_version:
        raise Conflict("目标版本已改变，请重新预览")


def decide(db, tid: str, wait_id: str, command: ToolResponse, *, ports=None) -> Decision:
    """Check the live target before the service accepts a decision in this transaction."""
    row = db.execute(
        """SELECT e.*,t.project_id FROM runtime_effects e JOIN runtime_waits w USING(turn_id,step)
           JOIN runtime_turns t ON t.id=w.turn_id AND t.wait_id=w.wait_id
           JOIN runtime_calls c ON c.turn_id=e.turn_id AND c.step=e.step
           WHERE e.turn_id=? AND w.wait_id=? AND t.phase='waiting_input'
           AND t.revision=? AND c.state='prepared'""",
        (tid, wait_id, command.expected_revision),
    ).fetchone()
    if not row or wait_id != command.wait_id or command.kind != "decision":
        raise Conflict("操作等待已改变")
    turn = store.load(db, row["project_id"], tid)
    card = interactions.pending(db, store.snapshot(turn))
    if not card or card.preview != preview(db, tid, row["step"])["preview"]:
        raise Conflict("操作预览已改变")
    change = _draft(row)
    if command.choice == "reject":
        return Decision("deny", change)
    writer = ports.tool_catalog.writer(row["tool"], row["version"]) if ports else None
    if not writer:
        raise Conflict("原工具已改变")
    scope, refs = writer.scope(db, row["project_id"], tid, ports.model.route_id)
    _check(db, writer, scope, refs, change)
    selected = _selected(change, command.choice)
    if selected != change:
        _check(db, writer, scope, refs, selected)
    return Decision("apply", selected)


def _chosen(db, row):
    change = _draft(row)
    answer = interactions.responses(db, row["turn_id"]).get(row["step"])
    if answer is None:
        return Decision(row["kind"], change)
    if (
        row["kind"] not in {"preview", "confirm"}
        or answer["kind"] != "decision"
        or answer["choice"] not in {"approve", "reject", "save_as"}
    ):
        raise Conflict("没有有效的操作决定")
    selected = _selected(change, answer["choice"])
    if selected.approval_digest() != answer.get("approval_digest"):
        raise Conflict("批准时的内容已改变")
    return Decision("deny" if answer["choice"] == "reject" else "apply", selected)


def _finish(db, row, status, result):
    data = {"status": status, "receipt": result}
    changed = db.execute(
        """UPDATE runtime_calls SET state='completed',checkpoint=?
        WHERE turn_id=? AND step=? AND state='prepared'""",
        (json.dumps(data, ensure_ascii=False, allow_nan=False), row["turn_id"], row["step"]),
    )
    if changed.rowcount != 1:
        raise Conflict("操作已结束")
    return data


def commit_once(db, effect_id: str, apply: Callable[[], dict]) -> dict:
    """Caller holds the write transaction. apply rechecks live policy and target under this lock."""
    row = db.execute(
        """SELECT e.*, c.state,c.checkpoint,c.generation,t.project_id FROM runtime_effects e
           JOIN runtime_calls c USING(turn_id,step) JOIN runtime_turns t ON t.id=e.turn_id
           WHERE e.effect_id=?""",
        (effect_id,),
    ).fetchone()
    if not row or not db.in_transaction:
        raise Conflict("操作无效")
    if row["state"] == "completed":
        return json.loads(row["checkpoint"])
    decision = _chosen(db, row)
    if row["state"] != "prepared" or decision.kind != "apply":
        raise Conflict("操作未获批准")
    tid = row["turn_id"]

    def owned():
        if not store.owns(store.load(db, row["project_id"], tid), row["generation"]):
            raise Conflict("回合执行权已失效")

    owned()
    result = apply()
    owned()
    # Domain receipts may contain staging paths and private content. Only stable
    # public locators and versions belong to the shared checkpoint and the UI.
    result = {
        key: result[key]
        for key in ("version", "file_id", "memory_id", "duplicate")
        if key in result
    }
    change = decision.change
    return _finish(
        db,
        row,
        "applied",
        result
        | {
            "effect_id": effect_id,
            "area": change.area,
            "target": change.target,
            "operation": change.operation,
        },
    )


def _reserve(db, execution, bound, writer, scope, refs, limits):
    tid, step = execution.tid, bound.slot
    call = ledger.call(db, tid, step)
    if not call:
        execution.check_action_budget(db, limits, step)
        change = _read(db, writer.draft, scope, bound.arguments).model_copy(update={"refs": refs})
        decision = propose(db, scope, change)
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts)
            VALUES(?,?,'prepared',?,1)""",
            (tid, step, execution.generation),
        )
        db.execute(
            """INSERT INTO runtime_effects(turn_id,step,effect_id,tool,version,binding,kind,draft)
            VALUES(?,?,?,?,?,?,?,?)""",
            (
                tid,
                step,
                decision.change.effect_id,
                bound.tool,
                bound.version,
                bound.digest(),
                decision.kind,
                decision.change.model_dump_json(),
            ),
        )
    row = db.execute(
        "SELECT * FROM runtime_effects WHERE turn_id=? AND step=?", (tid, step)
    ).fetchone()
    if not row or row["binding"] != bound.digest():
        raise Conflict("原操作已改变")
    return row, call


def _result(data):
    # Do not reflect arbitrary receipt fields or the proposed contents into a model request.
    receipt = data["receipt"]
    information = {
        key: receipt[key] for key in ("target", "version", "area", "operation") if key in receipt
    }
    return dict(
        status=data["status"],
        receipt=receipt,
        information=information,
        effect_id=receipt.get("effect_id"),
    )


def execute(execution, bound):
    tid, pid, ports = execution.tid, execution.pid, execution.ports
    writer = ports.tool_catalog.writer(bound.tool, bound.version)
    if not writer or not bound.slot.startswith("write."):
        raise Conflict("缺少写入服务")
    with execution.write() as db:
        execution._owned(db)
        _, limits, _ = execution._scope(db, action="commit")
        scope, refs = writer.scope(db, pid, tid, ports.model.route_id)
        row, call = _reserve(db, execution, bound, writer, scope, refs, limits)
        if call and call["state"] == "completed":
            return _result(json.loads(call["checkpoint"]))
        decision = _chosen(db, row)
        change = decision.change
        if decision.kind == "deny":
            status = "denied" if row["kind"] == "deny" else "rejected"
            return _result(_finish(db, row, status, {}))
        _check(db, writer, scope, refs, change)
        if decision.kind != "apply":
            return {"wait": {"kind": "decision"}}
        db.execute(
            """UPDATE runtime_calls SET generation=? WHERE turn_id=? AND step=? AND state='prepared'""",
            (execution.generation, tid, bound.slot),
        )
        if writer.stage and not row["staged"]:
            writer.stage(db, scope, change)
            db.execute("UPDATE runtime_effects SET staged=1 WHERE effect_id=?", (change.effect_id,))
        execution._owned(db)
    # A crash here leaves only the intent. Nothing externally visible has been applied.
    with execution.write() as db:

        def publish():
            execution._owned(db)
            execution._scope(db, action="commit")
            current, refs = writer.scope(db, pid, tid, ports.model.route_id)
            _check(db, writer, current, refs, change)
            execution._owned(db)
            return writer.apply(db, current, change)

        return _result(commit_once(db, change.effect_id, publish))


def receipts(db, tid):
    rows = db.execute(
        """SELECT checkpoint FROM runtime_calls WHERE turn_id=? AND step GLOB 'write.*'
        AND state='completed' ORDER BY rowid""",
        (tid,),
    )
    calls = (json.loads(data) for (data,) in rows)
    return [call["receipt"] for call in calls if call["status"] == "applied"] or None
