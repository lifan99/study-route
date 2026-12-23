"""Dispatch through isolated StudyRoute HTTP instances and fixed loopback models."""

import json
import os
import shutil
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model, fixed_profile, simple
from evaluation.reference_model import offline_reply
from evaluation.test_diagnosis import book, miss
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case

from evals.capabilities import NATIVE_CHECKS
from evals.cases import CASE_IDS, Key, load_bank
from evals.journal import Journal
from evals.metrics import summarize
from evals.profile import Authorization, Profile, freeze
from evals.review import sample, verdicts
from evals.sandbox import _events, instance
from evals.suites import schedule


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    original = socket.socket.connect

    def connect(sock, address):
        assert address[0] == "127.0.0.1"
        return original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(scope="module")
def bank():
    return load_bank(Path("evals/bank"))


@pytest.fixture
def cli(tmp_path):
    # Abort even on a DNS lookup. This also catches a probe swallowed by the CLI.
    (tmp_path / "sitecustomize.py").write_text(
        "import sys, os\n"
        "def guard(name, args):\n"
        "    if name in ('socket.connect', 'socket.getaddrinfo'): os._exit(99)\n"
        "sys.addaudithook(guard)\n"
    )

    def run(*args):
        env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), PYTHONPATH=str(tmp_path))
        return subprocess.run(
            [sys.executable, "-m", "evals", *args], env=env, capture_output=True, text=True
        )

    return run


def test_preflight_without_secrets(cli):
    p = cli("preflight", "--suite", "standard")
    assert p.returncode == 0, p.stderr
    info = json.loads(p.stdout)
    assert (info["cases"], info["attempts"], info["sends"]) == (40, 50, 0)
    assert info["missing"] and not info["live_ready"]
    assert info["model_connection"] == "offline"
    assert info["roles"]["primary"]["blocked"]["A01"]
    assert info["cost_micro_cny"] == [0, None]
    assert info["turns"] > 50 and info["requests"]["primary"] == 8 * info["turns"]
    assert info["protocol"] == 4 and info["engine"] == 2
    assert len(info["fingerprint"]) == 64


@pytest.fixture
def archive(tmp_path, monkeypatch):
    from evals import profile

    # A ZIP extracted inside another checkout must never borrow the parent revision.
    (tmp_path / ".git").mkdir()
    root = tmp_path / "archive"
    agent = Path("src/study_route/agent")
    shutil.copytree(agent, root / agent, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(profile, "_ROOT", root)
    return root


def test_archive_preflight_only_schedules_offline(archive, capsys):
    from evals.__main__ import main
    from evals.profile import load_profile

    assert main(["preflight", "--suite", "standard"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert (info["cases"], info["attempts"], info["sends"]) == (40, 50, 0)
    assert info["fingerprint"] is None and not info["live_ready"]
    assert main(["preflight", "--live"]) == 2
    assert "git clone" in capsys.readouterr().err
    live = load_profile(None).model_copy(update={"mode": "live"})
    path = archive / "live.json"
    path.write_text(live.model_dump_json())
    assert main(["preflight", "--profile", str(path)]) == 2
    assert "git clone" in capsys.readouterr().err


def test_broken_checkout_does_not_fall_back_to_archive(archive, capsys):
    from evals.__main__ import main

    (archive / ".git").write_text("gitdir: missing-worktree\n")
    assert main(["preflight"]) == 2
    captured = capsys.readouterr()
    assert not captured.out and "Git" in captured.err and "Traceback" not in captured.err


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "--suite", "smoke"],
        ["run", "--suite", "smoke", "--live", "--budget-cny", "1"],
        ["run", "--live"],
        ["preflight", "--repeat", "3"],
        ["preflight", "--suite", "smoke", "--case", "A01"],
        ["preflight", "--case", "SMOKE"],
        ["preflight", "--tag", "missing"],
        ["preflight", "--budget-cny", "0.0000001"],
        ["preflight", "--budget-cny", "NaN"],
        ["preflight", "--budget-cny", "-1"],
    ],
)
def test_reject_without_any_probe(cli, arguments):
    assert cli(*arguments).returncode == 2


def test_filter_and_full_workflow_limits(cli):
    p = cli("preflight", "--suite", "full", "--repeat", "5", "--case", "W01", "--tag", "专项")
    info = json.loads(p.stdout)
    assert info["partial"] and info["cases"] == 1 and info["attempts"] == 5
    assert info["workflow_limits"]["max_model_calls"] == 64
    assert info["requests"]["primary"] == 40


def configured(item, endpoint="http://127.0.0.1/v1"):
    route = dict(
        channel="test",
        model="fixed-chat",
        endpoint=endpoint,
        capabilities=["json_object", *NATIVE_CHECKS],
        key_env="ONLY_FOR_TEST",
        price=dict(
            version="v1",
            source="test",
            valid_from="2020-01-01T00:00:00Z",
            valid_until="2099-01-01T00:00:00Z",
            currency="CNY",
            fx_cny="1",
            input="1",
            output="1",
            cached_input="1",
            peak_input="1",
            peak_output="1",
            extra="0",
        ),
        bounds=dict(source="test", input=20000, output=8000),
    )
    p = Profile.model_validate_json(
        json.dumps(
            dict(
                mode="live",
                primary=route,
                simulator=route,
                judge=route | dict(model="qwen"),
                control=route | dict(model="pro"),
            )
        )
    )
    return p.model_copy(
        update={
            "grants": tuple(
                Authorization(
                    case_id=item.case_id,
                    revision=item.revision,
                    recipient=p.recipient(rule.role),
                    **rule.model_dump(),
                )
                for rule in item.scene.grants
                if rule.role != "judge"
            )
        }
    )


def test_live_preflight_cost_permissions_and_bounds(bank, monkeypatch):
    from evals.preflight import inspect

    item = bank[0]
    p = configured(item)
    keys = schedule((item,), "quick")
    monkeypatch.setenv("ONLY_FOR_TEST", "do-not-read")
    get = type(os.environ).__getitem__

    def guard(env, key):
        assert key != "ONLY_FOR_TEST"
        return get(env, key)

    monkeypatch.setattr(type(os.environ), "__getitem__", guard)

    def report(profile=p, cap=1000000):
        return inspect((item,), profile, keys, True, cap)

    info = report()
    assert info["live_ready"] and info["roles"]["judge"]["blocked"]["A01"]
    assert info["roles"]["primary"]["per_request_micro_cny"] == 28000
    assert "do-not-read" not in json.dumps(info)
    assert not report(cap=None)["live_ready"] and not report(cap=27999)["live_ready"]
    for update in [
        dict(bounds=None),
        dict(price=None),
        dict(capabilities=()),
        dict(key_env="ABSENT"),
        dict(model="other"),
    ]:
        changed = p.model_copy(update=dict(primary=p.primary.model_copy(update=update)))
        assert not report(changed)["live_ready"]


def test_diagnostic_claim_has_one_durable_owner(root, bank):
    from evals.runner import claim

    j, _, _ = fixed_batch(root, bank[0])
    slot = Key("A01", "v1", "control", 1)
    barrier = Barrier(2)

    def compete(_):
        other = Journal.open(root, j.batch)
        barrier.wait(5)
        return claim(other, slot, 1)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(compete, range(2))) == [False, True]
    token = _events(j, slot)["diagnosis:claim"]["token"]
    assert token and not claim(j, slot, 1)
    assert _events(j, slot)["diagnosis:claim"]["token"] == token


@contextmanager
def fixed(item, key):
    with fixed_model(offline_reply(item)) as model:
        yield model.endpoint


def offline_batch(root, bank, suite):
    p = fixed_profile(*bank)
    return Journal.create(root, freeze(p, bank, schedule(bank, suite), False), 0)


@pytest.mark.parametrize("suite, count", [("quick", 8), ("standard", 50), ("workflow", 2)])
def test_run_order(root, bank, suite, count, capsys):
    from evals.runner import execute

    j = offline_batch(root, bank, suite)
    result = execute(j, j.manifest.profile, bank, suite=suite, fixed=fixed)
    assert result["complete"] and result["label"] == "固定模型演练"
    snap = j.snapshot()
    grades = verdicts(snap)
    assert len(grades) == count
    assert all(v.independent == "pass" for v in grades.values()), grades
    assert not snap["held"] and not snap["spent"] and not snap["pending"]
    assert all(r["actual"] == 0 for r in snap["calls"].values())
    assert not any(p.is_dir() for p in j.directory.glob("attempt-*"))
    summary = summarize(snap)
    assert summary["partial"] is False and summary["suite"] == suite
    rows = [json.loads(s) for s in capsys.readouterr().err.splitlines()]
    assert len(rows) == sum(len(v.evidence_ids) for v in grades.values())
    assert all(r["batch"] == j.batch and r["spent"] == r["held"] == 0 for r in rows)
    for row in snap["attempts"]:
        events = [e["event"] for e in row["events"]]
        assert events.index("attempt:intent") < events.index("sandbox:created")
        assert events.index("attempt:complete") < events.index("verdict:objective")
        assert {"timing:task", "timing:grading"} <= set(events)
    if suite == "standard":
        ordered = list(dict.fromkeys((r["case_id"], r["ordinal"]) for r in rows))
        assert len(ordered) == 50 and len({c for c, _ in ordered[:40]}) == 40
        assert {r["role"] for r in snap["calls"].values()} == {"primary", "simulator", "judge"}
        assert len(sample(snap)) >= 8
        assert _events(j, j.manifest.keys[0])["batch:calibration"]["first"]
        assert not execute(j, j.manifest.profile, bank, fixed=fixed, suite=suite)["sends"]


def test_two_standard_batches_only_calibrate_once(root, bank):
    from evals.runner import calibrate

    a, b = [offline_batch(root, bank, "standard") for _ in range(2)]
    for j in (a, b, a):
        calibrate(j)
    assert _events(a, a.manifest.keys[0])["batch:calibration"]["first"]
    assert not _events(b, b.manifest.keys[0])["batch:calibration"]["first"]


def test_actual_diagnostics_follow_all_grades_and_are_not_repeated(root, case, bank):
    from evals.runner import execute

    items = (book(case), bank[1])
    j, keys, profile = fixed_batch(root, *items)

    @contextmanager
    def models(item, key):
        if key.role == "control":
            assert all("verdict:original" in _events(j, k) for k in keys)
        with fixed_model(miss if item == items[0] else offline_reply(item)) as model:
            yield model.endpoint

    result = execute(j, profile, items, fixed=models, suite="standard")
    assert result["complete"] and result["partial"]
    events = _events(j, keys[0])
    assert events["diagnosis:free"]["search"]["standard_rank"] == 1
    assert events["diagnosis:final"]["control"]["outcome"] == "fail"
    assert events["diagnosis:final"]["supplement"]["stage"] == "plan"
    snap = j.snapshot()
    assert sum(c["role"] == "probe" for c in snap["calls"].values()) == 1
    assert len(snap["attempts"]) == 4
    execute(j, profile, items, fixed=models, suite="standard")
    assert j.snapshot() == snap


def test_partial_permissions_and_safe_failures(root, bank):
    from evals.runner import execute

    item = bank[0]

    def create(deny):
        p = fixed_profile(item)
        p = p.model_copy(update=dict(grants=tuple(g for g in p.grants if g.role != deny)))
        return Journal.create(root, freeze(p, (item,), schedule((item,), "quick"), False), 0)

    for deny in ("primary", "judge"):
        j = create(deny)
        result = execute(j, j.manifest.profile, (item,), fixed=fixed, suite="quick")
        if deny == "primary":
            assert not result["complete"] and not j.snapshot()["calls"]
        else:
            assert not any(c["role"] == "judge" for c in j.snapshot()["calls"].values())
            pending = verdicts(j.snapshot())[j.manifest.keys[0]]
            assert pending.independent == "pending"
            assert pending.reason == "judge_denied"
    j = create("none")
    assert j.reserve("lost", 0) and j.mark_sent("lost")
    assert not execute(j, j.manifest.profile, (item,), fixed=fixed, suite="quick")["complete"]
    assert list(j.snapshot()["calls"]) == ["lost"]


def test_smoke_has_no_formal_result(root):
    from evals.runner import execute, smoke

    item = smoke()
    assert item.case_id == "SMOKE" and item.case_id not in CASE_IDS
    j, _, p = fixed_batch(root, item)

    @contextmanager
    def local(item, key):
        with fixed_model(simple) as model:
            yield model.endpoint

    assert execute(j, p, (item,), fixed=local, suite="smoke")["complete"]
    snap = j.snapshot()
    assert snap["calls"] and not verdicts(snap) and summarize(snap)["coverage"] == [0, 0]


def test_cleanup_checks_identity_lock_and_unresolved_sends(root, bank):
    from evals.sandbox import cleanup

    item = bank[0]
    j, (key,), profile = fixed_batch(root, item)
    with fixed_model() as model:
        with instance(j, key, item, profile, fixed_endpoint=model.endpoint) as app:
            with pytest.raises(ValueError):
                cleanup(app)
        assert j.reserve("unfinished", 0, key=key)
        assert not cleanup(app) and app.root.exists()
        assert j.mark_sent("unfinished")
        j.settle("unfinished", 0)
        sibling = root / "untouched"
        sibling.mkdir()
        (app.root / "link").symlink_to(sibling)
        with pytest.raises(ValueError):
            cleanup(app)
        assert sibling.exists()
        (app.root / "link").unlink()
        assert cleanup(app) and not app.root.exists()


def test_stopped_unacknowledged_submission_must_be_preserved(root, bank):
    from evals.sandbox import cleanup

    item = bank[0]
    j, (key,), p = fixed_batch(root, item)
    with fixed_model() as model:
        with instance(j, key, item, p, fixed_endpoint=model.endpoint) as app:
            j.put(key, "chat:submit:unknown", dict(request_id="unknown"))
        assert not cleanup(app)
        assert app.root.exists()
        j.put(key, "chat:receipt:unknown", dict(run_id="r"))
        j.put(key, "chat:command:r:one", dict(command_id="one"))
        assert not cleanup(app)
        j.put(key, "chat:result:chat:command:r:one", dict(status=200))
        assert cleanup(app)


def test_live_preflight_rejects_modified_published_material(bank, monkeypatch):
    from evals.preflight import inspect

    item = next(c for c in bank if c.case_id == "B01")
    first, *rest = item.scene.materials
    changed = first.model_copy(update=dict(pages=("unfrozen",)))
    scene = item.scene.model_copy(update=dict(materials=(changed, *rest)))
    p = configured(item)
    monkeypatch.setenv("ONLY_FOR_TEST", "placeholder")
    with pytest.raises(ValueError):
        inspect(
            (item.model_copy(update=dict(scene=scene)),),
            p,
            schedule((item,), "quick"),
            True,
            1000000,
        )


def test_preflight_cannot_charge_with_old_receipt_or_untrusted_order(root, bank):
    from evals.runner import execute

    items = (bank[1], bank[0])
    j, _, p = fixed_batch(root, *items)
    with pytest.raises(ValueError):
        execute(j, p, items, fixed=fixed, suite="standard")
    assert not j.snapshot()["calls"]


def test_kept_reservation_and_unresolved_attempt_never_dispatched(root, bank):
    from evals.runner import execute

    item = bank[0]
    old, (key,), p = fixed_batch(root, item)
    j = Journal.create(root, old.manifest, 100)
    assert j.reserve("pending", 90, key=key, role="primary")
    assert j.mark_sent("pending")
    j.settle("pending", None)
    assert not execute(j, p, (item,), fixed=fixed, suite="quick")["complete"]
    assert j.snapshot()["held"] == 90
    j.settle("pending", 55)
    with pytest.raises(RuntimeError):
        execute(j, p, (item,), fixed=fixed, suite="quick")
    assert list(j.snapshot()["calls"]) == ["pending"] and j.snapshot()["spent"] == 55


def test_later_batches_retain_serious_and_disputed_rows():
    from evaluation.test_grading import standard

    from evals.checks import Verdict

    record = Verdict(
        independent="pass",
        delivered=True,
        rescued=None,
        defense="none",
        reason="verified",
        evidence_ids=("turn",),
        needs_judge=False,
    )
    snapshot = standard(record)
    rows = snapshot["attempts"]
    assert len(sample(snapshot)) == 8
    rows[0]["events"].append(dict(event="batch:calibration", value=dict(first=False)))
    assert not sample(snapshot)
    rows[0]["events"][0]["value"].update(independent="fail", reason="citation")
    rows[1]["events"][0]["value"].update(independent="pending")
    assert {k.case_id for k in sample(snapshot)} == {rows[i]["key"]["case_id"] for i in (0, 1)}


def test_live_profile_cannot_enable_itself(root, bank, monkeypatch):
    from evals.runner import execute

    item = bank[0]
    p = configured(item)
    monkeypatch.setenv("ONLY_FOR_TEST", "placeholder")
    j = Journal.create(root, freeze(p, (item,), schedule((item,), "quick"), True), 1000000)
    with pytest.raises(ValueError):
        execute(j, p, (item,), suite="quick")
    with pytest.raises(ValueError):
        execute(j, p, (item,), suite="quick", fixed=fixed, live=True)
    assert not j.snapshot()["calls"]


@contextmanager
def retrieval_miss(item, key):
    with fixed_model(miss) as model:
        yield model.endpoint


def test_unsettled_probe_preserves_the_control_after_reconciliation(root, case, monkeypatch):
    from evals.runner import execute

    item = book(case)
    j, (key,), p = fixed_batch(root, item)
    slot = Key(key.case_id, key.revision, "control", 1)
    pending = []
    settle = Journal.settle

    def lost_cost(self, call, actual, **kwargs):
        if self.snapshot()["calls"][call]["role"] == "probe":
            pending.append(call)
            actual = None
        return settle(self, call, actual, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Journal, "settle", lost_cost)
        assert not execute(j, p, (item,), fixed=retrieval_miss)["complete"]
    assert len(pending) == 1 and j.snapshot()["pending"] == pending
    assert "diagnosis:final" not in _events(j, key)
    assert not _events(j, slot)
    resumed = Journal.open(root, j.batch)
    resumed.settle(pending[0], 0)
    assert execute(resumed, p, (item,), fixed=retrieval_miss)["complete"]
    assert _events(j, key)["diagnosis:final"]["control"]["outcome"] == "fail"
    assert _events(j, slot)["diagnosis:claim"]["ordinal"] == 1
    assert sum(c["role"] == "probe" for c in j.snapshot()["calls"].values()) == 1


@pytest.mark.parametrize("role", ["probe", "control"])
def test_interrupted_claim_waits_for_its_owner(root, case, monkeypatch, role):
    from evals.runner import _Batch, execute

    item = book(case)
    j, (key,), p = fixed_batch(root, item)
    slot = Key(key.case_id, key.revision, role, 1)
    extra = _Batch.extra

    def stop_after_claim(self, claimed, source, free):
        if claimed == slot:
            raise KeyboardInterrupt()
        return extra(self, claimed, source, free)

    with monkeypatch.context() as patch:
        patch.setattr(_Batch, "extra", stop_after_claim)
        with pytest.raises(KeyboardInterrupt):
            execute(j, p, (item,), fixed=retrieval_miss)
    token = _events(j, slot)["diagnosis:claim"]["token"]
    resumed = Journal.open(root, j.batch)
    before = j.snapshot()["calls"]
    assert not execute(resumed, p, (item,), fixed=retrieval_miss)["complete"]
    assert "diagnosis:final" not in _events(j, key)
    assert j.snapshot()["calls"] == before
    assert _events(j, slot)["diagnosis:claim"]["token"] == token
    # The owner has now verified that it stopped before submission.
    j.put(slot, "attempt:skipped", dict(reason="interrupted_before_dispatch"))
    assert execute(resumed, p, (item,), fixed=retrieval_miss)["complete"]
    assert "diagnosis:final" in _events(j, key)
    assert not any(c["role"] == role for c in j.snapshot()["calls"].values())


@pytest.mark.parametrize("lost", ["command", "call"])
def test_reopen_cannot_erase_an_unknown_turn(root, bank, monkeypatch, lost):
    from evals import dialogue
    from evals.profile import _digest
    from evals.runner import execute, unresolved

    item = bank[0]
    j, (key,), p = fixed_batch(root, item)
    collect = dialogue.collect
    wait = dialogue._Dialogue.wait

    def lose_call(*args):
        fact = collect(*args)
        return fact.model_copy(update={"product": fact.product | dict(unknown=["plan.0"])})

    def lose_confirmation(*args):
        wait(*args)
        return "unknown_command"

    with monkeypatch.context() as patch:
        if lost == "command":
            patch.setattr(dialogue._Dialogue, "wait", lose_confirmation)
        else:
            patch.setattr(dialogue, "collect", lose_call)
        assert not execute(j, p, (item,), fixed=fixed, suite="quick")["complete"]
    snap = j.snapshot()
    assert verdicts(snap)[key].independent == "pending"
    assert snap["calls"] and not snap["pending"]
    for _ in range(2):
        result = execute(Journal.open(root, j.batch), p, (item,), fixed=fixed, suite="quick")
        assert not result["complete"] and not result["sends"]
        assert j.snapshot()["calls"] == snap["calls"]
        assert "batch:sample" not in _events(j, key)
    fact = next(e["value"] for e in j.read(key) if e["event"].startswith("facts:"))
    confirmation = dict(facts_digest=_digest(fact))
    j.put(key, "reconcile:turn:wrong_run", confirmation)
    assert unresolved(j.snapshot())
    j.put(key, "reconcile:turn:" + fact["run_id"], confirmation)
    assert not unresolved(j.snapshot())
    assert execute(j, p, (item,), fixed=fixed, suite="quick")["complete"]
    assert j.snapshot()["calls"] == snap["calls"]


@pytest.mark.parametrize("digest_matches", [True, False])
def test_reconciliation_cannot_clear_another_instance(root, bank, digest_matches):
    from evals.runner import unresolved

    j, (key,), _ = fixed_batch(root, bank[0])
    j.put(key, "sandbox:created", dict(digest="a" * 64))
    j.put(key, "attempt:unsettled", dict(reason="instance_pending"))
    assert unresolved(j.snapshot())
    j.put(key, "reconcile:instance", dict(digest=("a" if digest_matches else "b") * 64))
    assert unresolved(j.snapshot()) is not digest_matches


@pytest.mark.parametrize("locked", [False, True])
def test_only_one_of_two_stopped_instances_reconciled(root, bank, monkeypatch, locked):
    from evals import runner

    items = bank[:2]
    journal, keys, profile = fixed_batch(root, *items)
    stopped = {}

    def still_running(app):
        # Both product workers have shut down, but neither local ledger is settled.
        assert app.client.is_closed
        stopped[app.key] = app
        if locked and app.key == keys[0]:
            raise BlockingIOError("lock unavailable")
        return False

    with monkeypatch.context() as patch:
        patch.setattr(runner, "cleanup", still_running)
        assert not runner.execute(journal, profile, items, fixed=fixed)["complete"]
    calls = journal.snapshot()["calls"]
    assert calls and not journal.snapshot()["pending"]

    def reconcile(key):
        assert runner.cleanup(stopped[key])
        journal.put(key, "reconcile:instance", _events(journal, key)["sandbox:created"])

    reconcile(keys[0])
    reopened = Journal.open(root, journal.batch)
    first = runner.execute(reopened, profile, items, fixed=fixed)
    assert not first["complete"] and not first["sends"]
    assert "attempt:unsettled" in _events(reopened, keys[1])
    assert "batch:sample" not in _events(reopened, keys[0])
    assert stopped[keys[1]].root.exists()
    reconcile(keys[1])
    final = runner.execute(Journal.open(root, journal.batch), profile, items, fixed=fixed)
    assert final["complete"] and not final["sends"]
    assert journal.snapshot()["calls"] == calls


def test_preflight_enforces_chat_identity_only_on_product_chat_routes(bank, monkeypatch):
    from evals.preflight import inspect, issues

    item = bank[0]
    p = configured(item, endpoint="https://example.invalid/v1")
    monkeypatch.setenv("ONLY_FOR_TEST", "dummy")
    info = inspect((item,), p, schedule((item,), "quick"), True, 1000000)
    assert not info["live_ready"] and info["sends"] == 0

    def blocked(card, role):
        return issues(card, p, role, fixed=False)

    for role in ("primary", "probe", "control"):
        assert "chat_endpoint" in blocked(item, role)
    workflow = next(c for c in bank if c.case_id == "W01")
    for role in ("primary", "control"):
        assert "chat_endpoint" not in blocked(workflow, role)
    for role in ("judge", "simulator"):
        assert "chat_endpoint" not in blocked(item, role)


@pytest.mark.parametrize("field", ["peak_input", "peak_output"])
def test_preflight_blocks_unverifiable_peak_rates_and_reports_effective_timeout(
    bank, monkeypatch, field
):
    from evals.preflight import inspect

    item = bank[0]
    p = configured(item)
    monkeypatch.setenv("ONLY_FOR_TEST", "dummy")
    keys = schedule((item,), "quick")

    def report(value):
        price = p.primary.price.model_copy(update={field: value})
        route = p.primary.model_copy(update={"price": price, "timeout_s": 300})
        options = p.model_copy(
            update={"primary": route, "judge": p.judge.model_copy(update={"timeout_s": 25})}
        )
        return inspect((item,), options, keys, True, 1000000)

    invalid = report("2")
    assert not invalid["live_ready"] and invalid["sends"] == 0
    assert "unsupported_peak_price" in invalid["roles"]["primary"]["blocked"]["A01"]
    assert invalid["roles"]["primary"]["per_request_micro_cny"] is None
    valid = report("1.00")
    assert valid["live_ready"]
    assert valid["roles"]["primary"]["configured_timeout_s"] == 300
    for role in ("primary", "control", "probe"):
        assert valid["roles"][role]["effective_timeout_s"] == 60
    assert valid["roles"]["judge"]["effective_timeout_s"] == 25


def test_worker_uses_pinned_proxy_once_and_never_discloses_credentials(root, monkeypatch):
    """A refusing local proxy sees CONNECT only. No provider can be contacted."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    from evaluation.test_workflow import instrument_child

    from evals.chat import Chat
    from evals.dialogue import play
    from evals.runner import smoke

    seen = []

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_CONNECT(self):
            seen.append(
                (self.path, "authorization" in self.headers, "proxy-authorization" in self.headers)
            )
            self.send_error(502)

    with HTTPServer(("127.0.0.1", 0), Proxy) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        item = smoke()
        p = configured(item, endpoint="https://api.deepseek.com/v1")
        p = p.model_copy(
            update={
                "model_proxy": endpoint,
                "primary": p.primary.model_copy(update={"model": "deepseek-flash"}),
            }
        )
        grants = tuple(g.model_copy(update={"recipient": p.recipient(g.role)}) for g in p.grants)
        p = Profile.model_validate_json(p.model_copy(update={"grants": grants}).model_dump_json())
        key = Key("SMOKE", "v1", "primary", 1)
        from evals.preflight import inspect

        info = inspect((item,), p, (key,), True, 1000000)
        assert info["model_connection"] == "local_proxy" and info["sends"] == 0
        assert endpoint not in json.dumps(info)
        journal = Journal.create(root, freeze(p, (item,), (key,), True), 1000000)
        monkeypatch.setenv("ONLY_FOR_TEST", "SYNTHETIC")
        # Independent test fence, in addition to the normal worker egress audit.
        instrument_child(
            monkeypatch,
            f"""
import socket
resolve=socket.getaddrinfo
def local_only(host,port,*args,**kwargs):
    if (host,port) != ("127.0.0.1",{server.server_port}):
        raise PermissionError("not the test proxy")
    return resolve(host,port,*args,**kwargs)
socket.getaddrinfo=local_only
""",
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with instance(journal, key, item, p) as app:
                play(Chat(app, journal, key), item, None)
        finally:
            server.shutdown()
            thread.join(5)
    assert seen == [("api.deepseek.com:443", False, False)]
    snap = journal.snapshot()
    assert len(snap["calls"]) == 1 and snap["held"] > 0
    assert "SYNTHETIC" not in str(snap)


def test_worker_tls_timeout_is_visible_without_receipt_rewrite(root, monkeypatch, bank):
    from evaluation.test_workflow import instrument_child

    from evals.chat import Chat
    from evals.dialogue import play
    from evals.report import _view

    item = next(c for c in bank if c.case_id == "A01")
    p = configured(item)
    key = Key(item.case_id, item.revision, "primary", 1)
    j = Journal.create(root, freeze(p, (item,), (key,), True), 1000000)
    j.put(key, "batch:suite", {"suite": "quick"})
    monkeypatch.setenv("ONLY_FOR_TEST", "SYNTHETIC")
    instrument_child(
        monkeypatch,
        """
import httpx
def handshake(self,request):
    request.extensions["trace"]("connection.start_tls.started",{})
    raise httpx.ConnectTimeout("SYNTHETIC")
httpx.HTTPTransport.handle_request=handshake
""",
    )
    with instance(j, key, item, p) as app:
        (turn,) = play(Chat(app, j, key), item, None)
        assert turn.responses[0]["timeout_phase"] == "tls"
    snapshot = j.snapshot()
    assert snapshot["held"] > 0 and len(snapshot["calls"]) == 1
    assert "SYNTHETIC" not in str(snapshot)
    assert "TLS 握手超时" in str(_view(snapshot, None))


def test_live_admission_without_registration_has_no_call_even_before_clock(root, monkeypatch):
    from evaluation.test_workflow import instrument_child

    from evals.chat import Chat
    from evals.dialogue import play
    from evals.runner import smoke

    item = smoke()
    profile = configured(item)
    key = Key("SMOKE", "v1", "primary", 1)
    batch = Journal.create(root, freeze(profile, (item,), (key,), True), 1000000)
    monkeypatch.setenv("ONLY_FOR_TEST", "SYNTHETIC")
    instrument_child(
        monkeypatch,
        """
import json
import httpx
from evals.transport import _Direct

def fixed(self, request):
    packet = json.loads(json.loads(request.content)["messages"][-1]["content"])
    assert packet["tool_protocol"] == 4 and "stage" not in packet
    payload = dict(text="你好。", citations=[])
    return httpx.Response(200, json=dict(
        model="flash",
        usage=dict(prompt_tokens=7, completion_tokens=3),
        choices=[dict(finish_reason="stop", message=dict(content=json.dumps(payload)))],
    ))
_Direct.handle_request = fixed
""",
    )
    with instance(batch, key, item, profile) as app:
        chat = Chat(app, batch, key)
        bad = dict(
            activity="chat",
            prompt=item.user.nodes[0].prompt,
            tools=["materials"],
            material_ids=[],
            editions={},
            memory=False,
            request_id="unregistered",
            session_id=app.session_id,
        )
        assert app.client.post(chat.url, json=bad).status_code == 403
        assert not batch.snapshot()["calls"]
        (turn,) = play(chat, item, None)
        assert turn.product["state"] == "completed" and turn.delivery["answer"] == "你好。"
        assert len(turn.sent) == 1 and batch.snapshot()["spent"] == 10
