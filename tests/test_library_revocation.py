import json
from contextlib import closing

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
        return {
            "action": "use_tool",
            "tool": "search_materials",
            "arguments": {"query": "quartzsignal"},
            "source_required": True,
        }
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
        client.put(path, json={"mode": "none", "library_ids": []}).raise_for_status()
        script.packets.clear()
        follow = submit(client, base, "next", session_id="s", prompt="hi")
        finish(client, base, follow)
        assert [p["stage"] for p in script.packets] == ["plan", "answer"]
        assert all(
            m not in json.dumps(script.packets)
            for m in ["REV-TEXT", "private33.txt", doc.material_id, lid]
        )
        client.put(path, json={"mode": "selected", "library_ids": [lid]}).raise_for_status()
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
        result = finish(client, base, tid, "failed")
        assert result["reason"] == "scope_changed" and script.stages == ["plan", "plan"]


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
        view = finish(client, base, tid, "failed")
        assert not view.get("sources") and "REV-TEXT" not in str(view)
        assert script.stages == ["plan", "plan", "answer"]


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
        assert finish(client, base, tid, "failed")["reason"] == "egress_denied"
        assert not script.packets
