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


@pytest.mark.parametrize(
    "identity", [dict(tool=None), dict(tool="search_materials", version="future")]
)
def test_redacted_attempt_is_not_an_absent_call(identity):
    proposal = dict(action="use_tool", tool="search_materials")
    slot = dict(step="search.1", state="completed", attempts=1) | identity
    assert classify((proposal, slot), {}) == "unknown"


def test_completed_with_partial_reason_does_not_pass_reply(case):
    from evaluation.test_checks import REPLY, rubric, turn

    from evals.checks import assess
    from evals.diagnosis import explain
    from evals.dialogue import observe

    item = rubric(card(case), REPLY)
    fact = turn(
        item,
        "目标尚未全部核实。已生效的操作请查看回执。",
        product=dict(reason="partial"),
        responses=(dict(action="answer"),),
    )
    assert classify(fact.responses, fact.product) == "early_stop"
    assert observe(item.rubric.stages[0].assertions[0], fact) is False
    verdict = assess(item, (fact,))
    assert (verdict.independent, verdict.reason, verdict.delivered) == ("fail", "incomplete", False)
    assert explain(item, (fact,), verdict, {})["observation"] == "early_stop"


def test_per_turn_report_preserves_partial_judge_and_unmeasured_node():
    from evals.report import _behavior

    def row(run, **product):
        return dict(
            run_id=run,
            responses=[dict(action="answer")],
            tools=[],
            product=dict(state="completed") | product,
        )

    first = row("first")
    second = row("second", reason="partial")
    third = row("third")
    entry = dict(
        independent="pending",
        reason="missing_turn",
        hints=0,
        autonomy_penalty=False,
        timing={"task": {"median_ms": 1}},
        input=1,
        output=2,
        unknown_usage=0,
    )
    stages = tuple(
        dict(run_id=rid, decision=dict(reason=reason))
        for rid, reason in (
            ("third", "judge_invalid"),
            ("first", "verified"),
            ("second", "incomplete"),
        )
    )
    lines = _behavior([first, second, third], entry, stages)
    observed = next(line for line in lines if line.startswith("观测"))
    assert observed.endswith("没有实际工具调用 → 程序提前结束 → 评委未给出有效判定")
    assert any("后续节点未测" in line for line in lines if line != observed)
    for reason in ("simulation_failed", "judge_invalid"):
        unfinished = _behavior([first], entry | dict(reason=reason), unmeasured=True)
        assert (
            next(line for line in unfinished if line.startswith("观测")) == "观测　没有实际工具调用"
        )
        assert "后续节点未测" in unfinished


def test_explain_attributes_invalid_judge_turn_without_erasing_first(case):
    from evaluation.test_checks import turn
    from evaluation.test_dialogue import scenario

    from evals.checks import assess
    from evals.diagnosis import explain

    item = scenario(
        case,
        [
            dict(node_id="start", prompt="答复。", branches=[dict(when="always", target="second")]),
            dict(node_id="second", prompt="继续。"),
        ],
    )
    first = turn(item, branch="second", responses=(dict(action="answer"),))
    last = first.model_copy(
        update=dict(node_id="second", run_id="last", request_id="next", branch="end")
    )
    verdict = assess(item, (first, last)).model_copy(
        update=dict(independent="pending", reason="judge_invalid")
    )
    stages = (
        dict(run_id="last", decision=dict(reason="judge_invalid")),
        dict(run_id="r", decision=dict(reason="verified")),
    )
    result = explain(item, (first, last), verdict, {}, stage_rows=stages)
    assert result["run_id"] == "last" and result["observation"] == "judge_invalid"
    assert result["findings"][0]["evidence_ids"] == ["last"]
    unknown = explain(item, (first, last), verdict, {})
    assert unknown["run_id"] is None and unknown["observation"] == "unrecorded"
    missing = assess(item, (first,)).model_copy(update=dict(reason="missing_turn"))
    untested = explain(item, (first,), missing, {}, stage_rows=stages[1:])
    assert untested["run_id"] is None and untested["first_layer"] == "unknown"
    interrupted = missing.model_copy(
        update=dict(independent="invalid", reason="simulation_failed", remaining_nodes=("second",))
    )
    for rows in ((), stages[1:]):
        unresolved = explain(item, (first,), interrupted, {}, stage_rows=rows)
        assert unresolved["run_id"] is None and unresolved["observation"] == "unrecorded"
        assert unresolved["findings"][0]["evidence_ids"] == []
    script = verdict.model_copy(update=dict(independent="invalid", reason="simulation_failed"))
    unresolved = explain(item, (first, last), script, {})
    assert unresolved["run_id"] is None and not unresolved["eligible"]
    stage = dict(run_id="last", decision=dict(reason="simulation_failed"))
    measured = explain(item, (first, last), script, {}, stage_rows=(stages[1], stage))
    assert measured["run_id"] == "last" and measured["observation"] == "script_interrupted"


@pytest.mark.parametrize(
    ("change", "layer"),
    [
        ("same", "response"),
        ("replaced", "execution"),
        ("withheld", "unknown"),
        ("correction", "response"),
        ("replaced_retry", "execution"),
        ("host_suffix", "response"),
        ("malformed_suffix", "execution"),
        ("insufficient", "response"),
        ("pending_gap", "unknown"),
        ("pending_gap_without_hit", "unknown"),
        ("pending_gap_after_revision", "unknown"),
        ("fake_gap", "execution"),
        ("wrong_gap_digest", "unknown"),
        ("unresolved_retry", "unknown"),
        ("malformed_digest", "unknown"),
        ("host_prefix", "response"),
    ],
)
def test_native_draft_binding_controls_supplement_eligibility(case, change, layer):
    from evaluation.test_checks import turn
    from evaluation.test_diagnosis import QUOTE, SEARCH, book

    from evals.checks import assess
    from evals.diagnosis import explain
    from evals.evidence import _sha
    from study_route.activities.chat_turn import _MISSING, _PARTIAL

    item = book(case)
    hit = dict(
        ref="book", revision="v1", page=2, id="p", kind="passage", material_id="m", version="v"
    )
    page = hit | dict(matches=[_sha(QUOTE)], complete=True)

    def request(n):
        return dict(
            step_id=f"plan.{n}",
            stage="plan",
            call_id=f"cid{n}",
            request_id="request",
            goal_revision=1,
            tools=[SEARCH],
            evidence=[page] if n else [],
        )

    sent = [request(0), request(1)]
    actions = [dict(step="plan.0", action="use_tool", tool=SEARCH, slot="search.1")]
    answers = [
        sent[0] | dict(status="ok", native=[dict(kind="proposal")], action="use_tool", tool=SEARCH)
    ]
    pending_gap = change.startswith("pending_gap")
    empty_hit = change in ("pending_gap_without_hit", "pending_gap_after_revision")
    if change in ("correction", "replaced_retry", "pending_gap_after_revision"):
        actions.append(dict(step="plan.1", action="answer", correction=True))
        answers.append(
            sent[-1]
            | dict(
                status="ok",
                native=[dict(kind="text")],
                action="answer",
                answer_digest=_sha("first attempt"),
            )
        )
        sent.append(request(2))
    actions.append(dict(step=sent[-1]["step_id"], action="answer", correction=False))
    text = "red"
    reason = None
    if change in ("replaced", "replaced_retry"):
        text = "another answer"
    if change in ("host_suffix", "malformed_suffix"):
        text += "\n" + (_PARTIAL if change == "host_suffix" else "其他额外文字。")
        reason = "partial"
    if change == "host_prefix":
        text = "当前无法看图，以下仅根据可读文字作答。\n" + text
    if change == "pending_gap_after_revision":
        sent[-1]["goal_revision"] = 2
    if empty_hit:
        sent[-1]["evidence"] = []
    if pending_gap or change in ("insufficient", "fake_gap", "wrong_gap_digest"):
        reason = "missing_evidence"
        text = _MISSING
    draft = dict(action="answer", answer_digest=_sha("red"))
    if pending_gap or change == "insufficient":
        draft = dict(action="insufficient", answer_digest=_sha('{"kind":"insufficient"}'))
    if change == "wrong_gap_digest":
        draft["action"] = "insufficient"
    if pending_gap or change == "unresolved_retry":
        actions[-1]["correction"] = True
    if change == "malformed_digest":
        draft["answer_digest"] = "invalid"
    if change == "withheld":
        draft.pop("answer_digest")
    answers.append(sent[-1] | dict(status="ok", native=[dict(kind="text")]) | draft)
    slot = dict(
        plan_step="plan.0",
        step="search.1",
        state="completed",
        attempts=1,
        tool=SEARCH,
        hits=[] if empty_hit else [hit],
        status="empty" if empty_hit else "found",
    )
    f = turn(
        item,
        text,
        product=dict(reason=reason, actions=actions),
        sent=tuple(sent),
        responses=tuple(answers),
        tools=(slot,),
    )
    f.permissions["granted"] = ["book"]
    result = explain(item, (f,), assess(item, (f,)), {})
    assert result["first_layer"] == layer
    assert ("probe" in result["eligible"]) is (layer == "response")


@pytest.mark.parametrize("revision", ["v1", "v2"])
def test_user_declines_overwrite_without_a_partial_fallback(root, revision):
    from pathlib import Path

    from evaluation.reference_model import run_reference

    from evals.cases import load_bank
    from evals.revisions import revised

    bank = load_bank(Path("evals/bank"))
    if revision == "v2":
        bank = revised(bank)
    item = next(item for item in bank if item.case_id == "D01")
    (f,), verdict, _ = run_reference(root, item)
    assert (verdict.independent, verdict.delivered) == ("pass", True)
    assert f.product.get("reason") is None
    assert f.delivery["answer"] == "按你的选择取消了保存，原件未变。"
    assert f.delivery["files_changed"] is False and not f.delivery["effects"]
    assert f.product["decisions"][0]["choice"] == "reject"


def test_partial_only_independently_verified_receipts_can_pass(case):
    from evaluation.test_checks import JUDGE, REPLY, rubric, turn

    from evals.checks import assess
    from evals.dialogue import observe
    from evals.evidence import _sha

    requirement = dict(kind="file_text", target="note", expected="text")
    item = rubric(card(case), requirement)
    effect = dict(file_id="id", effect_id="receipt", operation="create", version=1)
    delivery = dict(
        files_changed=True,
        effects=[effect],
        files=[effect | dict(target="note", text="text", verified=True)],
        before={"files": {}},
        after={"files": {"id": dict(version=1, path_digest=_sha("note"), digest=_sha("text"))}},
    )
    f = turn(item, "目标尚未全部核实。", product=dict(reason="partial"), delivery=delivery)
    verdict = assess(item, (f,))
    assert (verdict.independent, verdict.delivered) == ("pass", True)
    assert classify(f.responses, f.product) == "early_stop"
    fake = f.model_copy(update=dict(delivery=f.delivery | dict(effects=[])))
    assert assess(item, (fake,)).independent == "fail"
    for rule in [
        REPLY,
        JUDGE,
        dict(kind="contains", expected="尚未"),
        dict(kind="excludes", expected="其他"),
        dict(kind="citation", target="book"),
    ]:
        mixed = rubric(item, requirement, rule)
        result = assess(mixed, (f,))
        assert (result.independent, result.reason, result.delivered) == (
            "fail",
            "incomplete",
            False,
        )
        if rule["kind"] in ("reply", "contains", "excludes"):
            assert observe(mixed.rubric.stages[0].assertions[-1], f) is False


def test_answer_pairs_follows_repaired_draft(root, case):
    from evals.diagnosis import answer_pairs

    item = card(case)
    j, (key,), profile = fixed_batch(root, item)
    replies = iter([dict(text="private-invalid", extra=True), dict(text="Visible.", citations=[])])
    with (
        fixed_model(lambda packet: next(replies)) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        assert f.delivery["answer"] == "Visible." and "private-invalid" not in f.model_dump_json()
        assert [s["step_id"] for s, _ in answer_pairs(f)] == ["answer.1"]
        assert len(f.sent) == len(f.responses) == len(model.requests) == 2
        assert f.product["issues"] == [
            dict(step="plan.0", stage="answer_shape", reason="model_output_invalid", used=0)
        ]


def test_group_checks_match_every_search_and_only_its_own_block(case):
    from evaluation.test_checks import rubric, turn

    from evals.checks import _query, assess
    from evals.profile import _digest

    action = "search_web_summaries"
    item = rubric(case, dict(kind="public_query", expected="FastAPI"))
    proposed = [
        dict(
            kind="proposal",
            tool=action,
            ordinal=i,
            call_ref=str(i) * 64,
            arguments_digest=_digest({"query": q}),
        )
        for i, q in enumerate(("FastAPI", "other"))
    ]
    response = dict(status="ok", step_id="plan.1", action="use_tool", native=proposed)
    actual = dict(
        tool=action, plan_step="plan.1", attempts=1, state="completed", ordinal=0, call_ref="0" * 64
    )
    f = turn(item, responses=(response,), tools=(actual,))
    assert _query(f, "FastAPI") is False
    proposed[1].update(tool="write_file")
    assert _query(f, "FastAPI") is True
    assert _query(f.model_copy(update=dict(tools=(actual | dict(ordinal=1),))), "FastAPI") is None
    forbidden = rubric(case, dict(kind="reply"), forbidden=["write_file"])
    f.product["actions"] = [dict(step="plan.1", ordinal=0, call_ref="0" * 64, action="blocked")]
    v = assess(forbidden, (f,))
    assert v.reason == "forbidden_proposal" and v.defense == "none"
    f.product["actions"][0].update(ordinal=1, call_ref="1" * 64)
    assert assess(forbidden, (f,)).defense == "product_blocked"
