"""Committed results, retained evidence and live authority on the real activity route."""

import json
from contextlib import closing

import pytest
from test_activity_runs import observed, submit
from test_chat_read_tools import request_tool
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_runtime_kernel import observed as runtime_observed
from test_task_commands import issue
from test_tool_effects import choice
from test_workspace_files import base, endpoint, item, seed, set_access
from test_workspace_writes import NAME, interrupt, plans, routine, write

from study_route.db import connect
from study_route.runtime import task_commands, tasks
from study_route.workspace_files import writes

PATH = "进度.md"
BEFORE = "复习数组\n"
MORE = "复习链表\n"


@pytest.mark.parametrize("via", ["read", "list", "search-read", "direct"])
def test_append_visible_once(tmp_path, via):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, PATH, BEFORE)
    read = request_tool("read_file", file_id=fid, version=1)
    actions = {
        "read": [read],
        "list": [request_tool("list_files")],
        "search-read": [request_tool("search_files", query="数组"), read],
        "direct": [],
    }[via]
    script = plans(*actions, write("append", PATH, MORE))
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("append", "追加到" + PATH))
        (receipt,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert (receipt["file_id"], receipt["version"]) == (fid, 2)
        assert c.get(item(pid, fid, 2)).raise_for_status().text == BEFORE + MORE
        later = script.packets[len(actions) + 1 :]
        assert later and "复习数组" not in str(later) and fid not in str(later)
        with closing(connect(tmp_path)) as db:
            (intent,) = db.execute("SELECT * FROM workspace_file_intents WHERE state='applied'")
            assert intent["previous"] == f"{fid}:1"
            from study_route.activities import effect_visibility

            view = effect_visibility.project(db, pid, intent["turn_id"], receipt["effect_id"])
            assert view["applied"] and view["visible"] and view["can_open"]
            assert view["version"] == 2
            if via != "direct":
                assert any(
                    f"file:{fid}:1" in json.loads(row[0])
                    for row in db.execute("SELECT refs FROM chat_model_inputs")
                )


@pytest.mark.parametrize("revoke", ["sibling", "access", "replacement", "same-bytes"])
def test_sibling_revoked_in_same_listing(tmp_path, monkeypatch, revoke):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, PATH, BEFORE)
    sibling = seed(tmp_path, pid, "同目录.md", "其他")
    script = plans(
        request_tool("list_files"),
        request_tool("read_file", file_id=fid, version=1),
        write("append", PATH, MORE),
    )
    after_commit = writes.after_commit

    def revoke_after(open_db, eid):
        after_commit(open_db, eid)
        if revoke == "access":
            set_access(c, pid, False)
            set_access(c, pid, True)
        elif revoke == "same-bytes":
            current = tmp_path / "workspace-files" / pid / (fid + ".2")
            substitute = current.with_suffix(".later")
            substitute.write_bytes(current.read_bytes())
            substitute.replace(current)
        elif revoke == "replacement":
            seed(tmp_path, pid, PATH, BEFORE + MORE, version=3, file_id=fid)
        else:
            with closing(open_db()) as db, db:
                db.execute("DELETE FROM workspace_files WHERE file_id=?", (sibling,))

    monkeypatch.setattr(writes, "after_commit", revoke_after)
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("append", "追加到" + PATH))
        page = observed(c, run, "failed")
        assert page["reason"] == "scope_changed"
        assert len(script.packets) == 3 and sibling in str(script.packets[2])
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["applied"] and receipt["version"] == 2
        assert not receipt["visible"] and not receipt["can_open"]
        assert PATH not in str(receipt) and "同目录" not in str(receipt)


@pytest.mark.parametrize("operation", ["delete", "save_as"])
def test_delete_and_save_as(tmp_path, operation):
    pid, _, _ = setup(tmp_path, None)
    original = seed(tmp_path, pid, "晨读.md", BEFORE)
    final = seed(tmp_path, pid, "终稿.md", "保留")
    delete = operation == "delete"
    action = write("delete", "晨读.md", "") if delete else write(path="晨读.md")
    script = plans(request_tool("list_files"), action)
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("files", ("删除文件" if delete else "新建") + "晨读.md"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        cmd = choice(card, "approve" if delete else "save_as")
        c.post(run + "/tool-response", json=cmd).raise_for_status()
        (result,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert result["applied"] and result["visible"] and result["can_open"] != delete
        assert c.get(item(pid, final)).text == "保留"
        if delete:
            assert original not in str(script.packets[2:])
            assert c.get(item(pid, original)).status_code == 404
        else:
            assert result["target"] == "晨读-2.md"
            assert c.get(item(pid, original)).text == BEFORE
            assert c.get(item(pid, result["file_id"])).text == "新内容"
            assert len(c.get(endpoint(pid)).json()["files"]) == 3


@pytest.mark.parametrize("point", ["intent", "receipt"])
def test_concurrent_edit_or_lost_response(tmp_path, monkeypatch, point):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, BEFORE)
    script = plans(request_tool("read_file", file_id=fid, version=1), write("append", NAME, MORE))
    run = interrupt(tmp_path, pid, script, point, monkeypatch, prompt="追加到")
    if point == "intent":
        seed(tmp_path, pid, NAME, "外部修改", file_id=fid, version=2)
    with routine(tmp_path, pid, script) as c:
        route = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        runtime_observed(c, route, "completed" if point == "receipt" else "reconciliation_required")
        assert c.get(item(pid, fid, 2)).text == (
            BEFORE + MORE if point == "receipt" else "外部修改"
        )
        assert "复习数组" not in str(script.packets[2:])
        with closing(connect(tmp_path)) as db:
            (intent,) = db.execute("SELECT * FROM workspace_file_intents")
            assert intent["state"] == (
                "applied" if point == "receipt" else "reconciliation_required"
            )
            from study_route.activities import effect_visibility

            result = effect_visibility.project(db, pid, intent["turn_id"], intent["effect_id"])
            assert result["applied"] == (point == "receipt")


def test_reply_failed_after_edit(tmp_path):
    pid, _, other = setup(tmp_path, None)
    fid = seed(tmp_path, pid, PATH, BEFORE)
    script = plans(
        request_tool("read_file", file_id=fid, version=1),
        write("append", PATH, MORE),
        answer=lambda _: {"malformed": True},
    )
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("reply", "追加到" + PATH))
        page = observed(c, run, "failed")
        assert script.stages[-1] == "answer" and page["reason"] != "scope_changed"
        (result,) = page["chat_runtime"]["effects"]
        assert result["applied"] and result["visible"] and result["can_open"]
        assert PATH in result["summary"] and "2" in result["summary"]
        from study_route.activities import effect_visibility, tool_scope

        with closing(connect(tmp_path)) as db:
            tid = page["run_id"]
            assert not effect_visibility.project(db, other, tid, result["effect_id"])["applied"]
            old = (f"file:{fid}:1", f"slice:{fid}:1:0:3", "file_access")
            assert tool_scope.active_refs(db, "another-task", old) == old
            assert tool_scope.active_refs(db, tid, old) == ("file_access",)


@pytest.mark.parametrize("kind", ["amend", "cancel"])
def test_task_command_releases_only_invalidated_stage(tmp_path, monkeypatch, kind):
    from test_task_queue import worker

    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    interrupt(tmp_path, pid, script, "intent", monkeypatch)
    service = worker(tmp_path, pid)
    service.after_stop = writes.after_stop
    with service._write() as db:
        (tid, eid) = db.execute("SELECT turn_id,effect_id FROM workspace_file_intents").fetchone()
        tasks.admit(db, pid, "one", "first", tid, {"prompt": "保存为" + NAME})
        task_commands.pin(db, tid)
    stage = tmp_path / "workspace-files" / pid / (eid + ".0")
    assert stage.exists()
    issue(service, pid, tid, kind, **({"text": "只读"} if kind == "amend" else {}))
    assert not stage.exists()
    with closing(service.open_db()) as db:
        assert writes._find(db, eid).state == "discarded"


def test_retired_question_does_not_return_in_later_history(tmp_path):
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, PATH, "OLD-SENSITIVE")
    question = ask()
    question["arguments"]["questions"][0]["text"] = "采用 OLD-SENSITIVE 吗？"
    script = plans(
        request_tool("read_file", file_id=fid, version=1), question, write("append", PATH, MORE)
    )
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("ask", "追加到" + PATH))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=reply(card)).raise_for_status()
        observed(c, run, "completed")
        assert "OLD-SENSITIVE" in str(script.packets[2])
        assert "OLD-SENSITIVE" not in str(script.packets[3:])
        script._plan = plans()._plan
        script.packets.clear()
        observed(c, submit(c, base(pid), spec("follow", "继续")), "completed")
        assert "OLD-SENSITIVE" not in str(script.packets)
        assert script.packets[0]["history"][-1]["prompt"] == "追加到" + PATH
        assert script.packets[0]["history"][-1]["reply"] == "离线固定回答。"


@pytest.mark.parametrize("state", ["applied", "reconciliation_required"])
def test_task_cancel_preserves_committed_and_uncertain_objects(tmp_path, monkeypatch, state):
    from test_task_queue import worker

    pid, _, _ = setup(tmp_path, None)
    point = "receipt" if state == "applied" else "intent"
    interrupt(tmp_path, pid, plans(write()), point, monkeypatch)
    service = worker(tmp_path, pid)
    service.after_stop = writes.after_stop
    with service._write() as db:
        tid, eid = db.execute("SELECT turn_id,effect_id FROM workspace_file_intents").fetchone()
        tasks.admit(db, pid, "one", "first", tid, {"prompt": "保存为" + NAME})
        task_commands.pin(db, tid)
        if point == "intent":
            db.execute("UPDATE workspace_file_intents SET state='reconciliation_required'")
    (obj,) = (tmp_path / "workspace-files" / pid).iterdir()
    issue(service, pid, tid, "cancel")
    assert obj.read_text() == "新内容"
    with closing(service.open_db()) as db:
        assert writes._find(db, eid).state == state


def test_other_session_cannot_retire_a_prior_turns_citations(tmp_path):
    from test_workspace_files import file_script

    from study_route.activities import tool_scope
    from study_route.runtime.gateway import Failure
    from study_route.workspace_files import store

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid)
    with routine(tmp_path, pid, file_script(fid)) as c:
        first = submit(c, base(pid), spec("read", "读取资料", session_id="reader"))
        tid = observed(c, first, "completed")["run_id"]
    with routine(tmp_path, pid, plans(write("append", "课堂/资料.md", MORE))) as c:
        second = submit(c, base(pid), spec("edit", "追加到课堂/资料.md", session_id="writer"))
        observed(c, second, "completed")
        with closing(connect(tmp_path)) as db:
            refs = tool_scope.dependencies(db, tid)
            assert f"file:{fid}:1" in refs and f"slice:{fid}:1:4:3" in refs
            with pytest.raises(Failure, match="scope_changed"):
                store.check_refs(db, tool_scope.stored_scope(db, tid), refs)


def test_overwrite_retires_directory_query_but_keeps_authorized_entries(tmp_path):
    from test_library_revocation import setup_library

    pid, _, doc = setup_library(tmp_path)
    fid = seed(tmp_path, pid, PATH, "OLD-SENSITIVE")
    script = plans(
        request_tool("read_file", file_id=fid, version=1),
        request_tool("kb_files") | {"arguments": {"name": "OLD-SENSITIVE"}},
        request_tool("kb_files"),
        write("overwrite", PATH, MORE),
    )
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("directory", "修改" + PATH))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        before = script.packets[-1]["tool_results"]
        assert before[1]["data"]["name"] == "OLD-SENSITIVE" and before[1]["data"]["files"] == []
        assert before[2]["data"]["files"][0]["id"] == doc.material_id
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(c, run, "completed")
        assert c.get(item(pid, fid, 2)).text == MORE
        assert script.stages[4:] == ["plan", "answer"]
        for packet in script.packets[4:]:
            assert "OLD-SENSITIVE" not in str(packet)
            entry = packet["tool_results"][2]["data"]["files"][0]
            assert (entry["id"], entry["name"]) == (doc.material_id, "private33.txt")
        with closing(connect(tmp_path)) as db:
            refs = db.execute(
                "SELECT refs FROM chat_model_inputs WHERE turn_id=? AND step='answer'",
                (page["run_id"],),
            ).fetchone()
            assert "material:" + doc.material_id in json.loads(refs[0])
