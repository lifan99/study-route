"""Evidence checks for the proposed answer. No storage, dispatch or authorization."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from study_route.tools.catalog import ToolFact

Quote = Annotated[str, Field(min_length=1, max_length=2000)]


class Conclusion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    quote: Quote
    status: Literal["done", "missing", "partial", "wait"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    revision: int = Field(default=1, ge=1)
    items: list[Conclusion] = Field(max_length=24)
    missing: list[Quote] = Field(max_length=24)


@dataclass(frozen=True)
class Decision:
    state: Literal["complete", "continue", "partial", "wait"]
    missing: tuple[str, ...] = ()


def directory_complete(facts: tuple[ToolFact, ...], name: str) -> bool:
    """Use one live scope. A terminal page never proves coverage on its own."""
    total = None
    cursor = 0
    seen = set()
    for fact in facts:
        page = fact.data
        if fact.kind != "directory" or page.get("name") != name:
            continue
        if fact.status not in ("ok", "empty") or page["offset"] != cursor:
            return False
        total = page["total"] if total is None else total
        if total != page["total"]:
            return False
        seen.update(f["id"] for f in page["files"])
        cursor += len(page["files"])
        if len(seen) != cursor or cursor > total:
            return False
        if fact.complete:
            return page["next_offset"] is None and cursor == total
        if page["next_offset"] != cursor or not page["files"]:
            return False
    return False


def _requires_review(goal, facts):
    return bool(
        goal.get("compound")
        or goal.get("items")
        or goal.get("required_effect")
        or goal.get("effects")
        or any(f.kind == "effect" for f in facts)
    )


def _available(goal):
    return bool(goal.get("original_allowed", True) and goal.get("original"))


def review_input(goal: dict, facts: tuple[ToolFact, ...]) -> dict | None:
    """Only authorized facts from the final window. Reuse tool_results for source text."""
    if not _available(goal):
        return None
    return {
        "original": goal["original"],
        "current": goal.get("current", goal["original"]),
        "revision": goal.get("revision", 1),
        "items": goal.get("items", []),
        "review_required": _requires_review(goal, facts),
        "verified": [
            dict(
                kind=f.kind,
                status=f.status,
                complete=f.complete,
                data=f.data if f.kind == "effect" and f.status == "applied" else {},
            )
            for f in facts
        ],
    }


def _matches(required, fact):
    return (
        fact.kind == "effect"
        and fact.status == "applied"
        and fact.complete
        and fact.refs == ("effect:" + required["effect_id"],)
        and all(
            required[key] == fact.data.get(key)
            for key in ("area", "target", "operation", "version")
        )
    )


def assess(goal: dict, facts: tuple[ToolFact, ...], review: dict | None) -> Decision:
    """The host supplies the validated answer and live facts, never a plan's checkmarks."""
    partial = Decision("partial")
    if not _available(goal):
        return partial
    if goal.get("needs_input") or any(f.kind == "wait" for f in facts):
        return Decision("wait")
    if goal.get("insufficient"):
        return partial if goal.get("corrected") or goal.get("exhausted") else Decision("continue")
    if _requires_review(goal, facts) and review is None:
        return partial
    items = goal.get("items", [])
    current = goal.get("current", goal["original"])
    missing = []
    if review is not None:
        try:
            checked = Review.model_validate(review)
        except ValidationError:
            return partial
        if checked.revision != goal.get("revision", 1):
            return partial
        if any(q not in current for q in checked.missing):
            return Decision("wait")
        conclusions = {x.quote: x.status for x in checked.items}
        if len(conclusions) != len(checked.items) or any(q not in current for q in conclusions):
            return partial
        if "wait" in conclusions.values():
            return Decision("wait")
        if "partial" in conclusions.values():
            return partial
        if not items and not conclusions and not checked.missing:
            return partial
        missing.extend(q for q, status in conclusions.items() if status == "missing")
        missing.extend(checked.missing)
        missing.extend(item["quote"] for item in items if item["quote"] not in conclusions)

    # A lost or changed effect needs reconciliation, never another write proposal.
    effects = list(goal.get("effects", ()))
    if any(not any(_matches(required, f) for f in facts) for required in effects):
        return partial
    if any(f.kind == "effect" and not any(_matches(e, f) for e in effects) for f in facts):
        return partial
    if goal.get("required_effect") and not any(e.get("requested") for e in effects):
        return partial
    if "directory" in goal and not directory_complete(facts, goal["directory"]):
        missing.append(current)
    for item in items:
        kind, check = item["kind"], item["check"]
        if kind == "effect":
            receipt = next((e for e in effects if e["operation"] == check), None)
            if not receipt:
                return partial
            effects.remove(receipt)
        elif kind == "directory":
            if not directory_complete(facts, "" if check == "*" else check):
                missing.append(item["quote"])
        elif kind != "answer" and not any(
            f.kind == kind and f.status in ("found", "ok", "text") and f.refs for f in facts
        ):
            missing.append(item["quote"])
    if missing:
        return Decision(
            "partial" if goal.get("exhausted") or goal.get("corrected") else "continue",
            tuple(dict.fromkeys(missing)),
        )
    if goal.get("compound") and not items:
        return partial
    if not goal.get("answer", "").strip() or goal.get("partial"):
        return partial
    return Decision("complete")
