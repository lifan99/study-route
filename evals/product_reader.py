"""Read only public product receipt fields in the caller's isolated transaction."""

import json
import sqlite3

from study_route.runtime.contracts import ToolResponse
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL
from study_route.tracing.calls import call_reference

from .capabilities import NATIVE_SPECS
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


def _decode(channel, value):
    if channel == "search":
        return decode_read({"refs": value})
    if not isinstance(value, dict):
        return {"state": "unsupported"}
    if channel == "read":
        return decode_read(value)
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


def read_steps(db: sqlite3.Connection, turn: str, visibility: str) -> Obj:
    """Never open checkpoints after withdrawal. Only completed slots prove results."""
    actions, receipts = [], {}
    result = dict(state=visibility, actions=actions, receipts=receipts)
    if visibility != "visible":
        return result
    result["state"] = "unrecorded"
    rows = db.execute(
        """SELECT step, state, checkpoint FROM runtime_calls WHERE turn_id=?
           AND (step GLOB 'plan.*' OR step GLOB 'answer.*' OR step GLOB 'interaction.*' OR step GLOB 'search.*' OR step='search'
           OR step GLOB 'read.*' OR step GLOB 'external.*' OR step GLOB 'write.*')
           ORDER BY rowid""",
        (turn,),
    )
    for step, state, raw in rows:
        result["state"] = "recorded"
        channel = step.partition(".")[0]
        if state != "completed" or raw is None:
            if channel not in ("plan", "answer"):
                receipts[step] = {"state": "unrecorded"}
            continue
        try:
            value = json.loads(raw, object_pairs_hook=_object)
        except (TypeError, ValueError):
            value = None
        if channel in ("plan", "answer"):
            if isinstance(value, dict) and value.get("tool_protocol") == NATIVE_TOOL_PROTOCOL:
                decision = dict(
                    step=step,
                    protocol=NATIVE_TOOL_PROTOCOL,
                    goal_revision=value.get("goal_revision"),
                    slot=None,
                    tool=None,
                    reason=None,
                )
                if "draft" in value:
                    actions.append(decision | dict(action="answer"))
                elif _strings(value, "native_id"):
                    decision["call_ref"] = call_reference(value["native_id"])
                    if _strings(value, "blocked"):
                        actions.append(decision | dict(action="blocked", reason=value["blocked"]))
                    elif (
                        _strings(value, "slot", "tool", "tool_version")
                        and value["tool"] in NATIVE_SPECS
                    ):
                        actions.append(
                            decision
                            | dict(
                                action="use_tool",
                                slot=value["slot"],
                                tool=value["tool"],
                                version=value["tool_version"],
                            )
                        )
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
        else:
            receipts[step] = _decode(channel, value)
    return result


def original_query(db, run, plan_step, slot):
    row = db.execute(
        """SELECT checkpoint ->> '$.arguments.query' FROM runtime_calls
        WHERE turn_id=? AND step=? AND state='completed'
        AND checkpoint ->> '$.tool'='search_materials' AND checkpoint ->> '$.slot'=?""",
        (run, plan_step, slot),
    ).fetchone()
    if not row or not isinstance(row[0], str) or not row[0].strip():
        raise ValueError("unavailable query")
    return row[0]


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
