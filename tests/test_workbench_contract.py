from contextlib import closing

from test_app import api, pdf, project
from test_short_answer_flow import Tutor

from study_route.db import connect


def test_workbench_gets_current_goal_and_server_study_state(tmp_path):
    with api(tmp_path, Tutor()) as c:
        url = "/api/projects/" + project(c)
        state = c.get(url).json()
        assert state["study_state"] == "awaiting_answer", state.keys()
        assert state["objective"]["id"] == state["question"]["objective_id"]
        material = c.post(url + "/materials", files={"file": ("m.pdf", pdf())}).json()["id"]
        args = {
            "answer": "Velocity changes when turning.",
            "submission_id": "one",
            "material_ids": [material],
        }
        first = c.post(url + "/turns", json=args).json()
        c.post(url + "/turns/" + first["id"] + "/receipt").raise_for_status()
        c.post(
            url + "/turns", json=args | {"submission_id": "two", "in_reply_to": first["id"]}
        ).raise_for_status()
        assert c.get(url).json()["study_state"] == "completed"
        with closing(connect(tmp_path)) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_backup_reopens_attempt_note_editions_and_exact_media(tmp_path):
    from test_learning_media import MediaAuthor
    from test_quiz_workflow import FixedAuthor, setup_quiz

    from study_route.backup import export_backup, restore_backup

    class Author(FixedAuthor):
        def compose(self, **kw):
            if kw["name"] == "teaching_diagram":
                return MediaAuthor().compose(**kw)
            return super().compose(**kw)

    live, restored = tmp_path / "live", tmp_path / "restored"
    with api(live, Author()) as c:
        url, req = setup_quiz(c)
        card = (
            c.post(url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]})
            .raise_for_status()
            .json()["questions"][0]
        )
        args = {
            "submission_id": "before",
            "objective_id": req["objective_id"],
            "question_id": card["question_id"],
            "answer": "A",
            "material_ids": req["material_ids"],
        }
        before = c.post(url + "/turns", json=args).raise_for_status().json()
        nid = c.post(url + "/notes", json={"title": "draft", "blocks": [{"text": "v1"}]}).json()[
            "id"
        ]
        c.put(
            url + "/notes/" + nid,
            json={"revision": 1, "title": "draft", "blocks": [{"text": "v2"}]},
        ).raise_for_status()
        aid = c.post(
            url + "/activities",
            json={
                "activity": "diagram",
                "prompt": "index",
                "request_id": "media",
                "material_ids": req["material_ids"],
            },
        ).json()["id"]
        loc = url + "/activities/" + aid
        c.post(loc + "/advance").raise_for_status()
        original = c.get(loc + "/file").raise_for_status().content
        assert original.startswith(b"\x89PNG")
    archive = tmp_path / "works.zip"
    export_backup(live, archive)
    restore_backup(archive, restored)
    with api(restored, Author()) as c:
        assert c.get(loc + "/file").content == original
        assert c.get(url + "/notes/" + nid).json()["blocks"][0]["text"] == "v2"
        assert c.get(url + "/notes/" + nid + "?revision=1").json()["blocks"][0]["text"] == "v1"
        replay = c.post(url + "/turns", json=args).raise_for_status().json()
        assert (replay["attempt_id"], replay["submitted_at"]) == (
            before["attempt_id"],
            before["submitted_at"],
        )
        assert len(c.get(url).json()["turns"]) == 1


def test_built_workbench_serves_its_assets_from_a_clean_local_app(tmp_path):
    import re
    from pathlib import Path

    import pytest

    if not (Path(__file__).resolve().parents[1] / "web/dist/index.html").is_file():
        pytest.skip("构建工作台后检查真实静态入口")
    with api(tmp_path, Tutor()) as c:
        page = c.get("/").raise_for_status()
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', page.text)
        assert any(a.endswith(".js") for a in assets) and any(a.endswith(".css") for a in assets)
        for path in assets:
            response = c.get(path).raise_for_status()
            assert len(response.content) > 100
        pid = project(c)
        caps = c.get("/api/projects/" + pid + "/capabilities").raise_for_status().json()
        assert {cap["name"] for cap in caps if cap["enabled"]} == {
            "chat",
            "book",
            "solve",
            "research",
            "diagram",
            "audio",
        }
