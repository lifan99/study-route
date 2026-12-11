"""Use two objectives in one project and retry both kinds of request."""

from test_app import api, pdf, project
from test_short_answer_flow import Tutor


def test_objective_scopes_issue_submission_history_and_completion(tmp_path):
    with api(tmp_path, Tutor()) as client:
        url = "/api/projects/" + project(client)
        first = client.get(url).json()["question"]
        a = first["objective_id"]
        second = client.post(url + "/objectives", json={"goal": "解释另一个目标"})
        assert second.status_code == 201, second.text
        b = second.json()["id"]
        assert [o["id"] for o in client.get(url + "/objectives").json()] == [a, b]
        target = url + "?objective_id=" + b
        other_card = client.get(target).json()["question"]
        assert other_card["objective_id"] == b and other_card != first
        request = {"request_id": "same-issue", "objective_id": a, "in_reply_to": None}
        assert client.post(url + "/questions", json=request).json() == first
        assert (
            client.post(url + "/questions", json=request | {"objective_id": b}).status_code == 409
        )
        material = client.post(url + "/materials", files={"file": ("s.pdf", pdf())}).json()["id"]
        body = {
            "submission_id": "once",
            "question_id": first["question_id"],
            "objective_id": a,
            "material_ids": [material],
            "answer": "Velocity changes when turning.",
            "in_reply_to": None,
        }
        one = client.post(url + "/turns", json=body).raise_for_status().json()
        assert one["state"] == "completed"
        assert client.get(target).json()["turns"] == []
        client.post(url + "/turns/" + one["id"] + "/receipt").raise_for_status()
        done = (
            client.post(
                url + "/turns",
                json=body
                | {
                    "submission_id": "finish",
                    "question_id": one["next_question_id"],
                    "in_reply_to": one["id"],
                },
            )
            .raise_for_status()
            .json()
        )
        assert done["next_action"] == "complete_goal"
        assert client.get(target).json()["question"] == other_card
        second_body = body | {"objective_id": b, "question_id": other_card["question_id"]}
        assert client.post(url + "/turns", json=second_body).status_code == 409
        assert client.post(url + "/turns", json=body | {"objective_id": b}).status_code == 409
        assert (
            client.post(url + "/turns", json=second_body | {"submission_id": "b"}).json()["state"]
            == "completed"
        )
        assert client.post(url + "/turns", json=body).json() == one | {"delivery": "delivered"}
        assert client.get(url).json()["question"] is None
        assert len(client.get(target).json()["turns"]) == 1
        foreign = "/api/projects/" + project(client, "独立项目")
        assert client.get(foreign + "?objective_id=" + b).status_code in (404, 409)


def test_v1_receipt_and_bound_attempt_survive_atomic_upgrade(tmp_path):
    import sqlite3
    from contextlib import closing

    import pytest

    from study_route.db import connect
    from study_route.turns import questions, store

    with closing(connect(tmp_path)) as db, db:
        db.executescript(store.SCHEMA)
        # Exact constraints of the released one-objective intermediate schema.
        db.executescript("""
            CREATE TABLE study_objectives(id TEXT PRIMARY KEY, project_id TEXT NOT NULL UNIQUE REFERENCES projects(id), goal TEXT NOT NULL);
            CREATE TABLE study_questions(id TEXT PRIMARY KEY, objective_id TEXT NOT NULL REFERENCES study_objectives(id), origin_turn_id TEXT UNIQUE REFERENCES study_turns(id), prompt TEXT NOT NULL);
            CREATE TABLE study_issue_requests(objective_id TEXT NOT NULL REFERENCES study_objectives(id), request_id TEXT NOT NULL, in_reply_to TEXT REFERENCES study_turns(id), question_id TEXT NOT NULL REFERENCES study_questions(id),PRIMARY KEY(objective_id,request_id));
            ALTER TABLE study_turns ADD COLUMN question_id TEXT REFERENCES study_questions(id);
            ALTER TABLE study_turns ADD COLUMN submitted_at REAL;
            PRAGMA user_version=1;
        """)
        pid, oid, qid = "p", questions._id("p", "objective", "目标"), "archived"
        db.execute("INSERT INTO projects VALUES('p','合成','目标')")
        db.execute("INSERT INTO study_objectives VALUES(?,?,?)", (oid, pid, "目标"))
        db.execute("INSERT INTO study_questions VALUES(?,?,NULL,'旧题')", (qid, oid))
        db.execute("INSERT INTO study_issue_requests VALUES(?,'once',NULL,?)", (oid, qid))
        db.execute(
            """INSERT INTO study_turns(id,project_id,submission_id,answer,material_ids,
            stage,prompt,situation_id,prior_help,state,question_id) VALUES('attempt','p','ans',
            '合成原话','[]','initial','旧题','p','{}','failed',?)""",
            (qid,),
        )
    with closing(connect(tmp_path)) as db:
        old = list(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name"))
        db.set_authorizer(
            lambda action, name, value, *_: (
                sqlite3.SQLITE_DENY
                if (action, name, value) == (sqlite3.SQLITE_PRAGMA, "user_version", "2")
                else sqlite3.SQLITE_OK
            )
        )
        with pytest.raises(sqlite3.DatabaseError, match="authorized"), db:
            store.init_db(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert list(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name")) == old
    for _ in range(2):
        with api(tmp_path) as client:
            [row] = client.get("/api/projects/p").json()["turns"]
            assert (row["attempt_id"], row["question_id"], row["submitted_at"]) == (
                "attempt",
                qid,
                None,
            )
            receipt = (
                client.post(
                    "/api/projects/p/questions",
                    json={"request_id": "once", "objective_id": oid, "in_reply_to": None},
                )
                .raise_for_status()
                .json()
            )
            assert receipt["question_id"] == qid
        with closing(connect(tmp_path)) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_explicit_practice_card_replay_privacy_and_independent_retake(tmp_path):
    import json
    from contextlib import closing

    from study_route.db import connect
    from study_route.materials import library
    from study_route.materials.quotes import source_reference

    with api(tmp_path, Tutor()) as client:
        pid = project(client)
        url = "/api/projects/" + pid
        first = client.get(url).json()["question"]
        obj = first["objective_id"]
        mat = client.post(url + "/materials", files={"file": ("s.pdf", pdf())}).json()["id"]
        body = {
            "submission_id": "origin",
            "answer": "Velocity changes when turning.",
            "material_ids": [mat],
        }
        origin = client.post(url + "/turns", json=body).raise_for_status().json()
        with closing(connect(tmp_path)) as db, db:
            passage = library.search(db, pid, [mat], "Velocity")[0]
            private = {
                "answers": ["A"],
                "rubric": "PRIVATE-GRADE",
                "sources": [source_reference(passage) | {"quote": passage["text"]}],
            }
            for key in ["one", "two"]:
                db.execute(
                    """INSERT INTO study_questions
                    (id,objective_id,origin_turn_id,prompt,question_type,purpose,public_fields,grading)
                    VALUES(?,?,?,'选出对应项','choice','practice',?,?)""",
                    (
                        key,
                        obj,
                        origin["id"],
                        json.dumps({"options": {"A": "甲", "B": "乙", "C": "丙", "D": "丁"}}),
                        json.dumps(private),
                    ),
                )
        issue = {
            "request_id": "receive",
            "objective_id": obj,
            "in_reply_to": None,
            "question_id": "one",
        }
        public = client.post(url + "/questions", json=issue)
        assert public.status_code == 200, public.text
        assert public.json()["options"]["B"] == "乙" and "PRIVATE-GRADE" not in public.text
        assert (
            client.post(url + "/questions", json=issue | {"question_id": "two"}).status_code == 409
        )
        answer = {
            "objective_id": obj,
            "question_id": "one",
            "submission_id": "try",
            "in_reply_to": None,
            "material_ids": [mat],
            "answer": "B",
        }
        attempt = client.post(url + "/turns", json=answer).raise_for_status().json()
        assert attempt["score"] == "incorrect" and attempt["next_action"] is None
        assert client.post(url + "/turns", json=answer).json() == attempt
        assert client.post(url + "/turns", json=answer | {"question_id": "two"}).status_code == 409
        repeat = (
            client.post(url + "/turns", json=answer | {"submission_id": "again", "answer": "A"})
            .raise_for_status()
            .json()
        )
        assert repeat["score"] == "correct" and repeat["attempt_id"] != attempt["attempt_id"]
        state = client.get(url).raise_for_status()
        assert "PRIVATE-GRADE" not in state.text
        assert state.json()["in_reply_to"] == origin["id"]
        assert state.json()["question"]["question_id"] == origin["next_question_id"]
        assert len(state.json()["turns"]) == 3


def test_switch_away_and_back_preserves_the_issued_question_context(tmp_path):
    with api(tmp_path, Tutor()) as client:
        url = "/api/projects/" + project(client)
        target = client.post(url + "/objectives", json={"goal": "合成第二目标"}).json()["id"]
        mid = client.post(url + "/materials", files={"file": ("s.pdf", pdf())}).json()["id"]
        first = {
            "submission_id": "a",
            "answer": "Velocity changes when turning.",
            "material_ids": [mid],
        }
        turn = client.post(url + "/turns", json=first).raise_for_status().json()
        client.post(url + "/turns/" + turn["id"] + "/receipt").raise_for_status()
        client.post(
            url + "/turns",
            json={
                "objective_id": target,
                "submission_id": "b",
                "answer": "其他目标原话",
                "material_ids": [],
            },
        ).raise_for_status()
        result = (
            client.post(
                url + "/turns",
                json=first
                | {
                    "submission_id": "a2",
                    "question_id": turn["next_question_id"],
                    "in_reply_to": turn["id"],
                },
            )
            .raise_for_status()
            .json()
        )
        assert result["next_action"] == "complete_goal", result["reason"]


def test_failed_answer_resumes_after_activity_on_other_goal(tmp_path):
    from study_route.agent.model import ModelUnavailable

    class Interrupted(Tutor):
        def reply(self, **kw):
            if self.calls == 0:
                self.calls += 1
                raise ModelUnavailable("中断")
            return super().reply(**kw)

    with api(tmp_path, Interrupted()) as c:
        url = "/api/projects/" + project(c)
        a = c.get(url).json()["objective"]["id"]
        b = (
            c.post(url + "/objectives", json={"goal": "Velocity changes"})
            .raise_for_status()
            .json()["id"]
        )
        mat = c.post(url + "/materials", files={"file": ("source.pdf", pdf())}).json()["id"]
        args = {
            "submission_id": "retry-A",
            "objective_id": a,
            "answer": "Velocity changes when turning.",
            "material_ids": [mat],
        }
        failed = c.post(url + "/turns", json=args).raise_for_status().json()
        assert failed["state"] == "failed"
        assert (
            c.post(url + "/turns", json=args | {"objective_id": b, "submission_id": "B"}).json()[
                "state"
            ]
            == "completed"
        )
        response = c.post(url + "/turns", json=args)
        assert response.status_code == 200, response.text
        restored = response.json()
        assert (restored["state"], restored["attempt_id"], restored["submitted_at"]) == (
            "completed",
            failed["attempt_id"],
            failed["submitted_at"],
        )
