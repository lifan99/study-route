"""Opt-in metered chat batches. Use synthetic prices and a local ledger only."""

from contextlib import ExitStack
from pathlib import Path

import pytest
from evaluation.test_journal import root as root
from evaluation.test_runner import configured

from evals.cases import load_bank
from evals.journal import Journal
from evals.preflight import inspect
from evals.profile import Authorization, Profile, freeze
from evals.revisions import revised
from evals.runner import _Batch
from evals.sandbox import _events
from evals.suites import schedule
from study_route.activities.chat_settings import NATIVE_COMPATIBILITY
from study_route.agent.chat_model import ChatModelGateway


@pytest.fixture(autouse=True)
def synthetic_control(monkeypatch):
    """The metered rehearsal has a distinct loopback control. Never register a live route."""
    control = ChatModelGateway(base_url="http://127.0.0.1/v1", model="pro")
    monkeypatch.setitem(
        NATIVE_COMPATIBILITY,
        (control.route_id, control.model, control.config_revision),
        frozenset({"parallel_tool_calls"}),
    )


@pytest.fixture(scope="module")
def cards():
    return revised(load_bank(Path("evals/bank")))


@pytest.fixture
def profile(cards, monkeypatch):
    monkeypatch.setenv("ONLY_FOR_TEST", "unused")
    item = next(c for c in cards if c.case_id == "A01")
    p = configured(item)
    judges = tuple(
        Authorization(
            case_id=item.case_id,
            revision=item.revision,
            recipient=p.recipient("judge"),
            **grant.model_dump(),
        )
        for grant in item.scene.grants
        if grant.role == "judge"
    )
    return p.model_copy(update={"grants": p.grants + judges})


def test_admission_is_explicit_and_preserves_the_full_quote(cards, profile):
    keys = schedule(cards, "quick", only={"A01"})
    original = inspect(cards, profile, keys, True, 56000)
    assert "metered" not in profile.model_dump()
    assert not original["live_ready"] and original["missing"] == ["budget"]
    p = Profile.model_validate_json(profile.model_copy(update={"metered": True}).model_dump_json())
    info = inspect(cards, p, keys, True, 56000)
    assert info["metered"] and info["live_ready"] and not info["covers_worst_case"]
    assert info["sends"] == 0 and info["cost_micro_cny"] == original["cost_micro_cny"]
    assert info["fingerprint"] != original["fingerprint"]
    assert not inspect(cards, p, keys, True, 55999)["live_ready"]
    for update in (dict(price=None), dict(key_env="ABSENT"), dict(model="unsupported")):
        blocked = p.model_copy(update={"control": p.control.model_copy(update=update)})
        report = inspect(cards, blocked, keys, True, 56000)
        assert "control" in report["missing"] and not report["live_ready"]


def test_only_v2_chat_may_be_metered(cards, profile):
    p = profile.model_copy(update={"metered": True})
    for bank, suite in ((cards, "workflow"), (load_bank(Path("evals/bank")), "quick")):
        with pytest.raises(ValueError, match="chat v2"):
            inspect(bank, p, schedule(bank, suite), True, 56000)


def test_unsettled_request_blocks_another_even_with_spare_budget(root, cards, profile):
    p = profile.model_copy(update={"metered": True})
    keys = schedule(cards, "quick", only={"A01"})
    j = Journal.create(root, freeze(p, cards, keys, True), 100000)
    assert j.reserve("first", 28000)
    assert not j.reserve("registered", 28000)
    assert j.mark_sent("first")
    assert not j.reserve("pending", 28000)
    j.settle("first", None)
    reopened = Journal.open(root, j.batch)
    assert not reopened.reserve("unknown", 28000)
    assert reopened.snapshot()["pending"] == ["first"]
    reopened.settle("first", 250)
    assert j.reserve("next", 28000)


def test_quick_first_does_not_change_standard_schedule(cards, profile):
    from evals.suites import execution_order

    keys = schedule(cards, "standard")
    p = profile.model_copy(update={"metered": True})
    order = execution_order(keys, p, "standard")
    assert order[:8] == schedule(cards, "quick")
    assert order[8:] == tuple(k for k in keys if k not in order[:8])
    assert len(order) == len(set(order)) == 50
    assert keys == schedule(cards, "standard") == execution_order(keys, profile, "standard")
    assert execution_order(keys, p, "full") == keys


def test_runner_skips_unstarted_attempts_when_balance_falls_below_minimum(
    cards, profile, root, monkeypatch
):
    keys = schedule(cards, "standard", only={"A01", "A02"})
    p = profile.model_copy(update={"metered": True})
    j = Journal.create(root, freeze(p, cards, keys, True), 56000)
    attempts = []

    def charge(key):
        attempts.append(key)
        assert j.reserve("first", 28000, key=key, role="primary", phase="chat")
        assert j.mark_sent("first")
        j.settle("first", 1)

    with ExitStack() as stack:
        driver = _Batch(j, {c.case_id: c for c in cards}, None, stack, "standard")
        monkeypatch.setattr(driver, "attempt", charge)
        assert not driver.run()
    assert attempts == [keys[0]]
    assert _events(j, keys[1])["attempt:skipped"] == {"reason": "budget"}
    assert j.snapshot()["spent"] == 1


@pytest.mark.parametrize("case_id", ["H02", "H03"])
def test_local_verdict_needs_no_judge_price(cards, monkeypatch, case_id):
    monkeypatch.setenv("ONLY_FOR_TEST", "unused")
    item = next(c for c in cards if c.case_id == case_id)
    keys = schedule(cards, "standard", only={case_id})
    p = configured(item)
    p = p.model_copy(update={"metered": True, "judge": p.judge.model_copy(update={"price": None})})
    info = inspect(cards, p, keys, True, 28000)
    assert info["live_ready"] and info["sends"] == 0
    assert not info["roles"]["judge"]["cases"]
    assert not inspect(cards, p, keys, True, 27999)["live_ready"]


def test_mixed_schedule_can_start_only_an_affordable_card(cards, profile, root, monkeypatch):
    items = {c.case_id: c for c in cards}
    keys = schedule(cards, "standard", only={"A01", "H02"})
    p = profile.model_copy(
        update={"metered": True, "grants": profile.grants + configured(items["H02"]).grants}
    )
    assert inspect(cards, p, keys, True, 28000)["live_ready"]
    unpriced = p.model_copy(update={"judge": p.judge.model_copy(update={"price": None})})
    assert not inspect(cards, unpriced, keys, True, 28000)["live_ready"]
    j = Journal.create(root, freeze(p, cards, keys, True), 28000)
    attempts = []
    with ExitStack() as stack:
        driver = _Batch(j, items, None, stack, "standard")
        monkeypatch.setattr(driver, "attempt", attempts.append)
        assert not driver.run()
    assert attempts == [keys[1]]
    assert _events(j, keys[0])["attempt:skipped"] == {"reason": "budget"}
    assert j.snapshot()["spent"] == 0
