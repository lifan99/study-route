"""Kill a real application process at each side of the durable study send boundary."""

import multiprocessing
import socket
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

import httpx
import pytest
import uvicorn
from e2e.study_provider import provider
from test_agent import envelope, output
from test_study_runs import observed, submission

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.db import connect

CTX = multiprocessing.get_context("spawn")


def serve(root, route, sock, window, reached, release):
    from study_route.agent import model as wire
    from study_route.turns import transport

    call = transport.complete
    read = wire._read_once

    def barrier():
        reached.set()
        if not release.wait(30):
            raise TimeoutError("test boundary")

    def send(**kwargs):
        if (window, kwargs["name"]) in {
            ("prepared", "material_coverage"),
            ("coverage_saved", "teaching_suggestion"),
        }:
            barrier()
        result = call(**kwargs)
        if window == "response_uncommitted":
            barrier()
        return result

    def receive(*args):
        if window == "sent_before_socket":
            barrier()
        return read(*args)

    model = OpenAICompatibleModel(base_url=route, model="fixed")
    app = create_app(root, model, study_v2=True, study_permits=lambda *_: True, research_sources={})
    with patch.object(transport, "complete", send), patch.object(wire, "_read_once", receive):
        uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, ws="none")).run(
            sockets=[sock]
        )


@contextmanager
def process(root: Path, route, window):
    reached, release = CTX.Event(), CTX.Event()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        proc = CTX.Process(target=serve, args=(root, route, sock, window, reached, release))
        proc.start()
        try:
            with httpx.Client(
                base_url=f"http://127.0.0.1:{sock.getsockname()[1]}", trust_env=False, timeout=8
            ) as client:
                deadline = monotonic() + 20
                while proc.is_alive() and monotonic() < deadline:
                    try:
                        client.get("/api/projects").raise_for_status()
                        break
                    except httpx.ConnectError:
                        reached.wait(0.03)
                else:
                    pytest.fail("study app did not start")
                yield client, proc, reached
        finally:
            if proc.is_alive():
                proc.terminate()
            proc.join(5)
            if proc.is_alive():
                proc.kill()
                proc.join(5)
            proc.close()


@pytest.mark.parametrize(
    "window,before,after,completed",
    [
        ("prepared", [], ["material_coverage", "teaching_suggestion"], True),
        (
            "coverage_saved",
            ["material_coverage"],
            ["material_coverage", "teaching_suggestion"],
            True,
        ),
        ("sent_before_socket", [], [], False),
        ("socket_no_reply", ["material_coverage"], ["material_coverage"], False),
        ("response_uncommitted", ["material_coverage"], ["material_coverage"], False),
    ],
)
def test_death_at_physical_dispatch_boundary(tmp_path, window, before, after, completed):
    received, respond = Event(), Event()

    def reply(name, data):
        if name == "material_coverage":
            if window == "socket_no_reply":
                received.set()
                assert respond.wait(30)
            return 200, envelope({"status": "full", "missing_basis": ""})
        return 200, envelope(output(support=[{"passage_id": "p1", "quote": "Velocity changes"}]))

    with provider(reply) as (model, calls):
        with process(tmp_path, model._base_url, window) as (c, proc, reached):
            url, body = submission(c)
            entry = url + "/runs/study"
            rid = c.post(entry, json=body).raise_for_status().json()["run_id"]
            try:
                assert (received if window == "socket_no_reply" else reached).wait(15)
                assert calls == before
                proc.kill()
                proc.join(5)
                assert not proc.is_alive()
            finally:
                respond.set()
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (rid,))
        with process(tmp_path, model._base_url, "") as (c, _, _):
            run = entry + "/" + rid
            page = observed(c, run, "completed" if completed else "interrupted")
            if not completed:
                assert page["reason"] == "external_result_unknown" and page["allowed_actions"] == [
                    "cancel"
                ]
            assert c.post(entry, json=body).json()["run_id"] == rid
            turn = c.post(url + "/turns", json=body).json()
            assert turn["id"] == rid and turn["answer"] == body["answer"]
            with closing(connect(tmp_path)) as db:
                assert db.execute("SELECT count(*) FROM study_turns").fetchone()[0] == 1
                assert db.execute(
                    "SELECT count(*) FROM study_turns WHERE state='completed'"
                ).fetchone()[0] == int(completed)
                assert db.execute(
                    "SELECT count(*) FROM study_questions WHERE origin_turn_id=?", (rid,)
                ).fetchone()[0] == int(completed)
            assert calls == after
            print(window, "HTTP", before, "->", after, "originals=1", "grades=", int(completed))
