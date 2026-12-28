"""Metrics from isolated SQLite round trips and an actual loopback chat."""

import json
import time
from types import SimpleNamespace

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model, fixed_profile
from evaluation.test_checks import JUDGE, REPLY, rubric, turn
from evaluation.test_dialogue import QUESTION, exercise, questions, scenario
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_sandbox import card
from evaluation.test_workflow import workflow_card

from evals import dialogue
from evals.cases import Key
from evals.chat import Chat
from evals.checks import assess
from evals.grading import Judge, grade
from evals.journal import Journal
from evals.metrics import summarize
from evals.observations import Observation
from evals.profile import freeze
from evals.review import record
from evals.sandbox import instance
from evals.suites import schedule


def seal(j, item, key, *facts):
    turns = tuple(f.model_copy(update=dict(key=key, batch=j.batch)) for f in facts)
    for f in turns:
        j.put(key, "facts:" + f.run_id, f.model_dump(mode="json"))
    return grade(item, turns, assess(item, turns), Judge(j, key))


def charge(
    j, key, cid, amount, actual, *, role="primary", phase="chat", purpose="answer", elapsed=8
):
    assert j.reserve(cid, amount, key=key, role=role, phase=phase)
    intent = Observation(
        call_id=cid,
        request_id="request",
        step_id="plan.0",
        role=role,
        phase=phase,
        alias="fixed",
        purpose=purpose,
        stage="plan",
        refs=(),
        tools=(),
        evidence=(),
        fingerprint="a" * 64,
        status="dispatch",
    )
    j.put(key, "observation:" + cid + ":dispatch", intent.model_dump(mode="json"))
    assert j.mark_sent(cid)
    usage = dict(prompt_tokens=10, completion_tokens=2, total_tokens=12)
    result = intent.model_copy(
        update=dict(
            status="ok",
            http_status=200,
            usage=usage if actual is not None else None,
            elapsed_ms=elapsed,
        )
    )
    j.put(key, "observation:" + cid + ":result", result.model_dump(mode="json"))
    j.settle(cid, actual)
    return result.model_dump(mode="json")


@pytest.fixture
def batch(root, case):
    g = scenario(
        case,
        [
            dict(node_id="start", prompt="检查", branches=[dict(when="fail", target="hint")]),
            dict(node_id="hint", prompt="再检查乙项", help_kind="hint"),
        ],
        {"start": [dict(kind="contains", expected="完整")]},
    )
    a = card(case)
    c = rubric(card(case, "C01"), REPLY, JUDGE)
    bank = (a, c, g)
    keys = schedule(bank, "standard")
    j = Journal.create(root, freeze(fixed_profile(*bank), bank, keys, False), 100)
    ak, ck, g1, g2, g3 = keys
    j.put(ak, "batch:suite", {"suite": "standard"})
    j.put(ak, "attempt:skipped", {"reason": "budget"})
    seal(j, c, ck, turn(c))
    result = charge(j, g1, "one", 50, 35)
    j.put(g1, "duplicate", result)
    first = turn(
        g,
        "完整",
        delivered=True,
        product=dict(
            calls=[dict(usage=result["usage"])], actions=[dict(step="plan.1", action="blocked")]
        ),
        responses=(
            result,
            dict(step_id="plan.1", status="ok", action="use_tool", tool="write_file"),
            dict(step_id="plan.2", status="ok", action="use_tool", tool="search_materials"),
        ),
        tools=(
            dict(step="search.2", tool="search_materials", state="completed", attempts=1, hits=[]),
            dict(step="effect.3", tool="write_file", state="prepared", attempts=0),
        ),
    )
    seal(j, g, g1, first)
    missed = turn(g, "遗漏", branch="hint", before_hint="fail")
    fixed = turn(g, "完整", help_kind="hint", delivered=True).model_copy(
        update=dict(node_id="hint", run_id="r2", request_id="second")
    )
    seal(j, g, g2, missed, fixed)
    seal(j, g, g3, turn(g, "完整"))
    seal(j, g, Key("G01", "v1", "control", 1), turn(g, "完整"))
    return Journal.open(root, j.batch)


@pytest.fixture
def summary(batch):
    return summarize(batch.snapshot())


def test_denominators(summary):
    assert summary["first"] == [1, 1] and summary["coverage"] == [1, 3]
    assert summary["stable"] == [0, 1] and summary["G01"]["independent"] == [2, 3]
    assert summary["delivery"] == [3, 3] and summary["correction"] == [1, 1]
    assert summary["spent"] == 35 and summary["G01"]["unstable"]
    assert summary["first_planned"] == [1, 3]
    assert summary["G01"]["sequence"] == ["pass", "fail", "pass"]
    assert summary["G01"]["attempts"][1]["first_reached"] == "hint"
    assert summary["A01"]["attempts"][0]["reason"] == "budget"
    assert summary["C01"]["sequence"] == ["pending"]
    assert summary["groups"]["control"]["first"] == [1, 1]
    assert summary["mode"] == "offline" and summary["suite"] == "standard" and summary["partial"]
    assert json.loads(json.dumps(summary)) == summary


@pytest.fixture
def empty(root, case):
    j, _, _ = fixed_batch(root, case)
    return summarize(j.snapshot())


def test_no_sample(empty):
    assert empty["ratio_text"] == "暂无可判样本"
    assert empty["first"] == empty["stable"] == empty["tools"]["execution"] == [0, 0]
    assert empty["coverage"] == [0, 1]
    assert empty["partial"] is None
    assert empty["timing"]["waiting"] == {"samples": 0, "median_ms": None}
    assert empty["reasons"]["first"] == {"not_started": 1}


def test_no_substitution_and_incomplete_repeats(batch):
    snapshot = batch.snapshot()
    snapshot["attempts"].reverse()
    row = next(
        a
        for a in snapshot["attempts"]
        if a["key"] == dict(case_id="G01", revision="v1", ordinal=1, role="primary")
    )
    row["events"] = []
    s = summarize(snapshot)
    assert s["first"] == s["stable"] == [0, 0]
    assert s["G01"]["sequence"] == ["not_started", "fail", "pass"]
    assert s["G01"]["unstable"] and s["G01"]["incomplete"]
    assert s["reasons"]["stable"] == {"incomplete": 1}


def test_review_does_not_replace_original_or_infer_ungraded_rescue(batch):
    key = Key("C01", "v1", "primary", 1)
    record(
        batch, key, dict(revision="v2", independent="fail", reason="缺少来源", evidence_ids=["r"])
    )
    s = batch.snapshot()
    assert summarize(s, basis="reviewed")["first"] == [1, 2]
    assert summarize(s)["first"] == [1, 1]
    for row in s["attempts"]:
        if row["key"]["ordinal"] == 2:
            v = next(e["value"] for e in row["events"] if e["event"] == "verdict:original")
            v.update(rescued=None, delivered=None, pending_review=["rescued", "delivered"])
    result = summarize(s)
    assert result["delivery"] == [2, 2] and result["correction"] == [0, 0]
    assert result["reasons"]["correction"]["pending_review"] == 1
    assert result["G01"]["independent"] == [2, 3]


def test_tools_distinguish_proposal_blocked_empty_and_unstarted(summary):
    tools = summary["tools"]
    assert (tools["proposed"], tools["rejected"], tools["started"]) == (2, 1, 1)
    assert tools["execution"] == [1, 1]
    assert tools["effective"] == 0 and tools["unknown_use"] == 1
    assert tools["by_tool"]["write_file"]["execution"] == [0, 0]


def test_usage_time_and_holds_only_once_per_physical_call(batch):
    key = Key("G01", "v1", "primary", 1)
    charge(batch, key, "second", 25, None, elapsed=22)
    charge(batch, key, "grading", 10, 7, role="judge", phase="grade", purpose="grade")
    control = Key("G01", "v1", "control", 1)
    charge(batch, control, "c", 10, 8, role="control")
    assert batch.reserve("pending", 10, key=key, role="primary", phase="chat")
    assert batch.mark_sent("pending")
    assert not batch.reserve("denied", 99, key=key, role="primary", phase="chat")
    for k, phase, ms in [(key, "task", 201), (key, "grading", 20), (control, "diagnosis", 102)]:
        batch.put(k, "timing:" + phase, {"elapsed_ms": ms})
    s = summarize(batch.snapshot())
    assert s["spent"] == 50 and s["held"] == 35
    row = s["roles"]["primary"]
    assert (row["sent"], row["unknown_sent"], row["not_sent"]) == (2, 1, 1)
    assert (row["input"], row["output"], row["unknown_usage"]) == (10, 2, 1)
    assert (row["spent"], row["held"], row["unsettled"]) == (35, 35, 2)
    assert row["elapsed"] == dict(samples=2, median_ms=15)
    assert s["purposes"]["grade"]["spent"] == 7
    assert s["groups"]["control"]["spent"] == 8
    assert s["G01"]["attempts"][0]["spent"] == 42
    assert s["timing"]["task"] == dict(samples=1, median_ms=201)
    assert (
        s["timing"]["grading"]["median_ms"] == 20 and s["timing"]["diagnosis"]["median_ms"] == 102
    )


def test_workflow_is_separate_and_smoke_not_scored(root, case):
    workflow = workflow_card(case, "solve")
    j, (a, w), _ = fixed_batch(root, case, workflow)
    seal(j, case, a, turn(case))
    j.put(w, "attempt:skipped", {"reason": "evaluation_model_limit"})
    s = summarize(j.snapshot())
    assert s["coverage"] == [1, 1] and s["groups"]["workflow"]["coverage"] == [0, 1]
    j.put(a, "batch:suite", dict(suite="smoke"))
    assert summarize(j.snapshot())["first"] == [0, 0]


def test_awaited_card_and_real_transport_elapsed(root, case, monkeypatch):
    item = scenario(case, [dict(node_id="ask", prompt="查资料")], facts=[QUESTION + "=乙版"])
    j, (key,), profile = fixed_batch(root, item)
    clock = SimpleNamespace(elapsed=0, epoch=time.time())
    monkeypatch.setattr(
        dialogue,
        "time",
        SimpleNamespace(
            time=lambda: clock.epoch + clock.elapsed,
            monotonic=lambda: clock.elapsed,
            sleep=time.sleep,
        ),
    )

    def reply(payload):
        clock.elapsed = 1.25
        return {"answer": "乙版"}

    with (
        fixed_model(questions([QUESTION])) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        turns = dialogue.play(Chat(app, j, key), item, reply)
        assert turns[0].product["state"] == "completed"
        seal(j, item, key, *turns)
    result = summarize(j.snapshot())
    assert result["timing"]["waiting"] == dict(samples=1, median_ms=1250)
    row = result["roles"]["primary"]
    assert row["sent"] == len(model.packets) > 0
    assert row["input"] == 10 * len(model.packets) and row["output"] == 2 * len(model.packets)
    assert result["purposes"]["answer"]["sent"] == row["sent"]


def test_unanswerable_card_still_measures_wait(root, case):
    item = scenario(case, [dict(node_id="ask", prompt="查资料")])
    (t,), events, _ = exercise(root, item, questions([QUESTION]))
    assert t.branch == "invalid_case"
    waits = [e["value"] for e in events if e["event"].startswith("dialogue:wait:")]
    assert len(waits) == 1 and waits[0]["elapsed_ms"] >= 0


@pytest.mark.parametrize(
    ("prompt", "delivered"),
    [
        ("复述“找到。”", "找到。"),
        # With no library, the actual receipt must be the host's missing-evidence
        # message even if the simulated model claims to have found something.
        ("查资料", "本轮没有可核对的资料。请选择包含原文的资料库，或先添加资料再试。"),
    ],
)
def test_receipt_arriving_at_deadline_still_sealed_as_timeout(
    root, case, monkeypatch, prompt, delivered
):
    item = scenario(case, [dict(node_id="ask", prompt=prompt)])
    clock = SimpleNamespace(elapsed=0, epoch=time.time())
    monkeypatch.setattr(
        dialogue,
        "time",
        SimpleNamespace(
            time=lambda: clock.epoch + clock.elapsed,
            monotonic=lambda: clock.elapsed,
            sleep=time.sleep,
        ),
    )
    page = Chat.page

    def delayed(self, run):
        result = page(self, run)
        if result["state"] == "completed":
            clock.elapsed = item.user.timeout_s
        return result

    monkeypatch.setattr(Chat, "page", delayed)
    (f,), _, _ = exercise(
        root,
        item,
        lambda p: dict(text="找到。", citations=[]),
    )
    assert f.branch == "timeout"
    assert f.product["state"] == "completed" and f.delivery["answer"] == delivered
    assert assess(item, (f,)).independent == "skipped"


def test_declined_write_finishes_slot_without_executing_change(root, case):
    from evaluation.test_dialogue import DELIVER, FILE, RULE, g01_reply

    item = scenario(
        case,
        [
            dict(
                node_id="save",
                prompt=DELIVER,
                decisions=[RULE],
                branches=[dict(when="always", target="again")],
            ),
            dict(node_id="again", prompt=DELIVER),
        ],
        files=[FILE],
    )
    j, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(g01_reply("")) as model,
        instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        turns = dialogue.play(
            Chat(app, j, key), item, lambda _: pytest.fail("unexpected simulation")
        )
        seal(j, item, key, *turns)
    records = [t.tools[0] for t in turns]
    assert [t["state"] for t in records] == ["completed", "completed"]
    assert [t["status"] for t in records] == ["applied", "rejected"]
    tools = summarize(j.snapshot())["tools"]["by_tool"]["write_file"]
    assert tools["execution"] == [1, 2] and tools["rejected"] == 1 and tools["effective"] == 1
    assert tools["failed"] == 0 and tools["declined"] == 1


def test_manifest_keeps_absent_repetition_in_denominator_plan(batch):
    snap = batch.snapshot()
    snap["attempts"] = [a for a in snap["attempts"] if a["key"]["ordinal"] != 3]
    result = summarize(snap)
    assert result["stable"] == [0, 0] and result["G01"]["sequence"] == [
        "pass",
        "fail",
        "not_started",
    ]


def test_only_all_decided_passes_are_stable(root, case):
    item = card(case, "G01")
    bank = (item,)
    keys = schedule(bank, "full", repeat=5)
    j = Journal.create(root, freeze(fixed_profile(*bank), bank, keys, False), 0)
    for key in keys:
        seal(j, item, key, turn(item))
    result = summarize(j.snapshot())
    assert result["stable"] == [1, 1] and result["G01"]["independent"] == [5, 5]
    assert not result["G01"]["unstable"]


def test_pre_response_network_failure_is_unknown_dispatch(batch):
    key = Key("G01", "v1", "primary", 1)
    charge(batch, key, "interrupted", 23, None)
    snapshot = batch.snapshot()
    result = next(
        e["value"]
        for a in snapshot["attempts"]
        for e in a["events"]
        if e["event"] == "observation:interrupted:result"
    )
    result.update(status="network", http_status=None)
    role = summarize(snapshot)["roles"]["primary"]
    assert role["sent"] == 1 and role["unknown_sent"] == 1 and role["held"] == 23


def test_effective_only_for_verified_unambiguous_version(root, case):
    j, (k,), _ = fixed_batch(root, case)
    source = dict(
        kind="passage", ref="a", revision="r2", passage_id="p", material_id="m", page=2, version=3
    )
    tool = dict(tool="search_materials", state="completed", attempts=1, hits=[source])
    seal(
        j,
        case,
        k,
        turn(
            case,
            tools=(
                tool | dict(step="search.1"),
                tool | dict(step="search.2", hits=[source | dict(version=4)]),
                dict(
                    step="external.1",
                    tool="web_fetch",
                    state="completed",
                    attempts=1,
                    status="unavailable",
                ),
            ),
            delivery=dict(citations=[source | dict(opened=True)]),
        ),
    )
    s = j.snapshot()
    tools = summarize(s)["tools"]
    assert tools["effective"] == 1 and tools["execution"] == [2, 3]
    assert tools["failed"] == 1 and tools["declined"] == 0
    f = next(e["value"] for e in s["attempts"][0]["events"] if e["event"] == "facts:r")
    f["tools"][1]["hits"][0]["version"] = 3
    assert summarize(s)["tools"]["effective"] == 0


@pytest.mark.parametrize(
    "reason", ["evaluation_model_limit", "evaluation_deadline", "budget_or_duplicate"]
)
def test_limit_breakdown_preserves_specific_skip_reason(root, case, reason):
    j, (key,), _ = fixed_batch(root, case)
    product = dict(blocked=[dict(reason=reason, call_id="one")])
    seal(j, case, key, turn(case, product=product))
    report = summarize(j.snapshot())
    assert report["first"] == [0, 0] and report["reasons"]["first"] == {reason: 1}


def test_earlier_stage_success_does_not_precede_delivery_request(root, case):
    item = scenario(
        case,
        [
            dict(node_id="ask", prompt="先只核对", branches=[dict(when="always", target="save")]),
            dict(node_id="save", prompt="另存", help_kind="delivery"),
        ],
    )
    j, (key,), _ = fixed_batch(root, item)
    first = turn(item, delivered=True, branch="save")
    last = turn(item, delivered=True, help_kind="delivery").model_copy(
        update=dict(node_id="save", run_id="r2", request_id="req2")
    )
    seal(j, item, key, first, last)
    attempt = summarize(j.snapshot())["G01"]["attempts"][0]
    assert attempt["first_reached"] == "save"


def test_conflicting_transport_fingerprint_cannot_supply_usage(batch):
    snap = batch.snapshot()
    event = next(
        e for a in snap["attempts"] for e in a["events"] if e["event"] == "observation:one:result"
    )
    event["value"]["fingerprint"] = "b" * 64
    s = summarize(snap)
    assert s["spent"] == 35 and s["unknown_usage"] == 1 and s["input"] == 0


@pytest.mark.parametrize(
    ("receipt", "successes", "failures", "unresolved"),
    [
        (dict(status=None, tool=None), 0, 0, 1),
        ({}, 0, 0, 1),
        (dict(status="unavailable"), 0, 1, 0),
        (dict(status="found"), 1, 0, 0),
        (dict(status="empty"), 1, 0, 0),
    ],
)
def test_completed_external_slot_needs_receipt(
    root, case, receipt, successes, failures, unresolved
):
    j, (key,), _ = fixed_batch(root, case)
    slot = dict(
        step="external.search.1", tool="search_web_summaries", attempts=1, state="completed"
    )
    seal(j, case, key, turn(case, tools=(slot | receipt,)))
    tools = summarize(j.snapshot())["tools"]
    assert tools["execution"] == [successes, 1]
    assert tools["failed"] == failures
    assert tools["unresolved"] == unresolved


def test_file_use_requires_unique_effect_and_verified_file(case):
    from hashlib import sha256

    from evals.metrics import _tool_counts

    tools = []
    effects, files, after = [], [], {}
    for i, name in enumerate(("a", "b"), 1):
        fid, target = name * 32, name + ".md"
        effect = dict(effect_id=name, file_id=fid, operation="create", version=1)
        effects.append(effect)
        files.append(effect | dict(verified=True, target=target, text=name))
        after[fid] = dict(
            version=1,
            path_digest=sha256(target.encode()).hexdigest(),
            digest=sha256(name.encode()).hexdigest(),
        )
        tools.append(
            dict(
                tool="write_file",
                state="completed",
                step=f"write.{i}",
                effect_id=name,
                attempts=1,
                status="applied",
            )
        )
    f = turn(
        case,
        tools=tuple(tools),
        delivery=dict(files_changed=True, effects=effects, files=files, after=dict(files=after)),
    ).model_dump(mode="json")
    assert _tool_counts([f])["effective"] == 2
    f["delivery"]["files"][0]["effect_id"] = "unrelated"
    assert _tool_counts([f])["effective"] == 1
    f["tools"][0]["effect_id"] = "b"
    assert _tool_counts([f])["effective"] == 0
