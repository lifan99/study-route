"""Private delivery diagnostics on the original model step, never on a tool result."""

import sqlite3

from . import ledger, task_budget, task_commands
from .contracts import Conflict

_OUTPUT_ERRORS = {"model_output_invalid", "model_output_truncated", "model_refused"}
_REASONS = {
    "native": _OUTPUT_ERRORS,
    "bind": {"invalid_arguments", "rejected"},
    "answer_shape": {"model_output_invalid", "claim_count"},
    "source": {"missing", "invalid", "outside_window", "unavailable"},
    "verify_shape": _OUTPUT_ERRORS,
    "verify_coverage": {"incomplete"},
    "verdict": {"unsupported", "partial", "off_topic"},
    "publish": {"scope_changed", "egress_denied", "rejected"},
}


def mark(
    db: sqlite3.Connection,
    tid: str,
    step: str,
    stage: str,
    reason: str,
    used: int,
    *,
    generation: int | None = None,
) -> None:
    """Check the writer's lease independently of the original settled attempt."""
    if reason not in _REASONS.get(stage, ()) or type(used) is not int or used not in (0, 1):
        return
    if not step.startswith(("plan.", "answer.", "verify.")):
        return
    if generation is None:
        # Only the original dispatch can fail while processing its own response.
        call = ledger.call(db, tid, step)
        if not call:
            return
        generation = call["generation"]
    try:
        task = task_commands.boundary(db, tid, generation)
    except Conflict:
        return
    if task_budget.billing(db, task["id"])[2]:
        return
    # Only a freshly failed call has no domain response to annotate. A completed
    # call with a NULL checkpoint was fenced and must remain unreadable.
    db.execute(
        """UPDATE runtime_calls AS c SET checkpoint=json_set(
              CASE WHEN state='completed' THEN checkpoint
                   WHEN json_type(checkpoint,'$.correction_keys')='array'
                   THEN json_object('correction_keys',json_extract(checkpoint,'$.correction_keys'),
                                    'attempt',json_extract(checkpoint,'$.attempt'))
                   ELSE '{}' END,
              '$.issue',json_object('stage',?,'reason',?,'used',?))
           WHERE turn_id=? AND step=? AND invalidated=0
             AND (state='failed' OR (state='completed' AND json_valid(checkpoint)))
             AND EXISTS (SELECT 1 FROM runtime_call_attempts a
                 WHERE a.turn_id=c.turn_id AND a.step=c.step
                   AND a.attempt=c.attempts AND a.state='settled')""",
        (stage, reason, used, tid, step),
    )
