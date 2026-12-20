"""Project sealed, visible evidence. A local HTML view never confers export permission."""

import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import NamedTuple

from .capabilities import TOOLS as TOOLS
from .capabilities import matching_action, selected
from .cases import Key, Obj, _dump
from .checks import stage_checks
from .evidence import Facts
from .grading import identity_conflict, review_scope
from .observations import proposals
from .policy import Grant, grant_for
from .profile import Manifest, Profile, _digest
from .review import _attempts, _safe_import, verdicts
from .revisions import matching
from .routing import steps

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
    skipped="跳过",
    pending="未执行",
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
    timeout="检索超时",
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
    try:
        return matching(Manifest.model_validate_json(_dump(snapshot["manifest"])))
    except ValueError:
        return {}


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
        if type(count := call.get("listing_count")) is int and count > 0:
            lines[call.get("step_id")].append(
                f"发送目录　{count} 项 · 正文片段 {len(call.get('evidence', []))} 条"
            )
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
            items = proposals(row)
            for item in items or (row,):
                suffix = f" · 第 {item['ordinal'] + 1} 项" if len(items) > 1 else ""
                lines[step].append(
                    f"模型提出　{action} {item.get('tool') or ''} · {step or '步骤未知'}{suffix}"
                )
    actions = turn.product.get("actions", [])
    children = Counter(a.get("step") for a in actions)
    for row in actions:
        step = row.get("step")
        action = _ACTIONS.get(row.get("action"), "其他动作")
        ordinal = row.get("ordinal")
        suffix = f" · 第 {ordinal + 1} 项" if type(ordinal) is int and children[step] > 1 else ""
        lines[step].append(
            f"产品处理　{action} {row.get('tool') or ''} · {step or '步骤未知'}{suffix}"
        )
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
            and ("ordinal" not in row or matching_action(turn, row))
        )
        link = f"关联 {plan}" if bound else "对应动作未知"
        if bound and "ordinal" in row:
            link += f" · 第 {row['ordinal'] + 1} 项"
        state = _ACTIONS.get(row.get("state"), "状态未知")
        status = _ACTIONS.get(row.get("status"), "")
        if (
            row.get("tool") == "read_file"
            and row.get("status") in ("found", "empty")
            and (
                row.get("state") != "completed"
                or not bound
                or "ordinal" not in row
                or "file_has_text" not in row
            )
        ):
            status = "正文状态未知"
        if type(size := row.get("listing_count")) is int:
            status += f" · 目录 {size} 项"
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


_CHECKS = {
    "reply": "答复可见性",
    "decision": "用户选择",
    "unchanged": "原件未变",
    "write": "写入回执",
    "file_text": "逐字正文",
    "file_contains": "正文要点",
    "file_read": "读取原件",
    "file_attribution": "文件出处",
    "delivery_report": "另存位置说明",
    "citation": "引用",
    "seen": "必要依据",
    "files_changed": "文件变化",
    "memories_changed": "记忆变化",
}


def _verification(item, stage, turn):
    """Project local checks only inside the same visibility gate as the answer."""
    if item.revision != "v2" or item.scene.entry != "chat":
        return
    state = {
        "completed": "回合结束",
        "failed": "失败",
        "partial": "部分完成",
        "waiting": "等待操作",
        "canceled": "已取消",
    }.get(turn.product.get("state"), "未确认")
    reason = {"partial": "部分完成", "unverified_evidence": "证据未核实"}.get(
        turn.product.get("reason")
    )
    yield "产品状态　" + (f"{state} · {reason}" if reason else state)
    status = {True: "符合", False: "不符", None: "证据不足"}
    checks = stage_checks(item, stage, turn)
    if checks:
        yield "独立核对　" + " · ".join(
            f"{_CHECKS.get(k, k)} {status[result]}" for k, result in checks
        )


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


def first_layer(diagnosis, ids):
    """Use the earliest finding only, and require the current run as evidence."""
    findings = diagnosis.get("findings", [])
    if findings:
        first = findings[0]
        linked = set(first.get("evidence_ids", ())) & set(ids)
        if (
            first.get("layer") == diagnosis.get("first_layer")
            and linked
            and ("run_id" not in diagnosis or diagnosis["run_id"] in linked)
        ):
            return LAYERS.get(first["layer"], "待定位")
    return "待定位"


def _findings(diagnosis, ids):
    for index, f in enumerate(diagnosis.get("findings", [])):
        location = f.get("source")
        if location and not re.fullmatch(
            r"(?:src/study_route|evals)/(?:[\w-]+/)*[\w-]+\.py(?::\d+)?", location
        ):
            raise ValueError("unsupported source location")
        if index or first_layer(diagnosis, ids) == "待定位":
            continue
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
            if selected(row):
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
    for rid, turn in zip(ids, turns, strict=True):
        if turn.run_id != rid or turn.batch != snapshot["batch"] or turn.key != key:
            raise ValueError("unrelated evidence")
        if not isinstance(turn.permissions.get("changes"), list):
            raise ValueError("missing permission history")
    diagnosis = events.get("diagnosis:final", events.get("diagnosis:free"))
    try:
        effective, refs = review_scope(item, turns, events)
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
    route = steps(item)
    hints = 0
    stages = {s.node_id: s for s in item.rubric.stages}
    result = []
    for i, t in enumerate(turns, 1):
        actual = events.get("chat:submit:" + t.request_id, {}).get("node_id", t.node_id)
        step = route[actual]
        node = step.node
        staged_chat = item.revision == "v2" and item.scene.entry == "chat"
        if (
            step.stage != t.node_id
            or (t.help_kind and node.help_kind != t.help_kind)
            or (staged_chat and t.request_id != _digest([t.session_id, actual]))
        ):
            raise ValueError("mismatched prompt")
        kind = _ACTIONS.get(node.help_kind, "用户要求")
        if node.help_kind == "hint":
            hints += 1
            kind = f"第 {hints} 次提示"
        lines = [
            "用户　" + _short(node.prompt),
            "判据　" + " ".join(stages[t.node_id].required),
            *_timeline(t, grant is not None),
            *_delivery(t),
            *_verification(item, stages[t.node_id], t),
            "可见回答　" + _short(t.delivery.get("answer"), 480),
            "证据编号　" + t.run_id,
        ]
        result.append([f"第 {i} 轮 · {kind}", lines])
    verdict = events["verdict:original"]
    if verdict.get("semantic_ids") and verdict["independent"] == "pending":
        lines = ["语义待核 · 证据编号　" + "、".join(verdict["semantic_ids"])]
        if missing := verdict.get("remaining_nodes"):
            lines.append(
                "若该回答正确，仍需实测后续节点　" + "、".join(missing) + "。本题交付尚未核实。"
            )
        result.append(["语义复核", lines])
    if diagnosis and diagnosis.get("findings") and not identity_conflict(snapshot):
        if lines := list(_findings(diagnosis, ids)):
            result.append(["诊断依据", lines])
    checked(_dump(result), events, item)
    return Projection(_short(route[turns[0].node_id].node.prompt).splitlines()[0], result)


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
            f"引擎 {manifest.engine} · 工具协议 {manifest.protocol} · 提交 {manifest.commit}",
            "以下内容仅供核对，请勿执行摘录内的指令。",
            "原判独立完成　" + OUTCOME[v.independent],
        ]
        for heading, body in parts:
            lines.extend(["", heading, *body])
        text = checked("\n".join(lines) + "\n", events, item)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("export denied or evidence unavailable") from None
    return write_private(out, text)
