"""Verify the tutor's suggestion against the reserved answer and its authorized passages."""

import json
import sqlite3
from typing import TYPE_CHECKING

from study_route.evidence.cell_answer import check_cell_answer
from study_route.evidence.rules import assess_answer, is_self_report
from study_route.materials.quotes import original_quote, source_reference
from study_route.tutoring import next_action

if TYPE_CHECKING:
    from study_route.agent.runtime import TutorReply

TRANSFER_PROMPT = "请自己选一个与刚才不同的具体情境，描述情境并用自己的话解释。"


def checked_quotes(refs: list[dict], sources: dict[str, dict]) -> list[dict]:
    citations = []
    for citation in refs:
        source = sources.get(citation["passage_id"])
        quote = original_quote(source["text"], citation["quote"]) if source is not None else None
        if quote is None:
            raise ValueError("引句未通过原文核对")
        # A number can occur under several headers. Retain the full verified, bounded
        # table in both the displayed citation and the saved grading evidence.
        if source.get("kind") == "table":
            quote = source["text"]
        citations.append(source_reference(source) | {"quote": quote})
    return citations


def adjudicate_reply(
    turn: sqlite3.Row,
    reply: "TutorReply",
    passages: list[dict],
    *,
    goal: str,
    question_in_scope: bool,
    awaiting_review: bool,
) -> dict:
    sources = {p["id"]: p for p in passages}
    citations = checked_quotes(reply.citations, sources)
    support = checked_quotes(reply.support, sources)
    if reply.evidence_quote and reply.evidence_quote not in turn["answer"]:
        raise ValueError("作答引句未通过原文核对")

    coverage = reply.coverage if support else "missing"
    sufficiency = reply.sufficiency if coverage == "full" else "unknown"
    if sufficiency == "sufficient" and not reply.evidence_quote.strip():
        sufficiency = "unknown"
    if is_self_report(turn["answer"]):
        sufficiency = "insufficient"
    cell_check = None
    if sufficiency == "sufficient":
        prompt = goal if turn["stage"] == "initial" else turn["prompt"]
        cell_check = check_cell_answer(goal, prompt, turn["answer"], passages, support)
        if cell_check and cell_check["outcome"] != "verified":
            sufficiency = "unknown"
    evidence = assess_answer(
        sufficiency,
        json.loads(turn["prior_help"]),
        situation_delivered=bool(turn["situation_delivered"]),
    )
    action = next_action(evidence, turn["stage"], question_in_scope=question_in_scope)
    text, kind = reply.text, reply.help_kind
    transfer_prompt = None
    if action == "verify_in_new_situation":
        transfer_prompt = reply.transfer_prompt or TRANSFER_PROMPT
        # A new situation starts with its own unassisted question. Never display a
        # generated clue alongside that question and then forget it in the next attempt.
        if kind != "clarification" or citations:
            text, kind, citations = "请试着把刚才的理解用到另一个情境。", "clarification", []
    return {
        **({"cell_check": cell_check} if cell_check else {}),
        "text": text,
        "help_kind": kind,
        "citations": citations,
        "usage": reply.usage,
        "support": support,
        "sufficiency": sufficiency,
        "coverage": coverage if question_in_scope and not awaiting_review else None,
        "evidence_quote": reply.evidence_quote,
        "status": evidence.status,
        "reason": evidence.reason,
        "key_hint_ids": list(evidence.key_hint_ids),
        "next_action": action,
        "transfer_prompt": transfer_prompt,
    }
