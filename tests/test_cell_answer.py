"""Compare short measurement answers at the actual submit and receipt endpoints."""

import pytest
from portable_multiformat import fixtures, project, upload
from test_app import api
from test_passage_evidence import GOAL

from study_route.agent.runtime import TutorReply


class ConfidentTutor:
    def __init__(self, support_cell):
        self.support_cell = support_cell

    def reply(self, *, stage, answer, passages, **kwargs):
        cells = [
            p
            for p in passages
            if p["locator"]["sheet"] == "采样结果"
            and (stage == "initial" or p["locator"]["range"] == self.support_cell)
        ]
        refs = [{"passage_id": p["id"], "quote": "24"} for p in cells]
        return TutorReply(
            "sufficient",
            answer,
            "说明理由。",
            "clarification",
            [],
            "请按 2025 年的记录回答火山组乙的温度及单位。",
            {},
            support=refs,
            coverage="full",
        )


@pytest.mark.parametrize(
    ("cell", "answer", "status"),
    [
        ("B2", "火山组乙 2024 年温度为 24℃。", "unconfirmed"),
        ("B2", "24℃", "unconfirmed"),
        ("C2", "火山组乙 2025 年温度为 24千克。", "unconfirmed"),
        ("C2", "不是24℃。", "unconfirmed"),
        ("C2", "火山组乙 2024 年温度为 24℃。", "unconfirmed"),
        ("C2", "25℃", "unconfirmed"),
        ("C2", "火山组乙 2025 年温度为 24℃。", "independent"),
    ],
)
def test_grade_year_and_unit_against_issued_cells(tmp_path, cell, answer, status):
    with api(tmp_path, ConfidentTutor(cell)) as client:
        base = project(client, GOAL)
        material = upload(client, base, "data.xlsx", fixtures()["trials.xlsx"]).json()

        def submit(key, words, anchor):
            return (
                client.post(
                    base + "/turns",
                    json={
                        "submission_id": key,
                        "answer": words,
                        "in_reply_to": anchor,
                        "material_ids": [material["id"]],
                    },
                )
                .raise_for_status()
                .json()
            )

        first = submit("issue", "火山组乙 2025 年温度为 24℃。", None)
        assert first["next_action"] == "verify_in_new_situation"
        client.post(base + "/turns/" + first["id"] + "/receipt").raise_for_status()
        turn = submit("answer", answer, first["id"])
        assert turn["state"] == "completed"
        assert turn["status"] == status
        assert (turn["next_action"] == "complete_goal") == (status == "independent")
        assert client.get(base).json()["turns"][-1]["status"] == status


def test_measurement_check_follows_other_source_and_rejects_unverified_prompt():
    from study_route.evidence.cell_answer import check_cell_answer
    from study_route.materials.tabular import parse

    # A different row, year, column, signed decimal and unit go through the actual table parser.
    raw = "地点,2031 水位（m）,2030 水位（m）\n南闸,-1.5,-1.5\n".encode()
    block = next(b for b in parse(raw, ".csv").blocks if b.locator["range"] == "B2")
    passage = {
        "id": "water",
        "version": "v",
        "kind": block.kind,
        "locator": block.locator,
        "text": block.text,
    }
    refs = [{"passage_id": "water"}]
    goal = "找到南闸 2031 年水位及单位。"

    def check(prompt, answer):
        return check_cell_answer(goal, prompt, answer, [passage], refs)

    verified = check("请回答南闸 2031 年的水位及单位。", "-1.50 m")
    assert verified["outcome"] == "verified"
    assert verified["locator"] == block.locator and verified["version"] == "v"
    assert check("请回答北闸 2031 年的水位及单位。", "-1.5m")["outcome"] != "verified"
    assert check("请解释南闸 2031 年的水位为什么变化。", "-1.5m")["outcome"] != "verified"
    assert check("请回答南闸 2031 年的水位及单位。", "-1 . 5m")["outcome"] != "verified"


def test_an_explicit_sheet_lookup_with_only_unstructured_support_is_unconfirmed():
    from study_route.evidence.cell_answer import check_cell_answer

    goal = "请从工作表查找南闸 2031 年水位及单位。"
    source = {"id": "note", "kind": "text", "text": "南闸 2031 年水位为 1.5m。"}
    assert check_cell_answer(goal, goal, "1.5m", [source], [{"passage_id": "note"}]) == {
        "outcome": "unresolved_target"
    }
