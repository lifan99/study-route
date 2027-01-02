import json
from contextlib import closing

from library_fixture import put_selection
from test_chat_tool_planning import ModelScript, answer_plan, counting_gateway, loopback
from test_source_library_workflow import finish, submit

from study_route.app import create_app
from study_route.db import connect
from study_route.materials.editions import put
from study_route.source_library import catalog, selection


def setup_library(tmp_path):
    create_app(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        pid = catalog.home(db)
        lid = catalog.create(db, "hidden-title")
        doc = put(db, tmp_path, lid, "private33.txt", b"quartzsignal REV-TEXT")
        selection.set_defaults(db, pid, [lid])
    return pid, lid, doc


def search(packet, script):
    if not packet["searches"] and any(t["name"] == "search_materials" for t in packet["tools"]):
        return {"tool": "search_materials", "arguments": {"query": "quartzsignal"}}
    return answer_plan(packet, script)


def test_no_leak_at_each_boundary(tmp_path):
    pid, lid, doc = setup_library(tmp_path)
    script = ModelScript(search)
    base = f"/api/projects/{pid}"
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as client:
        tid = submit(client, base, "chat", session_id="s", prompt="use book")
        view = finish(client, base, tid)
        assert view["sources"][0]["material_id"] == doc.material_id
        assert script.packets[1]["searches"] and script.packets[0]["tool_results"] == []
        path = base + "/chat-library-selection/s"
        put_selection(client, path, json={"mode": "none", "library_ids": []}).raise_for_status()
        script.packets.clear()
        follow = submit(client, base, "next", session_id="s", prompt="hi")
        finish(client, base, follow)
        assert [p.get("stage", "decide") for p in script.packets] == ["decide"]
        assert all(
            m not in json.dumps(script.packets)
            for m in ["REV-TEXT", "private33.txt", doc.material_id, lid]
        )
        put_selection(
            client, path, json={"mode": "selected", "library_ids": [lid]}
        ).raise_for_status()
        assert (
            client.get(
                base
                + "/materials/"
                + doc.material_id
                + "/versions/"
                + doc.version
                + "/units/1/view",
                params={"turn_id": tid},
            ).status_code
            == 404
        )


def test_withdraw_after_search_before_answer(tmp_path):
    pid, lid, doc = setup_library(tmp_path)

    def revoke(packet, script):
        if packet["searches"]:
            with closing(connect(tmp_path)) as db, db:
                selection.set_selection(db, pid, "s", "none", [])
        return search(packet, script)

    script = ModelScript(revoke)
    base = f"/api/projects/{pid}"
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as client:
        tid = submit(client, base, "turn", session_id="s", prompt="use book")
        result = finish(client, base, tid, "interrupted")
        assert not result.get("text") and script.stages == ["decide", "decide"]


def test_revoke_during_answer_drops_late_result(tmp_path):
    from test_chat_tool_planning import _answer_body

    pid, lid, doc = setup_library(tmp_path)

    def late(packet):
        with closing(connect(tmp_path)) as db, db:
            selection.set_selection(db, pid, "s", "none", [])
        return _answer_body(packet)

    script = ModelScript(search, answer=late)
    base = f"/api/projects/{pid}"
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as client:
        tid = submit(client, base, "turn", session_id="s", prompt="use book")
        view = finish(client, base, tid, "interrupted")
        assert not view.get("sources") and "REV-TEXT" not in str(view)
        assert script.stages == ["decide", "decide"]


def test_no_egress_when_model_project_disabled(tmp_path):
    from dataclasses import replace

    pid, lid, doc = setup_library(tmp_path)
    script = ModelScript(search)
    base = f"/api/projects/{pid}"
    gate = replace(
        counting_gateway(pid, [], script, {"local": 0}),
        allowed_projects=frozenset(),
        open_admission=True,
    )
    with loopback(tmp_path, gate) as client:
        assert (
            client.get(
                base + f"/materials/{doc.material_id}/versions/{doc.version}/units/1/view"
            ).status_code
            == 200
        )
        tid = submit(client, base, "ungranted", session_id="s", prompt="use book")
        import time

        from test_task_api import command, listing

        # Let the queue worker evaluate the operator's project restriction.
        # Reading before that transition can falsely pass a missing-resume check.
        until = time.monotonic() + 5
        while True:
            (task,) = listing(client, base, "s")
            if task["pause_reason"]:
                break
            assert time.monotonic() < until, task
            time.sleep(0.02)
        assert task["state"] == "queued" and task["current_turn_id"] == tid
        assert task["pause_reason"] == "authorization" and "egress" in task["scope_diff"]
        assert "cancel" in task["allowed"] and task["goal"] is None
        blocked = command(client, base, task, "resume", sid="s")
        assert blocked.status_code == 409
        assert listing(client, base, "s") == [task]
        assert not task["progress"] and not script.packets
        assert "resume" not in task["allowed"]

    # A live operator grant allows explicit reauthorization of this task. It
    # cannot turn a plain resume into consent to send the original inputs.
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [], script, {"local": 0})
    with loopback(tmp_path, gate) as client:
        (task,) = listing(client, base, "s")
        assert "resume" in task["allowed"] and "egress" in task["scope_diff"]
        assert command(client, base, task, "resume", sid="s", command_id="old").status_code == 409
        assert not script.packets
        recipient = client.get(base + "/chat-recipient").raise_for_status().json()
        if not recipient["enabled"]:
            client.put(
                base + "/chat-recipient", json={"enabled": True, "revision": recipient["revision"]}
            ).raise_for_status()
        (task,) = listing(client, base, "s")
        fresh = (
            command(
                client,
                base,
                task,
                "resume",
                sid="s",
                command_id="allowed",
                selection={"mode": "none", "digest": task["scope_digest"]},
                recipient_revision=task["recipient_revision"],
            )
            .raise_for_status()
            .json()
        )
        assert fresh["current_turn_id"] != tid
        finish(client, base, fresh["current_turn_id"])
        assert script.stages == ["decide"]
        assert all(
            value not in json.dumps(script.packets)
            for value in [doc.material_id, lid, "REV-TEXT", "private33.txt"]
        )
