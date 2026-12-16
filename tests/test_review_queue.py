from contextlib import closing

from test_app import api
from test_quiz_workflow import FixedAuthor, setup_quiz

from study_route.db import connect


def test_due_order_is_rebuilt_from_linked_attempts_in_submission_order(tmp_path, monkeypatch):
    import time

    now = 1_800_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    with api(tmp_path, FixedAuthor()) as client:
        url, req = setup_quiz(client)
        a = req["objective_id"]
        b = client.post(url + "/objectives", json={"goal": "另一个目标"}).json()["id"]
        path = (
            client.post(
                url + "/paths",
                json={
                    "name": "计划",
                    "strategy": "teach_first",
                    "modules": [
                        {
                            "name": "一",
                            "objectives": [
                                {"objective_id": a, "kind": "memory"},
                                {"objective_id": b, "kind": "concept"},
                            ],
                        }
                    ],
                },
            )
            .raise_for_status()
            .json()["id"]
        )
        queue = url + "/paths/" + path + "/queue"
        response = client.get(queue)
        assert response.status_code == 200, response.text
        assert response.json()["next"]["reason"] == "teach"
        paper = client.post(
            url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]}
        ).json()
        q = paper["questions"][0]["question_id"]
        body = {
            "submission_id": "first",
            "question_id": q,
            "objective_id": a,
            "path_id": path,
            "answer": "A",
            "material_ids": req["material_ids"],
        }
        first = client.post(url + "/turns", json=body).raise_for_status().json()
        current = client.get(queue).json()
        due = current["reviews"][0]["due_at"]
        assert due > now and current["reviews"][0]["attempt_ids"] == [first["id"]]
        assert client.post(url + "/turns", json=body).json() == first
        assert client.get(queue).json()["reviews"][0]["due_at"] == due
        now = due + 1
        assert client.get(queue).json()["next"]["reason"] == "review"
        client.post(
            url + "/questions",
            json={"objective_id": b, "request_id": "pending", "path_id": path, "in_reply_to": None},
        ).raise_for_status()
        assert client.get(queue).json()["next"]["reason"] == "answer_pending"
        second = (
            client.post(url + "/turns", json=body | {"submission_id": "second", "answer": "D"})
            .raise_for_status()
            .json()
        )
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE study_turns SET submitted_at=? WHERE id=?",
                (first["submitted_at"] - 86400, second["id"]),
            )
        review = client.get(queue).json()["reviews"][0]
        assert review["attempt_ids"] == [second["id"], first["id"]]
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE study_turns SET submitted_at=NULL WHERE id=?", (second["id"],))
        assert client.get(queue).json()["reviews"][0]["due_at"] == due


def test_default_due_dates_match_the_pinned_scheduler_on_the_same_input():
    import pytest

    from study_route.activities.review import schedule

    start = 1800000000.0
    events = [
        (start + day * 86400, quality, False)
        for day, quality in [(0, 1.0), (0.01, 1.0), (4, 0.0), (8, 1.0)]
    ]
    expected = {
        "memory": [1800009975.2301843, 1800009975.2301843, 1800350540.6619084, 1800720060.967465],
        "concept": [1800554376.96, 1800554376.96, 1800422104.7236621, 1801072585.8393135],
        "procedure": [1800540691.2, 1800540691.2, 1800418655.200678, 1801049784.833458],
        "design": [1802459358.72, 1802459358.72, 1800657074.214613, 1801997723.744243],
    }
    for kind, dates in expected.items():
        for i, due in enumerate(dates):
            assert schedule(kind, events[: i + 1], 0.9)[0] == pytest.approx(due, rel=0, abs=0.001)


def test_all_deferred_goals_offer_first_as_fallback(tmp_path):
    with api(tmp_path, FixedAuthor()) as c:
        url, req = setup_quiz(c)
        a = req["objective_id"]
        path = (
            c.post(
                url + "/paths",
                json={
                    "name": "p",
                    "strategy": "probe_first",
                    "modules": [
                        {"name": "m", "objectives": [{"objective_id": a, "kind": "memory"}]}
                    ],
                },
            )
            .raise_for_status()
            .json()["id"]
        )
        c.post(
            url + "/paths/" + path + "/objectives/" + a + "/preference", json={"state": "deferred"}
        ).raise_for_status()
        step = c.get(url + "/paths/" + path + "/queue").json()["next"]
        assert step and step["objective_id"] == a and step["reason"] == "probe" and step["deferred"]
