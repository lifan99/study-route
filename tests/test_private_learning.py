"""Real application, files, authorizations and workers behind two local sessions."""

from contextlib import closing
from dataclasses import replace
from hashlib import sha256

import pytest
from chat_activity_client import continue_after_restart
from fastapi.testclient import TestClient
from library_fixture import put_selection
from native_chat import from_passage
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_agent_memory import create, entries
from test_chat_tool_planning import scripted_model
from test_chat_turn_policy import scripted, search
from test_chat_web_sources import spec
from test_private_spaces import Sessions, homes
from test_runtime_kernel import BASE, project
from test_tool_effects import choice
from test_workspace_files import base, endpoint, item, seed
from test_workspace_writes import upload

from study_route.activities.chat_turn import ChatGateway
from study_route.db import connect
from study_route.private_spaces import create_private_app
from study_route.runtime.task_budget import Quote, billing
from study_route.workspace_files.paths import object_name

REFRACTION = "光从空气斜射入水中时会发生折射，折射光线通常向法线偏折。"
RESONANCE = "外力的频率接近物体的固有频率时，振幅显著增大，这种现象叫作共振。"
FILE = "复习.md"
ORIGINAL = "课后再画一遍课堂上的图。\n"


def library(c, pids, text):
    prefix = "/api/source-libraries"
    lid = c.post(prefix, json={"name": "课堂"}).raise_for_status().json()["id"]
    for pid in pids:
        put_selection(
            c,
            base(pid) + "/library-access",
            json={"library_ids": [lid], "default_library_ids": [lid]},
        ).raise_for_status()
    name = "讲义.txt"
    row = (
        c.post(
            f"{prefix}/{lid}/files",
            files=[("files", (name, text.encode())), ("paths", (None, name))],
        )
        .raise_for_status()
        .json()[0]
    )
    assert row["status"] != "failed"
    url = f"{prefix}/{lid}/files/{row['material_id']}/versions/{row['version']}/original"
    r = c.get(url).raise_for_status()
    assert r.content == text.encode() and r.headers["cache-control"] == "no-store"
    return row, url


def installed(space, script, rate=1):
    gateway = ChatGateway(
        model=scripted_model(script), all_model_projects=True, open_admission=True
    )
    return replace(space, chat_gateway=gateway, chat_quote=Quote(65536, rate, 2 * rate))


def note(topic, fact, op):
    def propose(packet):
        hit = from_passage(packet)
        assert fact in hit["text"]
        return call(
            "save",
            "write_file",
            path=FILE,
            operation=op,
            content=f"\n## {topic}\n{fact[:-1]}[1]。\n",
            citations=hit["citations"],
        )

    def reply(packet):
        return from_passage(packet) | {"text": fact}

    return scripted(search(topic), propose, reply)


def bill(space, run):
    with closing(connect(space.root)) as db:
        task_id = db.execute(
            "SELECT task_id FROM agent_task_turns WHERE turn_id=?", (run.split("/")[-1],)
        ).fetchone()[0]
        return billing(db, task_id)


def request(topic, op):
    instruction = "新建" if op == "create" else "追加到"
    return spec(
        "lesson",
        f"用讲义解释{topic}，并把重点整理成笔记，{instruction}《复习.md》。",
        tools=["materials"],
    )


def assert_saved(c, space, pid, run, card, fact, original, version):
    final = observed(c, run, "completed")
    (effect,) = final["chat_runtime"]["effects"]
    assert effect["version"] == version
    preview = card["preview"]
    location = item(pid, effect["file_id"], version)
    download = c.get(location).raise_for_status()
    assert download.text.startswith(original + "\n## ")
    assert download.text == preview["content"]
    assert sha256(download.content).hexdigest() == preview["digest"]
    disk = space.root / "workspace-files" / pid / object_name(effect["file_id"], version)
    assert disk.read_bytes() == download.content
    assert fact in download.text
    with closing(connect(space.root)) as db:
        assert tuple(
            db.execute(
                "SELECT version,digest FROM workspace_files WHERE project_id=? AND file_id=?",
                (pid, effect["file_id"]),
            ).fetchone()
        ) == (version, preview["digest"])
        assert (
            db.execute(
                "SELECT count(*) FROM workspace_file_commits WHERE effect_id=?",
                (preview["effect_id"],),
            ).fetchone()[0]
            == 1
        )
    answer = output(c, run)
    assert fact in answer["text"] and fact in answer["sources"][0]["quote"]
    return location, answer["sources"][0]


def test_two_students_same_identifiers_restart_approval_and_receipts(tmp_path):
    sessions = Sessions()
    a, b = homes(tmp_path)
    first = note("折射", REFRACTION, "create")
    second = note("共振", RESONANCE, "append")
    a, b = installed(a, first), installed(b, second, 3)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "jia")
        p, q = project(c), project(c)
        source, raw = library(c, [p, q], REFRACTION)
        create(c, p, "请优先画光路图", "personal")
        assert "光路图" in str(entries(c, q))
        body = request("折射", "create")
        one = submit(c, base(p), body)
        card = observed(c, one, "waiting")["chat_runtime"]["pending"]
        assert not c.get(endpoint(p)).json()["files"]
        sessions.login(c, "yi")
        r = project(c)
        other, other_raw = library(c, [r], RESONANCE)
        assert source["material_id"] != other["material_id"]
        assert "光路图" not in str(entries(c, r))
        for url in (raw, one, base(p) + "/chats/private-chat", base(p) + "/organizer/memories"):
            assert c.get(url).status_code in (403, 404)
        assert c.post(one + "/tool-response", json=choice(card)).status_code in (403, 404, 409)
        old = upload(c, r, FILE, ORIGINAL.encode()).raise_for_status().json()
        two = submit(c, base(r), request("共振", "append"))
        student_card = observed(c, two, "waiting")["chat_runtime"]["pending"]
        assert c.get(item(r, old["file_id"])).text == ORIGINAL
        assert c.post(two + "/tool-response", json=choice(card)).status_code in (403, 409)
        c.post(two + "/tool-response", json=choice(student_card)).raise_for_status()
        location, ref = assert_saved(c, b, r, two, student_card, RESONANCE, ORIGINAL, 2)
        assert location == item(r, old["file_id"], 2)
        assert ref["material_id"] == other["material_id"]
        assert bill(b, two) == (len(second.requests) * 75, 0, False)
        assert REFRACTION not in str(second.packets)
        assert "光路图" not in str(second.packets)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "jia")
        for url in (other_raw, location, two):
            assert c.get(url).status_code in (403, 404)
        continue_after_restart(c, base(p), run=one)
        approval = choice(card)
        c.post(one + "/tool-response", json=approval).raise_for_status()
        own, ref = assert_saved(c, a, p, one, card, REFRACTION, "", 1)
        assert ref["material_id"] == source["material_id"]
        before = bill(a, one)
        assert before == (len(first.requests) * 25, 0, False)
        c.post(one + "/tool-response", json=approval).raise_for_status()
        assert (
            c.post(base(p) + "/runs/activity", json=body).raise_for_status().json()["run_id"]
            == one.split("/")[-1]
        )
        assert bill(a, one) == before and len(c.get(endpoint(p)).json()["files"]) == 1
        assert RESONANCE not in str(first.packets)
        sessions.login(c, "yi")
        assert c.get(own).status_code in (403, 404)
        assert c.get(location).text == student_card["preview"]["content"]
        assert bill(b, two) == (len(second.requests) * 75, 0, False)


def test_library_reuse_and_revocation_with_other_student(tmp_path):
    sessions = Sessions()
    a, b = homes(tmp_path)
    first = scripted(search("折射"), from_passage, search("折射", "read"), from_passage)
    a = installed(a, first)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "jia")
        p, q = project(c), project(c)
        doc, raw = library(c, [p, q], REFRACTION)
        locations = []
        for pid in (p, q):
            prompt = spec("reused", "请根据讲义解释折射。", tools=["materials"])
            run = submit(c, base(pid), prompt)
            observed(c, run, "completed")
            ref = output(c, run)["sources"][0]
            assert ref["material_id"] == doc["material_id"] and ref["version"] == doc["version"]
            url = (
                base(pid)
                + f"/materials/{ref['material_id']}/versions/{ref['version']}/units/1/view"
            )
            params = {"passage_id": ref["passage_id"], "turn_id": run.split("/")[-1]}
            assert REFRACTION in c.get(url, params=params).raise_for_status().text
            locations.append((url, params))
        put_selection(
            c, base(p) + "/library-access", json={"library_ids": [], "default_library_ids": []}
        ).raise_for_status()
        url, params = locations[0]
        assert REFRACTION not in c.get(url, params=params).text
        url, params = locations[1]
        assert REFRACTION in c.get(url, params=params).raise_for_status().text
        sessions.login(c, "yi")
        r = project(c)
        lid = raw.split("/")[3]
        assert put_selection(
            c,
            base(r) + "/library-access",
            json={"library_ids": [lid], "default_library_ids": [lid]},
        ).status_code in (403, 404, 422)
        assert c.get(raw).status_code in (403, 404)
        assert c.get(url, params=params).status_code in (403, 404)
        assert not c.get("/api/status").json()["chat_model_configured"]


def test_refusal_preserves_answer_cancel_ends_task(tmp_path):
    sessions = Sessions()
    a, b = homes(tmp_path)
    first = note("折射", REFRACTION, "create")
    second = note("共振", RESONANCE, "append")
    a, b = installed(a, first), installed(b, second)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "jia")
        p = project(c)
        library(c, [p], REFRACTION)
        run = submit(c, base(p), request("折射", "create"))
        pending = observed(c, run, "waiting")["chat_runtime"]["pending"]
        reject = choice(pending, "reject")
        c.post(run + "/tool-response", json=reject).raise_for_status()
        final = observed(c, run, "completed")
        assert not final["chat_runtime"].get("effects")
        assert REFRACTION in output(c, run)["text"] and "已保存" not in output(c, run)["text"]
        assert "write_file" not in {x["name"] for x in first.packets[2]["tools"]}
        c.post(run + "/tool-response", json=reject).raise_for_status()
        assert not c.get(endpoint(p)).json()["files"]
        sessions.login(c, "yi")
        q = project(c)
        library(c, [q], RESONANCE)
        old = upload(c, q, FILE, ORIGINAL.encode()).raise_for_status().json()
        second_run = submit(c, base(q), request("共振", "append"))
        pending = observed(c, second_run, "waiting")["chat_runtime"]["pending"]
        before = bill(b, second_run)
        c.post(second_run + "/cancel").raise_for_status()
        observed(c, second_run, "canceled")
        assert c.post(second_run + "/tool-response", json=choice(pending)).status_code == 409
        assert c.get(item(q, old["file_id"])).text == ORIGINAL
        assert bill(b, second_run) == before


def test_disabled_owner_cannot_release_queued_or_approved_work(tmp_path):
    sessions = Sessions()
    a, b = homes(tmp_path)
    script = note("折射", REFRACTION, "create")
    a = installed(a, script)
    app = create_private_app([a, b], sessions)
    with TestClient(app, base_url=BASE) as c:
        sessions.login(c, "jia")
        p = project(c)
        library(c, [p], REFRACTION)
        run = submit(c, base(p), request("折射", "create"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        queued = submit(c, base(p), spec("queued", "另给一个生活例子。"))
        assert c.get(queued).json()["state"] == "queued"
        scope = bill(a, run)
        c.portal.call(app.disable, "jia")
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 403
        sessions.login(c, "yi")
        assert c.post(run + "/tool-response", json=choice(card)).status_code in (403, 404, 409)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "yi")
        project(c)
        with closing(connect(a.root)) as db:
            assert [r[0] for r in db.execute("SELECT pause_reason FROM agent_tasks")] == [
                "authorization",
                "authorization",
            ]
            assert db.execute("SELECT COUNT(*) FROM workspace_file_commits").fetchone()[0] == 0
            assert (
                db.execute(
                    "SELECT COUNT(*) FROM runtime_calls WHERE turn_id=?", (queued.split("/")[-1],)
                ).fetchone()[0]
                == 0
            )
        assert bill(a, run) == scope and len(script.requests) == 2


def test_disabled_while_model_is_returning_keeps_only_usage(tmp_path):
    from test_agent_loop import answer
    from test_task_api import Held

    sessions = Sessions()
    a, b = homes(tmp_path)
    held = Held([answer("已返回但未发布的结果。")])
    other = scripted({"text": "请画一条法线。", "citations": []})
    a, b = installed(a, held), installed(b, other, 3)
    app = create_private_app([a, b], sessions)
    with TestClient(app, base_url=BASE) as c:
        sessions.login(c, "jia")
        p = project(c)
        run = submit(c, base(p), spec("shared", "解释振幅。"))
        try:
            assert held.entered.wait(5)
            assert bill(a, run)[2] is True
            c.portal.call(app.disable, "jia")
            assert c.get(run).status_code == 403
            sessions.login(c, "yi")
            q = project(c)
            two = submit(c, base(q), spec("shared", "画光路图要准备什么？"))
            observed(c, two, "completed")
            assert "法线" in output(c, two)["text"]
            assert bill(b, two) == (75, 0, False)
        finally:
            held.release.set()
    with closing(connect(a.root)) as db:
        row = db.execute("SELECT state,pause_reason FROM agent_tasks").fetchone()
        assert tuple(row) == ("interrupted", "authorization")
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 0
        assert not any("未发布" in r for r in db.iterdump() if "study_turns" in r)
    assert len(held.requests) == 1 and bill(a, run) == (25, 0, False)


def test_restarted_approval_cannot_replace_a_newer_file(tmp_path):
    sessions = Sessions()
    a, b = homes(tmp_path)
    first = note("折射", REFRACTION, "append")
    a = installed(a, first)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "jia")
        p = project(c)
        library(c, [p], REFRACTION)
        old = upload(c, p, FILE, ORIGINAL.encode()).raise_for_status().json()
        run = submit(c, base(p), request("折射", "append"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "jia")
        continue_after_restart(c, base(p), run=run)
        newer = ORIGINAL + "手动补录折射角。\n"
        fid = seed(a.root, p, FILE, newer, version=2, file_id=old["file_id"])
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409
        assert c.get(item(p, fid, 2)).raise_for_status().text == newer
        assert c.get(item(p, fid, 3)).status_code == 404
        assert not c.get(run).json()["chat_runtime"].get("effects")
        assert len(first.requests) == 2


@pytest.mark.parametrize("problem", ["missing", "altered", "other"])
def test_invalid_source_is_not_an_approval(tmp_path, problem):
    sessions = Sessions()
    a, b = homes(tmp_path)

    def proposal(packet):
        hit = from_passage(packet)["citations"][0]
        if problem == "other":
            hit = {"passage_id": foreign["passage_id"], "quote": RESONANCE}
        elif problem == "altered":
            hit["quote"] = "光从水斜射入空气时偏向法线。"
        return call(
            "draft",
            "write_file",
            path=FILE,
            operation="create",
            content=REFRACTION[:-1] + "[1]。",
            citations=[] if problem == "missing" else [hit],
        )

    def repair(packet):
        assert any(row.get("reason") == "invalid_draft" for row in packet["tool_feedback"])
        return call(
            "correct",
            "write_file",
            path=FILE,
            operation="create",
            content=REFRACTION[:-1] + "[1]。",
            citations=from_passage(packet)["citations"],
        )

    one = scripted(search("折射"), proposal, repair)
    two = scripted(search("共振"), from_passage)
    a, b = installed(a, one), installed(b, two, 3)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "yi")
        p = project(c)
        library(c, [p], RESONANCE)
        lookup = submit(c, base(p), spec("lookup", "用讲义解释共振。", tools=["materials"]))
        observed(c, lookup, "completed")
        foreign = output(c, lookup)["sources"][0]
        before = bill(b, lookup)
        sessions.login(c, "jia")
        q = project(c)
        library(c, [q], REFRACTION)
        prompt = spec(
            "lesson", "只根据讲义整理折射的定义并保存为《复习.md》。", tools=["materials"]
        )
        run = submit(c, base(q), prompt)
        preview = observed(c, run, "waiting")["chat_runtime"]["pending"]["preview"]
        assert REFRACTION[:-1] in preview["content"] and RESONANCE not in str(preview)
        assert not c.get(endpoint(q)).json()["files"] and not c.get(run).json()["chat_runtime"].get(
            "effects"
        )
        assert len(one.requests) == 3 and bill(a, run) == (75, 0, False)
        assert bill(b, lookup) == before
        c.post(run + "/cancel").raise_for_status()


def test_no_double_debit_for_failure_duplicate_or_another_student(tmp_path):
    from native_chat import NativeScript
    from test_agent_loop import answer
    from test_native_protocol import choice as response
    from test_task_api import listing

    sessions = Sessions()
    a, b = homes(tmp_path)
    first = NativeScript([response(finish="length", content="未完成"), answer("从法线看折射角。")])
    second = NativeScript([answer("从频率出发。")])
    a, b = installed(a, first), installed(b, second, 3)
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as c:
        sessions.login(c, "jia")
        p = project(c)
        prompt = spec("request", "怎么看折射角？")
        failed = submit(c, base(p), prompt)
        assert not observed(c, failed, "failed")["chat_runtime"].get("effects")
        assert bill(a, failed) == (25, 0, False)
        assert submit(c, base(p), prompt) == failed
        assert bill(a, failed) == (25, 0, False) and len(first.requests) == 1
        sessions.login(c, "yi")
        q = project(c)
        other = submit(c, base(q), spec("request", "从哪里开始理解共振？"))
        observed(c, other, "completed")
        assert bill(b, other) == (75, 0, False)
        assert len(second.requests) == 1
        assert c.get(failed).status_code in (403, 404)
        sessions.login(c, "jia")
        retry = submit(c, base(p), prompt | {"request_id": "resend"})
        observed(c, retry, "completed")
        assert retry != failed and len(first.requests) == 2
        assert bill(a, retry) == bill(a, failed) == (25, 0, False)
        refused = submit(c, base(p), spec("cap", "试着画图。", limits={"max_microunits": 1}))
        assert observed(c, refused, "failed")["reason"] == "budget_exhausted"
        assert len(first.requests) == 2 and bill(a, refused) == (0, 0, False)
        assert sorted(t["budget"]["charged_microunits"] for t in listing(c, base(p))) == [0, 25, 25]
        assert bill(b, other) == (75, 0, False)


def test_cold_personal_snapshot_manual_assignment_and_return(tmp_path):
    """Offline drill only. No operator endpoint, live migration or implicit ownership."""
    import shutil
    import sqlite3

    from study_route.app import create_app
    from study_route.db import DATABASE
    from study_route.private_spaces import Space, _bind, provision

    old, backup, owned, restored = [
        tmp_path / name for name in ("old", "snapshot", "jia", "return")
    ]
    with TestClient(create_app(old, research_sources={}), base_url=BASE) as c:
        p = project(c)
        _, raw = library(c, [p], REFRACTION)
        file = upload(c, p, FILE, ORIGINAL.encode()).raise_for_status().json()
        url = item(p, file["file_id"])

    def hashes(root):
        assert not (root / (DATABASE + "-wal")).exists()
        files = {}
        for path in root.rglob("*"):
            assert not path.is_symlink()
            if not path.is_dir():
                assert path.is_file() and path.stat().st_nlink == 1
                files[str(path.relative_to(root))] = sha256(path.read_bytes()).hexdigest()
        return files

    saved = hashes(old)
    shutil.copytree(old, backup)
    assert saved == hashes(backup)
    sessions = Sessions()
    # The archived copy itself is never opened by a running app.
    shutil.copytree(backup, owned)
    with pytest.raises(ValueError):
        create_private_app([Space("first", owned)], sessions)
    with closing(sqlite3.connect((owned / DATABASE).as_uri() + "?immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert not db.execute("SELECT 1 FROM runtime_turns").fetchone()
        assert not db.execute("SELECT 1 FROM study_turns").fetchone()
        assert not db.execute("SELECT 1 FROM activity_runs").fetchone()
        assert not db.execute(
            "SELECT 1 FROM workspace_file_intents WHERE state IN ('prepared','reconciliation_required')"
        ).fetchone()
        for pid, fid, v, digest in db.execute(
            "SELECT project_id,file_id,version,digest FROM workspace_files"
        ):
            assert saved["workspace-files/" + pid + "/" + object_name(fid, v)] == digest
    # An operator has separately identified the owner for this synthetic copy.
    _bind(owned, "jia")
    b = Space("yi", tmp_path / "yi")
    provision(b.root, b.subject)
    with TestClient(create_private_app([Space("jia", owned), b], sessions), base_url=BASE) as c:
        sessions.login(c, "yi")
        assert c.get(raw).status_code == c.get(url).status_code == 404
        sessions.login(c, "jia")
        assert c.get(url).raise_for_status().text == ORIGINAL
        assert c.get(raw).raise_for_status().text == REFRACTION
        upload(c, p, "新笔记.md", b"new activity").raise_for_status()
        assert len(c.get(endpoint(p)).json()["files"]) == 2
    migrated = hashes(owned)
    assert migrated != saved
    shutil.copytree(backup, restored)
    assert hashes(restored) == saved
    with TestClient(create_app(restored, research_sources={}), base_url=BASE) as c:
        assert c.get(url).raise_for_status().text == ORIGINAL
        assert c.get(raw).raise_for_status().text == REFRACTION
        assert len(c.get(endpoint(p)).json()["files"]) == 1
        assert c.get("/_space/session").status_code == 404
    assert hashes(old) == hashes(backup) == saved
    assert hashes(owned) == migrated
