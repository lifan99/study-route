"""Isolated chat, actual immutable objects and simulated worker interruptions."""

import json
import os
from contextlib import closing, contextmanager

import pytest
from chat_activity_client import chat_client, continue_after_restart
from library_fixture import put_selection
from test_activity_runs import observed, submit
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript, answer_plan, setup
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_mixed_evidence import QUOTE, SUMMARY, history
from test_native_protocol import choice as native_choice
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
    return chat_client(root, base(pid), script=script)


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
        continue_after_restart(c, base(pid), run=run)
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
    script = plans(
        write(), answer=lambda _: native_choice(finish="length", content="failure after write")
    )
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
        # The earlier append is in the implicit history. Its evidence cannot be
        # replayed once this object has disappeared. Preserve the committed effect.
        page = observed(c, run, "failed")
        assert page["reason"] == "scope_changed"
        (effect,) = page["chat_runtime"]["effects"]
        assert effect["operation"] == "delete" and effect["applied"] and not effect["can_open"]
        assert not effect["visible"] and "target" not in effect
        with closing(connect(tmp_path)) as db:
            steps = list(
                db.execute(
                    "SELECT step,attempts FROM runtime_calls WHERE turn_id=? ORDER BY rowid",
                    (page["run_id"],),
                )
            )
            assert [tuple(row) for row in steps] == [("plan.0", 1), ("write.1", 1)]
        assert c.get(item(pid, fid, 2)).status_code == 404


def test_confirmed_delete_without_a_stale_history_finishes_once(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "原文")
    script = plans(write("delete", content=""))
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("delete", "删除文件" + NAME))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "delete"
        body = choice(card)
        c.post(run + "/tool-response", json=body).raise_for_status()
        receipt = get_effect(c, run)
        assert receipt["operation"] == "delete" and receipt["visible"] and not receipt["can_open"]
        c.post(run + "/tool-response", json=body).raise_for_status()
        assert get_effect(c, run) == receipt and len(script.requests) == 2
        assert c.get(item(pid, fid)).status_code == 404


def test_own_read_then_overwrite_preserves_receipt_no_reuse(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "OLD-SENSITIVE")
    script = plans(request_tool("read_file", file_id=fid, version=1), write("overwrite"))
    with routine(tmp_path, pid, script) as c:
        run = submit(c, base(pid), spec("own", "修改" + NAME))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        receipt = get_effect(c, run)
        assert receipt["visible"] and receipt["can_open"]
        assert receipt["file_id"] == fid and receipt["version"] == 2
        assert c.get(item(pid, fid, 2)).text == "新内容"
        assert script.plan_calls == 3 and "OLD-SENSITIVE" not in str(script.packets[2:])
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM workspace_file_intents WHERE file_id=? AND state='applied'",
                    (fid,),
                ).fetchone()[0]
                == 1
            )
        assert history(c, base(pid))["chat_runtime"]["effects"] == [receipt]


@pytest.mark.parametrize(
    "case",
    [
        "wrong_quote",
        "invented_link",
        "swapped",
        "summary_as_page",
        "no_sources",
        "footer_only",
        "comparison",
        "ordinary_note",
    ],
)
def test_commit_rechecks_material_and_web_then_revalidates_offline(tmp_path, case):
    pid, lid, _ = setup_library(tmp_path)
    comparison = "# PRIVATE-RESULT\n教材建议使用连接池[1]。官网正文也建议使用连接池[2]。"
    # An ordinary note still inherits the material scope even without footnotes.
    prompt = (
        "请查阅 FastAPI 官方文档，把结果保存为工作区里的《连接管理.md》。"
        if case == "ordinary_note"
        else PROMPT
    )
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
                {"web_id": "page-2", "quote": "wrong" if case == "wrong_quote" else QUOTE},
            ]
            if case == "summary_as_page":
                refs[1]["web_id"] = "web-1"
            content = {
                "invented_link": "PRIVATE-RESULT https://unverified.example/link",
                "swapped": "教材建议使用连接池[2]。官网正文也建议使用连接池[1]。",
                "summary_as_page": "教材建议使用连接池[1]。官网正文也建议使用连接池[2]。",
                "comparison": comparison,
            }.get(case, "PRIVATE-RESULT")
            return write(
                path="连接管理.md",
                content=content,
                citations=[] if case in ("no_sources", "ordinary_note") else refs,
            )
        return answer_plan(p, s)

    script = ModelScript(plan)
    with chat_client(
        tmp_path,
        base(pid),
        script=script,
        web=lambda q: [SUMMARY],
        chat_web_transport=Fake(page(b"<p>Use a connection pool.</p>")),
    ) as c:
        mode(c, "public")
        run = submit(c, base(pid), spec("mixed", prompt, web_requested=True))
        if case not in ("comparison", "ordinary_note"):
            if case in ("wrong_quote", "invented_link"):
                observed(c, run, "failed")
                assert script.plan_calls == 4
            else:
                assert observed(c, run, "completed")["reason"] == "partial"
                assert script.plan_calls == 5
                (feedback,) = script.packets[-1]["tool_feedback"]
                reason = (
                    "wrong_source" if case in ("swapped", "summary_as_page") else "missing_source"
                )
                assert feedback["issues"][0]["reason"] == reason
                assert "PRIVATE-RESULT" not in str(feedback)
            assert c.get(endpoint(pid)).json()["files"] == []
            return
        if case == "ordinary_note":
            card = observed(c, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["operation"] == "create"
            assert card["preview"]["content"] == "PRIVATE-RESULT"
            assert c.get(endpoint(pid)).json()["files"] == []
            c.post(run + "/tool-response", json=choice(card, "approve")).raise_for_status()
        receipt = get_effect(c, run)
        fid = receipt["file_id"]
        doc_text = c.get(item(pid, fid) + "?download=true").raise_for_status().text
        assert "PRIVATE-RESULT" in doc_text
        if case == "ordinary_note":
            assert doc_text == "PRIVATE-RESULT"
        else:
            assert doc_text.startswith(comparison)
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
        put_selection(
            c,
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


@contextmanager
def manual_worker(root, pid, script, monkeypatch):
    services = []

    @contextmanager
    def manual(service):
        services.append(service)
        yield

    with monkeypatch.context() as m:
        m.setattr(worker, "running", manual)
        with routine(root, pid, script) as c:
            yield c, services[0]


def interrupt(tmp_path, pid, script, point, monkeypatch, *, prompt="保存为", approval=None):
    def crash(*a, **kw):
        raise PowerLoss

    def after_receipt(self, bound):
        mutate(self, bound)
        raise PowerLoss

    def before_commit(*args):
        stage(*args)
        raise PowerLoss

    mutate = gateway.Execution.mutate
    stage = paths.stage
    with manual_worker(tmp_path, pid, script, monkeypatch) as (c, service):
        run = submit(c, base(pid), spec("restart", prompt + NAME))
        claim = service.claim()
        if approval:
            assert service.finish(claim, service.execute(claim))
            card = observed(c, run, "waiting")["chat_runtime"]["pending"]
            c.post(run + "/tool-response", json=choice(card, approval)).raise_for_status()
            claim = service.claim()
        with monkeypatch.context() as m:
            if point == "uncommitted":
                m.setattr(paths, "stage", before_commit)
            elif point == "intent":
                m.setattr(effects, "commit_once", crash)
            elif point == "object":
                # Includes deletion, whose provisional manifest change must roll back.
                m.setattr(effects, "_finish", crash)
            else:
                m.setattr(gateway.Execution, "mutate", after_receipt)
            with pytest.raises(PowerLoss):
                service.execute(claim)
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (claim.turn_id,))
        intent = db.execute(
            "SELECT state FROM workspace_file_intents WHERE turn_id=?", (claim.turn_id,)
        ).fetchone()
        if point == "uncommitted":
            assert intent is None
        else:
            assert intent[0] == ("applied" if point == "receipt" else "prepared")
    return run


@pytest.mark.parametrize("point", ["intent", "object", "receipt"])
def test_recover_after_publish(tmp_path, point, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    run = interrupt(tmp_path, pid, script, point, monkeypatch)
    folder = tmp_path / "workspace-files" / pid
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_files").fetchone()[0] == int(
            point == "receipt"
        )
    original = list(folder.iterdir())
    assert len(original) == 1
    inode = original[0].stat().st_ino
    with routine(tmp_path, pid, script) as c:
        continue_after_restart(c, base(pid), run=run)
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
    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as c:
        if conflict == "revoked":
            set_access(c, pid, False)
        if conflict == "cancel":
            c.post(run + "/cancel").raise_for_status()
    with routine(tmp_path, pid, script) as c:
        if conflict == "revoked":
            from test_task_api import listing

            (task,) = listing(c, base(pid), "private-chat")
            assert not task["active"] and task["pause_reason"] in {"restart", "authorization"}
            assert not c.get(run).json()["chat_runtime"].get("effects")
            assert c.get(endpoint(pid)).json()["files"] == [] and script.plan_calls == 1
            assert c.post(run + "/cancel").is_success
            return
        if conflict != "cancel":
            continue_after_restart(c, base(pid), run=run)
        expected = {"cancel": "canceled"}.get(conflict, "reconciliation_required")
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
        continue_after_restart(c, base(pid), run=run)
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
    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as c:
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


@pytest.mark.parametrize("point", ["intent", "object", "receipt"])
@pytest.mark.parametrize(
    "operation, prompt, approval",
    [
        ("append", "追加到", None),
        ("overwrite", "修改", "approve"),
        ("delete", "删除文件", "approve"),
        ("save_as", "保存为", "save_as"),
    ],
)
def test_recover_edits_once(tmp_path, point, operation, prompt, approval, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "old")
    action = "create" if operation == "save_as" else operation
    script = plans(write(action, content="" if action == "delete" else "new"))
    run = interrupt(tmp_path, pid, script, point, monkeypatch, prompt=prompt, approval=approval)
    folder = tmp_path / "workspace-files" / pid
    old = folder / paths.object_name(fid, 1)
    objects = [obj for obj in folder.iterdir() if obj != old]
    if action == "delete":
        assert not objects
    else:
        assert len(objects) == 1
        candidate = objects[0].stat()
    with closing(connect(tmp_path)) as db:
        row = db.execute("SELECT version FROM workspace_files WHERE file_id=?", (fid,)).fetchone()
        if point != "receipt" or action == "create":
            assert old.exists() and row[0] == 1
        elif action == "delete":
            assert not old.exists() and row is None
        else:
            assert not old.exists() and row[0] == 2
    with routine(tmp_path, pid, script) as c:
        continue_after_restart(c, base(pid), run=run)
        snapshot = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        runtime_observed(c, snapshot, "completed")
        receipt = get_effect(c, run)
        assert receipt["operation"] == action
        assert script.plan_calls == 2
        output = receipt["file_id"]
        if action == "delete":
            assert output == fid and receipt["version"] == 1
            assert not old.exists() and c.get(item(pid, fid)).status_code == 404
            fresh = upload(c, pid, raw=b"recreated").raise_for_status().json()["file_id"]
            assert fresh != fid
        else:
            version = receipt["version"]
            assert os.path.samestat(candidate, (folder / paths.object_name(output, version)).stat())
            if action == "create":
                assert output != fid and version == 1
                assert receipt["target"] == "笔记/结果-2.md"
                assert c.get(item(pid, fid)).text == "old"
            else:
                assert output == fid and version == 2 and not old.exists()
            assert c.get(item(pid, output, version)).text == (
                "oldnew" if action == "append" else "new"
            )
    with routine(tmp_path, pid, script) as c:
        assert submit(c, base(pid), spec("restart", prompt + NAME)) == run
        assert get_effect(c, run) == receipt and script.plan_calls == 2
        if action == "delete":
            assert c.get(item(pid, fresh)).text == "recreated"
        assert len(list(folder.iterdir())) == (2 if action == "create" else 1)


@pytest.mark.parametrize("action,prompt", [("overwrite", "修改"), ("delete", "删除文件")])
def test_recovery_rejects_equal_byte_prior_substitution(tmp_path, monkeypatch, action, prompt):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "same")
    script = plans(write(action, content="" if action == "delete" else "new"))
    run = interrupt(tmp_path, pid, script, "intent", monkeypatch, prompt=prompt, approval="approve")
    old = tmp_path / "workspace-files" / pid / paths.object_name(fid, 1)
    other = old.with_suffix(".later")
    other.write_bytes(old.read_bytes())
    other.replace(old)
    with routine(tmp_path, pid, script) as c:
        continue_after_restart(c, base(pid), run=run)
        snapshot = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        runtime_observed(c, snapshot, "reconciliation_required")
        assert old.read_bytes() == b"same"
        assert c.get(item(pid, fid)).text == "same"
        assert not c.get(run).json()["chat_runtime"].get("effects")


def test_reclaim_uncommitted_stage_only_with_operation_proof(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    interrupt(tmp_path, pid, script, "uncommitted", monkeypatch)
    folder = tmp_path / "workspace-files" / pid
    (stage,) = folder.iterdir()
    assert stage.suffix == ".0" and stage.read_text() == "新内容"
    unowned = folder / ("1" * 32 + ".0")
    unowned.write_bytes(b"unowned")
    os.setxattr(unowned, "user.studyroute.effect", b"9" * 32)
    alias = folder / ("2" * 32 + ".0")
    alias.symlink_to(unowned)
    with chat_client(tmp_path, base(pid), script=script, start_worker=False):
        assert not stage.exists()
        assert unowned.read_bytes() == b"unowned" and alias.is_symlink()


@pytest.mark.parametrize("remove_prior", [False, True])
def test_cancel_releases_version_without_restart(tmp_path, monkeypatch, remove_prior):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "original")
    script = plans(write("overwrite"))
    run = interrupt(tmp_path, pid, script, "object", monkeypatch, prompt="修改", approval="approve")
    candidate = tmp_path / "workspace-files" / pid / paths.object_name(fid, 2)
    assert candidate.exists()
    with manual_worker(
        tmp_path, pid, plans(write("overwrite", content="replacement")), monkeypatch
    ) as (c, service):
        if remove_prior:
            url = endpoint(pid) + "/" + fid
            card = c.post(url + "/delete-preview", json={"version": 1}).raise_for_status().json()
            c.delete(url, params={"version": 1, "approval": card["effect_id"]}).raise_for_status()
        c.post(run + "/cancel").raise_for_status()
        assert not candidate.exists()
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT state FROM workspace_file_intents WHERE turn_id IS NOT NULL"
                ).fetchone()[0]
                == "discarded"
            )
        if remove_prior:
            assert c.get(item(pid, fid)).status_code == 404
            return
        again = submit(c, base(pid), spec("next", "修改" + NAME))
        claim = service.claim()
        assert service.finish(claim, service.execute(claim))
        card = observed(c, again, "waiting")["chat_runtime"]["pending"]
        c.post(
            again + "/tool-response", json=choice(card) | {"command_id": "approve-next"}
        ).raise_for_status()
        claim = service.claim()
        assert service.finish(claim, service.execute(claim))
        assert get_effect(c, again)["version"] == 2
        assert c.get(item(pid, fid, 2)).text == "replacement"


def test_delayed_retirement_checks_original_operation_tag(tmp_path, monkeypatch):
    pid, _, _ = setup(tmp_path, None)
    with routine(tmp_path, pid, plans()) as c:
        fid = upload(c, pid).raise_for_status().json()["file_id"]
        url = endpoint(pid) + "/" + fid
        card = c.post(url + "/delete-preview", json={"version": 1}).raise_for_status().json()
        with monkeypatch.context() as m:
            m.setattr(writes, "after_commit", lambda *_: None)
            c.delete(url, params={"version": 1, "approval": card["effect_id"]}).raise_for_status()
    old = tmp_path / "workspace-files" / pid / paths.object_name(fid, 1)
    os.setxattr(old, "user.studyroute.effect", b"9" * 32)
    with routine(tmp_path, pid, plans()):
        assert old.read_bytes() == b"local"


@pytest.mark.parametrize("changed", [False, True])
def test_versioned_cancel_only_reclaims_bound_candidate(tmp_path, monkeypatch, changed):
    pid, _, _ = setup(tmp_path, None)
    script = plans(write())
    run = interrupt(tmp_path, pid, script, "object", monkeypatch)
    (obj,) = (tmp_path / "workspace-files" / pid).iterdir()
    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as c:
        snapshot = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        revision = c.get(snapshot).raise_for_status().json()["revision"]
        cmd = {"action": "cancel", "expected_revision": revision, "command_id": "cancel-v2"}
        assert (
            c.post(
                snapshot + "/commands", json=cmd | {"expected_revision": revision + 1}
            ).status_code
            == 409
        )
        assert obj.exists()
        if changed:
            os.setxattr(obj, "user.studyroute.effect", b"4" * 32)
        c.post(snapshot + "/commands", json=cmd).raise_for_status()
        assert obj.exists() == changed
    with routine(tmp_path, pid, script) as c:
        assert not c.get(endpoint(pid)).json()["files"]
        assert obj.exists() == changed


@pytest.mark.parametrize("action", ["reject", "cancel", "recipient", "access"])
def test_closed_draft_loses_all_candidate_copies_before_restart(tmp_path, monkeypatch, action):
    from test_tool_waits import ask, reply

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "PREVIOUS-CONTENT")
    script = plans(write(content="DISCARDED-SECRET"), ask())
    with manual_worker(tmp_path, pid, script, monkeypatch) as (c, service):
        run = submit(c, base(pid), spec("dispose", "保存为" + NAME))
        claim = service.claim()
        assert service.finish(claim, service.execute(claim))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert "DISCARDED-SECRET" in card["preview"]["diff"]
        if action == "reject":
            response = c.post(run + "/tool-response", json=choice(card, "reject"))
            response.raise_for_status()
        elif action == "cancel":
            c.post(run + "/cancel").raise_for_status()
        elif action == "recipient":
            settings = base(pid) + "/chat-recipient"
            rev = c.get(settings).json()["revision"]
            c.put(settings, json={"revision": rev, "enabled": False}).raise_for_status()
        else:
            set_access(c, pid, False)
        with closing(connect(tmp_path)) as db:
            for table, column in (
                ("runtime_effects", "draft"),
                ("runtime_waits", "card"),
                ("runtime_calls", "checkpoint"),
            ):
                rows = db.execute(
                    f"SELECT {column} FROM {table} WHERE turn_id=?", (claim.turn_id,)
                ).fetchall()
                saved = [row[0] for row in rows]
                assert saved and "DISCARDED-SECRET" not in str(saved)
                assert "PREVIOUS-CONTENT" not in str(saved)
    with routine(tmp_path, pid, script) as c:
        if action == "access":
            set_access(c, pid, True)
        if action == "recipient":
            rev = c.get(settings).json()["revision"]
            c.put(settings, json={"revision": rev, "enabled": True}).raise_for_status()
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409
        if action == "reject":
            assert (
                c.post(run + "/tool-response", json=choice(card, "reject")).json()
                == response.json()
            )
            continue_after_restart(c, base(pid), run=run)
            next_card = observed(c, run, "waiting")["chat_runtime"]["pending"]
            c.post(run + "/tool-response", json=reply(next_card)).raise_for_status()
            observed(c, run, "completed")
            assert script.packets[-1]["tool_results"][0]["status"] == "rejected"
            assert script.stages == ["decide"] * 3
        assert "DISCARDED-SECRET" not in str(script.packets)
        assert c.get(item(pid, fid)).text == "PREVIOUS-CONTENT"


def test_revocation_only_discards_affected_waits(tmp_path):
    from test_agent_memory import two

    a, _, b = setup(tmp_path, None)
    script = plans(write(content="TWO-UNSENT"))
    with two(tmp_path, a, b, script) as c:
        runs = [submit(c, base(pid), spec("preview", "比较一下")) for pid in (a, b)]
        one, other = [observed(c, run, "waiting")["chat_runtime"]["pending"] for run in runs]
        set_access(c, a, False)
        assert c.post(runs[0] + "/tool-response", json=choice(one)).status_code == 409
        assert c.get(runs[1]).json()["chat_runtime"]["pending"] == other
    with two(tmp_path, a, b, script) as c:
        continue_after_restart(c, base(b), run=runs[1])
        c.post(runs[1] + "/tool-response", json=choice(other)).raise_for_status()
        receipt = get_effect(c, runs[1])
        assert c.get(item(b, receipt["file_id"])).text == "TWO-UNSENT"
        assert not c.get(endpoint(a)).json()["files"]


@pytest.mark.parametrize("operation", ["delete", "overwrite"])
def test_memory_tool_change_discards_other_project_drafts_before_restart(tmp_path, operation):
    from test_agent_memory import chat, create, entries, proposal, two

    a, _, b = setup(tmp_path, None)
    script = plans(write(content="PRIVATE-DRAFT"))
    with two(tmp_path, a, b, script) as c:
        old = create(c, a, "使用小步提示", "personal")
        run = chat(c, a, "dependent", "整理一下")
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert script.packets[0]["memories"][0]["memory_id"] == old["id"]

        def copies():
            with closing(connect(tmp_path)) as db:
                return {
                    table: [
                        row[0]
                        for row in db.execute(
                            f"SELECT {column} FROM {table} WHERE turn_id=?",
                            (run.rsplit("/", 1)[1],),
                        )
                    ]
                    for table, column in (
                        ("runtime_effects", "draft"),
                        ("runtime_waits", "card"),
                        ("runtime_calls", "checkpoint"),
                    )
                }

        assert all("PRIVATE-DRAFT" in str(rows) for rows in copies().values())
        independent = chat(c, a, "unrelated", "整理一下", memory=False, session_id="other")
        untouched = observed(c, independent, "waiting")["chat_runtime"]["pending"]
        text = "" if operation == "delete" else "先看例题"
        script._plan = plans(
            proposal(text, operation=operation, memory_id=old["id"], version=1, scope="personal")
        )._plan
        prompt = "删除个人记忆" + old["text"] if not text else "把个人记忆改为" + text
        change = chat(c, b, "change", prompt)
        decision = observed(c, change, "waiting")["chat_runtime"]["pending"]
        c.post(change + "/tool-response", json=choice(decision)).raise_for_status()
        receipt = get_effect(c, change, "failed")
        assert receipt["operation"] == operation and receipt["memory_id"] == old["id"]
        assert [item["text"] for item in entries(c, a)] == ([text] if text else [])
        assert {table for table, rows in copies().items() if "PRIVATE-DRAFT" in str(rows)} == set()
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409
        assert c.get(independent).json()["chat_runtime"]["pending"] == untouched
        assert not c.get(endpoint(a)).json()["files"]
