import csv
import io

import pytest
from openpyxl import Workbook
from test_app import api
from test_quiz_workflow import setup_quiz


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
