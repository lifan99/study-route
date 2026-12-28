"""Task-local lineage. References live in chat_model_inputs; never store a second payload."""

import json
import sqlite3
from dataclasses import dataclass
from hashlib import sha256

from study_route.runtime import effects
from study_route.runtime.contracts import Conflict
from study_route.runtime.gateway import Failure, native_records
from study_route.workspace_files import writes

from . import chat_context, chat_web, course_history, tool_scope

# Distinguish an explicitly empty window from legacy refs without task provenance.
WINDOW = "task_window"


def key(tid: str, step: str) -> str:
    return json.dumps([tid, step], separators=(",", ":"))


def _digest(node, refs, parents):
    return sha256(json.dumps([node, refs, parents]).encode()).hexdigest()


def record(
    db: sqlite3.Connection, tid: str, step: str, inputs: tuple[str, ...], parents: tuple[str, ...]
) -> None:
    """Write once in the dispatch transaction. Only earlier steps of this task are parents."""
    row = db.execute("SELECT task_id FROM agent_task_turns WHERE turn_id=?", (tid,)).fetchone()
    if not row:
        raise Conflict("步骤没有关联的任务")
    edges = {p if p.startswith("[") else key(tid, p) for p in parents}
    if edges:
        redo, reused, _ = _scan(db, row[0], set(), live=True)
        if edges & redo:
            raise Failure("scope_changed")
        if not edges <= reused:
            raise Conflict("上游步骤不可用")
    # The file writer snapshots only the current turn's refs. Carry earlier
    # roots by identity, never by copying their evidence or citation grants.
    inherited = {"upstream:" + p for p in edges if json.loads(p)[0] != tid}
    refs = json.dumps(sorted(set(inputs) | inherited | {WINDOW}))
    upstream = json.dumps(sorted(edges))
    digest = _digest(key(tid, step), refs, upstream)
    # A confirmed unsent attempt releases its debit but leaves the exact
    # input window. Reuse it only after the same live-parent checks above.
    prior = db.execute(
        """SELECT i.refs,g.parents,g.digest,g.window_order=i.rowid
           FROM runtime_calls c JOIN runtime_call_attempts a USING(turn_id,step)
           LEFT JOIN chat_model_inputs i USING(turn_id,step)
           LEFT JOIN agent_task_inputs g USING(turn_id,step)
           WHERE c.turn_id=? AND c.step=? AND c.state='prepared'
             AND c.invalidated=0 AND c.checkpoint IS NULL
             AND a.attempt=c.attempts AND a.state='unsent'""",
        (tid, step),
    ).fetchone()
    if prior:
        if tuple(prior) != (refs, upstream, digest, 1):
            raise Failure("scope_changed")
        return
    db.execute("INSERT INTO chat_model_inputs VALUES(?,?,?)", (tid, step, refs))
    db.execute(
        """INSERT INTO agent_task_inputs(window_order,turn_id,step,parents,digest)
               VALUES(last_insert_rowid(),?,?,?,?)""",
        (tid, step, upstream, digest),
    )


@dataclass(frozen=True)
class Recovery:
    redo: set[str]
    reused: set[str]
    restart_at: str | None
    applied: set[str]
    pending: set[str]
    needs_revision: set[str]


def _rows(db, task_id):
    # Cross-check both sides and the model ledger. A lost edge must not look
    # like an independent root. Unplaceable calls invalidate the whole suffix.
    return db.execute(
        """
        WITH turns AS (SELECT turn_id FROM agent_task_turns WHERE task_id=?),
        nodes AS (
            SELECT turn_id,step FROM turns JOIN chat_model_inputs USING(turn_id)
            UNION SELECT turn_id,step FROM turns JOIN agent_task_inputs USING(turn_id)
            UNION SELECT turn_id,step FROM turns JOIN runtime_calls USING(turn_id)
              WHERE max_tokens>0 AND state='completed' AND checkpoint IS NOT NULL
        )
        SELECT n.turn_id,n.step,i.refs,g.parents,g.digest,c.state FROM nodes n
        JOIN agent_task_turns t USING(turn_id)
        LEFT JOIN runtime_calls c USING(turn_id,step)
        LEFT JOIN chat_model_inputs i USING(turn_id,step)
        LEFT JOIN agent_task_inputs g USING(turn_id,step)
        ORDER BY t.rowid,coalesce(i.rowid,g.window_order),i.rowid""",
        (task_id,),
    )


def _current(db, tid, refs, *, projection):
    scope = tool_scope.stored_scope(db, tid)
    # A proven self-replacement may leave a publishable answer, but does
    # not entitle a future decision to replay an earlier draft.
    if projection:
        refs = tool_scope.active_refs(db, tid, refs)
    ctx, _ = tool_scope.checked(db, scope, "resume", refs, viewer=scope)
    chat_context.check_task_editions(db, ctx, refs)
    chat_web.check_inputs(db, tid, refs)


def _scan(db, task_id, changed, *, live=False, projection=False, checking=None):
    redo, reused = set(), set()
    gap_turn = None
    last = None
    for tid, step, raw, parents, digest, state in _rows(db, task_id):
        node = key(tid, step)
        if gap_turn == tid or digest is None or _digest(node, raw, parents) != digest:
            gap_turn = tid
            redo.add(node)
            continue
        inputs = tuple(json.loads(raw))
        upstream = set(json.loads(parents))
        # Append-only order makes forward references and cycles untrustworthy.
        if not upstream <= (redo | reused):
            gap_turn = tid
        unfinished = not projection and state not in (None, "completed")
        if (
            gap_turn == tid
            or unfinished
            or upstream & redo
            or node in changed
            or changed.intersection(inputs)
        ):
            redo.add(node)
            continue
        # When the caller is validating the whole current turn, check its
        # complete input union once. Never delegate another turn's grants.
        if live and tid != checking:
            try:
                _current(db, tid, inputs, projection=projection)
            except Failure as exc:
                if exc.reason not in {"scope_changed", "egress_denied"}:
                    raise
                redo.add(node)
                continue
        reused.add(node)
        last = node
    return redo, reused, last


def invalidated(db: sqlite3.Connection, task_id: str, changed: set[str]) -> set[str]:
    return _scan(db, task_id, changed)[0]


def history_ref(db, tid):
    """Pin the source ledger of an actual assistant reply, even across task boundaries."""
    rows = [
        tuple(row)
        for row in db.execute(
            """SELECT i.step,i.refs,g.parents,g.digest FROM chat_model_inputs i
           LEFT JOIN agent_task_inputs g USING(turn_id,step)
           WHERE i.turn_id=? ORDER BY i.step""",
            (tid,),
        )
    ]
    if not rows or any(digest is None for _, _, _, digest in rows):
        raise Failure("scope_changed")
    return "assistant_history:" + tid + ":" + sha256(json.dumps(rows).encode()).hexdigest()


def history_inputs(db, refs):
    """Walk prior replies once per lineage. Avoid recursively replaying overlapping windows."""
    pending = {r for r in refs if r.startswith("assistant_history:")}
    records = {r for r in refs if r.startswith(course_history.RECORD)}
    seen = set()
    while pending:
        ref = pending.pop()
        if ref in seen:
            continue
        seen.add(ref)
        tid = ref.split(":")[1]
        if history_ref(db, tid) != ref:
            raise Failure("scope_changed")
        previous = tool_scope.recorded_refs(db, tid)
        pending.update(r for r in previous if r.startswith("assistant_history:"))
        records.update(r for r in previous if r.startswith(course_history.RECORD))
        yield (
            tid,
            tuple(
                r
                for r in previous
                if not r.startswith(("assistant_history:", course_history.RECORD))
            ),
        )
    # Recheck compacted student-only rows as well as the provenance of retained
    # replies. A changed or missing original must invalidate downstream results.
    course_history.check_records(db, records)


def inherited_inputs(db, tid, refs):
    """Reopen only ancestors of the frozen roots, excluding later steps and siblings."""
    roots = {ref.removeprefix("upstream:") for ref in refs if ref.startswith("upstream:")}
    if not roots:
        return
    task = db.execute("SELECT task_id FROM agent_task_turns WHERE turn_id=?", (tid,)).fetchone()
    if not task or not roots <= _scan(db, task[0], set())[1]:
        raise Failure("scope_changed")
    for origin, step, raw, parents, _, _ in reversed(list(_rows(db, task[0]))):
        node = key(origin, step)
        if node in roots:
            roots.remove(node)
            roots.update(json.loads(parents))
            yield origin, tuple(ref for ref in json.loads(raw) if not ref.startswith("upstream:"))
        if not roots:
            return
    raise Failure("scope_changed")


def current_result(raw, editions):
    """A query can be valid even though the returned page has since changed."""
    refs = list(raw if isinstance(raw, list) else raw["refs"])
    if isinstance(raw, dict) and (page := raw.get("information", {}).get("page_ref")):
        refs.append(page)
    return bool(refs) and all(editions.get(r["material_id"]) == r["version"] for r in refs)


def check_decision(db, viewer, tid, step):
    tool_scope.check_origin(db, viewer, tid, ("upstream:" + key(tid, step), WINDOW), None)


def reusable_passages(db, task, editions):
    """Do not seed a new segment from searches derived from a retired window."""
    _, live, _ = _scan(db, task["id"], set(), live=True)
    keep = set()
    for row in native_records(db, task):
        if row["before_consent"] or key(row["turn_id"], row["step"]) not in live:
            continue
        for child in row["children"]:
            if (
                child.get("channel") not in ("local", "read")
                or child["action_state"] != "completed"
            ):
                continue
            result = json.loads(child["result"])
            if current_result(result, editions):
                refs = result if isinstance(result, list) else result["refs"]
                keep.update(r["passage_id"] for r in refs)
    return keep


def _revisions(db, tid):
    """Cross-check delivered files against immutable intents before considering a revision."""
    expected = {r["effect_id"] for _, r in effects.applied(db, tid, tool="write_file")}
    proofs = list(writes.committed(db, tid))
    if {p["effect_id"] for p in proofs} != expected:
        raise Failure("external_result_unknown")
    latest = {p["file_id"]: p for p in proofs}
    for proof in latest.values():
        if proof["operation"] == "delete":
            continue
        refs = db.execute(
            "SELECT json_extract(draft,'$.refs') FROM runtime_effects WHERE effect_id=?",
            (proof["effect_id"],),
        ).fetchone()[0]
        try:
            _current(db, proof["turn_id"], tuple(json.loads(refs)), projection=True)
        except Failure as exc:
            if exc.reason not in {"scope_changed", "egress_denied"}:
                raise
            yield proof["effect_id"]


def recover(db: sqlite3.Connection, task_id: str) -> Recovery:
    """Return only stable IDs. Reconciliation precedes reconstruction, even after a gap."""
    applied, pending = effects.task_effects(db, task_id)
    for (tid,) in db.execute("SELECT turn_id FROM agent_task_turns WHERE task_id=?", (task_id,)):
        writes.require_known(db, tid)
    current = db.execute(
        "SELECT current_turn_id FROM agent_tasks WHERE id=?", (task_id,)
    ).fetchone()
    if not current:
        raise Conflict("任务不存在")
    revisions = set(_revisions(db, current[0]))
    return Recovery(*_scan(db, task_id, set(), live=True), applied, pending, revisions)


def require_current(db, tid, *, checking_union=False):
    """No stale answer, summary or derived history may leave the original turn."""
    task = db.execute("SELECT task_id FROM agent_task_turns WHERE turn_id=?", (tid,)).fetchone()
    if task:
        redo, _, _ = _scan(
            db, task[0], set(), live=True, projection=True, checking=tid if checking_union else None
        )
        if any(json.loads(node)[0] == tid for node in redo):
            raise Failure("scope_changed")
