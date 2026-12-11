"""Transfer judgments must use the goal and passages available when the question was issued."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from test_materials import pdf_bytes

from study_route.materials import library
from study_route.turns import service

GOAL = "解释极端值怎样影响平均数和中位数"
BASIS = "平均数用总和除以个数，中位数按排序后中间的位置确定。"
DISTRACTOR = "平均数与中位数：本周只展示统计图表。"
PROMPT = "在一家小店新聘一名高薪员工后，用自己选的数据解释两种统计量的变化。"


@pytest.fixture
def workspace(tmp_path):
    def connect():
        conn = sqlite3.connect(tmp_path / "study.db")
        conn.row_factory = sqlite3.Row
        return conn

    with closing(connect()) as conn, conn:
        library.init_db(conn)
        service.init_db(conn)
        project = service.create_project(conn, "统计", GOAL)["id"]
        selected = [
            library.ingest(conn, tmp_path, project, name, pdf_bytes(content))["id"]
            for name, content in (("教材.pdf", BASIS), ("附录.pdf", DISTRACTOR))
        ]
    return connect, project, selected


class Judgment:
    def __init__(self, coverage="full", with_support=True):
        self.coverage = coverage
        self.with_support = with_support
        self.calls = []

    def reply(self, *, goal, answer, history, passages, stage):
        self.calls.append((goal, history, passages))
        passage = next(p for p in passages if BASIS in p["text"])
        ref = {"passage_id": passage["id"], "quote": BASIS}
        return SimpleNamespace(
            coverage=self.coverage,
            evidence_quote=answer,
            sufficiency="sufficient",
            help_kind="clarification",
            text="请说说理由。",
            usage={},
            citations=[],
            support=[ref] if self.with_support else [],
            transfer_prompt=PROMPT,
        )


def submit(workspace, model, key, answer):
    connect, project, selected = workspace
    turn = service.submit(connect, model, project, key, answer, selected)
    assert turn["state"] == "completed", turn["error"]
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, turn["id"])
    return turn


def issue(workspace):
    first = submit(workspace, Judgment(), "first", "极端值改变总和，但未必改变排序中间的数。")
    assert first["next_action"] == "verify_in_new_situation"
    return first


def test_transfer_uses_issued_basis_even_when_search_order_changes(workspace, monkeypatch):
    first = issue(workspace)
    connect, project, selected = workspace
    with closing(connect()) as conn:
        distractor = library.search_candidates(conn, project, selected[1:], "统计")
        assert len(distractor) == 1
    monkeypatch.setattr(library, "search_candidates", lambda *args: distractor)
    grader = Judgment()
    result = submit(
        workspace, grader, "transfer", "工资为二、三、四，加上一百后均值增加，中间两项为三和四。"
    )
    goal, history, passages = grader.calls[0]
    assert [p["material_id"] for p in passages] == [selected[0]]
    assert goal == GOAL and history[-1]["prompt"] == PROMPT
    assert result["next_action"] == "complete_goal"
    assert result["support"] == first["support"]
    assert "issued_question" not in first
    with closing(connect()) as conn:
        assert "issued_question" not in service.snapshot(conn, project)["turns"][0]


@pytest.mark.parametrize(
    ("coverage", "with_support"),
    [
        ("partial", True),
        ("missing", True),
        ("full", False),
    ],
)
def test_incomplete_basis_cannot_confirm_transfer(workspace, coverage, with_support):
    issue(workspace)
    result = submit(
        workspace, Judgment(coverage, with_support), "weak", "这句话即使被判作充分也需要材料。"
    )
    assert (result["sufficiency"], result["status"], result["next_action"]) == (
        "unknown",
        "unconfirmed",
        "ask_for_explanation",
    )


@pytest.mark.parametrize(
    "damage",
    [
        "legacy",
        "goal",
        "prompt",
        "page",
        "version",
        "quote",
        "bad_locator",
        "bad_version",
        "bool_page",
        "box",
        "parser_version",
        "locator",
        "kind",
    ],
)
def test_unverifiable_issued_question_recovers_without_exporting_old_answer(workspace, damage):
    first = issue(workspace)
    connect, project, _ = workspace
    with closing(connect()) as conn, conn:
        raw = json.loads(
            conn.execute("SELECT result FROM study_turns WHERE id=?", (first["id"],)).fetchone()[0]
        )
        if damage == "legacy":
            raw.pop("issued_question", None)
        elif damage in {"goal", "prompt"}:
            raw["issued_question"][damage] = "另一份学习目标或题面"
        elif damage in {"bad_locator", "bad_version", "bool_page"}:
            field, value = {
                "bad_locator": ("material_id", {}),
                "bad_version": ("version", []),
                "bool_page": ("page", True),
            }[damage]
            raw["issued_question"]["sources"][0][field] = value
        else:
            raw["issued_question"]["sources"][0][damage] = "与原材料不一致"
        conn.execute("UPDATE study_turns SET result=? WHERE id=?", (json.dumps(raw), first["id"]))
    old_answer = "这句是旧题作答，只能保存在我的本地记录里。"
    grader = Judgment()
    recovery = submit(workspace, grader, "old", old_answer)
    assert not grader.calls
    assert recovery["coverage"] is None
    assert recovery["answer"] == old_answer and recovery["status"] == "unconfirmed"
    assert recovery["next_action"] == "verify_in_new_situation"
    assert recovery["transfer_prompt"] != PROMPT
    fresh = submit(workspace, grader, "new", "我另选一家工厂来说明工资变化。")
    assert fresh["next_action"] == "complete_goal"
    assert old_answer not in str(grader.calls)
