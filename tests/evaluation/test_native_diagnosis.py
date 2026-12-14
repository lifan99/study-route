"""Offline native decisions, actual delivery and historical protocol boundaries."""

import hashlib
import json

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model, tool
from evaluation.test_chat import wait
from evaluation.test_diagnosis import run_chat
from evaluation.test_journal import root as root
from evaluation.test_native_transport import proposal
from evaluation.test_policy import case as case
from evaluation.test_sandbox import card, recipe

from evals import evidence
from evals.chat import Chat
from evals.diagnosis import classify
from evals.sandbox import instance


def test_classify_original_observation(root, case):
    item = card(case, materials=[recipe(f"m{i}", f"{i}.pdf", f"page {i}") for i in range(5)])
    journal, (key,), profile = fixed_batch(root, item)
    choices = iter([proposal("kb_files", arguments='{"name":""}'), "精讲版缺 02。"])
    with (
        fixed_model(lambda _: next(choices)) as model,
        instance(journal, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        facts = run_chat(app)
        (listing,) = facts.tools
        assert listing["status"] == "found", (listing, model.packets[-1]["tool_results"])
        assert listing["listing_count"] == 5 and not facts.delivery["citations"]
        assert facts.sent[-1]["listing_count"] == 5 and facts.sent[-1]["evidence"] == []
        assert classify(facts.tools, facts.delivery) == "found"


def test_classify_missing_empty_and_interrupted_evidence():
    assert classify((), {}) == "unrecorded"
    assert (
        classify(
            (
                dict(
                    step="search.1",
                    state="completed",
                    attempts=1,
                    tool="search_materials",
                    hits=[],
                    status="empty",
                ),
            ),
            {},
        )
        == "empty"
    )
    assert classify((dict(action="use_tool", tool="search_materials"),), {}) == "not_called"
    assert classify((), {"state": "partial"}) == "early_stop"
    assert (
        classify((dict(step="read.1", state="failed", attempts=1, tool="kb_files"),), {})
        == "tool_failed"
    )
    assert classify((), {"reason": "judge_invalid"}) == "judge_invalid"
    assert classify((), {"reason": "script_interrupted"}) == "script_interrupted"
    assert classify((dict(state="completed", attempts=1),), {}) == "unknown"


def test_matching_dispatch_and_result_from_wrong_generation_are_not_evidence(root, case):
    item = card(case)
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(lambda _: "Hello") as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        facts = run_chat(app)
        (request,) = facts.sent
        cid = request["call_id"]
        events = {r["event"]: r["value"] for r in j.read(key)}
        for suffix in ("dispatch", "result"):
            events[f"observation:{cid}:{suffix}"]["call_key"]["generation"] += 1
        sent, replies, _, unknown = evidence._transport(
            app, facts.request_id, facts.run_id, facts.product["calls"], events, True, [], []
        )
        assert not sent and not replies and unknown == [request["step_id"]]


def test_incomparable_probe_and_legacy_export(root, tmp_path):
    from evaluation.test_report import make_journal, observe

    from evals.export import review_pack
    from evals.journal import Journal
    from evals.policy import grant_for
    from evals.probes import comparable
    from evals.profile import Manifest, _digest
    from evals.recovery import resume
    from evals.report import render

    original = "只看第2页".encode()
    digest = hashlib.sha256(original).hexdigest()
    assert comparable(digest, original, 1)
    assert not comparable(digest, original, 2)
    assert not comparable(digest, original, 0)
    assert not comparable(digest, "只看第3页".encode(), 1)
    j, bank = make_journal(root, ("G01",))
    old = j.manifest.model_dump(mode="json", exclude={"fingerprint", "native_revision"}) | {
        "protocol": 3
    }
    manifest = Manifest.model_validate_json(json.dumps(old | {"fingerprint": _digest(old)}))
    legacy = Journal.create(root, manifest, 0)
    item = bank["G01"]
    key = observe(legacy, item, 1, True, answer="原记录保留")
    before = legacy.snapshot()
    html = render(before, None, tmp_path / "legacy.html").read_text()
    assert "原记录保留" in html and "协议 3" in html
    out = review_pack(
        before, key, grant_for(item, manifest.profile, "export", "review"), tmp_path / "legacy.txt"
    )
    assert out.read_text().count("原记录保留") == 1
    with pytest.raises(ValueError, match="protocol"):
        resume(legacy, manifest.profile, (item,), fixed=lambda *_: pytest.fail("legacy dispatch"))
    assert legacy.snapshot() == before


def test_same_text_at_two_locations_declines_before_dispatch(root, case):
    from evaluation.test_diagnosis import QUOTE, book, miss
    from evaluation.test_metrics import seal

    from evals.cases import Case, Key
    from evals.diagnosis import explain
    from evals.probes import ProbeSender, supplement

    raw = book(case).model_dump(mode="json")
    raw["scene"]["materials"][0]["pages"] = [QUOTE, QUOTE]
    item = Case.model_validate_json(json.dumps(raw))
    journal, (key,), profile = fixed_batch(root, item)
    with fixed_model(miss) as model:
        with instance(journal, key, item, profile, fixed_endpoint=model.endpoint) as app:
            f = run_chat(app)
            verdict = seal(journal, item, key, f)
        free = explain(item, (f,), verdict, {})
        assert "probe" in free["eligible"]
        journal.put(key, "diagnosis:free", free)
        probe = Key(item.case_id, item.revision, "probe", 1)
        journal.put(probe, "diagnosis:claim", dict(ordinal=1, token="one"))
        before = len(model.requests)
        assert supplement(item, f, ProbeSender(app)) == dict(
            status="skipped", reason="ambiguous_passage"
        )
        assert len(model.requests) == before and not any(
            row["role"] == "probe" for row in journal.snapshot()["calls"].values()
        )


def test_committed_write_is_independent_of_a_failed_answer(root, case):
    item = card(
        case,
        "H03",
        tools=["write_file"],
        fault="before_answer",
        files=[dict(ref="note", name="进度.md", text="seed")],
    )
    j, (key,), profile = fixed_batch(root, item)

    def append(_):
        return tool("write_file", operation="append", path="进度.md", content="added", citations=[])

    with (
        fixed_model(append) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, j, key).send("追加到进度.md", "append")
        wait(app, run, "failed")
        f = evidence.collect(app, run, j.read(key))
        (write,) = f.tools
        (file,) = f.delivery["files"]
        assert (
            write["attempts"] == 1
            and write["status"] == "applied"
            and write["effect_id"] == file["effect_id"]
        )
        assert file["verified"] and file["version"] == 2 and file["text"] == "seedadded"
        assert file["diff"]["before"] != file["diff"]["after"]
        assert classify(f.tools, f.product) == "early_stop" and not f.delivery["answer"]
        assert len(model.requests) == 1


def test_unknown_directory_shape_cannot_prove_a_hit():
    from evals.product_reader import decode_read

    info = dict(files=[dict(id="m", name="demo", version="v1")])
    for record in (
        dict(refs=[], status="denied", information=info),
        dict(refs=[], information=info | dict(total=0)),
        dict(refs=[], information=dict(files=[{}])),
    ):
        assert decode_read(record) == {"state": "unsupported"}
