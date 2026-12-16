import pytest
from fastapi.testclient import TestClient
from test_app import api
from test_learning_media import MediaAuthor
from test_quiz_workflow import setup_quiz
from test_solve_research import Writer

from study_route.app import create_app


def test_diagram_old_png_and_edited_nodes_remain_linked(tmp_path):
    with api(tmp_path, MediaAuthor()) as c:
        u, q = setup_quiz(c)
        run = c.post(
            u + "/activities",
            json={
                "activity": "diagram",
                "request_id": "d",
                "objective_id": q["objective_id"],
                "prompt": "index",
                "material_ids": q["material_ids"],
            },
        ).json()
        base = u + "/activities/" + run["id"]
        original = c.post(base + "/advance").raise_for_status().json()
        receipt = {"index": 1, "delivery": "uncertain", "revision": 1}
        initial = c.post(base + "/display", json=receipt).raise_for_status().json()["id"]
        pin = {
            "kind": "favorite",
            "title": "初版图示",
            "activity_id": run["id"],
            "request_id": "pin",
        }
        favorite = c.post(u + "/organizer/entries", json=pin).raise_for_status().json()
        png = c.get(base + "/file").content
        edit = (
            c.post(base + "/edits/preview", json={"node": 1, "text": "New label"})
            .raise_for_status()
            .json()
        )
        changed = c.post(base + "/edits/apply", json=edit).raise_for_status().json()
        assert changed["output"]["nodes"][1]["sources"] == original["output"]["nodes"][1]["sources"]
        assert (
            c.post(
                base + "/edits/preview?revision=1", json={"node": 1, "text": "stale overwrite"}
            ).status_code
            == 409
        )
        assert c.post(u + "/organizer/entries", json=pin).raise_for_status().json() == favorite
        assert c.get(favorite["url"]).json()["output"] == original["output"]
        assert c.get(base + "/file").content != png
        assert (
            c.post(base + "/display", json=receipt | {"revision": 2})
            .raise_for_status()
            .json()["id"]
            != initial
        )
        assert c.post(base + "/display", json=receipt).raise_for_status().json()["id"] == initial
    with api(tmp_path, MediaAuthor()) as c:
        assert c.get(base + "/file?revision=1").content == png
        assert c.get(base).json()["output"]["nodes"][1]["text"] == "New label"


def test_report_keeps_available_sources_and_names_failed_provider(tmp_path):
    def unavailable(_):
        raise OSError("private marker")

    providers = {
        "web": unavailable,
        "papers": lambda _: [
            {"title": "Test", "url": "https://example.org/paper", "text": "Different claim"}
        ],
    }
    with TestClient(
        create_app(tmp_path, Writer(), research_sources=providers), base_url="http://localhost"
    ) as c:
        u, q = setup_quiz(c)
        run = c.post(
            u + "/activities",
            json={
                "activity": "research",
                "request_id": "r",
                "prompt": "index",
                "material_ids": q["material_ids"],
                "tools": ["materials", "web", "papers"],
            },
        ).json()
        base = u + "/activities/" + run["id"]
        for _ in range(3):
            state = c.post(base + "/advance").raise_for_status().json()
        assert state["state"] == "completed"
        section = state["output"]["sections"][0]
        assert (
            section["unavailable"] == ["web"] and section["external_sources"] and section["sources"]
        )
        assert "private marker" not in str(state)


@pytest.mark.parametrize("reading_file", [False, True])
def test_reader_cannot_mix_revisions_during_a_concurrent_edit(tmp_path, monkeypatch, reading_file):
    from contextlib import closing

    from study_route.activities import editions
    from study_route.db import connect

    with api(tmp_path, MediaAuthor()) as c:
        u, q = setup_quiz(c)
        run = c.post(
            u + "/activities",
            json={
                "activity": "diagram",
                "request_id": "d",
                "prompt": "index",
                "material_ids": q["material_ids"],
            },
        ).json()
        rid = run["id"]
        pid = u.split("/")[-1]
        base = u + "/activities/" + rid
        c.post(base + "/advance").raise_for_status()
        first = c.get(base + "/file").content
        proposal = editions.Proposal.model_validate(
            c.post(base + "/edits/preview", json={"node": 1, "text": "New label"}).json()
        )
        original_latest = editions.latest
        updated = False

        def concurrent(db, run_id):
            nonlocal updated
            if not updated:
                updated = True
                with closing(connect(tmp_path)) as writer, writer:
                    writer.execute("BEGIN IMMEDIATE")
                    editions.apply(writer, pid, rid, proposal=proposal)
            return original_latest(db, run_id)

        monkeypatch.setattr(editions, "latest", concurrent)
        if reading_file:
            response = c.get(base + "/file?revision=2")
            assert response.status_code == 404 or response.content != first
        else:
            current = c.get(base).raise_for_status().json()
            assert (current["revision"] == 2) == (
                current["output"]["nodes"][1]["text"] == "New label"
            )
