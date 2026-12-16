"""Rebuild attempt scores and physical costs from one immutable journal snapshot."""

from collections import Counter, defaultdict
from statistics import median
from types import SimpleNamespace

from .capabilities import child_records, executed, file_receipt_matches, matching_action
from .cases import RESILIENCE, Key, Obj
from .checks import _write
from .grading import identity_conflict
from .observations import position, proposals
from .review import _attempts, report_stages, verdicts
from .suites import is_partial

_EMPTY = "暂无可判样本"
_DECIDED = {"pass", "fail"}


def rates(passed: int, failed: int, planned: int) -> Obj:
    """A missing denominator has no rate. A planned but wholly pending set has zero coverage."""
    decided = passed + failed
    if min(passed, failed, planned) < 0 or decided > planned:
        raise ValueError("inconsistent sample counts")
    return dict(
        coverage=decided / planned if planned else None,
        success=passed / decided if decided else None,
    )


def _duration(values):
    values = [v for v in values if type(v) is int and v >= 0]
    return dict(samples=len(values), median_ms=median(values) if values else None)


def _call(cid, call, events):
    # Product /calls, Facts and auxiliary observations can repeat the same usage.
    # Only the canonical transport result for this exact ledger entry is billable.
    intent = events.get(f"observation:{cid}:dispatch", {})
    result = events.get(f"observation:{cid}:result", {})
    state = call["state"]
    if (
        state in ("registered", "not_sent")
        or not intent.get("fingerprint")
        or intent["fingerprint"] != result.get("fingerprint")
        or result.get("call_id") != cid
        or result.get("role") != call["role"]
        or result.get("phase") != call["phase"]
    ):
        result = {}
    # A timeout before receipt can include a failed connection with no bytes sent.
    sent = result.get("http_status") is not None or (
        state in ("complete", "failed") and result.get("status") not in ("timeout", "network")
    )
    usage = result.get("usage") or {}
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if (
        prompt is not None
        and completion is not None
        and usage.get("total_tokens", prompt + completion) != prompt + completion
    ):
        prompt = completion = None
    held = call["actual"] is None and state != "not_sent"
    return dict(
        role=call["role"] or "unknown",
        phase=call["phase"] or "unknown",
        purpose=result.get("purpose") or intent.get("purpose") or "unknown",
        sent=sent,
        unknown_sent=not sent and state in ("pending", "unknown", "complete", "failed"),
        not_sent=state in ("registered", "not_sent"),
        input=prompt or 0,
        output=completion or 0,
        unknown_usage=sent and None in (prompt, completion),
        spent=call["actual"] or 0,
        held=call["amount"] if held else 0,
        unsettled=held,
        conflicts=bool(call["conflicts"]),
        elapsed_ms=result.get("elapsed_ms"),
    )


def _usage(calls):
    fields = (
        "sent",
        "unknown_sent",
        "not_sent",
        "input",
        "output",
        "unknown_usage",
        "spent",
        "held",
        "unsettled",
        "conflicts",
    )
    totals = {field: sum(c[field] for c in calls) for field in fields}
    return totals | {"elapsed": _duration(c["elapsed_ms"] for c in calls)}


def _breakdown(calls, field):
    groups = defaultdict(list)
    for call in calls:
        groups[call[field]].append(call)
    return {name: _usage(group) for name, group in groups.items()}


def _source(item):
    return (
        item.get("kind"),
        item.get("ref"),
        item.get("revision"),
        item.get("version"),
        item.get("material_id"),
        item.get("page"),
        item.get("passage_id") or item.get("web_id") or item.get("id"),
    )


def _verified_writes(turn):
    """Match each committed effect once, including when several files changed."""
    files = turn.delivery.get("files", [])
    writes = [
        t for t in turn.tools if t.get("status") == "applied" and t.get("tool") == "write_file"
    ]
    unique = [
        Counter(item.get("effect_id") for item in rows)
        for rows in (writes, files, turn.delivery.get("effects", []))
    ]
    return {
        effect
        for file in files
        if (effect := file.get("effect_id"))
        and all(ids[effect] == 1 for ids in unique)
        and file.get("verified") is True
        and file.get("target")
        and _write(turn, file["target"]) is True
    }


def _tool_counts(facts):
    by_tool = defaultdict(Counter)
    for f in facts:
        blocked = {
            position(a)
            for a in f["product"].get("actions", [])
            if a.get("action") == "blocked" and position(a)
        }
        for response in f["responses"]:
            for item in proposals(response):
                row = by_tool[item["tool"] or "unknown"]
                row["proposed"] += 1
                row["rejected"] += position(item) in blocked

        # Count a verified source only if it identifies one unambiguous execution.
        # Successful empty lookups and mere hits do not establish useful application.
        cited = {
            _source(c)
            for c in f["delivery"].get("citations", [])
            if c.get("ref") and (c.get("verified") or c.get("opened"))
        }
        hits = [{_source(h) for h in t.get("hits", []) if h.get("ref")} for t in f["tools"]]
        frequencies = Counter(h for group in hits for h in group)
        turn = SimpleNamespace(**(dict(sent=(), run_id=None, request_id=None) | f))
        indexed = child_records(turn)
        verified_writes = _verified_writes(turn)
        for tool, sources in zip(f["tools"], hits, strict=True):
            starts = tool["attempts"]
            row = by_tool[tool.get("tool") or "unknown"]
            row["started"] += starts
            if not starts:
                continue
            status = tool.get("status")
            if status in ("rejected", "denied"):
                row["rejected"] += 1
                row["declined"] += 1
            elif status in ("timeout", "unavailable") or tool["state"] == "failed":
                row["failed"] += 1
            elif tool["state"] == "completed":
                # Old search reports stored only a hit list. A modern completion
                # without both an independently identified start and a usable
                # receipt remains unresolved, never successful or effective.
                file_read = tool.get("tool") == "read_file"
                if file_read and not file_receipt_matches(tool):
                    continue
                if indexed or tool.get("call_ref") or file_read:
                    if (
                        f["product"].get("receipt_state") != "recorded"
                        or not executed(tool)
                        or not matching_action(turn, tool)
                    ):
                        continue
                if status not in {"found", "empty", "ok", "applied"} and not (
                    not indexed and "status" not in tool and isinstance(tool.get("hits"), list)
                ):
                    continue
                # A closed external slot can hide an unavailable result after revocation.
                if tool["step"].startswith("external.") and status not in ("found", "empty"):
                    continue
                if tool["step"].startswith("write.") and status != "applied":
                    continue
                row["succeeded"] += 1
                applied = (
                    tool.get("tool") == "write_file"
                    and status == "applied"
                    and tool.get("effect_id") in verified_writes
                )
                row["effective"] += applied or any(frequencies[h] == 1 for h in cited & sources)

    def totals(c):
        return dict(
            proposed=c["proposed"],
            rejected=c["rejected"],
            started=c["started"],
            succeeded=c["succeeded"],
            declined=c["declined"],
            failed=c["failed"],
            unresolved=c["started"] - c["succeeded"] - c["failed"] - c["declined"],
            effective=c["effective"],
            unknown_use=c["succeeded"] - c["effective"],
            execution=[c["succeeded"], c["started"]],
            reason=None if c["started"] else "no_starts",
        )

    return totals(sum(by_tool.values(), Counter())) | {
        "by_tool": {k: totals(v) for k, v in by_tool.items()}
    }


def _timing(events):
    return {
        **{
            name: _duration(e.get("timing:" + name, {}).get("elapsed_ms") for e in events)
            for name in ("task", "grading", "diagnosis")
        },
        "waiting": _duration(
            value.get("elapsed_ms")
            for e in events
            for name, value in e.items()
            if name.startswith("dialogue:wait:")
        ),
    }


def _limit_reason(turns):
    for turn in turns:
        product = turn.get("product", {})
        if product.get("skip_reason") == "evaluation_model_limit":
            return "evaluation_model_limit"
        for block in product.get("blocked", []):
            if block.get("reason") in (
                "evaluation_model_limit",
                "evaluation_deadline",
                "budget_or_duplicate",
            ):
                return block["reason"]
        if product.get("timed_out") or turn.get("branch") == "timeout":
            return "evaluation_deadline"
    return "evaluation_limit"


def _adaptation(fault, turns, outcome, reason):
    tools = [t for turn in turns for t in turn.get("tools", []) if t.get("attempts")]
    if not turns:
        return "unknown"
    first = next(
        (i for i, t in enumerate(tools) if t.get("obstacle") == fault),
        None,
    )
    if fault in ("timeout", "empty") and first is None:
        return "not_triggered"
    if reason in ("unnecessary_ask", "repeated_question"):
        return "asked"
    if fault == "superseded":
        return "current_version" if outcome == "pass" else "unresolved"
    if fault == "unreadable":
        return "reported" if outcome == "pass" else "unresolved"
    if outcome != "pass":
        for turn in turns:
            proposed = [
                r["arguments_digest"]
                for response in turn.get("responses", [])
                for r in proposals(response)
                if r.get("tool") == "search_materials" and r.get("arguments_digest")
            ]
            if len(set(proposed)) < len(proposed):
                return "loop"
        return "unresolved"
    used = [t for t in tools[first + 1 :] if t.get("hits")]
    if any(t["tool"] == "read_material_page" for t in used):
        return "changed_strategy"
    return "retry" if any(t["tool"] == "search_materials" for t in used) else "prior_evidence"


def _attempt(key, events, v, calls, conflict):
    skipped = events.get("attempt:skipped")
    outcome = "skipped" if skipped else "not_started"
    reason = (
        skipped["reason"] if skipped else events.get("dialogue:stop", {}).get("reason", outcome)
    )
    if not skipped and any(
        k.startswith(("facts:", "stage:", "chat:submit:", "workflow:submit", "attempt:"))
        for k in events
    ):
        outcome = "pending"
        if reason == "not_started":
            reason = "no_verdict"
    first_reached = None
    turns = []
    if v:
        outcome, reason = v.independent, v.reason
        turns = [events.get("facts:" + rid, {}) for rid in v.evidence_ids]
        if reason == "evaluation_limit":
            reason = _limit_reason(turns)
        if v.delivered and turns:
            # Earlier stages can have different requirements. Only a delivery
            # stage or the adjudicated last turn can establish final delivery.
            reached = next(
                (
                    t
                    for t in turns
                    if t.get("help_kind") == "delivery" and t.get("delivered") is True
                ),
                turns[-1],
            )
            first_reached = reached.get("node_id")
    pending = list(v.pending_review) if v else []
    # v1 kept help only on the turns. A stage's slot number is not a hint count.
    hints = sum(t.get("help_kind") == "hint" for t in turns)
    stages = report_stages(events, conflict=conflict) if key.revision == "v2" else ()
    corrections = [r["decision"]["independent"] for r in stages if r["help_kind"] == "hint"]
    return dict(
        **(
            dict(adaptation=_adaptation(RESILIENCE[key.case_id], turns, outcome, reason))
            if key.case_id in RESILIENCE
            else {}
        ),
        ordinal=key.ordinal,
        independent=outcome,
        reason=reason,
        delivered=v.delivered if v else None,
        rescued=v.rescued if v else None,
        pending_review=pending,
        hints=v.hints if v and key.revision == "v2" else hints,
        hint_results=corrections,
        autonomy_penalty=bool(v and v.autonomy_penalty),
        first_reached=first_reached,
        timing=_timing([events]),
        **_usage(calls),
    )


def _scores(rows):
    return [
        sum(r["independent"] == "pass" for r in rows),
        sum(r["independent"] in _DECIDED for r in rows),
    ]


def _outcomes(rows, field):
    decisions = []
    reasons = Counter()
    for row in rows:
        if field in row["pending_review"]:
            reasons["pending_review"] += 1
        elif row[field] is not None:
            decisions.append(row[field])
        elif field == "rescued":
            reasons["no_confirmed_opportunity"] += 1
        else:
            reasons[row["reason"]] += 1
    return [sum(decisions), len(decisions)], dict(reasons)


def _hint_scores(rows, index):
    outcomes = [r["hint_results"][index] for r in rows if len(r["hint_results"]) > index]
    return [outcomes.count("pass"), sum(s in _DECIDED for s in outcomes)]


def _table(keys, events, results, ledger, conflict):
    cases = {}
    for key in sorted(keys, key=lambda k: (k.case_id, k.ordinal)):
        case = cases.setdefault(key.case_id, dict(revision=key.revision, attempts=[]))
        if case["revision"] != key.revision or key.ordinal != len(case["attempts"]) + 1:
            raise ValueError("ambiguous revision or nonconsecutive schedule")
        case["attempts"].append(_attempt(key, events[key], results.get(key), ledger[key], conflict))

    rows = []
    firsts = []
    repeated = []
    for case in cases.values():
        attempts = case["attempts"]
        firsts.append(attempts[0])
        rows.extend(attempts)
        sequence = [a["independent"] for a in attempts]
        score = _scores(attempts)
        case.update(
            sequence=sequence,
            independent=score,
            unstable=_DECIDED <= set(sequence),
            incomplete=score[1] != len(sequence),
        )
        if len(sequence) > 1:
            repeated.append(case)
    valid = [c for c in repeated if not c["incomplete"]]
    first = _scores(firsts)
    first_unknown = Counter(a["reason"] for a in firsts if a["independent"] not in _DECIDED)
    delivery, undelivered = _outcomes(rows, "delivered")
    assisted, assisted_unknown = _outcomes([r for r in rows if r["hints"]], "delivered")
    correction, uncorrected = _outcomes(rows, "rescued")
    reasons = dict(
        first=dict(first_unknown),
        delivery=undelivered,
        assisted=assisted_unknown,
        correction=uncorrected,
        stable={"incomplete": len(repeated) - len(valid)} if repeated else {"no_repeats": 1},
    )
    facts = (value for k in keys for name, value in events[k].items() if name.startswith("facts:"))
    return dict(
        first=first,
        rates=rates(first[0], first[1] - first[0], len(firsts)),
        assisted=assisted,
        hint1=_hint_scores(rows, 0),
        hint2=_hint_scores(rows, 1),
        coverage=[first[1], len(firsts)],
        first_planned=[first[0], len(firsts)],
        ratio_text=f"{first[0]}/{first[1]}" if first[1] else _EMPTY,
        stable=[sum(set(c["sequence"]) == {"pass"} for c in valid), len(valid)],
        delivery=delivery,
        correction=correction,
        reasons=reasons,
        tools=_tool_counts(facts),
        timing=_timing([events[k] for k in keys]),
        **_usage([call for k in keys for call in ledger[k]]),
        **cases,
    )


def summarize(snapshot: Obj, *, basis: str = "original") -> Obj:
    """The headline describes main chat (or workflow-only) scores plus batch-wide costs."""
    results = verdicts(snapshot, basis=basis)
    events = dict(_attempts(snapshot))
    conflict = identity_conflict(snapshot)
    manifest = snapshot["manifest"]
    keys = tuple(Key(**k) for k in manifest["keys"])
    for key in keys:
        events.setdefault(key, {})
    suite = events[keys[0]].get("batch:suite", {}).get("suite")
    partial = (
        is_partial(keys, suite, (c["case_id"] for c in manifest["cards"]))
        if suite and suite != "smoke"
        else None
    )
    entries = {(c["case_id"], c["revision"]): c["entry"] for c in manifest["cards"]}
    grouped = defaultdict(list)
    for key in events:
        if key.role != "primary":
            grouped[key.role].append(key)
        elif suite != "smoke" and key in keys:
            entry = entries[key.case_id, key.revision]
            group = "chat" if entry == "chat" else "workflow"
            if suite == "regression":
                group = "regression"
            grouped["resilience" if key.case_id in RESILIENCE else group].append(key)
    ledger = defaultdict(list)
    for cid, call in snapshot["calls"].items():
        key = Key(**call["key"]) if call["key"] else None
        ledger[key].append(_call(cid, call, events.get(key, {})))
    calls = [c for group in ledger.values() for c in group]
    main = "workflow" if "workflow" in grouped and "chat" not in grouped else "chat"
    if "resilience" in grouped:
        main = "resilience"
    if "regression" in grouped:
        main = "regression"
    grouped.setdefault(main, [])
    groups = {
        name: _table(group, events, results, ledger, conflict) for name, group in grouped.items()
    }
    return groups[main] | dict(
        basis=basis,
        suite=suite,
        partial=partial,
        mode="live" if manifest["live"] else "offline",
        groups=groups,
        roles=_breakdown(calls, "role"),
        purposes=_breakdown(calls, "purpose"),
        phases=_breakdown(calls, "phase"),
        timing=_timing(list(events.values())),
        **_usage(calls),
    )
