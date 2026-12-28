"""Bounded projections of the original conversation. No generated summaries."""

import json
from hashlib import sha256

from study_route.runtime.gateway import Failure

MAX_HISTORY_CHARS = 6000
RECORD = "history_record:"


def without_reply(pair):
    """Keep the original prompt, any replacement goal and paired clarifications intact."""
    return {k: v for k, v in pair.items() if k != "reply"}


def _width(item):
    # Include the comma/space or outer list brackets, using the old history encoder.
    return len(json.dumps(item, ensure_ascii=False)) + 2


class Window:
    """Walk back from the immediate parent. Stop at the first missing student turn."""

    def __init__(self, seed):
        self.seed = seed
        self.ids = []
        self.pairs = []
        self.quotes = []
        self.owners = []
        self.remaining = MAX_HISTORY_CHARS - 2
        self.abbreviating = False

    def append(self, tid, pair, cited):
        if tid in self.ids:
            raise Failure("scope_changed")
        quotes = []
        passages = set()
        for ref, quote in cited:
            passages.add(ref["passage_id"])
            item = {"passage_id": ref["passage_id"], "quote": quote}
            if len(quote) <= 1600 and item not in self.quotes and item not in quotes:
                quotes.append(item)
        size = _width(pair) + sum(map(_width, quotes))
        if quotes and not self.quotes:
            # The first quote replaces the two empty-list brackets reserved at startup.
            size -= 2
        if self.abbreviating or size > self.remaining or len(set(self.seed) | passages) > 5:
            # An old lecture and the adopted quotations go away together. Never
            # let a partial reply or a summary masquerade as the original answer.
            self.abbreviating = True
            pair = without_reply(pair)
            quotes, cited = [], []
            size = _width(pair)
            if size > self.remaining:
                return False
        self.ids.append(tid)
        self.pairs.append(pair)
        self.quotes.extend(quotes)
        # One-based distances from the newest turn survive suffix trimming.
        self.owners.extend([len(self.ids)] * len(quotes))
        self.remaining -= size
        for ref, _ in cited:
            self.seed.setdefault(ref["passage_id"], ref)
        return True


def retained_quotes(frozen, history):
    if not frozen or not frozen.get("quote_owners"):
        return []
    return [
        quote
        for quote, depth in zip(frozen["previous_quotes"], frozen["quote_owners"], strict=True)
        if 0 < depth <= len(history) and history[-depth].get("reply")
    ]


def _has_reply(row):
    # Only structured exchanges can be shortened. Other history is indivisible.
    return isinstance(row, dict) and "reply" in row


def fit(packet, fits, frozen):
    """A smaller final tool window may omit old lectures before losing corrections."""
    rows = packet["history"] = list(packet.get("history", ()))
    quotes = packet.get("previous_quotes", ())
    for i, pair in enumerate(rows[:-1]):
        if not _has_reply(pair):
            continue
        rows[i] = without_reply(pair)
        if quotes:
            allowed = retained_quotes(frozen, rows)
            packet["previous_quotes"] = [q for q in quotes if q in allowed]
        if fits():
            return
    # Prefer the immediate reply and its own citation over older student turns.
    while len(rows) > 1:
        rows.pop(0)
        if fits():
            return
    if rows and _has_reply(rows[0]):
        rows[0] = without_reply(rows[0])
    packet.pop("previous_quotes", None)
    if rows and not fits():
        rows.pop(0)


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _records(db, ids):
    """Reopen exact sources in one snapshot. Only opaque bindings enter the ledger."""
    records = {
        row[0]: f"{RECORD}{row[0]}:{_digest(tuple(row))}"
        for row in db.execute(
            """SELECT a.id,a.project_id,a.spec,a.editions,a.output,c.parent,c.memory,c.epoch,
                     src.prompt,src.result,
                     e.epoch,json_extract(c.context,'$.tool_scope'),t.goal_revision,t.goal,
                     (SELECT json_group_array(json_array(wait_seq,question,answer,typed))
                        FROM (SELECT q.wait_seq,q.question,q.answer,r.answer AS typed
                              FROM chat_clarifications q
                              LEFT JOIN runtime_events v ON v.turn_id=q.run_id
                                                        AND v.legacy_seq=q.wait_seq
                              LEFT JOIN runtime_answers r ON r.turn_id=v.turn_id
                                                         AND r.wait_id=v.wait_id
                              WHERE q.run_id=a.id ORDER BY q.wait_seq))
               FROM activity_runs a
               JOIN runtime_turns src ON src.id=a.id AND src.project_id=a.project_id
                                     AND src.capability='chat' AND src.phase='completed'
               JOIN artifact_editions receipt ON receipt.run_id=a.id AND receipt.revision=1
                                              AND receipt.output=a.output
               JOIN runtime_chat_context c ON c.turn_id=a.id
               JOIN chat_epochs e ON e.run_id=a.id
               LEFT JOIN agent_tasks t ON t.current_turn_id=a.id
               WHERE a.id IN (SELECT value FROM json_each(?))
                 AND (src.prompt=json_extract(a.spec,'$.prompt') OR t.goal_revision>1)
                 AND a.activity='chat' AND a.engine_version=2 AND a.state='completed'""",
            (json.dumps(ids),),
        )
    }
    if len(records) != len(ids):
        raise Failure("scope_changed")
    return records


def _binding(ctx, records):
    # A continuation can have a different destination turn ID. Its recipient,
    # conversation and authorized materials still have to match the original.
    authority = {k: v for k, v in ctx["tool_scope"].items() if k != "tid"}
    return _digest(
        [
            authority,
            ctx["session_id"],
            ctx["editions"],
            ctx["source"],
            ctx["question"],
            ctx["attachment_ids"],
            ctx["import_id"],
            ctx["history_ids"],
            ctx["history"],
            ctx["previous_quotes"],
            ctx["quote_owners"],
            records,
        ]
    )


def freeze(db, ctx, window):
    ctx["history_ids"] = window.ids[::-1]
    if window.ids:
        ctx["quote_owners"] = window.owners
        ctx["history_binding"] = _binding(ctx, _records(db, window.ids))


def check_frozen(db, ctx):
    if ("history_binding" in ctx) != ("quote_owners" in ctx):
        raise Failure("scope_changed")
    if "history_binding" not in ctx:
        # Older receipts carry only their original suffix and assistant graph.
        return {}
    records = _records(db, ctx["history_ids"])
    if _binding(ctx, records) != ctx["history_binding"]:
        raise Failure("scope_changed")
    return records


def suffix(ctx, packet):
    """Only an exact suffix, optionally with entire replies omitted, is admissible."""
    rows = packet.get("history", ())
    if len(rows) > len(ctx["history"]):
        raise Failure("scope_changed")
    for shown, original in zip(reversed(rows), reversed(ctx["history"]), strict=False):
        if shown != original and shown != without_reply(original):
            raise Failure("scope_changed")
    if packet.get("previous_quotes") and "history_binding" in ctx:
        allowed = retained_quotes(ctx, rows)
        if any(q not in allowed for q in packet["previous_quotes"]):
            raise Failure("scope_changed")


def check_records(db, references):
    if references:
        ids = {ref[len(RECORD) :].rpartition(":")[0] for ref in references}
        if references != set(_records(db, sorted(ids)).values()):
            raise Failure("scope_changed")
