"""One frozen decision and a recoverable charge per reviewed node."""

import multiprocessing
from pathlib import Path

import pytest
from evaluation.fixed_model import fixed_model, fixed_profile
from evaluation.reference_model import judge_reply
from evaluation.test_grading import attempt
from evaluation.test_grading import item as item
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_recovery import interrupted
from evaluation.test_runner import configured

from evals import preflight, recovery
from evals.cases import Case, Key, _dump, load_bank
from evals.grading import Judge
from evals.journal import Journal
from evals.profile import Authorization
from evals.revisions import revised
from evals.sandbox import _events


@pytest.fixture(scope="module")
def cards():
    return {c.case_id: c for c in revised(load_bank(Path("evals/bank")))}


@pytest.fixture
def card(item):
    data = item.model_dump(mode="json")
    data["revision"] = "v2"
    data["rubric"]["stages"][0].update(review_required=True, hints=["核对题意", "再查原文"])
    return Case.model_validate_json(_dump(data))


def test_preflight_recounts_revised_cards_and_requires_real_grant(cards, monkeypatch):
    c = cards["B01"]
    keys = tuple(Key("B01", "v2", "primary", i) for i in (1, 2, 3))
    offline = preflight.inspect((c,), fixed_profile(c), keys, False, 0)
    assert offline["turns"] == 9
    assert offline["requests"] == dict(primary=72, control=24, judge=12, probe=1)
    monkeypatch.setenv("ONLY_FOR_TEST", "synthetic")
    p = configured(c)

    def check(profile, cap=10_000_000):
        return preflight.inspect((c,), profile, keys, True, cap)

    assert not check(p)["live_ready"]
    grants = tuple(
        Authorization(
            case_id=c.case_id,
            revision=c.revision,
            recipient=p.recipient("judge"),
            **rule.model_dump(),
        )
        for rule in c.scene.grants
        if rule.role == "judge"
    )
    p = p.model_copy(update=dict(grants=p.grants + grants))
    assert check(p)["live_ready"]
    assert not check(p, 28000)["live_ready"]
    assert not check(p.model_copy(update=dict(judge=p.judge.model_copy(update=dict(price=None)))))[
        "live_ready"
    ]


def test_bound_counts_only_longest_reachable_path(cards):
    from evals.stages import judge_bound, turn_bound

    assert judge_bound(cards["B01"], 3) == 12
    assert turn_bound(cards["G01"]) == 5
    assert judge_bound(cards["G01"], 3) == 20
    assert judge_bound(cards["G02"], 1) == 4
    for code in ("H02", "H03"):
        assert judge_bound(cards[code], 1) == 0


def _seal(judge, card, f, hints=0):
    from evals.stages import seal_stage

    return seal_stage(judge.journal, judge.key, card, (f,), hints, judge)


def _stage(j, key, field):
    return next(
        v for k, v in _events(j, key).items() if k.startswith("stage:") and k.endswith(":" + field)
    )


def test_judge_wire_template_leaves_the_verdict_until_after_scoring(root, card):
    import json

    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        assert _seal(Judge(j, f.key, endpoint=model.endpoint), card, f).independent == "pass"
        (request,) = model.requests
    packet = json.loads(request["messages"][1]["content"])
    criteria = json.loads(packet["criteria"])
    # The model fills this template left to right. It needs both scores before
    # declaring the verdict, regardless of the order of the six dimensions.
    assert list(criteria["response_shape"]) == ["scores", "independent"]
    fields = criteria["score_fields"]
    assert {k: v["minimum"] for k, v in fields.items()} == {"content": 2, "planning": 1}
    assert set(criteria["null_fields"]) == {"continuity", "recovery", "tools", "understanding"}


@pytest.mark.parametrize(
    "content,planning,reported,expected",
    [
        (2, 1, "pass", "pass"),
        (1, 2, "fail", "fail"),
        (2, 0, "fail", "fail"),
        (2, 1, "fail", "pending"),
        (1, 2, "pass", "pending"),
        (2, 0, "pass", "pending"),
    ],
)
def test_judge_thresholds_and_contradictions_are_sealed_once(
    root, card, content, planning, reported, expected
):
    from evaluation.test_grading import scores

    j, f = attempt(root, card)
    with fixed_model(lambda _: scores(content, planning, outcome=reported)) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        decision = _seal(judge, card, f)
        assert decision.independent == expected
        assert _seal(judge, card, f) == decision
        assert len(model.requests) == 1
    if expected == "pending":
        assert _stage(j, f.key, "detail") == {
            "status": "judge_invalid",
            "validation": "inconsistent_total",
        }


def test_freeze_before_branch_and_restart_without_second_call(root, card, monkeypatch):
    from evals.stages import saved_stage

    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        with interrupted(monkeypatch, "stage:"):
            _seal(judge, card, f)
        assert saved_stage(j, f.key, "n", 0) == f and not model.packets
        assert _seal(judge, card, f).independent == "pass"
        assert _seal(judge, card, f).independent == "pass"
        assert len(model.packets) == 1
        with pytest.raises(ValueError):
            _seal(judge, card, f.model_copy(update=dict(run_id="changed")))
        assert _stage(j, f.key, "decision")["independent"] == "pass"
        assert "attempt:complete" not in _events(j, f.key)
        assert recovery._linked(j, f.key, _events(j, f.key), j.snapshot()["calls"], card)


@pytest.mark.parametrize("reason", ["no_grant", "revoked", "conflict", "hard", "foreign"])
def test_refuses_unsafe_or_cross_attempt_referrals(root, card, reason):
    profile = fixed_profile(card)
    if reason == "no_grant":
        profile = profile.model_copy(
            update=dict(grants=tuple(p for p in profile.grants if p.role != "judge"))
        )
    if reason == "revoked":
        raw = card.model_dump(mode="json")
        raw["user"]["nodes"][0]["revoke_on_wait"].append(
            dict(role="judge", purpose="grade", refs=["doc"])
        )
        card = Case.model_validate_json(_dump(raw))
    j, f = attempt(
        root,
        card,
        profile=profile,
        model="qwen" if reason == "conflict" else "flash",
        product=dict(blocked=[dict(reason="marker")]) if reason == "hard" else None,
    )
    if reason == "revoked":
        j.put(f.key, "sandbox:restrict:n:wait", dict(node_id="n", phase="wait"))
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        if reason == "foreign":
            with pytest.raises(ValueError):
                _seal(judge, card, f.model_copy(update=dict(batch="other")))
        else:
            assert _seal(judge, card, f).independent == ("fail" if reason == "hard" else "pending")
        assert not model.packets and not j.snapshot()["calls"]


def _resume_stage(root, batch, card, f, endpoint, gate, results):
    journal = Journal.open(root, batch)
    gate.wait(timeout=10)
    result = _seal(Judge(journal, f.key, endpoint=endpoint), card, f)
    results.put(result.independent)


def test_two_processes_adopt_dispatched_unsent_once(root, card, monkeypatch):
    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        with interrupted(monkeypatch, "observation:"):
            _seal(judge, card, f)
        assert not model.packets
        assert recovery._account(j, {card.case_id: card})
        ctx = multiprocessing.get_context("spawn")
        gate = ctx.Barrier(2)
        results = ctx.Queue()
        workers = [
            ctx.Process(
                target=_resume_stage, args=(root, j.batch, card, f, model.endpoint, gate, results)
            )
            for _ in range(2)
        ]
        for w in workers:
            w.start()
        for w in workers:
            w.join(25)
            assert w.exitcode == 0
        assert "pass" in {results.get(timeout=1) for _ in workers}
        assert len(model.packets) == 1
        assert _stage(j, f.key, "decision")["independent"] == "pass"


def test_unknown_send_needs_settlement_then_explicit_new_attempt(root, card, monkeypatch):
    from evals.stages import regrade_stage

    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        mark = Journal.mark_sent

        def cut(self, cid, **kw):
            assert mark(self, cid, **kw)
            raise KeyboardInterrupt()

        with monkeypatch.context() as patch:
            patch.setattr(Journal, "mark_sent", cut)
            with pytest.raises(KeyboardInterrupt):
                _seal(judge, card, f)
        (cid,) = j.snapshot()["pending"]
        assert not recovery._account(j, {card.case_id: card})
        assert _seal(judge, card, f).independent == "pending"
        assert not model.packets

        def retry():
            return regrade_stage(
                j, f.key, card, "n", 0, judge, previous=cid, authorization="confirmed-1"
            )

        with pytest.raises(ValueError):
            retry()
        j.settle(cid, 0)
        assert _seal(judge, card, f).independent == "pending"
        assert not model.packets
        assert retry().independent == retry().independent == "pass"
        assert len(model.packets) == 1 and len(j.snapshot()["calls"]) == 2
        assert _stage(j, f.key, "decision")["independent"] == "pending"
        assert all("criteria" in p for p in model.packets)


def test_crash_after_validated_detail_only_replays_local_decision(root, card, monkeypatch):
    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        put = Journal.put

        def cut(self, key, event, value):
            put(self, key, event, value)
            if event.startswith("stage:") and event.endswith(":detail"):
                raise KeyboardInterrupt()

        with monkeypatch.context() as patch:
            patch.setattr(Journal, "put", cut)
            with pytest.raises(KeyboardInterrupt):
                _seal(judge, card, f)
        assert _seal(judge, card, f).independent == "pass"
        assert len(model.packets) == 1


def test_refuses_different_input_from_saved_turn(root, card):
    j, f = attempt(root, card)
    forged = f.model_copy(update=dict(delivery=f.delivery | dict(answer="替换原件")))
    with fixed_model(judge_reply) as model:
        with pytest.raises(ValueError):
            _seal(Judge(j, f.key, endpoint=model.endpoint), card, forged)
        assert not model.packets


def test_manual_review_is_append_only_and_cites_this_stage(root, card):
    from evals.review import record_stage

    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        original = _seal(judge, card, f)
        change = dict(revision="r1", independent="fail", reason="漏答", evidence_ids=[f.run_id])
        assert record_stage(j, f.key, "n", 0, change).independent == "fail"
        assert _seal(judge, card, f) == original
        with pytest.raises(ValueError):
            record_stage(j, f.key, "n", 0, change | dict(reason="冲突"))
        with pytest.raises(ValueError):
            record_stage(j, f.key, "n", 0, change | dict(revision="r2", evidence_ids=["other"]))
        with pytest.raises(ValueError):
            record_stage(j, f.key, "n", 0, change | dict(revision="r2", reason="NEVER_SEND"))
        assert len(model.packets) == 1


@pytest.mark.parametrize("wrong", ["phase", "amount"])
def test_never_adopts_mismatched_reservation(root, card, monkeypatch, wrong):
    j, f = attempt(root, card)
    original = Journal.reserve

    def cut(self, cid, amount, **kw):
        if wrong == "phase":
            kw["phase"] = "other"
        assert original(self, cid, int(wrong == "amount"), **kw)
        raise KeyboardInterrupt()

    j = Journal.create(root, j.manifest, 1)
    f = f.model_copy(update=dict(batch=j.batch))
    with fixed_model(judge_reply) as model, monkeypatch.context() as patch:
        patch.setattr(Journal, "reserve", cut)
        with pytest.raises(KeyboardInterrupt):
            _seal(Judge(j, f.key, endpoint=model.endpoint), card, f)
        assert not recovery._account(j, {card.case_id: card})
        assert not any(k.startswith("reconcile:registered:") for k in _events(j, f.key))
        assert not model.packets


def test_hints_are_distinct_and_single_use(root, card):
    from evals.stages import regrade_stage

    def fail(packet):
        result = judge_reply(packet)
        result["scores"]["content"]["score"] = 0
        return result | dict(independent="fail")

    j, f = attempt(root, card)
    with fixed_model(fail) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        for i in (0, 1, 2):
            fact = (
                f
                if i == 0
                else f.model_copy(update=dict(run_id=f"r{i}", request_id=f"q{i}", help_kind="hint"))
            )
            assert _seal(judge, card, fact, i).independent == "fail"
            assert _seal(judge, card, fact, i).independent == "fail"
        assert len(model.packets) == len(j.snapshot()["calls"]) == 3
        assert "再查原文" not in model.packets[1]["prompt"]
        assert "再查原文" in model.packets[2]["prompt"]
        with pytest.raises(ValueError):
            regrade_stage(
                j,
                f.key,
                card,
                "n",
                0,
                judge,
                previous=next(iter(j.snapshot()["calls"])),
                authorization="again",
            )


def test_recovery_before_attempt_completion_uses_real_chat_receipt(root, cards, monkeypatch):
    from evaluation.fixed_model import fixed_batch
    from evaluation.reference_model import offline_reply

    from evals.chat import Chat
    from evals.dialogue import _Dialogue
    from evals.sandbox import instance
    from evals.stages import saved_stage

    c = cards["A01"]
    j, (key,), profile = fixed_batch(root, c)
    with fixed_model(offline_reply(c)) as model:
        judge = Judge(j, key, endpoint=model.endpoint)
        with instance(j, key, c, profile, fixed_endpoint=model.endpoint) as app:
            f, stop = _Dialogue(Chat(app, j, key), c, lambda _: pytest.fail()).turn(c.user.nodes[0])
            assert not stop
            with interrupted(monkeypatch, "observation:"):
                _seal(judge, c, f)
        count = len(model.packets)
        plan = recovery.reconcile(j, j.manifest)
        assert not plan["blocked"] and len(plan["ready"]) == 1
        frozen = saved_stage(j, key, f.node_id, 0)
        assert _seal(judge, c, frozen).independent == "pass"
        assert _seal(judge, c, frozen).independent == "pass"
        assert len(model.packets) == count + 1 and "criteria" in model.packets[-1]


def test_denied_earlier_stage_permission_applies_to_every_later_stage(root, card):
    raw = card.model_dump(mode="json")
    raw["user"]["nodes"][0]["revoke_on_wait"].append(
        dict(role="judge", purpose="grade", refs=["doc"])
    )
    card = Case.model_validate_json(_dump(raw))
    j, f = attempt(root, card)
    j = Journal.create(root, j.manifest, 0)
    f = f.model_copy(update=dict(batch=j.batch))
    first = f.model_copy(
        update=dict(permissions=f.permissions | dict(changes=[dict(node_id="n", phase="wait")]))
    )
    second = f.model_copy(update=dict(run_id="r2", request_id="q2", help_kind="hint"))
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        assert _seal(judge, card, first).reason == "judge_denied"
        assert _seal(judge, card, second, 1).reason == "judge_denied"
        assert not model.packets


@pytest.mark.parametrize("malformed", [False, True])
def test_unrelated_dispatch_cannot_be_adopted(root, card, monkeypatch, malformed):
    j, f = attempt(root, card)
    put = Journal.put

    def cut(self, key, event, value):
        if event.endswith(":dispatch"):
            if malformed:
                value = {k: v for k, v in value.items() if k != "request_id"}
            else:
                value = value | dict(alias="foreign")
            put(self, key, event, value)
            raise KeyboardInterrupt()
        put(self, key, event, value)

    with fixed_model(judge_reply) as model, monkeypatch.context() as patch:
        patch.setattr(Journal, "put", cut)
        with pytest.raises(KeyboardInterrupt):
            _seal(Judge(j, f.key, endpoint=model.endpoint), card, f)
        assert not recovery._account(j, {card.case_id: card})
        assert not any(k.startswith("reconcile:registered:") for k in _events(j, f.key))
        assert not model.packets


def test_billed_receipt_without_scores_never_reissues_on_auto_resume(root, card, monkeypatch):
    from evals.stages import regrade_stage

    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        with monkeypatch.context() as patch:

            def cut(*args, **kwargs):
                raise KeyboardInterrupt()

            patch.setattr(Journal, "settle", cut)
            with pytest.raises(KeyboardInterrupt):
                _seal(judge, card, f)
        (cid,) = j.snapshot()["pending"]
        assert recovery._account(j, {card.case_id: card})
        assert _seal(judge, card, f).independent == "pending"
        assert len(model.packets) == 1
        assert j.snapshot()["calls"][cid]["state"] == "complete"
        assert (
            regrade_stage(
                j, f.key, card, "n", 0, judge, previous=cid, authorization="approved"
            ).independent
            == "pass"
        )
        assert len(model.packets) == 2
        assert _stage(j, f.key, "decision")["independent"] == "pending"


def test_sealed_attempt_matches_each_delivery_and_final_decision(root, card, monkeypatch):
    from evals.profile import _digest

    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        with interrupted(monkeypatch, "stage:"):
            _seal(judge, card, f)
        raw = f.model_dump(mode="json")
        j.put(f.key, "attempt:complete", dict(digest=_digest([raw])))
        with pytest.raises(ValueError):
            recovery._sealed(j, f.key, _events(j, f.key))
        assert _seal(judge, card, f).independent == "pass"
        events = _events(j, f.key)
        assert recovery._sealed(j, f.key, events) == (f,)
        changed = events["facts:" + f.run_id]
        changed["delivery"]["answer"] = "改变回答"
        events["attempt:complete"]["digest"] = _digest([changed])
        with pytest.raises(ValueError):
            recovery._sealed(j, f.key, events)


def test_new_fact_card_with_no_legacy_dimension_is_still_judged(root, card):
    import json

    raw = card.model_dump(mode="json")
    stage = raw["rubric"]["stages"][0]
    stage["assertions"] = [a for a in stage["assertions"] if a["kind"] != "judge"]
    card = Case.model_validate_json(_dump(raw))
    j, f = attempt(root, card)
    with fixed_model(judge_reply) as model:
        judge = Judge(j, f.key, endpoint=model.endpoint)
        assert _seal(judge, card, f).independent == "pass"
        assert json.loads(model.packets[0]["criteria"])["critical"] == {"content": True}
        j.put(f.key, "observation:late:result", dict(role="control", model="qwen"))
        original = _stage(j, f.key, "decision")
        reopened = Judge(Journal.open(root, j.batch), f.key, endpoint=model.endpoint)
        for reader in (judge, reopened, reopened):
            v = _seal(reader, card, f)
            assert (v.independent, v.reason) == ("pending", "judge_conflict")
        assert _stage(j, f.key, "decision") == original
        assert original["independent"] == "pass"
        assert len(model.packets) == 1


@pytest.mark.parametrize(
    "change", ["missing", "order", "node", "help", "submission", "blocked", "extra", "type"]
)
def test_sealed_disallows_dropped_reordered_or_rewritten_evidence(root, card, change):
    from evals.profile import _digest

    original, first = attempt(root, card)
    j = Journal.create(root, original.manifest, 0)
    first = first.model_copy(update=dict(batch=j.batch))
    second = first.model_copy(update=dict(request_id="retry", run_id="run2", help_kind="hint"))
    judge = Judge(j, first.key, disabled=True)
    for i, f in enumerate((first, second)):
        assert _seal(judge, card, f, i).reason == "judge_unavailable"
    turns = [f.model_dump(mode="json") for f in (first, second)]
    if change == "missing":
        turns.pop()
    elif change == "order":
        turns.reverse()
    elif change == "node":
        turns[0]["node_id"] = "foreign"
    elif change == "help":
        turns[1]["help_kind"] = "none"
    elif change == "submission":
        turns[0]["submission"]["lost_receipt"] = True
    elif change == "blocked":
        turns[1]["product"]["blocked"] = [dict(reason="marker")]
    elif change == "extra":
        turns[1]["product"]["unknown_field"] = 1
    elif change == "type":
        turns[1]["submission"]["memory"] = 1
    for raw in turns:
        j.put(first.key, "facts:" + raw["run_id"], raw)
    j.put(first.key, "attempt:complete", dict(digest=_digest(turns)))
    with pytest.raises(ValueError):
        recovery._sealed(j, first.key, _events(j, first.key))


def test_sealed_allows_only_new_branch_metadata(root, card):
    from evals.profile import _digest

    old, f = attempt(root, card)
    j = Journal.create(root, old.manifest, 0)
    f = f.model_copy(update=dict(batch=j.batch))
    assert _seal(Judge(j, f.key, disabled=True), card, f).reason == "judge_unavailable"
    turn = f.model_copy(
        update=dict(
            branch="end",
            before_hint="fail",
            delivered=False,
            product=f.product | dict(node_result="fail", branch_changed=True),
        )
    )
    raw = turn.model_dump(mode="json")
    j.put(f.key, "facts:" + f.run_id, raw)
    j.put(f.key, "attempt:complete", dict(digest=_digest([raw])))
    assert recovery._sealed(j, f.key, _events(j, f.key)) == (turn,)
