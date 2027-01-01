import csv
import io
from contextlib import closing

import pytest
from openpyxl import Workbook
from test_app import api
from test_quiz_workflow import setup_quiz

from study_route.db import connect


@pytest.mark.parametrize("ext", ["csv", "tsv", "txt", "xlsx"])
def test_preview_atomic_and_replay_preserves_explanation(tmp_path, ext):
    with api(tmp_path) as c:
        u, q = setup_quiz(c)
        base = u + "/bank/" + q["objective_id"]

        def preview(rows):
            data = [["prompt", "question_type", "explanation", "tags"], *rows]
            if ext == "xlsx":
                f = io.BytesIO()
                wb = Workbook()
                for row in data:
                    wb.active.append(row)
                wb.save(f)
                raw = f.getvalue()
            else:
                out = io.StringIO()
                csv.writer(out, delimiter="," if ext == "csv" else "\t").writerows(data)
                raw = out.getvalue().encode()
            return c.post(base + "/preview", files={"file": ("cards." + ext, raw)})

        first = ["Explain lookup", "written", "original", "one"]
        assert preview([first, ["", "written", "", ""]]).status_code == 422
        staged = preview([first]).raise_for_status().json()
        assert c.get(u + "/quizzes").json() == []
        batch = c.post(base + "/confirm", json=staged).raise_for_status().json()
        assert c.post(base + "/confirm", json=staged).json() == batch
        newer = preview([["Explain lookup", "written", "changed", "two"]]).json()
        updated = c.post(base + "/confirm", json=newer).raise_for_status().json()
        assert updated["cards"] == [batch["cards"][0] | {"tags": ["one", "two"]}]
        assert updated["cards"][0]["explanation"] == "original"
        question = c.get(u + "/quizzes/" + batch["quiz_id"]).json()["questions"][0]
        assert question["question_id"] == updated["cards"][0]["question_id"]
        assert not c.get(base + "/recall").raise_for_status().json()


def preview_cards(client, base, *rows):
    data = io.StringIO()
    writer = csv.writer(data)
    writer.writerow(["prompt", "question_type", "options", "answers", "tags"])
    writer.writerows(rows)
    return client.post(base + "/preview", files={"file": ("cards.csv", data.getvalue().encode())})


def test_inconsistent_options_rejected_in_file_and_against_bank(tmp_path):
    with api(tmp_path) as c:
        url, q = setup_quiz(c)
        base = url + "/bank/" + q["objective_id"]
        original = ["一小时有多少分钟？", "choice", "10|30|60|90", "C", "时间"]
        reordered = [original[0], "choice", "10|60|30|90", "C", "换算"]
        conflict = preview_cards(c, base, original, reordered)
        assert conflict.status_code == 409
        detail = conflict.json()["detail"]
        assert "2" in detail and "3" in detail and "选项" in detail
        assert c.get(url + "/quizzes").json() == []

        batch = preview_cards(c, base, original).raise_for_status().json()
        c.post(base + "/confirm", json=batch).raise_for_status()
        assert preview_cards(c, base, reordered).status_code == 409
        correction = [*original[:3], "B", "修订"]
        assert preview_cards(c, base, correction).status_code == 409
        other = c.post(url + "/objectives", json={"goal": "估算"}).raise_for_status().json()
        preview_cards(c, url + "/bank/" + other["id"], correction).raise_for_status()


def test_equivalent_grading_merges_tags_but_keeps_blank_order(tmp_path):
    with api(tmp_path) as c:
        url, q = setup_quiz(c)
        base = url + "/bank/" + q["objective_id"]
        first = ["输入 ____ 得到 ____", "fill_in_blank", "", "Blue|green", "one"]
        same = [*first[:3], " blue |GREEN ", "two"]
        batch = preview_cards(c, base, first, same).raise_for_status().json()
        receipt = c.post(base + "/confirm", json=batch).raise_for_status().json()
        assert len(receipt["cards"]) == 1
        assert receipt["cards"][0]["tags"] == ["one", "two"]
        preview_cards(c, base, same).raise_for_status()
        conflict = preview_cards(c, base, [*first[:3], "green|blue", "three"])
        assert conflict.status_code == 409
        detail = conflict.json()["detail"]
        assert "答案" in detail and "blue" not in detail.casefold()


def test_stale_preview_rolls_back_entire_batch_and_keeps_original_receipt(tmp_path):
    with api(tmp_path) as c:
        url, q = setup_quiz(c)
        base = url + "/bank/" + q["objective_id"]
        first = ["一周有七天", "concept", "", "true", "基础"]
        staged = preview_cards(c, base, first).raise_for_status().json()
        receipt = c.post(base + "/confirm", json=staged).raise_for_status().json()
        extra = ["一刻钟是十五分钟", "concept", "", "true", "新增"]
        target = ["一年有十二个月", "concept", "", "true", "日历"]
        retag = [*first[:4], "复习"]
        stale = preview_cards(c, base, extra, retag, [*target[:3], "false", "旧表"]).json()
        current = preview_cards(c, base, target).raise_for_status().json()
        saved = c.post(base + "/confirm", json=current).raise_for_status().json()
        qid = saved["cards"][0]["question_id"]
        attempt = dict(
            submission_id="calendar",
            objective_id=q["objective_id"],
            question_id=qid,
            answer="true",
            material_ids=[],
        )
        answer = c.post(url + "/turns", json=attempt).raise_for_status().json()
        assert answer["score"] == "correct"

        def snapshot():
            with closing(connect(tmp_path)) as db:
                return {
                    table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                    for table in (
                        "imported_cards",
                        "study_questions",
                        "quiz_items",
                        "study_turns",
                        "bank_batches",
                        "preview_receipts",
                    )
                }

        before = snapshot()
        conflict = c.post(base + "/confirm", json=stale)
        assert conflict.status_code == 409
        assert "4" in conflict.json()["detail"] and "答案" in conflict.json()["detail"]
        assert preview_cards(c, base, [*target[:3], "false", "变更"]).status_code == 409
        assert c.post(base + "/confirm", json=staged).json() == receipt
        current["cards"][0]["answers"] = ["false"]
        assert c.post(base + "/confirm", json=current).status_code == 422
        assert snapshot() == before
        assert c.get(url + "/practice/mistakes").json() == []
