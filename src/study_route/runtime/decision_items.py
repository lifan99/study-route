"""Index host decisions by their original ordinal, independently of action slots."""

import json
import re
import sqlite3
from typing import NoReturn

from pydantic import ValidationError

from study_route.tools import BoundTool
from study_route.tools.draft import issues as draft_issues
from study_route.tools.interaction_tools import GOAL_HINTS

from . import ledger
from .tool_budget import NATIVE_TOOL_PROTOCOL

_BOUND = {"bound", "waiting", "completed"}
_IDENTITY = {"ordinal", "native_id", "state", "tool"}
_FIELDS = {"tool_version", "channel", "slot", "arguments", "binding_digest"}


def _invalid() -> NoReturn:
    from .gateway import Failure

    raise Failure("model_output_invalid")


def read(raw: str) -> dict:
    try:
        plan = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        _invalid()
    if not isinstance(plan, dict):
        _invalid()
    plan.pop("issue", None)
    plan.pop("correction_keys", None)
    plan.pop("attempt", None)
    return plan


def _binding(item):
    channel, args = item.get("channel"), item.get("arguments")
    if (
        not all(
            isinstance(item.get(k), str) and item[k]
            for k in ("tool", "tool_version", "channel", "slot")
        )
        or channel not in (ledger.ACTION_CHANNELS - {"search"}) | {"local"}
        or not isinstance(args, dict)
    ):
        _invalid()
    bound = BoundTool(item["tool"], item["tool_version"], channel, item["slot"], {}, args)
    digest = item.get("binding_digest")
    try:
        expected = bound.digest()
    except (ValueError, TypeError, RecursionError):
        _invalid()
    if not isinstance(digest, str) or len(digest) != 64 or expected != digest:
        _invalid()


def _blocked(item):
    reason = item.get("blocked")
    if not isinstance(reason, str) or not reason.strip():
        _invalid()
    if reason == "duplicate_plan" or "tool" in item:
        tool = item.get("tool")
        if not isinstance(tool, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", tool):
            _invalid()


def items(plan: dict) -> tuple[dict, ...]:
    """A legacy native call is its own item. Answers have no action positions."""
    if not isinstance(plan, dict):
        _invalid()
    if "proposal_error" in plan or "answer_error" in plan:
        answer = "answer_error" in plan
        fields = {"answer_error", "window_digest"} if answer else {"proposal_error"}
        if (
            plan.keys() != {"tool_protocol", "goal_revision", "source_required"} | fields
            or plan["tool_protocol"] != NATIVE_TOOL_PROTOCOL
            or type(plan["goal_revision"]) is not int
            or plan["goal_revision"] < 1
            or type(plan["source_required"]) is not bool
            or plan["answer_error" if answer else "proposal_error"]
            not in (("format", "completion") if answer else ("format",))
            or (
                answer
                and (
                    not isinstance(plan["window_digest"], str)
                    or not re.fullmatch("[0-9a-f]{64}", plan["window_digest"])
                )
            )
        ):
            _invalid()
        return ()
    if "items" not in plan:
        if "draft" in plan or plan.get("action") in ("answer", "clarify", "recommend_learning"):
            if {"slot", "native_id"} & plan.keys():
                _invalid()
            return ()
        if "native_id" not in plan and "slot" not in plan:
            _invalid()
        if "native_id" in plan:
            if "slot" in plan:
                _binding(plan)
            else:
                _blocked(plan)
        return (plan,)

    group = plan["items"]
    if (
        not isinstance(group, list)
        or not group
        or plan.keys() - {"tool_protocol", "goal_revision", "source_required", "items"}
        or plan.get("tool_protocol") != NATIVE_TOOL_PROTOCOL
        or type(plan.get("goal_revision")) is not int
        or plan["goal_revision"] < 1
        or type(plan.get("source_required")) is not bool
    ):
        _invalid()
    seen = set()
    for ordinal, item in enumerate(group):
        if (
            not isinstance(item, dict)
            or type(item.get("ordinal")) is not int
            or item["ordinal"] != ordinal
            or not isinstance(item.get("state"), str)
        ):
            _invalid()
        cid, state = item.get("native_id"), item["state"]
        if (
            not isinstance(cid, str)
            or not cid
            or not cid.isprintable()
            or cid.strip() != cid
            or cid in seen
        ):
            _invalid()
        seen.add(cid)
        if state in _BOUND:
            if item.keys() - _IDENTITY - _FIELDS - {"rejected"} or (
                state == "waiting" and item.get("channel") not in ("interaction", "write")
            ):
                _invalid()
            _binding(item)
        elif state == "blocked":
            if item.get("blocked") == "invalid_draft":
                if (
                    item.keys() - {"operation"}
                    != _IDENTITY | {"blocked", "correction_key", "issues"}
                    or (
                        "operation" in item
                        and item["operation"] not in ("create", "append", "overwrite", "delete")
                    )
                    or item["tool"] != "write_file"
                    or not isinstance(item["correction_key"], str)
                    or not re.fullmatch("[0-9a-f]{64}", item["correction_key"])
                ):
                    _invalid()
                try:
                    draft_issues.validate_python(item["issues"], strict=True)
                except ValidationError:
                    _invalid()
                continue
            optional = {"blocked", "correction_key", "missing", "page_target", "goal_issue"}
            if item.keys() - _IDENTITY - optional:
                _invalid()
            if "goal_issue" in item and (
                item.get("tool") != "declare_goal"
                or "correction_key" not in item
                or not isinstance(item["goal_issue"], str)
                or item["goal_issue"] not in GOAL_HINTS
            ):
                _invalid()
            _blocked(item)
            if "page_target" in item and (
                item.get("tool") != "read_material_page"
                or not isinstance(item["page_target"], str)
                or not re.fullmatch("[0-9a-f]{64}", item["page_target"])
            ):
                _invalid()
            if {"correction_key", "missing", "page_target"} & item.keys():
                key, missing = item.get("correction_key"), item.get("missing")
                if (
                    item["blocked"] != "invalid_arguments"
                    or "tool" not in item
                    or not isinstance(key, str)
                    or not re.fullmatch("[0-9a-f]{64}", key)
                    or not isinstance(missing, list)
                    or not all(isinstance(f, str) and f for f in missing)
                ):
                    _invalid()
        elif state not in ("pending", "skipped") or item.keys() - _IDENTITY:
            _invalid()
    return tuple(group)


def positions(db, tid):
    """Ordered positions for progress and cleanup, also on a failed or canceled turn.

    This walk never authorizes reuse. A malformed decision must not prevent a
    terminal transition from scrubbing private drafts on the other decisions.
    """
    for step, raw in db.execute(
        """SELECT step,checkpoint FROM runtime_calls WHERE turn_id=?
           AND (step GLOB 'plan.*' OR step GLOB 'answer.*')
           AND state='completed' AND json_valid(checkpoint) ORDER BY rowid""",
        (tid,),
    ):
        plan = json.loads(raw)
        if isinstance(plan, dict) and not ({"answer_error", "proposal_error"} & plan.keys()):
            group = plan.get("items", [plan])
            if isinstance(group, list):
                for ordinal, item in enumerate(group):
                    if isinstance(item, dict):
                        yield step, ordinal, item, "items" in plan


def by_slot(db: sqlite3.Connection, tid: str, slot: str) -> tuple[str, int, dict] | None:
    match = None
    for step, raw in db.execute(
        """SELECT step,checkpoint FROM runtime_calls WHERE turn_id=? AND step GLOB 'plan.*'
           AND state='completed' AND checkpoint IS NOT NULL ORDER BY rowid""",
        (tid,),
    ):
        for ordinal, item in enumerate(items(read(raw))):
            if item.get("slot") == slot:
                if match is not None:
                    _invalid()
                match = step, ordinal, item
    return match


def bind(db, tid, revision, step, ordinal, item):
    """Replace one pending position. The caller validates all links before commit."""
    row = ledger.call(db, tid, step)
    if not row or row["state"] != "completed":
        _invalid()
    plan = read(row["checkpoint"])
    group = items(plan)
    if (
        "items" not in plan
        or plan["goal_revision"] != revision
        or type(ordinal) is not int
        or not 0 <= ordinal < len(group)
        or not isinstance(item, dict)
    ):
        _invalid()
    old = group[ordinal]
    if old["native_id"] != item.get("native_id") or (
        "tool" in old and old["tool"] != item.get("tool")
    ):
        _invalid()
    if old["state"] == "pending":
        if item.get("state") not in ("bound", "blocked", "skipped"):
            _invalid()
        # Never attach an orphaned receipt to a newly proposed binding.
        if isinstance(item.get("slot"), str) and ledger.call(db, tid, item["slot"]):
            _invalid()
    else:
        plan["items"][ordinal] = item
        items(plan)
        # Idempotent re-entry may check the original binding but never rewind state.
        if old != item | {"state": old["state"]}:
            _invalid()
        if old == item or (old["state"] in _BOUND and item.get("state") == "bound"):
            return
        if old["state"] not in ("bound", "waiting") or item.get("state") not in (
            "waiting",
            "completed",
        ):
            _invalid()
    db.execute(
        """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,?,json(?))
           WHERE turn_id=? AND step=?""",
        (f"$.items[{ordinal}]", json.dumps(item, ensure_ascii=False, allow_nan=False), tid, step),
    )
