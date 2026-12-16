"""Adjudicate frozen teaching input. Both execution engines use the same rules."""

from study_route.agent.runtime import ModelUnavailable, TutorReply
from study_route.evidence.adjudication import TRANSFER_PROMPT, adjudicate_reply
from study_route.materials.quotes import source_reference

from .readability import review_reply


def evaluate(turn, goal, context, ask):
    passages = context.passages
    issues = context.reading_issues
    awaiting_review = bool(context.question_in_scope and issues and not passages)
    if awaiting_review:
        reply = review_reply(issues, {})
    elif context.question_in_scope:
        if ask is None:
            raise ModelUnavailable("尚未配置模型，请配置后重试。")
        reply = ask(
            goal=goal,
            stage=turn["stage"],
            answer=turn["answer"],
            history=context.history,
            passages=passages,
            **({"reading_issues": issues} if issues else {}),
        )
        if issues and getattr(reply, "readable_basis", False) is not True:
            awaiting_review = True
            reply = review_reply(issues, reply.usage)
    else:
        # The learner answered a real question, but its conditions belong to a
        # previous scope. Preserve the attempt and offer a fresh, assessable one.
        if issues and not passages:
            reply = review_reply(issues, {})
        else:
            reply = TutorReply(
                sufficiency="unknown",
                evidence_quote="",
                help_kind="clarification",
                text=(
                    "已保留你的作答。刚才的题目缺少可核对的出题依据，请用当前材料换一个情境解释。"
                    if passages
                    else "已保留你的作答。当前材料里没找到这个目标的依据，请先补充或选择相关材料，再用新情境解释。"
                ),
                citations=[],
                transfer_prompt=TRANSFER_PROMPT,
            )
    result = adjudicate_reply(
        turn,
        reply,
        passages,
        goal=goal,
        question_in_scope=context.question_in_scope,
        awaiting_review=awaiting_review,
    )
    if result["next_action"] == "verify_in_new_situation":
        # For recovery these are candidate passages only. The new question still
        # needs its own full-coverage check when the learner answers.
        sources = (
            result["support"]
            if context.question_in_scope
            else [source_reference(p) | {"quote": p["text"]} for p in passages]
        )
        if sources:
            result["issued_question"] = {
                "goal": goal,
                "prompt": result["transfer_prompt"],
                "sources": sources,
            }
    return result
