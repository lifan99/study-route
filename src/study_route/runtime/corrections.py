"""Task-wide, single-use correction identities on the physical attempt ledger."""

import hashlib
import json
import re
import sqlite3
from typing import NoReturn

from . import ledger


def key(task: str, revision: int, stage: str, target: str, family: str) -> str:
    """Only pass a host-verified resource identity or the original omission set."""
    fields = dict(task=task, revision=revision, stage=stage, target=target, family=family)
    raw = json.dumps(fields, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _unknown() -> NoReturn:
    from .gateway import Failure

    raise Failure("external_result_unknown")


def _keys(values):
    if not isinstance(values, (list, tuple)) or not all(
        isinstance(k, str) and re.fullmatch("[0-9a-f]{64}", k) for k in values
    ):
        _unknown()
    return sorted(set(values))


def _settled_keys(raw, checkpoint, invalidated, attempt):
    try:
        keys = json.loads(raw) if raw is not None else []
        if keys != _keys(keys):
            _unknown()
        if invalidated:
            # Revocation removes the entire model payload, including its link.
            # Only a surviving physical receipt can attest to what was consumed.
            if checkpoint is not None or raw is None:
                _unknown()
            return keys
        data = json.loads(checkpoint) if checkpoint is not None else {}
    except (ValueError, TypeError, RecursionError):
        _unknown()
    if not isinstance(data, dict):
        _unknown()
    if keys or {"correction_keys", "attempt"} & data.keys():
        if (
            not keys
            or data.get("correction_keys") != keys
            or type(data.get("attempt")) is not int
            or data["attempt"] != attempt
        ):
            _unknown()
    return keys


def spent(db: sqlite3.Connection, task: str) -> frozenset[str]:
    """An unresolved or unplaceable charge cannot become another opportunity."""
    return _spent(db, task)


def _spent(db, task, *, claiming=None):
    # Walk both sides so that losing either half of a receipt fails closed.
    rows = db.execute(
        """WITH turns AS (SELECT turn_id FROM agent_task_turns WHERE task_id=?),
          slots AS (
            SELECT turn_id,step FROM runtime_calls JOIN turns USING(turn_id)
            UNION SELECT turn_id,step FROM runtime_call_attempts JOIN turns USING(turn_id)
          )
          SELECT s.turn_id,s.step,c.state,c.attempts,c.checkpoint,c.invalidated,
                 a.attempt,a.state,a.correction_keys
          FROM slots s LEFT JOIN runtime_calls c USING(turn_id,step)
          LEFT JOIN runtime_call_attempts a ON a.turn_id=s.turn_id
            AND a.step=s.step AND a.state<>'unsent'""",
        (task,),
    )
    used = set()
    for tid, step, state, attempts, checkpoint, invalidated, attempt, charge, raw in rows:
        if (tid, step, attempt) == claiming:
            continue
        if state in ("unknown", "sent") or charge == "held":
            _unknown()
        if ledger.is_action(step):
            continue
        if charge is not None and (
            charge != "settled" or state not in ("completed", "failed") or attempt != attempts
        ):
            _unknown()
        keys = _settled_keys(raw, checkpoint, invalidated, attempt)
        if used.intersection(keys):
            _unknown()
        used.update(keys)
    return frozenset(used)


def claim(db: sqlite3.Connection, tid: str, step: str, attempt: int, keys: tuple[str, ...]) -> None:
    """Called only inside the gateway's reservation transaction, before physical I/O."""
    from .gateway import Failure

    if not db.in_transaction:
        raise RuntimeError("需要在写入事务中预留")
    slot = (tid, step, attempt)
    task = db.execute(
        """SELECT t.task_id FROM agent_task_turns t JOIN runtime_calls c USING(turn_id)
           JOIN agent_tasks g ON g.id=t.task_id AND g.current_turn_id=t.turn_id
           WHERE t.turn_id=? AND c.step=? AND c.attempts=? AND c.state='sent'
             AND c.invalidated=0 AND c.checkpoint IS NULL""",
        slot,
    ).fetchone()
    if not task or ledger.is_action(step):
        _unknown()
    group = _keys(keys)
    if group and not _spent(db, task[0], claiming=slot).isdisjoint(group):
        raise Failure("budget_exhausted")
    # An explicit [] distinguishes a non-correction from lost attribution
    # on a fenced response. No change to the existing usage/price receipt.
    if not db.execute(
        """UPDATE runtime_call_attempts SET correction_keys=?
           WHERE turn_id=? AND step=? AND attempt=? AND state='held' AND correction_keys IS NULL""",
        (json.dumps(group), *slot),
    ).rowcount:
        _unknown()
    if group:
        db.execute(
            """UPDATE runtime_calls SET checkpoint=?
               WHERE turn_id=? AND step=? AND attempts=?""",
            (json.dumps(dict(correction_keys=group, attempt=attempt)), *slot),
        )


def confirmed_link(db, tid, step, attempt, keys):
    """Merge only the original claim, never arbitrary fields from a sent slot."""
    group = _keys(keys)
    link = dict(correction_keys=group, attempt=attempt)
    if not db.execute(
        """SELECT 1 FROM runtime_calls c JOIN runtime_call_attempts a USING(turn_id,step)
           WHERE c.turn_id=? AND c.step=? AND c.attempts=? AND a.attempt=c.attempts
             AND c.state='sent' AND a.state IN ('held','settled')
             AND c.checkpoint=? AND a.correction_keys=?""",
        (tid, step, attempt, json.dumps(link), json.dumps(group)),
    ).fetchone():
        _unknown()
    return link
