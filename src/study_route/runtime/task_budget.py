"""Task-wide admission and per-attempt cost receipts under the existing SQLite writer."""

import json
from dataclasses import asdict, dataclass, replace

from . import ledger, pilot_quota
from .contracts import Conflict
from .ledger import Limits
from .tool_budget import CHAT_LIMITS, stage_cap


def _amount(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


@dataclass(frozen=True)
class Quote:
    """Server-guaranteed maximum billable input and integer micro-units per token."""

    max_input_tokens: int
    input_microunits: int
    output_microunits: int

    def __post_init__(self):
        if not all(map(_amount, asdict(self).values())) or not self.max_input_tokens:
            raise ValueError("无效的模型计费上界")

    def cost(self, output, prompt=None):
        return (
            self.max_input_tokens if prompt is None else prompt
        ) * self.input_microunits + output * self.output_microunits

    def receipt(self, max_tokens: int, usage: dict) -> int | None:
        """Only a complete, consistent token split can replace a priced hold."""
        if not isinstance(usage, dict) or usage.get("sent", True) is not True:
            return None
        prompt, output = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if (
            not _amount(prompt)
            or not _amount(output)
            or prompt > self.max_input_tokens
            or output > max_tokens
        ):
            return None
        total = usage.get("total_tokens", prompt + output)
        if not _amount(total) or total != prompt + output:
            return None
        return self.cost(output, prompt)


def _task(db, task_id):
    row = db.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise KeyError("任务不存在")
    return row


def _used(db, task_id, excluding=None):
    searches, models, _, external, actions = ledger.totals(db, task_id=task_id, excluding=excluding)
    return dict(
        max_model_calls=models, max_searches=searches, max_external=external, max_actions=actions
    )


def configure(db, task_id: str, limits: Limits, *, max_microunits: int | None = None):
    """Apply explicit task limits at admission or a user-authorized, stopped boundary."""
    task = _task(db, task_id)
    if task["state"] not in ("queued", "waiting_input", "interrupted") or task["pending"]:
        raise Conflict("请先暂停任务")
    if (
        limits.stage_output_tokens > CHAT_LIMITS.stage_output_tokens
        or limits.turn_output_tokens > CHAT_LIMITS.turn_output_tokens
    ):
        raise Conflict("超出单回合上限")
    used = _used(db, task_id)
    if any(getattr(limits, k) < v for k, v in used.items()):
        raise Conflict("额度不足以覆盖已有用量")
    if max_microunits is None:
        max_microunits = task["max_microunits"]
    if max_microunits is not None:
        charged, reserved, _ = billing(db, task_id)
        priced = db.execute(
            """SELECT count(*) FROM runtime_call_attempts JOIN agent_task_turns USING(turn_id)
            WHERE task_id=? AND reserved IS NOT NULL AND state<>'unsent'""",
            (task_id,),
        ).fetchone()[0]
        if (
            not _amount(max_microunits)
            or charged is None
            or charged + reserved > max_microunits
            or priced < used["max_model_calls"] + used["max_external"]
        ):
            raise Conflict("缺少报价或金额不足")
    db.execute(
        "UPDATE agent_tasks SET budget=?,max_microunits=? WHERE id=?",
        (json.dumps(asdict(limits)), max_microunits, task_id),
    )


def configure_requested(db, task_id, requested, cap):
    """Only server configuration may set a price. Changes retain omitted ceilings."""
    task = _task(db, task_id)
    initial = Limits(**json.loads(task["budget"])) if task["budget"] else cap.ports.limits
    values = requested.model_dump(exclude_none=True) if requested else {}
    amount = values.pop("max_microunits", task["max_microunits"])
    if amount is not None and cap.quote is None:
        raise Conflict("当前渠道没有可确认的计费上界")
    configure(db, task_id, replace(initial, **values), max_microunits=amount)


def remaining(db, task_id: str) -> Limits:
    """Counts span all turns. Output ceilings remain per stage and per turn."""
    return _left(db, _task(db, task_id))


def _left(db, task, excluding=None):
    limits = Limits(**json.loads(task["budget"])) if task["budget"] else CHAT_LIMITS
    spent = _used(db, task["id"], excluding)
    return replace(limits, **{k: max(0, getattr(limits, k) - v) for k, v in spent.items()})


def billing(db, task_id: str) -> tuple[int | None, int, bool]:
    """Known cost, unresolved upper bounds and whether a bill is outstanding."""
    charged = held = 0
    pending = unpriced = False
    for step, state, cost, bound in db.execute(
        """SELECT step,state,charged,reserved FROM runtime_call_attempts
        JOIN agent_task_turns USING(turn_id) WHERE task_id=?""",
        (task_id,),
    ):
        if state == "held":
            pending = True
            held += bound or 0
        elif cost is not None:
            charged += cost
        elif state == "settled" and (not ledger.is_action(step) or step.startswith("external.")):
            unpriced = True
    return None if unpriced else charged, held, pending


def unsettled(db, task_id: str) -> bool:
    """A usage receipt alone does not establish the result of an interrupted send."""
    return billing(db, task_id)[2] or bool(
        db.execute(
            """SELECT 1 FROM runtime_calls JOIN agent_task_turns USING(turn_id)
            WHERE task_id=? AND state IN ('sent','unknown') LIMIT 1""",
            (task_id,),
        ).fetchone()
    )


def report(db, task):
    """A pending unpriced request has no certified upper bound or settled bill."""
    key = task["id"]
    charged, reserved, pending = billing(db, key)
    if (
        pending
        and db.execute(
            """SELECT 1 FROM runtime_call_attempts JOIN agent_task_turns USING(turn_id)
           WHERE task_id=? AND state='held' AND reserved IS NULL LIMIT 1""",
            (key,),
        ).fetchone()
    ):
        reserved = None
        if not charged:
            charged = None
    return dict(
        limits=json.loads(task["budget"] or "{}"),
        remaining=asdict(remaining(db, key)),
        max_microunits=task["max_microunits"],
        charged_microunits=charged,
        reserved_microunits=reserved,
        billing_pending=pending,
    )


def _initial(db, task_id):
    return db.execute(
        """SELECT turn_id FROM agent_task_turns WHERE task_id=?
        ORDER BY rowid LIMIT 1""",
        (task_id,),
    ).fetchone()[0]


def release(db, task_id: str, tid: str, *, progress: str, receipt: str) -> bool:
    """T10 supplies the stable ID of a newly verified fact, never free model text."""
    if (
        progress not in ("evidence", "subgoal", "unblocked")
        or not isinstance(receipt, str)
        or not receipt.strip()
    ):
        return False
    task = _task(db, task_id)
    if (
        task["current_turn_id"] != tid
        or _initial(db, task_id) == tid
        or unsettled(db, task_id)
        or not remaining(db, task_id).max_model_calls
    ):
        return False
    return bool(
        db.execute(
            """INSERT OR IGNORE INTO agent_task_segments
        SELECT turn_id, task_id, ?, ? FROM agent_task_turns JOIN runtime_turns ON id=turn_id
        WHERE task_id=? AND turn_id=? AND project_id=? AND phase='queued' AND generation=0""",
            (progress, receipt.strip(), task_id, tid, task["project_id"]),
        ).rowcount
    )


def effective(db, tid, limits):
    """Intersect per-turn ceilings with task credit without subtracting this turn twice."""
    task = db.execute(
        """SELECT a.* FROM agent_tasks a JOIN agent_task_turns t ON a.id=t.task_id
        WHERE t.turn_id=? AND a.current_turn_id=t.turn_id""",
        (tid,),
    ).fetchone()
    if not task or (
        tid != _initial(db, task["id"])
        and not db.execute(
            "SELECT 1 FROM agent_task_segments WHERE task_id=? AND turn_id=?", (task["id"], tid)
        ).fetchone()
    ):
        return Limits(0, 0, 0, 0, 0, 0)
    return limits.restricted_by(CHAT_LIMITS).restricted_by(_left(db, task, excluding=tid))


def stage(step):
    name = step.partition(".")[0]
    return name if name in {"answer", "verify", "vision", "plan"} else "decide"


def _closing_cost(quote, limits, calls, reserved, *, answer, verify):
    """Price each remaining request at its own admissible cap, including its input."""
    cost = 0
    if answer:
        cap = stage_cap(limits, calls, reserved, "answer", verify=verify)
        if not cap:
            return None
        cost += quote.cost(cap)
        calls += 1
        reserved += cap
    if verify:
        cap = stage_cap(limits, calls, reserved, "verify")
        if not cap:
            return None
        cost += quote.cost(cap)
    return cost


def reserve(db, tid: str, step: str, attempt: int, units: dict) -> bool:
    """Reserve after ownership checks, inside the same writer as the runtime_calls slot."""
    if not db.in_transaction:
        raise RuntimeError("需要在写入事务中预留")
    task = db.execute("SELECT * FROM agent_tasks WHERE current_turn_id=?", (tid,)).fetchone()
    if not task or type(attempt) is not int:
        return False
    previous, used = db.execute(
        """SELECT coalesce(max(attempt),0),count(*) FILTER(WHERE state<>'unsent')
        FROM runtime_call_attempts WHERE turn_id=? AND step=?""",
        (tid, step),
    ).fetchone()
    if attempt != previous + 1 or (used and step.partition(".")[0] != "search"):
        return False
    old = ledger.call(db, tid, step)
    if not previous and old and old["attempts"]:
        return False
    limits = effective(db, tid, ledger.pinned_limits(ledger.scope(db, tid)))
    if live := units.get("limits"):
        limits = limits.restricted_by(live)
    searches, calls, tokens, external, actions = ledger.totals(db, tid)
    channel = step.partition(".")[0]
    model = not ledger.is_action(step)
    remote = model or channel == "external"
    quote = units.get("quote")
    cap = units.get("max_tokens", 0)
    cost = closing = None
    if model:
        kind = stage(step)
        verify = units.get("verify", True)
        if (
            type(verify) is not bool
            or type(cap) is not int
            or cap <= 0
            or cap > stage_cap(limits, calls, tokens, kind, verify=verify)
        ):
            return False
        if quote is not None:
            if not isinstance(quote, Quote):
                return False
            cost = quote.cost(cap)
            closing = _closing_cost(
                quote,
                limits,
                calls + 1,
                tokens + cap,
                answer=kind not in {"answer", "verify"},
                verify=verify and kind != "verify",
            )
    else:
        if (
            cap
            or (not used and actions >= limits.max_actions)
            or (channel == "external" and external >= limits.max_external)
            or (channel == "search" and searches >= limits.max_searches)
        ):
            return False
        if remote:
            cost = units.get("external_microunits")
            if isinstance(quote, Quote):
                closing = _closing_cost(quote, limits, calls, tokens, answer=True, verify=True)
    if remote:
        charged, held, pending = billing(db, task["id"])
        ceiling = task["max_microunits"]
        if pending or (cost is not None and not _amount(cost)):
            return False
        if ceiling is not None and (
            cost is None
            or closing is None
            or charged is None
            or charged + held + cost + closing > ceiling
        ):
            return False
        if not pilot_quota.permits(db, tid, cost):
            return False
    db.execute(
        """INSERT INTO runtime_call_attempts(turn_id,step,attempt,state,max_tokens,quote,reserved)
        VALUES(?,?,?,?,?,?,?)""",
        (
            tid,
            step,
            attempt,
            "held" if remote else "settled",
            cap,
            json.dumps(asdict(quote)) if model and quote else None,
            cost,
        ),
    )
    return True


def settle(db, tid: str, step: str, attempt: int, usage: dict | None) -> None:
    """A single final receipt releases the bound. Ambiguity leaves the full amount held."""
    if not isinstance(usage, dict) or type(attempt) is not int:
        return
    key = (tid, step, attempt)
    row = db.execute(
        """SELECT * FROM runtime_call_attempts
        WHERE turn_id=? AND step=? AND attempt=? AND state='held'""",
        key,
    ).fetchone()
    if not row:
        return
    state = "settled"
    cost = row["reserved"]
    complete_partial = False
    if usage.get("sent") is False and len(usage) == 1:
        # Only a trusted transport/reconciler may assert this. Preserve the physical
        # attempt sequence, but release the call slot for the next owner.
        # Reaping a stopped worker changes sent to unknown. Only clear this
        # attempt's debit, leaving the turn and its ownership fence untouched.
        if (
            ledger.call(db, tid, step)
            and not db.execute(
                """UPDATE runtime_calls SET state='prepared',max_tokens=0,checkpoint=NULL
               WHERE turn_id=? AND step=? AND attempts=?
                 AND state IN ('sent','unknown') AND usage='{}'""",
                key,
            ).rowcount
        ):
            return
        state = "unsent"
        cost = None
    elif not ledger.is_action(step):
        prompt, output = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if row["quote"]:
            # Late reconciliation must respect partial counters observed by the
            # original transport, even after its owner was stopped.
            prior = ledger.call(db, tid, step)
            if prior:
                partial = json.loads(prior["usage"])
                if prior["attempts"] != attempt or any(
                    usage.get(k, v) != v for k, v in partial.items()
                ):
                    return
                usage = partial | usage
            quote = Quote(**json.loads(row["quote"]))
            cost = quote.receipt(row["max_tokens"], usage)
            if cost is None:
                return
            complete_partial = prior is not None and partial != usage
        elif not (_amount(usage.get("total_tokens")) or (_amount(prompt) and _amount(output))):
            return
    updated = db.execute(
        """UPDATE runtime_call_attempts SET state=?,charged=?,usage=?
        WHERE turn_id=? AND step=? AND attempt=? AND state='held'""",
        (state, cost, json.dumps(usage), *key),
    )
    if updated.rowcount and complete_partial:
        db.execute(
            "UPDATE runtime_calls SET usage=? WHERE turn_id=? AND step=? AND attempts=?",
            (json.dumps(usage), *key),
        )
