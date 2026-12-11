"""Kill each waiting book process, then verify chapter receipts, history and authorized practice."""

import json
import multiprocessing
from contextlib import closing

from e2e.study_provider import provider
from fastapi.testclient import TestClient
from test_agent import envelope
from test_quiz_workflow import OPTIONS, TEXT, setup_quiz
from test_runtime_kernel import BASE, observed, urls

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.db import connect


def application(root, model, grants=lambda *_: True, **kwargs):
    return create_app(root, model, research_sources={}, activity_permits=grants, **kwargs)


def waiting_process(root, endpoint, saved, pipe):
    model = OpenAICompatibleModel(base_url=endpoint, model="fixed")
    with TestClient(application(root, model, book_v2=saved is None), base_url=BASE) as c:
        if saved is None:
            old, req = setup_quiz(c)
            card = c.get(old).json()["question"]
            spec = {
                "activity": "book",
                "request_id": "book",
                "prompt": "Index",
                "tools": ["materials"],
                "objective_id": card["objective_id"],
                "session_id": "reader",
                "question_id": card["question_id"],
                "material_ids": req["material_ids"],
            }
            tid = c.post(old + "/activities", json=spec).raise_for_status().json()["id"]
        else:
            old, req, tid, wait = saved
            run = old + "/runs/activity/" + tid
            assert c.get(run).json()["last_seq"] == wait["last_seq"]
            cmd = {"after": wait["last_seq"], "artifact_revision": wait["artifact_revision"]}
            first = c.post(run + "/confirm-proposal", params=cmd).raise_for_status().json()
            assert c.post(run + "/confirm-proposal", params=cmd).json() == first
        new = urls(old.rsplit("/", 1)[1])[1]
        wait = observed(c, new + "/turns/" + tid, "waiting_input")
        pipe.send((old, req, tid, wait))
        multiprocessing.Event().wait(45)


def stop_at_wait(root, endpoint, previous=None):
    ctx = multiprocessing.get_context("spawn")
    recv, send = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=waiting_process, args=(root, endpoint, previous, send))
    proc.start()
    try:
        assert recv.poll(20)
        saved = recv.recv()
        proc.kill()
        proc.join(5)
        assert proc.exitcode and proc.exitcode < 0
        return saved
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        recv.close()
        send.close()


def test_restart_both_waits_then_retry_only_gap(tmp_path):
    chapters = []

    def reply(name, packet):
        ctx = json.loads(packet["messages"][-1]["content"])
        if name == "book_outline":
            return 200, envelope({"title": "Index", "chapters": ["one", "two"]})
        if name == "quiz_question":
            return 200, envelope(
                {
                    "prompt": "Find the index",
                    "options": OPTIONS,
                    "answers": ["A"],
                    "rubric": "PRIVATE-RULE",
                    "source_id": ctx["passages"][0]["id"],
                    "quote": TEXT,
                }
            )
        assert name == "book_chapter"
        chapters.append(ctx["chapter"])
        if chapters == ["one"]:
            return 429, {}
        return 200, envelope(
            {
                "text": "body " + ctx["chapter"],
                "sources": [{"passage_id": ctx["passages"][0]["id"], "quote": TEXT}],
            }
        )

    with provider(reply) as (model, calls):
        first = stop_at_wait(tmp_path, model._base_url)
        assert first[-1]["allowed_actions"] == ["confirm-proposal", "cancel"] and calls == []
        old, req, tid, wait = stop_at_wait(tmp_path, model._base_url, first)
        assert wait["artifact_revision"] == 2 and wait["wait_id"] != first[-1]["wait_id"]
        assert calls == ["book_outline"]
        grants = [True]
        with TestClient(application(tmp_path, model, lambda *_: grants[0]), base_url=BASE) as c:
            run = old + "/runs/activity/" + tid
            details = old + "/activities/" + tid
            url = urls(old.rsplit("/", 1)[1])[1] + "/turns/" + tid
            assert c.get(url).json() == wait
            for _ in range(2):
                assert c.get(details).json()["output"]["chapters"] == []
            assert c.post(details + "/edits/undo", params={"revision": 2}).status_code == 409
            assert (
                c.post(
                    run + "/confirm", params={"after": wait["last_seq"], "artifact_revision": 1}
                ).status_code
                == 409
            )
            assert calls == ["book_outline"]
            cmd = {"after": wait["last_seq"], "artifact_revision": 2}
            accepted = c.post(run + "/confirm", params=cmd).raise_for_status().json()
            partial = observed(c, url, "completed")
            assert c.post(run + "/confirm", params=cmd).json() == accepted
            assert partial["allowed_actions"] == ["retry-partial"] and chapters == ["one", "two"]
            oldrev = partial["artifact_revision"]
            second = partial["artifact"]["chapters"][1]
            assert second["text"] == "body two" and second["sources"][0]["quote"] == TEXT
            c.post(
                run + "/retry", params={"after": partial["last_seq"], "artifact_revision": oldrev}
            ).raise_for_status()
            final = observed(c, url, "completed")
            assert chapters == ["one", "two", "one"] and final["artifact"]["chapters"][1] == second
            assert c.get(details, params={"revision": oldrev}).json()["workflow_state"] == "partial"
            assert c.get(details + "/download", params={"revision": oldrev}).status_code == 422
            assert c.get(details + "/download").status_code == 200
            ledger = c.get(url + "/calls").json()["calls"]
            assert len(ledger) == 4 and all(v["attempts"] == 1 for v in ledger)
            ref = second["sources"][0]
            note = (
                c.post(
                    old + "/annotations",
                    json={
                        "source": {
                            "material_id": ref["material_id"],
                            "version": ref["version"],
                            "unit": ref["page"],
                            "passage_id": ref["passage_id"],
                        },
                        "text": "old note",
                    },
                )
                .raise_for_status()
                .json()
            )
            edited = (
                c.post(details + "/edits/preview", json={"chapter": 1, "text": "edited body"})
                .raise_for_status()
                .json()
            )
            updated = c.post(details + "/edits/apply", json=edited).raise_for_status().json()
            assert c.get(url).json()["artifact"] == updated["output"]
            assert (
                c.get(details, params={"revision": final["artifact_revision"]}).json()["output"][
                    "chapters"
                ][1]
                == second
            )
            c.post(
                details + "/edits/undo", params={"revision": updated["revision"]}
            ).raise_for_status()
            assert c.get(details).json()["output"]["chapters"][1] == second
            assert any(a["id"] == note["id"] for a in c.get(old + "/annotations").json())
            with closing(connect(tmp_path)) as db:
                assert db.execute("SELECT count(*) FROM learning_lessons").fetchone()[0] == 0
            for delivery in ("uncertain", "delivered", "delivered"):
                c.post(
                    details + "/display",
                    json={
                        "delivery": delivery,
                        "open_id": "opening",
                        "session_id": "reader",
                        "index": 1,
                        "revision": final["artifact_revision"],
                    },
                ).raise_for_status()
            with closing(connect(tmp_path)) as db:
                assert (
                    db.execute(
                        "SELECT count(*) FROM learning_lessons WHERE delivered_at IS NOT NULL"
                    ).fetchone()[0]
                    == 1
                )
            check = details + "/chapters/1/quizzes"
            body = req | {"count": 1, "question_types": ["choice"]}
            grants[0] = False
            assert c.post(check, json=body).status_code == 403
            grants[0] = True
            extraneous = c.post(
                old + "/materials", files={"file": ("other.txt", b"unrelated template")}
            ).json()["id"]
            assert (
                c.post(check, json=body | {"template_material_id": extraneous}).status_code == 422
            )
            assert calls.count("quiz_question") == 0
            paper = c.post(check, json=body).raise_for_status().json()
            assert "PRIVATE-RULE" not in str(paper)
            grants[0] = False
            assert c.post(check, json=body).raise_for_status().json() == paper
            assert calls.count("quiz_question") == 1 and c.get(old).json()["turns"] == []
