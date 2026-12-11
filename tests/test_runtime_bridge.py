"""Upgrade a synthetic backup written by main 0357510, including its original bytes."""

from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from study_route.app import create_app
from study_route.backup import restore_backup
from study_route.db import connect

FIXTURE = Path(__file__).parent / "fixtures/turn_runtime_0357510.zip"
PID = "1fe6cea72b49461da1b91e4e219edde4"
STUDY = "670e93803ffc4c85a5d5e93c00606b36"
ACTIVITY = "33e427a254c04a57b802265042cde5e8"
URL = "/api/projects/" + PID
BASE = "http://127.0.0.1:8787"


def restore_legacy_fixture(tmp_path):
    restore_backup(FIXTURE, tmp_path)
    with closing(connect(tmp_path)) as db, db:
        from library_fixture import mark_project_materials

        mark_project_materials(db)
        from study_route.source_library import catalog

        catalog.bootstrap(db)


def legacy_data(db, columns):
    return {
        table: sorted(
            (tuple(row) for row in db.execute(f'SELECT {fields} FROM "{table}"')), key=repr
        )
        for table, fields in columns.items()
    }


def test_new_admission_cannot_take_a_legacy_send_key(tmp_path):
    from test_runtime_kernel import REQUEST, app, finish

    restore_legacy_fixture(tmp_path)
    with TestClient(app(tmp_path, finish), base_url=BASE) as c:
        new = "/api/v2/projects/" + PID
        before = c.get(URL + "/runs/activity/" + ACTIVITY).raise_for_status().json()
        assert (
            c.post(new + "/turns", json=REQUEST | {"submission_id": "old-send"}).status_code == 409
        )
        assert c.get(URL + "/runs/activity/" + ACTIVITY).json() == before
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM runtime_turns").fetchone()[0] == 0


@pytest.mark.parametrize("with_conversation", [False, True])
def test_old_library_receipts_and_history_survive_repeat_upgrade(tmp_path, with_conversation):
    restore_legacy_fixture(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        if with_conversation:
            # Candidate's extra foreign key exercises upgrading a DB with an existing consumer.
            db.execute(
                "CREATE TABLE conversations(id TEXT PRIMARY KEY, project_id TEXT REFERENCES projects(id))"
            )
            db.execute("""CREATE TABLE conversation_turns(run_id TEXT PRIMARY KEY REFERENCES activity_runs(id),
                conversation_id TEXT REFERENCES conversations(id), position INTEGER, submission_id TEXT, payload TEXT,
                UNIQUE(conversation_id,position), UNIQUE(conversation_id,submission_id))""")
            db.execute("INSERT INTO conversations VALUES('legacy-session',?)", (PID,))
            db.execute(
                "INSERT INTO conversation_turns VALUES(?,'legacy-session',1,'legacy-message','{}')",
                (ACTIVITY,),
            )
        tables = db.execute("""SELECT name FROM sqlite_master WHERE type='table'
            AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'material_fts%'""").fetchall()
        columns = {
            name: ",".join(
                '"' + row["name"] + '"' for row in db.execute(f'PRAGMA table_info("{name}")')
            )
            for (name,) in tables
        }
        original = legacy_data(db, columns)
        material = db.execute("SELECT id,version FROM materials").fetchone()
    base = "/api/v2/projects/" + PID + "/runs"
    with TestClient(create_app(tmp_path), base_url=BASE) as client:
        legacy = client.get(URL + "/runs/study/" + STUDY).raise_for_status().json()
        assert client.get(base + "/study/" + STUDY).status_code == 404
        assert client.get(URL + "/materials/{}/versions/{}/original".format(*material)).content == (
            b"Velocity changes when direction changes."
        )
    with closing(connect(tmp_path)) as db:
        views = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='view'")}
        assert "turn_run_aliases" in views
        assert [
            tuple(r)
            for r in db.execute(
                """SELECT kind,turn_id,engine_version FROM turn_run_aliases
            WHERE project_id=? AND submission_id='old-send' ORDER BY kind""",
                (PID,),
            )
        ] == [("activity", ACTIVITY, 1), ("study", STUDY, 1)]
    with TestClient(create_app(tmp_path, runtime_v2=True), base_url=BASE) as client:
        projected = client.get(base + "/study/" + STUDY).raise_for_status().json()
        assert projected == {"engine_version": 1, "progress": legacy}
        assert (
            client.get(base + "/activity/" + ACTIVITY).json()["progress"]
            == client.get(URL + "/runs/activity/" + ACTIVITY).json()
        )
        assert client.get(base.replace(PID, "foreign") + "/activity/" + ACTIVITY).status_code == 404
        assert client.get(base + "/study/" + STUDY + "?after=999").status_code == 409
    with closing(connect(tmp_path)) as db:
        assert legacy_data(db, columns) == original
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
