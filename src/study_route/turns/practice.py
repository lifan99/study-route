"""Grade the submitted practice response using the evidence frozen on its question."""

import json
import sqlite3

from study_route.evidence.rules import assess_answer, is_self_report

from .basis import read_frozen_sources


def practice_basis(conn, turn, card, selected):
    rules = json.loads(card["grading"])
    sources = read_frozen_sources(conn, turn["project_id"], selected, rules.get("sources", []))
    imported = (
        rules.get("answers")
        and conn.execute(
            "SELECT 1 FROM imported_cards WHERE question_id=?", (card["id"],)
        ).fetchone()
    )
    return {"sources": [p["id"] for p in sources], "imported": bool(imported)}


def grade_practice(
    conn: sqlite3.Connection, turn: sqlite3.Row, card: sqlite3.Row, selected: list[str]
) -> dict:
    return grade_frozen(turn, card, practice_basis(conn, turn, card, selected))


def grade_frozen(turn, card, basis):
    sources = basis["sources"]
    expected = json.loads(card["grading"]).get("answers", [])
    imported_key = bool(expected) and basis["imported"]
    kind = card["question_type"]
    answer = turn["answer"].strip()
    outcome = None
    if (sources or imported_key) and expected and not is_self_report(answer):
        if kind == "choice" and answer.upper() in ("A", "B", "C", "D"):
            outcome = [answer.upper()] == expected
        elif kind == "concept" and answer.casefold() in ("true", "false"):
            outcome = [answer.casefold()] == expected
        elif kind == "fill_in_blank":
            if len(expected) == 1:
                outcome = answer.casefold() == expected[0].strip().casefold()
            else:
                try:
                    parts = json.loads(answer)
                except ValueError:
                    parts = None
                if (
                    isinstance(parts, list)
                    and len(parts) == len(expected)
                    and all(
                        isinstance(v, str) and v.strip() and not is_self_report(v) for v in parts
                    )
                ):
                    outcome = [v.strip().casefold() for v in parts] == [
                        v.strip().casefold() for v in expected
                    ]
    evidence = assess_answer(
        "sufficient"
        if outcome is True and sources
        else "insufficient"
        if outcome is False
        else "unknown",
        json.loads(turn["prior_help"]),
    )
    return {
        "score": {True: "correct", False: "incorrect", None: "unconfirmed"}[outcome],
        "status": evidence.status,
        "reason": evidence.reason,
        "key_hint_ids": list(evidence.key_hint_ids),
        "text": {
            True: "本题答对。",
            False: "本题答错，可在错题中重练。",
            None: "已保留原答，评分待确认。",
        }[outcome],
        "help_kind": "clarification",
        "next_action": None,
    }
