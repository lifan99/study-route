"""A partial report preserves its published sections across retry and provider changes."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from e2e.study_provider import provider
from fastapi.testclient import TestClient
from test_agent import envelope
from test_runtime_kernel import BASE, observed, project, urls

from study_route.activities.research import Searxng
from study_route.app import create_app

TOPICS = ["first", "conflict", "down", "empty"]


@contextmanager
def search_server():
    log, down = [], [True]

    class Search(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            topic = parse_qs(urlsplit(self.path).query)["q"][0]
            log.append(topic)
            status = 503 if topic == "down" and down[0] else 200
            hits = (
                []
                if topic == "empty"
                else [
                    {
                        "title": "record",
                        "url": "https://fixture.invalid/" + topic,
                        "content": "reported " + topic,
                    }
                ]
            )
            if topic == "conflict":
                hits.append(
                    {
                        "title": "alternative",
                        "url": "https://example.invalid/other",
                        "content": "reported contrary",
                    }
                )
            body = json.dumps({"results": hits}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Search) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield Searxng(f"http://127.0.0.1:{server.server_port}"), log, down
        finally:
            server.shutdown()
            thread.join()


def test_retry_only_service_failure_after_reopening_compatible_app(tmp_path):
    def reply(name, packet):
        ctx = json.loads(packet["messages"][-1]["content"])
        if name == "research_plan":
            return 200, envelope({"task": "original", "topics": TOPICS})
        external = ctx["external"]
        refs = [{"passage_id": p["id"], "quote": p["text"]} for p in external]
        return 200, envelope(
            {
                "text": "body " + ctx["topic"] if refs else "",
                "sources": refs,
                "gap": "" if refs else "no evidence",
                "conflict": "different reports" if ctx["topic"] == "conflict" else "",
            }
        )

    with provider(reply) as (model, calls), search_server() as (search, lookups, down):
        grants = [True]

        def client(admit):
            return TestClient(
                create_app(
                    tmp_path,
                    model,
                    research_v2=admit,
                    research_sources={"web": search},
                    activity_permits=lambda *_: grants[0],
                ),
                base_url=BASE,
            )

        with client(True) as c:
            old, new = urls(project(c))
            spec = {
                "activity": "research",
                "request_id": "report",
                "prompt": "original",
                "tools": ["web"],
            }
            tid = c.post(old + "/activities", json=spec).raise_for_status().json()["id"]
            url = new + "/turns/" + tid
            done = observed(c, url, "completed")
            run = old + "/runs/activity/" + tid
            view = old + "/activities/" + tid
            original = c.get(view).json()
            sections = original["output"]["sections"]
            assert [s["title"] for s in sections] == TOPICS
            assert len(sections[1]["external_sources"]) == 2 and sections[1]["conflict"]
            assert sections[2]["unavailable"] == ["web"] and sections[3]["unavailable"] == []
            assert c.get(run).json()["state"] == "partial"
            assert lookups == TOPICS
        with client(False) as c:
            grants[0] = False
            params = {"after": done["last_seq"], "command_id": "retry-down"}
            assert c.post(run + "/retry", params=params).status_code == 403
            assert lookups == TOPICS
            grants[0] = True
            down[0] = False
            accepted = c.post(run + "/retry", params=params).raise_for_status().json()
            final = observed(c, url, "completed")
            assert final["artifact_revision"] == done["artifact_revision"] + 1
            assert c.post(run + "/retry", params=params).json() == accepted
            assert (
                c.get(view, params={"revision": original["revision"]}).json()["output"]
                == original["output"]
            )
            assert (
                c.get(view, params={"revision": original["revision"]}).json()["workflow_state"]
                == "partial"
            )
            revised = c.get(view).json()["output"]["sections"]
            for i in (0, 1, 3):
                assert revised[i] == sections[i]
            assert (
                revised[2]["text"] == "body down"
                and revised[2]["external_sources"]
                and not revised[2]["unavailable"]
            )
            assert final["allowed_actions"] == [] and lookups == TOPICS + ["down"]
            assert calls == ["research_plan"] + ["research_section"] * 4
            ledger = c.get(url + "/calls").json()["calls"]
            assert len(ledger) == 10 and all(
                call["state"] == "completed" and call["attempts"] == 1 for call in ledger
            )
            assert c.get(old).json()["turns"] == []


def paused_report(root, endpoint, search_url, pipe):
    from multiprocessing import Event
    from unittest.mock import patch

    from study_route.activities.research_native import ResearchActivity
    from study_route.agent.runtime import OpenAICompatibleModel

    step = ResearchActivity.step

    def pause(self, author, context, artifact, sources, req, stages):
        if len(artifact.get("sections", [])) == 1:
            pipe.send(artifact["sections"][0])
            pipe.recv()
        return step(self, author, context, artifact, sources, req, stages)

    model = OpenAICompatibleModel(base_url=endpoint, model="fixed")
    app = create_app(
        root,
        model,
        research_v2=True,
        research_sources={"web": Searxng(search_url)},
        activity_permits=lambda *_: True,
        runtime_lease_seconds=1.2,
    )
    with patch.object(ResearchActivity, "step", pause), TestClient(app, base_url=BASE) as c:
        old, new = urls(project(c))
        found = (
            c.post(
                old + "/runs/activity",
                json={
                    "activity": "research",
                    "request_id": "partial",
                    "prompt": "original",
                    "tools": ["web"],
                },
            )
            .raise_for_status()
            .json()
        )
        pipe.send((new, found["run_id"]))
        Event().wait(40)


def test_process_recovery_keeps_completed_section(tmp_path):
    import multiprocessing

    def reply(name, packet):
        if name == "research_plan":
            return 200, envelope({"task": "original", "topics": ["first", "second"]})
        ctx = json.loads(packet["messages"][-1]["content"])
        source = ctx["external"][0]
        return 200, envelope(
            {
                "text": ctx["topic"],
                "sources": [{"passage_id": source["id"], "quote": source["text"]}],
                "gap": "",
            }
        )

    with provider(reply) as (model, calls), search_server() as (search, lookups, _):
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(
            target=paused_report, args=(tmp_path, model._base_url, search.base_url, child)
        )
        proc.start()
        try:
            values = []
            for _ in range(2):
                assert parent.poll(15)
                values.append(parent.recv())
            first = next(v for v in values if isinstance(v, dict))
            new, tid = next(v for v in values if isinstance(v, tuple))
            proc.kill()
            proc.join(5)
            assert proc.exitcode and proc.exitcode < 0
        finally:
            if proc.is_alive():
                proc.kill()
                proc.join()
            parent.close()
            child.close()
        app = create_app(
            tmp_path, model, research_sources={"web": search}, activity_permits=lambda *_: True
        )
        with TestClient(app, base_url=BASE) as c:
            done = observed(c, new + "/turns/" + tid, "completed")
            assert done["artifact"]["sections"][0] == first
            assert calls == ["research_plan", "research_section", "research_section"]
            assert lookups == ["first", "second"]
