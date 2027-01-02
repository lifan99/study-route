"""File tools in ordinary chat. Only synthetic data and a fixed HTTP model."""

import json
import os
from contextlib import closing
from uuid import uuid4

import pytest
from chat_activity_client import chat_client
from library_fixture import put_selection
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript, answer_plan, setup
from test_source_library_workflow import finish, submit

from study_route.activities import tool_scope
from study_route.db import connect
from study_route.workspace_files import paths, store

TEXT = "第一段\n第二段SECRET"


def seed(root, pid, name="课堂/资料.md", text=TEXT, *, version=1, file_id=None, origins=()):
    fid = file_id or uuid4().hex
    with closing(connect(root)) as db, db:
        with paths.directory(db, pid, create=True) as folder:
            obj = paths.object_name(fid, version)
            with os.fdopen(
                os.open(obj, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder), "wb"
            ) as stream:
                stream.write(text.encode())
        store.register(
            db,
            pid,
            fid,
            version,
            name,
            text.encode(),
            origins={tid: tool_scope.dependencies(db, tid) for tid in origins},
        )
    return fid


def base(pid):
    return f"/api/projects/{pid}"


def endpoint(pid):
    return base(pid) + "/workspace-files"


def item(pid, fid, version=1):
    return endpoint(pid) + f"/{fid}/versions/{version}"


def set_access(c, pid, flag):
    url = endpoint(pid)
    revision = c.get(url).raise_for_status().json()["revision"]
    return (
        c.put(url + "/access", json={"enabled": flag, "revision": revision})
        .raise_for_status()
        .json()
    )


@pytest.mark.parametrize(
    "name",
    [
        "../secret.md",
        "/f.md",
        "a/../f.md",
        "a//f.md",
        "./file.md",
        "a\\b.txt",
        "C:/file.txt",
        "../n.txt",
        "bad.pdf",
        "file.md:abc.txt",
        "hidden\u202efile.md",
        "f.md ",
        "x\n.txt",
        "link.exe",
        "a/.",
    ],
)
def test_reject_ambiguous_paths(name):
    with pytest.raises(ValueError):
        paths.relative(name)


@pytest.mark.parametrize("name", ["a/中文.txt", "quiz.json", "log.CSV", "chapter/a.md"])
def test_managed_formats(name):
    assert paths.relative(name) == name


def test_workspace_filtered_before_paging(tmp_path):
    pid, _, other = setup(tmp_path, None)
    other_id = seed(tmp_path, other, text="OTHER-SECRET")
    for n in range(10):
        seed(tmp_path, pid, f"课堂/{n:02d}.txt", str(n))
    own = seed(tmp_path, pid)
    script = ModelScript(answer_plan)
    with chat_client(tmp_path, base(pid), script=script) as c:
        url = endpoint(pid)
        first = c.get(url, params={"folder": "课堂"}).raise_for_status().json()
        assert len(first["files"]) == 8 and first["next_cursor"]
        args = {"cursor": first["next_cursor"], "folder": "课堂"}
        second = c.get(url, params=args).raise_for_status().json()
        assert len(second["files"]) == 3 and second["files"][-1]["file_id"] == own
        assert not second["next_cursor"]
        assert c.get(endpoint(other), params=args).status_code == 422
        assert c.get(url, params=args | {"folder": "other"}).status_code == 422
        assert c.get(url, params={"folder": "../"}).status_code == 422
        assert c.get(item(pid, other_id)).status_code == 404
        assert c.get(item(other, own)).status_code == 404
        assert c.get(item(pid, own, 2)).status_code == 404
        assert c.get(item(pid, own)).raise_for_status().text == TEXT
        download = c.get(item(pid, own) + "?download=true").raise_for_status()
        assert (
            download.content == TEXT.encode()
            and "attachment" in download.headers["content-disposition"]
        )
        assert "text/plain" in download.headers["content-type"]
        assert not set_access(c, pid, False)["enabled"]
        assert (
            c.put(
                url + "/access", json={"enabled": True, "revision": first["revision"]}
            ).status_code
            == 409
        )
        assert c.get(item(pid, own)).text == TEXT
        tid = submit(c, base(pid), "chat-no-files")
        finish(c, base(pid), tid)
        assert not {"list_files", "read_file", "search_files"} & {
            t["name"] for t in script.packets[0]["tools"]
        }
        assert all(term not in str(script.packets) for term in ("SECRET", own, other_id, "课堂"))


@pytest.mark.parametrize(
    "case", ["symlink", "hardlink", "parent", "directory", "replaced", "changed", "fifo"]
)
def test_reject_path_escape_and_stale_reference(tmp_path, case, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid)
    folder = tmp_path / "workspace-files" / pid
    obj = folder / paths.object_name(fid, 1)
    outside = tmp_path / "outside"
    outside.write_text(TEXT)
    if case == "parent":
        other = tmp_path / "renamed"
        folder.rename(other)
        folder.symlink_to(other, target_is_directory=True)
    elif case == "replaced":
        read = os.read

        def replace_during_read(fd, limit):
            block = read(fd, limit)
            if block == TEXT.encode():
                outside.replace(obj)
            return block

        monkeypatch.setattr(paths.os, "read", replace_during_read)
    else:
        obj.unlink()
        if case == "symlink":
            obj.symlink_to(outside)
        if case == "hardlink":
            obj.hardlink_to(outside)
        if case == "directory":
            obj.mkdir()
        if case == "changed":
            obj.write_text("private outsider")
        if case == "fifo":
            os.mkfifo(obj)
    with chat_client(tmp_path, base(pid)) as c:
        response = c.get(item(pid, fid))
        assert response.status_code == 404
        assert not any(s in response.text for s in ("SECRET", "private outsider", str(tmp_path)))


def file_script(fid, *, bad=None):
    def next_step(p, script):
        steps = p["tool_results"]
        if not steps:
            return request_tool("list_files", folder="课堂")
        if len(steps) == 1:
            return request_tool("search_files", query="SECRET")
        if len(steps) == 2:
            return request_tool("read_file", file_id=fid, version=1, offset=4, limit=3)
        return answer_plan(p, script)

    def answer(p):
        citation = {"file_id": fid, "version": 1, "offset": 4, "quote": "第二段"}
        return {"text": "工作区文件提到第二段。", "citations": [citation | (bad or {})]}

    return ModelScript(next_step, answer=answer)


def test_file_evidence_and_revocation(tmp_path):
    pid, _, other = setup(tmp_path, None)
    foreign = seed(tmp_path, other, text="FOREIGN-SECRET")
    fid = seed(tmp_path, pid)
    script = file_script(fid)
    with chat_client(tmp_path, base(pid), script=script) as c:
        tid = submit(c, base(pid), "read", session_id="s")
        result = finish(c, base(pid), tid)
        assert script.stages == ["decide"] * 4 + ["verify"]
        assert "file_id" in script.systems[-1]
        directory, search, part = [row["data"] for row in script.packets[-1]["tool_results"]]
        assert directory["files"][0]["file_id"] == fid
        assert [row["file_id"] for row in search["files"]] == [fid] and search["files"][0][
            "offset"
        ] == 7
        assert part["text"] == "第二段" and part["next_offset"] == 7
        assert all(
            secret not in str(script.packets)
            for secret in (foreign, "FOREIGN", str(tmp_path), "第一段")
        )
        (ref,) = result["file_sources"]
        assert ref == dict(
            file_id=fid, path="课堂/资料.md", version=1, offset=4, quote="第二段", citation_index=0
        )
        history = base(pid) + "/chats/s"
        assert c.get(history).json()["messages"][0]["file_sources"] == [ref]
        set_access(c, pid, False)
        set_access(c, pid, True)
        assert not c.get(history).json()["messages"][0]["file_sources"]
        assert not finish(c, base(pid), tid).get("text")
        script.packets.clear()
        script._plan = answer_plan
        script._answer = lambda _: {"text": "已完成。", "citations": []}
        follow = submit(c, base(pid), "after", session_id="s")
        finish(c, base(pid), follow)
        assert "第二段" not in str(script.packets)
        assert c.get(item(pid, fid)).text == TEXT


@pytest.mark.parametrize(
    "wrong",
    [
        {"offset": 0, "quote": "第一段"},
        {"offset": 7, "quote": "SECRET"},
        {"version": 2},
        {"file_id": "0" * 32},
        {"offset": 3},
    ],
)
def test_only_visible_slice_can_support_a_quote(tmp_path, wrong):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid)
    script = file_script(fid, bad=wrong)
    with chat_client(tmp_path, base(pid), script=script) as c:
        result = finish(c, base(pid), submit(c, base(pid), "bad"))
        assert not result["file_sources"] and not result.get("sources")
        assert "第二段" not in result["text"]
        assert "verify" not in script.stages


def test_new_version_not_granted_in_old_turn(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid)

    def next_step(p, s):
        if not p["tool_results"]:
            seed(tmp_path, pid, text="NEW", file_id=fid, version=2)
            return request_tool("list_files")
        return answer_plan(p, s)

    script = ModelScript(next_step)
    with chat_client(tmp_path, base(pid), script=script) as c:
        finish(c, base(pid), submit(c, base(pid), "switch"))
        assert not script.packets[-1]["tool_results"][0]["data"]["files"]
        assert c.get(item(pid, fid)).status_code == 404
        assert c.get(item(pid, fid, 2)).text == "NEW"


def test_derived_file_loses_agent_access_but_not_local_copy(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid)
    script = file_script(fid)
    with chat_client(tmp_path, base(pid), script=script) as c:
        tid = submit(c, base(pid), "read")
        assert finish(c, base(pid), tid)["file_sources"]
        derived = seed(tmp_path, pid, name="derived.txt", text="sensitive", origins=(tid,))
        seed(tmp_path, pid, file_id=fid, version=2, text="changed")
        script.packets.clear()
        script._plan = lambda p, s: (
            answer_plan(p, s) if p["tool_results"] else request_tool("list_files")
        )
        script._answer = lambda _: {"text": "已完成。", "citations": []}
        finish(c, base(pid), submit(c, base(pid), "inspect"))
        assert "derived.txt" not in json.dumps(script.packets)
        assert c.get(item(pid, derived)).text == "sensitive"
        assert not finish(c, base(pid), tid).get("text")


def test_public_demo_cannot_see_or_change_managed_root(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid)
    monkeypatch.setenv("STUDYROUTE_SHARED_DEMO", "1")
    with chat_client(tmp_path, base(pid)) as c:
        assert c.get(item(pid, fid)).status_code == 404
        project = c.get("/api/projects").json()[0]["id"]
        assert c.get(endpoint(project)).json()["files"] == []
        assert (
            c.put(endpoint(project) + "/access", json={"enabled": True, "revision": 0}).status_code
            == 403
        )


def test_closed_library_never_leaks_through_another_sessions_file(tmp_path):
    from test_library_revocation import search, setup_library

    pid, lid, _ = setup_library(tmp_path)
    script = ModelScript(search)
    with chat_client(tmp_path, base(pid), script=script) as c:
        tid = submit(c, base(pid), "book", session_id="allowed")
        assert finish(c, base(pid), tid)["sources"]
        fid = seed(tmp_path, pid, name="PRIVATE-DERIVATIVE.txt", text="REV-TEXT", origins=(tid,))
        script._plan = lambda p, s: (
            answer_plan(p, s) if p["tool_results"] else request_tool("list_files")
        )
        script.packets.clear()
        finish(c, base(pid), submit(c, base(pid), "valid", session_id="allowed"))
        assert fid in str(script.packets)
        script.packets.clear()
        put_selection(
            c,
            base(pid) + "/chat-library-selection/closed",
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()
        finish(c, base(pid), submit(c, base(pid), "limited", session_id="closed"))
        assert all(
            word not in str(script.packets) for word in [fid, "PRIVATE-DERIVATIVE", lid, "REV-TEXT"]
        )
        assert c.get(item(pid, fid)).text == "REV-TEXT"


def test_read_cursor_tracks_visible_escaped_text(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    text = "\x01" * 1550 + "end"
    fid = seed(tmp_path, pid, text=text)

    def plan(p, s):
        if not p["tool_results"]:
            return request_tool("read_file", file_id=fid, version=1)
        return answer_plan(p, s)

    script = ModelScript(plan)
    with chat_client(tmp_path, base(pid), script=script) as c:
        finish(c, base(pid), submit(c, base(pid), "escaped"))
        data = script.packets[1]["tool_results"][0]["data"]
        assert data["text"] and data["next_offset"] == len(data["text"]) < len(text)


@pytest.mark.parametrize(
    "claim",
    ["工作区文件提到第二段。", "文件里写着第二段。", "According to the workspace file, second."],
)
def test_read_metadata_never_claims_body(tmp_path, claim):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    script = ModelScript(
        lambda p, s: answer_plan(p, s) if p["tool_results"] else request_tool("list_files"),
        answer=lambda p: dict(text=claim, citations=[]),
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        view = finish(c, base(pid), submit(c, base(pid), "names"))
        assert claim not in view["text"]


def test_unsupported_platform_keeps_chat_available(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    monkeypatch.setattr(paths, "AVAILABLE", False)
    script = ModelScript(answer_plan)
    with chat_client(tmp_path, base(pid), script=script) as c:
        cfg = c.get(endpoint(pid)).raise_for_status().json()
        assert not cfg["available"] and cfg["notice"]
        finish(c, base(pid), submit(c, base(pid), "portable"))
        assert not {"read_file", "list_files", "search_files"} & {
            t["name"] for t in script.packets[0]["tools"]
        }


def test_private_entries_filtered_before_model_search_cursor(tmp_path):
    from test_library_revocation import search, setup_library

    pid, _, _ = setup_library(tmp_path)
    script = ModelScript(search)
    with chat_client(tmp_path, base(pid), script=script) as c:
        tid = submit(c, base(pid), "input", session_id="book")
        assert finish(c, base(pid), tid)["sources"]
        secret = seed(tmp_path, pid, name="00-hidden.txt", text="目标", origins=(tid,))
        allowed = [seed(tmp_path, pid, name=f"01-{n}.txt", text="目标") for n in range(9)]
        put_selection(
            c,
            base(pid) + "/chat-library-selection/hidden",
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()

        def page(packet, s):
            results = packet["tool_results"]
            if not results:
                return request_tool("search_files", query="目标")
            if len(results) == 1:
                return request_tool(
                    "search_files", query="目标", cursor=results[0]["data"]["next_cursor"]
                )
            return answer_plan(packet, s)

        script._plan = page
        script.packets.clear()
        finish(c, base(pid), submit(c, base(pid), "discover", session_id="hidden"))
        first, last = script.packets[-1]["tool_results"]
        assert [x["file_id"] for x in first["data"]["files"]] == allowed[:8]
        assert [x["file_id"] for x in last["data"]["files"]] == allowed[8:]
        assert not last["data"]["next_cursor"] and secret not in str(script.packets)
        assert "00-hidden.txt" not in str(script.packets)


def test_file_access_changed_during_a_model_call_prevents_read(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid)

    def revoke(packet, s):
        with closing(connect(tmp_path)) as db, db:
            store.set_access(db, pid, False, 0)
            store.set_access(db, pid, True, 1)
        return request_tool("read_file", file_id=fid, version=1)

    script = ModelScript(revoke)
    with chat_client(tmp_path, base(pid), script=script) as c:
        tid = submit(c, base(pid), "late")
        finish(c, base(pid), tid, "interrupted")
        with closing(connect(tmp_path)) as db:
            task = db.execute(
                "select active,pause_reason from agent_tasks where current_turn_id=?", (tid,)
            ).fetchone()
            assert tuple(task) == (0, "authorization")
            assert [
                row[0]
                for row in db.execute("select step from runtime_calls where turn_id=?", (tid,))
            ] == ["plan.0"]
        assert script.stages == ["decide"]
        assert "SECRET" not in str(script.packets)


@pytest.mark.parametrize("raw", [b"\xff", b"a\0", b"x" * (1024 * 1024 + 1)])
def test_unsupported_content_is_rejected(raw):
    with pytest.raises(ValueError):
        paths.decode(raw)


def test_history_with_missing_file_grant_stays_readable_without_new_permissions(tmp_path):
    from study_route.runtime.gateway import Failure

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid)
    with chat_client(tmp_path, base(pid), script=ModelScript(answer_plan)) as c:
        tid = submit(c, base(pid), "before-files")
        before = finish(c, base(pid), tid)
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                """UPDATE runtime_chat_context SET context=json_remove(context,
                '$.tool_scope.files','$.tool_scope.private_inputs') WHERE turn_id=?""",
                (tid,),
            )
        assert before["text"] and finish(c, base(pid), tid) == before
        with closing(connect(tmp_path)) as db:
            row = db.execute(
                "SELECT json_extract(context,'$.tool_scope') FROM runtime_chat_context WHERE turn_id=?",
                (tid,),
            ).fetchone()
            scope = tool_scope.ToolScope(**json.loads(row[0]))
            assert scope.files is None and not scope.private_inputs
            with pytest.raises(Failure, match="scope_changed"):
                store.list_files(db, scope)


def test_shared_file_ancestors_checked_once_per_validation(tmp_path, monkeypatch):
    from study_route.runtime.gateway import Failure

    pid, _, _ = setup(tmp_path, None)
    script = ModelScript(
        lambda p, s: answer_plan(p, s) if p["tool_results"] else request_tool("list_files")
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        fids = [seed(tmp_path, pid, "0.txt")]
        for i in range(1, 7):
            tid = submit(c, base(pid), f"round-{i}")
            finish(c, base(pid), tid)
            if i < 6:
                fids.append(seed(tmp_path, pid, f"{i}.txt", origins=(tid,)))
        opened = []
        read = store._read

        def counted(db, row):
            opened.append(row["file_id"])
            return read(db, row)

        monkeypatch.setattr(store, "_read", counted)
        with closing(connect(tmp_path)) as db, db:
            row = db.execute(
                "SELECT json_extract(context,'$.tool_scope') FROM runtime_chat_context WHERE turn_id=?",
                (tid,),
            ).fetchone()
            scope = tool_scope.ToolScope(**json.loads(row[0]))
            refs = tool_scope.dependencies(db, tid)
            assert len([r for r in refs if r.startswith("file:")]) == len(fids)
            store.check_refs(db, scope, refs)
            assert sorted(opened) == sorted(fids)
            opened.clear()
            assert [f.file_id for f in store.list_files(db, scope).files] == fids
            assert sorted(opened) == sorted(fids)
            db.execute(
                "UPDATE workspace_files SET origins=? WHERE file_id=?",
                (json.dumps({tid: [f"file:{fids[-1]}:1"]}), fids[0]),
            )
            with pytest.raises(Failure, match="scope_changed"):
                store.check_refs(db, scope, refs)
            assert not store.list_files(db, scope).files


@pytest.mark.parametrize("kind", ["attachment", "import"])
def test_derived_files_require_the_selected_private_input_and_live_grant(tmp_path, kind):
    from test_activity_runs import observed
    from test_tool_waits import ask, reply
    from test_workspace_writes import plans

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)

    def select(c, sid, key):
        if kind == "attachment":
            row = (
                c.post(
                    url + "/attachments",
                    params={"session_id": sid},
                    files={"file": ("source.txt", key.encode())},
                )
                .raise_for_status()
                .json()
            )
            return {"attachment_ids": [row["id"]]}
        row = (
            c.post(url + "/organizer/imports", json={"source": "private", "text": key})
            .raise_for_status()
            .json()
        )
        return {"import_id": row["id"]}

    script = plans(request_tool("list_files"))
    options = dict(script=script)
    with chat_client(tmp_path, url, private=True, **options) as c:
        source = select(c, "source", "PRIVATE-INPUT")
        other = select(c, "other", "OTHER-INPUT")
        origin = submit(c, url, "source", **source)
        finish(c, url, origin)
        assert "PRIVATE-INPUT" in str(script.packets)
        a = seed(tmp_path, pid, "DERIVED.md", "LOCAL", origins=(origin,))
        script.packets.clear()
        second = submit(c, url, "again", session_id="source", **source)
        finish(c, url, second)
        assert a in str(script.packets)
        b = seed(tmp_path, pid, "CHAINED.md", "LOCAL", origins=(second,))
        for sid, extra in (("empty", {}), ("other", other)):
            script.packets.clear()
            finish(c, url, submit(c, url, sid, **extra))
            assert script.packets
            assert all(x not in str(script.packets) for x in (a, b, "DERIVED", "CHAINED"))

    wait = plans(request_tool("read_file", file_id=b, version=1), ask())
    with chat_client(tmp_path, url, private=True, script=wait) as c:
        tid = submit(c, url, "waiting", session_id="source", **source)
        run = url + "/runs/activity/" + tid
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert "LOCAL" in str(wait.packets)
    wait.packets.clear()
    with chat_client(tmp_path, url, private=False, script=wait) as c:
        assert "pending" not in c.get(run).json()["chat_runtime"]
        assert c.post(run + "/tool-response", json=reply(card)).status_code == 409
        assert not wait.packets
        assert c.get(item(pid, b)).text == "LOCAL"
        with closing(connect(tmp_path)) as db:
            from study_route.runtime.gateway import Failure

            route = db.execute(
                "SELECT context FROM runtime_chat_context WHERE turn_id=?", (tid,)
            ).fetchone()
            scope = tool_scope.ToolScope(**json.loads(route[0])["tool_scope"])
            with pytest.raises(Failure):
                tool_scope.require(db, scope, "resume", ())
    with chat_client(tmp_path, url, private=True, script=wait) as c:
        assert c.post(run + "/tool-response", json=reply(card)).status_code == 409
        assert not wait.packets
