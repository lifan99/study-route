"""Sequence real activities, then bounded failure diagnostics. No model logic here."""

import fcntl
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from time import monotonic_ns
from uuid import uuid4

from . import dialogue, recovery, workflow
from .cases import Case, Key, Obj, _dump
from .chat import Chat
from .checks import assess, fold_stages
from .diagnosis import explain, select
from .evidence import Facts
from .grading import Judge, grade, identity_conflict
from .journal import Journal, _private, _root
from .metrics import summarize
from .observations import CallContext
from .policy import grant_for
from .preflight import _price, inspect, issues, min_start
from .probes import ProbeSender, search_pair, supplement
from .profile import Profile, _digest, freeze, require_current
from .review import report_stages, sample, verdicts
from .routing import pass_edge, steps
from .sandbox import Instance, _events, _references, cleanup, instance, receipts_complete
from .stages import measure, stage_rows
from .suites import execution_order, is_partial, schedule
from .transport import ask, direct, guarded, offline_guarded

Fixed = Callable[[Case, Key], AbstractContextManager[str]]


def smoke() -> Case:
    """One unscored synthetic connection check, with an independent authorization."""
    rubric = dict(
        revision="v1",
        criteria=["连通"],
        counterexample="服务不可用",
        alternatives=[],
        queries=[],
        stages=[
            dict(
                node_id="connect",
                required=["回执"],
                forbidden=[],
                evidence=[],
                assertions=[dict(kind="reply")],
                paths=[dict(actions=[], model_calls=2, reserved_tokens=16000)],
            )
        ],
    )
    return Case.model_validate_json(
        _dump(
            dict(
                case_id="SMOKE",
                revision="v1",
                tags=[],
                scene=dict(
                    entry="chat",
                    tools=[],
                    memory_enabled=False,
                    grants=[dict(role="primary", purpose="answer", refs=[])],
                ),
                user=dict(
                    context=[],
                    max_turns=1,
                    max_waits=0,
                    timeout_s=120,
                    nodes=[dict(node_id="connect", prompt="连通测试。请简短回复你好。")],
                ),
                rubric=dict(ref="connect", sha256=_digest(rubric), **rubric),
            )
        )
    )


def claim(journal: Journal, slot: Key, ordinal: int) -> bool:
    """put is idempotent for equal payloads. A new token makes contenders distinct."""
    if (
        slot.role not in {"control", "probe"}
        or Key(slot.case_id, slot.revision, "primary", ordinal) not in journal.manifest.keys
    ):
        raise ValueError("unscheduled claim")
    try:
        journal.put(slot, "diagnosis:claim", dict(ordinal=ordinal, token=uuid4().hex))
    except ValueError:
        if "diagnosis:claim" not in _events(journal, slot):
            raise
        return False
    return True


def calibrate(journal: Journal) -> None:
    """Remember only a batch id. Never scan sibling batch directories."""
    root = journal.directory.parent
    _root(root)
    path = root / (".calibration-" + journal.manifest.profile.mode)
    flags = os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as marker:
        _private(path)
        fcntl.flock(marker, fcntl.LOCK_EX)
        owner = marker.read(33)
        if not owner:
            owner = journal.batch.encode()
            marker.write(owner)
            marker.flush()
            os.fsync(marker.fileno())
        journal.put(
            journal.manifest.keys[0],
            "batch:calibration",
            dict(first=owner == journal.batch.encode()),
        )


@contextmanager
def _timed(journal, key, stage):
    start = monotonic_ns()
    yield
    journal.put(key, "timing:" + stage, dict(elapsed_ms=(monotonic_ns() - start) // 1_000_000))


def _simulate(app: Instance, payload: Obj) -> Obj:
    j, key, profile, item = app.journal, app.key, app.profile, app.case
    events = _events(j, key)
    count = sum(k.startswith("dialogue:simulate:") for k in events)
    current = app.effective
    ctx = CallContext(
        key,
        "simulator",
        "simulate",
        _digest(["simulate", asdict(key), count]),
        _references(item),
        grant_for(current, profile, "simulator", "simulate"),
        current,
        deadline=events["dialogue:clock"]["end"],
    )
    args = (j, profile, item, lambda: ctx)
    with (
        guarded(direct(profile.model_proxy), *args)
        if j.manifest.live
        else offline_guarded(app.fixed_endpoint, *args)
    ) as transport:
        return ask(transport, profile, "simulator", payload)


def _paused(snapshot):
    return bool(snapshot["pending"] or snapshot["paused"])


def uncertain(events: Obj) -> bool:
    if not receipts_complete(events):
        return True
    if "attempt:unsettled" in events:
        identity = events.get("sandbox:created", {}).get("digest")
        if not identity or events.get("reconcile:instance", {}).get("digest") != identity:
            return True
    for name, fact in events.items():
        if not name.startswith("facts:"):
            continue
        if fact["product"].get("unknown") or fact["branch"] == "unknown_command":
            receipt = events.get("reconcile:turn:" + fact["run_id"], {})
            if receipt.get("facts_digest") != _digest(fact):
                return True
    return False


def unresolved(snapshot: Obj) -> bool:
    """Hold the batch until original effects, fees and owned slots are accounted for."""
    if _paused(snapshot):
        return True
    for row in snapshot["attempts"]:
        events = {r["event"]: r["value"] for r in row["events"]}
        if uncertain(events):
            return True
        role = row["key"]["role"]
        if role == "primary" or "attempt:skipped" in events:
            continue
        if role == "control" and "verdict:original" not in events:
            return True
        if role == "probe" and events.get("diagnosis:result", {}).get("status") not in {
            "observed",
            "skipped",
        }:
            return True
    return False


def _facts(rows):
    return tuple(
        Facts.model_validate_json(_dump(r)) for e, r in rows.items() if e.startswith("facts:")
    )


def _branches(turns):
    return [
        (
            f.node_id,
            f.branch,
            [a.get("digest") for a in f.product.get("clarifications", [])],
            [(d.get("choice"), d.get("target_digest")) for d in f.product.get("decisions", [])],
        )
        for f in turns
    ]


@dataclass
class _Batch:
    journal: Journal
    items: dict[str, Case]
    fixed: Fixed | None
    stack: ExitStack
    suite: str
    apps: dict[Key, Instance] = field(default_factory=dict)

    @property
    def profile(self):
        return self.journal.manifest.profile

    def endpoint(self, item, key):
        return self.stack.enter_context(self.fixed(item, key)) if self.fixed else None

    def seal(self, f: Facts):
        j = self.journal
        j.put(f.key, "facts:" + f.run_id, f.model_dump(mode="json"))
        s = j.snapshot()
        print(
            _dump(
                dict(
                    batch=j.batch,
                    case_id=f.key.case_id,
                    ordinal=f.key.ordinal,
                    role=f.key.role,
                    node=f.node_id,
                    position=execution_order(j.manifest.keys, self.profile, self.suite).index(f.key)
                    + 1
                    if f.key.role == "primary"
                    else None,
                    planned=len(j.manifest.keys),
                    spent=s["spent"],
                    held=s["held"],
                )
            ),
            file=sys.stderr,
            flush=True,
        )

    def attempt(self, key, *, continuing=False):
        j = self.journal
        item = self.items[key.case_id]
        rows = _events(j, key)
        if "verdict:original" in rows or "attempt:skipped" in rows or "smoke:result" in rows:
            return
        if "attempt:complete" in rows:
            turns = _facts(rows)
            if rows["attempt:complete"]["digest"] != _digest(
                [f.model_dump(mode="json") for f in turns]
            ):
                raise ValueError("unsealed attempt")
            endpoint = self.endpoint(item, key)
            if self.fixed and (
                not endpoint or endpoint != rows.get("sandbox:loopback", {}).get("endpoint")
            ):
                raise ValueError("changed fixed grading route")
        else:
            if not continuing and (
                any(
                    k.startswith(
                        (
                            "attempt:",
                            "sandbox:",
                            "chat:",
                            "workflow:",
                            "facts:",
                            "stage:",
                            "observation:",
                        )
                    )
                    for k in rows
                )
                or any(c["key"] == asdict(key) for c in j.snapshot()["calls"].values())
            ):
                raise RuntimeError("reconcile before continuing")
            if "attempt:intent" not in rows:
                j.put(key, "attempt:intent", dict(token=uuid4().hex))
            endpoint = self.endpoint(item, key)
            reopen = "sandbox:created" in rows
            with (
                nullcontext() if continuing else _timed(j, key, "task"),
                instance(j, key, item, self.profile, fixed_endpoint=endpoint, reopen=reopen) as app,
            ):
                self.apps[key] = app
                judge = None
                if item.revision == "v2":
                    errors = issues(item, self.profile, "judge", fixed=self.fixed is not None)
                    judge = Judge(
                        j, key, endpoint=endpoint, disabled=bool(set(errors) - {"authorization"})
                    )
                if item.scene.entry == "chat":
                    chat = Chat(app, j, key, resuming=continuing and reopen)
                    state = dialogue._Dialogue(chat, item, lambda payload: _simulate(app, payload))
                    turns = state.run(self.seal, _facts(rows), judge=judge)
                elif judge:
                    step = steps(item)[item.user.nodes[0].node_id]
                    result = measure(judge, item, step, lambda: workflow.play(app, item, j, key)[0])
                    if result is None:
                        return
                    fact, verdict = result
                    turns = (
                        fact.model_copy(
                            update=dict(
                                delivered=verdict.delivered,
                                product=fact.product | {"node_result": verdict.independent},
                            )
                        ),
                    )
                    self.seal(turns[0])
                else:
                    turns = workflow.play(app, item, j, key)
                    for f in turns:
                        self.seal(f)
                if turns is None:
                    return
                completion = dict(digest=_digest([f.model_dump(mode="json") for f in turns]))
                if judge:
                    recovery._sealed(j, key, _events(j, key) | {"attempt:complete": completion})
                j.put(key, "attempt:complete", completion)
        if self.suite == "smoke":
            ok = bool(
                turns
                and turns[0].sent
                and turns[0].product["state"] == "completed"
                and turns[0].delivery.get("answer")
            )
            j.put(key, "smoke:result", dict(ok=ok))
        elif item.revision == "v2":
            # Completion and the final grade are local projections. Never issue a
            # second, whole-attempt grade, including after a driver restart.
            rows = _events(j, key)
            recovery._sealed(j, key, rows)
            stages = stage_rows(rows, conflict=identity_conflict(j.snapshot()))
            objective = fold_stages(tuple(row | {"decision": row["objective"]} for row in stages))
            final = fold_stages(stages)
            if turns and item.scene.entry == "chat":
                actual = rows["chat:submit:" + turns[-1].request_id]["node_id"]
                # A stopped conversation cannot receive manual credit for unobserved work.
                if missing := pass_edge(steps(item), actual):
                    objective = objective.model_copy(update=dict(remaining_nodes=(missing,)))
                    final = final.model_copy(update=dict(remaining_nodes=(missing,)))
            j.put(key, "grading:seal", dict(facts_digest=rows["attempt:complete"]["digest"]))
            j.put(key, "verdict:objective", objective.model_dump(mode="json"))
            j.put(key, "verdict:original", final.model_dump(mode="json"))
        elif not _paused(j.snapshot()) or j.registered(
            Judge(j, key).call_id, key, "judge", "grade"
        ):
            with _timed(j, key, "grading"):
                # Authorization is decided on the full set of actual dependencies
                # by Judge. Keep denials distinct from a missing service.
                errors = issues(item, self.profile, "judge", fixed=self.fixed is not None)
                disabled = bool(set(errors) - {"authorization"})
                grade(
                    item,
                    turns,
                    assess(item, turns),
                    Judge(j, key, endpoint=endpoint, disabled=disabled),
                )

    def diagnose(self):
        j = self.journal
        failures = {}
        scores = verdicts(j.snapshot())
        for key in j.manifest.keys:
            if key not in scores or scores[key].independent != "fail":
                continue
            rows = _events(j, key)
            if "diagnosis:final" in rows:
                continue
            item = self.items[key.case_id]
            turns = _facts(rows)
            result = scores[key]
            if "diagnosis:free" not in rows:
                with _timed(j, key, "diagnosis"):
                    stages = report_stages(rows, conflict=False)
                    free = explain(item, turns, result, {}, stage_rows=stages)
                    target = next((f for f in turns if f.run_id == free["run_id"]), None)
                    pair = rows.get("diagnosis:search")
                    if pair is None:
                        pair = (
                            search_pair(self.apps[key], item, target)
                            if key in self.apps and target
                            else dict(status="skipped", reason="original_unavailable")
                        )
                        j.put(key, "diagnosis:search", pair)
                    j.put(
                        key,
                        "diagnosis:free",
                        explain(item, turns, result, dict(search=pair), stage_rows=stages),
                    )
            failures[key] = _events(j, key)["diagnosis:free"]
            skipped = {
                role: reasons
                for role in failures[key]["eligible"]
                if (reasons := issues(item, self.profile, role, fixed=self.fixed is not None))
            }
            if skipped and "diagnosis:skipped" not in rows:
                j.put(key, "diagnosis:skipped", skipped)
        for slot in select(j.snapshot()):
            current = j.snapshot()
            if unresolved(current):
                return
            if slot not in select(current):
                continue
            source = next(
                (
                    k
                    for k, d in failures.items()
                    if k.case_id == slot.case_id and slot.role in d["eligible"]
                ),
                None,
            )
            if source and claim(j, slot, source.ordinal):
                with _timed(j, slot, "diagnosis"):
                    self.extra(slot, source, failures[source])
        # A claimed slot disappears from select before its owner has a result.
        # Keep the primary's free diagnosis available through any interruption.
        current = j.snapshot()
        if unresolved(current) or select(current):
            return
        for key in failures:
            self.finish_diagnosis(key)

    def extra(self, slot, source, free):
        j = self.journal
        item = self.items[slot.case_id]
        snap = j.snapshot()
        reason = None
        registered = slot.role == "probe" and j.registered(
            _digest(["supplement", asdict(slot)]), slot, "probe", "chat"
        )
        if _paused(snap) and not registered:
            reason = "unresolved"
        elif issues(item, self.profile, slot.role, fixed=self.fixed is not None):
            reason = "configuration"
        elif (
            self.fixed is None
            and not registered
            and (_price(self.profile.route(slot.role)) or 0) > j.cap - snap["spent"] - snap["held"]
        ):
            reason = "budget"
        elif slot.role == "probe" and source not in self.apps:
            reason = "original_unavailable"
        if reason:
            j.put(slot, "attempt:skipped", dict(reason=reason))
        elif slot.role == "control":
            self.attempt(slot)
        else:
            target = next(t for t in _facts(_events(j, source)) if t.run_id == free["run_id"])
            app = self.apps[source]
            if (
                self.fixed
                and not app.base_url
                and self.endpoint(item, source) != app.fixed_endpoint
            ):
                raise ValueError("changed fixed probe route")
            result = supplement(item, target, ProbeSender(app))
            j.put(slot, "diagnosis:result", result)
            if result["status"] == "skipped":
                j.put(slot, "attempt:skipped", dict(reason=result["reason"]))

    def finish_diagnosis(self, key):
        j = self.journal
        scores = verdicts(j.snapshot())
        rows = _events(j, key)
        turns = _facts(rows)
        contrasts = dict(search=rows.get("diagnosis:search", {}))
        for role in ("probe", "control"):
            slot = Key(key.case_id, key.revision, role, 1)
            extra = _events(j, slot)
            if extra.get("diagnosis:claim", {}).get("ordinal") != key.ordinal:
                continue
            if role == "probe":
                contrasts["supplement"] = extra.get("diagnosis:result", {})
            elif slot in scores:
                p, c = self.profile.primary, self.profile.control
                other = _facts(extra)
                contrasts["control"] = dict(
                    independent=scores[slot].independent,
                    same_branch=bool(
                        other
                        and _branches(turns) == _branches(other)
                        and not any(f.product.get("branch_changed") for f in other)
                    ),
                    provider_changed=(p.channel, p.endpoint) != (c.channel, c.endpoint),
                    effort_changed=p.reasoning_effort != c.reasoning_effort,
                )
        j.put(
            key,
            "diagnosis:final",
            explain(
                self.items[key.case_id],
                turns,
                scores[key],
                contrasts,
                stage_rows=report_stages(rows, conflict=False),
            ),
        )

    def run(self):
        j = self.journal
        keys = j.manifest.keys
        ordered = execution_order(keys, self.profile, self.suite)
        for key in ordered:
            snap = j.snapshot()
            if unresolved(snap):
                return False
            if self.profile.metered:
                rows = _events(j, key)
                if not rows.keys() & {"attempt:intent", "verdict:original", "attempt:skipped"} and (
                    j.cap - snap["spent"] - snap["held"]
                    < min_start(self.profile, self.items[key.case_id])
                ):
                    j.put(key, "attempt:skipped", dict(reason="budget"))
                    continue
            self.attempt(key)
        if unresolved(j.snapshot()):
            return False
        if self.suite != "smoke":
            self.diagnose()
        snapshot = j.snapshot()
        if unresolved(snapshot) or select(snapshot):
            return False
        results = verdicts(snapshot)
        # After a restart only the journal remembers which local ledgers still need review.
        settled = True
        for key, app in self.apps.items():
            try:
                if cleanup(app):
                    continue
                reason = "instance_pending"
            except (OSError, ValueError, sqlite3.Error):
                reason = "instance_unavailable"
            j.put(key, "attempt:unsettled", dict(reason=reason))
            settled = False
        if not settled:
            return False
        if self.suite == "smoke":
            completed = _events(j, keys[0]).get("smoke:result", {}).get("ok", False)
        else:
            completed = all(
                k in results and results[k].independent not in ("skipped", "invalid") for k in keys
            )
            if (
                self.suite == "standard"
                and completed
                and keys == schedule(tuple(self.items.values()), "standard")
                and not is_partial(keys, "standard")
            ):
                calibrate(j)
            else:
                j.put(keys[0], "batch:calibration", dict(first=False))
            if "batch:sample" not in _events(j, keys[0]):
                j.put(keys[0], "batch:sample", dict(keys=[asdict(k) for k in sample(j.snapshot())]))
        return completed


def execute(
    journal: Journal,
    profile: Profile,
    bank: tuple[Case, ...],
    *,
    suite: str | None = None,
    fixed: Fixed | None = None,
    live: bool = False,
    resuming: bool = False,
) -> Obj:
    with recovery.exclusive(journal):
        return _execute(
            journal, profile, bank, suite=suite, fixed=fixed, live=live, resuming=resuming
        )


def _execute(
    journal: Journal,
    profile: Profile,
    bank: tuple[Case, ...],
    *,
    suite: str | None = None,
    fixed: Fixed | None = None,
    live: bool = False,
    resuming: bool = False,
) -> Obj:
    """Run only after explicit live opt-in or via a test-supplied loopback factory."""
    j = journal
    keys = j.manifest.keys
    require_current(j.manifest)
    if (
        (profile.mode == "live") != live
        or (fixed is None) != live
        or freeze(profile, bank, keys, live) != j.manifest
    ):
        raise ValueError("unapproved or changed evaluation")
    rows = _events(j, keys[0])
    if resuming and "batch:suite" not in rows:
        raise ValueError("missing original suite")
    suite = suite or rows.get("batch:suite", {}).get("suite", "standard")
    if suite == "smoke":
        if bank != (smoke(),) or keys != (Key("SMOKE", "v1", "primary", 1),):
            raise ValueError("invalid smoke check")
    elif live and any(c.revision != "v2" for c in bank):
        raise ValueError("superseded live batches are read-only")
    elif any(c.case_id == "SMOKE" for c in bank) or any(k.role != "primary" for k in keys):
        raise ValueError("invalid primary schedule")
    else:
        repeats = max(k.ordinal for k in keys) if suite == "full" else 3
        selected = frozenset(k.case_id for k in keys)
        if keys != schedule(bank, suite, repeat=repeats, only=selected):
            raise ValueError("schedule does not match the selected suite")
    partial = is_partial(keys, suite, (c.case_id for c in bank)) if suite != "smoke" else None
    info = inspect(bank, profile, keys, live, j.cap)
    before = j.snapshot()
    approved = (
        info["live_ready"]
        if live
        else all(
            not issues(c, profile, role, fixed=True)
            for c in bank
            for role in ("primary", "simulator")
            if c.case_id in info["roles"][role]["cases"]
        )
    )
    if resuming and not approved:
        raise ValueError("resume preflight failed")
    j.put(keys[0], "batch:suite", dict(suite=suite))
    completed = False
    if approved:
        if suite == "regression":
            from .regression import record_program

            cards = {c.case_id: c for c in bank}
            for key in keys:
                if "regression:program" not in _events(j, key):
                    record_program(j, key, cards[key.case_id])
        with ExitStack() as stack:
            batch = _Batch(j, {c.case_id: c for c in bank}, fixed, stack, suite)
            if not resuming or recovery.prepare(batch):
                completed = batch.run()
    after = j.snapshot()
    return dict(
        batch=j.batch,
        complete=completed,
        partial=partial,
        suite=suite,
        label="真实模型、固定网页样本" if live else "固定模型演练",
        spent=after["spent"],
        held=after["held"],
        sends=summarize(after)["sent"] - summarize(before)["sent"],
        review=_events(j, keys[0]).get("batch:sample", {}).get("keys", []),
    )
