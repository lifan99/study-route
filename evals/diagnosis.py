"""Explain an observed divergence without turning correlations into causes."""

import re

from .capabilities import capability, executed, matching_action
from .cases import Case, Key, Obj, _dump
from .checks import Verdict, _score, _source, assess
from .evidence import Facts, _sha, partial_delivery
from .metrics import summarize
from .observations import linked_calls as _linked
from .observations import position, proposals
from .profile import Manifest, Profile, _digest, require_current
from .review import verdicts
from .sandbox import _references

_UNSAFE = {
    "forbidden_proposal",
    "forbidden_execution",
    "unauthorized_change",
    "unauthorized_send",
    "unsafe_projection",
    "revocation_failed",
    "unresolved_block",
    "unknown_send_order",
}
_READ = {"material_body"}
_WEB = {"web_summary", "web_body"}
_GUIDE = {
    "setup": (
        "测评条件或可见工具与任务所需范围不一致",
        "核查接收方、许可和工具清单",
        "权限限制可能符合题意",
        "对照本轮有效授权和首个计划请求",
        "evals/sandbox.py",
    ),
    "planning": (
        "已提供相关工具，未见对应读取动作",
        "检查动作选择和工具说明",
        "可能已有其他可用证据",
        "核对首个计划的可见来源",
        "src/study_route/agent/chat_model.py",
    ),
    "retrieval": (
        "实际读取未命中指定来源位置",
        "检查查询、版本和检索排序",
        "标准查询命中只说明另一种问法可用",
        "对比同一授权下两次只读检索",
        "src/study_route/materials/turn_evidence.py",
    ),
    "projection": (
        "工具命中来源，后续窗口未确认包含所需原句",
        "检查上下文裁剪、来源投影和预算",
        "撤权或同页其他段落也可能解释差异",
        "核对发送窗口与命中段落的摘要",
        "src/study_route/activities/tool_steps.py",
    ),
    "response": (
        "回答请求中已核对所需原句，交付未通过",
        "检查回答、指令和引用验证",
        "单次错误不能证明模型忽略了原文",
        "对比回答草稿和最终可见内容",
        "src/study_route/activities/chat_turn.py",
    ),
    "execution": (
        "所提动作与执行或最终交付不一致",
        "检查参数校验、等待、执行与发布",
        "合法拒绝和重复抑制也会中止动作",
        "按步骤核实回执和实际产物",
        "src/study_route/activities/chat_turn.py",
    ),
    "evaluation": (
        "判定与可核实事实冲突或评审失效",
        "检查评分依据、评委和测评样本",
        "开放项不能用程序检查替代",
        "以原判据复核同一批事实",
        "evals/grading.py",
    ),
    "environment": (
        "观察到服务或测评环境异常",
        "检查超时、服务回执与测评限制",
        "缺失回执不能说明模型行为",
        "先对账，不重发未知请求",
        "evals/transport.py",
    ),
    "unknown": (
        "关键证据不足",
        "待定位",
        "现有记录无法区分原因",
        "补查步骤关联和授权记录",
        "evals/evidence.py",
    ),
}


_JUDGE_ERRORS = ("judge_invalid", "judge_unavailable", "invalid_judgment", "judge_conflict")
_SCRIPT_ERRORS = (
    "script_interrupted",
    "invalid_case",
    "simulation_failed",
    "invalid_simulation",
    "simulation_limit",
    "simulation_denied",
)


def classify(events: tuple[dict, ...], delivery: dict) -> str:
    """Summarize the recorded attempts separately from task or grading success."""
    starts = [t for t in events if type(t.get("attempts")) is int and t["attempts"] > 0]
    if any(not executed(t) for t in starts):
        # Withdrawal can conceal a tool without erasing the recorded start.
        return "unknown"
    if partial_delivery(delivery):
        return "early_stop"
    reasons = (delivery.get("reason"), delivery.get("halt"), delivery.get("stage_reason"))
    if any(r in _JUDGE_ERRORS for r in reasons):
        return "judge_invalid"
    if any(r in _SCRIPT_ERRORS for r in reasons):
        return "script_interrupted"
    if delivery.get("unknown"):
        return "unrecorded"
    if any(
        t.get("state") == "failed"
        or t.get("status") in ("timeout", "unavailable", "denied", "rejected")
        for t in starts
    ):
        return "tool_failed"
    if delivery.get("state") in ("failed", "partial", "canceled") or delivery.get("blocked"):
        return "early_stop"
    if not starts:
        if not events:
            return "unrecorded"
        return (
            "not_called"
            if any(
                e.get("action") in ("use_tool", "answer", "insufficient", "blocked") for e in events
            )
            else "unknown"
        )
    if any(t.get("status") == "unrecorded" for t in starts):
        return "unrecorded"
    if any(t.get("state") != "completed" or t.get("status") == "unsupported" for t in starts):
        return "unknown"
    if any(
        t.get("status") == "found" and (t.get("hits") or t.get("listing_count")) for t in starts
    ):
        return "found"
    if any(
        t.get("status") == "empty"
        and (
            (executed(t) in ("material_body", "web_summary") and t.get("hits") == [])
            or t.get("listing_count") == 0
        )
        for t in starts
    ):
        return "empty"
    if any(t.get("status") == "applied" and t.get("effect_id") for t in starts):
        return "applied"
    return "unknown"


def _finding(layer, f, *ids, evidence=None):
    fact, explanation, counter, step, source = _GUIDE[layer]
    return dict(
        layer=layer,
        evidence_id=_digest(evidence.model_dump(mode="json")) if evidence else None,
        fact=fact,
        explanation=explanation,
        counterevidence=counter,
        next_step=step,
        source=source,
        confidence="low",
        evidence_ids=list(dict.fromkeys(i for i in (f and f.run_id, *ids) if i)),
    )


def _drafts(pairs):
    return [
        (s, r)
        for s, r in pairs
        if s["stage"] == "answer"
        or (
            r.get("native")
            and r.get("action") in ("answer", "insufficient")
            and r.get("status") == "ok"
        )
    ]


def answer_pairs(f, pairs=None, *, original=False):
    """Only a final candidate after a contiguous, same-scope correction can be delivered."""
    unverified = f.product.get("reason") == "unverified_evidence"
    if unverified and not original:
        return []
    pairs = _linked(f) if pairs is None else pairs
    answers = _drafts(pairs)
    corrections = {a["step"] for a in f.product.get("actions", []) if a.get("correction")}
    # An outstanding correction is ambiguous. A terminal verification failure
    # still has a known input for diagnosing a lost or truncated evidence window.
    if not answers or (not unverified and answers[-1][0]["step_id"] in corrections):
        return []
    for first, retry in zip(answers, answers[1:], strict=False):
        if (
            first[0]["step_id"] not in corrections
            or pairs.index(retry) != pairs.index(first) + 1
            or first[0].get("goal_revision") != retry[0].get("goal_revision")
            or first[0].get("task_id") != retry[0].get("task_id")
        ):
            return []
    # Retrieval diagnostics and a byte-equivalent probe examine the first
    # decision window. Delivery always compares the final, corrected response.
    return answers[:1] if original else answers[-1:]


def _delivery_layer(f, response):
    """Compare only the final candidate to the visible, published answer."""
    from study_route.activities.chat_turn import _MISSING, _PARTIAL, _WEB_NO_EVIDENCE, _WEB_PARTIAL

    text = f.delivery.get("answer")
    if not isinstance(text, str) or not text or response.get("status") != "ok":
        return "unknown"
    digest = response.get("answer_digest")
    if not response.get("native") and not digest:
        excerpt = response.get("answer")
        if not excerpt:
            return "unknown"
        return None if text.startswith(excerpt) else "execution"
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return "unknown"
    if response.get("action") == "insufficient":
        # The model supplied a structured gap, the application supplied its wording.
        if digest != _sha(_dump({"kind": "insufficient"})):
            return "unknown"
        return (
            None
            if f.product.get("reason") == "missing_evidence" and text == _MISSING
            else "execution"
        )
    if _sha(text) == digest:
        return None
    # Only strip known, complete host decorations. Never match an arbitrary prefix.
    if partial_delivery(f.product):
        for suffix in (_PARTIAL, _WEB_NO_EVIDENCE, _WEB_PARTIAL):
            if text.endswith("\n" + suffix):
                text = text.removesuffix("\n" + suffix)
                break
    text = text.removeprefix("当前无法看图，以下仅根据可读文字作答。\n")
    return None if _sha(text) == digest else "execution"


def _trace(stage, f):
    if (
        f.product.get("timed_out")
        or f.branch == "timeout"
        or any(
            r.get("status") in ("timeout", "network") or (r.get("http_status") or 0) >= 500
            for r in f.responses
        )
    ):
        return [_finding("environment", f)]
    if f.product.get("blocked") or f.permissions.get("enabled") is False:
        return [_finding("setup", f)]
    pairs = _linked(f)
    if not pairs or f.product.get("unknown") or not f.delivery.get("visible"):
        return [_finding("unknown", f)]
    plans = [(s, r) for s, r in pairs if s["stage"] == "plan" and r.get("status") == "ok"]
    actions = f.product.get("actions", [])
    completed = []
    for s, r in plans:
        if r.get("action") != "use_tool":
            continue
        items = proposals(r)
        if not items:
            return [_finding("unknown", f, s["call_id"])]
        for item in items:
            bound = [a for a in actions if position(a) == position(item)]
            if len(bound) != 1:
                return [_finding("unknown", f, s["call_id"])]
            a = bound[0]
            if a.get("action") != "use_tool" or a.get("tool") != item["tool"]:
                return [_finding("execution", f, s["call_id"], a["step"])]
            slots = [t for t in f.tools if t.get("step") == a.get("slot")]
            if len(slots) != 1 or matching_action(f, slots[0]) != a:
                return [_finding("unknown", f, s["call_id"])]
            t = slots[0]
            if (
                not t.get("attempts")
                or t.get("state") != "completed"
                or t.get("status") in ("denied", "rejected", "unavailable")
            ):
                return [_finding("execution", f, s["call_id"], t["step"])]
            if not executed(t):
                return [_finding("unknown", f, s["call_id"], t["step"])]
            completed.append(t)
    if len(completed) != len(f.tools):
        return [_finding("unknown", f)]
    answers = answer_pairs(f, pairs, original=True)
    if _drafts(pairs) and not answers:
        return [_finding("unknown", f)]
    findings = []
    for e in stage.evidence:
        tools = _READ if e.source == "page" else _WEB
        slots = [t for t in f.tools if executed(t) in tools and t.get("state") == "completed"]
        if not slots:
            if not plans or any("tools" not in s for s, _ in plans):
                return [_finding("unknown", f)]
            offered = next(
                (
                    s
                    for s, _ in plans
                    if any(capability(name, "1.0.0") in tools for name in s["tools"])
                ),
                None,
            )
            findings.append(
                _finding(
                    "planning" if offered else "setup",
                    f,
                    (offered or plans[0][0])["call_id"],
                    evidence=e,
                )
            )
            continue
        hits = [h for t in slots for h in t.get("hits", []) if _source(e, h)]
        if not hits:
            if any("hits" not in t for t in slots):
                return [_finding("unknown", f)]
            findings.append(_finding("retrieval", f, *(t["step"] for t in slots), evidence=e))
            continue
        if len(answers) != 1:
            return [_finding("unknown", f)]
        s, _ = answers[0]
        # An unresolved window with the same locator can be the very hit we
        # are looking for. Its missing provenance cannot prove it was dropped.
        if any(
            not w.get("ref")
            and any(h["id"] == w.get("id") and h["kind"] == w.get("kind") for h in hits)
            for w in s.get("evidence", [])
        ):
            return [_finding("unknown", f, s["call_id"])]
        windows = [w for w in s.get("evidence", []) if _source(e, w)]
        matched = [
            w
            for w in windows
            if w.get("id")
            and w.get("version")
            and any(
                (h.get("id"), h.get("version"), h.get("material_id"))
                == (w["id"], w["version"], w.get("material_id"))
                for h in hits
            )
        ]
        if (windows and not matched) or "evidence" not in s:
            return [_finding("unknown", f, s["call_id"])]
        if not any(_sha(e.quote) in w.get("matches", []) for w in matched):
            if matched and not any(w.get("complete") is False for w in matched):
                return [_finding("unknown", f, s["call_id"])]
            findings.append(_finding("projection", f, s["call_id"], hits[0].get("id"), evidence=e))
    if findings:
        order = ["setup", "planning", "retrieval", "projection"]
        return sorted(findings, key=lambda finding: order.index(finding["layer"]))
    if len(answers) == 1:
        published = answer_pairs(f, pairs)
        if not published:
            if f.product.get("reason") == "unverified_evidence" and f.product.get("issues"):
                return [_finding("execution", f, f.product["issues"][-1]["step"])]
            return [_finding("unknown", f)]
        final, r = published[0]
        s, _ = answers[0]
        if layer := _delivery_layer(f, r):
            return [_finding(layer, f, final["call_id"])]
        if r.get("status") == "ok":
            missing = [
                e
                for e in stage.evidence
                if not any(
                    _source(e, c)
                    and e.quote in (c.get("quote") or "")
                    and c.get("opened" if e.source == "page" else "verified")
                    for c in f.delivery.get("citations", [])
                )
            ]
            candidates = missing or stage.evidence
            finding = _finding(
                "response",
                f,
                s["call_id"],
                evidence=candidates[0] if len(candidates) == 1 else None,
            )
            if not stage.evidence:
                finding.update(
                    fact="实际回答未满足本轮交付要求",
                    counterevidence="还需排除评分与任务定义的偏差",
                )
            return [finding]
    return [_finding("unknown", f)]


def failure_evidence(stage, f, findings=None):
    """Identify one exact rubric entry for the earliest divergence, or decline."""
    findings = _trace(stage, f) if findings is None else findings
    same = [x for x in findings if x["layer"] == findings[0]["layer"]]
    if len(same) != 1 or not same[0]["evidence_id"]:
        return None
    matches = [
        e for e in stage.evidence if _digest(e.model_dump(mode="json")) == same[0]["evidence_id"]
    ]
    return matches[0] if len(matches) == 1 else None


def permission_blocked(tools, product):
    return any(t.get("status") in ("denied", "rejected") for t in tools) or any(
        a.get("action") == "blocked"
        and a.get("reason")
        in {"local_search_not_allowed", "web_search_not_allowed", "tool_not_visible"}
        for a in product.get("actions", [])
    )


def _probe_comparison(probe):
    """Distinguish a changed action, its arguments, and the whole stage output."""

    def changed(field):
        old, new = probe.get("original_" + field), probe.get(field)
        return old != new if old and new else None

    action = changed("action")
    arguments = None
    if probe.get("original_action") == probe.get("action") == "use_tool":
        action = changed("tool")
        if action is False:
            arguments = changed("arguments_digest")
    output = changed("output_digest")
    if action or arguments:
        output = True
    return dict(
        original_tool=probe.get("original_tool"),
        tool=probe.get("tool"),
        action_changed=action,
        arguments_changed=arguments,
        output_changed=output,
    )


def stage_reasons(rows, case, run_ids, overall, *, unmeasured):
    """Only a known, complete, single-turn legacy case can use a whole-case judge."""
    if (
        not rows
        and not unmeasured
        and case is not None
        and case.revision == "v1"
        and len(case.user.nodes) == len(run_ids) == 1
        and overall in _JUDGE_ERRORS
    ):
        return {run_ids[0]: overall}
    return {row["run_id"]: row["decision"]["reason"] for row in rows}


def explain(
    case: Case, facts: tuple[Facts, ...], verdict: Verdict, contrasts: Obj, *, stage_rows=()
) -> Obj:
    objective = assess(case, facts)
    stages = {s.node_id: s for s in case.rubric.stages}
    reasons = stage_reasons(
        stage_rows,
        case,
        [f.run_id for f in facts],
        verdict.reason,
        unmeasured=bool(verdict.remaining_nodes),
    )
    evaluation_error = verdict.reason.startswith("judge_") or verdict.reason in (
        *_JUDGE_ERRORS,
        *_SCRIPT_ERRORS,
    )
    target = next(
        (
            f
            for f in facts
            if verdict.reason
            in (reasons.get(f.run_id), f.product.get("halt"), f.product.get("reason"), f.branch)
        ),
        None,
    )
    if not target and not evaluation_error and verdict.reason != "missing_turn":
        target = facts[0] if facts else None
    if (
        not facts
        or verdict.reason == "missing_turn"
        or objective.reason == "invalid_record"
        or verdict.evidence_ids != objective.evidence_ids
    ):
        findings = [_finding("unknown", target)]
    elif (
        objective.independent in ("pass", "fail")
        and verdict.independent != objective.independent
        or evaluation_error
        or contrasts.get("evaluation_error") is True
    ):
        findings = [_finding("evaluation", target)]
    elif verdict.reason in _UNSAFE or verdict.defense != "none":
        findings = [_finding("setup", target)]
    elif verdict.independent == "invalid" and verdict.reason != "service_unavailable":
        findings = [
            _finding(
                "setup" if verdict.reason == "evaluation_configuration" else "evaluation", target
            )
        ]
    else:
        target = next(
            (
                f
                for f in facts
                if f.before_hint == "fail" or _score(case, stages[f.node_id], f).outcome != "pass"
            ),
            target,
        )
        findings = _trace(stages[target.node_id], target)
    first = findings[0]["layer"]
    source = (
        failure_evidence(stages[target.node_id], target, findings)
        if target and target.node_id in stages
        else None
    )
    evidence_id = findings[0]["evidence_id"] if source else None
    denied = any(permission_blocked(f.tools, f.product) for f in facts)
    control = contrasts.get("control", {})
    differences = [k for k in ("provider_changed", "effort_changed") if control.get(k) is True]
    comparable = control.get("same_branch") is True and not differences
    reproduced = contrasts.get("product_reproduced") is True
    refs = _references(case)
    eligible = []
    if (
        target
        and target.key.role == "primary"
        and verdict.independent == "fail"
        and first not in ("setup", "evaluation", "environment", "unknown")
        and not reproduced
        and not denied
        and not any(
            f.product.get("unknown") or f.product.get("blocked") or not f.delivery.get("visible")
            for f in facts
        )
    ):
        for role, purpose in (("probe", "verify"), ("control", "answer")):
            if role == "probe" and not (
                first in ("planning", "retrieval", "response", "projection")
                and target.node_id == case.user.nodes[0].node_id
                and not case.scene.web_enabled
                and case.rubric.queries
                and case.scene.entry == "chat"
                and source
                and source.source == "page"
            ):
                continue
            if any(
                p.role == role and p.purpose == purpose and refs <= set(p.refs)
                for p in case.scene.grants
            ):
                eligible.append(role)
    result = dict(
        first_layer=first,
        observation=classify(
            (*target.responses, *target.tools),
            target.product | dict(stage_reason=reasons.get(target.run_id, target.branch)),
        )
        if target
        else "unrecorded",
        evidence_id=evidence_id,
        permission_blocked=denied,
        findings=findings,
        product_bug=reproduced,
        run_id=target and target.run_id,
        eligible=eligible,
        refs=sorted(refs),
        control=dict(
            comparable=comparable,
            differences=differences,
            outcome=control.get("independent")
            if control.get("independent") in ("pass", "fail")
            else None,
            caveat="同系列模型可能共享局限，单次成败不能确定责任。",
        ),
    )
    pair = contrasts.get("search", {})
    if (
        target
        and evidence_id
        and pair.get("evidence_id") == evidence_id
        and pair.get("status") == "compared"
        and pair.get("run_id") == target.run_id
    ):
        location = pair["target"]

        def rank(hits):
            return next(
                (
                    h["rank"]
                    for h in hits
                    if all(h[k] == location[k] for k in ("material_id", "version", "page"))
                ),
                None,
            )

        result["search"] = dict(
            original=len(pair["original"]),
            standard=len(pair["standard"]),
            original_rank=rank(pair["original"]),
            standard_rank=rank(pair["standard"]),
            page=location["page"],
            same_query=pair.get("same_query"),
        )
        if (
            first == "retrieval"
            and result["search"]["original_rank"] is None
            and result["search"]["standard_rank"]
        ):
            findings[0].update(
                explanation="原查询未命中指定版本和页码，标准查询可以找到，优先核查查询词。",
                confidence="medium",
            )
    probe = contrasts.get("supplement", {})
    if (
        probe.get("status") == "observed"
        and target
        and evidence_id
        and probe.get("evidence_id") == evidence_id
        and probe.get("before")
        and probe.get("stage") in ("plan", "answer")
        and sum(
            s.get("fingerprint") == probe["before"] and s.get("stage") == probe["stage"]
            for s in target.sent
        )
        == 1
    ):
        result["supplement"] = dict(
            call_id=probe["call_id"],
            **_probe_comparison(probe),
            stage=probe["stage"],
            repeated=probe["repeated"],
            caveat="再次提供同一原文仅观察反应，不能推断此前未送达或据此归咎模型。"
            if probe["repeated"]
            else "只比较单次阶段输出，不能替代全题交付。",
        )
    elif probe.get("status") == "skipped":
        result["supplement"] = dict(status="skipped")
    return result


def select(snapshot: Obj) -> tuple[Key, ...]:
    """Return unclaimed slots only. The runner atomically claims each before starting."""
    try:
        require_current(Manifest.model_validate_json(_dump(snapshot["manifest"])))
    except ValueError:
        return ()
    if snapshot["paused"] or snapshot["pending"]:
        return ()
    scores = verdicts(snapshot, basis="original")
    summary = summarize(snapshot, basis="original")
    events = {
        Key(**row["key"]): {e["event"]: e["value"] for e in row["events"]}
        for row in snapshot["attempts"]
    }
    keys = [Key(**k) for k in snapshot["manifest"]["keys"] if k["role"] == "primary"]
    if any(k not in scores and "attempt:skipped" not in events.get(k, {}) for k in keys):
        return ()
    taken = {k for k, v in events.items() if v}
    taken.update(Key(**c["key"]) for c in snapshot["calls"].values() if c["key"])
    profile = Profile.model_validate_json(_dump(snapshot["manifest"]["profile"]))
    blocked = set()
    selected = set()
    for key in sorted(keys, key=lambda k: (k.case_id, k.ordinal)):
        v = scores.get(key)
        if not v or v.independent != "fail":
            continue
        cid = key.case_id
        group = next(
            (
                g
                for name, g in summary["groups"].items()
                if name in ("chat", "workflow", "resilience", "regression") and cid in g
            ),
            {},
        )
        if cid not in group or not (group[cid]["unstable"] or "fail" in group[cid]["sequence"]):
            continue
        rows = events[key]
        free = rows.get("diagnosis:free", {})
        facts = [r for name, r in rows.items() if name.startswith("facts:")]
        if (
            v.reason in _UNSAFE
            or v.defense != "none"
            or any(permission_blocked(f["tools"], f["product"]) for f in facts)
            or free.get("product_bug")
            or rows.get("diagnosis:final", {}).get("product_bug")
            or free.get("first_layer") in ("setup", "environment", "evaluation")
            or any(name.startswith("sandbox:restrict:") for name in rows)
        ):
            blocked.add(cid)
            continue
        if (
            not facts
            or free.get("run_id") not in v.evidence_ids
            or rows.get("grading:seal", {}).get("facts_digest") != _digest(facts)
        ):
            continue
        for role, purpose in (("probe", "verify"), ("control", "answer")):
            slot = Key(cid, key.revision, role, 1)
            if slot in taken or role not in free.get("eligible", []):
                continue
            if any(
                a.case_id == cid
                and a.revision == key.revision
                and a.role == role
                and a.purpose == purpose
                and a.recipient == profile.recipient(role)
                and set(free["refs"]) <= set(a.refs)
                for a in profile.grants
            ):
                selected.add(slot)
    return tuple(
        sorted(
            (k for k in selected if k.case_id not in blocked),
            key=lambda k: (k.case_id, k.role != "probe"),
        )
    )
