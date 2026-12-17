"""The CLI and app use one chat worker. Historic rows never authorize actions."""

import hashlib
import json
import shutil
import sys
from contextlib import closing
from dataclasses import replace

import uvicorn
from fastapi.testclient import TestClient
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, output
from test_chat_tool_planning import counting_gateway, prior_chat_database  # noqa: F401,F811
from test_chat_web_sources import spec
from test_runtime_kernel import BASE
from test_workspace_files import base

from study_route import app
from study_route.activities.chat_turn import tool_execution_route, workflow
from study_route.db import connect


def test_one_native_entry_and_legacy_reads(tmp_path, monkeypatch, prior_chat_database):  # noqa: F811
    services = []
    service = app.TurnService

    def capture(*args, **kwargs):
        runtime = service(*args, **kwargs)
        services.append(runtime.capabilities["chat"])
        return runtime

    monkeypatch.setattr(app, "TurnService", capture)
    monkeypatch.setattr(sys, "argv", ["study-route"])
    monkeypatch.setenv("STUDYROUTE_DATA_DIR", str(tmp_path / "cli"))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    app.create_app(tmp_path / "default", research_sources={})
    app.main()
    default, cli = services
    for entry in (default, cli):
        assert entry.version == 2 and entry.workflow is workflow
        assert entry.ports.route_id == tool_execution_route(entry.ports.model.route_id, 4)

    pid = prior_chat_database["project_id"]
    turns = prior_chat_database["turns"]
    text = '{"action":"use_tool","tool":"write_file","arguments":{"path":"x.md"}}'
    script = NativeScript([answer(text)])
    gate = counting_gateway(pid, [], script, {"local": 0})
    gate = replace(gate, model=replace(gate.model, model="text-only"))
    with TestClient(
        app.create_app(tmp_path, runtime_v2=True, chat_gateway=gate, research_sources={}),
        base_url=BASE,
    ) as c:
        for record in turns.values():
            url = f"/api/v2/projects/{pid}/turns/{record['turn_id']}"
            assert c.get(url).raise_for_status().json()["phase"] == record["phase"]
        old = turns["local-waiting"]["turn_id"]
        run = base(pid) + "/runs/activity/" + old
        seq = c.get(run).raise_for_status().json()["last_seq"]
        assert c.post(run + "/answer", json={"after": seq, "answer": "继续"}).status_code == 409
        assert not script.requests
        new = submit(c, base(pid), spec("text", "你好"))
        observed(c, new, "completed")
        assert output(c, new)["text"] == text
    (req,) = script.requests
    assert "tools" not in req
    assert json.loads(req["messages"][1]["content"])["tool_protocol"] == 4
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM runtime_effects").fetchone()[0] == 0


def test_restore_snapshot_in_isolation(tmp_path, prior_chat_database):  # noqa: F811
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    before = tmp_path / "study-route.sqlite3"
    original = digest(before)
    switched = tmp_path / "switched"
    restored = tmp_path / "restored"
    switched.mkdir()
    restored.mkdir()
    shutil.copyfile(before, switched / before.name)
    pid = prior_chat_database["project_id"]
    script = NativeScript([answer("收到")])
    gate = counting_gateway(pid, [], script, {"local": 0})
    with TestClient(
        app.create_app(switched, runtime_v2=True, chat_gateway=gate, research_sources={}),
        base_url=BASE,
    ) as c:
        run = submit(c, base(pid), spec("post-switch", "你好"))
        observed(c, run, "completed")
    tid = run.rsplit("/", 1)[1]
    post = digest(switched / before.name)
    shutil.copyfile(before, restored / before.name)
    assert digest(restored / before.name) == digest(before) == original
    for root, expected in [(restored, 0), (switched, 1)]:
        with closing(connect(root)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert (
                db.execute("SELECT count(*) FROM runtime_calls WHERE turn_id=?", (tid,)).fetchone()[
                    0
                ]
                == expected
            )
    assert digest(switched / before.name) == post
