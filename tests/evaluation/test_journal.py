"""Real SQLite transactions and synthetic prices. No network or product data."""

import json
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest
from evaluation.test_suites import sample as sample
from evaluation.test_suites import write

from evals.cases import Key, load_bank
from evals.cost import actual_cost, quote
from evals.journal import Journal
from evals.profile import freeze, load_profile


@pytest.fixture
def manifest(tmp_path, sample):
    bank = load_bank(write(tmp_path, sample))
    return freeze(load_profile(None), bank, (Key("B01", "r1", "primary", 1),), False)


@pytest.fixture
def root(tmp_path, monkeypatch):
    path = tmp_path / "batches"
    monkeypatch.setenv("STUDYROUTE_EVAL_HOME", str(path))
    return path


@pytest.fixture
def journal(root, manifest):
    return Journal.create(root, manifest, 100)


@pytest.fixture
def race(root, journal):
    start = Barrier(2)

    def compete(call):
        connection = Journal.open(root, journal.batch)
        start.wait(timeout=5)
        return connection.reserve(call, 80)

    with ThreadPoolExecutor(max_workers=2) as pool:
        grants = list(pool.map(compete, ("a", "b")))
    call = ("a", "b")[grants.index(True)]
    assert journal.mark_sent(call)
    journal.settle(call, None)
    other = Journal.open(root, journal.batch)
    reopened = other.snapshot()
    other.settle(call, 35)
    journal.settle(call, 35)
    return SimpleNamespace(grants=grants, reopened=reopened, final=journal.snapshot())


def test_last_budget_slot(race):
    assert sorted(race.grants) == [False, True]
    assert race.reopened["held"] == 80
    assert (race.final["spent"], race.final["held"]) == (35, 0)


@pytest.fixture
def unknown(journal, root):
    assert journal.reserve("request", 60)
    assert journal.mark_sent("request")
    journal.settle("request", None)
    resumed = Journal.open(root, journal.batch)
    assert not resumed.reserve("request", 5)
    assert not resumed.mark_sent("request")
    assert not resumed.reserve("other", 41)
    return resumed.snapshot()


def test_unknown_is_not_free(unknown):
    assert unknown["held"] > 0 and unknown["retryable"] is False
    assert unknown["pending"] == ["request"]
    assert unknown["calls"]["request"]["state"] == "unknown"


def test_only_one_send_and_no_automatic_resend(journal, root):
    assert journal.reserve("call", 100)
    assert not journal.reserve("call", 100)
    assert journal.snapshot()["calls"]["call"]["state"] == "registered"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(journal.mark_sent, ("call", "call"))) == [False, True]
    resumed = Journal.open(root, journal.batch)
    assert resumed.snapshot()["calls"]["call"]["state"] == "pending"
    assert not resumed.mark_sent("call")
    resumed.settle("call", 22, failed=True)
    assert resumed.snapshot()["spent"] == 22
    assert resumed.snapshot()["calls"]["call"]["state"] == "failed"
    assert not resumed.reserve("call", 1)
    assert resumed.reserve("next", 78)


def test_conflicting_receipts_pause_batch(journal, root):
    assert journal.reserve("first", 50)
    assert journal.mark_sent("first")
    assert journal.reserve("second", 20)
    journal.settle("first", 10)
    with pytest.raises(ValueError):
        journal.settle("first", 15)
    reopened = Journal.open(root, journal.batch)
    assert not reopened.reserve("third", 1)
    assert not reopened.mark_sent("second")
    data = reopened.snapshot()
    assert data["paused"]
    assert data["spent"] == 10
    assert data["calls"]["first"]["conflicts"] == [{"actual": 15, "state": "complete"}]


def test_insufficient_hold_stops_even_below_cap(journal):
    assert journal.reserve("one", 20)
    assert journal.mark_sent("one")
    journal.settle("one", 21)
    assert journal.snapshot()["spent"] == 21
    assert journal.snapshot()["paused"]
    assert not journal.reserve("two", 1)


@pytest.mark.parametrize("bad", [-1, True, 1.2, 1 << 63])
def test_invalid_money_rejected(journal, bad):
    with pytest.raises(ValueError):
        journal.reserve("bad", bad)
    assert journal.reserve("ok", 10)
    assert journal.mark_sent("ok")
    with pytest.raises(ValueError):
        journal.settle("ok", bad)
    assert journal.snapshot()["held"] == 10


def test_append_once_per_attempt_and_link_calls(journal, root, manifest):
    key = manifest.keys[0]
    other = Key("B01", "r1", "probe", 1)
    value = {"turn": "1", "step": "2", "command": "n", "status": "ready"}
    journal.put(key, "node:1", value)
    journal.put(key, "node:1", dict(reversed(value.items())))
    with pytest.raises(ValueError):
        journal.put(key, "node:1", {"different": True})
    with pytest.raises(ValueError):
        journal.put(Key("B01", "r2", "primary", 1), "node:1", value)
    journal.put(other, "node:1", {"status": "done"})
    journal.put(key, "revision:1", {"correct": True})
    assert journal.reserve("payment", 30, key=key, role="judge", phase="grade")
    saved = Journal.open(root, journal.batch)
    data = saved.snapshot()
    assert data["manifest"] == manifest.model_dump(mode="json")
    assert data["attempts"][0]["events"] == list(saved.read(key))
    assert saved.read(key) == (
        {"event": "node:1", "value": value},
        {"event": "revision:1", "value": {"correct": True}},
    )
    assert saved.read(other)[0]["value"]["status"] == "done"
    call = data["calls"]["payment"]
    assert call["role"] == "judge" and call["phase"] == "grade"
    assert call["key"] == data["attempts"][0]["key"]
    json.dumps(data, allow_nan=False)


def test_private_storage_and_link_rejection(journal, root):
    assert (
        stat.S_IMODE(root.stat().st_mode) == stat.S_IMODE(journal.directory.stat().st_mode) == 0o700
    )
    (db,) = journal.directory.glob("*.sqlite3")
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    target = db.rename(db.with_suffix(".copy"))
    db.symlink_to(target)
    with pytest.raises(ValueError):
        Journal.open(root, journal.batch)
    with pytest.raises(ValueError):
        journal.reserve("bad", 5)


def test_never_adopt_unmarked_nonempty_root(root, manifest):
    root.mkdir()
    (root / "unrelated").touch()
    with pytest.raises(ValueError):
        Journal.create(root, manifest, 100)
    assert [p.name for p in root.iterdir()] == ["unrelated"]


def test_reject_unsafe_roots(tmp_path, manifest, monkeypatch):
    (tmp_path / "alias").symlink_to(tmp_path)
    monkeypatch.setenv("STUDYROUTE_DATA_DIR", str(tmp_path / "personal"))
    for path in (
        tmp_path / "alias" / "test",
        tmp_path / "personal" / "nested",
        Path.cwd() / "batches",
    ):
        monkeypatch.setenv("STUDYROUTE_EVAL_HOME", str(path))
        with pytest.raises(ValueError):
            Journal.create(path, manifest, 100)
    monkeypatch.delenv("STUDYROUTE_EVAL_HOME")
    with pytest.raises(ValueError):
        Journal.create(tmp_path / "unconfigured", manifest, 100)


@pytest.fixture
def charge():
    return dict(
        version="v1",
        source="synthetic",
        valid_from="2020-01-01T00:00:00Z",
        valid_until="2099-01-01T00:00:00Z",
        currency="CNY",
        fx_cny="1",
        input="2",
        output="8",
        cached_input="0.50",
        peak_input="2",
        peak_output="8",
        extra="0",
    )


@pytest.fixture
def unpriced(charge):
    return {k: v for k, v in charge.items() if k != "input"}


def test_upper_charge(charge, unpriced):
    assert quote(charge, {"input": 1_000_000, "output": 200_000}) == 3_600_000
    with pytest.raises(ValueError):
        quote(unpriced, {"input": 1})


def test_peak_fx_cache_and_precise_rounding(charge):
    rates = dict(
        charge, currency="USD", fx_cny="7.1", peak_input="4", peak_output="10", extra="0.000001"
    )
    assert quote(rates, {"input": 3, "output": 2, "source": "fixed"}) == 235
    assert actual_cost(rates, {"input": 3, "output": 2, "cached_input": 2, "peak": False}) == 142
    assert actual_cost(rates, {"input": 3, "output": 2, "cached_input": 2, "peak": True}) == 185
    assert actual_cost(rates, {"input": 3, "output": 2, "cached_input": 2}) is None
    assert actual_cost(rates, {"input": 3, "output": 2, "peak": True}) is None
    assert actual_cost(charge, {"input": 3, "output": 2, "cached_input": 0}) == 22
    assert (
        quote(dict(charge, input="2.00000000000000000000000000001"), {"input": 1, "output": 1})
        == 11
    )


@pytest.mark.parametrize(
    "change",
    [
        {"fx_cny": "0"},
        {"valid_until": "2020-03-01T00:00:00Z"},
        {"valid_from": "2098-01-01T00:00:00Z"},
        {"extra": "NaN"},
        {"output": 2.0},
    ],
)
def test_invalid_rate(charge, change):
    with pytest.raises(ValueError):
        quote(charge | change, {"input": 1, "output": 1})


@pytest.mark.parametrize(
    "bounds",
    [
        {"input": 1},
        {"input": 0, "output": 1},
        {"input": True, "output": 1},
        {"input": 2, "output": 3, "source": ""},
        {"input": 2, "output": 3, "guess": True},
    ],
)
def test_unreliable_bounds(charge, bounds):
    with pytest.raises(ValueError):
        quote(charge, bounds)


def test_declined_request_is_not_a_hold_or_receipt(journal):
    assert not journal.reserve("blocked", 101)
    assert not journal.mark_sent("blocked")
    with pytest.raises(ValueError):
        journal.settle("blocked", 1)
    data = journal.snapshot()
    assert data["calls"]["blocked"]["state"] == "not_sent"
    assert data["calls"]["blocked"]["actual"] is None
    assert data["pending"] == []
    assert data["spent"] == data["held"] == 0
    assert journal.reserve("another", 100)


def test_forged_cap_never_increases_budget(journal):
    from dataclasses import replace

    forged = replace(journal, cap=500)
    with pytest.raises(ValueError):
        forged.reserve("unfunded", 400)
    assert journal.snapshot()["held"] == 0


def test_unknown_replay_never_erases_paid_usage(journal):
    assert journal.reserve("receipt", 30)
    assert journal.mark_sent("receipt")
    journal.settle("receipt", 10)
    journal.settle("receipt", None)
    assert journal.snapshot()["spent"] == 10
    assert journal.snapshot()["pending"] == []


def test_sidecar_hardlink_refused_before_db_open(journal, tmp_path):
    target = tmp_path / "unrelated"
    target.write_bytes(b"")
    (db,) = journal.directory.glob("*.sqlite3")
    sidecar = db.with_name(db.name + "-journal")
    sidecar.hardlink_to(target)
    with pytest.raises(ValueError):
        journal.snapshot()


def test_partial_or_invalid_usage_cannot_clear_hold(charge):
    assert actual_cost(charge, {"input": 10}) is None
    with pytest.raises(ValueError):
        actual_cost(charge, {"input": 10, "output": 0, "cached_input": 11})
    with pytest.raises(ValueError):
        actual_cost(charge, {"input": False, "output": 0, "cached_input": 0})


@pytest.mark.parametrize("failed", [True, False])
def test_equal_amount_opposite_terminal_receipts_pause_after_reopen(journal, root, failed):
    assert journal.reserve("call", 25)
    assert journal.mark_sent("call")
    journal.settle("call", 10, failed=failed)
    journal.settle("call", 10, failed=failed)
    assert not journal.snapshot()["paused"]
    for _ in range(2):
        with pytest.raises(ValueError):
            journal.settle("call", 10, failed=not failed)
    recovered = Journal.open(root, journal.batch)
    data = recovered.snapshot()
    assert data["paused"] and not recovered.reserve("another", 1)
    assert data["spent"] == 10
    call = data["calls"]["call"]
    assert call["state"] == ("failed" if failed else "complete")
    assert call["conflicts"] == [{"actual": 10, "state": "complete" if failed else "failed"}]


@pytest.mark.parametrize("actual", [None, 10])
def test_registration_cannot_settle_before_transport_claim(journal, root, actual):
    assert journal.reserve("reserved", 25)
    with pytest.raises(ValueError):
        journal.settle("reserved", actual)
    recovered = Journal.open(root, journal.batch)
    data = recovered.snapshot()
    assert data["calls"]["reserved"]["state"] == "registered"
    assert (data["spent"], data["held"]) == (0, 25)
    assert recovered.mark_sent("reserved")
