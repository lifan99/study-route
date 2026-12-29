"""Read only public product receipt fields in the caller's isolated transaction."""

import json
import re
import sqlite3

from study_route.runtime import decision_items, delivery_issue, interactions
from study_route.runtime.contracts import ToolResponse, WaitCard
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL
from study_route.tools import BoundTool, ToolResult
from study_route.tracing.calls import call_reference

from .capabilities import (
    NATIVE_CATALOG,
    NATIVE_SPECS,
    file_result_matches,
    page_result_matches,
    page_target,
)
from .cases import Obj, _object
from .profile import _digest


def _strings(record, *keys):
    return isinstance(record, dict) and all(
        isinstance(record.get(k), str) and record[k] for k in keys
    )


def decode_read(value: Obj) -> Obj:
    """An absent, incomplete or unfamiliar receipt cannot prove zero results."""
    if not isinstance(value, dict):
        return {"state": "unsupported"}
    info = value.get("information", {})
    if not isinstance(info, dict):
        return {"state": "unsupported"}
    refs = value.get("refs")
    if "files" in info:
        files = info["files"]
        if (
            "status" in info
            or "status" in value
            or "passage_count" in info
            or "page_ref" in info
            or refs != []
            or not isinstance(files, list)
            or not all(
                _strings(file, "id", "name", "version")
                or _strings(file, "file_id", "path")
                and type(file.get("version")) is int
                for file in files
            )
            or ("total" in info and (type(info["total"]) is not int or info["total"] < len(files)))
        ):
            return {"state": "unsupported"}
        return {"state": "found" if files else "empty", "listing_count": len(files)}
    # Legacy receipts have only refs. A page status, when present, is part
    # of the contract and must agree with the count and every locator.
    if "status" in info and "status" in value and info["status"] != value["status"]:
        return {"state": "unsupported"}
    status = info.get("status", value.get("status"))
    if status in ("denied", "unavailable", "version_changed", "unrecorded"):
        return {"state": status} if value.get("refs", []) == [] else {"state": "unsupported"}
    if not isinstance(refs, list):
        return {"state": "unsupported"}
    if "status" in info or "status" in value:
        count = info.get("passage_count", value.get("passage_count"))
        if (
            status not in ("text", "no_text", "vision_unavailable")
            or type(count) is not int
            or count != len(refs)
            or (status == "text" and not refs)
            or (status == "no_text" and refs)
        ):
            return {"state": "unsupported"}
    elif "passage_count" in info or "passage_count" in value:
        return {"state": "unsupported"}
    page = info.get("page_ref")
    if "page_ref" in info and (
        not _strings(page, "material_id", "version")
        or type(page.get("page")) is not int
        or page["page"] < 1
        or (page.get("view") == "image" and refs)
    ):
        return {"state": "unsupported"}
    hits = []
    for ref in refs:
        if (
            not _strings(ref, "material_id", "version", "passage_id")
            or type(ref.get("page")) is not int
            or ref["page"] < 1
            or (page and any(page[k] != ref[k] for k in ("material_id", "version", "page")))
        ):
            return {"state": "unsupported"}
        hits.append({k: ref[k] for k in ("passage_id", "material_id", "version", "page")})
    return {"state": "found" if hits else "empty", "hits": hits}


def _external(value):
    status = value.get("status")
    if status == "revoked":
        return {"state": "denied"}
    rows = value.get("hits")
    if status == "unavailable":
        # A failed fetch may explicitly carry an empty list. Never manufacture one.
        return {"state": status, "hits": []} if rows == [] else {"state": status}
    if not isinstance(rows, list) or status != ("found" if rows else "empty"):
        return {"state": "unsupported"}
    hits = []
    for row in rows:
        if not _strings(row, "id", "url", "version") or row.get("kind", "summary") not in (
            "page",
            "summary",
        ):
            return {"state": "unsupported"}
        hits.append({k: row[k] for k in ("id", "url", "kind", "version", "truncated") if k in row})
    return {"state": status, "hits": hits}


def pending_question(db, turn, card):
    """Read the one planning action bound to this unanswered runtime card."""
    rows = db.execute(
        """SELECT w.step,w.card FROM runtime_waits w WHERE w.turn_id=? AND w.wait_id=?
           AND NOT EXISTS (SELECT 1 FROM runtime_answers a
                           WHERE a.turn_id=w.turn_id AND a.wait_id=w.wait_id)""",
        (turn, card.wait_id),
    ).fetchall()
    if len(rows) != 1 or card.kind != "answer":
        return None
    slot, raw = rows[0]
    try:
        saved = WaitCard.model_validate_json(raw)
    except ValueError:
        return None
    if saved != card or not isinstance(slot, str) or not slot.startswith("interaction."):
        return None
    actions = [a for a in read_steps(db, turn, "visible")["actions"] if a.get("slot") == slot]
    return actions[0] if len(actions) == 1 else None


def _accepted_answer(db, turn, bound):
    """The completed question slot contains {}. Its evidence is the accepted wait."""
    row = db.execute(
        """SELECT w.wait_id,w.card,a.answer,a.receipt FROM runtime_waits w
           JOIN runtime_answers a USING(turn_id,wait_id) WHERE w.turn_id=? AND w.step=?""",
        (turn, bound.slot),
    ).fetchone()
    if not row:
        return None
    wait_id, raw_card, raw_answer, raw_receipt = row
    card = WaitCard.model_validate_json(raw_card)
    answer = json.loads(raw_answer, object_pairs_hook=_object)
    receipt = json.loads(raw_receipt, object_pairs_hook=_object)
    if (
        card.wait_id != wait_id
        or card.kind != "answer"
        or card.model_dump()["questions"] != bound.arguments["questions"]
        or receipt["turn_id"] != turn
        or receipt["revision"] != card.expected_revision + 1
        or answer["kind"] != "answer"
        or sorted(a["question_id"] for a in answer["answers"])
        != sorted(q.question_id for q in card.questions)
    ):
        return None
    return {"answers": answer["answers"], "questions": bound.arguments["questions"]}


def _interaction_info(db, turn, step, bound, revision, value):
    if bound.tool == "ask_user":
        return _accepted_answer(db, turn, bound) if not value else None
    if type(value.get("goal_revision")) is not int or value["goal_revision"] != revision:
        return None
    if bound.tool == "resume_learning":
        if value.get("tool") == bound.tool and value.get("binding") == bound.digest():
            return value.get("handoff")
        return None
    fields = {"binding", "goal_revision", "revision"}
    if type(value.get("revision")) is not int:
        return None
    if bound.tool == "declare_goal" and value.keys() == fields | {"count"}:
        if (
            value["binding"] == interactions.binding(None, bound.plan_arguments)
            and value["revision"] == revision
            and type(value["count"]) is int
        ):
            return value
    if bound.tool == "update_plan" and value.keys() == fields | {"steps"}:
        if (
            value["binding"] == interactions.binding(bound.plan_arguments, None)
            and db.execute(
                "SELECT 1 FROM runtime_plans WHERE turn_id=? AND step=? AND revision=?",
                (turn, step, value["revision"]),
            ).fetchone()
        ):
            return value
    return None


def _interaction(db, turn, decision, value):
    """Use the same slot binding and pure fact projection as the host. Export only status."""
    if not decision or not isinstance(value, dict):
        return "unsupported"
    step, plan = decision
    definition = NATIVE_CATALOG.get(plan["tool"])
    revision = plan.get("goal_revision")
    if (
        definition.channel != "interaction"
        or plan.get("channel") != definition.channel
        or plan["tool_version"] != definition.version
        or type(revision) is not int
        or revision < 1
    ):
        return "unsupported"
    try:
        args = plan["arguments"]
        parsed = definition.parameters.model_validate(args, strict=True)
        bound = BoundTool(
            definition.name,
            definition.version,
            definition.channel,
            plan["slot"],
            parsed.model_dump(mode="json"),
            args,
        )
        if plan.get("binding_digest") != bound.digest():
            return "unsupported"
        info = _interaction_info(db, turn, step, bound, revision, value)
        if not isinstance(info, dict):
            return "unsupported"
        if bound.tool == "resume_learning":
            if info == dict(state="unavailable", issue_id=None, next="select", refs=[]):
                return "unavailable"
            refs = info.get("refs")
            if (
                not _strings(info, "issue_id")
                or not isinstance(refs, list)
                or not all(isinstance(ref, str) for ref in refs)
            ):
                return "unsupported"
        fact = NATIVE_CATALOG.fact(bound, ToolResult("interaction", information=info))
        return fact.status if fact.complete else "unsupported"
    except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
        return "unsupported"


def _decode(channel, value):
    if channel == "search":
        return decode_read({"refs": value})
    if not isinstance(value, dict):
        return {"state": "unsupported"}
    if channel == "external":
        return _external(value)
    if channel == "write":
        status = value.get("status")
        if status in ("rejected", "denied"):
            return {"state": status}
        receipt = value.get("receipt")
        if status == "applied" and _strings(receipt, "effect_id"):
            return {"state": status, "effect_id": receipt["effect_id"]}
    return {"state": "unsupported"}


def _children(plan):
    """Consume the whole checkpoint, never an individually recoverable prefix."""
    if not isinstance(plan, dict) or plan.get("tool_protocol") != NATIVE_TOOL_PROTOCOL:
        return ()
    clean = {k: v for k, v in plan.items() if k not in {"issue", "attempt", "correction_keys"}}
    try:
        items = decision_items.items(clean)
    except (ValueError, TypeError, RecursionError):
        return ()
    return tuple(
        item | {"ordinal": i, "goal_revision": plan.get("goal_revision")}
        for i, item in enumerate(items)
    )


def issue(step, value):
    """Only the runtime's closed vocabulary may leave a failed checkpoint."""
    if (
        isinstance(step, str)
        and re.fullmatch(r"(?:verify\.)?(?:plan|answer)\.[0-9]+(?:\.repair)?", step)
        and _strings(value, "stage", "reason")
        and value.keys() == {"stage", "reason", "used"}
        and value["reason"] in delivery_issue._REASONS.get(value["stage"], ())
        and type(value["used"]) is int
        and value["used"] in (0, 1)
    ):
        return dict(step=step, **value)
    return None


def _read_digests(name, args):
    """A read binding expands defaults. Compare all equivalent raw argument hashes."""
    schema = NATIVE_CATALOG.get(name).parameters
    try:
        # Include validated defaults even when the saved binding omits a zero page offset.
        normalized = dict(schema.model_validate(args, strict=True))
    except ValueError:
        return []
    variants = [normalized]
    for name, field in schema.model_fields.items():
        if not field.is_required() and normalized[name] == field.default:
            variants += [{k: v for k, v in row.items() if k != name} for row in variants]
    return [_digest(row) for row in variants]


def _decisions(turn, step, value, decisions, editions):
    decision = dict(
        turn_id=turn,
        step=step,
        protocol=NATIVE_TOOL_PROTOCOL,
        goal_revision=value.get("goal_revision"),
        slot=None,
        tool=None,
        reason=None,
    )
    if "draft" in value or "answer_error" in value:
        yield decision | dict(
            action="answer", correction="correction" in value or "answer_error" in value
        )
        return
    for item in _children(value):
        if not _strings(item, "native_id"):
            continue
        ref = call_reference(item["native_id"])
        row = decision | dict(ordinal=item["ordinal"])
        if _strings(item, "rejected"):
            row.update(rejected_ref=ref, reason=item["rejected"])
        else:
            row.update(call_ref=ref)
        if _strings(item, "blocked"):
            if "items" in value and "goal_issue" in item:
                # Only grouped checkpoints validate this code. Never export rejected arguments.
                row["goal_issue"] = item["goal_issue"]
            if "items" in value and item["blocked"] == "invalid_draft":
                # _children validated the whole checkpoint. Export only bounded
                # sentence numbers and reason codes, never retry hints or arguments.
                row["draft_issues"] = [
                    dict(claim=issue["claim"], reason=issue["reason"]) for issue in item["issues"]
                ]
            yield row | dict(action="blocked", reason=item["blocked"])
        elif item.get("state") in ("pending", "skipped"):
            yield row | dict(action=item["state"])
        elif _strings(item, "slot", "tool", "tool_version") and item["tool"] in NATIVE_SPECS:
            slot = item["slot"]
            if item["tool"] in ("read_file", "read_material_page"):
                args = item["arguments"]
                row["read_digests"] = _read_digests(item["tool"], args)
                if item["tool"] == "read_material_page" and row["read_digests"] and editions:
                    mid = args["material_id"]
                    if mid in editions:
                        row["page_target"] = page_target(mid, editions[mid], args["page"])
            if slot.startswith(("interaction.", "read.")):
                plan_step = f"{step}.{item['ordinal']}" if "items" in value else step
                decisions[slot] = (plan_step, item) if slot not in decisions else None
            yield row | dict(
                action="use_tool", slot=slot, tool=item["tool"], version=item["tool_version"]
            )


def _read_receipt(decision, value, editions):
    """Check shape and requested identity before dropping raw receipt fields."""
    unsupported = {"state": "unsupported"}
    receipt = decode_read(value)
    if not decision or receipt["state"] == "unsupported":
        return unsupported
    _, item = decision
    info = value.get("information", {})
    name, args = item["tool"], item["arguments"]
    definition = NATIVE_CATALOG.get(name)
    if (
        definition.channel != "read"
        or item.get("channel") != definition.channel
        or item["tool_version"] != definition.version
    ):
        return unsupported
    if receipt["state"] in ("unavailable", "denied", "version_changed", "unrecorded"):
        return receipt
    if name == "read_file":
        if receipt.get("hits") != [] or not file_result_matches(args, info):
            return unsupported
        # File slices never have material passage refs. Retain presence only.
        present = bool(info["text"])
        return dict(state="found" if present else "empty", hits=[], file_has_text=present)
    elif name == "read_material_page":
        valid = "hits" in receipt and page_result_matches(args, info, editions)
    elif name in ("list_files", "search_files"):
        valid = "listing_count" in receipt and info.get("kind") == "file_list"
    elif name == "kb_files":
        valid = "listing_count" in receipt and "total" in info and "kind" not in info
    else:
        return receipt
    return receipt if valid else unsupported


def read_steps(db: sqlite3.Connection, turn: str, visibility: str, *, editions=None) -> Obj:
    """Never open checkpoints after withdrawal. Only completed slots prove results."""
    actions, receipts = [], {}
    decisions, results = {}, {}
    result = dict(state=visibility, actions=actions, receipts=receipts)
    if visibility != "visible":
        return result
    result["state"] = "unrecorded"
    rows = db.execute(
        """SELECT step, state, checkpoint FROM runtime_calls WHERE turn_id=?
           AND (step GLOB 'plan.*' OR step GLOB 'answer.*' OR step GLOB 'verify.*' OR step GLOB 'interaction.*' OR step GLOB 'search.*' OR step='search'
           OR step GLOB 'read.*' OR step GLOB 'external.*' OR step GLOB 'write.*')
           ORDER BY rowid""",
        (turn,),
    )
    for step, state, raw in rows:
        result["state"] = "recorded"
        channel = step.partition(".")[0]
        try:
            value = json.loads(raw, object_pairs_hook=_object) if raw is not None else None
        except (TypeError, ValueError, RecursionError):
            value = None
        if channel in ("plan", "answer", "verify"):
            if state in ("completed", "failed") and isinstance(value, dict):
                if diagnostic := issue(step, value.get("issue")):
                    result.setdefault("issues", []).append(diagnostic)
            if channel == "verify" or state != "completed":
                continue
            if isinstance(value, dict) and value.get("tool_protocol") == NATIVE_TOOL_PROTOCOL:
                actions.extend(_decisions(turn, step, value, decisions, editions))
            elif _strings(value, "action"):
                actions.append(
                    dict(
                        step=step,
                        action=value["action"],
                        tool=value.get("tool"),
                        slot=value.get("slot"),
                        reason=value.get("reason"),
                        protocol=value.get("tool_protocol"),
                    )
                )
        elif state != "completed" or raw is None:
            receipts[step] = {"state": "unrecorded"}
        elif channel in ("interaction", "read"):
            results[step] = value
        else:
            receipts[step] = _decode(channel, value)
    for slot, value in results.items():
        if slot.startswith("interaction."):
            receipts[slot] = {"state": _interaction(db, turn, decisions.get(slot), value)}
        elif slot in decisions:
            receipts[slot] = _read_receipt(decisions[slot], value, editions)
        else:
            receipts[slot] = decode_read(value)
    return result


def quote_matches(db, editions, quote):
    """Demand exactly one literal window in the selected, current synthetic editions."""
    if not quote:
        return 0
    matches = 0
    for mid, version in editions.items():
        for (text,) in db.execute(
            "SELECT text FROM material_passages WHERE material_id=? AND version=? AND instr(text,?)>0",
            (mid, version, quote),
        ):
            matches += 1
            if matches > 1 or text.find(quote, text.index(quote) + 1) >= 0:
                return 2
    return matches


def original_search(db, run, plan_step, slot):
    """Keep both fields bound to the same physical search checkpoint."""
    row = db.execute(
        """SELECT checkpoint FROM runtime_calls WHERE turn_id=? AND step=? AND state='completed'""",
        (run, plan_step),
    ).fetchone()
    if row and row[0]:
        children = _children(json.loads(row[0], object_pairs_hook=_object))
        matches = [c for c in children if c.get("slot") == slot]
        if len(matches) == 1 and matches[0].get("tool") == "search_materials":
            plan = matches[0]
            query = plan["arguments"].get("query")
            cid = plan.get("native_id")
            if all(isinstance(v, str) and v.strip() for v in (query, cid)):
                return query, cid
    raise ValueError("unavailable search checkpoint")


def call_keys(db, turn):
    """Join the public call view to its physical lease, including after a restart."""
    return {
        step: dict(turn_id=turn, step=step, generation=generation, attempt=attempt)
        for step, generation, attempt in db.execute(
            "SELECT step,generation,attempts FROM runtime_calls WHERE turn_id=?", (turn,)
        )
    }


def active_send(db, project, entry):
    rows = db.execute(
        """SELECT r.request_id,c.step,c.turn_id,
                r.editions, r.spec, c.generation,c.attempts,c.max_tokens,t.id,t.goal_revision
            FROM runtime_calls c JOIN activity_runs r ON r.id=c.turn_id
            LEFT JOIN agent_task_turns s ON c.turn_id=s.turn_id
            LEFT JOIN agent_tasks t ON t.id=s.task_id
            WHERE c.state='sent' AND r.project_id=? AND r.engine_version=2
                AND r.activity=?""",
        (project, entry),
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


def passage_origin(db, project, passage_id, editions):
    row = db.execute(
        """SELECT p.material_id,p.version,p.page,sha256(p.text)
            FROM material_passages p JOIN materials m
            ON p.material_id=m.id AND p.version=m.version
            WHERE p.id=? AND m.project_id=?""",
        (passage_id, project),
    ).fetchone()
    if row and editions.get(row[0]) == row[1]:
        return dict(
            material_id=row[0],
            version=row[1],
            page=row[2],
            passage_id=passage_id,
            text_sha256=row[3],
        )
    return None


def session_runs(db, project, entry, session):
    return dict(
        db.execute(
            """SELECT request_id,id FROM activity_runs WHERE project_id=? AND engine_version=2
        AND activity=? AND spec->>'$.session_id'=?""",
            (project, entry, session),
        )
    )


def has_unresolved_calls(db):
    return (
        db.execute("SELECT 1 FROM runtime_calls WHERE state IN ('sent','unknown')").fetchone()
        is not None
    )


def call_completed(db, run, step):
    return (
        db.execute(
            "SELECT 1 FROM runtime_calls WHERE turn_id=? AND step=? AND state='completed'",
            (run, step),
        ).fetchone()
        is not None
    )


def command_receipt(db, run, cmd):
    """Match the exact product command, never a later page or a same-label wait."""
    action = cmd["action"]
    origin = "legacy" if "fingerprint" in cmd and action != "tool-response" else "activity"
    cid = f"answer-{cmd['after']}" if action == "answer" else cmd["command_id"]
    record = db.execute(
        """SELECT request,receipt->>'$.turn_id',receipt->>'$.revision'
           FROM runtime_commands WHERE turn_id=? AND origin=? AND command_id=?""",
        (run, origin, cid),
    ).fetchone()
    if not record or record[1] != run:
        return False
    req = json.loads(record[0])
    if req["command_id"] != cid or record[2] != req["expected_revision"] + 1:
        return False
    if action == "tool-response":
        payload = ToolResponse.model_validate(req, strict=True).model_dump(exclude_none=True)
        return _digest([action, payload]) == cmd["fingerprint"] and all(
            req.get(k) == cmd.get(k) for k in ("wait_id", "expected_revision", "choice")
        )
    if action == "cancel" and "fingerprint" in cmd:
        return req["action"] == "cancel" and _digest(["cancel", {}]) == cmd["fingerprint"]
    prior = db.execute(
        "SELECT revision,wait_id,artifact_revision FROM runtime_events WHERE turn_id=? AND legacy_seq=?",
        (run, cmd["after"]),
    ).fetchone()
    if not prior or prior[0] != req["expected_revision"]:
        return False
    if action == "answer":
        return (
            req["action"] == action
            and req["wait_id"] == prior[1]
            and _digest([action, dict(after=cmd["after"], answer=req["answer"])])
            == cmd["fingerprint"]
        )
    return req["action"] in (action, "retry-partial" if action == "retry" else action) and req.get(
        "artifact_revision"
    ) == cmd.get("artifact_revision")
