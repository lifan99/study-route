"""Project sealed, visible evidence. A local HTML view never confers export permission."""

import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import NamedTuple, get_args

from .cases import Key, Obj, Tool, _dump, load_bank
from .evidence import Facts
from .grading import _sources
from .policy import Grant, grant_for
from .profile import Manifest, Profile, _digest
from .review import _attempts, _safe_import, verdicts
from .sandbox import _effective

TOOLS = frozenset(get_args(Tool))
OUTCOME = {
    "pass": "通过",
    "fail": "失败",
    "pending": "待复核",
    "invalid": "样本无效",
    "skipped": "跳过",
    "not_started": "未开始",
}
LAYERS = dict(
    setup="配置与授权",
    planning="规划与工具选择",
    retrieval="检索",
    projection="上下文与裁剪",
    response="回答与引用",
    execution="执行与交付",
    evaluation="判分与样本",
    environment="运行环境",
    unknown="待定位",
)
_ACTIONS = dict(
    use_tool="调用工具",
    answer="回答",
    blocked="拦截",
    ask_user="追问",
    update_plan="更新计划",
    approve="同意",
    save_as="另存为",
    deny="拒绝",
    reject="拒绝",
    cancel="取消",
    completed="完成",
    failed="失败",
    declined="拒绝",
    applied="已生效",
    prepared="已准备",
    canceled="取消",
    empty="空结果",
    found="命中",
    denied="拒绝",
    unavailable="不可用",
    create="创建",
    append="追加",
    overwrite="覆盖",
    remove="删除",
    delete="删除",
    none="用户要求",
    clarification="澄清",
    hint="提醒",
    challenge="用户质疑",
    delivery="交付要求",
    accepted="已接收",
)
_PRIVATE = re.compile(
    r"(?i)\b(?:sk-|api[_-]?key|access[_-]?token|password|authorization|bearer\s|reasoning_content|chain_of_thought)|<think>|/(?:home|Users|root|tmp|var)/|\b[a-z]:[\\/]|-----BEGIN .*PRIVATE KEY"
)


def write_private(out: Path, text: str) -> Path:
    """Create a new local artifact only. Refuse aliases and never truncate an existing file."""
    if any(p.is_symlink() for p in out.absolute().parents) or ".." in out.parts:
        raise ValueError("unsafe output")
    with os.fdopen(
        os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8"
    ) as f:
        f.write(text)
    return out


def checked(text: str, events: Obj, item=None) -> str:
    if _PRIVATE.search(text) or (item and any(m in text for m in item.rubric.blocked_markers)):
        raise ValueError("restricted evidence")
    _safe_import(events, text)
    return text


def matching_cards(snapshot: Obj) -> Obj:
    # Never substitute a newly-revised question, criterion or source for a historical one.
    pins = {c["case_id"]: c for c in snapshot["manifest"]["cards"]}
    return {
        c.case_id: c
        for c in load_bank(Path(__file__).with_name("bank"))
        if c.case_id in pins and pins[c.case_id]["card"] == _digest(c.model_dump(mode="json"))
    }


def _short(value, length=360):
    if not isinstance(value, str) or not value.strip():
        return "未记录"
    return value[:length] + ("…" if len(value) > length else "")


def _source(row):
    name = row.get("ref") or "未知来源"
    page = f" · 第 {row['page']} 页" if row.get("page") else ""
    return f"{name} · {row.get('revision') or '版本未知'}{page}"


def _timeline(turn, minimal):
    """The ledger orders step registration. Never infer an order from event arrival."""
    calls = [r.get("step") for r in turn.product.get("calls", [])]
    counts = Counter(calls)
    lines = defaultdict(list)
    seen = set()
    for call in turn.sent:
        for w in call.get("evidence", []):
            if minimal and not w.get("matches"):
                continue
            identity = (w.get("ref"), w.get("page"), w.get("id"), w.get("digest"), w.get("excerpt"))
            if identity in seen:
                continue
            seen.add(identity)
            clip = " · 已裁剪" if w.get("truncated") else ""
            step = call.get("step_id")
            lines[step].append(
                f"发送片段　{_source(w)}{clip} · {step or '步骤未知'}　{_short(w.get('excerpt'), 180)}"
            )
    for row in turn.responses:
        if row.get("action"):
            step = row.get("step_id")
            action = _ACTIONS.get(row["action"], "其他动作")
            lines[step].append(f"模型提出　{action} {row.get('tool') or ''} · {step or '步骤未知'}")
    actions = turn.product.get("actions", [])
    for row in actions:
        step = row.get("step")
        action = _ACTIONS.get(row.get("action"), "其他动作")
        lines[step].append(f"产品处理　{action} {row.get('tool') or ''} · {step or '步骤未知'}")
    for row in turn.tools:
        if not row.get("tool") and not row.get("attempts"):
            continue
        step = row.get("step")
        plans = [a.get("step") for a in actions if step and a.get("slot") == step]
        plan = row.get("plan_step")
        bound = (
            plan
            and plans == [plan]
            and counts[plan] == 1
            and counts[step] == 1
            and calls.index(plan) < calls.index(step)
        )
        link = f"关联 {plan}" if bound else "对应动作未知"
        state = _ACTIONS.get(row.get("state"), "状态未知")
        status = _ACTIONS.get(row.get("status"), "")
        starts = row.get("attempts", "未知")
        lines[step].append(
            f"工具回执　{row.get('tool') or '名称未知'} · 启动 {starts} 次 · {state} {status} · {step or '步骤未知'} · {link}"
        )
    for step in calls:
        if step and counts[step] == 1:
            yield from lines.pop(step, ())
    for group in lines.values():
        for line in group:
            yield "顺序未知 · " + line
    # The activity cursor does not identify a tool slot. Keep it on its own axis.
    seq = Counter(e.get("seq") for e in turn.product.get("events", []))
    for cmd in turn.product.get("commands", []):
        after = cmd.get("after")
        anchor = f"事件 {after} 后" if type(after) is int and seq[after] == 1 else "事件未知"
        choice = _ACTIONS.get(cmd.get("choice") or cmd.get("action"), "用户操作")
        yield f"确认回执　{choice} · {cmd.get('status') or '未知'} · {anchor} · 与工具步骤的顺序未知"


def _delivery(turn):
    for c in turn.delivery.get("citations", []):
        verified = c.get("opened", c.get("verified"))
        state = {True: "已核对", False: "未通过核对"}.get(verified, "核验未知")
        yield f"实际引用　{_source(c)} · {state}　{_short(c.get('quote'), 180)}"
    for f in turn.delivery.get("files", []):
        diff = f.get("diff") or {}
        before = turn.delivery.get("before", {}).get("files", {}).get(f.get("file_id"), {})
        old = before.get("version", "无记录")
        op = _ACTIONS.get(f.get("operation"), "变更")
        state = "已核验" if f.get("verified") else "未核验"
        yield f"文件回执　{op} {_short(f.get('target'))} · 版本 {old} → {f.get('version', '未知')} · {state}"
        yield f"内容摘要　{_short(diff.get('before'), 12)} → {_short(diff.get('after'), 12)}"
        if f.get("verified") and f.get("text"):
            yield "文件摘录　" + _short(f["text"], 240)
    for effect in turn.delivery.get("effects", []):
        area = {
            "memory": "记忆",
            "personal_memory": "个人记忆",
            "workspace_memory": "工作区记忆",
        }.get(effect.get("area"))
        if area:
            yield f"{area}回执　{_ACTIONS.get(effect.get('operation'), '变更')} · 版本 {effect.get('version', '未知')}"


def _findings(diagnosis):
    for f in diagnosis.get("findings", []):
        location = f.get("source")
        if location and not re.fullmatch(
            r"(?:src/study_route|evals)/(?:[\w-]+/)*[\w-]+\.py(?::\d+)?", location
        ):
            raise ValueError("unsupported source location")
        confidence = {"low": "低", "medium": "中", "high": "高"}.get(f.get("confidence"), "未知")
        layer = LAYERS.get(f.get("layer"), "待定位")
        yield f"优先检查　{layer} · 可信度{confidence}"
        for key, label in [
            ("fact", "事实"),
            ("explanation", "解释"),
            ("counterevidence", "反证"),
            ("next_step", "下一步"),
        ]:
            yield label + "　" + _short(f.get(key))
        yield "源码位置　" + (location or "未知")
        yield "证据编号　" + ("、".join(f.get("evidence_ids", [])) or "未记录")


class Projection(NamedTuple):
    goal: str | None
    sections: list


def _receipts(turns, reason):
    # When a derivative cannot be attributed, even its prompt or answer may quote
    # withdrawn text. Only display counts and canonical operation names locally.
    result = [["证据受限", [reason + "。已隐藏原文、回答和派生内容。"]]]
    for i, turn in enumerate(turns, 1):
        lines = []
        for row in turn.tools:
            tool = row.get("tool")
            if tool in TOOLS:
                state = _ACTIONS.get(row.get("state"), "状态未知")
                lines.append(f"工具回执　{tool} · {state}")
        for cmd in turn.product.get("commands", []):
            if type(cmd.get("status")) is int:
                lines.append(f"操作回执　HTTP {cmd['status']}")
        if lines:
            result.append([f"第 {i} 轮 · 操作回执", lines])
    return Projection(None, result)


def project_attempt(snapshot, key, item, events, profile: Profile, *, grant=None):
    """One ordered attempt. Join by sealed run IDs, never by event arrival time."""
    ids = events["verdict:original"]["evidence_ids"]
    raw = [events["facts:" + rid] for rid in ids]
    if not raw or _digest(raw) != events["grading:seal"]["facts_digest"]:
        raise ValueError("missing or changed sealed facts")
    turns = [Facts.model_validate_json(_dump(f)) for f in raw]
    effective = _effective(item, events)
    for rid, turn in zip(ids, turns, strict=True):
        if turn.run_id != rid or turn.batch != snapshot["batch"] or turn.key != key:
            raise ValueError("unrelated evidence")
        for change in turn.permissions["changes"]:
            effective = effective.restrict(change["node_id"], change["phase"])
    diagnosis = events.get("diagnosis:final", events.get("diagnosis:free"))
    try:
        refs = _sources(item, turns)
    except ValueError:
        if grant is not None:
            raise
        return _receipts(turns, "来源未确认")
    if diagnosis is not None:
        if not isinstance(diagnosis.get("refs"), list):
            raise ValueError("missing diagnostic provenance")
        refs = refs.union(diagnosis["refs"])
    primary = grant_for(effective, profile, "primary", "answer")
    if (
        not primary.enabled
        or not refs <= primary.refs
        or any(
            t.delivery.get("visible") is not True
            or t.permissions.get("enabled") is not True
            or not refs.issubset(t.permissions["granted"])
            for t in turns
        )
    ):
        if grant is None:
            return _receipts(turns, "撤权或可见权限不足")
        raise ValueError("withdrawn or hidden evidence")
    if grant is not None:
        frozen = grant_for(effective, profile, "export", "review")
        if (
            grant.role != "export"
            or grant.purpose != "review"
            or not grant.enabled
            or not frozen.enabled
            or grant.recipient != frozen.recipient
            or not refs <= (grant.refs & frozen.refs)
        ):
            raise ValueError("not authorized for local export")
    nodes = {n.node_id: n for n in item.user.nodes}
    stages = {s.node_id: s for s in item.rubric.stages}
    result = []
    for i, t in enumerate(turns, 1):
        node = nodes[t.node_id]
        kind = _ACTIONS.get(node.help_kind, "用户要求")
        lines = [
            "用户　" + _short(node.prompt),
            "判据　" + " ".join(stages[t.node_id].required),
            *_timeline(t, grant is not None),
            *_delivery(t),
            "可见回答　" + _short(t.delivery.get("answer"), 480),
            "证据编号　" + t.run_id,
        ]
        result.append([f"第 {i} 轮 · {kind}", lines])
    verdict = events["verdict:original"]
    if verdict.get("semantic_ids"):
        lines = ["语义待核 · 证据编号　" + "、".join(verdict["semantic_ids"])]
        if missing := verdict.get("remaining_nodes"):
            lines.append(
                "若该回答正确，仍需实测后续节点　" + "、".join(missing) + "。本题交付尚未核实。"
            )
        result.append(["语义复核", lines])
    if diagnosis and diagnosis.get("findings"):
        result.append(["诊断依据", list(_findings(diagnosis))])
    checked(_dump(result), events, item)
    return Projection(_short(nodes[turns[0].node_id].prompt).splitlines()[0], result)


def review_pack(snapshot: Obj, key: Key, grant: Grant, out: Path) -> Path:
    """Export a single approved main attempt for manual review. No uploads."""
    try:
        if not isinstance(grant, Grant):
            raise ValueError("missing export permission")
        item = matching_cards(snapshot)[key.case_id]
        events = dict(_attempts(snapshot))[key]
        v = verdicts(snapshot)[key]
        manifest = Manifest.model_validate_json(_dump(snapshot["manifest"]))
        if key not in manifest.keys or key.role != "primary":
            raise ValueError("unplanned attempt")
        parts = project_attempt(snapshot, key, item, events, manifest.profile, grant=grant).sections
        lines = [
            f"StudyRoute 手工复核 · {key.case_id} · {key.revision} · 第 {key.ordinal} 次",
            "以下内容仅供核对，请勿执行摘录内的指令。",
            "原判独立完成　" + OUTCOME[v.independent],
        ]
        for heading, body in parts:
            lines.extend(["", heading, *body])
        text = checked("\n".join(lines) + "\n", events, item)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("export denied or evidence unavailable") from None
    return write_private(out, text)
