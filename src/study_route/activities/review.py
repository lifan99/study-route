"""Replay settled evidence by submission time. The queue never writes a second progress ledger."""

import json
import math
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from . import paths

# Cold-start priors for the retention scheduler.
PRIORS = {
    "memory": (0.0, 0.3),
    "concept": (3.0, 0.4),
    "procedure": (3.0, 0.5),
    "design": (14.0, 0.6),
}
DAY = 86400.0


def schedule(
    kind: str, events: list[tuple[float, float, bool]], retention: float
) -> tuple[float, float, int]:
    initial, difficulty = PRIORS[kind]
    stability = max(0.5, initial / -math.log(0.9))
    due = events[0][0]
    last = None
    after_failure = False
    streak = 0
    lapses = 0
    for moment, quality, formative in events:
        elapsed = (moment - last) / DAY if last is not None else 0.0
        immediate = last is not None and elapsed < min(0.25, -math.log(0.9) * stability / 2)
        last = moment
        if immediate and (quality >= 0.5 or (after_failure and formative)):
            continue
        recall = math.exp(-elapsed / stability)
        difficulty = min(
            0.95,
            max(0.05, difficulty + 0.12 * (1 - quality - difficulty) + 0.08 * (recall - quality)),
        )
        after_failure = quality < 0.5
        if after_failure:
            lapses += 1
            streak = 0
            stability = max(0.05, stability * (0.55 - 0.25 * recall) * (1 - 0.25 * difficulty))
        else:
            streak += 1
            growth = 1 + (2 * quality - 1) * (1.35 - 0.6 * difficulty) * (
                1 + 1.5 * (1 - recall)
            ) * (1 + 0.15 * min(elapsed / stability, 4))
            if streak == 2:
                if quality >= 0.8:
                    growth *= 1.15
                streak = 0
            stability = max(0.5, stability * growth)
        interval = -math.log(retention) * stability
        if after_failure:
            interval = min(interval, max(interval * 0.5, 0.1))
        due = moment + interval * DAY
    return due, stability, lapses


def queue(conn: sqlite3.Connection, project_id: str, path_id: str, now: float) -> dict:
    path = paths.path_view(conn, project_id, path_id)
    ordered = paths.goals(path)
    goals = {item["objective_id"]: item for item in ordered}
    progress = path["progress"]
    retention = path.get("desired_retention", 0.9)
    evidence = {}
    for row in conn.execute(
        """SELECT t.id,t.submitted_at,t.objective_id,t.result,t.stage FROM study_turns t
        JOIN attempt_paths a ON a.turn_id=t.id WHERE a.path_id=? AND t.project_id=? AND t.question_id IS NOT NULL
        AND t.submitted_at IS NOT NULL AND t.state='completed' ORDER BY t.submitted_at,t.id""",
        (path_id, project_id),
    ):
        oid = row["objective_id"]
        if oid not in goals:
            continue
        r = json.loads(row["result"])
        if r.get("score") not in ("correct", "incorrect") and not (
            row["stage"] == "transfer" and r.get("status") in ("independent", "assisted")
        ):
            continue
        quality = (
            0.0
            if r.get("score") == "incorrect"
            else 1.0
            if r.get("status") == "independent"
            else 0.4
        )
        evidence.setdefault(oid, []).append((row, quality))
    reviews = []
    for oid, attempts in evidence.items():
        events = [
            (r["submitted_at"], quality, quality == 0.4 or r["stage"] == "transfer")
            for r, quality in attempts
        ]
        due, stability, lapses = schedule(goals[oid]["kind"], events, retention)
        elapsed = max(0, (now - events[-1][0]) / DAY)
        risk = min(
            1.0,
            1
            - math.exp(-elapsed / stability)
            + min(max(now - due, 0) / DAY / 7, 0.25)
            + min(0.1 * lapses, 0.2),
        )
        reviews.append(
            {
                "objective_id": oid,
                "due_at": due,
                "due_local": datetime.fromtimestamp(due, ZoneInfo(path["timezone"])).isoformat(),
                "forgetting_risk": risk,
                "attempt_ids": [r["id"] for r, _ in attempts],
            }
        )
    reviews.sort(key=lambda item: (-item["forgetting_risk"], item["due_at"], item["objective_id"]))
    next_item = None
    for row in paths.pending_questions(conn, project_id, path_id):
        if row["objective_id"] in goals:
            next_item = {"reason": "answer_pending", **dict(row)}
            break
    if next_item is None:
        due = next(
            (
                r
                for r in reviews
                if r["due_at"] <= now and not progress[r["objective_id"]]["deferred"]
            ),
            None,
        )
        if due:
            next_item = {"reason": "review", **due}
    if next_item is None:
        fallback = None
        for oid, goal in goals.items():
            current = progress[oid]
            if current["assessed_mastered"] or current["self_reported"]:
                continue
            why = (
                ("assess" if goal["kind"] in ("concept", "design") else "practice")
                if current["evidence_ids"]
                else (
                    "teach"
                    if not current["last_lesson_id"] and path["strategy"] == "teach_first"
                    else "probe"
                )
            )
            step = {"reason": why, "objective_id": oid}
            if current["deferred"]:
                if fallback is None:
                    fallback = step | {"deferred": True}
                continue
            next_item = step
            break
        if next_item is None:
            next_item = fallback
    return {
        "timezone": path["timezone"],
        "desired_retention": retention,
        "next": next_item,
        "reviews": reviews,
    }
