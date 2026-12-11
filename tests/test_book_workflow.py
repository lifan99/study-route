"""WF-06 through the HTTP activity, reading, and quiz endpoints."""

from test_activity_runs import observed, submit
from test_app import api
from test_quiz_workflow import setup_quiz

from study_route.agent.model import ModelUnavailable


class Author:
    def __init__(self):
        self.calls = []
        self.fail_first = True

    def compose(self, *, name, instructions, context, schema):
        self.calls.append((name, context))
        if name == "book_outline":
            return {"title": "Color handbook", "chapters": ["heliotrope", "vermilion"]}
        assert name == "book_chapter"
        chapter = context["chapter"]
        if chapter == "heliotrope" and self.fail_first:
            raise ModelUnavailable("synthetic chapter failure")
        passage = context["passages"][0]
        return {
            "text": passage["text"],
            "sources": [
                {"passage_id": passage["id"], "quote": passage["text"]},
            ],
        }


def test_book_background_continues_and_retries_only_failed_chapters(tmp_path):
    author = Author()
    with api(tmp_path, author) as client:
        url, req = setup_quiz(client)
        material = (
            client.post(
                url + "/materials",
                files={
                    "file": (
                        "colors.txt",
                        b"Heliotrope is a purple color.\n\nVermilion is a bright red color.",
                    ),
                },
            )
            .raise_for_status()
            .json()
        )
        run = submit(
            client,
            url,
            {
                "request_id": "book-06",
                "activity": "book",
                "prompt": "Color handbook",
                "material_ids": [material["id"]],
            },
        )
        details = run.replace("/runs/activity/", "/activities/")
        waiting = observed(client, run, "waiting")
        assert author.calls == []
        client.post(run + f"/confirm-proposal?after={waiting['last_seq']}").raise_for_status()
        outline = observed(client, run, "waiting")
        assert [name for name, _ in author.calls] == ["book_outline"]
        client.post(run + f"/confirm?after={outline['last_seq']}").raise_for_status()
        partial = observed(client, run, "partial")
        assert partial["reason"] == "chapter_gap"
        original = client.get(details).raise_for_status().json()["output"]
        first, second = original["chapters"]
        assert first["gap"] and not first["text"]
        assert "Vermilion" in second["text"] and second["sources"][0]["name"] == "colors.txt"
        assert original["exploration"][0]["sources"][0]["name"] == "colors.txt"
        assert client.get(details + "/download").status_code != 200
        assert client.post(details + "/chapters/0/quizzes", json=req).status_code != 201
        client.put(details + "/place", json={"chapter": 1}).raise_for_status()
    with api(tmp_path, author) as client:
        assert client.get(details + "/place").json() == {"chapter": 1}
        assert client.get(details).json()["output"] == original
        author.fail_first = False
        retry = run + f"/retry?after={partial['last_seq']}"
        client.post(retry).raise_for_status()
        assert client.post(retry).status_code == 409
        observed(client, run, "completed")
        chapters = client.get(details).json()["output"]["chapters"]
        assert "Heliotrope" in chapters[0]["text"] and chapters[1] == second
        assert [c["chapter"] for name, c in author.calls if name == "book_chapter"] == [
            "heliotrope",
            "vermilion",
            "heliotrope",
        ]
        assert client.get(details + "/download?revision=1").status_code == 200


def test_book_recovers_unfinished_chapter_after_worker_lease_loss(tmp_path):
    from contextlib import closing
    from threading import Event

    from study_route.db import connect

    entered, release = Event(), Event()

    class Interrupted(Author):
        def compose(self, **kw):
            if kw["name"] == "book_chapter" and kw["context"]["chapter"] == "vermilion":
                entered.set()
                if not release.wait(10):
                    raise AssertionError("test did not release worker")
            return super().compose(**kw)

    first = Interrupted()
    first.fail_first = False
    try:
        with api(tmp_path, first) as client:
            url, req = setup_quiz(client)
            run = submit(
                client,
                url,
                {
                    "request_id": "restart",
                    "activity": "book",
                    "prompt": "index",
                    "material_ids": req["material_ids"],
                },
            )
            details = run.replace("/runs/activity/", "/activities/")
            for action in ("confirm-proposal", "confirm"):
                waiting = observed(client, run, "waiting")
                client.post(run + f"/{action}?after={waiting['last_seq']}").raise_for_status()
            assert entered.wait(5)
            saved = client.get(details).json()["output"]["chapters"]
            assert len(saved) == 1 and saved[0]["title"] == "heliotrope"
            with closing(connect(tmp_path)) as db, db:
                db.execute(
                    "UPDATE activity_runs SET lease_until=0 WHERE id=?",
                    (run.rsplit("/", 1)[-1],),
                )
        second = Author()
        second.fail_first = False
        with api(tmp_path, second) as client:
            interrupted = observed(client, run, "interrupted")
            assert client.get(details).json()["output"]["chapters"] == saved
            client.post(run + f"/retry?after={interrupted['last_seq']}").raise_for_status()
            observed(client, run, "completed")
            assert [ctx["chapter"] for _, ctx in second.calls] == ["vermilion"]
            assert client.get(details).json()["output"]["chapters"][:1] == saved
    finally:
        release.set()
