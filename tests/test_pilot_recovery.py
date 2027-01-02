"""Only real idle private databases can be published to a replacement slot."""

from contextlib import closing
from pathlib import Path

import pytest
from library_fixture import put_selection
from test_activity_runs import observed, submit
from test_chat_web_sources import spec
from test_pilot_entry import grant, group, login, pilot
from test_runtime_kernel import project
from test_tool_effects import choice
from test_workspace_files import base, item
from test_workspace_writes import NAME, plans, upload, write

from study_route.db import DATABASE, connect
from study_route.pilot import offline
from study_route.pilot.recovery import _inventory, backup, restore
from study_route.pilot.registry import load, report, request_stop

MATERIAL = "海风来自白天陆地和水面对阳光的不同升温速度。"
NOTE = "海风与温差\n先比较陆地和海面温度，再判断空气的运动方向。"


def slot(root, name="sun"):
    return root / "spaces" / load(root).member(name).slot


def course(c, url):
    library = "/api/source-libraries"
    lid = c.post(library, json={"name": "地理课"}).raise_for_status().json()["id"]
    owned = library + "/" + lid
    doc = (
        c.post(
            owned + "/files",
            files=[("files", ("风.txt", MATERIAL.encode())), ("paths", (None, "风.txt"))],
        )
        .raise_for_status()
        .json()[0]
    )
    assert doc["status"] == "created", doc
    access = {"library_ids": [lid], "default_library_ids": [lid]}
    put_selection(c, url + "/library-access", json=access).raise_for_status()
    path = owned + "/files/" + doc["material_id"] + "/versions/" + doc["version"] + "/original"
    return path, lid


def test_binding_real_publication_after_cold_copy(tmp_path, monkeypatch):
    root, codes = group(tmp_path)
    script = plans(write(content=NOTE))
    with monkeypatch.context() as m:
        m.setattr(offline, "respond", script)
        with pilot(root) as c:
            login(c, codes["sun"])
            pid = project(c)
            url = base(pid)
            rev = grant(c, pid)
            fid = upload(c, pid).raise_for_status().json()["file_id"]
            run = submit(c, url, spec("write", "保存在" + NAME, recipient_revision=rev))
            card = observed(c, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["operation"] == "overwrite"
            assert c.get(item(pid, fid)).content == b"local"
            with pytest.raises(ValueError):
                backup(root, "sun")
        with pytest.raises(ValueError, match="未决"):
            backup(root, "sun")
        with pilot(root) as c:
            from chat_activity_client import continue_after_restart

            login(c, codes["sun"])
            assert c.get(run).json()["chat_runtime"]["pending"] == card
            continue_after_restart(c, url, run=run)
            cmd = choice(card)
            decision = c.post(run + "/tool-response", json=cmd).raise_for_status().json()
            effects = observed(c, run, "completed")["chat_runtime"]["effects"]
            assert effects[0]["target"] == NAME and effects[0]["version"] == 2
            assert c.get(item(pid, fid, 2)).content == NOTE.encode()
            material, lid = course(c, url)
            assert c.get(material).content == MATERIAL.encode()
    with pilot(root) as c:
        login(c, codes["moon"])
        other = project(c)
        second = grant(c, other)
        observed(
            c,
            submit(c, base(other), spec("ask", "怎么看物体的方向？", recipient_revision=second)),
            "completed",
        )
        assert c.get(material).status_code in (403, 404)
    old = slot(root)
    other_root = slot(root, "moon")
    second_before = _inventory(other_root)
    before = report(root)
    token = backup(root, "sun")
    receipt = restore(root, "sun", token)
    assert slot(root) == Path(receipt["restored"]) != old
    assert receipt["counts"]["workspace_files"] == receipt["counts"]["material_versions"] == 1
    assert receipt["counts"]["material_fts"] > 0
    assert _inventory(other_root) == second_before and slot(root, "moon") == other_root
    assert report(root) == before
    assert old.exists() and (root / "backups" / token / "data" / DATABASE).is_file()
    with pilot(root) as c:
        assert c.get("/api/projects").status_code == 401
        login(c, codes["sun"])
        assert c.get(material).content == MATERIAL.encode()
        assert c.get(url + "/library-access").json()["library_ids"] == [lid]
        assert c.get(item(pid, fid, 2)).content == NOTE.encode()
        assert c.get(run).json()["chat_runtime"]["effects"] == effects
        assert c.post(run + "/tool-response", json=cmd).json() == decision
        assert report(root) == before
        assert c.get(url + "/chat-recipient").json()["revision"] == rev
        next_run = submit(
            c,
            url,
            spec(
                "more",
                "海风",
                recipient_revision=rev,
                selection={
                    "mode": "selected",
                    "library_ids": [lid],
                    "memory": True,
                    "web_requested": False,
                },
            ),
        )
        observed(c, next_run, "completed")
        response = c.get(url + "/chats/private-chat").raise_for_status().json()["messages"][-1]
        assert response["id"] == next_run.split("/")[-1] and MATERIAL in response["text"]
        (source,) = response["sources"]
        assert source["quote"] == MATERIAL and "/" + source["version"] + "/" in material
        assert "风.txt" in str(response)
        assert report(root)["charged"] > before["charged"]
        login(c, codes["moon"])
        assert other in c.get("/api/projects").text
        assert c.get(item(pid, fid, 2)).status_code in (403, 404)
        assert report(root)["students"]["moon"] == before["students"]["moon"]


def test_checkpoint_cannot_roll_back_consent_cost_login_or_revocation(tmp_path):
    root, codes = group(tmp_path)
    with pilot(root) as c:
        login(c, codes["sun"])
        pid = project(c)
        rev = grant(c, pid)
    old = backup(root, "sun")
    with pilot(root) as c:
        login(c, codes["sun"])
        observed(
            c,
            submit(c, base(pid), spec("later", "我该怎么复习？", recipient_revision=rev)),
            "completed",
        )
        grant(c, pid, False)
    usage = report(root)
    assert usage["charged"] > 0
    with pytest.raises(ValueError):
        restore(root, "sun", old)
    active = slot(root)
    latest = backup(root, "sun")
    with pytest.raises(ValueError):
        restore(root, "moon", latest)
    assert request_stop(root, "sun")
    with pytest.raises(ValueError):
        restore(root, "sun", latest)
    assert report(root)["charged"] == usage["charged"] and slot(root) == active
    with pilot(root) as c:
        assert c.post("/_space/login", data={"code": codes["sun"]}).status_code == 401
        login(c, codes["moon"])
        assert pid not in c.get("/api/projects").text


def test_missing_original_and_tampered_archive_are_distinct(tmp_path):
    root, codes = group(tmp_path)
    with pilot(root) as c:
        login(c, codes["sun"])
        pid = project(c)
        fid = upload(c, pid).raise_for_status().json()["file_id"]
    old = slot(root)
    bad = backup(root, "sun")
    (root / "backups" / bad / "data" / DATABASE).write_bytes(b"incomplete")
    with pytest.raises(ValueError):
        restore(root, "sun", bad)
    assert slot(root) == old
    current = backup(root, "sun")
    old.rename(root / "safe-copy")
    restore(root, "sun", current)
    with pilot(root) as c:
        login(c, codes["sun"])
        assert c.get(item(pid, fid)).content == b"local"


def test_invalid_owner_in_flight_and_untrusted_paths_are_never_snapshotted(tmp_path):
    root, codes = group(tmp_path)
    with pilot(root) as c:
        login(c, codes["sun"])
        pid = project(c)
        rev = grant(c, pid)
        observed(
            c,
            submit(c, base(pid), spec("start", "雨来自哪里？", recipient_revision=rev)),
            "completed",
        )
    original = slot(root)
    link = original / "foreign"
    link.symlink_to(slot(root, "moon"))
    with pytest.raises(ValueError):
        backup(root, "sun")
    link.unlink()
    with closing(connect(original)) as db, db:
        db.execute("UPDATE runtime_calls SET state='unknown'")
    with pytest.raises(ValueError):
        backup(root, "sun")
    with closing(connect(original)) as db, db:
        db.execute("UPDATE private_owner SET subject='moon'")
    with pytest.raises(ValueError, match="身份"):
        backup(root, "sun")
