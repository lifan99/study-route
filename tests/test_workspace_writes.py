"""Isolated chat, actual immutable objects and simulated worker interruptions."""

import json
from contextlib import closing, contextmanager

import pytest
from chat_activity_client import chat_client
from test_activity_runs import observed, submit
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript, answer_plan, setup
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_mixed_evidence import QUOTE, SUMMARY, history
from test_public_search import PROMPT, mode, web
from test_runtime_kernel import observed as runtime_observed
from test_tool_effects import choice
from test_web_fetch import Fake, page
from test_workspace_files import base, endpoint, item, seed, set_access

from study_route.db import connect
from study_route.materials import editions
from study_route.runtime import effects, gateway, worker
from study_route.workspace_files import paths, store, writes

NAME = "笔记/结果.md"


def write(operation="create", path=NAME, content="新内容", citations=None):
    return request_tool(
        "write_file", path=path, operation=operation, content=content, citations=citations or []
    )


def plans(*actions, answer=None):
    return ModelScript(
        lambda p, s: (
            actions[len(p["tool_results"])]
            if len(p["tool_results"]) < len(actions)
            else answer_plan(p, s)
        ),
        answer=answer,
    )


def upload(c, pid, name=NAME, raw=b"local"):
    return c.post(endpoint(pid), files={"file": ("test.txt", raw)}, data={"path": name})


def routine(root, pid, script):
    return chat_client(root, base(pid), script=script, chat_tool_protocol=3)


def get_effect(c, run, state="completed"):
    return observed(c, run, state)["chat_runtime"]["effects"][0]


def test_management_upload_and_delete_are_version_bound(tmp_path):
    pid, _, other = setup(tmp_path, None)
    with routine(tmp_path, pid, plans()) as c:
        entry = upload(c, pid).raise_for_status().json()
        fid = entry["file_id"]
        assert entry["version"] == 1 and entry["path"] == NAME
        assert c.get(item(pid, fid)).text == "local"
        assert upload(c, pid).status_code == 409
        for name, body in [
            ("../x.md", b"bad"),
            ("x.pdf", b"a"),
            ("a.txt", b"\0"),
            ("x.json", b"\xff"),
            ("x.csv", b"a" * (paths.MAX_BYTES + 1)),
        ]:
            assert upload(c, pid, name, body).status_code == 422
        assert c.get(item(other, fid)).status_code == 404
        url = endpoint(pid) + "/" + fid
        assert c.delete(url).status_code == 422
        assert c.post(url + "/delete-preview", json={"version": 2}).status_code == 409
        card = c.post(url + "/delete-preview", json={"version": 1}).raise_for_status().json()
        assert card["operation"] == "delete" and card["target"] == NAME
        decision = {"version": 1, "approval": card["effect_id"]}
        assert c.delete(url, params=decision | {"version": 2}).status_code == 409
        assert c.delete(endpoint(other) + "/" + fid, params=decision).status_code in (404, 409)
        assert c.get(item(pid, fid)).text == "local"
        assert c.delete(url, params=decision).raise_for_status().json()["operation"] == "delete"
        assert c.get(item(pid, fid)).status_code == 404
        assert not (tmp_path / "workspace-files" / pid / paths.object_name(fid, 1)).exists()
        fresh = upload(c, pid).raise_for_status().json()
        assert fresh["file_id"] != fid
        c.delete(url, params=decision).raise_for_status()
        assert c.get(item(pid, fresh["file_id"])).text == "local"


@pytest.mark.parametrize(
    "decide", ["approve", "save_as", "reject", "cancel", "revoke", "changed", "occupied"]
)
def test_collision_preview_and_races(tmp_path, decide):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "原文")
    script = plans(write())
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("duplicate", "保存为" + NAME))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        preview = card["preview"]
        assert preview["operation"] == "overwrite" and preview["save_as"] == "笔记/结果-2.md"
        assert "-原文" in preview["diff"] and "+新内容" in preview["diff"]
        assert c.get(item(pid, fid)).text == "原文"
    with routine(tmp_path, pid, script) as c:
        assert c.get(run).json()["chat_runtime"]["pending"] == card
        if decide == "cancel":
            c.post(run + "/cancel").raise_for_status()
        elif decide == "revoke":
            set_access(c, pid, False)
        elif decide == "changed":
            seed(tmp_path, pid, NAME, "新版本", version=2, file_id=fid)
        elif decide == "occupied":
            upload(c, pid, preview["save_as"]).raise_for_status()
        cmd = choice(
            card,
            {"save_as": "save_as", "occupied": "save_as", "reject": "reject"}.get(
                decide, "approve"
            ),
        )
        res = c.post(run + "/tool-response", json=cmd)
        if decide in ("cancel", "revoke", "changed", "occupied"):
            assert res.status_code == 409
            v = 2 if decide == "changed" else 1
            assert c.get(item(pid, fid, v)).text == ("新版本" if v == 2 else "原文")
            return
        res.raise_for_status()
        final = observed(c, run, "completed")
        assert c.post(run + "/tool-response", json=cmd).json() == res.json()
        if decide == "reject":
            assert c.get(item(pid, fid)).text == "原文"
            assert not final["chat_runtime"].get("effects")
            return
        result = final["chat_runtime"]["effects"][0]
        if decide == "save_as":
            assert result["target"] == preview["save_as"] and result["file_id"] != fid
            assert c.get(item(pid, fid)).text == "原文"
        else:
            assert result["file_id"] == fid and result["version"] == 2
        assert c.get(item(pid, result["file_id"], result["version"])).text == "新内容"


def test_new_append_delete_and_final_failure(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write(), answer=lambda _: {"malformed": "failure after write"})
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("new", "创建" + NAME))
        receipt = get_effect(c, run, "failed")
        fid = receipt["file_id"]
        assert c.get(item(pid, fid)).text == "新内容"
        assert history(c, base(pid))["chat_runtime"]["effects"] == [receipt]
        assert "新内容" not in str(receipt)
        assert "write_file" in [t["name"] for t in script.packets[0]["tools"]]
    script = plans(write("append", content="\n仅追加"))
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("append", "追加到" + NAME))
        receipt = get_effect(c, run)
        assert receipt["version"] == 2 and receipt["file_id"] == fid
        assert c.get(item(pid, fid, 2)).text == "新内容\n仅追加"
    with routine(tmp_path, pid, plans(write("delete", content=""))) as c:
        run = submit(c, base(pid), spec("no-delete", "读一下" + NAME))
        assert not observed(c, run, "completed")["chat_runtime"].get("effects")
        assert c.get(item(pid, fid, 2)).text == "新内容\n仅追加"
        run = submit(c, base(pid), spec("delete", "删除文件" + NAME))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "delete"
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        assert get_effect(c, run)["operation"] == "delete"
        assert c.get(item(pid, fid, 2)).status_code == 404


def test_own_read_then_overwrite_preserves_receipt_no_reuse(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "OLD-SENSITIVE")
    script = plans(request_tool("read_file", file_id=fid, version=1), write("overwrite"))
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("own", "修改" + NAME))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        # Once the previous input ceases to be current, stop subsequent model sends.
        receipt = get_effect(c, run, "failed")
        assert receipt["file_id"] == fid and receipt["version"] == 2
        assert c.get(item(pid, fid, 2)).text == "新内容"
        assert script.plan_calls == 2 and "OLD-SENSITIVE" not in str(script.packets[2:])
        assert history(c, base(pid))["chat_runtime"]["effects"] == [receipt]


@pytest.mark.parametrize("invalid", ["wrong_quote", "invented_link", "none", None])
def test_commit_rechecks_material_and_web_then_revalidates_offline(tmp_path, invalid):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "pool.pdf", pdf_bytes(*(["Neighbor"] * 41 + [QUOTE])))

    def plan(p, s):
        n = len(p["tool_results"])
        if n < 3:
            return [
                request_tool("read_material_page", material_id=doc.material_id, page=42),
                web("FastAPI"),
                request_tool("web_fetch", link_id="web-1"),
            ][n]
        if n == 3:
            refs = [
                {"passage_id": p["passages"][0]["id"], "quote": QUOTE},
                {"web_id": "page-2", "quote": "wrong" if invalid == "wrong_quote" else QUOTE},
            ]
            return write(
                path="连接管理.md",
                content="PRIVATE-RESULT"
                + (" https://unverified.example/link" if invalid == "invented_link" else ""),
                citations=[] if invalid == "none" else refs,
            )
        return answer_plan(p, s)

    script = ModelScript(plan)
    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        chat_tool_protocol=3,
        web=lambda q: [SUMMARY],
        chat_web_transport=Fake(page(b"<p>Use a connection pool.</p>")),
    ) as c:
        mode(c, "public")
        run = submit(c, base(pid), spec("mixed", PROMPT, web_requested=True))
        if invalid in ("wrong_quote", "invented_link"):
            observed(c, run, "failed")
            assert c.get(endpoint(pid)).json()["files"] == []
            return
        receipt = get_effect(c, run)
        fid = receipt["file_id"]
        doc_text = c.get(item(pid, fid) + "?download=true").raise_for_status().text
        assert "PRIVATE-RESULT" in doc_text
        if not invalid:
            with closing(connect(tmp_path)) as db:
                row = db.execute(
                    "SELECT sources FROM workspace_file_intents WHERE effect_id=?",
                    (receipt["effect_id"],),
                ).fetchone()
                book, online = json.loads(row[0])
                assert book["version"] == doc.version and book["page"] == 42
                assert online["url"] == SUMMARY["url"] and online["kind"] == "page"
            assert "pool.pdf" in doc_text and "第 42 页" in doc_text
            assert SUMMARY["url"] in doc_text and QUOTE in doc_text
            assert "已读正文" in doc_text
        mode(c, "off")
        assert c.get(run).json()["chat_runtime"]["effects"][0]["file_id"] == fid
        script._plan = plans(request_tool("read_file", file_id=fid, version=1))._plan
        script.packets.clear()
        observed(c, submit(c, base(pid), spec("offline", "读取本区文件")), "completed")
        assert "PRIVATE-RESULT" in str(script.packets)
        c.put(
            base(pid) + "/chat-library-selection/private-chat",
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()
        script.packets.clear()
        script._plan = plans(request_tool("list_files"))._plan
        observed(c, submit(c, base(pid), spec("withdrawn", "列出本区文件")), "completed")
        assert all(
            word not in str(script.packets)
            for word in (fid, "连接管理.md", "PRIVATE-RESULT", "pool.pdf")
        )
        assert c.get(item(pid, fid)).text == doc_text


class PowerLoss(BaseException):
    pass


def interrupt(tmp_path, pid, script, point, monkeypatch):
    services = []

    @contextmanager
    def manual(service):
        services.append(service)
        yield

    def crash(*a, **kw):
        raise PowerLoss

    def after_receipt(self, bound):
        mutate(self, bound)
        raise PowerLoss

    mutate = gateway.Execution.mutate
    with monkeypatch.context() as m:
        m.setattr(worker, "running", manual)
        if point == "intent":
            m.setattr(effects, "commit_once", crash)
        elif point == "object":
            m.setattr(store, "register", crash)
        else:
            m.setattr(gateway.Execution, "mutate", after_receipt)
        with routine(tmp_path, pid, script) as c:
            run = submit(c, base(pid), spec("restart", "保存为" + NAME))
            service = services[0]
            claim = service.claim()
            with pytest.raises(PowerLoss):
                service.execute(claim)
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (claim.turn_id,))
        assert db.execute("SELECT count(*) FROM workspace_files").fetchone()[0] == int(
            point == "receipt"
        )
    return run


@pytest.mark.parametrize("point", ["intent", "object", "receipt"])
def test_recover_after_publish(tmp_path, point, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    run = interrupt(tmp_path, pid, script, point, monkeypatch)
    folder = tmp_path / "workspace-files" / pid
    original = list(folder.iterdir())
    assert len(original) == 1
    inode = original[0].stat().st_ino
    with routine(tmp_path, pid, script) as c:
        runtime_observed(
            c, run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/"), "completed"
        )
        receipt = get_effect(c, run)
        assert receipt["version"] == 1
        assert c.get(item(pid, receipt["file_id"])).text == "新内容"
        assert len(list(folder.iterdir())) == 1
        assert next(folder.iterdir()).stat().st_ino == inode
        assert script.plan_calls == 2
        assert submit(c, base(pid), spec("restart", "保存为" + NAME)) == run
        preview = (
            c.post(
                endpoint(pid) + "/" + receipt["file_id"] + "/delete-preview", json={"version": 1}
            )
            .raise_for_status()
            .json()
        )
        c.delete(
            endpoint(pid) + "/" + receipt["file_id"],
            params={"version": 1, "approval": preview["effect_id"]},
        ).raise_for_status()
    with routine(tmp_path, pid, script) as c:
        assert submit(c, base(pid), spec("restart", "保存为" + NAME)) == run
        assert c.get(endpoint(pid)).json()["files"] == []


@pytest.mark.parametrize(
    "conflict", ["different", "removed", "same_content", "newer", "revoked", "cancel"]
)
def test_newer_target_and_tombstone_win(tmp_path, conflict, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    run = interrupt(tmp_path, pid, script, "object", monkeypatch)
    folder = tmp_path / "workspace-files" / pid
    obj = next(folder.iterdir())
    if conflict == "different":
        obj.write_bytes(b"later")
    elif conflict == "removed":
        obj.unlink()
    elif conflict == "same_content":
        copy = folder / "replacement"
        copy.write_bytes(obj.read_bytes())
        copy.replace(obj)
    elif conflict == "newer":
        seed(tmp_path, pid, NAME, "newer")
    with chat_client(
        tmp_path, base(pid), script=script, chat_tool_protocol=3, start_worker=False
    ) as c:
        if conflict == "revoked":
            set_access(c, pid, False)
        if conflict == "cancel":
            c.post(run + "/cancel").raise_for_status()
    with routine(tmp_path, pid, script) as c:
        expected = {"cancel": "canceled", "revoked": "failed"}.get(
            conflict, "reconciliation_required"
        )
        runtime_observed(
            c, run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/"), expected
        )
        assert not c.get(run).json()["chat_runtime"].get("effects")
        listing = c.get(endpoint(pid)).json()["files"]
        if conflict == "newer":
            assert len(listing) == 1 and c.get(item(pid, listing[0]["file_id"])).text == "newer"
        else:
            assert listing == []
        if conflict == "different":
            assert obj.read_bytes() == b"later"
        if conflict == "removed":
            assert not obj.exists()
        if expected == "reconciliation_required":
            with closing(connect(tmp_path)) as db, db:
                intent = db.execute("SELECT effect_id FROM workspace_file_intents").fetchone()[0]
                assert writes._find(db, intent).state == "reconciliation_required"
        assert script.plan_calls == 1


def test_pending_diff_does_not_survive_disabling_access(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, NAME, "OLD-SENSITIVE")
    with routine(tmp_path, pid, plans(write())) as c:
        run = submit(c, base(pid), spec("hide", "保存为" + NAME))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert "OLD-SENSITIVE" in card["preview"]["diff"]
        set_access(c, pid, False)
        set_access(c, pid, True)
        assert not c.get(run).json()["chat_runtime"].get("pending")
        assert "OLD-SENSITIVE" not in str(history(c, base(pid)))
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409


def test_intent_cannot_redirect_the_previously_approved_path(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    run = interrupt(tmp_path, pid, script, "intent", monkeypatch)
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE workspace_file_intents SET path='other.md'")
    with routine(tmp_path, pid, script) as c:
        snapshot = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        result = runtime_observed(c, snapshot, "reconciliation_required")
        assert result["allowed_actions"] == ["cancel"]
        assert c.get(endpoint(pid)).json()["files"] == []
        assert not c.get(run).json()["chat_runtime"].get("effects")


def test_unlink_retry_cannot_remove_a_later_object(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "keep")
    obj = tmp_path / "workspace-files" / pid / paths.object_name(fid, 1)
    with routine(tmp_path, pid, plans()) as c:
        url = endpoint(pid) + "/" + fid
        card = c.post(url + "/delete-preview", json={"version": 1}).raise_for_status().json()
        with monkeypatch.context() as m:
            m.setattr(writes, "after_commit", lambda *_: None)
            c.delete(url, params={"version": 1, "approval": card["effect_id"]}).raise_for_status()
        assert c.get(item(pid, fid)).status_code == 404 and obj.exists()
    substitute = obj.with_suffix(".later")
    substitute.write_bytes(b"keep")
    substitute.replace(obj)
    with routine(tmp_path, pid, plans()) as c:
        assert c.get(item(pid, fid)).status_code == 404
        assert obj.read_bytes() == b"keep"


@pytest.mark.parametrize("point", ["intent", "object"])
def test_canceled_staging_discarded_at_reopen(tmp_path, point, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    run = interrupt(tmp_path, pid, script, point, monkeypatch)
    folder = tmp_path / "workspace-files" / pid
    with chat_client(
        tmp_path, base(pid), script=script, chat_tool_protocol=3, start_worker=False
    ) as c:
        c.post(run + "/cancel").raise_for_status()
    with routine(tmp_path, pid, script) as c:
        assert not c.get(endpoint(pid)).json()["files"]
        assert not list(folder.iterdir())


def test_management_confirm_does_not_delete_new_version(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "original")
    with routine(tmp_path, pid, plans()) as c:
        url = endpoint(pid) + "/" + fid
        card = c.post(url + "/delete-preview", json={"version": 1}).raise_for_status().json()
        seed(tmp_path, pid, NAME, "newer", version=2, file_id=fid)
        assert (
            c.delete(url, params={"version": 1, "approval": card["effect_id"]}).status_code == 409
        )
        assert c.get(item(pid, fid, 2)).text == "newer"


@pytest.mark.parametrize("fault", ["staged", "published", "redirect"])
def test_management_upload_intent_survives_interruption(tmp_path, monkeypatch, fault):
    from study_route.runtime.contracts import Conflict

    def interrupt_request(*args, **kwargs):
        raise Conflict("simulated power loss")

    pid, _, _ = setup(tmp_path, None)
    with routine(tmp_path, pid, plans()) as c:
        with monkeypatch.context() as m:
            if fault == "published":
                m.setattr(store, "register", interrupt_request)
            else:
                m.setattr(writes, "publish_file", interrupt_request)
            assert upload(c, pid).status_code == 409
        assert not c.get(endpoint(pid)).json()["files"]
    if fault == "redirect":
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE workspace_file_intents SET path='injected.txt'")
    with routine(tmp_path, pid, plans()) as c:
        files = c.get(endpoint(pid)).json()["files"]
        if fault == "redirect":
            assert files == []
            with closing(connect(tmp_path)) as db:
                assert (
                    db.execute("SELECT state FROM workspace_file_intents").fetchone()[0]
                    == "reconciliation_required"
                )
        else:
            assert [entry["path"] for entry in files] == [NAME]
            assert c.get(item(pid, files[0]["file_id"])).text == "local"


def test_volume_without_operation_tags_retains_no_unapproved_payload(tmp_path, monkeypatch):
    def unsupported(*args):
        raise OSError("unsupported xattrs")

    pid, _, _ = setup(tmp_path, None)
    with routine(tmp_path, pid, plans()) as c:
        monkeypatch.setattr(paths.os, "setxattr", unsupported)
        assert upload(c, pid).status_code == 409
        assert not c.get(endpoint(pid)).json()["files"]
        assert not list((tmp_path / "workspace-files" / pid).iterdir())
