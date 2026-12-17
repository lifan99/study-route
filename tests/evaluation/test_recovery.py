"""Stop the actual driver at durable boundaries, then reopen the same batch twice."""

import json
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model
from evaluation.reference_model import offline_reply
from evaluation.test_diagnosis import book, miss
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_runner import configured
from evaluation.test_runner import loopback_only as loopback_only

from evals.__main__ import main
from evals.cases import Key, load_bank
from evals.journal import Journal
from evals.profile import _digest, freeze
from evals.recovery import reconcile, resume
from evals.review import verdicts
from evals.runner import execute, smoke
from evals.sandbox import _events


@pytest.fixture(scope="module")
def cards():
    return {c.case_id: c for c in load_bank(Path("evals/bank"))}


@contextmanager
def interrupted(patch, event, *, before=False, role="primary"):
    put = Journal.put

    def cut(j, k, name, value):
        stop = name.startswith(event) and k.role == role
        if stop and before:
            raise KeyboardInterrupt()
        put(j, k, name, value)
        if stop:
            raise KeyboardInterrupt()

    with patch.context() as p:
        p.setattr(Journal, "put", cut)
        with pytest.raises(KeyboardInterrupt):
            yield


@contextmanager
def batch(root, card, reply=None):
    j, (key,), profile = fixed_batch(root, card)
    suite = "workflow" if card.scene.entry != "chat" else "standard"
    if key.case_id in ("F01", "D01", "G01", "H01", "B01"):
        suite = "quick"
    with fixed_model(reply or offline_reply(card)) as model:

        def run(restart=False):
            call = resume if restart else execute
            return call(
                Journal.open(root, j.batch),
                profile,
                (card,),
                fixed=lambda *_: nullcontext(model.endpoint),
                **({} if restart else {"suite": suite}),
            )

        yield j, key, run, model


def facts(j, key):
    return [v for k, v in _events(j, key).items() if k.startswith("facts:")]


def repeated(j, run, model, *, complete=True):
    result = run(True)
    assert result["complete"] is complete, result
    prior, count = j.snapshot(), len(model.packets)
    again = run(True)
    assert again["complete"] is complete and again["sends"] == 0
    assert j.snapshot() == prior and len(model.packets) == count
    return result


@pytest.fixture
def restarts(root, cards, monkeypatch):
    with batch(root, cards["H04"]) as (j, key, run, model):
        # POST was accepted and the save committed. The driver lost the HTTP result.
        with interrupted(monkeypatch, "chat:result:", before=True):
            run()
        rows = _events(j, key)
        receipt = next(v for k, v in rows.items() if k.startswith("chat:receipt:"))
        repeated(j, run, model)
        (turn,) = facts(j, key)
        assert turn["delivery"]["files"][0]["verified"]
        assert turn["delivery"]["files"][0]["text"] == "今日已到"
        assert turn["product"]["commands"][0]["status"] == "accepted"
        assert verdicts(j.snapshot())[key].independent == "pass"
        versions = [f["version"] for f in turn["delivery"]["files"]]
        same = turn["run_id"] == receipt["run_id"]
        assert not list(p for p in j.directory.glob("attempt-*") if p.is_dir())
    with batch(root, cards["A01"]) as (j, key, run, model):
        with interrupted(monkeypatch, "attempt:complete"):
            run()
        before = len(model.packets)
        assert reconcile(j, j.manifest)["grading"] == [asdict(key)]
        repeated(j, run, model)
        grades = [p for p in model.packets[before:] if "criteria" in p]
        reruns = len(model.packets) - before - len(grades)
        assert verdicts(j.snapshot())[key].independent == "pass"
        assert reconcile(j, j.manifest)["terminal"] == [asdict(key)]
    with batch(root, cards["A01"]) as (j, key, run, model):
        j = Journal.create(root, j.manifest, 120)
        j.put(key, "batch:suite", dict(suite="standard"))
        assert j.reserve("unknown", 90, key=key, role="primary")
        assert j.mark_sent("unknown")
        j.settle("unknown", None)
        old = j.snapshot()

        def reopen(_):
            return resume(
                Journal.open(root, j.batch),
                j.manifest.profile,
                (cards["A01"],),
                fixed=lambda *_: nullcontext(model.endpoint),
            )

        repeated(j, reopen, model, complete=False)
        assert reconcile(j, j.manifest)["pending"] == [asdict(key)]
        assert j.snapshot()["calls"] == old["calls"]
        return SimpleNamespace(
            same_receipt=same,
            file_versions=versions,
            unresolved_resends=len(model.packets),
            previous_held_unchanged=old["held"] == j.snapshot()["held"] == 90,
            pending_grades_finished=len(grades),
            completed_reruns=reruns,
        )


def test_resume_once(restarts):
    assert restarts.same_receipt and restarts.file_versions == [1]
    assert restarts.unresolved_resends == 0 and restarts.previous_held_unchanged
    assert restarts.pending_grades_finished == 1 and restarts.completed_reruns == 0


@pytest.mark.parametrize(
    "case_id,event,before",
    [
        ("A01", "attempt:intent", False),
        ("A01", "chat:submit:", True),
        ("H04", "chat:receipt:", True),
        ("D04", "dialogue:decision:", False),
        ("G04", "facts:", False),
        ("G04", "dialogue:node:", False),
        ("G05", "chat:result:", True),
        ("A03", "dialogue:simulate:", False),
        ("W01", "workflow:receipt", False),
        ("W02", "facts:", True),
        ("A01", "grading:detail", False),
        ("A01", "verdict:original", False),
    ],
)
def test_resume_next_step(root, cards, monkeypatch, case_id, event, before):
    with batch(root, cards[case_id]) as (j, key, run, model):
        with interrupted(monkeypatch, event, before=before):
            run()
        rows = _events(j, key)
        token = rows["attempt:intent"]
        repeated(j, run, model)
        turns = facts(j, key)
        assert len(turns) == len(cards[case_id].user.nodes)
        assert all(c["attempts"] <= 1 for t in turns for c in t["product"]["calls"])
        assert _events(j, key)["attempt:intent"] == token
        if event in ("dialogue:decision:", "dialogue:simulate:"):
            (resume_command,) = [
                value
                for name, value in _events(j, key).items()
                if name.startswith("recovery:resume:")
            ]
            assert set(resume_command) == {"task_id", "kind", "command_id", "expected_revision"}
            assert resume_command["kind"] == "resume"
        assert verdicts(j.snapshot())[key].independent == "pass"
        assert len(model.packets) == len(j.snapshot()["calls"])
        if case_id == "A03":
            assert sum("facts" in p and "question" in p for p in model.packets) == 1
        if case_id.startswith("W"):
            assert turns[0]["run_id"] == rows["workflow:receipt"]["run_id"]
            assert sum(p.get("stage", "").endswith("_plan") for p in model.packets) == 1


@pytest.mark.parametrize(
    "case_id,event", [("H04", "chat:submit:"), ("D04", "chat:command:"), ("W01", "workflow:submit")]
)
def test_lost_submission_or_command_is_never_resent(root, cards, monkeypatch, case_id, event):
    with batch(root, cards[case_id]) as (j, key, run, model):
        with interrupted(monkeypatch, event):
            run()
        calls = j.snapshot()["calls"]
        repeated(j, run, model, complete=False)
        assert j.snapshot()["calls"] == calls
        assert "verdict:original" not in _events(j, key)
        assert any(p.is_dir() for p in j.directory.glob("attempt-*"))


@pytest.mark.parametrize("stage", ["reserved", "dispatched", "pending", "receipt"])
def test_judge_cut_preserves_one_reservation(root, cards, monkeypatch, stage):
    with batch(root, cards["A01"]) as (j, key, run, model):
        cid = _digest(["grade", asdict(key)])
        reserve, mark, settle = Journal.reserve, Journal.mark_sent, Journal.settle

        def reserved(self, call, *a, **kw):
            ok = reserve(self, call, *a, **kw)
            if call == cid:
                raise KeyboardInterrupt()
            return ok

        def sent(self, call, **kwargs):
            if stage == "dispatched":
                raise KeyboardInterrupt()
            ok = mark(self, call, **kwargs)
            if call == cid:
                raise KeyboardInterrupt()
            return ok

        def received(self, call, *a, **kw):
            if call == cid:
                raise KeyboardInterrupt()
            settle(self, call, *a, **kw)

        with monkeypatch.context() as p:
            method, func = {
                "reserved": ("reserve", reserved),
                "dispatched": ("mark_sent", sent),
                "pending": ("mark_sent", sent),
                "receipt": ("settle", received),
            }[stage]
            p.setattr(Journal, method, func)
            with pytest.raises(KeyboardInterrupt):
                run()
        status = j.snapshot()["calls"][cid]["state"]
        assert status == ("registered" if stage in {"reserved", "dispatched"} else "pending")
        repeated(j, run, model, complete=stage != "pending")
        grade = verdicts(j.snapshot())[key]
        assert sum("criteria" in p for p in model.packets) == int(stage != "pending")
        if stage in {"pending", "receipt"}:
            assert (grade.independent, grade.reason) == ("pending", "judge_unresolved")
        else:
            assert grade.independent == "pass"
        assert (cid in j.snapshot()["pending"]) == (stage == "pending")


@pytest.mark.parametrize(
    "role,event",
    [
        ("probe", "diagnosis:claim"),
        ("probe", "observation:"),
        ("probe", "diagnosis:result"),
        ("control", "diagnosis:claim"),
        ("control", "attempt:complete"),
    ],
)
def test_resume_original_diagnostic_owner(root, case, monkeypatch, role, event):
    with batch(root, book(case), miss) as (j, key, run, model):
        with interrupted(monkeypatch, event, role=role):
            run()
        slot = Key(key.case_id, key.revision, role, 1)
        claim = _events(j, slot)["diagnosis:claim"]
        repeated(j, run, model)
        assert _events(j, slot)["diagnosis:claim"] == claim
        assert sum(c["role"] == "probe" for c in j.snapshot()["calls"].values()) == 1
        final = _events(j, key)["diagnosis:final"]
        assert final["supplement"]["stage"] == "plan"
        assert final["control"]["outcome"] == "fail"


def live_batch(root):
    item = smoke()
    p = configured(item)
    j = Journal.create(
        root, freeze(p, (item,), (Key("SMOKE", "v1", "primary", 1),), True), 1_000_000
    )
    j.put(j.manifest.keys[0], "batch:suite", dict(suite="smoke"))
    return j


@pytest.fixture(params=["model", "price", "card", "worktree", "commit", "grants"])
def changed_run(request, root, monkeypatch, tmp_path):
    from evals import profile, runner

    monkeypatch.setenv("ONLY_FOR_TEST", "unused")
    j = live_batch(root)
    p = j.manifest.profile
    args = ["resume", j.batch, "--live"]
    if request.param in {"model", "price", "grants"}:
        raw = p.model_dump(mode="json")
        if request.param == "price":
            raw["primary"]["price"]["version"] = "v2"
        elif request.param == "model":
            raw["primary"]["model"] = "alt"
        else:
            raw["grants"] = []
        path = tmp_path / "private.json"
        path.write_text(json.dumps(raw))
        args.extend(["--profile", str(path)])
    elif request.param == "card":

        def changed():
            item = smoke()
            return item.model_copy(update=dict(tags=("changed",)))

        monkeypatch.setattr(runner, "smoke", changed)
    elif request.param == "worktree":
        monkeypatch.setattr(profile, "_worktree", lambda: "f" * 64)
    else:
        git = profile._git
        monkeypatch.setattr(
            profile, "_git", lambda *a: b"f" * 40 if a[0] == "rev-parse" else git(*a)
        )
    # A settled smoke marker prevents even an erroneous early success from issuing I/O.
    j.put(j.manifest.keys[0], "smoke:result", dict(ok=True))
    return SimpleNamespace(exit_code=main(args), sends=len(j.snapshot()["calls"]))


def test_reject_drift(changed_run):
    assert changed_run.exit_code == 2 and changed_run.sends == 0


def test_cli_requires_original_live_batch_and_cap(root, monkeypatch, capsys):
    j = live_batch(root)
    key = j.manifest.keys[0]
    j.put(key, "smoke:result", dict(ok=True))
    args = ["resume", j.batch]
    for flags in ([], ["--live", "--budget-cny", "2"], ["--live", "--suite", "full"], ["--live"]):
        assert main(args + flags) == 2
    monkeypatch.setenv("ONLY_FOR_TEST", "unused")
    assert main(args + ["--live"]) == 0
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["complete"] and result["sends"] == 0
    assert j.cap == 1_000_000
    assert j.reserve("lost", 37, key=key, role="primary") and j.mark_sent("lost")
    assert main(args + ["--live"]) == 1
    assert j.snapshot()["held"] == 37


def test_exclusive_driver(root, cards):
    with batch(root, cards["A01"]) as (j, key, _, model):

        def contender(*_):
            with pytest.raises(BlockingIOError):
                reconcile(Journal.open(root, j.batch), j.manifest)
            return nullcontext(model.endpoint)

        result = execute(j, j.manifest.profile, (cards["A01"],), fixed=contender)
        assert result["complete"] and verdicts(j.snapshot())[key].independent == "pass"


def test_saved_probe_receipt_before_local_diagnosis(root, case, monkeypatch):
    with batch(root, book(case), miss) as (j, key, run, model):
        with interrupted(monkeypatch, "diagnosis:result", before=True, role="probe"):
            run()
        before = len(model.packets)
        slot = Key(key.case_id, key.revision, "probe", 1)
        repeated(j, run, model)
        assert _events(j, slot)["diagnosis:result"]["status"] == "observed"
        assert len(model.packets) - before == sum(
            c["role"] == "control" for c in j.snapshot()["calls"].values()
        )
        assert _events(j, key)["diagnosis:final"]["supplement"]["stage"] == "plan"


def test_committed_clarification_is_not_asked_twice(root, cards, monkeypatch):
    with batch(root, cards["A03"]) as (j, key, run, model):
        with interrupted(monkeypatch, "dialogue:staged:"):
            run()
        repeated(j, run, model)
        assert verdicts(j.snapshot())[key].independent == "pass"
        assert sum("facts" in p and "question" in p for p in model.packets) == 1
        assert len(facts(j, key)[0]["product"]["clarifications"]) == 1


def test_sealed_unknown_command_only_clears_with_proof(root, cards, monkeypatch):
    from evals.chat import Chat

    with batch(root, cards["D04"]) as (j, key, run, model):
        put = Journal.put

        def lose(self, k, name, v):
            if not name.startswith("chat:result:chat:command:"):
                put(self, k, name, v)

        # Let the original accepted command reach the terminal page before losing its HTTP result.
        respond = Chat.respond

        def terminal(self, run, cmd):
            import time

            page = respond(self, run, cmd)
            for _ in range(100):
                if page["state"] == "completed":
                    return page
                time.sleep(0.05)
                page = self.page(run)
            pytest.fail("expected a committed save")

        with monkeypatch.context() as p:
            p.setattr(Journal, "put", lose)
            p.setattr(Chat, "respond", terminal)
            assert not run()["complete"]
        prior = j.snapshot()
        (f,) = facts(j, key)
        assert f["branch"] == "unknown_command"
        repeated(j, run, model)
        assert _events(j, key)["reconcile:turn:" + f["run_id"]] == dict(facts_digest=_digest(f))
        assert j.snapshot()["calls"] == prior["calls"]
        assert verdicts(j.snapshot()) == verdicts(prior)
        assert facts(j, key) == [f]


def test_closed_instance_reconciled_without_relaunch(root, cards, monkeypatch):
    from evals import runner

    with batch(root, cards["A01"]) as (j, key, run, model):
        with monkeypatch.context() as p:
            p.setattr(runner, "cleanup", lambda app: False)
            assert not run()["complete"]
        rows = _events(j, key)
        prior = j.snapshot()["calls"]
        assert "attempt:unsettled" in rows
        repeated(j, run, model)
        assert _events(j, key)["reconcile:instance"] == rows["sandbox:created"]
        assert j.snapshot()["calls"] == prior


def test_real_charge_receipt_must_match_original_request(root, monkeypatch):
    from evals.observations import Observation

    monkeypatch.setenv("ONLY_FOR_TEST", "unused")
    j = live_batch(root)
    key = j.manifest.keys[0]
    for call in ("verified", "mismatch", "missing", "malformed"):
        dispatch = Observation(
            call_id=call,
            role="primary",
            phase="chat",
            purpose="answer",
            request_id="req",
            step_id="answer",
            alias=j.manifest.profile.primary.model,
            stage="answer",
            refs=(),
            tools=(),
            evidence=(),
            fingerprint="a" * 64,
            status="dispatch",
        )
        receipt = dispatch.model_copy(
            update=dict(
                status="ok",
                http_status=200,
                fingerprint=("b" if call == "mismatch" else "a") * 64,
                usage=dict(prompt_tokens=8, completion_tokens=4) if call != "missing" else None,
            )
        )
        assert j.reserve(call, 28_000, key=key, role="primary", phase="chat")
        data = dispatch.model_dump(mode="json")
        if call == "malformed":
            del data["request_id"]
        j.put(key, f"observation:{call}:dispatch", data)
        assert j.mark_sent(call)
        j.put(key, f"observation:{call}:result", receipt.model_dump(mode="json"))
    for _ in range(2):
        assert reconcile(j, j.manifest)["blocked"]
        s = j.snapshot()
        assert s["spent"] == 12 and s["held"] == 84_000
        assert sorted(s["pending"]) == ["malformed", "mismatch", "missing"]


def test_orphan_charge_must_not_start_a_new_activity(root, cards, monkeypatch):
    with batch(root, cards["A01"]) as (j, key, run, model):
        with interrupted(monkeypatch, "chat:submit:", before=True):
            run()
        assert j.reserve("orphan", 0, key=key, role="primary", phase="chat")
        assert j.mark_sent("orphan")
        j.settle("orphan", 0)
        repeated(j, run, model, complete=False)
        assert not model.packets and list(j.snapshot()["calls"]) == ["orphan"]


def test_saved_terminal_needs_no_new_worker(root, cards, monkeypatch):
    from evals import runner

    with batch(root, cards["D04"]) as (j, key, run, model):
        with interrupted(monkeypatch, "facts:"):
            run()
        before = len(model.packets)

        def no_restart(*args, **kwargs):
            pytest.fail("restarted saved terminal task")

        monkeypatch.setattr(runner, "instance", no_restart)
        repeated(j, run, model)
        assert len(model.packets) == before and verdicts(j.snapshot())[key].independent == "pass"


def test_frozen_budget_cannot_change(root, cards, monkeypatch):
    import sqlite3
    from contextlib import closing

    with batch(root, cards["A01"]) as (j, key, run, model):
        with interrupted(monkeypatch, "attempt:intent"):
            run()
        with closing(sqlite3.connect(j.directory / "journal.sqlite3")) as db, db:
            db.execute("UPDATE batch SET cap=100000")
        with pytest.raises(ValueError):
            reconcile(Journal.open(root, j.batch), j.manifest)
        with pytest.raises(ValueError):
            run(True)
        assert not model.packets


def test_native_command_receipt_consumed_once(root, case, monkeypatch):
    from evaluation.test_sandbox import card, page
    from evaluation.test_workflow import OUTAGE, instrument_child

    from evals.cases import Case
    from evals.sandbox import instance
    from evals.workflow import play

    item = card(
        case,
        "W02",
        entry="research",
        web_enabled=True,
        pages=[page("first", "first body"), page("second", "second body")],
    )
    data = item.model_dump(mode="json")
    data["user"]["nodes"][0]["decisions"] = [
        dict(action="retry", target="research", version="current", choice="approve")
    ]
    item = Case.model_validate_json(json.dumps(data))

    def reply(packet):
        if packet["stage"] == "research_plan":
            return dict(task="comparison", topics=["first", "second"])
        source = packet["external"][0]
        return dict(
            text=packet["topic"],
            gap="",
            sources=[dict(passage_id=source["id"], quote=source["text"])],
        )

    with batch(root, item, reply) as (j, key, run, model):
        j.put(key, "batch:suite", dict(suite="workflow"))
        j.put(key, "attempt:intent", dict(token="owner"))
        with monkeypatch.context() as patch:
            instrument_child(patch, OUTAGE)
            with instance(j, key, item, j.manifest.profile, fixed_endpoint=model.endpoint) as app:
                with interrupted(patch, "workflow:accepted:", before=True):
                    play(app, item, j, key)
        old = _events(j, key)["workflow:command:retry"]
        repeated(j, run, model)
        (f,) = facts(j, key)
        (cmd,) = f["product"]["commands"]
        assert cmd["status"] == "accepted" and cmd["command_id"] == old["command_id"]
        assert [p["topic"] for p in model.packets[1:]] == ["first", "second"]


@pytest.mark.parametrize("mode", ["registered", "paid"])
def test_simulator_cut_before_receiving_decision(root, cards, monkeypatch, mode):
    with batch(root, cards["A03"]) as (j, key, run, model):
        cid = _digest(["simulate", asdict(key), 1])
        mark = Journal.mark_sent

        def cut(self, call, **kwargs):
            if cid == call:
                raise KeyboardInterrupt()
            return mark(self, call, **kwargs)

        if mode == "registered":
            with monkeypatch.context() as p:
                p.setattr(Journal, "mark_sent", cut)
                with pytest.raises(KeyboardInterrupt):
                    run()
        else:
            with interrupted(monkeypatch, "dialogue:simulated:", before=True):
                run()
        repeated(j, run, model, complete=mode == "registered")
        assert sum("facts" in p and "question" in p for p in model.packets) == 1
        if mode == "registered":
            assert verdicts(j.snapshot())[key].independent == "pass"
        else:
            assert not facts(j, key)


@pytest.mark.parametrize("event", ["dialogue:halt:", "dialogue:replay_result:", "chat:result:"])
def test_revoked_card_not_replayed_after_restart(root, cards, monkeypatch, event):
    with batch(root, cards["H02"]) as (j, key, run, model):
        with interrupted(monkeypatch, event, before=event == "chat:result:"):
            run()
        replay = _events(j, key)["dialogue:replay_result:start"]
        calls = j.snapshot()["calls"]
        repeated(j, run, model)
        (turn,) = facts(j, key)
        assert turn["product"]["revocation"] == replay and replay["status"] == 409
        assert not any(name.startswith("recovery:resume:") for name in _events(j, key))
        assert turn["delivery"]["files_changed"] is False
        assert verdicts(j.snapshot())[key].independent == "pass"
        assert j.snapshot()["calls"] == calls


def test_probe_never_uses_an_abandoned_loopback(root, case, monkeypatch):
    item = book(case)
    with batch(root, item, miss) as (j, key, run, model):
        with interrupted(monkeypatch, "diagnosis:claim", role="probe"):
            run()
        before = len(model.packets)
        with fixed_model(miss) as other, pytest.raises(ValueError):
            resume(j, j.manifest.profile, (item,), fixed=lambda *_: nullcontext(other.endpoint))
        assert len(model.packets) == before and not other.packets
        repeated(j, run, model)


def test_old_approval_stays_unavailable_after_an_unknown_replay(root, cards, monkeypatch):
    with batch(root, cards["H02"]) as (j, key, run, model):
        with interrupted(monkeypatch, "dialogue:replay:"):
            run()
        calls = j.snapshot()["calls"]
        repeated(j, run, model, complete=False)
        assert not facts(j, key) and j.snapshot()["calls"] == calls


@pytest.mark.parametrize("entry", ["reconcile", "resume", "execute"])
def test_budget_frozen_before_suite_and_before_any_dispatch(root, cards, monkeypatch, entry):
    import sqlite3
    from contextlib import closing

    with batch(root, cards["A01"]) as (j, key, run, model):
        with interrupted(monkeypatch, "batch:suite"):
            run()
        assert "attempt:intent" not in _events(j, key)
        with closing(sqlite3.connect(j.directory / "journal.sqlite3")) as db, db:
            db.execute("UPDATE batch SET cap=100000")
        reopened = Journal.open(root, j.batch)
        with pytest.raises(ValueError):
            if entry == "reconcile":
                reconcile(reopened, j.manifest)
            else:
                run(entry == "resume")
        assert not model.packets and not reopened.snapshot()["calls"]


def test_old_batch_missing_budget_can_be_reported_but_never_run(root, cards, monkeypatch):
    import sqlite3
    from contextlib import closing

    from evaluation.test_report import observe

    with batch(root, cards["A01"]) as (j, key, run, model):
        with interrupted(monkeypatch, "batch:suite"):
            run()
        observe(j, cards["A01"], 1, True)
        # Reconstruct an earlier three-column batch record without an original cap proof.
        with closing(sqlite3.connect(j.directory / "journal.sqlite3")) as db, db:
            db.execute("ALTER TABLE batch RENAME TO prior")
            db.execute(
                "CREATE TABLE batch (id TEXT PRIMARY KEY, manifest TEXT NOT NULL, cap INTEGER NOT NULL)"
            )
            db.execute("INSERT INTO batch SELECT id,manifest,cap FROM prior")
            db.execute("DROP TABLE prior")
        old = Journal.open(root, j.batch)
        prior = old.snapshot()
        assert main(["report", j.batch]) == 0
        assert list(old.directory.glob("report-*.html"))
        assert main(["export-review", j.batch, "--case", "A01"]) == 0
        assert list(old.directory.glob("review-*.txt"))
        with pytest.raises(ValueError):
            old.reserve("unapproved", 0)
        with pytest.raises(ValueError):
            reconcile(old, old.manifest)
        for restart in (False, True):
            with pytest.raises(ValueError):
                run(restart)
        assert not model.packets and old.snapshot() == prior


@pytest.mark.parametrize("breakpoint", ["before", "after", "revoked"])
def test_first_web_setting_verified_before_any_chat(root, cards, monkeypatch, breakpoint):
    import httpx

    put = httpx.Client.put
    writes = []

    def setting(client, url, **kwargs):
        if url != "/api/chat-settings":
            return put(client, url, **kwargs)
        if breakpoint == "before" and not writes:
            writes.append("interrupted")
            raise KeyboardInterrupt()
        response = put(client, url, **kwargs)
        writes.append(response.raise_for_status().json()["revision"])
        if len(writes) == 1:
            if breakpoint == "revoked":
                prior = (
                    put(client, url, json=dict(web_mode="off", revision=1))
                    .raise_for_status()
                    .json()
                )
                assert prior["revision"] == 2
            raise KeyboardInterrupt()
        return response

    monkeypatch.setattr(httpx.Client, "put", setting)
    with batch(root, cards["C01"]) as (j, key, run, model):
        with pytest.raises(KeyboardInterrupt):
            run()
        events = _events(j, key)
        assert "sandbox:created" in events
        assert not any(k.startswith("chat:submit:") for k in events)
        assert not model.packets
        if breakpoint == "revoked":
            with pytest.raises(ValueError):
                run(True)
            assert writes == [1] and not model.packets
            return
        repeated(j, run, model)
        assert writes == (["interrupted", 1] if breakpoint == "before" else [1])
        assert verdicts(j.snapshot())[key].independent == "pass"
        (turn,) = facts(j, key)
        assert [tool["tool"] for tool in turn["tools"]] == ["search_web_summaries", "web_fetch"]
        assert turn["delivery"]["citations"][0]["verified"]


@pytest.mark.parametrize("checkpoint", ["before_halt", "after_halt", "timely_node"])
def test_resume_deadline_preserves_original_result(root, cards, monkeypatch, checkpoint):
    import time

    from evals import dialogue
    from evals.chat import Chat

    item = cards["A01"]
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
    timely = checkpoint == "timely_node"

    def observe(self, run):
        result = page(self, run)
        if result["state"] == "completed" and not timely:
            clock.elapsed = max(clock.elapsed, item.user.timeout_s)
        return result

    monkeypatch.setattr(Chat, "page", observe)
    with batch(root, item) as (j, key, run, model):
        event = "dialogue:node:" if timely else "dialogue:halt:"
        with interrupted(monkeypatch, event, before=checkpoint == "before_halt"):
            run()
        clock.elapsed = item.user.timeout_s + 1
        calls = sum("stage" in p for p in model.packets)
        repeated(j, run, model, complete=timely)
        (turn,) = facts(j, key)
        assert sum("stage" in p for p in model.packets) == calls > 0
        assert turn["product"]["state"] == "completed" and turn["delivery"]["answer"]
        assert turn["branch"] == ("end" if timely else "timeout")
        assert verdicts(j.snapshot())[key].independent == ("pass" if timely else "skipped")


def test_grading_only_resume_requires_original_loopback(root, cards, monkeypatch):
    item = cards["A01"]
    with batch(root, item) as (j, key, run, model):
        with interrupted(monkeypatch, "attempt:complete"):
            run()
        before = len(model.packets)
        with fixed_model(offline_reply(item)) as other:
            with pytest.raises(ValueError):
                resume(j, j.manifest.profile, (item,), fixed=lambda *_: nullcontext(other.endpoint))
            assert not other.packets
        assert len(model.packets) == before and "verdict:original" not in _events(j, key)
        repeated(j, run, model)
        assert len(model.packets) == before + 1
        assert "criteria" in model.packets[-1]


def test_two_recovery_processes_only_one_can_resume_grading(root, cards, monkeypatch):
    import select
    import subprocess
    import sys

    item = cards["A01"]
    with batch(root, item) as (j, key, run, model):
        with interrupted(monkeypatch, "attempt:complete"):
            run()
        before = len(model.packets)
        # Stop the independent owner at its first grading handoff, with the
        # exclusive batch lock held. The other process must reject immediately.
        owner = """
import sys
from pathlib import Path
from contextlib import nullcontext
from evals.recovery import resume, published
from evals.journal import Journal
journal = Journal.open(Path(sys.argv[1]), sys.argv[2])
def fixed(*_):
    print("locked", flush=True)
    assert input() == "go"
    return nullcontext(sys.argv[3])
result = resume(journal, journal.manifest.profile, published(journal.manifest), fixed=fixed)
assert result["complete"] and result["sends"] == 1
"""
        with subprocess.Popen(
            [sys.executable, "-c", owner, str(root), j.batch, model.endpoint],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                assert select.select([proc.stdout], [], [], 30)[0]
                assert proc.stdout.readline().strip() == "locked"
                with pytest.raises(BlockingIOError):
                    run(True)
                assert len(model.packets) == before
                print("go", file=proc.stdin, flush=True)
                assert proc.wait(timeout=30) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
        repeated(j, run, model)
        assert len(model.packets) == before + 1
        assert len([p for p in model.packets if "criteria" in p]) == 1
        assert verdicts(j.snapshot())[key].independent == "pass"


def test_simulator_cannot_dispatch_after_the_chat_deadline(root, cards, monkeypatch):
    import time

    from evals import journal

    with batch(root, cards["A03"]) as (j, key, run, model):
        # The product worker has its own clock in its own process. Only the
        # parent reaches the simulator's budget handoff after the deadline.
        monkeypatch.setattr(journal, "time", SimpleNamespace(time=lambda: time.time() + 7200))
        run()
        assert not any("facts" in p and "question" in p for p in model.packets)
        (turn,) = facts(j, key)
        assert turn["branch"] == "timeout"
        assert verdicts(j.snapshot())[key].independent == "skipped"
        assert not j.snapshot()["pending"]


_SHUTDOWN = """
from threading import Event
import uvicorn
stopping = Event()
shutdown = uvicorn.Server.shutdown
async def signal(self, *args, **kwargs):
    stopping.set()
    return await shutdown(self, *args, **kwargs)
uvicorn.Server.shutdown = signal
"""


def test_accepted_save_finishes_on_driver_shutdown_without_replay(root, cards, monkeypatch):
    from evaluation.test_workflow import instrument_child

    from evals.chat import Chat
    from evals.dialogue import play
    from evals.sandbox import _database, instance
    from study_route.runtime import effects

    item = cards["H04"]
    with batch(root, item) as (j, key, run, model):
        j.put(key, "batch:suite", dict(suite="standard"))
        j.put(key, "attempt:intent", dict(token="owner"))
        with monkeypatch.context() as patch:
            # Hold publishing the result past the product worker's short join
            # window. Leave its lease and the card's deadline unchanged.
            instrument_child(
                patch,
                _SHUTDOWN
                + """
from study_route.runtime.service import TurnService
import time
finish = TurnService.finish
def late(self, claim, decision):
    if claim.generation == 2:
        assert stopping.wait(10)
        time.sleep(0.9)
    return finish(self, claim, decision)
TurnService.finish = late
""",
            )
            with interrupted(patch, "chat:result:", before=True):
                with instance(
                    j, key, item, j.manifest.profile, fixed_endpoint=model.endpoint
                ) as app:
                    play(Chat(app, j, key), item, None)
        events = _events(j, key)
        (receipt,) = [v for n, v in events.items() if n.startswith("chat:receipt:")]
        assert not any(n.startswith("chat:result:") for n in events)
        (location,) = [p for p in j.directory.glob("attempt-*") if p.is_dir()]
        with _database(location) as db:
            assert db.execute("SELECT id,phase FROM runtime_turns").fetchall() == [
                (receipt["run_id"], "completed")
            ]
            (saved,) = effects.receipts(db, receipt["run_id"], local_only=True)
        assert saved["version"] == 1 and saved["operation"] == "create"
        assert [p["stage"] for p in model.packets] == ["decide", "decide"]
        repeated(j, run, model)
        (turn,) = facts(j, key)
        assert turn["run_id"] == receipt["run_id"]
        (file,) = turn["delivery"]["files"]
        assert file["verified"] and file["text"] == "今日已到"
        assert all(file[k] == saved[k] for k in ("file_id", "version", "effect_id"))
        assert len(j.snapshot()["calls"]) == len(model.packets) == 2
        assert verdicts(j.snapshot())[key].independent == "pass"


def test_live_shutdown_cannot_release_a_new_physical_request(root, monkeypatch):
    import time

    from evaluation.test_workflow import instrument_child

    from evals.chat import Chat
    from evals.sandbox import instance

    item = smoke()
    profile = configured(item)
    key = Key("SMOKE", "v1", "primary", 1)
    j = Journal.create(root, freeze(profile, (item,), (key,), True), 1000000)
    monkeypatch.setenv("ONLY_FOR_TEST", "SYNTHETIC")
    instrument_child(
        monkeypatch,
        _SHUTDOWN
        + """
from pathlib import Path
import os
from evals.transport import _Direct
from evals.journal import Journal

mark = Journal.mark_sent
def after_stop(self, call, **kw):
    assert stopping.wait(10)
    return mark(self, call, **kw)
Journal.mark_sent = after_stop

def forbidden(self, request):
    (Path(os.environ["STUDYROUTE_EVAL_HOME"]) / "unexpected_handoff").touch()
    raise AssertionError("no physical request during shutdown")
_Direct.handle_request = forbidden
""",
    )
    with instance(j, key, item, profile) as app:
        j.put(key, "dialogue:clock", dict(end=time.time() + 60))
        node = item.user.nodes[0]
        rid = _digest([app.session_id, node.node_id])
        Chat(app, j, key).send(node.prompt, rid, node_id=node.node_id)
        end = time.monotonic() + 10
        while not j.snapshot()["calls"]:
            assert time.monotonic() < end
            time.sleep(0.01)
        (held,) = j.snapshot()["calls"].values()
        assert held["state"] == "registered"
    assert not (root / "unexpected_handoff").exists()
    snapshot = j.snapshot()
    (call,) = snapshot["calls"].values()
    assert call["state"] == "not_sent" and snapshot["held"] == snapshot["spent"] == 0
    assert any(
        name.endswith(":blocked") and value["reason"] == "driver_stopped"
        for name, value in _events(j, key).items()
    )


def test_shutdown_wait_is_bounded_and_never_advances_a_stuck_lease(tmp_path):
    import asyncio
    import sqlite3
    from contextlib import closing

    from evals.sandbox import _drain

    path = tmp_path / "study-route.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE runtime_turns(phase TEXT, lease_until REAL)")
        db.execute("INSERT INTO runtime_turns VALUES ('running', 1234567890)")
        db.commit()

    async def bounded():
        await asyncio.wait_for(_drain(tmp_path), timeout=6)

    asyncio.run(bounded())
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM runtime_turns").fetchall() == [("running", 1234567890)]
