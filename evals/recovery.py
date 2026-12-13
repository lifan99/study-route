"""Reconcile durable product and transport receipts before continuing an interrupted batch."""

import fcntl
import os
from contextlib import contextmanager
from dataclasses import asdict

from . import product_reader
from .cases import Case, Key, Obj, _dump
from .checks import assess
from .diagnosis import select
from .evidence import Facts, verified_observation
from .grading import Judge, grade
from .journal import Journal, _private
from .preflight import _price, inspect, issues
from .probes import observed
from .profile import Manifest, Profile, _digest, freeze
from .revisions import resolve_cards
from .sandbox import _database, _events, _settled, stopped
from .stages import _stages, adoptable, stage_requests
from .transport import _charge


@contextmanager
def exclusive(journal: Journal):
    """One driver owns dispatch and reconciliation. Children keep their own instance locks."""
    if Journal.open(journal.directory.parent, journal.batch) != journal:
        raise ValueError("batch changed")
    _private(journal.directory, directory=True)
    fd = os.open(journal.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal.require_budget()
        yield
    finally:
        os.close(fd)


def published(manifest: Manifest) -> tuple[Case, ...]:
    return resolve_cards(manifest)


def _terminal(rows):
    return bool(rows.keys() & {"attempt:skipped", "verdict:original", "smoke:result"}) or rows.get(
        "diagnosis:result", {}
    ).get("status") in ("observed", "skipped")


def _charges(j, items):
    """Only a receipt bound to the original dispatch can settle a hold."""
    snap = j.snapshot()
    for cid in snap["pending"]:
        call = snap["calls"][cid]
        if not call["key"] or call["state"] == "registered":
            continue
        key = Key(**call["key"])
        events = _events(j, key)
        if (
            key.revision == "v2"
            and call["role"] == "judge"
            and (
                call["phase"] != "grade"
                or cid not in stage_requests(j, key, items[key.case_id], events)
            )
        ):
            continue
        obs = verified_observation(j, cid, call, events)
        if obs is None:
            continue
        route = j.manifest.profile.route(obs.role)
        amount = 0 if obs.fixed else _charge(route, obs.usage)
        if amount is not None:
            j.settle(cid, amount, failed=obs.status not in ("ok", "unknown"))


def _linked(j, key, events, calls, case=None):
    """A settled charge alone cannot prove that the next activity was never started."""
    if key.role == "probe":
        return True
    stages = {}
    if key.revision == "v2":
        if case is None:
            case = next(c for c in published(j.manifest) if c.case_id == key.case_id)
        stages = stage_requests(j, key, case, events)
    for cid, call in calls.items():
        if call["role"] == "judge":
            if key.revision == "v2":
                if cid not in stages or call["phase"] != "grade" or call["key"] != asdict(key):
                    return False
            elif cid != Judge(j, key).call_id or "attempt:complete" not in events:
                return False
            continue
        if call["role"] == "simulator":
            if not any(
                cid == _digest(["simulate", asdict(key), i]) and f"dialogue:simulate:{i}" in events
                for i in (1, 2)
            ):
                return False
            continue
        if call["role"] != key.role:
            return False
        if call["state"] == "not_sent":
            continue
        obs = verified_observation(j, cid, call, events)
        if not obs or not obs.step_id or not obs.request_id:
            return False
        if obs.phase == "chat":
            receipt = events.get("chat:receipt:" + obs.request_id)
            if not receipt and "chat:submit:" + obs.request_id in events:
                # Only GET with this request id can finish the join.
                continue
        else:
            receipt = events.get("workflow:receipt")
            if not receipt or receipt["request_id"] != obs.request_id:
                return False
        if not receipt or _digest([receipt["run_id"], obs.step_id]) != cid:
            return False
    return True


def _finish_saved(app, events):
    """A fully sealed last node needs neither a worker nor another user command."""
    if "attempt:complete" in events:
        return
    turns = [f for name, f in events.items() if name.startswith("facts:")]
    if not turns:
        return
    if app.case.scene.entry == "chat":
        if turns[-1]["branch"] in {n.node_id for n in app.case.user.nodes}:
            return
        if len(turns) != sum(name.startswith("chat:submit:") for name in events):
            return
        for turn in turns:
            node = events.get("dialogue:node:" + turn["node_id"], {})
            if node.get("fingerprint") != _digest(turn):
                raise ValueError("unmatched saved node")
    elif len(turns) != 1 or turns[0]["run_id"] != events["workflow:receipt"]["run_id"]:
        raise ValueError("unmatched saved workflow")
    completion = dict(digest=_digest(turns))
    if app.key.revision == "v2":
        _sealed(app.journal, app.key, events | {"attempt:complete": completion})
    app.journal.put(app.key, "attempt:complete", completion)


def _commands(app, events):
    j, key = app.journal, app.key
    with _database(app.root) as db:
        runs = product_reader.session_runs(db, app.project_id, app.case.scene.entry, app.session_id)
        if app.case.scene.entry == "chat":
            expected = {
                v["request_id"]: v for k, v in events.items() if k.startswith("chat:submit:")
            }
            if expected.keys() != runs.keys():
                return False
            for rid, submit in expected.items():
                if (
                    submit["session_id"] != app.session_id
                    or rid != _digest([app.session_id, submit["node_id"]])
                    or events.get("chat:receipt:" + rid, {}).get("run_id", runs[rid]) != runs[rid]
                ):
                    return False
        elif submit := events.get("workflow:submit"):
            receipt = events.get("workflow:receipt")
            if (
                not receipt
                or receipt["request_id"] != submit["request_id"]
                or runs != {submit["request_id"]: receipt["run_id"]}
            ):
                return False
        elif runs:
            return False
        for name, cmd in events.items():
            if name.startswith("chat:command:") and "chat:result:" + name in events:
                status = events["chat:result:" + name].get("status")
                if status != "accepted" and not (type(status) is int and 200 <= status < 300):
                    return False
            elif name.startswith("chat:command:"):
                run = name.removeprefix("chat:command:").removesuffix(":" + cmd["command_id"])
                if run not in runs.values() or not product_reader.command_receipt(db, run, cmd):
                    return False
                j.put(
                    key, "chat:result:" + name, dict(status="accepted", origin="runtime_commands")
                )
            elif (
                name.startswith("workflow:command:")
                and "workflow:accepted:" + cmd["action"] not in events
            ):
                if not product_reader.command_receipt(
                    db, events["workflow:receipt"]["run_id"], cmd
                ):
                    return False
                j.put(
                    key,
                    "workflow:accepted:" + cmd["action"],
                    {k: v for k, v in cmd.items() if k != "action"},
                )
            elif (
                name.startswith("dialogue:replay:")
                and name.replace(":replay:", ":replay_result:") not in events
            ):
                return False
        # A sent or unknown product call is never an invitation to restart its worker.
        if product_reader.has_unresolved_calls(db):
            return False
    return True


def _confirm_unknown(app, events, calls):
    """An original pending grade stays immutable even when its effect can now be proven."""
    j, key = app.journal, app.key
    with _database(app.root) as db:
        for name, f in events.items():
            if not name.startswith("facts:"):
                continue
            run = f["run_id"]
            unknown = f["product"].get("unknown", [])
            if not unknown and f["branch"] != "unknown_command":
                continue
            if f["branch"] == "unknown_command":
                commands = [c for c in f["product"]["commands"] if c.get("status") is None]
                if not commands or any(
                    not product_reader.command_receipt(db, run, c) for c in commands
                ):
                    continue
            for step in unknown:
                cid = _digest([run, step])
                call = calls.get(cid)
                if not call or call["state"] != "complete":
                    break
                obs = verified_observation(j, cid, call, events)
                if (
                    not obs
                    or obs.status != "ok"
                    or obs.http_status != 200
                    or obs.step_id != step
                    or obs.request_id != f["request_id"]
                    or obs.role != key.role
                    or not product_reader.call_completed(db, run, step)
                ):
                    break
            else:
                j.put(key, "reconcile:turn:" + run, dict(facts_digest=_digest(f)))


def _probe(j, key, events, calls):
    plan = events.get("diagnosis:request")
    cid = _digest(["supplement", asdict(key)])
    if not plan or plan["call_id"] != cid or "diagnosis:result" in events:
        return
    call = calls.get(cid)
    if not call or call["state"] != "complete" or call["role"] != "probe":
        return
    obs = verified_observation(j, cid, call, events)
    if obs and obs.status == "ok" and obs.stage == plan["stage"]:
        j.put(key, "diagnosis:result", observed(plan, obs.model_dump()))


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


def _sealed(j, key, events):
    facts = [v for k, v in events.items() if k.startswith("facts:")]
    if events["attempt:complete"]["digest"] != _digest(facts):
        raise ValueError("unsealed attempt")
    turns = tuple(Facts.model_validate_json(_dump(f)) for f in facts)
    if any(f.batch != j.batch or f.key != key or "facts:" + f.run_id not in events for f in turns):
        raise ValueError("unmatched attempt identity")
    if key.revision == "v2":
        # Both streams follow journal insertion order. Matching a subset by
        # run ID would let a later answer hide an earlier violation.
        names = (name for name in events if name.startswith("facts:"))
        for (prefix, _, frozen), name, raw in zip(
            _stages(j, key, events), names, facts, strict=True
        ):
            if (
                name != "facts:" + frozen.run_id
                or prefix + ":decision" not in events
                or not _matches_stage(frozen, raw)
            ):
                raise ValueError("unmatched stage evidence")
    return turns


def _account(j, items):
    _charges(j, items)
    snap = j.snapshot()
    if snap["paused"]:
        return False
    for cid in snap["pending"]:
        row = snap["calls"][cid]
        if not row["key"]:
            return False
        key = Key(**row["key"])
        events = _events(j, key)
        role = row["role"]
        judge = Judge(j, key, disabled=True)
        staged = role == "judge" and key.revision == "v2"
        if row["state"] != "registered":
            if (
                not staged
                and cid == judge.call_id
                and role == "judge"
                and "attempt:complete" in events
                and not _terminal(events)
            ):
                item = items[key.case_id]
                turns = _sealed(j, key, events)
                grade(item, turns, assess(item, turns), judge)
            return False
        identities = {
            "judge": stage_requests(j, key, items[key.case_id], events)
            if staged
            else {judge.call_id},
            "probe": {_digest(["supplement", asdict(key)])},
            "simulator": {
                _digest(["simulate", asdict(key), i])
                for i in (1, 2)
                if f"dialogue:simulate:{i}" in events
            },
        }
        if staged and (
            row["amount"] != (_price(j.manifest.profile.judge) if j.manifest.live else 0)
            or not adoptable(j, items[key.case_id], events, cid, identities["judge"].get(cid))
        ):
            return False
        if (
            len(snap["pending"]) != 1
            or (
                _terminal(events) and not (staged and ":retry:" in identities["judge"].get(cid, ""))
            )
            or cid not in identities.get(role, ())
            or (
                role == "judge"
                and (row["phase"] != "grade" or (not staged and "attempt:complete" not in events))
            )
            or any(
                k.startswith(f"observation:{cid}:") and not k.endswith(":dispatch") for k in events
            )
            or issues(items[key.case_id], j.manifest.profile, role, fixed=not j.manifest.live)
        ):
            return False
        j.put(key, "reconcile:registered:" + cid, dict(role=role))
    return True


def _inspect(j, items, apps):
    from .runner import uncertain

    ready = _account(j, items)
    snap = j.snapshot()
    result = dict(ready=[], terminal=[], pending=[], grading=[])
    for row in snap["attempts"]:
        key = Key(**row["key"])
        events = {e["event"]: e["value"] for e in row["events"]}
        calls = {cid: v for cid, v in snap["calls"].items() if v["key"] == row["key"]}
        pending = any(
            cid in snap["pending"] and not j.registered(cid, key, v["role"], v["phase"])
            for cid, v in calls.items()
        )
        pending |= not _linked(j, key, events, calls, items[key.case_id])
        if "attempt:complete" in events:
            _sealed(j, key, events)
        if "sandbox:created" in events:
            path = j.directory / ("attempt-" + _digest(asdict(key)))
            if path.exists() or path.is_symlink():
                endpoint = events.get("sandbox:loopback", {}).get("endpoint")
                with stopped(j, key, items[key.case_id], endpoint) as app:
                    apps[key] = app
                    if not _commands(app, events):
                        pending = True
                    elif not pending and _settled(app):
                        _confirm_unknown(app, events, calls)
                        _finish_saved(app, events)
                        if "attempt:unsettled" in events:
                            j.put(key, "reconcile:instance", events["sandbox:created"])
                    events = _events(j, key)
            elif "attempt:complete" not in events:
                pending = True
        elif key.role != "probe" and (
            calls
            or any(n.startswith(("chat:", "workflow:", "observation:", "facts:")) for n in events)
        ):
            pending = True
        if key.role == "probe" and not pending and not _terminal(events):
            _probe(j, key, events, calls)
            events = _events(j, key)
        if key.role == "probe" and not _terminal(events):
            pending |= "diagnosis:result" in events or any(
                v["state"] != "registered" for v in calls.values()
            )
        if key.role != "primary" and "diagnosis:claim" not in events:
            pending = True
        # A missing chat receipt with a matching original activity is recoverable by GET.
        known = {
            k: v
            for k, v in events.items()
            if not (
                k.startswith("chat:submit:") and key in apps and "attempt:complete" not in events
            )
        }
        pending |= uncertain(known)
        for i in (1, 2):
            sim = events.get(f"dialogue:simulate:{i}")
            if (
                sim
                and "dialogue:simulated:" + sim["question"] not in events
                and "attempt:complete" not in events
            ):
                cid = _digest(["simulate", asdict(key), i])
                if cid in calls and calls[cid]["state"] != "registered":
                    pending = True
        if pending:
            status = "pending"
        elif _terminal(events):
            status = "terminal"
        elif "attempt:complete" in events:
            status = "grading"
        else:
            status = "ready"
        result[status].append(row["key"])
    result["blocked"] = not ready or bool(result["pending"])
    return result


def reconcile(journal: Journal, manifest: Manifest) -> Obj:
    """Validate an existing published batch and classify work without starting a worker."""
    with exclusive(journal):
        bank = published(manifest)
        if (
            manifest != journal.manifest
            or freeze(manifest.profile, bank, manifest.keys, manifest.live) != manifest
        ):
            raise ValueError("changed evaluation")
        if (
            manifest.live
            and not inspect(bank, manifest.profile, manifest.keys, True, journal.cap)["live_ready"]
        ):
            raise ValueError("resume preflight failed")
        return _inspect(journal, {c.case_id: c for c in bank}, {})


def prepare(batch):
    """Use the same scheduler for the interrupted attempt and any unstarted work."""
    j = batch.journal
    plan = _inspect(j, batch.items, batch.apps)
    if plan["blocked"]:
        return False
    for raw in plan["ready"] + plan["grading"]:
        key = Key(**raw)
        events = _events(j, key)
        if key.role == "primary":
            if "attempt:intent" not in events and "attempt:complete" not in events:
                continue
            batch.attempt(key, continuing=True)
        else:
            source = Key(key.case_id, key.revision, "primary", events["diagnosis:claim"]["ordinal"])
            free = _events(j, source).get("diagnosis:free", {})
            if key.role not in free.get("eligible", ()):
                return False
            if key.role == "control" and "attempt:intent" in events:
                if "attempt:complete" not in events and issues(
                    batch.items[key.case_id], batch.profile, key.role, fixed=batch.fixed is not None
                ):
                    return False
                batch.attempt(key, continuing=True)
            else:
                snap = j.snapshot()
                # Recheck eligibility, excluding only the single slot already owned.
                available = snap | dict(
                    attempts=[r for r in snap["attempts"] if r["key"] != raw],
                    calls={cid: r for cid, r in snap["calls"].items() if r["key"] != raw},
                    pending=[],
                )
                if key not in select(available):
                    return False
                batch.extra(key, source, free)
        if j.snapshot()["pending"]:
            return False
    return True


def resume(
    journal: Journal, profile: Profile, bank: tuple[Case, ...], *, live=False, fixed=None
) -> Obj:
    """Explicitly opt in to continuing the frozen selection. No route or cap overrides."""
    from .runner import execute

    return execute(journal, profile, bank, live=live, fixed=fixed, resuming=True)
