"""Issue and settle the current workbench's short answers through HTTP, including lost replies."""

import json
import sqlite3
from contextlib import closing

import pytest
from test_app import api, pdf, project

from study_route.agent.runtime import TutorReply
from study_route.db import connect
from study_route.turns import store


class Tutor:
    def __init__(self):
        self.calls = 0

    def reply(self, *, answer, passages, **kwargs):
        self.calls += 1
        ref = {"passage_id": passages[0]["id"], "quote": "Velocity changes when direction changes."}
        return TutorReply(
            "sufficient",
            answer,
            "请说明理由。",
            "clarification",
            [],
            "比较另一次转弯。",
            {},
            support=[ref],
            coverage="full",
        )


def test_separate_issue_and_answer_replays_across_restart(tmp_path):
    model = Tutor()
    with api(tmp_path, model) as client:
        pid = project(client)
        url = "/api/projects/" + pid
        initial = client.get(url).json()["question"]
        issue = {
            "request_id": "lost-issue",
            "objective_id": initial["objective_id"],
            "in_reply_to": None,
        }
        assert client.post(url + "/questions", json=issue).raise_for_status().json() == initial
        mat = client.post(url + "/materials", files={"file": ("s.pdf", pdf())}).json()["id"]
        body = {
            "submission_id": "answer-one",
            "in_reply_to": None,
            "question_id": initial["question_id"],
            "objective_id": initial["objective_id"],
            "answer": "Turning changes velocity because the direction changes.",
            "material_ids": [mat],
        }
        first = client.post(url + "/turns", json=body).raise_for_status().json()
        assert first["next_action"] == "verify_in_new_situation"
        assert first["attempt_id"] and first["submitted_at"] is not None
    with api(tmp_path, model) as client:
        snapshot = client.get(url).json()
        card = snapshot["question"]
        assert card["question_id"] == first["next_question_id"] != initial["question_id"]
        assert set(card) == {"question_id", "objective_id", "question_type", "prompt"}
        assert "Velocity changes" not in json.dumps(snapshot)
        assert client.post(url + "/questions", json=issue).json() == initial
        new_issue = issue | {"request_id": "second", "in_reply_to": first["id"]}
        assert client.post(url + "/questions", json=new_issue).json() == card
        for change in ({"objective_id": "other"}, {"in_reply_to": first["id"]}):
            assert client.post(url + "/questions", json=issue | change).status_code == 409
        assert client.post(url + "/turns", json=body).json() == first
        for change in (
            {"objective_id": "other"},
            {"question_id": card["question_id"]},
            {"answer": "改答"},
        ):
            assert client.post(url + "/turns", json=body | change).status_code == 409
        client.post(url + "/turns/" + first["id"] + "/receipt").raise_for_status()
        second = body | {
            "submission_id": "answer-two",
            "question_id": card["question_id"],
            "in_reply_to": first["id"],
        }
        final = client.post(url + "/turns", json=second).raise_for_status().json()
        assert final["next_action"] == "complete_goal"
        assert final["attempt_id"] != first["attempt_id"]
        assert client.post(url + "/turns", json=second).json() == final
        assert client.post(url + "/questions", json=new_issue).json() == card
        assert client.get(url).json()["question"] is None
        assert len(client.get(url).json()["turns"]) == 2 and model.calls == 2
        assert (
            client.post(
                url + "/turns",
                json=second | {"submission_id": "new", "question_id": initial["question_id"]},
            ).status_code
            == 409
        )
    with closing(connect(tmp_path)) as db:
        assert (
            db.execute(
                "select count(*) from study_questions where objective_id=?",
                (initial["objective_id"],),
            ).fetchone()[0]
            == 2
        )
        assert (
            db.execute(
                "select count(*) from study_turns where state='completed' and question_id is not null"
            ).fetchone()[0]
            == 2
        )


def test_incremental_schema_rolls_back_and_keeps_legacy_time_unknown(tmp_path, monkeypatch):
    # Old records predate durable question and arrival-time fields.
    with closing(connect(tmp_path)) as db, db:
        db.executescript(store.SCHEMA)
        db.execute("insert into projects values ('p','题','解释速度')")
        db.execute("""insert into study_turns(id,project_id,submission_id,answer,material_ids,stage,
                   prompt,situation_id,prior_help,state,lease_until) values
                   ('old','p','old','原话','[]','initial','旧题','p','{}','failed',123456)""")
        original_schema = list(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name"))
        original_turn = db.execute("SELECT * FROM study_turns").fetchone()

    def fail_before_version(root):
        db = connect(root)

        def deny_version(action, name, value, *rest):
            if action == sqlite3.SQLITE_PRAGMA and name == "user_version" and value is not None:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(deny_version)
        return db

    # Fail the final operation in the actual application startup transaction.
    with monkeypatch.context() as patch:
        patch.setattr("study_route.app.connect", fail_before_version)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            api(tmp_path)
    with closing(connect(tmp_path)) as db:
        assert db.execute("pragma user_version").fetchone()[0] == 0
        assert (
            list(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name")) == original_schema
        )
        assert db.execute("SELECT * FROM study_turns").fetchone() == original_turn
    with api(tmp_path) as client:
        first = client.get("/api/projects/p").json()
        assert first["question"]["question_id"]
        assert first["turns"][0]["answer"] == "原话"
        assert first["turns"][0]["submitted_at"] is None
        assert first["turns"][0]["attempt_id"] == "old"
    with api(tmp_path) as client:
        assert client.get("/api/projects/p").json() == first


def test_old_archive_cannot_overwrite_a_later_settled_attempt(tmp_path):
    from study_route.backup import BackupError, export_backup, restore_backup

    root = tmp_path / "study"
    archive = tmp_path / "before.zip"
    with api(root, Tutor()) as client:
        url = "/api/projects/" + project(client)
        question = client.get(url).json()["question"]
        export_backup(root, archive)
        mat = client.post(url + "/materials", files={"file": ("s.pdf", pdf())}).json()["id"]
        body = {
            "submission_id": "one",
            "answer": "Velocity changes when turning.",
            "question_id": question["question_id"],
            "material_ids": [mat],
        }
        turn = client.post(url + "/turns", json=body).raise_for_status().json()
        assert turn["state"] == "completed"
    with pytest.raises(BackupError, match="新目录或空目录"):
        restore_backup(archive, root)
    latest = tmp_path / "after.zip"
    export_backup(root, latest)
    restored = tmp_path / "restored"
    restore_backup(latest, restored)
    with api(restored, Tutor()) as client:
        assert client.post(url + "/turns", json=body).raise_for_status().json() == turn
        assert client.get(url).json()["question"]["question_id"] == turn["next_question_id"]


def test_publication_failure_cannot_leave_an_answer_or_an_extra_card(tmp_path):
    tutor = Tutor()
    with api(tmp_path, tutor) as client:
        url = "/api/projects/" + project(client)
        initial = client.get(url).json()["question"]
        mat = client.post(url + "/materials", files={"file": ("s.pdf", pdf())}).json()["id"]
        body = {
            "submission_id": "one",
            "answer": "Velocity changes when turning.",
            "material_ids": [mat],
        }
        with closing(connect(tmp_path)) as db, db:
            db.execute("""CREATE TRIGGER stop_publish BEFORE INSERT ON study_questions
                          BEGIN SELECT RAISE(ABORT,'synthetic publication failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="synthetic publication failure"):
            client.post(url + "/turns", json=body)
        snapshot = client.get(url).json()
        assert snapshot["question"] == initial
        [reserved] = snapshot["turns"]
        assert reserved["state"] == "running" and reserved["status"] is None
        with closing(connect(tmp_path)) as db, db:
            db.execute("DROP TRIGGER stop_publish")
            db.execute("UPDATE study_turns SET lease_until=0")
        settled = client.post(url + "/turns", json=body).raise_for_status().json()
        assert settled["state"] == "completed" and settled["attempt_id"] == reserved["attempt_id"]
        assert settled["submitted_at"] == reserved["submitted_at"]
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "select count(*) from study_questions where objective_id=?",
                    (initial["objective_id"],),
                ).fetchone()[0]
                == 2
            )


def test_goal_cannot_silently_change_under_a_frozen_question(tmp_path):
    tutor = Tutor()
    with api(tmp_path, tutor) as client:
        pid = project(client)
        url = "/api/projects/" + pid
        card = client.get(url).json()["question"]
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE projects SET goal='另一个目标' WHERE id=?", (pid,))
        issue = {"request_id": "old", "objective_id": card["objective_id"], "in_reply_to": None}
        body = {
            "submission_id": "old",
            "answer": "旧题作答",
            "question_id": card["question_id"],
            "material_ids": [],
        }
        assert client.post(url + "/questions", json=issue).status_code == 409
        assert client.post(url + "/turns", json=body).status_code == 409
        assert tutor.calls == 0


@pytest.mark.parametrize("damage", [None, "quote", "edition_scope"])
def test_upgrade_pending_old_transfer_rechecks_its_source_before_binding(tmp_path, damage):
    from study_route.materials import formats, library
    from study_route.materials.quotes import source_reference

    goal, prompt = "解释速度变化", "比较另一个转弯。"
    with closing(connect(tmp_path)) as db, db:
        db.executescript(store.SCHEMA)
        library.init_db(db)
        db.execute("INSERT INTO projects VALUES('p','旧课',?)", (goal,))
        material = library.ingest(db, tmp_path, "p", "old.pdf", pdf())
        mid = material["id"]
        [passage] = library.search(db, "p", [mid], "Velocity changes")
        source = source_reference(passage) | {
            "quote": "损坏的引文" if damage == "quote" else passage["text"]
        }
        old = store.EMPTY_RESULT | {
            "text": "请在新情境说明。",
            "help_kind": "clarification",
            "status": "independent",
            "next_action": "verify_in_new_situation",
            "transfer_prompt": prompt,
            "model_context": {
                "editions": {mid: "other" if damage == "edition_scope" else material["version"]},
                "first_seq": 1,
                "reader": formats.reader_scope([material]),
            },
            "issued_question": {"goal": goal, "prompt": prompt, "sources": [source]},
        }
        db.execute(
            """INSERT INTO study_turns(id,project_id,submission_id,answer,material_ids,stage,prompt,
                 situation_id,prior_help,state,delivered,lease_until,result) VALUES
                 ('origin','p','old','原话',?,'initial',?,'p','{}','completed',1,4321,?)""",
            (json.dumps([mid]), f"围绕「{goal}」，先用自己的话说说你目前的理解。", json.dumps(old)),
        )
    tutor = Tutor()
    with api(tmp_path, tutor) as client:
        snapshot = client.get("/api/projects/p").raise_for_status().json()
        [origin] = snapshot["turns"]
        assert origin["submitted_at"] is None and origin["question_id"]
        card = snapshot["question"]
        if damage is None:
            assert card["prompt"] == prompt and origin["next_question_id"] == card["question_id"]
        else:
            assert card is None and origin["next_question_id"] is None
        # The old workbench sends its last visible turn, including for an unverifiable old prompt.
        response = (
            client.post(
                "/api/projects/p/turns",
                json={
                    "in_reply_to": "origin",
                    "submission_id": "new",
                    "material_ids": [mid],
                    "answer": "Turning changes velocity because the direction changes.",
                },
            )
            .raise_for_status()
            .json()
        )
        assert response["answer"].startswith("Turning") and response["submitted_at"] is not None
        if damage is None:
            assert (
                response["question_id"] == card["question_id"]
                and response["next_action"] == "complete_goal"
            )
            assert tutor.calls == 1
        else:
            assert (
                response["status"] == "unconfirmed"
                and response["next_question_id"]
                and tutor.calls == 0
            )


def test_two_tabs_retrying_one_issue_receive_one_card_and_receipt(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    with api(tmp_path, Tutor()) as client:
        url = "/api/projects/" + project(client)
        card = client.get(url).json()["question"]
        req = {"objective_id": card["objective_id"], "request_id": "both", "in_reply_to": None}
        start = Barrier(2)

        def issue():
            start.wait(timeout=5)
            return client.post(url + "/questions", json=req).raise_for_status().json()

        with ThreadPoolExecutor(2) as threads:
            pending = [threads.submit(issue) for _ in range(2)]
            assert [f.result() for f in pending] == [card, card]
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM study_issue_requests").fetchone()[0] == 1
            assert (
                db.execute(
                    "SELECT count(*) FROM study_questions WHERE objective_id=?",
                    (card["objective_id"],),
                ).fetchone()[0]
                == 1
            )


@pytest.mark.parametrize("stage", ["initial", "transfer"])
def test_missing_old_question_origin_keeps_the_words_for_recovery(tmp_path, stage):
    with closing(connect(tmp_path)) as db, db:
        db.executescript(store.SCHEMA)
        db.execute("INSERT INTO projects VALUES('p','旧课','运动')")
        old = store.EMPTY_RESULT | {
            "next_action": "ask_for_explanation",
            "text": "说明一下。",
            "help_kind": "clarification",
            "status": "unconfirmed",
        }
        db.execute(
            """INSERT INTO study_turns(id,project_id,submission_id,answer,material_ids,stage,
                   prompt,situation_id,prior_help,state,result) VALUES
                   ('old','p','old','旧回答','[]',?,'旧题','missing-origin','{}','completed',?)""",
            (stage, json.dumps(old)),
        )
    tutor = Tutor()
    with api(tmp_path, tutor) as client:
        turn = (
            client.post(
                "/api/projects/p/turns",
                json={
                    "submission_id": "recover",
                    "in_reply_to": "old",
                    "answer": "保留这次回答",
                    "material_ids": [],
                },
            )
            .raise_for_status()
            .json()
        )
        assert turn["answer"] == "保留这次回答" and turn["attempt_id"]
        assert turn["status"] == "unconfirmed" and tutor.calls == 0
        assert (
            turn["next_question_id"]
            == client.get("/api/projects/p").json()["question"]["question_id"]
        )
