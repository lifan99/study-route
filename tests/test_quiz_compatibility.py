"""Restore a synthetic chapter quiz and two submissions issued by the pre-migration app."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from chat_activity_client import chat_client
from test_activity_runs import observed
from test_app import project
from test_quiz_workflow import TEXT
from test_study_engine import client

from study_route.backup import export_backup, restore_backup
from study_route.db import connect

FIXTURE = Path(__file__).parent / "fixtures/quiz_eba4b7b.sql"


@pytest.fixture
def legacy_root(tmp_path):
    """Use old storage shapes without publishing a binary database or a signing key."""
    seed = tmp_path / "synthetic"
    seed.mkdir()
    with closing(sqlite3.connect(seed / "zhibu.sqlite3")) as db:
        db.executescript(FIXTURE.read_text(encoding="utf-8"))
        material_id, version = db.execute(
            "SELECT material_id, version FROM material_versions"
        ).fetchone()
    original = seed / "materials" / material_id / version / "original.txt"
    original.parent.mkdir(parents=True)
    original.write_bytes(TEXT.encode())
    archive = tmp_path / "legacy.zip"
    export_backup(seed, archive)
    restored = tmp_path / "restored"
    restore_backup(archive, restored)
    with closing(connect(restored)) as db, db:
        db.execute("ALTER TABLE materials ADD COLUMN library_id TEXT")
        db.execute("ALTER TABLE materials ADD COLUMN relative_directory TEXT NOT NULL DEFAULT ''")
    return restored


def test_reopen_old_quiz_same_answers_grades_and_authorized_chapter(legacy_root):
    tmp_path = legacy_root
    with closing(connect(tmp_path)) as db:
        paper = db.execute("SELECT * FROM quiz_sets").fetchone()
        original = db.execute("SELECT * FROM study_turns ORDER BY seq").fetchall()
        book_id = db.execute("SELECT id FROM activity_runs WHERE activity='book'").fetchone()[0]
        qid = original[0]["question_id"]
        rules = json.loads(
            db.execute("SELECT grading FROM study_questions WHERE id=?", (qid,)).fetchone()[0]
        )
        (ref,) = rules["sources"]
    url = "/api/projects/" + paper["project_id"]

    class NoAuthor:
        def compose(self, **kwargs):
            raise AssertionError("opening or replaying this old quiz attempted a model call")

    with client(tmp_path, NoAuthor(), study_v2=True, study_permits=lambda *_: False) as c:
        result = c.get(url + "/quizzes/" + paper["id"]).raise_for_status()
        questions = result.json()["questions"]
        assert [q["question_id"] for q in questions] == [r["question_id"] for r in original]
        for label in ("grading", "answers", "rubric", "PRIVATE-RULE"):
            assert label not in result.text
        other = "/api/projects/" + project(c)
        assert c.get(other + "/quizzes/" + paper["id"]).status_code == 404
        basis = f"/materials/{ref['material_id']}/versions/{ref['version']}/original"
        assert c.get(url + basis).raise_for_status().content.decode() == TEXT
        assert c.get(other + basis).status_code == 404
        chapter = url + "/activities/" + book_id
        assert c.get(chapter).json()["output"]["chapters"][0]["sources"] == [ref]
        for row, score in zip(original, ["correct", "unconfirmed"], strict=True):
            body = {
                "submission_id": row["submission_id"],
                "question_id": row["question_id"],
                "objective_id": row["objective_id"],
                "material_ids": json.loads(row["material_ids"]),
                "answer": row["answer"],
            }
            turn = c.post(url + "/turns", json=body).raise_for_status().json()
            assert (turn["id"], turn["answer"], turn["score"]) == (row["id"], row["answer"], score)
            assert (
                c.post(url + "/runs/study", json=body).raise_for_status().json()["run_id"]
                == row["id"]
            )
            assert c.post(url + "/turns", json=body | {"answer": "changed"}).status_code == 409
        assert len(c.get(url).json()["turns"]) == 2

        req = json.loads(paper["specification"])
        req.pop("origin")
        old_quiz = c.post(chapter + "/chapters/0/quizzes", json=req).raise_for_status().json()
        assert old_quiz == result.json()
        # Replacement retains history but cannot authorize a new check against the old passage.
        c.post(
            url + "/materials", files={"file": ("index.txt", b"Replacement material.")}
        ).raise_for_status()
        for selected in ([ref["material_id"]], []):
            fresh = req | {"request_id": "new", "material_ids": selected}
            assert c.post(chapter + "/chapters/0/quizzes", json=fresh).status_code == 422
        assert c.get(url + "/quizzes/" + paper["id"]).json() == old_quiz
        assert c.get(chapter).json()["output"]["chapters"][0]["sources"] == [ref]
        assert c.get(url + basis).status_code == 409
        assert (
            c.post(
                url + "/turns",
                json={
                    "submission_id": "new-attempt",
                    "objective_id": paper["objective_id"],
                    "question_id": qid,
                    "material_ids": [ref["material_id"]],
                    "answer": "A",
                },
            )
            .raise_for_status()
            .json()["score"]
            == "unconfirmed"
        )
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM quiz_sets").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM runtime_calls").fetchone()[0] == 0
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_chat_about_an_old_question_keeps_original_study_records(legacy_root):
    tmp_path = legacy_root
    with closing(connect(tmp_path)) as db:
        row = db.execute("SELECT * FROM study_turns ORDER BY seq LIMIT 1").fetchone()
    url = "/api/projects/" + row["project_id"]
    with chat_client(tmp_path, url, json.loads(row["material_ids"])) as c:
        before = c.get(url).raise_for_status().json()["turns"]
        job = (
            c.post(
                url + "/activities",
                json={
                    "request_id": "chat-on-reopened-question",
                    "session_id": "reader",
                    "activity": "chat",
                    "objective_id": row["objective_id"],
                    "question_id": row["question_id"],
                    "material_ids": json.loads(row["material_ids"]),
                    "prompt": "A",
                },
            )
            .raise_for_status()
            .json()
        )
        run = url + "/runs/activity/" + job["id"]
        observed(c, run, "completed")
        detail = c.get(url + "/activities/" + job["id"]).raise_for_status().json()
        assert detail["question_id"] == row["question_id"]
        assert detail["output"]["sources"][0]["quote"] == TEXT
        assert c.get(url).raise_for_status().json()["turns"] == before
