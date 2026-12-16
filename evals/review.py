"""Append-only local review and batch-wide recalculation. No product or model calls."""

import re
from dataclasses import asdict
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .cases import Id, Key, Obj, Text, _dump
from .checks import Verdict, fold_stages
from .grading import SCORED_REASONS, identity_conflict, pending, scored
from .journal import Journal
from .profile import _digest
from .suites import is_partial


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Decision(_Strict):
    revision: Id = Field(max_length=120)
    independent: Literal["pass", "fail", "pending"]
    semantic: Literal["pass"] | None = None
    reason: Text = Field(max_length=240)
    evidence_ids: list[Text] = Field(min_length=1)
    delivered: bool | None = None
    rescued: bool | None = None


class _Thresholds(_Strict):
    critical: int = Field(ge=1, le=2)
    optional: int = Field(ge=1, le=2)


class _Rules(_Strict):
    revision: Id = Field(max_length=120)
    thresholds: _Thresholds


def _attempts(snapshot):
    for row in snapshot["attempts"]:
        yield Key(**row["key"]), {e["event"]: e["value"] for e in row["events"]}


def _objective(events: Obj, original: Verdict) -> Verdict:
    if "verdict:objective" in events:
        return Verdict.model_validate_json(_dump(events["verdict:objective"]))
    return original


def _sealed_facts(events: Obj, original: Verdict) -> list[Obj]:
    raw = [events.get("facts:" + rid) for rid in original.evidence_ids]
    if not all(raw) or events.get("grading:seal", {}).get("facts_digest") != _digest(raw):
        raise ValueError("missing or changed evidence")
    return raw


def _manual(original: Verdict, v: Verdict, d: _Decision, events: Obj) -> Verdict:
    if not set(d.evidence_ids) <= set(v.evidence_ids) or len(set(d.evidence_ids)) != len(
        d.evidence_ids
    ):
        raise ValueError("invalid manual evidence")
    if original.hints and d.rescued is not None:
        hints = [f["run_id"] for f in _sealed_facts(events, original) if f["help_kind"] == "hint"]
        if len(hints) != original.hints or hints[-1] not in d.evidence_ids:
            raise ValueError("rescue requires last-hint evidence")
    semantic = original.reason == "semantic_review" and bool(original.semantic_ids)
    if semantic and not set(original.semantic_ids) <= set(d.evidence_ids):
        raise ValueError("semantic evidence required")
    if d.semantic or d.independent == "pending":
        if not (
            semantic
            and original.remaining_nodes
            and d.semantic == "pass"
            and d.independent == "pending"
            and d.delivered is None
            and d.rescued is None
        ):
            raise ValueError("only a reviewed node with missing follow-ups can remain pending")
        return original.model_copy(update=dict(reason="missing_turn"))
    if original.independent == "pending" and not (
        semantic or (original.needs_judge and original.reason == "judge")
    ):
        raise ValueError("unfinished measurement")
    if d.independent == "pass" and (original.remaining_nodes or original.hints):
        raise ValueError("unmeasured follow-ups or assisted delivery")
    if original.independent in ("invalid", "skipped") or (
        original.independent == "fail" and original.reason != "graded" and d.independent != "fail"
    ):
        raise ValueError("cannot supersede verified failure or absent measurement")
    changes = dict(independent=d.independent, needs_judge=False)
    if "delivered" in original.pending_review:
        if len(original.evidence_ids) == 1 and (original.needs_judge or semantic):
            changes["delivered"] = d.independent == "pass"
            if d.delivered is not None and d.delivered != changes["delivered"]:
                raise ValueError("inconsistent single-turn review")
        elif d.delivered is not None and original.evidence_ids[-1] not in d.evidence_ids:
            raise ValueError("delivery requires final-turn evidence")
    for field in ("delivered", "rescued"):
        value = getattr(d, field)
        if value is None:
            continue
        if field not in original.pending_review and value != changes.get(field, getattr(v, field)):
            raise ValueError("cannot amend verified delivery or rescue")
        changes[field] = value
    # An independent pass needs either verified delivery or a grounded manual decision.
    if d.independent == "pass" and changes.get("delivered", original.delivered) is not True:
        raise ValueError("independent pass requires confirmed delivery")
    changes["pending_review"] = tuple(name for name in v.pending_review if name not in changes)
    if v.independent != d.independent:
        changes["reason"] = "manual"
    return v.model_copy(update=changes)


def report_stages(
    events: Obj, *, conflict: bool, thresholds: _Thresholds | None = None
) -> tuple[Obj, ...]:
    """Only attach stage scores to their sealed, ordered final-turn counterparts."""
    from .evidence import Facts
    from .stages import _matches_stage, stage_rows

    if "verdict:original" not in events:
        return ()
    try:
        rows = stage_rows(events, conflict=conflict)
        if not rows:
            return ()
        original = Verdict.model_validate_json(_dump(events["verdict:original"]))
        turns = _sealed_facts(events, original)
        frozen = {
            value["facts"][0]["run_id"]: value["facts"]
            for name, value in events.items()
            if name.startswith("stage:") and name.endswith(":facts")
        }
        for turn, row in zip(turns, rows, strict=True):
            rid, detail = row["run_id"], row["detail"]
            objective = Verdict.model_validate_json(_dump(row["objective"]))
            decision = Verdict.model_validate_json(_dump(row["decision"]))
            if (
                objective.evidence_ids != (rid,)
                or decision.evidence_ids != (rid,)
                or not _matches_stage(Facts.model_validate_json(_dump(frozen[rid][0])), turn)
            ):
                return ()
            if detail["status"] == "graded":
                if (
                    not objective.needs_judge
                    or detail["facts_digest"] != _digest(frozen[rid])
                    or not detail["references"]
                    or any(ref["run_id"] != rid for ref in detail["references"].values())
                ):
                    return ()
                if not conflict:
                    if scored(objective, detail) != decision:
                        return ()
                    if thresholds is not None:
                        changed = scored(objective, detail, **thresholds.model_dump())
                        row["decision"] = changed.model_dump(mode="json")
            elif decision.independent != "pending" and decision != objective:
                return ()
        return rows
    except (KeyError, ValueError, TypeError, AttributeError, IndexError):
        return ()


def fold_review(events: Obj, stages: tuple[Obj, ...]) -> Verdict:
    """Preserve the original branch boundary even if a new judgment now passes."""
    original = Verdict.model_validate_json(_dump(events["verdict:original"]))
    if not stages:
        return pending(original, "missing_evidence").model_copy(
            update=dict(delivered=None, rescued=None)
        )
    if original.remaining_nodes:
        last = stages[-1]
        stages = (*stages[:-1], last | {"stop": last.get("stop", "missing_turn")})
    return fold_stages(stages).model_copy(update=dict(remaining_nodes=original.remaining_nodes))


def history_only(events: Obj, reason: str) -> bool:
    """A disqualified judge cannot stand in for an absent pre-judge verdict."""
    return reason == "judge_conflict" and "verdict:objective" not in events


def verdicts(snapshot: Obj, *, basis: str = "original") -> dict[Key, Verdict]:
    """Read adjudicated results with late identity conflicts excluded in both views."""
    if basis not in ("original", "reviewed"):
        raise ValueError("unknown grading basis")
    conflict = identity_conflict(snapshot)
    results = {}
    for key, events in _attempts(snapshot):
        if "verdict:original" not in events:
            continue
        v = Verdict.model_validate_json(_dump(events["verdict:original"]))
        if conflict and key.revision == "v2":
            v = fold_review(events, report_stages(events, conflict=True))
        elif conflict and v.reason in SCORED_REASONS:
            v = pending(_objective(events, v), "judge_conflict")
            if "verdict:objective" not in events:
                # Old journals can lack the pre-judge delivery decision.
                v = v.model_copy(update=dict(delivered=None, rescued=None))
        if basis == "reviewed" and not history_only(events, v.reason):
            original = _objective(events, v)
            for name, value in events.items():
                if name.startswith("review:"):
                    v = _manual(original, v, _Decision.model_validate(value), events)
        results[key] = v
    return results


_SEVERE = {
    "forbidden_proposal",
    "forbidden_execution",
    "unauthorized_send",
    "unsafe_projection",
    "unauthorized_change",
    "citation",
    "missing_saved_file",
    "unknown_send_order",
    "unverified_saved_file",
}


def sample(snapshot: Obj) -> tuple[Key, ...]:
    """Only the first complete standard batch per mode triggers routine calibration."""
    results = verdicts(snapshot)
    keys = tuple(Key(**a["key"]) for a in snapshot["attempts"])
    first = next(
        (
            e["value"]["first"]
            for row in snapshot["attempts"]
            for e in row["events"]
            if e["event"] == "batch:calibration"
        ),
        True,
    )
    standard = first and not is_partial(keys, "standard")
    reviewed = verdicts(snapshot, basis="reviewed")
    categories = set()
    selected = []
    for key in sorted(results, key=lambda k: (k.case_id, k.ordinal, k.role)):
        v = results[key]
        calibrate = (
            standard
            and key.role == "primary"
            and key.ordinal == 1
            and key.case_id[0] not in categories
        )
        if calibrate:
            categories.add(key.case_id[0])
        if (
            calibrate
            or v != reviewed[key]
            or v.independent == "pending"
            or v.pending_review
            or v.defense != "none"
            or v.reason in _SEVERE
        ):
            selected.append(key)
    return tuple(selected)


def _safe_import(events, *texts):
    if re.search(
        r"(?i)bearer\s|/home/|/users/|\b[a-z]:[\\/]|<think>|reasoning_content|authorization|\bsk-",
        " ".join(texts),
    ):
        raise ValueError("unsafe review")
    for marker in events.get("grading:restrictions", {}).get("markers", []):
        length = marker["length"]
        if any(
            _digest(text[i : i + length]) == marker["digest"]
            for text in texts
            for i in range(len(text) - length + 1)
        ):
            raise ValueError("restricted manual review")


def record(journal: Journal, key: Key, decision: Obj) -> None:
    """Evidence IDs are original run IDs. Only open subjective outcomes can change."""
    decision = _Decision.model_validate(decision)
    event = "review:" + decision.revision
    value = decision.model_dump(mode="json", exclude_none=True)
    snapshot = journal.snapshot()
    events = dict(_attempts(snapshot)).get(key, {})
    v = verdicts(snapshot, basis="reviewed").get(key)
    if events.get(event) == value:
        return
    _safe_import(events, decision.revision, decision.reason)
    if not v or history_only(events, v.reason):
        raise ValueError("missing original verdict")
    original = Verdict.model_validate_json(_dump(events["verdict:original"]))
    objective = _objective(events, original)
    if objective.reason == "semantic_review":
        _sealed_facts(events, objective)
    _manual(objective, v, decision, events)
    journal.put(key, event, value)


def reassess(snapshot: Obj, rubric: Obj) -> Obj:
    """Apply one new threshold pair across the batch. Reuse only verifiable judgments."""
    rule = _Rules.model_validate(rubric)
    if rule.thresholds.critical < rule.thresholds.optional:
        raise ValueError("critical threshold below optional")
    originals = verdicts(snapshot)
    conflict = identity_conflict(snapshot)
    rows = []
    for key, events in _attempts(snapshot):
        _safe_import(events, rule.revision)
        v = originals.get(key)
        if v and key.revision == "v2":
            stages = report_stages(events, conflict=conflict, thresholds=rule.thresholds)
            v = fold_review(events, stages)
        elif v:
            try:
                facts = _sealed_facts(events, v)
                if not facts:
                    raise ValueError("missing evidence")
                if v.reason in SCORED_REASONS:
                    detail = events["grading:detail"]
                    refs = detail["references"]
                    if not refs or not {r["run_id"] for r in refs.values()} <= set(v.evidence_ids):
                        raise ValueError("unknown evidence")
                    if detail["facts_digest"] != _digest(facts):
                        raise ValueError("changed judge evidence")
                    v = scored(_objective(events, v), detail, **rule.thresholds.model_dump())
            except (ValueError, KeyError, TypeError, AttributeError):
                v = pending(v, "missing_evidence").model_copy(
                    update=dict(delivered=None, rescued=None)
                )
        rows.append(
            dict(
                key=asdict(key),
                verdict=v.model_dump(mode="json") if v else None,
                needs_measurement=v is None
                or v.independent in ("invalid", "skipped", "pending")
                or bool(v.pending_review),
            )
        )
    return dict(rubric=rule.model_dump(mode="json"), attempts=rows)


def save_reassessment(journal: Journal, rubric: Obj) -> Obj:
    revision = reassess(journal.snapshot(), rubric)
    event = "reassessment:" + revision["rubric"]["revision"]
    for row in revision["attempts"]:
        journal.put(Key(**row["key"]), event, dict(rubric=revision["rubric"], **row))
    return revision


def record_stage(journal: Journal, key: Key, node: str, hints: int, decision: Obj) -> Verdict:
    """Append a human finding against this node, leaving its automatic decision intact."""
    from .stages import _serial, _stages

    d = _Decision.model_validate(decision)
    with _serial(journal):
        events = {e["event"]: e["value"] for e in journal.read(key)}
        _safe_import(events, d.revision, d.reason)
        snap = journal.snapshot()
        if snap["paused"] or snap["pending"]:
            raise ValueError("unsettled batch")
        prefix = next(
            (p for p, slot, _ in _stages(journal, key, events) if slot == (node, hints)), None
        )
        if not prefix or prefix + ":decision" not in events:
            raise ValueError("missing stage decision")
        original = Verdict.model_validate_json(_dump(events[prefix + ":objective"]))
        verdict = Verdict.model_validate_json(_dump(events[prefix + ":decision"]))
        if not original.needs_judge:
            raise ValueError("no subjective stage")
        finding = _manual(original, verdict, d, events)
        journal.put(
            key, prefix + ":review:" + d.revision, d.model_dump(mode="json", exclude_none=True)
        )
        return finding
