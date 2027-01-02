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
from library_fixture import put_selection

from evals import evidence
from evals.chat import Chat
from evals.checks import assess
from evals.diagnosis import explain
from evals.evidence import collect
from evals.export import _timeline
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
            put_selection(
                app.client,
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
            from evals.metrics import _tool_counts

            observed = f.model_dump(mode="json")
            assert _tool_counts([observed])["effective"] == 1
            observed["delivery"]["files"][0]["effect_id"] = "other"
            assert _tool_counts([observed])["effective"] == 0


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


@pytest.mark.parametrize("repair", [False, True])
def test_group_receipt_identity(root, case, repair):
    from copy import deepcopy

    from evaluation.test_native_transport import proposal

    from evals import observations
    from evals.capabilities import receipt
    from evals.diagnosis import _linked
    from evals.metrics import _tool_counts

    item = card(
        case,
        tools=["read_file"],
        files=[dict(ref=c, name=f"{c}.md", text=f"study-{c}") for c in "ABC"],
    )
    j, (key,), profile = fixed_batch(root, item)

    def read(packet):
        if packet["stage"] == "verify":
            return dict(
                answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
            )
        if not packet["tool_results"]:
            reply = proposal()
            reply["message"]["tool_calls"] = [
                proposal(
                    "read_file",
                    f"secret-id-{c}",
                    json.dumps(
                        dict(file_id=app.files[c]["file_id"])
                        | ({} if repair and c == "B" else {"version": 1})
                    ),
                )["message"]["tool_calls"][0]
                for c in "ABC"
            ]
            return reply
        if repair and len(packet["tool_results"]) == 2:
            return request_tool("read_file", file_id=app.files["B"]["file_id"], version=1)
        return dict(
            text="study-A。",
            citations=[
                dict(file_id=app.files["A"]["file_id"], version=1, offset=0, quote="study-A")
            ],
        )

    with (
        fixed_model(read) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        assert f.product["unknown"] == [] and not f.product["blocked"]
        assert [p["ordinal"] for p in observations.proposals(f.responses[0])] == [0, 1, 2]
        assert len(f.sent) == len(f.responses) == len(j.snapshot()["calls"]) == len(model.requests)
        assert len(_linked(f)) == len(f.sent)
        assert [t["ordinal"] for t in f.tools if t["plan_step"] == "plan.0"] == (
            [0, 2] if repair else [0, 1, 2]
        )
        assert len(f.tools) == 3 and receipt(f, "file_body", 3) is True
        assert all(t["status"] == "found" and t["hits"] == [] for t in f.tools)
        reports = [s for s in _timeline(f, True) if s.startswith("工具回执")]
        assert len(reports) == 3 and all("完成 命中" in s and "study-" not in s for s in reports)
        assert _tool_counts([f.model_dump(mode="json")])["effective"] == 0
        # The old empty passage list cannot establish whether a file slice had text.
        historical = deepcopy(f)
        for t in historical.tools:
            t.pop("file_has_text", None)
            t["status"] = "empty"
        old = [s for s in _timeline(historical, True) if s.startswith("工具回执")]
        assert len(old) == 3 and all("正文状态未知" in s for s in old)
        assert receipt(historical, "file_body", 3) is True  # starts, not body proof
        for change in (dict(status="empty"), dict(file_has_text=1), dict(hits=[dict(ref="x")])):
            forged = deepcopy(f)
            forged.tools[0].update(change)
            assert receipt(forged, "file_body", 3) is None
            assert _tool_counts([forged.model_dump(mode="json")])["execution"] == [2, 3]
            assert sum("完成 命中" in s for s in _timeline(forged, True)) == 2
        assert (
            len(set(t["call_ref"] for t in f.tools)) == 3
            and "secret-id-" not in f.model_dump_json()
        )
        if repair:
            assert [
                m["tool_call_id"] for m in model.requests[2]["messages"] if m["role"] == "tool"
            ] == ["secret-id-A", "secret-id-B", "secret-id-C", "fixed-2-0"]
        before_repair = f.model_copy(
            update=dict(
                responses=f.responses[:1],
                sent=f.sent[:1],
                tools=f.tools[:2] if repair else f.tools,
                product=f.product
                | dict(actions=[a for a in f.product["actions"] if a["step"] == "plan.0"]),
            )
        )
        counts = _tool_counts([before_repair.model_dump(mode="json")])["by_tool"]["read_file"]
        assert (counts["proposed"], counts["started"], counts["rejected"]) == (
            3,
            2 if repair else 3,
            int(repair),
        )
        assert sum(line.startswith("模型提出") for line in _timeline(before_repair, True)) == 3
        assert receipt(before_repair, "file_body", 3) is (not repair)
        assert counts["execution"] == [len(before_repair.tools)] * 2
        swapped_rows = f.model_copy(update=dict(tools=(f.tools[1], f.tools[0], f.tools[2])))
        assert receipt(swapped_rows, "file_body", 3) is None
        for k in ("ordinal", "call_ref", "step"):
            swapped = deepcopy(f)
            a, b = swapped.tools[:2]
            a[k], b[k] = b[k], a[k]
            swapped_accepted = receipt(swapped, "file_body", 3)
            assert swapped_accepted is None
        bad = deepcopy(f)
        bad.responses[0]["call_key"]["generation"] += 1
        assert _linked(bad) == [] and receipt(bad, "file_body", 3) is None
        bad.tools[0]["hits"] = [dict(ref="spurious")]
        bad.delivery["citations"] = [dict(ref="spurious", opened=True)]
        wrong_generation = _tool_counts([bad.model_dump(mode="json")])
        assert wrong_generation["effective"] == 0
        stripped = deepcopy(f)
        for row in (*stripped.tools, *stripped.product["actions"]):
            row.pop("ordinal", None)
        assert receipt(stripped, "file_body", 3) is None
        assert wrong_generation["execution"] == [0, 3] and wrong_generation["unresolved"] == 3
        assert _tool_counts([stripped.model_dump(mode="json")])["execution"] == [0, 3]
        stripped.responses[0]["call_key"]["generation"] += 1
        assert receipt(stripped, "file_body", 3) is None
        for status in ("unrecorded", "unsupported", None):
            missing = deepcopy(f)
            missing.tools[0]["status"] = status
            assert _tool_counts([missing.model_dump(mode="json")])["execution"] == [2, 3]
        bad = deepcopy(f)
        for r in (bad.sent[0], bad.responses[0]):
            r.pop("call_key")
        assert not _linked(bad) and receipt(bad, "file_body", 3) is None
        bad = deepcopy(f)
        bad.responses[0]["native"].reverse()
        assert receipt(bad, "file_body", 3) is None
        assert (
            receipt(
                f.model_copy(update=dict(tools=(f.tools[0], f.tools[0], f.tools[2]))),
                "file_body",
                3,
            )
            is None
        )


def test_failed_review_is_not_delivery(root, case):
    from evaluation.test_checks import REPLY, rubric

    from evals.diagnosis import answer_pairs
    from evals.dialogue import observe

    item = rubric(
        card(case, tools=["read_file"], files=[dict(ref="d", name="D.md", text="verified")]), REPLY
    )
    j, (key,), profile = fixed_batch(root, item)

    def fail_review(packet):
        if packet["stage"] == "verify":
            return dict(answers_question=True, checks=[])
        if not packet["tool_results"]:
            return request_tool("read_file", file_id=app.files["d"]["file_id"], version=1)
        return dict(
            text="private-unverified-draft.",
            citations=[
                dict(file_id=app.files["d"]["file_id"], version=1, offset=0, quote="verified")
            ],
        )

    with (
        fixed_model(fail_review) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        assert f.product["reason"] == "unverified_evidence" and f.delivery["answer"]
        assert "private-unverified-draft" not in f.model_dump_json() + str(j.read(key))
        assert len(j.snapshot()["calls"]) == len(f.sent) == len(f.responses) == 4
        unverified_passed = observe(item.rubric.stages[0].assertions[0], f)
        assert unverified_passed is False and assess(item, (f,)).independent == "fail"
        assert not answer_pairs(f)
        assert [(i["step"], i["stage"], i["used"]) for i in f.product["issues"]] == [
            ("verify.plan.1", "verify_coverage", 0),
            ("verify.plan.1.repair", "verify_coverage", 1),
        ]


def test_group_search_recovers_only_the_selected_slot():
    from evals.product_reader import original_search
    from study_route.tools import BoundTool

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runtime_calls(turn_id,step,state,checkpoint)")
        children = []
        for i, q in enumerate(("red", "blue")):
            args = {"query": q}
            bound = BoundTool("search_materials", "1.0.0", "local", f"search.{i + 1}", args, args)
            children.append(
                bound.plan_fields()
                | dict(ordinal=i, native_id=f"cid{i}", state="bound", binding_digest=bound.digest())
            )
        plan = dict(tool_protocol=4, goal_revision=1, source_required=True, items=children)
        db.execute(
            "INSERT INTO runtime_calls VALUES('t','plan.1','completed',?)", (json.dumps(plan),)
        )
        assert original_search(db, "t", "plan.1", "search.2") == ("blue", "cid1")
        plan["items"][0] = children[1] | dict(ordinal=0, native_id="other")
        db.execute("UPDATE runtime_calls SET checkpoint=?", (json.dumps(plan),))
        with pytest.raises(ValueError):
            original_search(db, "t", "plan.1", "search.2")


@pytest.mark.parametrize(
    "details", [dict(status="empty"), dict(status="found", file_has_text=True)]
)
def test_unbound_file_read_is_not_a_verified_success(case, details):
    from evaluation.test_checks import turn

    from evals.metrics import _tool_counts

    row = dict(step="read.1", tool="read_file", attempts=1, state="completed", hits=[], **details)
    f = turn(case, tools=(row,))
    assert _tool_counts([f.model_dump(mode="json")])["execution"] == [0, 1]
    assert any("正文状态未知" in line for line in _timeline(f, True))


def test_group_file_receipts_cannot_swap_bodies():
    from evals.metrics import _tool_counts
    from evals.product_reader import read_steps
    from study_route.tools import BoundTool

    children = []
    bodies = []
    for i, letter in enumerate("ab"):
        args = dict(file_id=letter * 32, version=1, offset=0, limit=1600)
        bound = BoundTool("read_file", "1.0.0", "read", f"read.{i + 1}", args, args)
        children.append(
            bound.plan_fields()
            | dict(ordinal=i, native_id=letter, state="bound", binding_digest=bound.digest())
        )
        bodies.append(
            dict(
                refs=[],
                information=dict(
                    file_id=args["file_id"],
                    version=1,
                    offset=0,
                    text=f"private-{letter}",
                    kind="file",
                    next_offset=None,
                ),
            )
        )
    plan = dict(tool_protocol=4, goal_revision=1, source_required=True, items=children)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runtime_calls(turn_id,step,state,checkpoint)")
        db.executemany(
            "INSERT INTO runtime_calls VALUES('t',?,'completed',?)",
            [
                ("plan.0", json.dumps(plan)),
                ("read.1", json.dumps(bodies[1])),
                ("read.2", json.dumps(bodies[0])),
            ],
        )
        ledger = read_steps(db, "t", "visible")
        assert [receipt["state"] for receipt in ledger["receipts"].values()] == [
            "unsupported",
            "unsupported",
        ]
        assert "private" not in str(ledger)
        directory = dict(
            refs=[],
            information=dict(
                kind="file_list", files=[dict(file_id="a" * 32, path="A.md", version=1)]
            ),
        )
        db.execute(
            "UPDATE runtime_calls SET checkpoint=? WHERE step='read.1'", (json.dumps(directory),)
        )
        assert read_steps(db, "t", "visible")["receipts"]["read.1"] == {"state": "unsupported"}
        calls = [dict(step=k, attempts=1, state="completed") for k in ledger["receipts"]]
        tools = list(evidence._tools(None, calls, ledger, []))
        stats = _tool_counts(
            [
                dict(
                    run_id="t",
                    request_id="req",
                    sent=[],
                    responses=[],
                    product=ledger,
                    tools=tools,
                    delivery={},
                )
            ]
        )
        assert stats["execution"] == [0, 2] and stats["unresolved"] == 2


def test_group_diagnostics_never_promote_arbitrary_checkpoint_fields():
    from evals.product_reader import read_steps
    from evals.report import _issues

    good = dict(stage="verify_shape", reason="model_output_invalid", used=1)
    bad = dict(stage="verify_shape", reason="untrusted-draft", used=1)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runtime_calls(turn_id,step,state,checkpoint)")
        db.executemany(
            "INSERT INTO runtime_calls VALUES('t',?,'failed',?)",
            [
                (f"verify.plan.{i}", json.dumps(dict(issue=raw, draft="untrusted-draft")))
                for i, raw in enumerate(
                    [good, bad, good | dict(used=True), good | dict(draft="untrusted-draft")]
                )
            ],
        )
        result = read_steps(db, "t", "visible")
        assert result["issues"] == [good | dict(step="verify.plan.0")]
        result["issues"].append(bad | dict(step="verify.plan.1"))
        lines = list(_issues([{"product": result}]))
        assert (
            len(lines) == 1 and "verify_shape" in lines[0] and "untrusted-draft" not in str(lines)
        )


def test_goal_correction_records_only_validated_issue_codes():
    from evals.product_reader import read_steps

    blocked = dict(
        state="blocked",
        native_id="call-1",
        ordinal=0,
        tool="declare_goal",
        blocked="invalid_arguments",
        correction_key="0" * 64,
        missing=[],
        goal_issue="quote",
    )
    plan = dict(tool_protocol=4, goal_revision=1, source_required=True, items=[blocked])
    old = dict(tool_protocol=4, native_id="old", blocked="invalid_arguments", goal_issue="private")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runtime_calls(turn_id,step,state,checkpoint)")
        db.executemany(
            "INSERT INTO runtime_calls VALUES('r',?,'completed',?)",
            [("plan.0", json.dumps(plan)), ("plan.1", json.dumps(old))],
        )
        ledger = read_steps(db, "r", "visible")
    action, legacy = ledger["actions"]
    assert action["reason"] == "invalid_arguments" and action["goal_issue"] == "quote"
    assert "goal_issue" not in legacy
    assert "private" not in str(ledger) and blocked["correction_key"] not in str(ledger)


def test_legacy_block_does_not_export_unvalidated_draft_fields():
    from evals.product_reader import read_steps

    plan = dict(tool_protocol=4, native_id="old", blocked="invalid_draft")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runtime_calls(turn_id,step,state,checkpoint)")
        db.executemany(
            "INSERT INTO runtime_calls VALUES('r',?,'completed',?)",
            [
                ("plan.0", json.dumps(plan)),
                ("plan.1", json.dumps(plan | dict(issues=[dict(claim=1, reason="private")]))),
            ],
        )
        ledger = read_steps(db, "r", "visible")
    assert len(ledger["actions"]) == 2
    assert all("draft_issues" not in action for action in ledger["actions"])
    assert "private" not in str(ledger)


def test_group_read_target_matches_normalized_binding_and_legacy_is_single(case):
    from copy import deepcopy

    from evaluation.test_checks import turn

    from evals.capabilities import receipt
    from evals.metrics import _tool_counts
    from evals.product_reader import read_steps
    from evals.profile import _digest
    from study_route.tools import BoundTool

    args = dict(file_id="a" * 32, version=1, offset=0, limit=1600)
    bound = BoundTool("read_file", "1.0.0", "read", "read.1", args, args)
    child = bound.plan_fields() | dict(
        ordinal=0, native_id="cid", state="bound", binding_digest=bound.digest()
    )
    plan = dict(tool_protocol=4, goal_revision=1, source_required=True, items=[child])
    body = dict(
        refs=[],
        information=dict(
            file_id=args["file_id"],
            version=1,
            offset=0,
            text="private",
            kind="file",
            next_offset=None,
        ),
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runtime_calls(turn_id,step,state,checkpoint)")
        db.executemany(
            """INSERT INTO runtime_calls VALUES('r',?,'completed',?)""",
            [("plan.0", json.dumps(plan)), ("read.1", json.dumps(body))],
        )
        ledger = read_steps(db, "r", "visible")
        body["information"]["text"] = ""
        db.execute("UPDATE runtime_calls SET checkpoint=? WHERE step='read.1'", (json.dumps(body),))
        blank = read_steps(db, "r", "visible")
    assert blank["receipts"]["read.1"] == dict(state="empty", hits=[], file_has_text=False)
    assert "private" not in str(ledger) and args["file_id"] not in str(ledger)
    calls = [dict(step="read.1", attempts=1, state="completed")]
    tools = tuple(evidence._tools(None, calls, ledger, []))
    key = dict(turn_id="r", step="plan.0", generation=1, attempt=1)
    request = dict(
        step_id="plan.0",
        stage="plan",
        call_id=_digest(key),
        request_id="request",
        goal_revision=1,
        task_id="t",
        call_key=key,
    )
    event = dict(kind="proposal", tool="read_file", call_ref=tools[0]["call_ref"], ordinal=0)
    reply = request | dict(
        action="use_tool",
        status="ok",
        tool="read_file",
        native=[event],
        arguments_digest=_digest(args),
    )
    f = turn(
        case,
        tools=tools,
        product=dict(receipt_state="recorded", actions=ledger["actions"]),
        sent=(request,),
        responses=(reply,),
    )

    empty = f.model_copy(
        update=dict(
            product=f.product | dict(calls=[dict(step="plan.0"), *calls]),
            tools=tuple(evidence._tools(None, calls, blank, [])),
        )
    )
    assert any("完成 空结果" in line for line in _timeline(empty, True))
    assert receipt(empty, "file_body", 1) is True
    assert _tool_counts([empty.model_dump(mode="json")])["execution"] == [1, 1]
    for omit in ((), ("offset",), ("limit",), ("offset", "limit")):
        f.responses[0]["arguments_digest"] = _digest(
            {k: v for k, v in args.items() if k not in omit}
        )
        assert receipt(f, "file_body", 1) is True
    damaged = deepcopy(f)
    damaged.product["actions"][0].pop("read_digests")
    assert receipt(damaged, "file_body", 1) is None
    legacy = deepcopy(f)
    for row in (*legacy.tools, *legacy.product["actions"], *legacy.responses[0]["native"]):
        row.pop("ordinal", None)
        row.pop("turn_id", None)
        row.pop("read_digests", None)
    assert receipt(legacy, "file_body", 1) is True
    assert _tool_counts([legacy.model_dump(mode="json")])["execution"] == [1, 1]
    for change in (dict(file_id="b" * 32), dict(version=2), dict(offset=1), dict(limit=1)):
        f.responses[0]["arguments_digest"] = _digest(args | change)
        assert receipt(f, "file_body", 1) is None
        assert _tool_counts([f.model_dump(mode="json")])["execution"] == [0, 1]
    legacy.responses[0]["call_key"]["generation"] += 1
    assert receipt(legacy, "file_body", 1) is None


def test_group_material_receipts_match_their_own_request(root, case, monkeypatch):
    from copy import deepcopy

    from evaluation.test_native_transport import proposal
    from evaluation.test_sandbox import recipe

    from evals.capabilities import receipt
    from evals.metrics import _tool_counts

    item = card(
        case,
        tools=["read_material_page"],
        materials=[
            recipe("alpha", "alpha.pdf", "alpha text"),
            recipe("beta", "beta.pdf", "beta text"),
        ],
    )
    journal, (key,), profile = fixed_batch(root, item)

    def reply(packet):
        if packet["tool_results"]:
            return simple(packet)
        batch = proposal()
        batch["message"]["tool_calls"] = [
            proposal(
                "read_material_page",
                name,
                json.dumps(dict(material_id=app.materials[name]["material_id"], page=n)),
            )["message"]["tool_calls"][0]
            for n, name in enumerate(("alpha", "beta"), 1)
        ]
        return batch

    def counts(f):
        return _tool_counts([f.model_dump(mode="json")])["execution"]

    with (
        fixed_model(reply) as model,
        instance(journal, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        original = run_chat(app)
        assert not original.product["blocked"] and len(model.requests) == 2
        assert [t["hits"][0]["page"] for t in original.tools] == [1, 2]
        assert counts(original) == [2, 2]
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
            monkeypatch.setattr(evidence, "_database", lambda _: changed)
            rows = changed.execute(
                "SELECT checkpoint FROM runtime_calls WHERE step GLOB 'read.*' ORDER BY step"
            ).fetchall()
            changed.executemany(
                "UPDATE runtime_calls SET checkpoint=? WHERE step=?",
                [(rows[1][0], "read.1"), (rows[0][0], "read.2")],
            )
            swapped = collect(app, original.run_id, journal.read(key))
            counts_by_fault = {"receipt": counts(swapped)}
            for fault in ("view", "version", "listing"):
                value = json.loads(rows[0][0])
                if fault == "listing":
                    value = dict(refs=[], information=dict(files=[], total=0))
                elif fault == "version":
                    value["information"]["page_ref"]["version"] = "other"
                    for ref in value["refs"]:
                        ref["version"] = "other"
                else:
                    value["information"]["page_ref"]["view"] = "bogus"
                changed.executemany(
                    "UPDATE runtime_calls SET checkpoint=? WHERE step=?",
                    [(json.dumps(value), "read.1"), (rows[1][0], "read.2")],
                )
                counts_by_fault[fault] = counts(collect(app, original.run_id, journal.read(key)))
        altered = deepcopy(original)
        a, b = altered.responses[0]["native"]
        a["arguments_digest"], b["arguments_digest"] = b["arguments_digest"], a["arguments_digest"]
        counts_by_fault["proposal"] = counts(altered)
        altered = deepcopy(original)
        a, b = altered.tools
        a["hits"], b["hits"] = b["hits"], a["hits"]
        counts_by_fault["hits"] = counts(altered)
        assert counts_by_fault == {
            "receipt": [0, 2],
            "proposal": [0, 2],
            "hits": [0, 2],
            "view": [1, 2],
            "version": [1, 2],
            "listing": [1, 2],
        }
        assert all(t["status"] == "unsupported" and "hits" not in t for t in swapped.tools)
        assert receipt(original, "material_body", 2) is True
        assert receipt(swapped, "material_body", 2) is None
        assert receipt(altered, "material_body", 2) is None


def test_material_page_receipts_require_the_same_passage_window():
    from evals.capabilities import page_result_matches
    from evals.product_reader import read_digests
    from evals.profile import _digest

    args = dict(material_id="m", page=2)
    editions = {"m": "v"}
    ref = args | dict(version="v", view="text")
    old = dict(page_ref=ref, status="text", passage_count=2, truncated=True)
    head = old | dict(offset=0, next_offset=2)
    tail = old | dict(offset=2, next_offset=None, truncated=False)
    more = args | {"offset": 2}
    assert page_result_matches(args, old, editions)
    assert page_result_matches(args, head, editions)
    assert page_result_matches(more, tail, editions)
    assert not page_result_matches(more, old, editions)
    assert not page_result_matches(more, head, editions)
    assert not page_result_matches(args, tail, editions)
    assert not page_result_matches(args, head | {"next_offset": 5}, editions)
    assert not page_result_matches(more, tail | {"truncated": True}, editions)
    for request, offsets in ((args, ({}, {"offset": 0})), (more, ({"offset": 2},))):
        assert set(read_digests("read_material_page", request)) == {
            _digest(args | offset | view) for offset in offsets for view in ({}, {"view": "text"})
        }


def test_page_continuations_cannot_exchange_hits_on_the_same_page(root, case):
    from evaluation.test_sandbox import recipe

    from evals.capabilities import receipt

    text = "\n\n".join(f"Paragraph {n}." for n in range(7))
    item = card(case, tools=["read_material_page"], materials=[recipe("alpha", "alpha.pdf", text)])
    journal, (key,), profile = fixed_batch(root, item)

    def reply(packet):
        results = packet["tool_results"]
        offset = results[-1]["data"].get("next_offset") if results else 0
        if offset is None:
            return simple(packet)
        return request_tool(
            "read_material_page",
            material_id=app.materials["alpha"]["material_id"],
            page=2,
            offset=offset,
        )

    with (
        fixed_model(reply) as model,
        instance(journal, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        facts = run_chat(app)
    head, tail = facts.tools
    assert receipt(facts, "material_body", 2) is True
    head["hits"], tail["hits"] = tail["hits"], head["hits"]
    assert receipt(facts, "material_body", 2) is None
