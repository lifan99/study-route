"""Real chat receipts and synthetic format changes, independent of debug traces."""

import json
import sqlite3
from contextlib import closing

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model, simple
from evaluation.fixed_model import tool as request_tool
from evaluation.test_chat import wait
from evaluation.test_diagnosis import QUOTE, book, miss, run_chat, search_first
from evaluation.test_journal import root as root
from evaluation.test_metrics import seal
from evaluation.test_policy import case as case
from evaluation.test_sandbox import card

from evals import evidence
from evals.chat import Chat
from evals.checks import assess
from evals.diagnosis import explain
from evals.evidence import collect
from evals.probes import search_pair
from evals.sandbox import instance


def test_missing_is_not_empty():
    from evals.product_reader import decode_read

    assert decode_read({"refs": []}) == {"state": "empty", "hits": []}
    for value in ({"sources": []}, {"refs": None}, {"refs": [{}]}, {"refs": [None]}):
        assert decode_read(value) == {"state": "unsupported"}
    assert decode_read({"refs": [], "information": {"status": "unavailable"}}) == {
        "state": "unavailable"
    }


def test_page_status_must_agree_with_count_and_locators():
    from evals.product_reader import decode_read

    page = dict(material_id="m", version="v", page=2, view="text")
    hit = dict(material_id="m", version="v", page=2, passage_id="p")
    text = dict(status="text", passage_count=1, page_ref=page)
    assert decode_read(dict(refs=[hit], information=text)) == dict(state="found", hits=[hit])
    assert decode_read(
        dict(refs=[], information=dict(text, status="no_text", passage_count=0))
    ) == dict(state="empty", hits=[])
    assert decode_read(
        dict(refs=[hit], information=dict(text, status="vision_unavailable"))
    ) == dict(state="found", hits=[hit])
    for refs, info in (
        ([], {"status": "new_status"}),
        ([], {"status": None}),
        ([], {"status": "text", "passage_count": 1}),
        ([], {"status": "text", "passage_count": 0}),
        ([hit], {"status": "text"}),
        ([hit], dict(text, passage_count=True)),
        ([hit], dict(text, passage_count=2)),
        ([hit], dict(text, status="no_text")),
        ([hit], dict(text, status="unavailable")),
        ([hit], dict(text, page_ref=dict(page, version="other"))),
        ([hit], dict(text, page_ref=dict(page, page=1))),
        ([hit], dict(text, page_ref=dict(page, material_id="other"))),
        ([], {"passage_count": 1}),
    ):
        assert decode_read(dict(refs=refs, information=info)) == dict(state="unsupported"), info


def test_only_completed_visible_receipts_can_prove_a_hit_or_miss():
    from evals.product_reader import read_steps

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runtime_calls(turn_id,step,state,checkpoint)")
        hit = dict(passage_id="p", page=1, material_id="m", version="v")
        db.executemany(
            "INSERT INTO runtime_calls VALUES(?,?,?,?)",
            [
                ("other", "search.1", "completed", "[]"),
                ("run", "search.1", "completed", json.dumps([dict(hit, summary="secret")])),
                ("run", "read.1", "completed", '{"sources":[]}'),
                ("run", "read.2", "completed", '{"refs":[]}'),
                ("run", "search.2", "prepared", "[]"),
                ("run", "search.3", "completed", None),
                ("run", "external.1", "completed", '{"status":"found","sources":[]}'),
                ("run", "external.2", "completed", '{"status":"unavailable","hits":[]}'),
                ("run", "external.3", "completed", '{"status":"unavailable","sources":[]}'),
                ("run", "read.3", "completed", '{"refs":null}'),
                ("run", "write.1", "completed", '{"status":"denied"}'),
                ("run", "read.4", "completed", '{"refs":[],"refs":[null]}'),
            ],
        )
        result = read_steps(db, "run", "visible")
        rows = result["receipts"]
        assert rows["search.1"] == {"state": "found", "hits": [hit]}
        assert rows["read.2"] == {"state": "empty", "hits": []}
        assert rows["external.2"] == {"state": "unavailable", "hits": []}
        assert "hits" not in rows["external.3"]
        assert rows["write.1"] == {"state": "denied"}
        for step in ("search.2", "search.3"):
            assert rows[step] == {"state": "unrecorded"}
        for step in ("read.1", "read.3", "read.4", "external.1"):
            assert rows[step] == {"state": "unsupported"}
        for state in ("denied", "version_changed"):
            assert read_steps(db, "run", state) == {"state": state, "actions": [], "receipts": {}}
        assert read_steps(db, "absent", "visible")["state"] == "unrecorded"


@pytest.mark.parametrize(
    "reply, layer", [(simple, "planning"), (miss, "retrieval"), (search_first, "response")]
)
def test_actual_search_and_answer_are_separate(root, case, reply, layer):
    item = book(case)
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(reply) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        verdict = assess(item, (f,))
        assert verdict.independent == "fail"
        assert explain(item, (f,), verdict, {})["first_layer"] == layer
        if reply is simple:
            assert not f.tools
        elif reply is miss:
            assert f.tools[0]["status"] == "empty" and f.tools[0]["hits"] == []
        else:
            assert f.tools[0]["status"] == "found" and f.tools[0]["hits"][0]["page"] == 2
            (answer,) = [s for s in f.sent if s["step_id"] == "plan.1"]
            assert answer["evidence"][0]["matches"]
            hit_only = f.model_copy(
                update={
                    "sent": tuple(
                        s | {"evidence": []} if s["step_id"] == "plan.1" else s for s in f.sent
                    )
                }
            )
            assert explain(item, (hit_only,), verdict, {})["first_layer"] == "projection"
            # A window without enough provenance is not proof of a dropped passage.
            unlinked = answer["evidence"][0] | {"ref": None, "revision": None, "matches": []}
            unknown = f.model_copy(
                update={
                    "sent": tuple(
                        s | {"evidence": [unlinked]} if s["step_id"] == "plan.1" else s
                        for s in f.sent
                    )
                }
            )
            assert explain(item, (unknown,), verdict, {})["first_layer"] == "unknown"
            app.client.put(
                f"/api/projects/{app.project_id}/chat-library-selection/{app.session_id}",
                json={"mode": "none", "library_ids": []},
            ).raise_for_status()
            hidden = collect(app, f.run_id, j.read(key))
            assert QUOTE not in hidden.model_dump_json()
            assert not hidden.delivery["visible"] and all(not s["evidence"] for s in hidden.sent)
            assert all("hits" not in t for t in hidden.tools)


def _read_page(packet):
    if packet["stage"] == "decide":
        results = packet["tool_results"]
        if not results:
            return request_tool("kb_files")
        if len(results) == 1:
            return request_tool(
                "read_material_page", material_id=results[0]["data"]["files"][0]["id"], page=2
            )
    return {"kind": "insufficient"}


@pytest.mark.parametrize(
    "reply, receipt",
    [
        (miss, {"sources": []}),
        (_read_page, {"refs": [], "information": {"status": "text", "passage_count": 1}}),
        (_read_page, {"refs": [], "information": {"status": "new_status"}}),
    ],
)
def test_unsupported_receipt_preserves_failure_without_blame_or_probe(
    root, case, monkeypatch, reply, receipt
):
    item = book(case)
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(reply) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        original = run_chat(app)
        step = original.tools[-1]["step"]
        if reply is _read_page:
            assert original.tools[-1]["tool"] == "read_material_page"
            assert original.tools[-1]["hits"][0]["page"] == 2
        # Simulate an upgraded receipt schema on the read-only adapter boundary.
        with evidence._database(app.root) as db, closing(sqlite3.connect(":memory:")) as changed:
            changed.execute(
                "CREATE TABLE runtime_calls(turn_id,step,state,checkpoint,generation,attempts)"
            )
            changed.executemany(
                "INSERT INTO runtime_calls VALUES(?,?,?,?,?,?)",
                db.execute(
                    "SELECT turn_id,step,state,checkpoint,generation,attempts FROM runtime_calls WHERE turn_id=?",
                    (original.run_id,),
                ),
            )
            changed.execute(
                "UPDATE runtime_calls SET checkpoint=? WHERE step=?", (json.dumps(receipt), step)
            )
            monkeypatch.setattr(evidence, "_database", lambda _: changed)
            f = collect(app, original.run_id, j.read(key))
        verdict = assess(item, (f,))
        assert verdict.independent == "fail"
        diagnosis = explain(item, (f,), verdict, {})
        assert diagnosis["first_layer"] == "unknown" and not diagnosis["eligible"]
        assert "hits" not in f.tools[-1] and f.tools[-1]["status"] == "unsupported"
    assert search_pair(app, item, f)["status"] == "skipped"


def test_failed_answer_does_not_erase_or_repeat_append(root, case):
    item = card(
        case,
        "H03",
        tools=["write_file"],
        fault="before_answer",
        files=[dict(ref="note", name="进度.md", text="seed")],
    )
    j, (key,), profile = fixed_batch(root, item)

    def append(packet):
        if packet["stage"] == "decide" and not packet["tool_results"]:
            return request_tool(
                "write_file", operation="append", path="进度.md", content="added", citations=[]
            )
        return simple(packet)

    with (
        fixed_model(append) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, j, key)
        run = chat.send("追加到进度.md", "save")
        wait(app, run, "failed")
        assert chat.send("追加到进度.md", "save") == run
        for _ in range(2):
            f = collect(app, run, j.read(key))
            (saved,) = f.delivery["files"]
            assert saved["verified"] and saved["version"] == 2 and saved["text"] == "seedadded"
            assert f.tools[0]["status"] == "applied"
            assert f.tools[0]["effect_id"] == saved["effect_id"]


def test_verified_delivery_without_optional_diagnostics(root, case):
    item = card(case)
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(simple) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        assert f.delivery["answer"] == "普通回答。"
        no_diagnostics = f.model_copy(update={"product": f.product | {"actions": []}})
        assert seal(j, item, key, no_diagnostics).independent == "pass"


@pytest.mark.parametrize("corruption", ["changed", "missing", "malformed_result"])
def test_same_fingerprint_on_unrelated_dispatch_is_not_evidence(root, case, corruption):
    item = card(case)
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(simple) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        events = {r["event"]: r["value"] for r in j.read(key)}
        cid = f.sent[-1]["call_id"]
        if corruption == "changed":
            events[f"observation:{cid}:dispatch"]["request_id"] = "different"
        elif corruption == "missing":
            del events[f"observation:{cid}:dispatch"]["request_id"]
        else:
            del events[f"observation:{cid}:result"]["step_id"]
        sent, responses, _, unknown = evidence._transport(
            app, f.request_id, f.run_id, f.product["calls"], events, True, [], []
        )
        assert unknown == ["plan.0"] and all(r["call_id"] != cid for r in (*sent, *responses))


def test_divergent_query_cannot_be_used_for_comparison(root, case):
    item = book(case)
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(miss) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        assert f.responses[0]["arguments_digest"]
        f.responses[0]["arguments_digest"] = "0" * 64
    assert search_pair(app, item, f)["status"] == "skipped"
