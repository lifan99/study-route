from contextlib import closing

import pytest
from test_activity_runs import observed, submit
from test_app import api
from test_quiz_workflow import TEXT, setup_quiz

from zhibu.db import connect
from zhibu.materials import library, sync


class ChatAuthor:
    def __init__(self, rewrite, *, insufficient=False):
        self.rewrite = rewrite
        self.insufficient = insufficient
        self.calls = []

    def compose(self, *, name, context, **kwargs):
        assert name == "activity_chat"
        if context.get("phase") == "verify_support":
            return {
                "answers_question": True,
                "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}]
                if context["claims"] == [TEXT]
                else [],
            }
        self.calls.append(context)
        if context.get("phase") == "reformulate" or (self.insufficient and len(self.calls) == 1):
            return {"kind": "search", "query": self.rewrite}
        if not context["passages"]:
            return {"text": "Unsupported guess.", "sources": []}
        p = context["passages"][0]
        return {"text": p["text"], "sources": [{"passage_id": p["id"], "quote": p["text"]}]}


def run_chat(c, url, spec):
    endpoint = submit(c, url, {"activity": "chat", "session_id": "reader", **spec})
    observed(c, endpoint, "completed")
    return c.get(endpoint.replace("/runs/activity/", "/activities/")).raise_for_status().json()


def test_rewrite_after_colloquial_miss_cites_only_the_selected_original(tmp_path):
    model = ChatAuthor("index")
    with api(tmp_path, model) as c:
        url, q = setup_quiz(c)
        c.post(url + "/materials", files={"file": ("elsewhere.txt", b"index unrelated")})
        [mid] = q["material_ids"]
        source = c.get(url + "/materials").json()
        edition = next(m["version"] for m in source if m["id"] == mid)
        saved = run_chat(
            c, url, {"request_id": "ask", "prompt": "去哪儿翻牌子呀", "material_ids": [mid]}
        )
        ref = saved["output"]["sources"][0]
        assert (ref["material_id"], ref["version"], ref["quote"]) == (mid, edition, TEXT)
        assert [ctx["passages"] for ctx in model.calls] == [
            [],
            [{"id": ref["passage_id"], "text": TEXT}],
        ]
        assert "unrelated" not in str(model.calls)


@pytest.mark.parametrize("prompt,rewrite", [("去哪儿翻牌子呀", "zircon"), ("index", "label")])
def test_missing_or_repeated_evidence_stops_without_a_guessed_answer(tmp_path, prompt, rewrite):
    model = ChatAuthor(rewrite, insufficient=True)
    with api(tmp_path, model) as c:
        url, q = setup_quiz(c)
        c.post(url + "/materials", files={"file": ("outside.txt", b"zircon")})
        imported = c.post(
            url + "/organizer/imports", json={"source": "toy", "text": "zircon/import"}
        )
        c.post(
            url + "/organizer/memories",
            json={
                "source": "toy",
                "text": "zircon/memory",
                "enabled": True,
            },
        ).raise_for_status()
        job = run_chat(
            c,
            url,
            {
                "request_id": "gap",
                "prompt": prompt,
                "material_ids": q["material_ids"],
                "import_id": imported.json()["id"],
            },
        )
        assert job["output"]["kind"] == "insufficient_evidence"
        assert job["output"]["sources"] == [] and "依据" in job["output"]["text"]
        assert all(
            marker not in str(job["output"]) + str(model.calls)
            for marker in ("Unsupported guess.", "zircon/memory", "zircon/import")
        )
        assert len(model.calls) == 1
        assert (
            c.post(
                url + "/activities/" + job["id"] + "/display", json={"delivery": "delivered"}
            ).status_code
            == 422
        )
        assert c.get(url).json()["turns"] == []


@pytest.mark.parametrize(
    "reply", ["uncited", "bad_quote", "outside", "another_search", "unsupported"]
)
def test_unverified_or_unfinished_reply_after_rewrite_returns_only_a_gap(tmp_path, reply):
    class Unverified(ChatAuthor):
        def compose(self, *, context, **kwargs):
            if context["phase"] == "reformulate":
                return super().compose(context=context, **kwargs)
            self.calls.append(context)
            pid = context["passages"][0]["id"]
            return {
                "uncited": {"text": "Unsupported guess.", "sources": []},
                "bad_quote": {
                    "text": "Unsupported guess.",
                    "sources": [{"passage_id": pid, "quote": "invented citation"}],
                },
                "outside": {
                    "text": "Unsupported guess.",
                    "sources": [{"passage_id": "foreign", "quote": TEXT}],
                },
                "another_search": {"kind": "search", "query": "label"},
                "unsupported": {
                    "kind": "insufficient_evidence",
                    "text": "Unsupported guess.",
                    "sources": [],
                },
            }[reply]

    model = Unverified("index")
    with api(tmp_path, model) as c:
        url, q = setup_quiz(c)
        job = run_chat(
            c,
            url,
            {
                "request_id": "limited",
                "prompt": "去哪儿翻牌子呀",
                "material_ids": q["material_ids"],
            },
        )
        assert job["output"]["kind"] == "insufficient_evidence" and not job["output"]["sources"]
        assert "Unsupported guess." not in job["output"]["text"]
        assert len(model.calls) == 2


def test_answer_to_clarification_remains_searchable_after_a_long_initial_prompt(tmp_path):
    class Clarify(ChatAuthor):
        def compose(self, *, context, **kwargs):
            if context["phase"] == "verify_support":
                return super().compose(context=context, **kwargs)
            if not context["clarifications"]:
                return {"kind": "clarification"}
            if not context["passages"]:
                return {"kind": "insufficient_evidence"}
            return super().compose(context=context, **kwargs)

    with api(tmp_path, Clarify("unused")) as c:
        url, q = setup_quiz(c)
        # The FTS query admits 64 distinct terms. The newest answer supplies the term that matters.
        prompt = " ".join(f"zzword{i}" for i in range(80))
        endpoint = submit(
            c,
            url,
            {
                "activity": "chat",
                "request_id": "long",
                "prompt": prompt,
                "material_ids": q["material_ids"],
            },
        )
        waiting = observed(c, endpoint, "waiting")
        c.post(
            endpoint + "/answer", json={"after": waiting["last_seq"], "answer": "index"}
        ).raise_for_status()
        observed(c, endpoint, "completed")
        job = c.get(endpoint.replace("/runs/activity/", "/activities/")).json()
        assert job["output"]["kind"] == "answer" and job["output"]["sources"][0]["quote"] == TEXT


def test_rebuild_leaves_stale_postings_out_and_archive_blocks_a_queued_run(tmp_path):
    model = ChatAuthor("index")
    with api(tmp_path, model) as c:
        url, q = setup_quiz(c)
        other = c.post(
            url + "/materials", files={"file": ("unused.txt", b"another historical edition")}
        ).json()
        spec = {"request_id": "original", "material_ids": q["material_ids"], "prompt": "index"}
        first = run_chat(c, url, spec)["output"]["sources"][0]
        c.post(url + "/materials", files={"file": ("index.txt", b"updated")}).raise_for_status()
        c.post(url + "/materials", files={"file": ("unused.txt", b"updated")}).raise_for_status()
        with closing(connect(tmp_path)) as db, db:
            sync.rebuild(db, url.rsplit("/", 1)[1])
    with api(tmp_path, model) as c:
        follow = spec | {
            "request_id": "follow",
            "prompt": "去哪儿翻牌子呀",
        }
        with closing(connect(tmp_path)) as db:
            assert not db.execute(
                """SELECT 1 FROM material_fts f JOIN material_passages p
                ON p.passage_rowid=f.rowid WHERE p.material_id=? AND p.version=?""",
                (other["id"], other["version"]),
            ).fetchone()

        # A current request admitted just before an archive cannot use the removed source.
        pid = url.rsplit("/", 1)[1]
        queued = (
            c.post(
                url + "/activities",
                json={
                    "activity": "chat",
                    "session_id": "reader",
                    **follow,
                    "request_id": "before-archive",
                },
            )
            .raise_for_status()
            .json()
        )
        with closing(connect(tmp_path)) as db, db:
            sid = sync.register(db, pid, "folder", str(tmp_path), 3600)
            db.execute(
                "INSERT INTO source_members VALUES(?,?,?,1)",
                (first["material_id"], sid, "index.txt"),
            )
            sync.archive(db, sid)
        count = len(model.calls)
        failed = c.post(url + "/activities/" + queued["id"] + "/advance").raise_for_status().json()
        assert failed["state"] == "failed" and not failed["output"] and len(model.calls) == count
        with closing(connect(tmp_path)) as db:
            assert not db.execute(
                """SELECT 1 FROM material_fts f JOIN material_passages p
                ON p.passage_rowid=f.rowid WHERE p.material_id=?""",
                (first["material_id"],),
            ).fetchone()


@pytest.mark.parametrize("resource", ["material", "attachment", "memory"])
def test_revocation_after_second_lookup_prevents_sending_context_to_the_model(
    tmp_path, monkeypatch, resource
):
    from zhibu.activities import chat

    model = ChatAuthor("index")
    with api(tmp_path, model) as c:
        url, q = setup_quiz(c)
        pid = url.rsplit("/", 1)[1]
        [mid] = q["material_ids"]
        attachment = c.post(
            url + "/attachments?session_id=reader",
            files={"file": ("tmp.txt", b"attachment marker")},
        ).json()
        with closing(connect(tmp_path)) as db, db:
            sid = sync.register(db, pid, "folder", str(tmp_path), 3600)
            db.execute("INSERT INTO source_members VALUES(?,?,?,1)", (mid, sid, "index.txt"))
        memory = c.post(
            url + "/organizer/memories",
            json={"source": "test", "text": "memory marker", "enabled": True},
        ).json()
        encoded = chat.encode_context
        revoked = []

        def revoke_after_lookup(context):
            if context.get("phase") == "answer" and context["passages"] and not revoked:
                # At this boundary the new passage has been read and the read transaction closed.
                revoked.append(True)
                with closing(connect(tmp_path)) as db, db:
                    if resource == "material":
                        sync.archive(db, sid)
                    elif resource == "attachment":
                        db.execute(
                            "UPDATE activity_attachments SET expires_at=0 WHERE id=?",
                            (attachment["id"],),
                        )
                    else:
                        c.patch(
                            url + "/organizer/memories/" + memory["id"], json={"enabled": False}
                        ).raise_for_status()
            return encoded(context)

        monkeypatch.setattr(chat, "encode_context", revoke_after_lookup)
        endpoint = submit(
            c,
            url,
            {
                "request_id": "revoked",
                "activity": "chat",
                "prompt": "去哪儿翻牌子呀",
                "session_id": "reader",
                "material_ids": [mid],
                "attachment_ids": [attachment["id"]],
            },
        )
        failed = observed(c, endpoint, "failed")
        assert revoked and failed["reason"] == "scope_changed"
        assert c.get(endpoint.replace("/runs/activity/", "/activities/")).json()["output"] == {}
        assert len(model.calls) == 1 and not model.calls[0]["passages"]


def test_same_name_replacement_retires_old_backlinks_without_erasing_the_answer(tmp_path):
    model = ChatAuthor("index")
    with api(tmp_path, model) as c:
        url, q = setup_quiz(c)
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
        assert saved["output"] == parent["output"]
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
