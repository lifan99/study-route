"""User HTTP requests against a real CLI process, with only local fixture transports."""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from library_fixture import put_selection
from test_chat_tool_planning import _answer_body, _verify_body
from test_materials import pdf_bytes


@pytest.fixture
def model():
    packets = []
    web = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/search":
                web.append(data.decode())
                reply = {
                    "results": [
                        {
                            "url": "https://example.org/public",
                            "title": "Fixture",
                            "content": "Synthetic public summary.",
                        }
                    ]
                }
            else:
                from uuid import uuid4

                from chat_activity_client import clarification
                from test_agent_loop import answer, call, facts

                request = json.loads(data)
                packet = facts(request)
                packets.append(packet)
                if packet.get("stage") == "verify":
                    choice = answer(_verify_body(packet))
                else:
                    packet["tools"] = [item["function"] for item in request.get("tools", ())]
                    names = {item["name"] for item in packet["tools"]}
                    prompt = packet["prompt"]
                    cid = uuid4().hex
                    if (
                        prompt.startswith("Find")
                        and not packet["tool_results"]
                        and "kb_files" in names
                    ):
                        choice = call(cid, "kb_files", name="33")
                    elif (
                        prompt.startswith("Find")
                        and not packet["searches"]
                        and "search_materials" in names
                    ):
                        choice = call(cid, "search_materials", query="quartzsignal")
                    elif prompt == "Check SQLite releases." and "search_web_summaries" in names:
                        choice = call(cid, "search_web_summaries", query="SQLite releases")
                    elif (
                        prompt.startswith("Find")
                        and packet["searches"]
                        and "wait" in prompt
                        and not clarification(packet)
                    ):
                        choice = call(
                            cid,
                            "ask_user",
                            questions=[dict(question_id="detail", text="Which detail?")],
                        )
                    elif packet.get("attachments") or packet.get("external_conversation"):
                        private_text = (
                            packet["attachments"][0]["content"]
                            if packet.get("attachments")
                            else packet["external_conversation"]["text"]
                        )
                        choice = answer(dict(text=private_text, citations=[]))
                    else:
                        choice = answer(_answer_body(packet))
                reply = {
                    "choices": [choice],
                    "usage": {"total_tokens": 4, "prompt_tokens": 2, "completion_tokens": 2},
                }
            payload = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", packets, web
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def cli(root, model_url, *flags):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("STUDYROUTE_", "LANGCHAIN_", "LANGSMITH_"))
    }
    env.update(
        HOME=str(root.parent / (root.name + "-home")),
        STUDYROUTE_DATA_DIR=str(root),
        STUDYROUTE_CHAT_MODEL_BASE_URL=model_url + "/v1",
        STUDYROUTE_CHAT_MODEL="fixture",
        STUDYROUTE_SEARXNG_URL=model_url,
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            # Register only this disposable loopback provider in the test process.
            """import os
from study_route.agent.chat_model import ChatModelGateway,NATIVE_COMPATIBILITY
from study_route.app import main
model=ChatModelGateway(enabled=True,base_url=os.environ["STUDYROUTE_CHAT_MODEL_BASE_URL"],model="fixture")
NATIVE_COMPATIBILITY[(model.route_id,model.model,model.config_revision)]=frozenset({"parallel_tool_calls"})
main()
""",
            "--port",
            str(port),
            *flags,
        ],
        env=env,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            for _ in range(200):
                assert proc.poll() is None
                try:
                    if client.get("/api/projects").is_success:
                        break
                except httpx.ConnectError:
                    time.sleep(0.05)
            yield client
    finally:
        proc.terminate()
        proc.wait(timeout=15)


def post(c, url, body):
    return c.post(url, json=body).raise_for_status().json()


def submit(c, base, key, **extra):
    return post(
        c,
        base + "/runs/activity",
        {"activity": "chat", "request_id": key, "session_id": key, "prompt": "Hello", **extra},
    )["run_id"]


def finish(c, base, tid, phase="completed"):
    url = base.replace("/api/", "/api/v2/") + "/turns/" + tid
    for _ in range(200):
        view = c.get(url).raise_for_status().json()
        if view["phase"] not in ("running", "queued"):
            assert view["phase"] == phase, view
            return view
        time.sleep(0.04)
    pytest.fail("turn did not finish")


def test_v3_from_workspace_to_page_two(tmp_path, model):
    endpoint, packets, web = model

    def project(c):
        return (
            "/api/projects/" + post(c, "/api/projects", {"title": "fixture", "goal": "study"})["id"]
        )

    def upload(c, url, name, raw):
        return c.post(url, files={"file": (name, raw)})

    with cli(tmp_path, endpoint) as c:
        base = project(c)
        pid = base.rsplit("/", 1)[1]
        health = c.get("/api/status").raise_for_status().json()
        assert health["chat_model_configured"] and not health["model_configured"]
        status = c.get(base + "/chats/empty").raise_for_status().json()
        assert status["modern"] and not status["can_send"] and status["send_blocker"]
        tid = submit(c, base, "ungranted")
        from test_task_api import command, listing

        (task,) = listing(c, base, "ungranted")
        assert task["state"] == "queued" and task["current_turn_id"] == tid
        assert "egress" in task["scope_diff"] and "resume" not in task["allowed"]
        assert command(c, base, task, "resume", sid="ungranted").status_code == 409
        (task,) = listing(c, base, "ungranted")
        assert "resume" not in task["allowed"] and not task["progress"]
        command(c, base, task, "cancel", sid="ungranted").raise_for_status()
        assert packets == []

    with cli(tmp_path, endpoint, "--chat-model-all-projects") as c:
        fresh = project(c)
        tid = submit(c, fresh, "first-after-launch")
        finish(c, fresh, tid)
        hist = c.get(fresh + "/chats/first-after-launch", params={"through": tid}).json()
        assert hist["messages"][0]["engine"] == 2
        assert c.get(fresh + "/runs/activity/receipts/first-after-launch").json()["run_id"] == tid
        sid = post(c, base + "/chats", {})["session_id"]
        choose = base + "/chat-library-selection/" + sid
        libs = "/api/source-libraries"
        first, second = [post(c, libs, {"name": n})["id"] for n in ["Science", "Lab"]]
        access = base + "/library-access"
        put_selection(
            c, access, json={"library_ids": [first, second], "default_library_ids": [first]}
        ).raise_for_status()
        assert c.get(choose).json() == {"mode": "inherit", "library_ids": []}
        for mode, ids in [("selected", [first, second]), ("none", []), ("inherit", [])]:
            body = {"mode": mode, "library_ids": ids}
            put_selection(c, choose, json=body).raise_for_status()
            assert c.get(choose).json() == body
        assert any(s["session_id"] == sid for s in c.get(base + "/chats").json()["sessions"])
        assert c.get(fresh + "/library-access").json()["libraries"] == []
        assert (
            put_selection(
                c,
                fresh + "/chat-library-selection/other",
                json={"mode": "selected", "library_ids": [first]},
            ).status_code
            == 422
        )

        def putdoc(c, lid, name, raw):
            item = (
                c.post(
                    libs + f"/{lid}/files", files=[("files", (name, raw)), ("paths", (None, name))]
                )
                .raise_for_status()
                .json()[0]
            )
            assert item["status"] != "failed", item
            return item | {"id": item["material_id"]}

        docs = []
        for i in range(1, 34):
            name = f"note-{i:02d}.txt" if i < 33 else "note-33.pdf"
            raw = (
                f"Sample {i}".encode()
                if i < 33
                else pdf_bytes("Neighbor text.", "The quartzsignal is indigo.")
            )
            docs.append(putdoc(c, first, name, raw))
        target = docs[-1]
        mid = target["id"]
        copy = putdoc(c, second, "note-33.pdf", raw)
        assert copy["id"] != mid
        hidden = putdoc(c, second, "private-33.txt", b"quartzsignal PRIVATE-33")
        study = upload(c, base + "/materials", "reader.pdf", raw).raise_for_status().json()
        rid = study["id"]
        reading = (
            c.get(base + f"/materials/{rid}/versions/{study['version']}/units/2")
            .raise_for_status()
            .json()
        )
        passage = reading["blocks"][0]["id"]
    flags = [
        "--chat-v2-project",
        pid,
        "--chat-private-input-project",
        pid,
        "--chat-v2-material",
        pid + ":" + rid,
    ]
    with cli(tmp_path, endpoint, *flags) as c:
        prior = len(packets)
        tid = submit(c, base, "no-search", session_id=sid)
        finish(c, base, tid)
        calls = c.get(f"/api/v2/projects/{pid}/turns/{tid}/calls").json()["calls"]
        assert not any(row["step"].startswith(("search", "read")) for row in calls)
        assert len(packets[prior:]) == 1 and "stage" not in packets[prior]
        tid = submit(c, base, "find", session_id=sid, prompt="Find quartzsignal")
        view = finish(c, base, tid)
        ref = view["sources"][0]
        assert (ref["material_id"], ref["version"], ref["page"]) == (mid, target["version"], 2)
        opened = c.get(
            base + f"/materials/{mid}/versions/{target['version']}/units/2/view",
            params={"passage_id": ref["passage_id"], "turn_id": tid},
        ).raise_for_status()
        assert ref["quote"] in opened.text
        plan = next(p for p in packets if "stage" not in p and p.get("tool_results"))
        exposed = json.dumps(packets[prior:], ensure_ascii=False)
        assert all(
            secret not in exposed for secret in (hidden["id"], "private-33.txt", "PRIVATE-33")
        )
        assert plan["selected_materials"] == 33
        # Inspect the actual HTTP requests before the evaluator can enrich a hit.
        windows = [p for p in packets[prior:] if p.get("passages")]
        planned = next(p for p in windows if "stage" not in p)
        verified = next(p for p in windows if p.get("stage") == "verify")
        assert planned["passages"] == verified["passages"]
        hit = next(p for p in planned["passages"] if p["id"] == ref["passage_id"])
        assert (hit["material_id"], hit["version"], hit["page"]) == (mid, target["version"], 2)
        assert ref["quote"] in hit["text"]
        files = plan["tool_results"][0]["data"]["files"]
        assert [(row["id"], row["name"]) for row in files] == [(mid, "note-33.pdf")]
        assert c.get(base + "/runs/activity/receipts/find").json()["run_id"] == tid
        aid = (
            upload(c, base + "/attachments?session_id=attachment", "temp.txt", b"ATTACH-ONLY")
            .raise_for_status()
            .json()["id"]
        )
        imp = post(c, base + "/organizer/imports", {"source": "test", "text": "IMPORT-ONLY"})
        for key, field, marker in [
            ("attachment", {"attachment_ids": [aid]}, "ATTACH-ONLY"),
            ("import", {"import_id": imp["id"]}, "IMPORT-ONLY"),
            (
                "reader",
                {
                    "material_ids": [rid],
                    "editions": {rid: study["version"]},
                    "source": {
                        "material_id": rid,
                        "version": study["version"],
                        "unit": 2,
                        "passage_id": passage,
                    },
                },
                "quartzsignal",
            ),
        ]:
            start = len(packets)
            tid = submit(c, base, key, **field)
            result = finish(c, base, tid)
            if key in ("attachment", "import"):
                assert marker in result["text"] and not result["sources"]
            exposed = json.dumps(packets[start:], ensure_ascii=False)
            assert marker in exposed
            assert "Neighbor text" not in exposed and "PRIVATE-33" not in exposed
            assert all(p["tool_protocol"] == 4 for p in packets[start:])
            assert "stage" not in packets[start]
            assert all(("tools" in p) == ("stage" not in p) for p in packets[start:])
            assert all(
                "search_web_summaries" not in [t["name"] for t in p.get("tools", [])]
                for p in packets[start:]
            )
        assert len(c.get(libs + "/" + first + "/files").json()) == 33
        job = post(
            c,
            base + "/activities",
            {"activity": "chat", "request_id": "manual", "session_id": "manual", "prompt": "Hello"},
        )
        c.post(base + "/activities/" + job["id"] + "/advance").raise_for_status()
        finish(c, base, job["id"])
        with sqlite3.connect(tmp_path / "study-route.sqlite3") as db:
            assert db.execute(
                "SELECT DISTINCT engine_version FROM activity_runs WHERE activity='chat'"
            ).fetchall() == [(2,)]
        waiting = submit(c, base, "pending", session_id=sid, prompt="Find quartzsignal and wait")
        from chat_activity_client import answer_wait

        finish(c, base, waiting, "waiting_input")
        run = base + "/runs/activity/" + waiting
        card = c.get(run).json()["chat_runtime"]["pending"]
        put_selection(c, choose, json={"mode": "none", "library_ids": []}).raise_for_status()
        before = len(packets)
        url = f"/api/v2/projects/{pid}/turns/{waiting}"
        assert answer_wait(c, run, "The color", card=card).status_code == 409
        assert not c.get(url).json()["text"]
        c.post(run + "/cancel").raise_for_status()
        assert len(packets) == before
        assert any(d["id"] == mid for d in c.get(libs + f"/{first}/files").json())
        put_selection(
            c, choose, json={"mode": "selected", "library_ids": [first]}
        ).raise_for_status()
        waiting = submit(
            c, base, "edition-pending", session_id=sid, prompt="Find quartzsignal and wait"
        )
        finish(c, base, waiting, "waiting_input")
        run = base + "/runs/activity/" + waiting
        card = c.get(run).json()["chat_runtime"]["pending"]
        fresh = putdoc(
            c, first, "note-33.pdf", pdf_bytes("Neighbor.", "The quartzsignal is copper.")
        )
        assert fresh["id"] == mid and fresh["version"] != target["version"]
        before = len(packets)
        assert answer_wait(c, run, "color", card=card).status_code == 409
        assert "copper" not in json.dumps(packets[before:]) and len(packets) == before
        old_url = base + f"/materials/{mid}/versions/{target['version']}/units/2/view"
        assert "indigo" in c.get(old_url).raise_for_status().text
        assert c.get(old_url, params={"turn_id": waiting}).status_code == 404
        c.post(run + "/cancel").raise_for_status()
        after = finish(
            c, base, submit(c, base, "new-edition", session_id=sid, prompt="Find quartzsignal")
        )
        assert after["sources"][0]["version"] == fresh["version"] and "copper" in after["text"]
        put_selection(c, choose, json={"mode": "none", "library_ids": []}).raise_for_status()
        revision = c.get("/api/chat-settings").json()["revision"]
        assert (
            c.post(
                base + "/runs/activity",
                json={
                    "activity": "chat",
                    "request_id": "denied-web",
                    "session_id": sid,
                    "prompt": "Check SQLite releases.",
                    "tools": ["web"],
                },
            ).status_code
            == 403
        )
        c.put(
            "/api/chat-settings", json={"web_search_enabled": True, "revision": revision}
        ).raise_for_status()
        tid = submit(c, base, "web", prompt="Check SQLite releases.", tools=["web"])
        finish(c, base, tid)
        assert len(web) == 1 and "SQLite" in web[0]
    with cli(tmp_path, endpoint, *flags) as c:
        assert c.get(choose).json() == {"mode": "none", "library_ids": []}
        start = len(packets)
        finish(
            c, base, submit(c, base, "after-restart", session_id=sid, prompt="Find quartzsignal")
        )
        assert all(p.get("selected_materials", 0) == 0 for p in packets[start:])
        assert "indigo" not in json.dumps(packets[start:]) and "copper" not in json.dumps(
            packets[start:]
        )


def test_prior_chat_capability_remains_unclaimed(tmp_path, model):
    from fastapi.testclient import TestClient

    from study_route.activities.chat_turn import ChatGateway
    from study_route.agent.chat_model import ChatModelGateway
    from study_route.app import create_app

    endpoint, packets, _ = model
    gate = ChatGateway(
        model=ChatModelGateway(enabled=True, base_url=endpoint + "/v1", model="fixture"),
        open_admission=True,
        all_model_projects=True,
    )
    # Submit before the lifespan starts so the synthetic earlier turn has never dispatched.
    c = TestClient(create_app(tmp_path, chat_gateway=gate), base_url="http://127.0.0.1")
    try:
        pid = post(c, "/api/projects", {"title": "test", "goal": "study"})["id"]
        base = "/api/projects/" + pid
        old = submit(c, base, "prior")
    finally:
        c.close()
    with sqlite3.connect(tmp_path / "study-route.sqlite3") as db:
        assert (
            db.execute(
                "UPDATE runtime_turns SET capability_version=1 WHERE id=? AND phase='queued' AND capability_version=2",
                (old,),
            ).rowcount
            == 1
        )
    with cli(tmp_path, endpoint, "--chat-model-all-projects") as c:
        new = submit(c, base, "new", prompt="New turn")
        finish(c, base, new)
        assert (
            c.get(f"/api/v2/projects/{pid}/turns/{old}").raise_for_status().json()["phase"]
            == "queued"
        )
        assert packets and all(p["prompt"] == "New turn" for p in packets)


def test_removed_routes_are_unreachable(tmp_path):
    from fastapi.testclient import TestClient

    from study_route.app import create_app

    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        base = "/api/projects/" + c.get("/api/workspace-default").json()["project_id"]
        assert c.post(base + "/libraries", json={"name": "Legacy"}).status_code in (404, 405)
        assert not any("/libraries" in path for path in c.app.openapi()["paths"])
        assert (
            c.post(
                base + "/materials?library_id=deprecated", files={"file": ("old.txt", b"no")}
            ).status_code
            == 422
        )
        assert c.get(base + "/materials").json() == []
        with sqlite3.connect(tmp_path / "study-route.sqlite3") as db:
            assert not db.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'knowledge_%'"
            ).fetchall()
