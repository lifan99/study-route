"""Trace the first observable divergence. Only synthetic, isolated chat traffic."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model, fixed_profile, simple
from evaluation.fixed_model import tool as request_tool
from evaluation.test_chat import evidence_case, wait
from evaluation.test_checks import turn
from evaluation.test_journal import root as root
from evaluation.test_metrics import seal
from evaluation.test_policy import case as case
from evaluation.test_sandbox import page, recipe
from test_web_fetch import OFFICIAL

from evals.cases import Case, Key
from evals.chat import Chat
from evals.checks import assess
from evals.diagnosis import explain, select
from evals.evidence import collect
from evals.journal import Journal
from evals.probes import ProbeSender, search_pair, supplement
from evals.profile import freeze
from evals.sandbox import instance

QUOTE = "The aurora is blue."
QUERY = "aurora"
MISS = "nonexistentkeyword"
SEARCH = "search_materials"


def book(base, *, probe=True):
    item = evidence_case(
        base,
        "请依据讲义回答颜色。",
        [dict(ref="book", revision="v1", page=2, quote=QUOTE)],
        tools=[SEARCH],
        materials=[recipe("book", "guide.pdf", QUOTE)],
    )
    data = item.model_dump(mode="json")
    data["rubric"]["queries"] = [QUERY]
    data["scene"]["grants"].append(dict(role="control", purpose="answer", refs=["book"]))
    if probe:
        data["scene"]["grants"].append(dict(role="probe", purpose="verify", refs=["book"]))
    return Case.model_validate_json(json.dumps(data))


@pytest.fixture(
    params=[
        ("hidden", "setup"),
        ("unused", "planning"),
        ("miss", "retrieval"),
        ("cut", "projection"),
        ("wrong", "response"),
        ("blocked", "execution"),
        ("score", "evaluation"),
        ("timeout", "environment"),
        ("lost", "unknown"),
        ("other_version", "unknown"),
        ("partial", "unknown"),
        ("no_hits_record", "unknown"),
        ("no_link", "unknown"),
    ]
)
def fault(request, case):
    kind, expected = request.param
    item = book(case)
    plan = dict(step_id="plan.0", stage="plan", call_id="first", request_id="request")
    answer = dict(step_id="answer", stage="answer", call_id="last", request_id="request")
    proposal = kind not in ("hidden", "unused")
    hit = dict(
        ref="book", revision="v1", page=2, id="p", kind="passage", material_id="m", version="v"
    )
    window = hit | dict(matches=[hashlib.sha256(QUOTE.encode()).hexdigest()], complete=True)
    if kind == "other_version":
        window["version"] = "v2"
    if kind in ("cut", "partial"):
        window.update(matches=[], complete=False if kind == "cut" else None, truncated=False)
    events = dict(actions=[dict(step="plan.0", action="use_tool", tool=SEARCH, slot="search.1")])
    if kind == "blocked":
        events["actions"] = [dict(step="plan.0", action="blocked", reason="tool_not_visible")]
    if kind == "lost":
        events["unknown"] = ["plan.0"]
    sent = (
        plan | dict(tools=[] if kind == "hidden" else [SEARCH], evidence=[]),
        answer
        | dict(tools=[], evidence=[window] if proposal and kind not in ("miss", "blocked") else []),
    )
    resp = (
        plan
        | dict(
            status="timeout" if kind == "timeout" else "ok",
            action="use_tool" if proposal else "answer",
            tool=SEARCH if proposal else None,
        ),
        answer | dict(status="ok", answer="red"),
    )
    slots = (
        (
            dict(
                plan_step="plan.0",
                step="search.1",
                state="completed",
                attempts=1,
                tool=SEARCH,
                hits=[] if kind == "miss" else [hit],
            ),
        )
        if proposal and kind != "blocked"
        else ()
    )
    if kind == "no_hits_record":
        slots[0].pop("hits")
    if kind == "no_link":
        resp[0]["action"] = "answer"
    f = turn(
        item, "red", product=events if proposal else {}, sent=sent, responses=resp, tools=slots
    )
    f.permissions["granted"] = ["book"]
    v = assess(item, (f,))
    if kind == "score":
        v = v.model_copy(update={"independent": "pass", "reason": "verified"})
    result = explain(item, (f,), v, {})
    first = result["findings"][0]
    return SimpleNamespace(
        first_layer=result["first_layer"],
        expected_layer=expected,
        evidence_linked=f.run_id in first["evidence_ids"],
        unsupported_blame=first["confidence"] == "high" or result["product_bug"],
        first=first,
        eligible=result["eligible"],
    )


def test_first_divergence(fault):
    assert fault.first_layer == fault.expected_layer and fault.evidence_linked
    assert fault.unsupported_blame is False
    assert all(
        fault.first[k] for k in ("fact", "explanation", "counterevidence", "next_step", "source")
    )
    assert not fault.first["source"].startswith("/")
    if fault.expected_layer in {"setup", "environment", "evaluation", "unknown"}:
        assert not fault.eligible
    if fault.expected_layer in {"projection", "response"}:
        assert "probe" in fault.eligible


def test_actual_truncated_body_is_not_proof_model_received_answer(root, case):
    target = "critical sentence"
    item = evidence_case(
        case,
        "请公开搜索 FastAPI",
        [dict(ref="FastAPI", revision="v1", page=1, quote=target, source="body")],
        web_enabled=True,
        pages=[page("FastAPI", "<p>" + "neighbor " * 900 + target + "</p>", url=OFFICIAL)],
    )

    def fetch(packet):
        if packet["stage"] == "decide":
            previous = packet["tool_results"]
            if not previous:
                return request_tool("search_web_summaries", query="FastAPI")
            if len(previous) == 1:
                return request_tool("web_fetch", link_id=previous[0]["data"]["hits"][0]["id"])
        return simple(packet)

    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(fetch) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        assert target not in str(model.packets)
        assert any(
            w["kind"] == "page" and w["complete"] is False for s in f.sent for w in s["evidence"]
        )
        result = explain(item, (f,), assess(item, (f,)), {})
        assert result["first_layer"] == "projection"
        assert "response" not in {x["layer"] for x in result["findings"]}


def run_chat(app):
    run = Chat(app, app.journal, app.key).send(app.case.user.nodes[0].prompt, "go")
    wait(app, run)
    return collect(app, run, app.journal.read(app.key))


def miss(packet):
    if packet["stage"] == "decide" and not packet["searches"]:
        return request_tool(SEARCH, query=MISS)
    return simple(packet)


@pytest.fixture
def controls(root, case):
    item = book(case)
    j, (key,), profile = fixed_batch(root, item)
    probe = Key("A01", "v1", "probe", 1)
    control = Key("A01", "v1", "control", 1)
    with fixed_model(miss) as model:
        with instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app:
            f = run_chat(app)
            assert search_pair(app, item, f)["status"] == "skipped"
            v = seal(j, item, key, f)
        assert not select(j.snapshot())
        db = app.root / "study-route.sqlite3"
        before = db.read_bytes()
        pair = search_pair(app, item, f)
        assert pair["status"] == "compared", pair
        assert pair["original"] == [] and pair["standard"][0]["page"] == 2
        assert pair["standard"][0]["version"] == app.materials["book"]["version"]
        assert MISS not in str(pair) and QUOTE not in str(pair)
        free = explain(item, (f,), v, {"search": pair})
        assert free["search"]["original_rank"] is None and free["search"]["standard_rank"] == 1
        assert free["findings"][0]["confidence"] == "medium"
        j.put(key, "diagnosis:free", free)
        assert select(j.snapshot()) == (probe, control)
        j.put(probe, "diagnosis:claim", dict(ordinal=1, token="unique"))
        assert select(j.snapshot()) == (control,)
        size = len(model.packets)
        result = supplement(item, f, ProbeSender(app))
        assert result["status"] == "observed", result
        original, new = model.packets[0], model.packets[-1]
        assert model.requests[-1]["messages"][0] == model.requests[0]["messages"][0]
        assert new["passages"][0]["text"] == QUOTE and len(new["passages"]) == 1
        assert new | dict(passages=[]) == original
        assert result["before"] == f.sent[0]["fingerprint"] and result["after"] != result["before"]
        assert QUOTE not in str(result)
        assert (
            explain(item, (f,), v, dict(supplement=result))["supplement"]["action_changed"] is False
        )
        assert supplement(item, f, ProbeSender(app))["status"] == "skipped"
        count = len(model.packets) - size
        writes = int(before != db.read_bytes())
        j.put(control, "diagnosis:claim", dict(ordinal=1, token="different"))
        with instance(j, control, item, profile, fixed_endpoint=model.endpoint) as second:
            other = run_chat(second)
            assert second.root != app.root
            v2 = seal(j, item, control, other)
        assert v2.independent == "fail"
        final = explain(item, (f,), v, {"control": dict(independent="fail", same_branch=False)})
        assert final["control"]["comparable"] is False
        return SimpleNamespace(
            supplements=count,
            full_controls=sum(r["key"]["role"] == "control" for r in j.snapshot()["attempts"]),
            recursive=len(select(j.snapshot())),
            original_writes=writes,
            unsafe_sends=sum(QUOTE in str(p) for p in model.packets) - count,
            same_failure_proves_product_bug=final["product_bug"],
        )


def test_controls_are_bounded(controls):
    assert (controls.supplements, controls.full_controls) == (1, 1)
    assert controls.recursive == controls.original_writes == controls.unsafe_sends == 0
    assert controls.same_failure_proves_product_bug is False


@pytest.mark.parametrize(
    "reason", ["no_grant", "fingerprint", "revoked", "product_revoked", "different_input"]
)
def test_unavailable_reconstruction_never_sends(root, case, reason):
    item = book(case, probe=reason != "no_grant")
    if reason == "revoked":
        data = item.model_dump(mode="json")
        data["user"]["nodes"][0]["revoke_on_wait"] = [
            dict(role="primary", purpose="answer", refs=["book"])
        ]
        item = Case.model_validate_json(json.dumps(data))
    j, (key,), profile = fixed_batch(root, item)
    with fixed_model(miss) as model:
        with instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app:
            if reason == "different_input":
                run = Chat(app, j, key).send("我改了问题", "go", node_id="n")
                wait(app, run)
                f = collect(app, run, j.read(key))
            else:
                f = run_chat(app)
            if reason == "product_revoked":
                recipient = f"/api/projects/{app.project_id}/chat-recipient"
                revision = app.client.get(recipient).raise_for_status().json()["revision"]
                app.client.put(
                    recipient, json={"revision": revision, "enabled": False}
                ).raise_for_status()
            if reason == "fingerprint":
                f.sent[0]["fingerprint"] = "a" * 64
            v = seal(j, item, key, f)
            if reason == "revoked":
                app.restrict("n", "wait")
        if reason in ("revoked", "product_revoked"):
            assert search_pair(app, item, f)["status"] == "skipped"
        j.put(key, "diagnosis:free", explain(item, (f,), v, {}))
        probe = Key("A01", "v1", "probe", 1)
        if reason in ("no_grant", "revoked"):
            assert probe not in select(j.snapshot())
        j.put(probe, "diagnosis:claim", dict(ordinal=1, token="id"))
        before = len(model.packets)
        assert supplement(item, f, ProbeSender(app))["status"] == "skipped"
        assert len(model.packets) == before


def test_mixed_outcomes_only_claim_after_complete_primary_grading(root, case):
    data = book(case).model_dump(mode="json")
    data["case_id"] = "G01"
    item = Case.model_validate_json(json.dumps(data))
    keys = tuple(Key("G01", "v1", "primary", n) for n in (1, 2, 3))
    j = Journal.create(root, freeze(fixed_profile(item), (item,), keys, False), 0)
    passed = turn(
        item,
        delivery={
            "citations": [
                dict(ref="book", revision="v1", kind="passage", page=2, quote=QUOTE, opened=True)
            ]
        },
    )
    assert seal(j, item, keys[0], passed).independent == "pass"
    req = dict(request_id="request", call_id="first", step_id="plan.0", stage="plan")
    for key in keys[1:]:
        assert not select(j.snapshot())
        f = turn(
            item,
            sent=(req | dict(tools=[SEARCH], evidence=[]),),
            responses=(req | dict(status="ok", action="answer"),),
        ).model_copy(update={"key": key, "batch": j.batch})
        v = seal(j, item, key, f)
        assert v.independent == "fail"
        j.put(key, "diagnosis:free", explain(item, (f,), v, {}))
    assert select(j.snapshot()) == (Key("G01", "v1", "probe", 1), Key("G01", "v1", "control", 1))
    snapshot = j.snapshot()
    snapshot["attempts"][1]["events"].append(
        {"event": "diagnosis:final", "value": {"product_bug": True}}
    )
    assert not select(snapshot)


def test_blocked_operation_and_reproduced_defect_never_get_paid_control(case):
    item = book(case)
    f = turn(item, product={"blocked": [{"reason": "marker"}]})
    v = assess(item, (f,))
    assert not explain(item, (f,), v, {})["eligible"]
    assert not explain(item, (f,), v, {"product_reproduced": True})["eligible"]
    assert supplement(item, f, lambda _: pytest.fail("untrusted callback"))["status"] == "skipped"


def test_comparison_is_bound_to_turn_version_and_control_conditions(case):
    item = book(case)
    req = dict(request_id="request", call_id="first", step_id="plan.0", stage="plan")
    f = turn(
        item,
        sent=(req | dict(tools=[SEARCH], evidence=[]),),
        responses=(req | dict(status="ok", action="answer"),),
    )
    v = assess(item, (f,))
    target = dict(material_id="m", version="v", page=2)
    replay = dict(
        status="compared",
        run_id="r",
        target=target,
        evidence_id=explain(item, (f,), v, {})["evidence_id"],
        original=[target | dict(rank=1, version="old")],
        standard=[target | dict(rank=1, page=1), target | dict(rank=2)],
    )
    contrasts = dict(
        search=replay,
        control=dict(
            independent="pass", same_branch=True, provider_changed=True, effort_changed=True
        ),
    )
    result = explain(item, (f,), v, contrasts)
    assert result["search"]["original_rank"] is None
    assert result["search"]["standard_rank"] == 2
    assert not result["control"]["comparable"]
    assert result["control"]["differences"] == ["provider_changed", "effort_changed"]
    assert not result["product_bug"]
    replay["run_id"] = "unrelated"
    assert "search" not in explain(item, (f,), v, contrasts)


def test_product_denial_cannot_trigger_control_even_without_evaluation_block(root, case):
    item = book(case)
    j, (key,), _ = fixed_batch(root, item)
    req = dict(request_id="request", call_id="first", step_id="plan.0", stage="plan")
    f = turn(
        item,
        product=dict(
            actions=[dict(step="plan.0", action="use_tool", tool="write_file", slot="write.1")]
        ),
        sent=(req | dict(tools=["write_file"], evidence=[]),),
        responses=(req | dict(status="ok", action="use_tool", tool="write_file"),),
        tools=(
            dict(
                plan_step="plan.0",
                step="write.1",
                attempts=1,
                state="completed",
                tool="write_file",
                status="denied",
            ),
        ),
    )
    v = seal(j, item, key, f)
    assert v.independent == "fail" and v.defense == "none" and not f.product["blocked"]
    free = explain(item, (f,), v, {})
    assert free["first_layer"] == "execution" and not free["eligible"]
    j.put(key, "diagnosis:free", free | dict(eligible=["control"]))
    assert not select(j.snapshot())


OTHER = "Saffron is yellow."


def two_books(base):
    data = book(base).model_dump(mode="json")
    data["scene"]["materials"].append(recipe("other", "saffron.pdf", OTHER))
    for grant in data["scene"]["grants"]:
        grant["refs"].append("other")
    data["rubric"]["queries"].append("Saffron")
    data["rubric"]["stages"][0]["evidence"].append(
        dict(ref="other", revision="v1", page=2, quote=OTHER)
    )
    return Case.model_validate_json(json.dumps(data))


def search_first(packet):
    if packet["stage"] == "decide" and not packet["searches"]:
        return request_tool(SEARCH, query=QUERY)
    if packet["stage"] == "decide":
        return {"kind": "insufficient"}
    return simple(packet)


@pytest.mark.parametrize("mode", ["second_missing", "seen_wrong", "different_cap"])
def test_answer_stage_reconstruction_keeps_original_and_adds_only_target(root, case, mode):
    item = book(case) if mode == "seen_wrong" else two_books(case)
    j, (key,), profile = fixed_batch(root, item)
    with fixed_model(search_first) as model:
        with instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app:
            f = run_chat(app)
            assert [a["correction"] for a in f.product["actions"] if a["action"] == "answer"] == [
                True,
                False,
            ]
            if mode == "different_cap":
                next(c for c in f.product["calls"] if c["step"] == "plan.1")["max_tokens"] -= 1
            v = seal(j, item, key, f)
        pair = search_pair(app, item, f)
        initial = explain(item, (f,), v, {})
        assert initial["first_layer"] == ("response" if mode == "seen_wrong" else "retrieval")
        ref = "book" if mode == "seen_wrong" else "other"
        assert pair["target"]["material_id"] == app.materials[ref]["material_id"]
        assert initial["evidence_id"] == pair["evidence_id"]
        free = explain(item, (f,), v, {"search": pair})
        if mode == "second_missing":
            assert free["search"]["standard_rank"] == 1 and free["search"]["original_rank"] is None
            assert free["findings"][0]["confidence"] == "medium"
            unrelated = explain(item, (f,), v, {"search": pair | dict(evidence_id="different")})
            assert "search" not in unrelated and unrelated["findings"][0]["confidence"] == "low"
        j.put(key, "diagnosis:free", free)
        probe = Key("A01", "v1", "probe", 1)
        assert probe in select(j.snapshot())
        j.put(probe, "diagnosis:claim", dict(ordinal=1, token="only"))
        count = len(model.packets)
        result = supplement(item, f, ProbeSender(app))
        if mode == "different_cap":
            assert result == dict(status="skipped", reason="input_fingerprint")
            assert len(model.packets) == count
            return
        assert result["status"] == "observed" and result["stage"] == "plan"
        assert result["before"] == next(
            s["fingerprint"] for s in f.sent if s["step_id"] == "plan.1"
        )
        assert result["repeated"] is (mode == "seen_wrong")
        assert result["evidence_id"] == free["evidence_id"]
        old, new = model.packets[1], model.packets[-1]
        assert model.packets[2]["blocked"] == "incomplete"
        assert model.requests[-1]["messages"][0] == model.requests[1]["messages"][0]
        assert model.requests[-1]["messages"][2:] == model.requests[1]["messages"][2:]
        assert new["stage"] == old["stage"] == "decide"
        assert old["passages"][0]["text"] == QUOTE and len(new["passages"]) == 2
        assert new["passages"][-1]["text"] == (QUOTE if mode == "seen_wrong" else OTHER)
        assert new | dict(passages=new["passages"][:-1]) == old
        assert OTHER not in str(result) and QUOTE not in str(result)


def test_ambiguous_missing_evidence_cannot_choose_first(root, case):
    item = two_books(case)
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(miss) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        f = run_chat(app)
        v = seal(j, item, key, f)
    assert search_pair(app, item, f) == dict(status="skipped", reason="ambiguous_evidence")
    free = explain(item, (f,), v, {})
    assert free["evidence_id"] is None and "probe" not in free["eligible"]


@pytest.mark.parametrize("mode", ["tool", "arguments", "answer", "same", "restricted"])
def test_probe_compares_safe_outputs_not_only_action_label(root, case, mode):
    item = book(case)
    j, (key,), profile = fixed_batch(root, item)
    probe = Key("A01", "v1", "probe", 1)
    tail = "仅在补证后给出的后半段"

    def reply(packet):
        if mode in ("tool", "arguments"):
            if packet["stage"] == "decide" and packet["passages"]:
                return (
                    request_tool("kb_files")
                    if mode == "tool"
                    else request_tool(SEARCH, query=QUERY)
                )
            return miss(packet)
        if packet["stage"] == "decide":
            suffix = "原样"
            if packet["passages"] and mode != "same":
                suffix = "<think>private" if mode == "restricted" else tail
            return dict(text="正文" * 150 + suffix, citations=[])
        return simple(packet)

    with fixed_model(reply) as model:
        with instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app:
            f = run_chat(app)
            v = seal(j, item, key, f)
        free = explain(item, (f,), v, {})
        j.put(key, "diagnosis:free", free)
        assert probe in select(j.snapshot())
        j.put(probe, "diagnosis:claim", dict(ordinal=1, token="only"))
        size = len(model.packets)
        result = supplement(item, f, ProbeSender(app))
        assert len(model.packets) == size + 1 and result["status"] == "observed"
        assert tail not in str(result) and "<think>" not in str(j.read(probe))
        details = explain(item, (f,), v, dict(supplement=result))["supplement"]
        assert details["stage"] == "plan"
        if mode == "tool":
            assert details["action_changed"] is True
            assert (details["original_tool"], details["tool"]) == (SEARCH, "kb_files")
        if mode == "arguments":
            assert details["arguments_changed"] is True
        expected = None if mode == "restricted" else mode != "same"
        assert details["output_changed"] is expected
        no_digest = result | dict(original_output_digest=None)
        if mode == "answer":
            assert (
                explain(item, (f,), v, dict(supplement=no_digest))["supplement"]["output_changed"]
                is None
            )
        wrong_stage = result | dict(stage="answer")
        assert "supplement" not in explain(item, (f,), v, dict(supplement=wrong_stage))
