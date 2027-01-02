"""Native admission, live dispatch and history, with disposable offline transports."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from library_fixture import put_selection
from test_chat_tool_planning import ModelScript, answer_plan, counting_gateway, loopback, setup
from test_library_revocation import search, setup_library
from test_runtime_kernel import BASE
from test_source_library_workflow import finish, submit

from study_route.activities import tool_scope
from study_route.app import create_app
from study_route.db import connect
from study_route.runtime.gateway import Failure
from study_route.source_library import selection


def test_demo_is_read_only(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    monkeypatch.setenv("STUDYROUTE_SHARED_DEMO", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(tmp_path))
    with TestClient(create_app(tmp_path, research_sources={}), base_url=BASE) as api:
        projects = api.get("/api/projects").raise_for_status().json()
        assert pid not in str(projects) and "共享样例" in str(projects)
        status = api.get("/api/status").json()
        assert status["shared_demo"] is True
        assert not status["local_folders_enabled"] and "只读" in status["message"]
        for path in (
            "/api/projects",
            "/api/chat-settings",
            f"/api/projects/{pid}/organizer/memories",
        ):
            assert api.post(path, json={}).status_code == 403


def test_changed_recipient_requires_project_confirmation(tmp_path, monkeypatch):
    pid, lid, doc = setup_library(tmp_path)
    base = f"/api/projects/{pid}"
    settings = base + "/chat-recipient"
    script = ModelScript(search)
    gate = counting_gateway(pid, [], script, {"local": 0})
    with loopback(tmp_path, gate) as api:
        tid = submit(api, base, "first", session_id="s", prompt="PRIVATE-HISTORY")
        assert doc.material_id in str(finish(api, base, tid))
        previous = api.get(settings).raise_for_status().json()
        other = api.post("/api/projects", json={"title": "b", "goal": "b"}).json()["id"]
    script.packets.clear()
    changed = replace(
        gate,
        model=replace(gate.model, base_url="http://127.0.0.1:9999/v1"),
        allowed_projects=frozenset({pid, other}),
    )
    from study_route.activities.chat_settings import NATIVE_COMPATIBILITY

    model = changed.model
    monkeypatch.setitem(
        NATIVE_COMPATIBILITY, (model.route_id, model.model, model.config_revision), frozenset()
    )
    with loopback(tmp_path, changed) as api:
        now = api.get(settings).raise_for_status().json()
        assert not now["enabled"] and "9999" in now["recipient"]
        assert previous["revision"] != now["revision"]
        assert (
            api.put(settings, json={"enabled": True, "revision": previous["revision"]}).status_code
            == 409
        )
        assert not finish(api, base, tid).get("text")
        assert not script.packets
        follow = submit(api, base, "next", session_id="s")
        finish(api, base, follow)
        assert all(p["selected_materials"] == 0 and not p["history"] for p in script.packets)
        assert all(
            x not in str(script.packets)
            for x in ("PRIVATE-HISTORY", doc.material_id, lid, "REV-TEXT")
        )
        api.put(settings, json={"enabled": True, "revision": now["revision"]}).raise_for_status()
        assert not finish(api, base, tid).get("text")
        again = submit(api, base, "again", session_id="s")
        assert doc.material_id in str(finish(api, base, again))
        assert "PRIVATE-HISTORY" not in str(script.packets)

        with closing(connect(tmp_path)) as db:
            with pytest.raises(Failure):
                tool_scope.pin(db, other, again, changed.model.route_id)
            with pytest.raises(Failure):
                tool_scope.pin(db, pid, again, gate.model.route_id)


def test_recheck_before_publish_even_if_reenabled(tmp_path):
    pid, lid, doc = setup_library(tmp_path)

    def revoke(packet, script):
        if packet["searches"]:
            with closing(connect(tmp_path)) as db, db:
                selection.set_selection(db, pid, "s", "none", [])
                selection.set_selection(db, pid, "s", "selected", [lid])
        return search(packet, script)

    base = f"/api/projects/{pid}"
    script = ModelScript(revoke)
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as api:
        tid = submit(api, base, "first", session_id="s")
        view = finish(api, base, tid, "interrupted")
        assert "REV-TEXT" not in str(view) and script.stages == ["decide", "decide"]

        with closing(connect(tmp_path)) as db:
            assert any(ref.startswith("passage:") for ref in tool_scope.recorded_refs(db, tid))


def test_only_selected_passage_and_recorded_sources(tmp_path):
    pid, doc, _ = setup(tmp_path, "Chosen sentence.\n\nOTHER-SECRET " + "abc " * 500)
    mid = doc["id"]
    with closing(connect(tmp_path)) as db:
        rows = db.execute(
            "SELECT id,page,text FROM material_passages WHERE material_id=? ORDER BY rowid", (mid,)
        ).fetchall()
        assert len(rows) > 1 and "OTHER-SECRET" not in rows[0]["text"]
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [mid], script, {"local": 0})
    base = f"/api/projects/{pid}"
    source = {
        "material_id": mid,
        "unit": rows[0]["page"],
        "version": doc["version"],
        "passage_id": rows[0]["id"],
    }
    with loopback(tmp_path, gate) as api:
        tid = submit(
            api,
            base,
            "selection",
            material_ids=[mid],
            editions={mid: doc["version"]},
            source=source,
        )
        finish(api, base, tid)
        assert "Chosen sentence" in str(script.packets) and "OTHER-SECRET" not in str(
            script.packets
        )

        with closing(connect(tmp_path)) as db:
            pinned = tool_scope.pin(db, pid, tid, gate.model.route_id)
            refs = tool_scope.dependencies(db, tid)
            assert "passage:" + rows[0]["id"] in refs and rows[1]["id"] not in str(refs)
            tool_scope.require(db, pinned, "commit", refs)
            for action in ("external", "vision", "unknown"):
                with pytest.raises(Failure):
                    tool_scope.require(db, pinned, action, refs)


def test_check_recipient_after_plan_before_physical_send(tmp_path, monkeypatch):
    from study_route.agent.chat_model import ChatModelGateway

    pid, _, _ = setup_library(tmp_path)
    script = ModelScript(search)
    gate = counting_gateway(pid, [], script, {"local": 0})
    original = ChatModelGateway.decide

    def intervene(self, packet, **kwargs):
        if packet["facts"]["passages"]:
            with closing(connect(tmp_path)) as db, db:
                for value in (False, True):
                    current = tool_scope.status(db, pid, gate)
                    tool_scope.confirm(db, pid, gate, value, current["revision"])
        return original(self, packet, **kwargs)

    monkeypatch.setattr(ChatModelGateway, "decide", intervene)
    with loopback(tmp_path, gate) as api:
        base = f"/api/projects/{pid}"
        tid = submit(api, base, "blocked")
        assert finish(api, base, tid, "interrupted")["text"] is None
        assert script.stages == ["decide"] and "REV-TEXT" not in str(script.packets)
        with closing(connect(tmp_path)) as db:
            assert not any(ref.startswith("passage:") for ref in tool_scope.recorded_refs(db, tid))


def test_unmarked_web_derivative_cannot_omit_revoked_dependency(tmp_path):
    from test_chat_read_tools import request_tool
    from test_chat_tool_planning import HIT, WEB_PROMPT, WEB_QUERY, set_web

    pid, _, _ = setup(tmp_path, None)
    base = f"/api/projects/{pid}"
    script = ModelScript(
        lambda packet, _: (
            None
            if packet["tool_results"]
            else request_tool("search_web_summaries", query=WEB_QUERY)
        )
    )
    gate = counting_gateway(pid, [], script, {})
    with loopback(tmp_path, gate, web=lambda _: [HIT]) as api:
        set_web(api, True)
        tid = submit(api, base, "web", prompt=WEB_PROMPT)
        assert finish(api, base, tid)["external_sources"]
        set_web(api, False)
        set_web(api, True)
        assert finish(api, base, tid)["external_sources"]
        with closing(connect(tmp_path)) as db:
            pinned = tool_scope.pin(db, pid, tid, gate.model.route_id)
            with pytest.raises(Failure):
                tool_scope.require(db, pinned, "commit", ())


@pytest.mark.parametrize("protocol", [3, 4])
def test_missing_scope_cannot_expose_private_file_history(tmp_path, protocol):
    from chat_activity_client import chat_client
    from test_workspace_files import base, file_script, seed

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid)
    script = file_script(fid)
    with chat_client(tmp_path, url, script=script) as c:
        tid = submit(c, url, "read", session_id="s")
        answer = finish(c, url, tid)
        assert answer["text"] and not answer["sources"]
        (ref,) = answer["file_sources"]
        assert ref["file_id"] == fid and ref["path"] == "课堂/资料.md"
        history = url + "/chats/s"
        assert c.get(history).raise_for_status().json()["messages"][0]["file_sources"] == [ref]
        sent = len(script.requests)
        if protocol == 3:
            mark_historical(tmp_path, pid, counting_gateway(pid, [], script, {}), 3, tid)
            assert finish(c, url, tid)["file_sources"] == [ref]
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE runtime_chat_context SET context=json_remove(context,'$.tool_scope') WHERE turn_id=?",
                (tid,),
            )
        recipient = url + "/chat-recipient"
        grant = c.get(recipient).raise_for_status().json()
        assert grant["enabled"]
        c.put(recipient, json={"enabled": False, "revision": grant["revision"]}).raise_for_status()
        snap = finish(c, url, tid)
        saved = c.get(history).raise_for_status().json()["messages"][0]
        detail = c.get(url + "/activities/" + tid).raise_for_status().json()
        for response in (snap, saved, detail):
            assert all(
                secret not in str(response)
                for secret in (answer["text"], fid, ref["path"], ref["quote"])
            )
        assert snap["text"] is None and not snap["file_sources"]
        assert saved["text"] is None and not saved["file_sources"] and saved["notice"]
        assert len(script.requests) == sent


def test_malformed_or_downgraded_task_scope_is_unavailable(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    base = f"/api/projects/{pid}"
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [], script, {})
    with loopback(tmp_path, gate) as api:
        tid = submit(api, base, "private", session_id="s")
        initial = finish(api, base, tid)
        assert initial["text"] and not initial["sources"]
        with closing(connect(tmp_path)) as db:
            scope = json.loads(
                db.execute(
                    "SELECT context FROM runtime_chat_context WHERE turn_id=?", (tid,)
                ).fetchone()[0]
            )["tool_scope"]
        for bad in (
            {},
            [],
            123,
            "bad",
            None,
            scope | {"files": {"through": 42}},
            scope | {"private": "yes"},
        ):
            with closing(connect(tmp_path)) as db, db:
                db.execute(
                    "UPDATE runtime_chat_context SET context=json_set(context,'$.tool_scope',json(?)) WHERE turn_id=?",
                    (json.dumps(bad), tid),
                )
            assert finish(api, base, tid)["text"] is None
            assert (
                api.get(base + "/chats/s").raise_for_status().json()["messages"][0]["text"] is None
            )
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE runtime_chat_context SET context=json_remove(context,'$.tool_scope') WHERE turn_id=?",
                (tid,),
            )
            db.execute(
                "UPDATE runtime_gateway_scopes SET route_id=? WHERE turn_id=?",
                (gate.legacy_library_route, tid),
            )
            # A task cannot become a pre-grant turn by changing both route
            # and receipt, even if its scope has also been stripped.
            assert (
                db.execute(
                    "UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.tool_protocol',2) WHERE turn_id=? AND step='plan.0'",
                    (tid,),
                ).rowcount
                == 1
            )
        assert finish(api, base, tid)["text"] is None


def mark_historical(root, pid, gate, protocol, *tids):
    """Model the persisted route and pin of an earlier release in an offline DB."""
    from study_route.activities.chat_turn import tool_execution_route

    route = tool_execution_route(gate.model.route_id, protocol)
    with closing(connect(root)) as db, db:
        for tid in tids:
            ctx = json.loads(
                db.execute(
                    "SELECT context FROM runtime_chat_context WHERE turn_id=?", (tid,)
                ).fetchone()[0]
            )
            # There were no agent tasks or input nodes on either older release.
            db.execute("DELETE FROM agent_task_inputs WHERE turn_id=?", (tid,))
            db.execute("DELETE FROM agent_task_turns WHERE turn_id=?", (tid,))
            # The previous worker stamped each normalized plan with its own
            # tool protocol. A native receipt must not stand in for that proof.
            db.execute(
                """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.tool_protocol',?)
                        WHERE turn_id=? AND step GLOB 'plan.*' AND checkpoint IS NOT NULL""",
                (protocol, tid),
            )
            if protocol == 2:
                ctx.pop("tool_scope")
            else:
                ctx["tool_scope"]["route"] = route
            if ctx["library_pin"]:
                ctx["library_pin"]["route"] = route
            db.execute(
                "UPDATE runtime_chat_context SET context=? WHERE turn_id=?", (json.dumps(ctx), tid)
            )
            db.execute("UPDATE runtime_gateway_scopes SET route_id=? WHERE turn_id=?", (route, tid))
        db.execute("UPDATE library_model_routes SET route=? WHERE project_id=?", (route, pid))


@pytest.mark.parametrize("protocol", [2, 3])
def test_previous_protocol_locally_readable_but_not_sent(tmp_path, protocol):
    pid, _, _ = setup(tmp_path, None)
    base = f"/api/projects/{pid}"
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [], script, {})
    with loopback(tmp_path, gate) as api:
        tid = submit(api, base, "legacy", session_id="same", prompt="LEGACY-PRIVATE")
        text = finish(api, base, tid)["text"]
    mark_historical(tmp_path, pid, gate, protocol, tid)
    script.packets.clear()
    with loopback(tmp_path, gate) as api:
        assert finish(api, base, tid)["text"] == text
        later = submit(api, base, "new", session_id="same")
        finish(api, base, later)
        assert "LEGACY-PRIVATE" not in str(script.packets)


@pytest.mark.parametrize("protocol", [2, 3])
def test_changed_recipient_at_protocol_upgrade_suppresses_private_defaults(tmp_path, protocol):
    pid, _, doc = setup_library(tmp_path)
    script = ModelScript(search)
    gate = counting_gateway(pid, [], script, {"local": 0})
    base = f"/api/projects/{pid}"
    with loopback(tmp_path, gate) as api:
        tid = submit(api, base, "prior")
        assert doc.material_id in str(finish(api, base, tid))
    mark_historical(tmp_path, pid, gate, protocol, tid)
    script.packets.clear()
    changed = replace(gate, model=replace(gate.model, base_url="http://127.0.0.1:8008/v1"))
    with loopback(tmp_path, changed) as api:
        later = submit(api, base, "later")
        finish(api, base, later)
        assert not api.get(base + "/chat-recipient").json()["enabled"]
        assert "REV-TEXT" not in str(script.packets)


@pytest.mark.parametrize("protocol", [2, 3])
def test_same_recipient_upgrade_preserves_legacy_citation_only_for_local_reads(tmp_path, protocol):
    pid, lid, doc = setup_library(tmp_path)
    base = f"/api/projects/{pid}"
    script = ModelScript(search)
    gate = counting_gateway(pid, [], script, {"local": 0})
    with loopback(tmp_path, gate) as api:
        tid = submit(api, base, "old-source", session_id="s", prompt="LEGACY-MARKER")
        original = finish(api, base, tid)
        assert original["sources"][0]["material_id"] == doc.material_id
        sibling = submit(api, base, "other", session_id="other")
        finish(api, base, sibling)
    mark_historical(tmp_path, pid, gate, protocol, tid, sibling)
    script.packets.clear()
    with loopback(tmp_path, gate) as api:
        restored = finish(api, base, tid)
        assert restored["sources"] == original["sources"] and restored["text"] == original["text"]
        source = base + f"/materials/{doc.material_id}/versions/{doc.version}/units/1/view"
        api.get(source, params={"turn_id": tid}).raise_for_status()
        assert not script.packets
        with closing(connect(tmp_path)) as db:
            if protocol == 2:
                with pytest.raises(Failure):
                    tool_scope.pin(db, pid, tid, gate.model.route_id)
            else:
                assert (
                    tool_scope.pin(db, pid, tid, gate.model.route_id).route
                    == gate.history_routes[1]
                )
            from study_route.tools.searches import chat_tool_catalog

            current = replace(gate, tool_catalog=chat_tool_catalog(gate, None))
            for purpose in ("send", "resume", "publish"):
                with pytest.raises(Failure):
                    current.checked_sources(db, pid, tid, action=purpose)
        follow = submit(api, base, "fresh", session_id="s")
        finish(api, base, follow)
        assert "LEGACY-MARKER" not in str(script.packets)
        path = base + "/chat-library-selection/s"
        put_selection(api, path, json={"mode": "none", "library_ids": []}).raise_for_status()
        put_selection(api, path, json={"mode": "selected", "library_ids": [lid]}).raise_for_status()
        assert not finish(api, base, tid).get("text")
        assert api.get(source, params={"turn_id": tid}).status_code == 404
        assert finish(api, base, sibling)["sources"]
        settings = base + "/chat-recipient"
        for enabled in (False, True):
            rev = api.get(settings).json()["revision"]
            api.put(settings, json={"enabled": enabled, "revision": rev}).raise_for_status()
        assert not finish(api, base, sibling).get("text")


def test_recipient_pinned_before_first_chat_including_shared_preferences(tmp_path):
    from test_agent_memory import create
    from test_workspace_writes import upload

    a, _, b = setup(tmp_path, None)
    script = ModelScript(answer_plan)
    gate = replace(counting_gateway(a, [], script, {}), all_model_projects=True)
    base = f"/api/projects/{a}"
    with loopback(tmp_path, gate) as api:
        previous = api.get(base + "/chat-recipient").raise_for_status().json()
        assert previous["enabled"]
        create(api, a, "LOCAL-MARKER")
        create(api, a, "SHARED-MARKER", "personal")
        upload(api, a, "PRIVATE-FILE.md").raise_for_status()
        new = api.post("/api/projects", json={"title": "c", "goal": "c"}).json()["id"]
    with loopback(tmp_path, gate) as api:
        assert api.get(base + "/chat-recipient").json() == previous
    assert not script.packets
    changed = replace(gate, model=replace(gate.model, base_url="http://127.0.0.1:9999/v1"))
    with loopback(tmp_path, changed) as api:
        later = api.post("/api/projects", json={"title": "d", "goal": "d"}).json()["id"]
        for pid in (a, b, new, later):
            path = f"/api/projects/{pid}"
            script.packets.clear()
            finish(api, path, submit(api, path, "first", memory=True))
            assert script.packets and "MARKER" not in str(script.packets)
            assert all(not p.get("memories") and not p.get("goal") for p in script.packets)
            assert "list_files" not in str(script.packets)
            assert not api.get(path + "/chat-recipient").json()["enabled"]
        settings = base + "/chat-recipient"
        current = api.get(settings).json()
        api.put(
            settings, json={"enabled": True, "revision": current["revision"]}
        ).raise_for_status()
        finish(api, base, submit(api, base, "granted", memory=True))
        assert "LOCAL-MARKER" in str(script.packets) and "SHARED-MARKER" in str(script.packets)
        assert not api.get(f"/api/projects/{b}/chat-recipient").json()["enabled"]


@pytest.mark.parametrize("transition", ["different", "paused"])
def test_returning_recipient_does_not_restore_shared_defaults_via_new_project(tmp_path, transition):
    from test_agent_memory import create

    a, _, _ = setup(tmp_path, None)
    script = ModelScript(answer_plan)
    original = replace(counting_gateway(a, [], script, {}), all_model_projects=True)
    with loopback(tmp_path, original) as api:
        create(api, a, "PRIVATE-FIRST", "personal")
    changed = replace(
        original,
        model=replace(original.model, base_url="http://127.0.0.1:9001/v1")
        if transition == "different"
        else replace(original.model, enabled=False),
    )
    with loopback(tmp_path, changed) as api:
        url = f"/api/projects/{a}/chat-recipient"
        state = api.get(url).json()
        assert not state["enabled"]
        if transition == "different":
            api.put(url, json={"enabled": True, "revision": state["revision"]}).raise_for_status()
            create(api, a, "PRIVATE-SECOND", "personal")
    with loopback(tmp_path, original) as api:
        pid = api.post("/api/projects", json={"title": "new", "goal": "goal"}).json()["id"]
        path = f"/api/projects/{pid}"
        finish(api, path, submit(api, path, "fresh", memory=True))
        assert script.packets and "PRIVATE-" not in str(script.packets)
        assert not api.get(path + "/chat-recipient").json()["enabled"]
