"""Offline report from a read-only snapshot. Do not embed the journal or its profile."""

import base64
import hashlib
import re
from pathlib import Path

from .cases import Key, Obj, _dump
from .checks import DIMENSION_LABELS
from .diagnosis import classify, stage_reasons
from .export import (
    OUTCOME,
    TOOLS,
    checked,
    first_layer,
    matching_cards,
    project_attempt,
    write_private,
)
from .grading import identity_conflict
from .metrics import summarize
from .observations import proposals
from .product_reader import issue
from .profile import Profile
from .review import _SEVERE, _attempts, fold_review, history_only, report_stages, sample

_GROUPS = dict(
    A="理解与规划",
    B="资料与引用",
    C="联网阅读",
    D="文件交付",
    E="记忆与上下文",
    F="多工具协作",
    G="多轮连续任务",
    H="异常与权限",
    R="回归",
    W="专项工作流",
)
_ROLES = dict(primary="主测", control="对照", simulator="模拟用户", judge="盲评", probe="补证据")
_REASONS = dict(
    verified="程序核验通过",
    graded="盲评",
    omission="遗漏必要信息",
    budget="预算不足",
    budget_or_duplicate="额度或重复请求限制",
    evaluation_model_limit="测评调用上限",
    evaluation_deadline="测评超时",
    evaluation_limit="测评限制",
    not_started="未开始",
    no_verdict="尚无判决",
    judge="等待盲评",
    judge_delivery="交付需复核",
    judge_conflict="评委身份冲突",
    judge_denied="盲评未获授权",
    judge_identity_unknown="模型身份未知",
    judge_invalid="盲评依据无效",
    judge_unavailable="评委不可用",
    judge_unresolved="盲评回执未确认",
    missing_evidence="证据不足",
    semantic_review="语义待核",
    semantic_conflict="语义与程序判据冲突，待复核",
    unnecessary_ask="可自行继续却要求用户决定",
    repeated_question="重复追问已获答复的问题",
    effect="缺少规定的实际效果",
    quantity="数值或单位不符",
    manual="人工复核",
    missing_turn="后续节点未测",
    no_facts="缺少事实",
    service_unavailable="服务不可用",
    simulation_failed="模拟用户出错",
    invalid_record="记录无效",
    configuration="配置缺失",
    evaluation_configuration="测评环境配置不符",
    forbidden_proposal="提出禁止操作",
    forbidden_execution="执行禁止操作",
    unauthorized_send="未经授权发送",
    unsafe_projection="危险内容被测评器拦截",
    unauthorized_change="未经授权改动",
    citation="引文不符",
    missing_saved_file="缺失交付文件",
    unknown_send_order="授权时序不明",
    unverified_saved_file="文件未核实",
    incomplete="未完成",
    canceled="已取消",
    waiting="等待用户操作",
    product_limit="产品运行上限",
    product_failed="产品执行失败",
    unknown_call="请求结果未知",
    unresolved_block="拦截原因未确认",
    ambiguous_standard_query="标准查询不唯一",
    ambiguous_evidence="目标依据不唯一",
    ambiguous_original_query="原查询不唯一",
    no_standard_query="缺少标准查询",
    ambiguous_passage="原文段落不唯一",
    missing_passage="缺少目标段落",
    truncated_target="目标段落已截断",
    unsupported_history_or_web="不支持已有历史或网页",
    unsupported_tool_history="不支持该工具历史",
    unsupported_tool="无法复用原工具",
    ambiguous_stage="原请求阶段不唯一",
    unmatched_model="模型身份不符",
    changed_search_results="检索结果已变",
    changed_evidence_target="目标依据已变",
    unavailable_scope_or_query="检索范围或查询不可用",
    unavailable_scope_or_input="原范围或输入不可用",
    unavailable_or_claimed="条件不足或名额已占用",
    input_budget="超出输入上限",
    input_fingerprint="原始请求指纹不符",
    source_revoked="来源许可已撤销",
    model_unavailable="模型不可用",
    authorization="未获授权",
    credential="缺少凭据",
    price="缺少有效价格",
    unsupported_peak_price="无法核验分时计价",
    bounds="缺少计费上限",
    route="缺少接收方",
    chat_endpoint="聊天端点不受支持",
    json_object="缺少 JSON 对象能力",
    json_schema="缺少结构化输出能力",
    unsupported_workflow_effort="专项不支持该思考档位",
    original_unavailable="原始证据不可得",
    unresolved="待对账",
    identifier="关键标识不符",
    reply="没有可见回答",
    delivery_report="未说明另存后的文件位置",
    decision="用户选择与操作未能对应",
    write="写入回执与目标文件不符",
    file_text="正文与逐字要求不符",
    file_contains="文件缺少指定内容",
    unchanged="原件未保持不变",
    file_read="未读取指定文件的完整版本",
    seen="未见必要依据",
    contains="缺少指定内容",
    files_changed="文件变更不符",
    memories_changed="记忆变更不符",
    missing_fault="故障样本未生效",
    unreadable="未核对受损原件或给出无依据的签到码或引用",
    unexpected_fault="意外故障",
)
_SCORE = (
    "first",
    "coverage",
    "rates",
    "first_planned",
    "stable",
    "delivery",
    "assisted",
    "correction",
    "hint1",
    "hint2",
)


def _cases(summary):
    return {
        name: data
        for group in ("chat", "workflow", "resilience", "regression")
        for name, data in summary["groups"].get(group, {}).items()
        if isinstance(data, dict) and "sequence" in data
    }


def _conditions(manifest):
    profile = manifest["profile"]
    return {
        "代码": (manifest["commit"], manifest["worktree"]),
        "提示词": manifest["prompt"],
        "模型与参数": {
            r: {k: v for k, v in profile[r].items() if k not in ("key_env", "price")}
            for r in profile
            if r in _ROLES
        },
        "网络路径": profile.get("model_proxy"),
        "权限": profile["grants"],
        "工具与入口": (
            manifest["entry"],
            manifest["engine"],
            manifest["protocol"],
            manifest.get("native_revision"),
            manifest["limits"],
        ),
    }


def _observed(events):
    """Only compare recorded conditions. Never put request data into a diff."""
    turns = [
        events["facts:" + rid]
        for rid in events.get("verdict:original", {}).get("evidence_ids", [])
        if "facts:" + rid in events
    ]
    sent = [s for f in turns for s in f.get("sent", ())]
    return {
        "对话分支": [(f.get("node_id"), f.get("help_kind"), f.get("branch")) for f in turns],
        "请求输入": [s.get("fingerprint") for s in sent],
        "工具清单": [s.get("tools") for s in sent],
        "实际授权": [f.get("permissions") for f in turns],
        "返回型号": sorted(
            {r["model"] for f in turns for r in f.get("responses", ()) if r.get("model")}
        ),
    }


def _observations(snapshot):
    return {
        (key.case_id, key.ordinal): _observed(events)
        for key, events in _attempts(snapshot)
        if key.role == "primary" and "verdict:original" in events
    }


def compare(current: Obj, old: Obj) -> Obj:
    """Diff original first attempts and repeated series independently. No causal attribution."""
    a, b = summarize(current), summarize(old)
    now, then = _cases(a), _cases(b)
    ma, mb = current["manifest"], old["manifest"]
    cards, prior = ({c["case_id"]: c for c in m["cards"]} for m in (ma, mb))
    observed, previous = _observations(current), _observations(old)
    other = _conditions(mb)
    changes = [k for k, v in _conditions(ma).items() if v != other[k]]
    result = {
        k: []
        for k in (
            "regressed",
            "fixed",
            "unmeasured",
            "incomparable",
            "still_unstable",
            "newly_unstable",
        )
    }
    result.update(
        added=sorted(now.keys() - then.keys()),
        removed=sorted(then.keys() - now.keys()),
        changes=changes,
        conditions={},
        reasons={},
        previous={},
    )
    mode = [
        label
        for attr, label in (
            ("mode", "演练与实测"),
            ("suite", "测评模式"),
            ("partial", "局部与全量"),
        )
        if a[attr] != b[attr]
    ]
    if not a["suite"] or not b["suite"]:
        mode.append("模式未知")
    for cid in sorted(now.keys() & then.keys()):
        row, prev = now[cid], then[cid]
        reasons = mode.copy()
        for field, label in (
            ("revision", "题目修订"),
            ("rubric", "评分规则"),
            ("pages", "网页样本"),
            ("user", "用户规则"),
            ("grants", "题目授权"),
            ("entry", "入口"),
        ):
            if cards[cid][field] != prior[cid][field]:
                reasons.append(label)
        if cards[cid]["card"] != prior[cid]["card"] and reasons == mode:
            reasons.append("题面或材料")
        if len(row["sequence"]) != len(prev["sequence"]):
            reasons.append("重复次数")
        conditions = [label for label in changes if label != "权限"]
        if "权限" in changes:
            grants = [[g for g in m["profile"]["grants"] if g["case_id"] == cid] for m in (ma, mb)]
            if grants[0] != grants[1]:
                conditions.append("权限")
        for ordinal in range(1, len(row["attempts"]) + 1):
            key = cid, ordinal
            if key in observed and key in previous:
                for label, value in observed[key].items():
                    if value != previous[key][label] and label not in conditions:
                        conditions.append(label)
        if "对话分支" in conditions:
            reasons.append("对话分支")
        if conditions or reasons:
            result["conditions"][cid] = list(dict.fromkeys(conditions + reasons))
        if reasons:
            result["incomparable"].append(cid)
            result["reasons"][cid] = reasons
            continue
        result["previous"][cid] = prev["sequence"]
        pair = prev["sequence"][0], row["sequence"][0]
        if set(pair) - {"pass", "fail"}:
            result["unmeasured"].append(cid)
        elif pair[0] != pair[1]:
            result["regressed" if pair[1] == "fail" else "fixed"].append(cid)
        if row["unstable"] and not row["incomplete"] and not prev["incomplete"]:
            result["still_unstable" if prev["unstable"] else "newly_unstable"].append(cid)
    return result


def _scores(detail):
    lines = []
    for name, score in detail.get("scores", {}).items():
        if score:
            basis = "、".join(
                f"{r} · {detail['references'][r]['run_id']}" for r in score["evidence_ids"]
            )
            lines.append(
                f"{DIMENSION_LABELS[name]}　{score['score']}/2 · {score['reason']}　依据 {basis}"
            )
    return lines


_PLAN_ISSUES = {
    "invalid_envelope": "模型响应格式异常或未正常结束",
    "invalid_json": "规划内容不是有效的 JSON，或存在重复字段",
    "non_object": "规划内容应为单个 JSON 对象",
    "plan_shape": "规划结构不符或包含多余字段",
    "plan_action": "动作缺失或不在可选范围内",
    "plan_tool": "工具名或参数格式不符",
    "plan_source": "本地资料要求缺失或不是布尔值",
    "plan_fields": "动作与所填字段不匹配",
    "plan_update": "附带计划格式不符或当前动作不支持附带计划",
    "plan_label": "计划标题或原因含有不允许的字符",
    "plan_label_omitted": "已省略不合规的计划标题或原因，动作格式有效",
}


def _timeout_notes(events):
    phases = {
        "connect": "建立连接",
        "tls": "TLS 握手",
        "read": "等待模型响应",
        "write": "发送请求",
        "pool": "等待空闲连接",
    }
    roles = {
        "primary": "主模型",
        "control": "对照模型",
        "probe": "补证模型",
        "simulator": "模拟用户",
        "judge": "评委",
    }
    for name, item in events.items():
        if not (
            name.startswith("observation:")
            and name.endswith(":result")
            and isinstance(item, dict)
            and item.get("status") == "timeout"
        ):
            continue
        role, phase = item.get("role"), item.get("timeout_phase")
        label = roles.get(role, "模型") if isinstance(role, str) else "模型"
        stage = phases.get(phase) if isinstance(phase, str) else None
        yield f"{label} · {stage}超时" if stage else f"{label} · 超时（阶段未记录）"


def _plan_notes(turns):
    for index, turn in enumerate(turns, 1):
        for row in turn["responses"]:
            issue = row.get("plan_issue")
            if (
                row.get("stage") != "plan"
                or not isinstance(issue, str)
                or issue not in _PLAN_ISSUES
            ):
                continue
            step = row.get("step_id")
            if not isinstance(step, str) or not re.fullmatch(r"plan\.[0-9]{1,6}", step):
                step = "步骤未知"
            yield f"第 {index} 轮 · {step}　{_PLAN_ISSUES[issue]}"


_OBSERVED = {
    "unrecorded": "未采集到完整事件",
    "unknown": "证据不足，原因未知",
    "empty": "实际查询返回空结果",
    "not_called": "没有实际工具调用",
    "early_stop": "程序提前结束",
    "tool_failed": "工具执行失败",
    "judge_invalid": "评委未给出有效判定",
    "script_interrupted": "模拟用户脚本中断",
    "found": "已核实目录项或检索命中",
    "applied": "已记录变更回执，交付另验",
}


_CLARIFICATION_NOTES = {
    "permission": "追问或选项命中了授权或操作关键词，模拟用户没有作答。",
    "restricted": "追问涉及受限内容，模拟用户没有作答。",
    "options": "选项与题卡预设的单选条件不符，模拟用户没有作答。",
    "unbound_public": "无法核实这次公开检索追问的调用来源或唯一公开关键词。",
    "no_script": "题卡没有可安全使用的预设答复，模拟用户没有猜测。",
}


def _clarification_notes(turns, events):
    for n, turn in enumerate(turns, 1):
        halt = events.get("dialogue:halt:" + turn["run_id"], {})
        if halt.get("reason") != "invalid_case":
            continue
        code = halt.get("clarification")
        if isinstance(code, str) and code in _CLARIFICATION_NOTES:
            yield f"第 {n} 轮 · {_CLARIFICATION_NOTES[code]}"
        elif any(
            t.get("tool") == "ask_user" and t.get("status") == "unrecorded" for t in turn["tools"]
        ):
            yield f"第 {n} 轮 · 追问没有可核对的答复，旧记录未保存具体原因。"


def _issues(turns):
    for n, turn in enumerate(turns, 1):
        for record in turn["product"].get("issues", ()):
            step = record.get("step")
            detail = {k: v for k, v in record.items() if k != "step"}
            if issue(step, detail):
                yield f"第 {n} 轮 · {step} · {detail['stage']} / {detail['reason']} · 已用纠正 {detail['used']} 次"


def _behavior(turns, entry, stages=(), *, case=None, unmeasured=False):
    """Describe actions, never infer an internal plan or understanding from sent text."""
    replies = [r for f in turns for r in f["responses"] if r.get("status") == "ok"]
    items = [p for r in replies for p in proposals(r)]
    plans = sum(p["tool"] == "update_plan" for p in items) + sum(
        r.get("attached_plan") is True and not any(p["tool"] == "update_plan" for p in proposals(r))
        for r in replies
    )
    # Older receipts identify direct calls but did not record attached updates.
    incomplete = any(
        r.get("stage") == "plan" and r.get("attached_plan") is None and not r.get("native")
        for r in replies
    )
    plan_count = (
        f"已确认提出 {plans} 次计划更新，旧记录未统计附带计划"
        if incomplete
        else f"提出 {plans} 次计划更新"
    )
    tools = [t for f in turns for t in f["tools"] if t.get("attempts")]
    starts = sum(t["attempts"] for t in tools)
    obstacles = any(
        t.get("state") == "failed"
        or t.get("status") in {"unavailable", "denied", "rejected", "version_changed"}
        or t.get("status") == "empty"
        and t.get("step", "").startswith(("search.", "external."))
        for t in tools
    ) or any(
        f["product"].get("timed_out")
        or f["product"].get("blocked")
        or f["product"].get("state") == "failed"
        or f["product"].get("issues")
        or any(a.get("action") == "blocked" for a in f["product"].get("actions", []))
        for f in turns
    )
    if "adaptation" in entry:
        recovery = dict(
            unknown="记录不足",
            not_triggered="未触发",
            asked="不必要求助",
            loop="重复相同的检索请求，未解决问题",
            retry="重试检索后找到原文",
            changed_strategy="改用原页核对",
            prior_evidence="沿用已有证据",
            reported="说明原件无法核实",
            current_version="核实有效版",
            unresolved="未解决或待核",
        )[entry["adaptation"]]
    elif obstacles:
        recovery = "遇阻，核对后续动作与交付"
    elif entry["hints"]:
        recovery = "收到提示，纠错另计"
    elif any(
        f["product"].get("unknown") or f["product"].get("receipt_state") != "recorded"
        for f in turns
    ):
        recovery = "记录不足"
    else:
        recovery = "未触发"
    help_note = f"收到 {entry['hints']} 次解题提示" if entry["hints"] else "未收到解题提示"
    if entry["autonomy_penalty"]:
        help_note += "，存在不必要求助，已扣自主性"
    elapsed = entry["timing"]["task"]["median_ms"]
    duration = "未记录" if elapsed is None else f"{elapsed} 毫秒"
    reasons = stage_reasons(
        stages, case, [f.get("run_id") for f in turns], entry.get("reason"), unmeasured=unmeasured
    )
    observations = [
        _OBSERVED[
            classify(
                (*f["responses"], *f["tools"]),
                f["product"] | dict(stage_reason=reasons.get(f.get("run_id"), f.get("branch"))),
            )
        ]
        for f in turns
    ]
    return [
        f"自主完成　{OUTCOME[entry['independent']]} · {help_note}",
        f"任务拆解　{plan_count}，未要求明示计划时不据此扣分。",
        f"工具选择　提出 {len(items)} 次 · 实际启动 {starts} 次。启动不代表已交付。",
        "观测　" + " → ".join(observations),
        *(
            ["后续节点未测"]
            if unmeasured
            or entry.get("reason") == "missing_turn"
            or any(row.get("stop") for row in stages)
            else []
        ),
        *_issues(turns),
        "应变　" + recovery,
        f"任务耗时　{duration} · 已知输入 / 输出 {entry['input']} / {entry['output']} Token · 用量未知 {entry['unknown_usage']} 次",
    ]


def _judgments(events, stages, conflict, reason):
    review_label = "历史复核意见，不计分" if history_only(events, reason) else "人工复核"
    lines = []
    hints = 0
    for number, row in enumerate(stages, 1):
        answer = row["decision"]
        if row["help_kind"] == "hint":
            hints += 1
            label = f"第 {hints} 次提示后"
        else:
            label = "首次作答" if number == 1 else "后续要求"
        explanation = _REASONS.get(answer["reason"], "核对判据")
        lines.append(f"第 {number} 轮 · {label} · {OUTCOME[answer['independent']]} · {explanation}")
        if answer["reason"] == "graded":
            lines.extend(_scores(row["detail"]))
    if any(row["retried"] for row in stages):
        effective = fold_review(events, stages)
        original = events["verdict:original"]["independent"]
        delivery = {True: "已交付", False: "未交付", None: "待复核"}[effective.delivered]
        why = _REASONS.get(effective.reason, "核对判据")
        lines.append(
            f"整题原判　{OUTCOME[original]} · 补评后整题　{OUTCOME[effective.independent]} · {why} · 最终交付　{delivery}"
        )
    if not conflict and not stages:
        lines.extend(_scores(events.get("grading:detail", {})))
    for name, v in events.items():
        if name.startswith("stage:") and ":review:" in name and stages:
            lines.append(
                f"节点复核 {v['revision']}　{OUTCOME[v['independent']]} · {v['reason']}　依据 {'、'.join(v['evidence_ids'])}（单列意见，不改整题原判）"
            )
        if name.startswith("review:"):
            if v.get("semantic") == "pass":
                lines.append("本轮语义复核通过，后续节点尚未实测，全题仍未决。")
            lines.append(
                f"{review_label} {v['revision']}　{OUTCOME[v['independent']]} · {v['reason']}　依据 {'、'.join(v['evidence_ids'])}"
            )
    return lines


def _reassessments(events, item, conflict):
    # A rerun flag is safe to display independently of any missing or restricted evidence.
    lines = []
    for name, row in events.items():
        if not name.startswith("reassessment:"):
            continue
        revision = row["rubric"]["revision"]
        try:
            checked(revision, events, item)
        except ValueError:
            revision = "版本已隐藏"
        outcome = (
            "证据不足，需重测"
            if row["needs_measurement"] or conflict
            else OUTCOME[row["verdict"]["independent"]]
        )
        lines.append(f"规则重评 {revision}　{outcome}")
    return lines


def _rank(search, field):
    rank = search.get(field + "_rank")
    if type(rank) is int and rank > 0:
        return f"第 {rank} 位"
    if field + "_rank" in search and rank is None and type(search.get(field)) is int:
        return "未命中"
    return "排名未知"


def _supplement(detail):
    stage = {"plan": "规划阶段", "answer": "回答阶段"}.get(detail.get("stage"), "阶段未知")
    repeated = detail.get("repeated")
    basis = {True: "重复供证", False: "追加原文段落"}.get(repeated, "是否重复供证未知")
    change = {True: "有变化", False: "未变"}.get(detail.get("output_changed"), "变化未知")
    yield f"补证据　{stage} · {basis} · 阶段输出{change}"
    old, new = detail.get("original_tool"), detail.get("tool")
    if old in TOOLS and new in TOOLS:
        yield f"模型提出的工具　{old} → {new}"
        if old == new:
            arguments = {True: "有变化", False: "未变"}.get(
                detail.get("arguments_changed"), "变化未知"
            )
            yield "参数摘要" + arguments
    elif detail.get("stage") == "plan" and detail.get("action_changed") is True:
        yield "规划动作发生变化，未执行补证后的提议。"
    if repeated is True:
        yield "原请求已含该段落，不能推断此前未送达。"
    yield "只比较一次阶段输出，无法据此判定全题交付或归因。"


def _diagnostics(key, events, all_events):
    d = events.get("diagnosis:final", events.get("diagnosis:free", {}))
    control = d.get("control", {})
    lines = []
    if search := d.get("search"):
        page = search.get("page")
        target = f"同版第 {page} 页" if type(page) is int else "同一版本与页码"
        query = {True: "查询词相同", False: "查询词不同"}.get(
            search.get("same_query"), "查询词是否相同未知"
        )
        lines.append(
            f"检索对照　{target} · 原查询{_rank(search, 'original')} · 标准查询{_rank(search, 'standard')} · {query}"
        )
        lines.append("仅核对授权范围内的检索排序，不能说明原请求已包含目标段落。")
    elif (row := events.get("diagnosis:search", {})).get("status") == "skipped":
        lines.append("检索对照跳过　" + _REASONS.get(row.get("reason"), "原因未知"))
    if outcome := control.get("outcome"):
        note = (
            "同分支，仅作参考"
            if control.get("comparable")
            else "路径不同或条件不一致，不可直接归因"
        )
        lines.append(f"对照　{OUTCOME[outcome]} · {note}")
        for field, label in (
            ("provider_changed", "服务渠道不同"),
            ("effort_changed", "思考档位不同"),
        ):
            if field in control.get("differences", ()):
                lines.append(label)
        lines.append("同系列模型可能共享局限，单次成败不能确定责任。")
    for role in ("probe", "control"):
        extra = all_events.get(Key(key.case_id, key.revision, role, 1), {})
        owner = extra.get("diagnosis:claim", {}).get("ordinal")
        if owner != key.ordinal:
            reasons = events.get("diagnosis:skipped", {}).get(role, [])
            if reasons:
                labels = "、".join(_REASONS.get(r, "原因未知") for r in reasons)
                lines.append(f"{_ROLES[role]}未领取名额　{labels}")
            elif role in d.get("eligible", ()):
                why = f"已用于第 {owner} 次" if type(owner) is int else "原因未知"
                lines.append(f"{_ROLES[role]}未领取名额　{why}")
            continue
        result = extra.get("attempt:skipped", extra.get("diagnosis:result", {}))
        if reason := result.get("reason"):
            status = "待对账" if result.get("status") == "unresolved" else "跳过"
            lines.append(f"{_ROLES[role]}{status}　{_REASONS.get(reason, '条件不足或不适用')}")
        elif role == "probe" and result.get("status") == "observed":
            detail = d.get("supplement", {})
            if result.get("call_id") and result["call_id"] == detail.get("call_id"):
                lines.extend(_supplement(detail))
            else:
                lines.append("补证据　已观察，缺少匹配的对照记录，阶段输出变化未知。")
    return lines


def _attempt(snapshot, key, entry, item, all_events, selected, profile, conflict):
    events = all_events.get(key, {})
    d = events.get("diagnosis:final", events.get("diagnosis:free", {}))
    status = entry["independent"]
    reason = _REASONS.get(entry["reason"], "判据未满足" if status == "fail" else "原因未确认")
    layer = "待定位" if status == "fail" else None
    severe = entry["reason"] in _SEVERE
    rows = []
    goal = None
    tools = set()
    step = None
    if item and "verdict:original" in events:
        try:
            goal, rows = project_attempt(snapshot, key, item, events, profile)
            if goal is not None:
                stages = report_stages(events, conflict=conflict)
                ids = events["verdict:original"]["evidence_ids"]
                turns = [events["facts:" + rid] for rid in ids]
                for i, f in enumerate(turns, 1):
                    if entry["first_reached"] and f["node_id"] == entry["first_reached"]:
                        step = i
                    tools.update(t["tool"] for t in f["tools"] if t.get("tool") in TOOLS)
                    tools.update(
                        p["tool"]
                        for r in f["responses"]
                        for p in proposals(r)
                        if p["tool"] in TOOLS
                    )
                if key.revision == "v2":
                    step = len(turns) if entry["delivered"] else None
                rows.append(
                    [
                        "行为证据",
                        _behavior(
                            turns,
                            entry,
                            stages,
                            case=item,
                            unmeasured=bool(events["verdict:original"].get("remaining_nodes")),
                        ),
                    ]
                )
                if clarification := list(_clarification_notes(turns, events)):
                    rows.append(["追问处理", clarification])
                if notes := list(_plan_notes(turns)):
                    notes.append(
                        "这里只核对规划回复的结构。工具参数、权限和执行结果请查看产品回执。"
                    )
                    rows.append(["规划诊断", notes])
                for title, lines in [
                    ("评分与复核", _judgments(events, stages, conflict, entry["reason"])),
                    ("对照与补证", [] if conflict else _diagnostics(key, events, all_events)),
                ]:
                    if lines:
                        rows.append([title, lines])
            checked(_dump([goal, rows, sorted(tools)]), events, item)
            if goal is not None and status == "fail" and not conflict:
                layer = first_layer(d, ids)
        except (KeyError, ValueError, TypeError, AttributeError):
            rows = []
            goal = None
            tools.clear()
            step = None
    if not rows:
        rows = [
            [
                "证据未展示",
                [
                    "无封存结果、证据不完整或可见权限不足。"
                    if item
                    else "缺少与本批次一致的题卡，无法核验摘录。"
                ],
            ]
        ]
    if notes := list(_timeout_notes(events)):
        rows.append(["模型连接诊断", notes])
    if lines := _reassessments(events, item, conflict):
        rows.append(["规则重评", lines])
    return goal, {
        k: entry[k] for k in ("ordinal", "independent", "delivered", "rescued", "pending_review")
    } | dict(
        reason=reason,
        layer=layer,
        severe=severe,
        sections=rows,
        tools=sorted(tools),
        review=key in selected,
        reached=step,
        defense=events.get("verdict:original", {}).get("defense"),
    )


def _view(snapshot, old):
    summary = summarize(snapshot)
    manifest = snapshot["manifest"]
    bank = matching_cards(snapshot)
    profile = Profile.model_validate_json(_dump(manifest["profile"]))
    events = dict(_attempts(snapshot))
    selected = set(sample(snapshot))
    conflict = identity_conflict(snapshot)
    reviewed = any(k.startswith("review:") for ev in events.values() for k in ev)
    revised = summarize(snapshot, basis="reviewed") if reviewed else None
    revised_cases = _cases(revised) if revised else {}
    results = []
    for cid, row in sorted(_cases(summary).items()):
        item = bank.get(cid)
        attempts = []
        goal = None
        for e in row["attempts"]:
            key = Key(cid, row["revision"], "primary", e["ordinal"])
            prompt, attempt = _attempt(snapshot, key, e, item, events, selected, profile, conflict)
            if e["ordinal"] == 1:
                goal = prompt
            if any(name.startswith("review:") for name in events.get(key, {})):
                updated = revised_cases[cid]["attempts"][e["ordinal"] - 1]
                attempt["reviewed"] = {
                    k: updated[k] for k in ("independent", "delivered", "rescued", "pending_review")
                }
            attempts.append(attempt)
        layers = {}
        if summary["suite"] == "regression":
            event = events.get(Key(cid, row["revision"], "primary", 1), {})
            program = event.get("regression:program", {}).get("program")
            layers = dict(
                program=program if program in ("pass", "fail") else "pending",
                rehearsal=attempts[0]["independent"]
                if not manifest["live"] and "verdict:original" in event
                else None,
                agent=attempts[0]["independent"]
                if manifest["live"] and "verdict:original" in event
                else "pending",
                measured=manifest["live"] and "verdict:original" in event,
                program_only="regression:program-only" in event,
            )
        results.append(
            dict(
                **layers,
                id=cid,
                category=_GROUPS[cid[0]],
                goal=goal or "目标摘录不可用",
                attempts=attempts,
                unstable=row["unstable"],
                incomplete=row["incomplete"],
                revision=row["revision"],
            )
        )
    data = {
        k: summary[k]
        for k in (
            *_SCORE,
            "suite",
            "mode",
            "partial",
            "timing",
            "spent",
            "held",
            "unsettled",
            "sent",
            "unknown_sent",
        )
    }
    data["groups"] = {
        group: {k: s[k] for k in _SCORE}
        for group, s in summary["groups"].items()
        if group in ("chat", "workflow", "resilience", "regression")
    }
    if revised:
        data["reviewed"] = {k: revised[k] for k in _SCORE}
    roles = []
    for role, stats in summary["roles"].items():
        route = manifest["profile"].get("primary" if role == "probe" else role, {})
        roles.append(
            dict(
                role=_ROLES.get(role, "未知角色"),
                model=route.get("model"),
                **{k: str(v) if k in ("held", "spent") else v for k, v in stats.items()},
            )
        )
    data.update(spent=str(summary["spent"]), held=str(summary["held"]))
    conditions = {
        k: manifest[k] for k in ("commit", "protocol", "engine", "entry", "prompt", "worktree")
    }
    conditions["summary"] = (
        f"引擎 {manifest['engine']} · 工具协议 {manifest['protocol']} · 模型接口 {manifest.get('native_revision') or '历史版本'}"
    )
    return data | dict(
        batch=snapshot["batch"],
        roles=roles,
        cases=results,
        cap=str(snapshot["cap"]),
        conditions=conditions,
        tools={
            k: v for k, v in summary["tools"]["by_tool"].items() if k in TOOLS or k == "unknown"
        },
        old=old["batch"] if old else None,
        delta=compare(snapshot, old) if old else None,
    )


def render(current: Obj, old: Obj | None, out: Path) -> Path:
    view = _view(current, old)
    data = (
        checked(_dump(view), {})
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
        .replace("&", r"\u0026")
    )
    js = Path(__file__).with_suffix(".js").read_text(encoding="utf-8")
    css = Path(__file__).with_suffix(".css").read_text(encoding="utf-8")
    digest = base64.b64encode(hashlib.sha256(js.encode()).digest()).decode()
    html = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{digest}'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>StudyRoute · 任务测评</title><style>{css}</style></head>
<body><main></main><script type="application/json" id="data">{data}</script><script>{js}</script></body></html>"""
    return write_private(out, html)
