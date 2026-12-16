"""Compatibility reads and state projection for shared-worker teaching turns."""

import json
import sqlite3
import time
from contextlib import closing

from . import questions, runs, store


def usage(db, tid):
    totals = {}
    for (raw,) in db.execute("SELECT usage FROM runtime_calls WHERE turn_id=?", (tid,)):
        for key, n in json.loads(raw).items():
            totals[key] = totals.get(key, 0) + n
    return totals


def publish(db: sqlite3.Connection, row):
    phase = row["phase"]
    if phase in {"failed", "canceled", "reconciliation_required"}:
        reason = row["reason"]
        message = {
            "external_result_unknown": "结果待核对，已保留原答。",
            "canceled": "这次作答已停止。",
            "suggestion_invalid": "教学判读未通过核对，可重试原答。",
            "material_changed": runs.MATERIAL_CHANGED["error"],
        }.get(reason, "这次作答未能完成，已保留原答。")
        db.execute(
            "UPDATE study_turns SET state='failed',result=? WHERE id=? AND engine_version=2",
            (store.encode({"error_code": reason, "error": message}), row["id"]),
        )
    elif phase in {"queued", "running", "interrupted"}:
        db.execute(
            "UPDATE study_turns SET state='running',result='{}' WHERE id=? AND engine_version=2",
            (row["id"],),
        )
    if phase in {"completed", "canceled", "reconciliation_required"} or (
        phase == "failed" and row["reason"] not in {"suggestion_invalid", "dispatch_not_started"}
    ):
        db.execute("UPDATE study_stage_receipts SET content=NULL WHERE turn_id=?", (row["id"],))
    elif phase == "failed" and row["reason"] == "suggestion_invalid":
        db.execute(
            """UPDATE study_stage_receipts SET content=NULL WHERE turn_id=? AND step IN
            (SELECT step FROM runtime_calls WHERE turn_id=? AND state='failed')""",
            (row["id"], row["id"]),
        )
    return row["last_seq"]


def current(db, pid, objective, question, session, path, previous, submission):
    rows = db.execute(
        """SELECT t.id FROM study_turns t LEFT JOIN turn_sessions s ON s.turn_id=t.id
           LEFT JOIN attempt_paths a ON a.turn_id=t.id LEFT JOIN unlinked_paths u ON u.turn_id=t.id
           WHERE t.project_id=? AND t.engine_version=2 AND t.objective_id=? AND t.question_id=?
           AND s.session_id IS ? AND coalesce(a.path_id,u.requested_path_id) IS ?
           AND t.in_reply_to IS ? AND (? IS NULL OR t.submission_id=?) ORDER BY t.seq DESC LIMIT 2""",
        (pid, objective, question, session, path, previous, submission, submission),
    ).fetchall()
    if len(rows) > 1:
        raise questions.SubmissionConflict("同题有多份原答，请按提交编号查询")
    return rows[0]["id"] if rows else None


def wait_for_turn(open_db, tid):
    deadline = time.monotonic() + 0.35
    while True:
        with closing(open_db()) as db:
            turn = store.saved_turn(db, tid)
        if turn["state"] != "running" or time.monotonic() >= deadline:
            return turn
        time.sleep(0.02)
