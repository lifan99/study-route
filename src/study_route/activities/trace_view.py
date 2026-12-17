"""The only private trace projection. Reopen all dependencies under one business snapshot."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path

from study_route.db import DATABASE
from study_route.runtime import ledger
from study_route.runtime.gateway import Failure
from study_route.runtime.service import TurnService
from study_route.tracing.redact import packet_for
from study_route.tracing.store import TraceStore, _digest

from . import chat_trace, tool_scope

_INVALID = (Failure, KeyError, ValueError, TypeError, IndexError, AttributeError, RecursionError)


@contextmanager
def _snapshot(db, store):
    own = not db.in_transaction
    if own:
        db.execute("BEGIN")
    try:
        if Path(db.execute("PRAGMA database_list").fetchone()[2]) != store.root / DATABASE:
            raise ValueError("追踪与业务库不匹配")
        yield
    finally:
        if own:
            db.rollback()


def _require(condition):
    if not condition:
        raise Failure("scope_changed")


def _scope(db, runtime, project, session, turn):
    row = db.execute(
        """SELECT t.*, a.request_id,a.spec,a.output,c.context,a.rowid AS position
        FROM runtime_turns t JOIN activity_runs a ON t.project_id=a.project_id AND t.id=a.id
        JOIN runtime_chat_context c ON c.turn_id=t.id
        JOIN session_libraries s ON s.project_id=t.project_id AND s.session_id=json_extract(a.spec,'$.session_id')
        WHERE t.id=? AND t.project_id=? AND s.session_id=? AND t.capability='chat'
        AND a.activity='chat' AND a.engine_version=2""",
        (turn, project, session),
    ).fetchone()
    _require(row and session and runtime.can_resume_chat(db, row))
    gateway = runtime.capabilities["chat"].ports
    ctx = json.loads(row["context"])
    _require(not gateway.shared_demo and ctx["session_id"] == session)
    sources = json.loads(row["sources"])
    visibility = runtime.saved_visibility(
        db, project, turn, sources, output=json.loads(row["output"])
    )
    if not visibility.answer_visible:
        raise Failure(visibility.scope if visibility.scope != "visible" else "unavailable")
    pinned = ledger.scope(db, turn)
    editions = json.loads(pinned["editions"])
    _require(editions == ctx["editions"])
    # Library grants can legitimately keep an old version readable for chat.
    # Debug copies have the stronger requirement that it is still the current edition.
    if editions:
        current = dict(
            db.execute(
                """SELECT id,version FROM current_materials
            WHERE id IN (SELECT key FROM json_each(?))""",
                (pinned["editions"],),
            )
        )
        if current != editions:
            raise Failure("version_changed")
    evidence = ledger.evidence(db, turn)
    passages = chat_trace.checked_read(db, project, turn, gateway, pinned, evidence)
    inputs = {
        step: json.loads(refs)
        for step, refs in db.execute(
            "SELECT step,refs FROM chat_model_inputs WHERE turn_id=?", (turn,)
        )
    }
    _require(ctx.get("tool_scope"))
    active = {
        step
        for (step,) in db.execute(
            "SELECT step FROM runtime_calls WHERE turn_id=? AND attempts>0", (turn,)
        )
        if not ledger.is_action(step) and not step.startswith("vision.")
    }
    _require(active == inputs.keys())
    ids = ctx["history_ids"]
    _require(len(ids) == len(ctx["history"]))
    return row, ctx, inputs, {p["passage_id"]: p for p in passages}


def _checked(db, runtime, project, session, turn):
    root = _scope(db, runtime, project, session, turn)
    pending = [root]
    seen = {turn: root[0]["position"]}
    # A later request may use a prior answer without repeating its refs. Bind
    # the entire prior receipt chain, including uncited inputs of each ancestor.
    lineage = {}
    while pending:
        row, ctx, inputs, passages = pending.pop()
        for refs in inputs.values():
            _require(isinstance(refs, list))
            for ref in refs:
                if ref.startswith("passage:"):
                    _require(ref[8:] in passages)
                if ref.startswith("history:"):
                    _require(ref[8:] in ctx["history_ids"])
        for previous in ctx["history_ids"]:
            if previous not in seen:
                prior = _scope(db, runtime, project, session, previous)
                ancestor = prior[0]
                _require(ancestor["phase"] == "completed")
                seen[previous] = ancestor["position"]
                lineage[previous] = _digest(
                    (ancestor["context"], ancestor["spec"], ancestor["output"], prior[2])
                )
                pending.append(prior)
            _require(seen[previous] < row["position"])
    return *root, _digest(lineage)


def _proof(row, inputs, step, lineage):
    return _digest((row["context"], row["spec"], inputs[step], lineage))


def sink_for_turn(
    runtime: TurnService,
    store: TraceStore,
    project: str,
    session: str,
    request: str,
    *,
    detail: Callable[[], bool] | None = None,
):
    """The controller pins the enable epoch before dispatch. No shared business connection."""

    def proof(key, state, data):
        with closing(runtime.open_db()) as db, _snapshot(db, store):
            row, ctx, inputs, passages, lineage = _checked(
                db, runtime, project, session, key.turn_id
            )
            call = ledger.call(db, key.turn_id, key.step)
            _require(row["request_id"] == request and row["phase"] == "running")
            _require(
                call and call["generation"] == key.generation and call["attempts"] == key.attempt
            )
            if state == "attempted":
                packet = packet_for(data)
                _require(packet["prompt"] == row["prompt"])
                history = packet.get("history", [])
                if history:
                    _require(history == ctx["history"][-len(history) :])
                _require(list(tool_scope.packet_refs(db, key.turn_id, packet)) == inputs[key.step])
                for part in packet["passages"]:
                    _require(passages[part["id"]]["text"].startswith(part["text"]))
            return _proof(row, inputs, key.step, lineage)

    return store._bind(project, session, request, detail, proof)


def _event(row, inputs, passages, lineage, record):
    _require(record["request"] == _digest(row["request_id"]))
    event = {k: record[k] for k in ("step", "generation", "attempt", "state")}
    summary = json.loads(record["summary"])
    event["summary"] = summary
    if record["conflict"]:
        return event | {"state": "unknown"}
    # Never borrow a receipt from another model step, even after snapshot expiry.
    step_refs = set(inputs.get(record["step"], ()))
    for result in summary.get("tool_results", []):
        slot = result["slot"]
        _require(f"slot:{slot}" in step_refs)
        _require(all(f"ref:{slot}:{ref}" in step_refs for ref in result["refs"]))
    for hit in summary.get("passages", []):
        _require("passage:" + hit["id"] in step_refs)
        actual = passages[hit["id"]]
        for key in ("material_id", "version", "page"):
            _require(hit.get(key, actual[key]) == actual[key])
            hit[key] = actual[key]
        text = actual["text"]
        _require(
            len(text) >= hit["length"]
            and sha256(text[: hit["length"]].encode()).hexdigest() == hit["sha256"]
        )
        hit["truncated"] = hit.get("truncated", False) or hit["length"] < len(text)
    if record["detail"]:
        _require(record["proof"] == _proof(row, inputs, record["step"], lineage))
        if row["phase"] != "canceled":
            event["detail"] = json.loads(record["detail"])
    return event


def read_turn(
    db: sqlite3.Connection,
    runtime: TurnService,
    store: TraceStore,
    project: str,
    session: str,
    turn: str,
    *,
    discard_invalid: bool = True,
) -> dict:
    """Only the running app can distinguish revocation from missing offline capabilities."""
    base = {
        "schema": 1,
        "project_id": project,
        "session_id": session,
        "turn_id": turn,
        "events": [],
        "steps": [],
        "evidence": "unknown",
        "delivery": {},
    }
    with _snapshot(db, store):
        records = store._events(project, session, turn)
        if not records:
            return base | {"status": "unrecorded"}
        try:
            row, _, inputs, passages, lineage = _checked(db, runtime, project, session, turn)
            events = [_event(row, inputs, passages, lineage, r) for r in records]
            public = chat_trace.process(
                db,
                project,
                turn,
                state=row["phase"],
                visible="visible",
                gateway=runtime.capabilities["chat"].ports,
                engine=2,
            )
            _require(public["status"] == "recorded")
            # No cached name, excerpt or answer may bypass the detail lifetime.
            for step in public["steps"]:
                step["sources"] = [
                    {k: r[k] for k in ("material_id", "version", "passage_id", "page")}
                    for r in step["sources"]
                ]
            return base | {
                "status": "recorded",
                "request_id": row["request_id"],
                "events": events,
                "steps": public["steps"],
                "evidence": "recorded" if passages else "empty",
                "delivery": {"phase": row["phase"], "reason": row["reason"]},
            }
        except _INVALID as exc:
            if discard_invalid:
                store._discard(_digest([project, session]), turn)
            return base | {
                "status": "version_changed"
                if getattr(exc, "reason", None) == "version_changed"
                else "unavailable"
            }


def prune_invalid(db: sqlite3.Connection, runtime: TurnService, store: TraceStore) -> int:
    """Recheck retained turns, including ones whose session is gone. Never renew retention."""
    removed = 0
    for scope, turn in store._turns():
        with _snapshot(db, store):
            try:
                project, session = db.execute(
                    """SELECT project_id,json_extract(spec,'$.session_id')
                    FROM activity_runs WHERE id=?""",
                    (turn,),
                ).fetchone()
                _require(scope == _digest([project, session]))
                row, _, inputs, passages, lineage = _checked(db, runtime, project, session, turn)
                for record in store._events(project, session, turn):
                    _event(row, inputs, passages, lineage, record)
            except _INVALID:
                removed += store._discard(scope, turn)
    return removed
