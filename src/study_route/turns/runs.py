"""Public progress for teaching turns. The turn service owns each state transition."""

import json
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from study_route.agent.model import model_usage
from study_route.materials import library
from study_route.workflows import RunPage, make_page

from .questions import SubmissionConflict

MAX_ATTEMPTS = 3
MATERIAL_CHANGED = {
    "error_code": "material_changed",
    "error": "材料版次已改变。请恢复原版或重新提交作答。",
}


class MaterialChanged(ValueError):
    """The selected editions no longer match the automatic run's admission snapshot."""


def editions_match(conn: sqlite3.Connection, turn: sqlite3.Row) -> bool:
    if turn["run_editions"] is None:
        return True  # Legacy synchronous submissions follow their original material behavior.
    pinned = json.loads(turn["run_editions"])
    if not pinned:
        return True
    current = {m["id"]: m["version"] for m in library.list_materials(conn, turn["project_id"])}
    return all(current.get(mid) == version for mid, version in pinned.items())


def require_editions(conn: sqlite3.Connection, turn: sqlite3.Row) -> None:
    if not editions_match(conn, turn):
        raise MaterialChanged


def load(conn: sqlite3.Connection, project_id: str, run_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM study_turns WHERE project_id=? AND id=?", (project_id, run_id)
    ).fetchone()
    if row is None:
        raise KeyError("找不到这个项目中的教学运行")
    return row


def event(conn: sqlite3.Connection, run_id: str, state: str, attempt: int | None = None) -> None:
    conn.execute(
        """INSERT INTO study_run_events(turn_id,seq,state,attempt)
           SELECT ?,coalesce(max(seq),0)+1,?,? FROM study_run_events WHERE turn_id=?""",
        (run_id, state, attempt, run_id),
    )


def attempts(conn: sqlite3.Connection, run_id: str) -> int:
    # A legacy saved submission proves at least one attempt, with no known event history.
    return conn.execute(
        "SELECT coalesce(max(attempt),1) FROM study_run_events WHERE turn_id=?", (run_id,)
    ).fetchone()[0]


def page(conn: sqlite3.Connection, project_id: str, run_id: str, after: int = 0) -> RunPage:
    row = load(conn, project_id, run_id)
    if row["engine_version"] == 2:
        from study_route.runtime import store as runtime_store

        from .projection import usage

        native = runtime_store.load(conn, project_id, run_id)

        def public(phase):
            return "interrupted" if phase == "reconciliation_required" else phase

        events = runtime_store.page(conn, native, after)
        page = make_page(
            kind="study",
            run_id=run_id,
            state=public(native["phase"]),
            reason=native["reason"],
            has_checkpoint=True,
            usage=usage(conn, run_id),
            after=after,
            last_seq=native["last_seq"],
            events=[(e.seq, public(e.phase)) for e in events.events],
        )
        return page.model_copy(
            update={"engine_version": 2, "allowed_actions": runtime_store.actions(native)}
        )
    state = row["state"]
    result = json.loads(row["result"])
    reason = result.get("error_code")
    if reason == "invalid_model_reply":
        reason = "invalid_output"
    elif reason == "processing_failed":
        reason = "execution_failed"
    if state == "running" and row["lease_until"] <= time.time():
        state = reason = "interrupted"
    elif state == "failed" and reason in {"interrupted", "canceled"}:
        state = reason
    if state in {"failed", "interrupted"} and attempts(conn, run_id) >= MAX_ATTEMPTS:
        reason = "budget_exhausted"
    last_seq = conn.execute(
        "SELECT coalesce(max(seq),0) FROM study_run_events WHERE turn_id=?", (run_id,)
    ).fetchone()[0]
    if after > last_seq:
        raise SubmissionConflict("事件位置超出本次运行，请重新载入")
    events = conn.execute(
        """SELECT seq,state FROM study_run_events WHERE turn_id=? AND seq>? ORDER BY seq LIMIT 100""",
        (run_id, after),
    )
    return make_page(
        kind="study",
        run_id=run_id,
        state=state,
        reason=reason,
        has_checkpoint=True,
        usage=reported_usage(conn, run_id, result),
        events=events,
        after=after,
        last_seq=last_seq,
    )


def project_busy(conn, project_id, now):
    return (
        conn.execute(
            """SELECT 1 FROM study_turns WHERE project_id=? AND state='running'
           AND (engine_version=2 OR lease_until>?) LIMIT 1""",
            (project_id, now),
        ).fetchone()
        is not None
    )


def interrupt_expired(conn: sqlite3.Connection, project_id: str, now: float) -> None:
    rows = conn.execute(
        """UPDATE study_turns SET state='failed',owner=NULL,
           result=json_patch(result,'{"error_code":"interrupted","error":"上次执行已中断，可重试原话。"}')
           WHERE project_id=? AND engine_version=1 AND state='running' AND lease_until<=? RETURNING id""",
        (project_id, now),
    ).fetchall()
    for row in rows:
        event(conn, row["id"], "interrupted")


def cancel(conn: sqlite3.Connection, project_id: str, run_id: str) -> RunPage:
    row = load(conn, project_id, run_id)
    if row["engine_version"] != 1:
        raise SubmissionConflict("请使用原教学执行器的取消入口")
    if row["state"] == "running":
        conn.execute(
            """UPDATE study_turns SET state='failed',owner=NULL,lease_until=0,
               result=json_patch(result,'{"error_code":"canceled","error":"这次作答已停止。"}')
               WHERE project_id=? AND id=?""",
            (project_id, run_id),
        )
        event(conn, run_id, "canceled")
    elif json.loads(row["result"]).get("error_code") != "canceled":
        raise SubmissionConflict("本轮已经结束，请刷新查看")
    return page(conn, project_id, run_id)


def reported_usage(conn: sqlite3.Connection, run_id: str, saved_result: dict) -> dict[str, int]:
    receipts = conn.execute("SELECT counts FROM study_run_usage WHERE turn_id=?", (run_id,))
    totals = Counter()
    for (counts,) in receipts:
        totals.update(json.loads(counts))
    return dict(totals) if totals else saved_result.get("usage", {})


@contextmanager
def meter_calls(
    conn: sqlite3.Connection, run_id: str, owner: str
) -> Iterator[Callable[[dict], None]]:
    """Commit reported usage independently of permission to publish a teaching result."""
    calls = 0

    def record(reported: dict) -> None:
        nonlocal calls
        counts = {
            key: reported[key]
            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(reported.get(key)) is int and reported[key] >= 0
        }
        if not counts:
            return
        calls += 1
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                """SELECT json_extract(result,'$.usage') FROM study_turns WHERE id=?
                   AND NOT EXISTS (SELECT 1 FROM study_run_usage WHERE turn_id=study_turns.id)""",
                (run_id,),
            ).fetchone()
            if previous and previous[0] and json.loads(previous[0]):
                # A pre-upgrade run can already carry a reported aggregate. Preserve
                # it once when this run first receives individually indexed receipts.
                conn.execute("INSERT INTO study_run_usage VALUES(?,'',0,?)", (run_id, previous[0]))
            conn.execute(
                """INSERT INTO study_run_usage VALUES(?,?,?,?)
                   ON CONFLICT(turn_id,owner,call) DO NOTHING""",
                (run_id, owner, calls, json.dumps(counts)),
            )

    def record_aggregate(counts: dict) -> None:
        # An injected tutor may report only its aggregate. The HTTP adapter
        # already reported each call, including replies later rejected by validation.
        if not calls and isinstance(counts, dict):
            record(counts)

    token = model_usage.set(record)
    try:
        yield record_aggregate
    finally:
        model_usage.reset(token)
