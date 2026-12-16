"""用学习证据选择教学动作。"""

from typing import Literal

from study_route.evidence.rules import Evidence

Stage = Literal["initial", "transfer"]
Action = Literal["ask_for_explanation", "verify_in_new_situation", "complete_goal"]


def next_action(evidence: Evidence, stage: Stage, *, question_in_scope: bool = True) -> Action:
    if not question_in_scope:
        return "verify_in_new_situation"
    if evidence.reason in {
        "insufficient_explanation",
        "situation_delivery_uncertain",
        "assessment_uncertain",
    }:
        return "ask_for_explanation"
    if evidence.status == "independent" and stage == "transfer":
        return "complete_goal"
    return "verify_in_new_situation"
