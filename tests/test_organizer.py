from test_app import api
from test_quiz_workflow import setup_quiz


class Chat:
    def __init__(self):
        self.contexts = []
        self.private_projects = set()

    def reply(self, context):
        return "fixed"

    def client(self, root):
        import json

        import httpx
        from fastapi.testclient import TestClient

        from scripts.verify_chat_turn import fixed_body, fixed_response
        from scripts.verify_turn_gateway import OFFLINE
        from study_route.activities.chat_turn import ChatGateway
        from study_route.agent.chat_model import ChatModelGateway
        from study_route.app import create_app

        def dispatch(request):
            packet = json.loads(json.loads(request.content)["messages"][1]["content"])
            self.contexts.append(packet)
            answer = fixed_body(packet, "answer")
            if not packet.get("stage"):
                answer["text"] = self.reply(packet)
            return fixed_response(answer)

        gateway = ChatGateway(
            model=ChatModelGateway(
                enabled=True,
                base_url=OFFLINE,
                model="fixed",
                transport=httpx.MockTransport(dispatch),
            ),
            all_model_projects=True,
            open_admission=True,
            private_input_projects=self.private_projects,
        )
        return TestClient(
            create_app(root, chat_gateway=gateway),
            base_url="http://127.0.0.1:8787",
        )


def completed(client, base, tid):
    from test_runtime_kernel import observed

    observed(client, base.replace("/api/", "/api/v2/") + "/turns/" + tid, "completed")
    return client.post(base + "/activities/" + tid + "/advance").raise_for_status().json()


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
    with model.client(tmp_path) as c:
        a, _ = setup_quiz(c)
        b, _ = setup_quiz(c)
        model.private_projects.update(url.rsplit("/", 1)[1] for url in (a, b))
        transcript = {"source": "合成导入", "text": "Synthetic external text"}
        imported = c.post(a + "/organizer/imports", json=transcript).raise_for_status().json()

        def chat(url, key, **extra):
            job = c.post(
                url + "/activities",
                json={"activity": "chat", "request_id": key, "prompt": "继续", **extra},
            )
            job.raise_for_status()
            return completed(c, url, job.json()["id"])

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
        m = (
            c.patch(
                a + "/organizer/memories/" + m["id"],
                json={"enabled": True, "version": m["version"]},
            )
            .raise_for_status()
            .json()
        )
        c.put(
            a + "/organizer/settings", json={"style": "examples", "week_start": 7}
        ).raise_for_status()
        chat(a, "enabled")
        assert model.contexts[-1]["style"] == "examples" and "prefer examples" in str(
            model.contexts[-1]
        )
        chat(b, "other")
        assert "prefer examples" not in str(model.contexts[-1])
        c.delete(
            a + "/organizer/memories/" + m["id"], params={"version": m["version"]}
        ).raise_for_status()
    with model.client(tmp_path) as c:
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
        def reply(self, context):
            return str(context["memories"]) or "reply"

    model = Echo()
    with model.client(tmp_path) as c:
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
            return completed(c, a, run["id"])

        previous = send("first")
        assert "remember-47" in previous["output"]["text"]
        c.delete(
            a + "/organizer/memories/" + memory["id"], params={"version": memory["version"]}
        ).raise_for_status()
        model.contexts.clear()
        send("second", parent_run_id=previous["id"])
        assert model.contexts and "remember-47" not in str(model.contexts)
        saved = c.get(a + "/activities/" + previous["id"]).raise_for_status().json()
        assert "remember-47" not in str(saved)
        assert "暂不可展示" in saved["output"]["text"]
        assert "remember-47" not in c.get(a + "/chats/one").raise_for_status().text


def test_replayed_create_cannot_restore_deleted_memory(tmp_path):
    with api(tmp_path) as c:
        a, _ = setup_quiz(c)
        url = a + "/organizer/memories"
        req = {"source": "fixture", "text": "forget-47", "enabled": True, "request_id": "old"}
        created = c.post(url, json=req).json()
        c.delete(
            url + "/" + created["id"], params={"version": created["version"]}
        ).raise_for_status()
        assert c.post(url, json=req).status_code == 409
        assert c.get(a + "/organizer").json()["memories"] == []


def test_lesson_aborts_if_used_memory_revoked_during_generation(tmp_path):
    from test_learning_paths import LessonAuthor

    class Author(LessonAuthor):
        def compose(self, **kwargs):
            response = super().compose(**kwargs)
            c.delete(
                a + "/organizer/memories/" + mid["id"], params={"version": mid["version"]}
            ).raise_for_status()
            return response

    with api(tmp_path, Author()) as c:
        a, q = setup_quiz(c)
        mid = c.post(
            a + "/organizer/memories",
            json={"source": "fixture", "text": "forget-47", "enabled": True},
        ).json()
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


def test_concurrent_preference_edits_merge_fields_and_reject_same_field_conflict(tmp_path):
    with api(tmp_path) as c:
        url, _ = setup_quiz(c)
        base = url + "/organizer"
        endpoint = base + "/settings"
        original = c.get(base).raise_for_status().json()["settings"]
        first = original | dict(style="questions", previous=original)
        second = original | dict(week_start=7, previous=original)
        c.put(endpoint, json=first).raise_for_status()
        merged = c.put(endpoint, json=second).raise_for_status().json()
        assert merged == {"style": "questions", "week_start": 7}
        stale = original | dict(style="examples", previous=original)
        assert c.put(endpoint, json=stale).status_code == 409
        assert c.get(base).json()["settings"] == merged
