"""D11 through the workbench's ASGI routes, with the same fixed tutor as the browser."""

import hashlib
import io
import json
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from migration_fixture import MigrationTutor
from native_chat import NativeResponder, from_passage
from PIL import Image
from test_agent_loop import call
from test_chat_tool_planning import counting_gateway

from study_route.app import create_app
from study_route.backup import export_backup, restore_backup
from study_route.db import connect

TYPES = ["choice", "concept", "fill_in_blank", "short_answer", "written", "coding"]


def answer_selected_or_search(packet):
    if packet["passages"]:
        return from_passage(packet)
    assert not packet["searches"], "The uploaded exercise should match the original question"
    return call("find", "search_materials", query=packet["prompt"])


def open_app(directory, *, chat_scope=None):
    options = {}
    if chat_scope is not None:
        pid, material_ids = chat_scope
        options = {
            "runtime_v2": True,
            "chat_gateway": counting_gateway(
                pid, material_ids, NativeResponder(answer_selected_or_search), {"local": 0}
            ),
        }
    return TestClient(
        create_app(directory, MigrationTutor(), research_sources={}, **options),
        base_url="http://127.0.0.1",
    )


def start_chat(client, base, **body):
    """Use the same background entry and completion read as the workbench."""
    response = client.post(
        base + "/runs/activity", json={"activity": "chat", "tools": ["materials"], **body}
    )
    assert response.status_code == 202, response.text
    receipt = response.json()
    run_id = receipt["run_id"]
    assert receipt["task_id"]
    lookup = get(client, base + "/runs/activity/receipts/" + body["request_id"])
    assert (lookup["run_id"], lookup["task_id"]) == (run_id, receipt["task_id"])
    progress = base + "/runs/activity/" + run_id
    deadline = time.monotonic() + 5
    while (page := get(client, progress))["state"] in {"queued", "running"}:
        assert time.monotonic() < deadline, page
        time.sleep(0.01)
    assert page["state"] == "completed", page
    return base + "/activities/" + run_id


def post(client, url, **body):
    response = client.post(url, json=body)
    assert response.is_success, (url, response.status_code, response.text)
    return response.json()


def get(client, url):
    return client.get(url).raise_for_status().json()


def upload(client, base, name, text):
    material = (
        client.post(base + "/materials", files={"file": (name, text.encode(), "text/plain")})
        .raise_for_status()
        .json()
    )
    assert material["version"] == hashlib.sha256(text.encode()).hexdigest()
    return material


def start_activity(client, url, kind, materials, goal):
    spec = {"activity": kind, "material_ids": materials, "request_id": kind, "prompt": goal}
    record = post(client, url + "/activities", **spec)
    assert post(client, url + "/activities", **spec)["id"] == record["id"]
    return url + "/activities/" + record["id"]


@pytest.mark.parametrize(
    ("goal", "text", "other_text"),
    [
        ("观测叶片", "观测叶片：清晨记录为深绿。", "观测叶片：清晨记录为浅绿。"),
        ("观测地层", "观测地层：上层记录为砂岩。", "观测地层：上层记录为泥岩。"),
    ],
    ids=["botany", "geology"],
)
def test_learn_practice_create_and_reopen_backup(tmp_path, monkeypatch, goal, text, other_text):
    moment = 1800000000.0
    monkeypatch.setattr(time, "time", lambda: moment)
    live, restored, archive = (tmp_path / name for name in ("live", "restored", "backup.zip"))
    with open_app(live) as client:
        home = get(client, "/api/workspace-default")["project_id"]
        assert [p["id"] for p in get(client, "/api/projects")] == [home]
        pid = post(client, "/api/projects", title=goal, goal=goal)["id"]
        url = "/api/projects/" + pid
        a = get(client, url)["objective"]["id"]
        b = post(client, url + "/objectives", goal="比较观测条件")["id"]
        material = upload(client, url, "原始观测.txt", text)
        second = upload(client, url, "第二份记录.txt", other_text)
        mid = material["id"]
        p = post(
            client,
            url + "/paths",
            name="观测路径",
            strategy="teach_first",
            modules=[
                {
                    "name": "记录",
                    "objectives": [
                        {"objective_id": a, "kind": "memory"},
                        {"objective_id": b, "kind": "concept"},
                    ],
                }
            ],
        )
        path = url + "/paths/" + p["id"]
        link = {"path_id": p["id"], "objective_id": a}
        assert get(client, path + "/queue")["next"] == {"reason": "teach", "objective_id": a}
        lesson = post(client, url + "/lessons", **link, material_ids=[mid])
        assert (
            lesson["coverage"] == "partial"
            and lesson["gap"]
            and lesson["sources"][0]["quote"] == text
        )
        post(client, url + "/lessons/" + lesson["id"] + "/display", delivery="uncertain")
        post(client, url + "/lessons/" + lesson["id"] + "/display", delivery="delivered")
        assert not get(client, url)["turns"]

    chat_scope = (pid, [mid])
    with open_app(live, chat_scope=chat_scope) as client:
        resumed = post(client, url + "/lessons/" + lesson["id"] + "/reopen")
        assert resumed["text"] == lesson["text"] and resumed["session_id"] != lesson["session_id"]
        post(client, url + "/lessons/" + resumed["id"] + "/display", delivery="delivered")
        request = {
            "objective_id": a,
            "material_ids": [mid],
            "difficulty": "medium",
            "request_id": "六型",
            "count": 6,
            "question_types": TYPES,
        }
        paper = post(client, url + "/quizzes", **request)
        assert post(client, url + "/quizzes", **request) == paper
        assert [q["question_type"] for q in paper["questions"]] == TYPES
        assert all(
            not ({"answers", "rubric", "grading", "sources"} & q.keys()) for q in paper["questions"]
        )
        turns = []
        for i, (card, answer, score) in enumerate(
            zip(
                paper["questions"],
                ["A", "false", "观测", "我懂了", "合成书面答复", "return 1"],
                ["correct", "incorrect", "correct", "unconfirmed", "unconfirmed", "unconfirmed"],
                strict=True,
            )
        ):
            moment += 1
            session = resumed["session_id"] if i == 0 else "闭卷会话"
            keys = link | {"question_id": card["question_id"], "session_id": session}
            issue = keys | {"request_id": f"issue-{i}", "in_reply_to": None}
            issued = post(client, url + "/questions", **issue)
            assert post(client, url + "/questions", **issue) == issued
            if i == 0:
                spec = {k: p[k] for k in ("name", "strategy", "modules")}
                spec["modules"] = [
                    {"name": "换序", "objectives": list(reversed(spec["modules"][0]["objectives"]))}
                ]
                staged = post(client, path + "/preview", **spec)
                progress = get(client, path)["progress"]
                assert post(client, path + "/apply", **staged)["progress"] == progress
            assert get(client, path + "/queue")["next"]["question_id"] == card["question_id"]
            submit = keys | {
                "submission_id": f"submit-{i}",
                "answer": answer,
                "material_ids": [mid],
            }
            turn = post(client, url + "/turns", **submit)
            assert (turn["question_id"], turn["answer"], turn["score"]) == (
                card["question_id"],
                answer,
                score,
            )
            assert post(client, url + "/turns", **submit) == turn
            if i == 0:
                assert turn["status"] == "assisted" and resumed["id"] in turn["key_hint_ids"]
            if i == 2:
                assert turn["status"] == "independent" and not turn["key_hint_ids"]
            turns.append(turn)
        assert [m["question_id"] for m in get(client, url + "/practice/mistakes")] == [
            paper["questions"][1]["question_id"]
        ]
        assert get(client, url + "?objective_id=" + b)["turns"] == []
        assert get(client, url + "?objective_id=" + b)["study_state"] == "awaiting_answer"
        assert not get(client, path)["progress"][a]["assessed_mastered"]
        edition = url + "/materials/" + mid + "/versions/" + material["version"]
        block = get(client, edition + "/units/1")["blocks"][0]
        anchor = {
            "material_id": mid,
            "version": material["version"],
            "unit": 1,
            "passage_id": block["id"],
        }
        assigned = post(
            client,
            url + "/organizer/entries",
            kind="task",
            title="教师指定 · " + goal,
            source=anchor,
            request_id="teacher-work",
            day="2026-12-01",
        )
        assert client.get(assigned["url"]).raise_for_status()
        assert (
            post(
                client,
                url + "/organizer/entries",
                kind="task",
                title="教师指定 · " + goal,
                source=anchor,
                request_id="teacher-work",
                day="2026-12-01",
            )["id"]
            == assigned["id"]
        )
        client.put(url + "/reading", json=anchor).raise_for_status()
        chat = start_chat(
            client,
            url,
            request_id="选段问答",
            prompt=goal,
            material_ids=[mid],
            objective_id=a,
            source=anchor,
        )
        answer = get(client, chat)["output"]
        assert answer["kind"] == "answer"
        assert answer["sources"][0]["quote"] == text
        assert answer["sources"][0]["version"] == anchor["version"]
        course = post(
            client, url + "/courses", name="观测课程", material_ids=[mid], strategy="probe_first"
        )
        assert next(iter(course["basis"].values()))["version"] == material["version"]
        recall = get(client, url + "/bank/" + a + "/recall")
        assert {entry["question_id"] for entry in recall} == {
            c["question_id"] for c in paper["questions"][:3]
        }
        post(client, url + "/annotations", source=anchor, text="核对原记录")
        extensions = {e["id"]: e["path"] for e in get(client, url + "/reading/extensions")}
        excerpt = post(client, url + "/" + extensions["note"], source=anchor, text="摘录")
        assert excerpt["blocks"] == [{"text": text, "source": anchor}]
        note = post(
            client, url + "/notes", title="观测笔记", blocks=[{"text": "原话", "source": anchor}]
        )
        note_url = url + "/notes/" + note["id"]
        edited = post(client, note_url + "/rewrite", revision=1, block=0, instruction="核对")
        assert edited["revision"] == 2 and edited["blocks"][0]["source"] == anchor

        solve = start_activity(client, url, "solve", [mid], goal)
        post(client, solve + "/advance")
        assert len(post(client, solve + "/advance")["output"]["steps"]) == 1
        cursor = get(client, solve + "/events")[-1]["seq"]

    with open_app(live) as client:
        assert len(get(client, solve)["output"]["steps"]) == 1
        assert post(client, solve + "/advance")["state"] == "completed"
        assert all(
            event["seq"] > cursor for event in get(client, solve + f"/events?after={cursor}")
        )
        book = start_activity(client, url, "book", [mid], goal)
        assert post(client, book + "/advance")["state"] == "awaiting_confirmation"
        post(client, book + "/confirm-proposal")
        assert post(client, book + "/advance")["state"] == "awaiting_confirmation"
        post(client, book + "/confirm")
        assert post(client, book + "/advance")["state"] == "completed"
        client.put(book + "/place", json={"chapter": 0}).raise_for_status()
        chapter = post(
            client,
            book + "/chapters/0/quizzes",
            **(request | {"request_id": "章节", "count": 1, "question_types": ["choice"]}),
        )
        chapter_answer = link | {
            "question_id": chapter["questions"][0]["question_id"],
            "submission_id": "章节答题",
            "answer": "A",
            "material_ids": [mid],
            "session_id": "章节",
        }
        moment += 1
        last = post(client, url + "/turns", **chapter_answer)
        assert (
            post(client, url + "/turns", **chapter_answer) == last
            and last["learning_path_id"] == p["id"]
        )

        research = start_activity(client, url, "research", [mid, second["id"]], goal)
        for _ in range(3):
            report = post(client, research + "/advance")
        assert report["state"] == "completed"
        supported, gap = report["output"]["sections"]
        assert {(ref["material_id"], ref["quote"]) for ref in supported["sources"]} == {
            (mid, text),
            (second["id"], other_text),
        }
        for ref in supported["sources"]:
            version_url = url + "/materials/" + ref["material_id"] + "/versions/" + ref["version"]
            assert (
                ref["quote"]
                in client.get(version_url + "/original").raise_for_status().content.decode()
            )
        assert gap["gap"] and not gap["sources"]
        diagram = start_activity(client, url, "diagram", [mid], goal)
        assert post(client, diagram + "/advance")["state"] == "completed"
        png = client.get(diagram + "/file").raise_for_status().content
        with Image.open(io.BytesIO(png)) as figure:
            figure.load()
            assert figure.format == "PNG" and figure.width >= 640
        audio = start_activity(client, url, "audio", [mid], goal)
        transcript = post(client, audio + "/advance")
        assert transcript["state"] == "queued"
        assert [line["speaker"] for line in transcript["output"]["lines"]] == ["host", "tutor"]
        assert client.get(audio + "/file").status_code == 404
        before = get(client, url)["turns"]
        assert [t["attempt_id"] for t in before] == [t["attempt_id"] for t in [*turns, last]]
        due = get(client, path + "/queue")["reviews"][0]["due_at"]
        current_material = upload(client, url, "原始观测.txt", "这是新版本。")
        assert get(client, url + "/reading") == anchor
    export_backup(live, archive)
    restore_backup(archive, restored)
    moment = max(moment + 86400, due + 1)
    with open_app(restored, chat_scope=chat_scope) as client:
        hidden = get(client, chat)["output"]
        assert hidden["kind"] == "insufficient_evidence" and not hidden["sources"]
        assert text not in hidden["text"]
        assert get(client, book + "/place")["chapter"] == 0
        assert get(client, research)["output"] == report["output"]
        restored_task = get(client, url + "/organizer")["entries"][0]
        assert (
            restored_task["id"] == assigned["id"]
            and restored_task["source"]["version"] == material["version"]
        )
        assert client.get(restored_task["url"]).status_code == 409
        assert get(client, solve)["state"] == "completed"
        assert get(client, audio)["output"] == transcript["output"]
        assert client.get(diagram + "/file").raise_for_status().content == png
        assert (
            get(client, url + "/annotations")[0]["source"]
            == get(client, url + "/reading")
            == anchor
        )
        assert client.get(edition + "/original").status_code == 409
        current = edition.rsplit("/", 1)[0] + "/" + current_material["version"]
        assert (
            client.get(current + "/original").raise_for_status().content == "这是新版本。".encode()
        )
        assert get(client, note_url + "?revision=1")["blocks"][0]["text"] == "原话"
        assert get(client, note_url)["blocks"][0]["text"] == edited["blocks"][0]["text"]
        assert post(client, url + "/turns", **chapter_answer) == last
        assert get(client, url)["turns"] == before
        next_item = get(client, path + "/queue")["next"]
        assert next_item["reason"] == "review" and next_item["objective_id"] == a
        with closing(connect(restored)) as conn:
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            counts = {
                table: conn.execute("select count(*) from " + table).fetchone()[0]
                for table in ("study_turns", "activity_runs", "activity_files", "note_editions")
            }
        assert counts == {
            "study_turns": 7,
            "activity_runs": 6,
            "activity_files": 1,
            "note_editions": 3,
        }
        print(
            json.dumps(
                {
                    "goal": goal,
                    "path": p["id"],
                    "counts": counts,
                    "first_submitted_at": before[0]["submitted_at"],
                    "cards": [
                        {
                            "type": kind,
                            "attempt": t["attempt_id"],
                            "score": t["score"],
                            "status": t["status"],
                        }
                        for kind, t in zip(TYPES, turns, strict=True)
                    ],
                    "due_at": due,
                    "next": next_item["reason"],
                    "sources": [material["version"], second["version"]],
                    "png_sha256": hashlib.sha256(png).hexdigest(),
                },
                ensure_ascii=False,
            )
        )


def test_application_success_can_be_lost_after_commit_and_replayed_after_restart(tmp_path):
    import httpx

    app = create_app(tmp_path, MigrationTutor(), research_sources={})
    drop = set()
    committed = {}

    async def lose_reply(scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] not in drop
            or scope["path"] in committed
        ):
            await app(scope, receive, send)
            return
        messages = []

        async def take(message):
            messages.append(message)

        await app(scope, receive, take)
        assert messages[0]["status"] == 200 and not messages[-1].get("more_body", False)
        committed[scope["path"]] = json.loads(
            b"".join(m["body"] for m in messages if m["type"] == "http.response.body")
        )
        # The ASGI app has completed; the client receives only a transport failure.
        raise httpx.ReadError("test: drop committed response")

    with TestClient(lose_reply, base_url="http://127.0.0.1") as client:
        pid = post(client, "/api/projects", title="恢复对照", goal="观测")["id"]
        url = "/api/projects/" + pid
        oid = get(client, url)["objective"]["id"]
        second = post(client, url + "/objectives", goal="第二目标")["id"]
        mid = upload(client, url, "记录.txt", "观测：清晨为深绿。")["id"]
        paper = post(
            client,
            url + "/quizzes",
            objective_id=oid,
            material_ids=[mid],
            difficulty="medium",
            request_id="paper",
            count=1,
            question_types=["choice"],
        )
        card = paper["questions"][0]["question_id"]
        issue_url, answer_url = url + "/questions", url + "/turns"
        drop.update((issue_url, answer_url))
        issue = {
            "objective_id": oid,
            "question_id": card,
            "request_id": "领取",
            "in_reply_to": None,
        }
        with pytest.raises(httpx.ReadError, match="drop committed"):
            post(client, issue_url, **issue)
        assert post(client, issue_url, **issue) == committed[issue_url]
        answer = {
            "objective_id": oid,
            "question_id": card,
            "answer": "A",
            "submission_id": "交卷",
            "material_ids": [mid],
        }
        with pytest.raises(httpx.ReadError, match="drop committed"):
            post(client, answer_url, **answer)
    with open_app(tmp_path) as client:
        history = get(client, url)["turns"]
        assert len(history) == 1 and history[0]["answer"] == "A"
        original = committed[answer_url]
        assert original["attempt_id"] and original["submitted_at"] is not None
        assert post(client, answer_url, **answer) == original
        assert get(client, url)["turns"][0]["question_id"] == committed[issue_url]["question_id"]
        assert client.post(answer_url, json=answer | {"objective_id": second}).status_code == 409
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM study_turns").fetchone()[0] == 1
        again = post(client, answer_url, **(answer | {"submission_id": "真重答"}))
        assert again["attempt_id"] != original["attempt_id"] and len(get(client, url)["turns"]) == 2
