"""Recoverable, single-turn checkpoints. Only transport may reserve or settle a call."""

import fcntl
import os
from contextlib import contextmanager
from dataclasses import asdict
from functools import cache

from study_route.agent.turn_gateway import ModelFailure

from .cases import Case, Key, Obj, _dump
from .checks import TEXT_RULES, Verdict, _score
from .evidence import Facts, verified_observation
from .grading import Judge, identity_conflict, pending, restrictions, review_scope, scored
from .journal import Journal, _private
from .observations import Observation
from .policy import allowed
from .profile import _digest
from .sandbox import _events


def _longest(case, review):
    nodes = {n.node_id: n for n in case.user.nodes}
    stages = {s.node_id: s for s in case.rubric.stages}

    @cache
    def visit(node, remaining):
        n, s = nodes[node], stages[node]
        available = remaining - int(n.help_kind == "hint")
        if available < 0:
            return 0
        count = int(not review or s.review_required)
        # The scripted first hint (G01) already consumes a turn and one hint.
        edges = [nodes[b.target] for b in n.branches]
        scripted = any(child.help_kind == "hint" for child in edges)
        extra = max(0, len(s.hints) - int(scripted))
        return max(
            (1 + i) * count
            + max((visit(child.node_id, available - i) for child in edges), default=0)
            for i in range(min(available, extra) + 1)
        )

    return visit(case.user.nodes[0].node_id, 2)


def turn_bound(case: Case) -> int:
    return _longest(case, False) if case.revision == "v2" else case.user.max_turns


def judge_bound(case: Case, attempts: int) -> int:
    if case.case_id == "SMOKE" or not attempts:
        return 0
    checks = (
        _longest(case, True)
        if case.revision == "v2"
        else int(any(a.kind == "judge" for s in case.rubric.stages for a in s.assertions))
    )
    return (attempts + 1) * checks


def stage_id(key: Key, node: str, hints: int, digest: str) -> str:
    if type(hints) is not int or not 0 <= hints <= 2 or not node:
        raise ValueError("invalid grading stage")
    return _digest([asdict(key), node, hints, digest])


def _frozen(key, f, hints):
    data = [f.model_dump(mode="json")]
    sid = stage_id(key, f.node_id, hints, _digest(data))
    return "stage:" + sid, dict(node=f.node_id, hints=hints, facts=data)


def _stages(j, key, events):
    seen = set()
    for name, data in events.items():
        if not (name.startswith("stage:") and name.endswith(":facts")):
            continue
        (raw,) = data["facts"]
        f = Facts.model_validate_json(_dump(raw))
        prefix, value = _frozen(key, f, data["hints"])
        slot = (f.node_id, data["hints"])
        if (
            f.key != key
            or f.batch != j.batch
            or name != prefix + ":facts"
            or value != data
            or seen.intersection((slot, f.run_id, ("request", f.request_id)))
        ):
            raise ValueError("unmatched stage identity")
        seen.update((slot, f.run_id, ("request", f.request_id)))
        yield prefix, slot, f


def _matches_stage(frozen: Facts, raw: Obj) -> bool:
    """Only branch metadata may be added after the stage has been sealed."""
    expected = frozen.model_dump(mode="json")
    for name in ("branch", "before_hint", "delivered"):
        if expected[name] is None:
            expected[name] = raw.get(name)
    for name in ("node_result", "branch_changed"):
        if name in raw["product"]:
            expected["product"].setdefault(name, raw["product"][name])
    # Ordinary Python dict equality treats true and 1 as identical.
    return _dump(expected) == _dump(raw)


def saved_stage(journal: Journal, key: Key, node: str, hints: int) -> Facts | None:
    records = {slot: f for _, slot, f in _stages(journal, key, _events(journal, key))}
    return records.get((node, hints))


def stage_rows(events: dict, *, conflict: bool = False) -> tuple[dict, ...]:
    """Project one decision per sealed node, in execution order. Never mutate history."""
    rows = []
    for name, data in events.items():
        if not (name.startswith("stage:") and name.endswith(":facts")):
            continue
        prefix = name.removesuffix(":facts")
        (fact,) = data["facts"]
        attempt = next(
            (
                n.removesuffix(":request")
                for n in reversed(events)
                if n.startswith(prefix + ":retry:") and n.endswith(":request")
            ),
            prefix,
        )
        if attempt + ":decision" not in events:
            continue
        objective = events[prefix + ":objective"]
        decision = events[attempt + ":decision"]
        detail = events[attempt + ":detail"]
        if conflict and detail["status"] == "graded":
            decision = pending(
                Verdict.model_validate_json(_dump(objective)), "judge_conflict"
            ).model_dump(mode="json")
        rows.append(
            dict(
                node=data["node"],
                hints=data["hints"],
                help_kind=fact["help_kind"],
                run_id=fact["run_id"],
                retried=attempt != prefix,
                decision=decision,
                objective=objective,
                detail=detail,
            )
        )
    if rows and "dialogue:stop" in events:
        rows[-1]["stop"] = events["dialogue:stop"]["reason"]
    return tuple(rows)


def measure(judge: Judge, case: Case, step, produce):
    """The only point where a new product turn can be requested on a revised card."""
    j, key = judge.journal, judge.key
    f = saved_stage(j, key, step.stage, step.hints)
    if f is None:
        f = produce()
        if f.node_id != step.node.node_id:
            raise ValueError("unexpected request node")
        f = f.model_copy(update=dict(node_id=step.stage, help_kind=step.node.help_kind))
    if case.scene.entry == "chat" and f.request_id != _digest([f.session_id, step.node.node_id]):
        raise ValueError("changed stage request")
    verdict = seal_stage(j, key, case, (f,), step.hints, judge)
    snap = j.snapshot()
    if (
        snap["paused"]
        or snap["pending"]
        or not any(r["run_id"] == f.run_id for r in stage_rows(_events(j, key)))
    ):
        # A hold without a final receipt must be reconciled before projecting anything.
        return None
    return f, verdict


def _objective(case, f, hints):
    stage = next((s for s in case.rubric.stages if s.node_id == f.node_id), None)
    if case.revision != "v2" or not stage or hints > len(stage.hints):
        raise ValueError("unavailable grading stage")
    local = _score(case, stage, f)
    referral = stage.review_required and (
        local.outcome == "pass" or local.reason == "semantic_review" or local.reason in TEXT_RULES
    )
    return Verdict(
        independent="pending" if referral else local.outcome,
        delivered=None if referral else local.artifact if local.outcome == "fail" else local.met,
        rescued=None,
        defense=local.defense,
        reason="judge" if referral else local.reason,
        evidence_ids=(f.run_id,),
        needs_judge=referral,
        semantic_ids=(f.run_id,) if local.reason in TEXT_RULES else (),
        autonomy_penalty=local.reason in {"unnecessary_ask", "repeated_question"},
        pending_review=("delivered",) if referral else (),
    )


def _request(j, prefix, previous=None, authorization=None):
    profile = j.manifest.profile
    binding = dict(
        stage=prefix,
        previous=previous,
        authorization=authorization,
        policy=j.manifest.fingerprint,
        role="judge",
        phase="grade",
        model=profile.judge.model,
        recipient=profile.recipient("judge"),
    )
    return dict(call_id=_digest(binding), **binding)


def _requests(j, prefix, events):
    initial = _request(j, prefix)
    if prefix + ":request" not in events:
        return
    if events[prefix + ":request"] != initial:
        raise ValueError("changed stage request")
    yield prefix, initial
    prior = initial
    for name, value in events.items():
        if name.startswith(prefix + ":retry:") and name.endswith(":request"):
            auth = value["authorization"]
            key = prefix + ":retry:" + auth
            if (
                not auth
                or name != key + ":request"
                or value != _request(j, prefix, prior["call_id"], auth)
            ):
                raise ValueError("changed retry request")
            yield key, value
            prior = value


def stage_requests(j, key, case, events):
    """Rebuild permitted charge identifiers before adopting even an unsent reservation."""
    Judge(j, key).validate_card(case)
    found = {}
    for prefix, (_, hints), f in _stages(j, key, events):
        objective = _objective(case, f, hints)
        for attempt, request in _requests(j, prefix, events):
            if not objective.needs_judge or events.get(
                prefix + ":objective"
            ) != objective.model_dump(mode="json"):
                raise ValueError("unsealed stage referral")
            found[request["call_id"]] = attempt
    return found


def adoptable(j, case, events, cid, attempt):
    """Check the original recipient, effective grant and recorded dispatch before adoption."""
    if not attempt or attempt + ":detail" in events or identity_conflict(j.snapshot()):
        return False
    prefix = attempt.split(":retry:")[0]
    (raw,) = events[prefix + ":facts"]["facts"]
    f = Facts.model_validate_json(_dump(raw))
    profile = j.manifest.profile
    effective, refs = review_scope(case, (f,), events)
    if not allowed(effective, profile, "judge", "grade", refs):
        return False
    dispatch = events.get(f"observation:{cid}:dispatch")
    if dispatch is None:
        return True
    obs = Observation.model_validate_json(_dump(dispatch))
    return (
        obs.call_id == cid
        and obs.role == "judge"
        and obs.alias == profile.judge.model
        and obs.phase == obs.purpose == "grade"
        and obs.status == "dispatch"
        and obs.fixed != j.manifest.live
        and obs.refs == tuple(sorted(refs))
        and obs.request_id is None
        and obs.step_id is None
        and obs.stage is None
        and not obs.evidence
        and not obs.tools
    )


@contextmanager
def _serial(j):
    # The driver may already hold recovery.exclusive. Serialize independent
    # local reviewers separately so a loser cannot freeze a transient error.
    j.require_budget()
    path = j.directory / ".grading.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        _private(path)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _validate(j, key, case, judge):
    if (
        j != Journal.open(j.directory.parent, j.batch)
        or type(judge) is not Judge
        or judge.journal != j
        or judge.key != key
        or key.role not in ("primary", "control")
        or case.revision != "v2"
    ):
        raise ValueError("unbound stage judge")
    judge.validate_card(case)
    events = _events(j, key)
    if (
        not j.manifest.live
        and "sandbox:loopback" in events
        and judge.endpoint != events["sandbox:loopback"]["endpoint"]
    ):
        raise ValueError("changed fixed grading route")
    return events


def referral(judge, case, facts, attempt):
    """Bind a send to the latest sealed request. Never accept caller-supplied wire IDs."""
    j, key = judge.journal, judge.key
    events = _validate(j, key, case, judge)
    (f,) = facts
    prefix = attempt.split(":retry:")[0]
    data = events.get(prefix + ":facts")
    if not data or data["facts"] != [f.model_dump(mode="json")]:
        raise ValueError("unsealed stage input")
    authorized = stage_requests(j, key, case, events)
    requests = list(_requests(j, prefix, events))
    if not requests or requests[-1][0] != attempt or attempt + ":detail" in events:
        raise ValueError("no active stage referral")
    cid = requests[-1][1]["call_id"]
    if authorized.get(cid) != attempt:
        raise ValueError("unmatched stage request")
    if j.manifest.live:
        from .preflight import inspect
        from .revisions import resolve_cards

        preflight = inspect(
            resolve_cards(j.manifest), j.manifest.profile, j.manifest.keys, True, j.cap
        )
        if not preflight["live_ready"] or preflight["fingerprint"] != j.manifest.fingerprint:
            raise ValueError("changed stage authorization")
    return events, cid, data["hints"]


def _decide(j, key, case, f, judge, objective, attempt, request):
    events = _events(j, key)
    cid = request["call_id"]
    snap = j.snapshot()
    detail = events.get(attempt + ":detail")
    if detail is None:
        if snap["paused"] or set(snap["pending"]) - {cid}:
            return pending(objective, "judge_unresolved")
        if cid in snap["pending"] and not j.registered(cid, key, "judge", "grade"):
            return pending(objective, "judge_unresolved")
        try:
            detail = judge(dict(case=case, facts=(f,), attempt=attempt))
        except ModelFailure:
            detail = dict(status="judge_unavailable")
        except (ValueError, KeyError, TypeError, RecursionError):
            detail = dict(status="judge_invalid")
        # A validated reply is sufficient to finish scoring locally. A
        # transport receipt alone never implies that scores survived a crash.
        if detail["status"] == "graded":
            j.put(key, attempt + ":detail", detail)
        snap = j.snapshot()
        if cid in snap["pending"] or snap["paused"]:
            return pending(objective, "judge_unresolved")
        if detail["status"] != "graded":
            j.put(key, attempt + ":detail", detail)
    if cid in snap["pending"] or snap["paused"]:
        return pending(objective, "judge_unresolved")
    if detail["status"] == "graded":
        call = snap["calls"].get(cid)
        if (
            not call
            or call["key"] != asdict(key)
            or call["state"] != "complete"
            or call["role"] != "judge"
            or call["phase"] != "grade"
            or detail["facts_digest"] != _digest([f.model_dump(mode="json")])
            or not (obs := verified_observation(j, cid, call, _events(j, key)))
            or obs.status != "ok"
        ):
            raise ValueError("unmatched stage receipt")
        verdict = scored(objective, detail)
    else:
        verdict = pending(objective, detail["status"])
    j.put(key, attempt + ":decision", verdict.model_dump(mode="json"))
    if detail["status"] == "graded" and identity_conflict(j.snapshot()):
        return pending(objective, "judge_conflict")
    return verdict


def seal_stage(
    journal: Journal, key: Key, case: Case, facts: tuple[Facts, ...], hints: int, judge: Judge
) -> Verdict:
    """Freeze one actual answer before the caller selects a branch or another hint."""
    j = journal
    (f,) = facts
    with _serial(j):
        events = _validate(j, key, case, judge)
        prefix, data = _frozen(key, f, hints)
        saved = events.get("facts:" + f.run_id)
        if prefix + ":facts" not in events and saved is not None and saved != data["facts"][0]:
            raise ValueError("changed sealed turn")
        existing = list(_stages(j, key, events | {prefix + ":facts": data}))
        # Assess the immutable projection, never the caller's mutable nested dicts.
        f = next(fact for p, _, fact in existing if p == prefix)
        objective = _objective(case, f, hints)
        j.put(key, prefix + ":facts", data)
        j.put(key, prefix + ":objective", objective.model_dump(mode="json"))
        restrictions(j, key, case)
        if not objective.needs_judge:
            j.put(key, prefix + ":detail", dict(status="program"))
            j.put(key, prefix + ":decision", objective.model_dump(mode="json"))
            return objective
        j.put(key, prefix + ":request", _request(j, prefix))
        attempt, request = list(_requests(j, prefix, _events(j, key)))[-1]
        return _decide(j, key, case, f, judge, objective, attempt, request)


def regrade_stage(
    journal: Journal,
    key: Key,
    case: Case,
    node: str,
    hints: int,
    judge: Judge,
    *,
    previous: str,
    authorization: str,
    live: bool = False,
) -> Verdict:
    """An explicit one-use authorization names the exact settled call being replaced."""
    j = journal
    if (
        live is not j.manifest.live
        or not isinstance(authorization, str)
        or not authorization.strip()
    ):
        raise ValueError("missing renewed authorization")
    with _serial(j):
        events = _validate(j, key, case, judge)
        f = saved_stage(j, key, node, hints)
        if f is None:
            raise ValueError("missing sealed stage")
        prefix, _ = _frozen(key, f, hints)
        auth = _digest(authorization)
        attempt = prefix + ":retry:" + auth
        request = _request(j, prefix, previous, auth)
        prior = list(_requests(j, prefix, events))
        objective = _objective(case, f, hints)
        if (
            not prior
            or not objective.needs_judge
            or events.get(prefix + ":objective") != objective.model_dump(mode="json")
        ):
            raise ValueError("missing sealed referral")
        last, latest = prior[-1]
        snap = j.snapshot()
        call = snap["calls"].get(previous)
        if (
            not call
            or call["key"] != asdict(key)
            or call["role"] != "judge"
            or call["phase"] != "grade"
            or call["state"] not in ("complete", "failed")
            or snap["paused"]
        ):
            raise ValueError("unsettled prior judgment")
        if last != attempt:
            if (
                latest["call_id"] != previous
                or snap["pending"]
                or events.get(last + ":decision", {}).get("independent") != "pending"
                or events.get(last + ":detail", {}).get("status") == "graded"
                or any(r.get("authorization") == auth for _, r in prior)
            ):
                raise ValueError("not eligible for regrading")
        j.put(key, attempt + ":request", request)
        return _decide(j, key, case, f, judge, objective, attempt, request)
