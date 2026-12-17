from contextlib import closing

import httpx
from test_app import api
from test_quiz_workflow import setup_quiz

from study_route.db import connect
from study_route.materials import sync


def test_bad_sitemap_cannot_stop_other_due_sources(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(tmp_path))
    root = tmp_path / "app"
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / "rock.txt").write_text("stone")
    with api(root) as c:
        u, _ = setup_quiz(c)
    pid = u.split("/")[-1]
    with closing(connect(root)) as db, db:
        invalid = sync.register(db, pid, "web", "https://example.org/map.xml", 60)
        valid = sync.register(db, pid, "folder", str(folder), 60)
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<urlset>"))
    ) as client:
        assert set(sync.poll(root, client)) == {valid, invalid}
    with closing(connect(root)) as db:
        assert (
            db.execute("SELECT generation FROM material_sources WHERE id=?", (valid,)).fetchone()[0]
            == 1
        )
        assert db.execute("SELECT error FROM material_sources WHERE id=?", (invalid,)).fetchone()[0]


def test_imported_authored_key_scores_without_claiming_mastery(tmp_path):
    with api(tmp_path) as c:
        u, q = setup_quiz(c)
        bank = u + "/bank/" + q["objective_id"]
        rows = b"prompt,question_type,answers\nCheck the label,concept,true\n"
        preview = (
            c.post(bank + "/preview", files={"file": ("items.csv", rows)}).raise_for_status().json()
        )
        [card] = c.post(bank + "/confirm", json=preview).json()["cards"]
        for answer, expected in [("true", "correct"), ("false", "incorrect")]:
            result = (
                c.post(
                    u + "/turns",
                    json={
                        "submission_id": answer,
                        "objective_id": q["objective_id"],
                        "question_id": card["question_id"],
                        "answer": answer,
                        "material_ids": [],
                    },
                )
                .raise_for_status()
                .json()
            )
            assert result["score"] == expected and result["status"] != "independent"
        assert c.get(bank + "/recall").json()[0]["question_id"] == card["question_id"]
