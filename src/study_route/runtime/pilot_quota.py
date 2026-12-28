"""A fixed per-owner trial allocation. Charges live only in runtime_call_attempts."""

import json
import sqlite3
from contextlib import contextmanager

from . import ledger


@contextmanager
def _transaction(db, *, write=False):
    if db.in_transaction:
        yield
        return
    with db:
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield


def installed(db: sqlite3.Connection) -> bool:
    """Only explicitly provisioned pilot databases opt in."""
    return any(row[1] == "pilot_cap" for row in db.execute("PRAGMA table_info(private_owner)"))


def _migrated(db):
    names = db.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
        AND name IN ('runtime_turns','runtime_calls','runtime_call_attempts')""").fetchone()[0]
    if names not in (0, 3):
        raise ValueError("试用账目不完整")
    return names == 3


def install(db: sqlite3.Connection, cap: int) -> None:
    """Provision before first use. A restart may only confirm the same allocation."""
    if type(cap) is not int or not 0 <= cap < 2**63:
        raise ValueError("试用上限应为非负整数")
    with _transaction(db, write=True):
        if installed(db):
            if read(db)["cap"] != cap:
                raise ValueError("不能改变已分配的试用额度")
            return
        if (
            not db.execute("PRAGMA table_info(private_owner)").fetchone()
            or not db.execute(
                "SELECT 1 FROM private_owner WHERE singleton=1 AND enabled=1"
            ).fetchone()
        ):
            raise ValueError("请先分配私人空间")
        if _migrated(db) and db.execute("SELECT 1 FROM runtime_turns LIMIT 1").fetchone():
            raise ValueError("请为试用新建私人空间")
        db.execute("""ALTER TABLE private_owner ADD COLUMN pilot_cap INTEGER NOT NULL DEFAULT 0
                      CHECK(typeof(pilot_cap)='integer' AND pilot_cap>=0)""")
        db.execute("UPDATE private_owner SET pilot_cap=? WHERE singleton=1", (cap,))


def _remote(step):
    return not ledger.is_action(step) or step.partition(".")[0] == "external"


def _model_quote(prices, price, max_tokens, bound):
    from .task_budget import Quote

    try:
        if price not in prices:
            prices[price] = Quote(**json.loads(price or "{}"))
        quote = prices[price]
    except (ValueError, TypeError):
        raise ValueError("缺少试用报价") from None
    if type(max_tokens) is not int or max_tokens <= 0 or quote.cost(max_tokens) != bound:
        raise ValueError("试用报价与预留不符")
    return quote


def _summarize(db, report):
    # A legacy or damaged slot with no matching attempt is never a free send.
    missing = db.execute("""SELECT step FROM runtime_calls c
        WHERE (attempts>0 OR state IN ('sent','unknown','completed')) AND NOT EXISTS (
          SELECT 1 FROM runtime_call_attempts a
          WHERE a.turn_id=c.turn_id AND a.step=c.step AND a.attempt=c.attempts)""")
    if any(_remote(step) for (step,) in missing):
        raise ValueError("缺少试用发送记录")
    prices = {}
    for step, state, max_tokens, price, bound, cost, raw in db.execute(
        "SELECT step,state,max_tokens,quote,reserved,charged,usage FROM runtime_call_attempts"
    ):
        if not _remote(step):
            continue
        if type(bound) is not int or bound < 0:
            raise ValueError("缺少试用报价")
        quote = None if ledger.is_action(step) else _model_quote(prices, price, max_tokens, bound)
        counts = json.loads(raw or "{}")
        if (
            state == "unsent"
            and cost is None
            and isinstance(counts, dict)
            and len(counts) == 1
            and counts.get("sent") is False
        ):
            report["unsent"] += 1
            continue
        if state == "held" and cost is None:
            report["held"] += bound
            report["held_sends"] += 1
        elif state == "settled" and type(cost) is int and 0 <= cost <= bound:
            if cost != (quote.receipt(max_tokens, counts) if quote else bound):
                raise ValueError("试用费用与回执不符")
            report["charged"] += cost
            report["settled_sends"] += 1
            if quote:
                report["prompt_tokens"] += counts["prompt_tokens"]
                report["completion_tokens"] += counts["completion_tokens"]
        else:
            raise ValueError("无法核实试用账目")
        report["physical_sends"] += 1
    report["remaining"] -= report["charged"] + report["held"]
    if report["remaining"] < 0:
        raise ValueError("试用账目超出分配额度")


def read(db: sqlite3.Connection) -> dict[str, int]:
    """Estimate spend from stored quotes in integer micro-units.

    physical_sends counts held intents conservatively until proven unsent.
    Token counts only include settled model calls.
    """
    with _transaction(db):
        if not installed(db):
            raise ValueError("未分配试用额度")
        row = db.execute("SELECT pilot_cap FROM private_owner WHERE singleton=1").fetchone()
        if not row or type(row[0]) is not int or row[0] < 0:
            raise ValueError("无法核实试用额度")
        report = dict(
            cap=row[0],
            charged=0,
            held=0,
            remaining=row[0],
            physical_sends=0,
            settled_sends=0,
            held_sends=0,
            unsent=0,
            prompt_tokens=0,
            completion_tokens=0,
        )
        if _migrated(db):
            _summarize(db, report)
        return report


def permits(db: sqlite3.Connection, tid: str, bound: int | None) -> bool:
    """Under the existing send writer, intersect the task and owner ceilings."""
    if not installed(db):
        return True
    if not db.in_transaction or type(bound) is not int or bound < 0:
        return False
    # The normal gateway rechecks all original dependencies. Revision zero is
    # the personal edition's implicit default. Every pilot request needs an
    # explicit grant and its own pinned recipient revision, including plain text.
    grant = db.execute(
        """SELECT 1 FROM private_owner o CROSS JOIN runtime_turns t
        JOIN runtime_chat_context c ON c.turn_id=t.id
        JOIN chat_recipients r ON r.project_id=t.project_id
        JOIN runtime_gateway_scopes g ON g.turn_id=t.id
        WHERE o.singleton=1 AND o.enabled=1 AND t.id=? AND t.capability='chat'
          AND r.enabled=1 AND r.revision>0 AND g.dispatch_blocker IS NULL
          AND json_extract(g.selection,'$[#-1].recipient_revision')
              =json_extract(c.context,'$.tool_scope.revision')
          AND json_type(c.context,'$.tool_scope.private')='true'
          AND json_type(c.context,'$.tool_scope.demo')='false'
          AND json_extract(c.context,'$.tool_scope.tid')=t.id
          AND json_extract(c.context,'$.tool_scope.pid')=t.project_id
          AND json_extract(c.context,'$.tool_scope.recipient')=r.recipient
          AND json_extract(c.context,'$.tool_scope.route')=g.route_id""",
        (tid,),
    ).fetchone()
    if not grant:
        return False
    try:
        left = read(db)["remaining"]
    except ValueError:
        return False
    return left > 0 and bound <= left
