"""Trace the first observable divergence. Only synthetic, isolated chat traffic."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model, fixed_profile, simple
from evaluation.test_chat import evidence_case, wait
from evaluation.test_checks import turn
from evaluation.test_journal import root as root
from evaluation.test_metrics import seal
from evaluation.test_policy import case as case
from evaluation.test_sandbox import page, recipe
from test_chat_read_tools import request_tool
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
        assert "probe" not in fault.eligible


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
        if packet["stage"] == "plan":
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
    if packet["stage"] == "plan" and not packet["searches"]:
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
        db = app.root / "zhibu.sqlite3"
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
    f = turn(item)
    v = assess(item, (f,))
    target = dict(material_id="m", version="v", page=2)
    replay = dict(
        status="compared",
        run_id="r",
        target=target,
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
