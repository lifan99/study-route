"""Persist each solved step; a solver response never creates a learner attempt."""

from pydantic import BaseModel, Field

from study_route.evidence.adjudication import checked_quotes

from .authoring import compose
from .lessons import Reference
from .quiz import Text

MAX_PLAN_STEPS = 12
MAX_REPLANS = 2


class Plan(BaseModel):
    steps: list[Text] = Field(min_length=1, max_length=MAX_PLAN_STEPS)


class Step(BaseModel):
    text: Text
    sources: list[Reference] = Field(max_length=5)
    remaining: list[Text] = Field(max_length=MAX_PLAN_STEPS)
    blocked: Text | None = None


def advance(model, context: dict, output: dict, sources: list[dict]) -> tuple[str, dict]:
    if "plan" not in output:
        plan = compose(model, "solve_plan", "把原题分解为有明确目标的有限步骤。", context, Plan)
        return "queued", {"plan": plan.steps, "steps": [], "replans_left": MAX_REPLANS}
    plan = output["plan"]
    index = len(output["steps"])
    step = compose(
        model,
        "solve_step",
        "完成指定的一步并核对引用。完成后如需改后续，remaining 只列后续步骤。"
        "如果条件冲突使本步无法完成，blocked 简述未解决的条件，"
        "remaining 仅给可行的替代路径（从本步开始）；没有可靠路径则留空。",
        context | output | {"current": plan[index]},
        Step,
    )
    if step.blocked:
        return revise_blocked_step(output, step.blocked, step.remaining)
    citations = checked_quotes(
        [r.model_dump() for r in step.sources], {p["id"]: p for p in sources}
    )
    remaining = output["replans_left"]
    if step.remaining and remaining and index + 1 + len(step.remaining) <= MAX_PLAN_STEPS:
        plan = plan[: index + 1] + step.remaining
        remaining -= 1
    steps = [*output["steps"], {"title": plan[index], "text": step.text, "sources": citations}]
    return ("completed" if len(steps) == len(plan) else "queued"), {
        "plan": plan,
        "steps": steps,
        "replans_left": remaining,
    }


def revise_blocked_step(output: dict, condition: str, alternatives: list[str]) -> tuple[str, dict]:
    """A blocked attempt must not enter the list of completed steps."""
    completed = len(output["steps"])
    if alternatives and output["replans_left"] and completed + len(alternatives) <= MAX_PLAN_STEPS:
        return "queued", output | {
            "plan": output["plan"][:completed] + alternatives,
            "replans_left": output["replans_left"] - 1,
        }
    reason = "budget_exhausted" if alternatives else "conditions_unresolved"
    return "failed", output | {"unresolved": condition, "stop_reason": reason}
