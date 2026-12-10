"""Save the student's first words before generation and commit the evidence and reply together."""

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from zhibu.activities import lessons, paths
from zhibu.agent.model import before_model_call
from zhibu.agent.runtime import INVALID_ANSWER_EXCERPT, ModelUnavailable, TutorReply
from zhibu.evidence.adjudication import TRANSFER_PROMPT, adjudicate_reply
from zhibu.materials import library
from zhibu.materials.quotes import source_reference

from . import questions, runs, store
from .context import prepare_context
from .practice import grade_practice
from .questions import SubmissionConflict
from .readability import review_reply
from .store import acknowledge, create_project, get_project, init_db, list_projects, snapshot

if TYPE_CHECKING:
    from zhibu.agent.runtime import TutorModel

__all__ = [
    "SubmissionConflict",
    "TurnBusy",
    "acknowledge",
    "create_project",
    "get_project",
    "init_db",
    "list_projects",
    "record_review",
    "snapshot",
    "submit",
]

# The provider's bounded single call normally finishes well before this claim expires.
LEASE_SECONDS = 180
# A missing context token supports older clients. Explicit None means the initial prompt.
_UNSPECIFIED = ""


class TurnBusy(RuntimeError):
    """A submission is already generating a reply for this project."""


def record_review(
    conn: sqlite3.Connection,
    project_id: str,
    source_turn_id: str,
    in_reply_to: str | None,
    delivery: Literal["uncertain", "delivered"],
) -> None:
    """Bind reopening an old hint to the question actually on screen; the caller commits."""
    if delivery not in {"uncertain", "delivered"}:
        raise ValueError("无法识别这次提示展示状态")
    # Serialize with submission registration and publication, so another tab cannot
    # advance the question between validating it and recording an exposure.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    project = get_project(conn, project_id)
    source = conn.execute(
        "SELECT state,result,objective_id FROM study_turns WHERE project_id=? AND id=?",
        (project_id, source_turn_id),
    ).fetchone()
    if source is None:
        raise KeyError("找不到本项目中的提示")
    if source["state"] != "completed" or json.loads(source["result"]).get("help_kind") not in {
        "key_hint",
        "uncertain",
    }:
        raise ValueError("这轮没有可重新展示的辅导提示")
    target = conn.execute(
        "SELECT objective_id FROM study_turns WHERE project_id=? AND id=?",
        (project_id, in_reply_to),
    ).fetchone()
    objective = questions.objective_for(conn, project, target["objective_id"] if target else None)
    previous = questions.latest_completed(conn, project_id, objective)
    if (
        (source["objective_id"] or (objective["id"] if objective["is_default"] else None))
        != objective["id"]
        or previous is None
        or in_reply_to != previous["id"]
        or json.loads(previous["result"])["next_action"] == "complete_goal"
    ):
        raise SubmissionConflict("这道问题已结束，请刷新记录")
    if conn.execute(
        "SELECT 1 FROM study_turns WHERE project_id=? AND state='running' AND lease_until>?",
        (project_id, time.time()),
    ).fetchone():
        raise TurnBusy("这份作答已开始处理，请等待下一道问题")
    _, _, situation_id = store.current_question(project, previous)
    if delivery == "uncertain":
        conn.execute(
            "INSERT INTO hint_reviews(project_id,situation_id,prompt_turn_id,source_turn_id) "
            "VALUES(?,?,?,?) ON CONFLICT(prompt_turn_id,source_turn_id) DO NOTHING",
            (project_id, situation_id, in_reply_to, source_turn_id),
        )
    else:
        updated = conn.execute(
            "UPDATE hint_reviews SET delivered=1 WHERE project_id=? AND prompt_turn_id=? AND source_turn_id=?",
            (project_id, in_reply_to, source_turn_id),
        )
        if not updated.rowcount:
            raise SubmissionConflict("请先登记本次提示回看，再确认已展示")


def _prior_help(conn, project_id, situation_id):
    rows = conn.execute(
        "SELECT seq,id,delivered,result FROM study_turns "
        "WHERE project_id=? AND situation_id=? AND state='completed' "
        "UNION ALL "
        "SELECT source.seq,source.id,review.delivered,source.result FROM hint_reviews AS review "
        "JOIN study_turns AS source ON source.id=review.source_turn_id "
        "WHERE review.project_id=? AND review.situation_id=? ORDER BY seq",
        (project_id, situation_id, project_id, situation_id),
    )
    hints = {}
    for row in rows:
        kind = json.loads(row["result"])["help_kind"]
        if kind == "key_hint" and row["delivered"]:
            hints[row["id"]] = "delivered"
        elif kind in {"key_hint", "uncertain"}:
            # A second view with no receipt cannot erase an earlier confirmed exposure.
            hints.setdefault(row["id"], "uncertain")
    return hints


def _reserve(
    conn,
    project,
    objective,
    submission_id,
    answer,
    selected,
    owner,
    in_reply_to,
    question_id,
    practice,
    session_id,
    observe_existing,
):
    project_id = project["id"]
    existing = conn.execute(
        "SELECT * FROM study_turns WHERE project_id=? AND submission_id=?",
        (project_id, submission_id),
    ).fetchone()
    if existing is not None:
        if (
            existing["objective_id"] or (objective["id"] if objective["is_default"] else None)
        ) != objective["id"]:
            raise SubmissionConflict("同一提交编号所对应的目标已改变")
        if question_id is None and questions.practice_card(
            conn, objective["id"], existing["question_id"]
        ):
            raise SubmissionConflict("重放练习作答须提供原题号")
        if question_id is not None and existing["question_id"] != question_id:
            raise SubmissionConflict("同一提交编号所对应的题卡已改变")
        if existing["answer"] != answer or json.loads(existing["material_ids"]) != selected:
            raise SubmissionConflict("同一提交编号的作答或材料已改变")
        if in_reply_to != _UNSPECIFIED and in_reply_to != existing["in_reply_to"]:
            raise SubmissionConflict("同一提交编号所对应的问题已改变")
        if (
            observe_existing
            or existing["state"] == "completed"
            or json.loads(existing["result"]).get("error_code") == "canceled"
        ):
            return existing

    now = time.time()
    active = conn.execute(
        "SELECT id FROM study_turns WHERE project_id=? AND state='running' AND lease_until>?",
        (project_id, now),
    ).fetchone()
    if active:
        raise TurnBusy("这个项目正在生成回复，请稍后重试")

    runs.interrupt_expired(conn, project_id, now)
    visible = (
        {m["id"]: m["version"] for m in library.list_materials(conn, project_id)}
        if selected
        else {}
    )
    if not set(selected) <= visible.keys():
        raise KeyError("选中的材料不在这个项目中")

    if existing is not None:
        attempt = runs.attempts(conn, existing["id"]) + 1
        if attempt > runs.MAX_ATTEMPTS:
            raise SubmissionConflict("这次作答的执行次数已用尽")
        later = conn.execute(
            """SELECT 1 FROM study_turns t LEFT JOIN study_questions q ON q.id=t.question_id
               WHERE t.project_id=? AND (t.objective_id=? OR (t.objective_id IS NULL AND ?))
               AND t.seq>? AND ((? IS NULL AND coalesce(q.purpose,'study')='study') OR t.question_id=?)
               LIMIT 1""",
            (
                project_id,
                objective["id"],
                objective["is_default"],
                existing["seq"],
                practice["id"] if practice else None,
                practice["id"] if practice else None,
            ),
        ).fetchone()
        if later:
            raise SubmissionConflict("已有后续作答，请从最近一轮继续")
        turn_id = existing["id"]
        # A retry occupies the same row. A failed attempt may have already used
        # a different PDF edition; an interrupted attempt has no proven scope.
        failed_result = json.loads(existing["result"]) if existing["state"] == "failed" else {}
        retry_provenance = store.encode(
            {
                "model_context": failed_result.get("model_context"),
                "usage": json.loads(existing["result"]).get("usage", {}),
            }
        )
        conn.execute(
            "UPDATE study_turns SET state='running',owner=?,lease_until=?,result=? WHERE id=?",
            (owner, now + LEASE_SECONDS, retry_provenance, turn_id),
        )
    else:
        attempt = 1
        if practice is not None:
            if in_reply_to not in (_UNSPECIFIED, None):
                raise SubmissionConflict("练习题的交卷上下文不一致")
            previous_id = None
            card_id = practice["id"]
            stage, prompt, situation_id = "initial", practice["prompt"], card_id
        else:
            previous = questions.latest_completed(conn, project_id, objective)
            previous_id = previous["id"] if previous is not None else None
            if in_reply_to != _UNSPECIFIED and in_reply_to != previous_id:
                raise SubmissionConflict("项目中已有新的问题，请重新核对后作答")
            card = questions.current_card(conn, objective["id"], previous)
            if question_id is not None and (card is None or card["question_id"] != question_id):
                raise SubmissionConflict("作答与当前题卡不一致")
            if (
                previous is not None
                and json.loads(previous["result"])["next_action"] == "complete_goal"
            ):
                raise ValueError("已完成这个学习目标")
            stage, prompt, situation_id = store.current_question(
                dict(project, goal=objective["goal"]), previous
            )
            if card:
                prompt = card["prompt"]
                if previous is None:
                    situation_id = card["question_id"]
            card_id = card["question_id"] if card else None
        # Freeze what was known when these words arrived. A receipt from a later
        # page load must not retrospectively change which question they answer.
        situation_delivered = stage == "initial" or bool(
            conn.execute(
                "SELECT 1 FROM study_turns WHERE project_id=? AND id=? AND delivered=1",
                (project_id, situation_id),
            ).fetchone()
        )
        if card_id:
            lessons.bind_display(conn, project_id, objective["id"], session_id, card_id)
        hints = _prior_help(conn, project_id, situation_id)
        hints.update(
            lessons.prior_exposures(
                conn, project_id, objective["id"], card_id, selected, session_id
            )
        )
        turn_id = uuid4().hex
        conn.execute(
            "INSERT INTO study_turns(id,project_id,submission_id,answer,material_ids,stage,prompt,"
            "situation_id,prior_help,in_reply_to,situation_delivered,state,owner,lease_until,question_id,submitted_at,objective_id,run_editions) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,'running',?,?,?,?,?,?)",
            (
                turn_id,
                project_id,
                submission_id,
                answer,
                store.encode(selected),
                stage,
                prompt,
                situation_id,
                store.encode(hints),
                previous_id,
                situation_delivered,
                owner,
                now + LEASE_SECONDS,
                card_id,
                now,
                objective["id"],
                store.encode({mid: visible[mid] for mid in selected}) if observe_existing else None,
            ),
        )
    runs.event(conn, turn_id, "running", attempt)
    return conn.execute("SELECT * FROM study_turns WHERE id=?", (turn_id,)).fetchone()


def reserve(
    conn: sqlite3.Connection,
    project_id: str,
    submission_id: str,
    answer: str,
    material_ids: list[str],
    *,
    in_reply_to: str | None = _UNSPECIFIED,
    question_id: str | None = None,
    objective_id: str | None = None,
    session_id: str | None = None,
    path_id: str | None = None,
    editions: dict[str, str] | None = None,
    replay: bool = False,
) -> tuple[str, str | None]:
    if not submission_id.strip() or not answer.strip():
        raise ValueError("请填写本次作答，并提供提交编号")
    selected = sorted(set(material_ids))
    owner = uuid4().hex
    project = get_project(conn, project_id)
    objective = questions.objective_for(conn, project, objective_id)
    practice = questions.practice_card(conn, objective["id"], question_id)
    existing = conn.execute(
        "SELECT id,run_editions FROM study_turns WHERE project_id=? AND submission_id=?",
        (project_id, submission_id),
    ).fetchone()
    if editions is not None:
        # Replays retain the versions accepted with the original submission.
        current = (
            json.loads(existing["run_editions"])
            if existing and existing["run_editions"]
            else {m["id"]: m["version"] for m in library.list_materials(conn, project_id)}
        )
        if set(selected) != editions.keys() or any(
            current.get(mid) != ver for mid, ver in editions.items()
        ):
            raise SubmissionConflict("本题选材版本已改变，请重新确认")
    requested_path = path_id
    if existing:
        prior = conn.execute(
            """SELECT coalesce(a.path_id,u.requested_path_id),s.session_id FROM study_turns t LEFT JOIN unlinked_paths u ON u.turn_id=t.id LEFT JOIN attempt_paths a ON a.turn_id=t.id LEFT JOIN turn_sessions s ON s.turn_id=t.id WHERE t.id=?""",
            (existing["id"],),
        ).fetchone()
        if tuple(prior) != (path_id, session_id):
            raise SubmissionConflict("同一提交编号的路径或会话已改变")
    elif path_id:
        try:
            paths.require_goal(conn, project_id, path_id, objective["id"])
        except (ValueError, KeyError):
            if not practice or not json.loads(practice["grading"]).get("origin"):
                raise
            path_id = None
    turn = _reserve(
        conn,
        project,
        objective,
        submission_id,
        answer,
        selected,
        owner,
        in_reply_to,
        question_id,
        practice,
        session_id,
        replay
        or editions is not None
        or (existing is not None and existing["run_editions"] is not None),
    )
    if not existing:
        if path_id:
            conn.execute("INSERT INTO attempt_paths VALUES(?,?)", (turn["id"], path_id))
        elif requested_path:
            conn.execute("INSERT INTO unlinked_paths VALUES(?,?)", (turn["id"], requested_path))
        if session_id:
            conn.execute("INSERT INTO turn_sessions VALUES(?,?)", (turn["id"], session_id))
    return turn["id"], owner if turn["owner"] == owner else None


def retry(conn: sqlite3.Connection, project_id: str, run_id: str, after: int) -> str | None:
    # The caller holds the write lock through the cursor check and new claim.
    current = runs.page(conn, project_id, run_id)
    if after != current.last_seq or current.state not in {"failed", "interrupted"}:
        raise SubmissionConflict("教学运行的状态或事件序号已改变，请刷新")
    if current.reason == "budget_exhausted":
        raise SubmissionConflict("这次作答的执行次数已用尽")
    turn = runs.load(conn, project_id, run_id)
    if not runs.editions_match(conn, turn):
        if current.reason != "material_changed":
            runs.interrupt_expired(conn, project_id, time.time())
            conn.execute(
                """UPDATE study_turns SET state='failed',owner=NULL,lease_until=0,
                   result=json_patch(result,?) WHERE id=?""",
                (store.encode(runs.MATERIAL_CHANGED), run_id),
            )
            runs.event(conn, run_id, "failed")
        return None
    project = get_project(conn, project_id)
    objective = questions.objective_for(conn, project, turn["objective_id"])
    practice = questions.practice_card(conn, objective["id"], turn["question_id"])
    owner = uuid4().hex
    _reserve(
        conn,
        project,
        objective,
        turn["submission_id"],
        turn["answer"],
        json.loads(turn["material_ids"]),
        owner,
        turn["in_reply_to"],
        turn["question_id"],
        practice,
        None,
        False,
    )
    return owner


def _tutor_reply(
    conn: sqlite3.Connection, model: "TutorModel", turn: sqlite3.Row, owner: str, **context
) -> TutorReply:
    turn_id = turn["id"]

    def check_owner() -> None:
        claim = conn.execute(
            "SELECT owner,lease_until FROM study_turns WHERE id=?", (turn_id,)
        ).fetchone()
        if claim["owner"] != owner or claim["lease_until"] <= time.time():
            raise TurnBusy("这次教学执行已停止")
        runs.require_editions(conn, turn)

    check_owner()
    guard = before_model_call.set(check_owner)
    try:
        with runs.meter_calls(conn, turn_id, owner) as record_aggregate:
            try:
                reply = model.reply(**context)
            except ModelUnavailable as exc:
                record_aggregate(exc.usage)
                raise
            record_aggregate(reply.usage)
            return reply
    finally:
        before_model_call.reset(guard)


def execute(
    connect: Callable[[], sqlite3.Connection],
    model: "TutorModel | None",
    project_id: str,
    turn_id: str,
    owner: str,
) -> dict:
    with closing(connect()) as conn:
        turn = runs.load(conn, project_id, turn_id)
        if turn["owner"] != owner or turn["lease_until"] <= time.time():
            raise TurnBusy("这次执行已停止，请刷新查看结果")
        objective = questions.objective_for(
            conn, get_project(conn, project_id), turn["objective_id"]
        )
        practice = questions.practice_card(conn, objective["id"], turn["question_id"])
        selected = json.loads(turn["material_ids"])
        answer = turn["answer"]
        provenance = {"retrieved": [], "model_context": None}
        try:
            if practice is not None:
                with conn:
                    conn.execute("BEGIN")
                    runs.require_editions(conn, turn)
                    result = grade_practice(conn, turn, practice, selected)
            else:
                # Use one SQLite snapshot so a concurrent PDF replacement cannot pair old
                # history with passages from another edition. Release it before inference.
                with conn:
                    conn.execute("BEGIN")
                    runs.require_editions(conn, turn)
                    context = prepare_context(conn, turn, objective["goal"], selected, provenance)
                passages = context.passages
                issues = context.reading_issues
                awaiting_review = bool(context.question_in_scope and issues and not passages)
                if awaiting_review:
                    reply = review_reply(issues, {})
                elif context.question_in_scope:
                    if model is None:
                        raise ModelUnavailable("尚未配置模型，请配置后重试。")
                    reply = _tutor_reply(
                        conn,
                        model,
                        turn,
                        owner,
                        goal=objective["goal"],
                        stage=turn["stage"],
                        answer=answer,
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
                    goal=objective["goal"],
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
                            "goal": objective["goal"],
                            "prompt": result["transfer_prompt"],
                            "sources": sources,
                        }
            state = "completed"
        except ModelUnavailable as exc:
            # Custom models can put request content in an exception. Only known
            # user-facing diagnostics may cross this boundary.
            if exc.reason == INVALID_ANSWER_EXCERPT:
                result = {
                    "error_code": "invalid_model_reply",
                    "error": "教学判读返回的作答编号无效，可重试原话。",
                }
            else:
                message = str(exc)
                if message not in {
                    "模型回复超时，请稍后重试。",
                    "模型服务认证失败。请核对服务端密钥和模型权限。",
                    "模型服务已限流或额度不足，请稍后重试。",
                    "尚未配置模型，请配置后重试。",
                }:
                    message = "教学模型暂时无法回复，请检查模型配置后重试。"
                result = {"error_code": "model_unavailable", "error": message}
            state = "failed"
        except TurnBusy:
            raise
        except runs.MaterialChanged:
            state, result = "failed", dict(runs.MATERIAL_CHANGED)
        except (KeyError, ValueError, TypeError, AttributeError):
            result = {
                "error_code": "invalid_model_reply",
                "error": "辅导回复未通过核对，可重试原话。",
            }
            state = "failed"
        except Exception:
            result = {
                "error_code": "processing_failed",
                "error": "处理这轮作答时遇到问题，可重试原话。",
            }
            state = "failed"

        result.update(provenance)
        with conn:
            # The clock check must follow lock acquisition: an earlier writer may
            # have held the database until after the lease expired.
            conn.execute("BEGIN IMMEDIATE")
            if not runs.editions_match(conn, turn):
                state, result = "failed", dict(runs.MATERIAL_CHANGED)
            # Freeze known usage in the legacy business receipt. Later reports
            # remain in the run ledger and cannot change this committed response.
            result["usage"] = runs.reported_usage(conn, turn_id, json.loads(turn["result"]))
            updated = conn.execute(
                "UPDATE study_turns SET state=?,result=?,owner=NULL,lease_until=0 WHERE id=? AND state='running' AND owner=? AND lease_until>?",
                (state, store.encode(result), turn["id"], owner, time.time()),
            )
            if not updated.rowcount:
                raise TurnBusy("这次执行已停止，请刷新查看结果")
            runs.event(conn, turn_id, state)
            if result.get("next_action") == "verify_in_new_situation":
                questions.publish(conn, objective["id"], turn["id"], result["transfer_prompt"])
            view = store.saved_turn(conn, turn["id"])
        return view


def execute_background(
    connect: Callable[[], sqlite3.Connection],
    model: "TutorModel | None",
    project_id: str,
    turn_id: str,
    owner: str,
) -> None:
    try:
        execute(connect, model, project_id, turn_id, owner)
    except TurnBusy:
        # A cancel or retry has already settled this claim.
        return


def submit(
    connect: Callable[[], sqlite3.Connection],
    model: "TutorModel | None",
    project_id: str,
    submission_id: str,
    answer: str,
    material_ids: list[str],
    *,
    in_reply_to: str | None = _UNSPECIFIED,
    question_id: str | None = None,
    objective_id: str | None = None,
    session_id: str | None = None,
    path_id: str | None = None,
    editions: dict[str, str] | None = None,
) -> dict:
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        turn_id, owner = reserve(
            conn,
            project_id,
            submission_id,
            answer,
            material_ids,
            in_reply_to=in_reply_to,
            question_id=question_id,
            objective_id=objective_id,
            session_id=session_id,
            path_id=path_id,
            editions=editions,
        )
        if owner is None:
            return store.saved_turn(conn, turn_id)
    return execute(connect, model, project_id, turn_id, owner)
