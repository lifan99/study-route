from test_app import api
from test_quiz_workflow import setup_quiz


class Chat:
    def __init__(self):
        self.contexts = []

    def compose(self, *, context, **kwargs):
        self.contexts.append(context)
        return {"kind": "answer", "text": "fixed", "sources": []}


def test_workspace_organizer_pins_object_and_calendar(tmp_path):
    with api(tmp_path) as c:
        a, q = setup_quiz(c)
        b, _ = setup_quiz(c)
        mid = q["material_ids"][0]
        m = c.get(a + "/materials").json()[0]
        target = {"material_id": mid, "version": m["version"], "unit": 1}
        for kind in ("task", "favorite", "log"):
            data = {"kind": kind, "title": "观测任务", "source": target, "day": "2026-12-08"}
            entry = c.post(a + "/organizer/entries", json=data).raise_for_status().json()
            assert c.post(b + "/organizer/entries", json=data).status_code == 404
        c.post(a + "/materials", files={"file": ("index.txt", b"new edition")}).raise_for_status()
        rows = c.get(a + "/organizer").json()["entries"]
        assert (
            len(rows) == 3
            and rows[0]["source"] == target
            and c.get(b + "/organizer").json()["entries"] == []
        )
        assert c.get(rows[0]["url"]).status_code == 409
        u = "/organizer/entries/" + entry["id"]
        assert c.patch(b + u, json={"state": "archived"}).status_code == 404
        assert (
            c.patch(a + u, json={"state": "archived"}).raise_for_status().json()["state"]
            == "archived"
        )


def test_import_and_optional_memory_are_scoped_on_every_new_chat(tmp_path):
    model = Chat()
    with api(tmp_path, model) as c:
        a, _ = setup_quiz(c)
        b, _ = setup_quiz(c)
        transcript = {"source": "合成导入", "text": "Synthetic external text"}
        imported = c.post(a + "/organizer/imports", json=transcript).raise_for_status().json()

        def chat(url, key, **extra):
            job = c.post(
                url + "/activities",
                json={"activity": "chat", "request_id": key, "prompt": "继续", **extra},
            )
            job.raise_for_status()
            return (
                c.post(url + "/activities/" + job.json()["id"] + "/advance")
                .raise_for_status()
                .json()
            )

        initial = chat(a, "import", import_id=imported["id"], session_id="import-session")
        assert initial["state"] == "completed"
        follow = chat(
            a,
            "follow",
            import_id=initial["import_id"],
            parent_run_id=initial["id"],
            session_id=initial["session_id"],
        )
        assert follow["state"] == "completed" and model.contexts[-1]["history"]
        assert model.contexts[-1]["external_conversation"]["source"] == transcript["source"]
        assert not c.get(a + "/organizer").json()["memories"]
        m = c.post(
            a + "/organizer/memories",
            json={"source": "本人", "text": "prefer examples", "enabled": False},
        ).json()
        chat(a, "disabled")
        assert "prefer examples" not in str(model.contexts[-1])
        c.patch(a + "/organizer/memories/" + m["id"], json={"enabled": True}).raise_for_status()
        c.put(
            a + "/organizer/settings", json={"style": "examples", "week_start": 7}
        ).raise_for_status()
        chat(a, "enabled")
        assert model.contexts[-1]["preferences"][
            "style"
        ] == "examples" and "prefer examples" in str(model.contexts[-1])
        chat(b, "other")
        assert "prefer examples" not in str(model.contexts[-1])
        c.delete(a + "/organizer/memories/" + m["id"]).raise_for_status()
    with api(tmp_path, model) as c:
        chat(a, "cleared")
        assert "prefer examples" not in str(model.contexts[-1])
        assert (
            c.post(
                b + "/activities",
                json={
                    "activity": "chat",
                    "request_id": "x",
                    "prompt": "continue",
                    "import_id": imported["id"],
                },
            ).status_code
            == 404
        )


def test_cleared_memory_cannot_return_through_a_saved_reply(tmp_path):
    class Echo(Chat):
        def compose(self, *, context, **kwargs):
            self.contexts.append(context)
            return {
                "kind": "answer",
                "text": str(context["preferences"]["memories"]) or "reply",
                "sources": [],
            }

    model = Echo()
    with api(tmp_path, model) as c:
        a, _ = setup_quiz(c)
        memory = c.post(
            a + "/organizer/memories",
            json={"source": "synthetic", "text": "remember-47", "enabled": True},
        ).json()

        def send(key, **extra):
            run = (
                c.post(
                    a + "/activities",
                    json={
                        "activity": "chat",
                        "session_id": "one",
                        "request_id": key,
                        "prompt": "continue",
                        **extra,
                    },
                )
                .raise_for_status()
                .json()
            )
            return c.post(a + "/activities/" + run["id"] + "/advance").raise_for_status().json()

        previous = send("first")
        assert "remember-47" in previous["output"]["text"]
        c.delete(a + "/organizer/memories/" + memory["id"]).raise_for_status()
        send("second", parent_run_id=previous["id"])
        assert "remember-47" not in str(model.contexts[-1])
        assert "remember-47" in c.get(a + "/activities/" + previous["id"]).json()["output"]["text"]


def test_replayed_create_cannot_restore_deleted_memory(tmp_path):
    with api(tmp_path) as c:
        a, _ = setup_quiz(c)
        url = a + "/organizer/memories"
        req = {"source": "fixture", "text": "forget-47", "enabled": True, "request_id": "old"}
        created = c.post(url, json=req).json()
        c.delete(url + "/" + created["id"]).raise_for_status()
        assert c.post(url, json=req).status_code == 409
        assert c.get(a + "/organizer").json()["memories"] == []


def test_lesson_aborts_if_used_memory_revoked_during_generation(tmp_path):
    from test_learning_paths import LessonAuthor

    class Author(LessonAuthor):
        def compose(self, **kwargs):
            response = super().compose(**kwargs)
            c.delete(a + "/organizer/memories/" + mid).raise_for_status()
            return response

    with api(tmp_path, Author()) as c:
        a, q = setup_quiz(c)
        mid = c.post(
            a + "/organizer/memories",
            json={"source": "fixture", "text": "forget-47", "enabled": True},
        ).json()["id"]
        lesson = c.post(a + "/lessons", json={k: q[k] for k in ("objective_id", "material_ids")})
        assert lesson.status_code == 409


def test_task_moves_from_todo_to_doing_with_remark_and_restores(tmp_path):
    with api(tmp_path) as c:
        a, _ = setup_quiz(c)
        url = a + "/organizer/entries"
        task = (
            c.post(url, json={"kind": "task", "title": "观察", "note": "合成备注"})
            .raise_for_status()
            .json()
        )
        assert (task["state"], task["note"]) == ("todo", "合成备注")
        for state in ("active", "done", "archived", "todo"):
            seen = c.patch(url + "/" + task["id"], json={"state": state}).raise_for_status().json()
            assert seen["state"] == state and seen["note"] == "合成备注"
