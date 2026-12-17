import json
from contextlib import closing

import pytest
from chat_activity_client import (
    answer_wait,
    chat_client,
    clarification,
    continue_after_restart,
    prepare_chat,
    search_index,
)
from test_activity_runs import observed, submit
from test_chat_tool_planning import ModelScript
from test_quiz_workflow import TEXT

from study_route.db import connect
from study_route.materials import library, sync


def run_chat(c, url, spec):
    endpoint = submit(c, url, {"activity": "chat", "session_id": "reader", **spec})
    observed(c, endpoint, "completed")
    return c.get(endpoint.replace("/runs/activity/", "/activities/")).raise_for_status().json()


def test_rewrite_after_colloquial_miss_cites_only_the_selected_original(tmp_path):
    url, q = prepare_chat(tmp_path)
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, q["material_ids"], script=script) as c:
        c.post(
            url + "/materials", files={"file": ("elsewhere.txt", b"index unrelated")}
        ).raise_for_status()
        (mid,) = q["material_ids"]
        edition = next(m["version"] for m in c.get(url + "/materials").json() if m["id"] == mid)
        saved = run_chat(
            c, url, dict(request_id="ask", prompt="去哪儿翻牌子呀", material_ids=[mid])
        )
        (ref,) = saved["output"]["sources"]
        assert (ref["material_id"], ref["version"], ref["quote"]) == (mid, edition, TEXT)
        assert not script.packets[0]["passages"]
        assert script.packets[1]["searches"] == ["index"]
        assert all("unrelated" not in str(packet) for packet in script.packets)


def test_missing_evidence_cannot_borrow_an_unselected_file(tmp_path):
    url, q = prepare_chat(tmp_path)

    def plan(packet, script):
        if packet["searches"]:
            return None
        return {"tool": "search_materials", "arguments": {"query": "zircon"}}

    script = ModelScript(plan)
    with chat_client(tmp_path, url, q["material_ids"], script=script) as c:
        c.post(url + "/materials", files={"file": ("outside.txt", b"zircon")}).raise_for_status()
        job = run_chat(
            c,
            url,
            {"prompt": "去哪儿翻牌子呀", "material_ids": q["material_ids"], "request_id": "gap"},
        )
        assert job["output"]["kind"] == "insufficient_evidence" and not job["output"]["sources"]
        assert script.stages == ["decide", "decide"] and all(
            not p["passages"] for p in script.packets
        )
        assert (
            c.post(
                url + "/activities/" + job["id"] + "/display", json={"delivery": "delivered"}
            ).status_code
            == 422
        )


@pytest.mark.parametrize(
    "reply", ["uncited", "bad_quote", "outside", "another_search", "unsupported"]
)
def test_unverified_or_unfinished_reply_after_rewrite_cannot_publish(tmp_path, reply):
    url, q = prepare_chat(tmp_path)

    def answer(packet):
        ref = {"passage_id": packet["passages"][0]["id"], "quote": TEXT}
        if reply == "another_search":
            return {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "label"},
            }
        if reply == "unsupported":
            return {"kind": "insufficient"}
        refs = {
            "uncited": [],
            "bad_quote": [ref | {"quote": "invented citation"}],
            "outside": [ref | {"passage_id": "foreign"}],
        }
        return {"text": "Unsupported guess.", "citations": refs[reply]}

    script = ModelScript(search_index, answer=answer)
    with chat_client(tmp_path, url, q["material_ids"], script=script) as c:
        endpoint = submit(
            c,
            url,
            dict(
                activity="chat",
                prompt="去哪儿翻牌子呀",
                request_id="limited",
                material_ids=q["material_ids"],
            ),
        )
        page = observed(c, endpoint, "completed")
        out = c.get(endpoint.replace("/runs/activity/", "/activities/")).json()["output"]
        assert out["kind"] == "insufficient_evidence" and not out["sources"]
        assert "Unsupported guess." not in str(out)
        assert script.stages == ["decide"] * (3 if reply == "unsupported" else 2)
        if reply == "another_search":
            assert page["reason"] == "unverified_evidence"
            assert script.packets[-1]["searches"] == ["index"]


def test_answer_to_clarification_remains_searchable_after_a_long_initial_prompt(tmp_path):
    url, q = prepare_chat(tmp_path)

    def plan(packet, script):
        if not clarification(packet):
            return {
                "tool": "ask_user",
                "arguments": {"questions": [{"question_id": "detail", "text": "Which term?"}]},
            }
        if not packet["searches"]:
            return {"tool": "search_materials", "arguments": {"query": clarification(packet)}}
        return None

    script = ModelScript(plan)
    with chat_client(tmp_path, url, q["material_ids"], script=script) as c:
        run = submit(
            c,
            url,
            dict(
                activity="chat",
                request_id="long",
                prompt=" ".join(f"zzword{i}" for i in range(80)),
                material_ids=q["material_ids"],
            ),
        )
        observed(c, run, "waiting")
        answer_wait(c, run, "index").raise_for_status()
        observed(c, run, "completed")
        out = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert out["sources"][0]["quote"] == TEXT and script.packets[-2]["searches"] == ["index"]


def test_rebuild_leaves_stale_postings_out_and_archive_blocks_a_queued_run(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    external = tmp_path / "source"
    external.mkdir()
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(external))
    tmp_path = tmp_path / "instance"
    tmp_path.mkdir()
    from test_app import api

    url, q = prepare_chat(tmp_path)
    pid = url.rsplit("/", 1)[1]
    (mid,) = q["material_ids"]
    with api(tmp_path) as c:
        other = (
            c.post(url + "/materials", files={"file": ("other.txt", b"ancient edition")})
            .raise_for_status()
            .json()
        )
        c.post(
            url + "/materials", files={"file": ("other.txt", b"current edition")}
        ).raise_for_status()
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, [mid], script=script, start_worker=False) as c:
        run = submit(
            c,
            url,
            dict(
                activity="chat",
                prompt="index",
                material_ids=[mid],
                request_id="queued",
                session_id="session",
            ),
        )
        assert c.get(run).json()["state"] == "queued"
    with closing(connect(tmp_path)) as db, db:
        sync.rebuild(db, pid)
        assert not db.execute(
            """SELECT 1 FROM material_fts f JOIN material_passages p
            ON p.passage_rowid=f.rowid WHERE p.material_id=? AND p.version=?""",
            (other["id"], other["version"]),
        ).fetchone()
        sid = sync.register(db, pid, "folder", str(external), 3600)
        db.execute("INSERT INTO source_members VALUES(?,?,?,1)", (mid, sid, "index.txt"))
        sync.archive(db, sid)
        assert not db.execute(
            """SELECT 1 FROM material_fts f JOIN material_passages p
            ON p.passage_rowid=f.rowid WHERE p.material_id=?""",
            (mid,),
        ).fetchone()
    with chat_client(tmp_path, url, [mid], script=script) as c:
        continue_after_restart(c, url, session="session", run=run)
        page = observed(c, run, "failed")
        assert page["reason"] == "scope_changed" and not script.stages


@pytest.mark.parametrize("resource", ["material", "attachment", "memory"])
def test_revocation_after_lookup_prevents_the_next_model_send(tmp_path, monkeypatch, resource):
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    external = tmp_path / "source"
    external.mkdir()
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", str(external))
    tmp_path = tmp_path / "instance"
    tmp_path.mkdir()
    from study_route.agent.chat_model import ChatModelGateway

    url, q = prepare_chat(tmp_path)
    pid = url.rsplit("/", 1)[1]
    (mid,) = q["material_ids"]
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, [mid], script=script, private=True) as c:
        attachment = (
            c.post(
                url + "/attachments?session_id=reader",
                files={"file": ("tmp.txt", b"attachment marker")},
            )
            .raise_for_status()
            .json()
        )
        memory = (
            c.post(
                url + "/organizer/memories",
                json={"source": "test", "text": "memory marker", "enabled": True},
            )
            .raise_for_status()
            .json()
        )
        with closing(connect(tmp_path)) as db, db:
            sid = sync.register(db, pid, "folder", str(external), 3600)
            db.execute("INSERT INTO source_members VALUES(?,?,?,1)", (mid, sid, "index.txt"))
        decide = ChatModelGateway.decide
        changed = []

        def revoke(gate, packet, **kwargs):
            if packet["facts"]["passages"] and not changed:
                changed.append(resource)
                if resource == "memory":
                    c.patch(
                        url + "/organizer/memories/" + memory["id"],
                        json={"enabled": False, "version": memory["version"]},
                    ).raise_for_status()
                else:
                    with closing(connect(tmp_path)) as db, db:
                        if resource == "material":
                            sync.archive(db, sid)
                        else:
                            db.execute(
                                "UPDATE activity_attachments SET expires_at=0 WHERE id=?",
                                (attachment["id"],),
                            )
            return decide(gate, packet, **kwargs)

        monkeypatch.setattr(ChatModelGateway, "decide", revoke)
        run = submit(
            c,
            url,
            dict(
                activity="chat",
                prompt="index",
                session_id="reader",
                request_id="revoked",
                material_ids=[mid],
                attachment_ids=[attachment["id"]],
            ),
        )
        failed = observed(c, run, "failed")
        assert changed == [resource] and failed["reason"] == "scope_changed"
        assert not c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert script.stages == ["decide"] and not script.packets[0]["passages"]


def test_same_name_replacement_retires_old_backlinks_without_erasing_the_answer(tmp_path):
    url, q = prepare_chat(tmp_path)
    with chat_client(tmp_path, url, q["material_ids"]) as c:
        mid = q["material_ids"][0]
        parent = run_chat(c, url, {"request_id": "old", "material_ids": [mid], "prompt": "index"})
        [source] = parent["output"]["sources"]
        prefix = f"{url}/materials/{mid}/versions/"
        old = prefix + source["version"]
        assert c.get(old + "/original").status_code == 200

        contents = b"new index label"
        new = c.post(url + "/materials", files={"file": ("index.txt", contents)})
        assert new.status_code == 201, new.text
        updated = new.json()
        assert updated["id"] == mid and updated["version"] != source["version"]
        assert c.get(prefix + updated["version"] + "/original").content == contents

        for endpoint in ("/original", "/units/1", "/units/1/view"):
            response = c.get(old + endpoint)
            assert response.status_code == 409, response.text
            assert "来源已更新" in response.text
            assert contents not in response.content
        saved = c.get(url + "/activities/" + parent["id"]).raise_for_status().json()
        assert saved["output"]["kind"] == "insufficient_evidence" and not saved["output"]["sources"]
        assert TEXT not in saved["output"]["text"]
        with closing(connect(tmp_path)) as db:
            raw = db.execute(
                "SELECT output FROM activity_runs WHERE id=?", (parent["id"],)
            ).fetchone()
            assert json.loads(raw[0]) == parent["output"]
        reply = c.post(
            url + "/runs/activity",
            json={
                "activity": "chat",
                "request_id": "stale",
                "session_id": "reader",
                "parent_run_id": parent["id"],
                "material_ids": [mid],
                "prompt": "index",
            },
        )
        assert reply.status_code == 409
        with closing(connect(tmp_path)) as db:
            assert not library.search(
                db, url.rsplit("/", 1)[1], [mid], "index", editions={mid: source["version"]}
            )
