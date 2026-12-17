"""One correction per independent gap, charged by the actual model dispatch."""

import json
import sqlite3
from contextlib import closing

import pytest
from test_task_budget import configured, success, successor

from study_route.db import connect
from study_route.runtime import decision_items, ledger, task_budget
from study_route.runtime.corrections import key, spent
from study_route.runtime.gateway import Failure

KA, KB = "a" * 64, "b" * 64


def test_canonical_problem_identity():
    task = "task"
    assert key(task, 1, "bind", "A", "arguments") != key(task, 1, "bind", "B", "arguments")
    pairs = [
        ("proposal", "format"),
        ("bind", "arguments"),
        ("answer", "shape"),
        ("verify", "invalid"),
    ]
    keys = {key(task, 1, stage, "A", family) for stage, family in pairs}
    assert len(keys) == 4 and all(len(bytes.fromhex(k)) == 32 for k in keys)
    assert key("another", 1, "bind", "A", "arguments") not in keys
    assert key(task, 2, "bind", "A", "arguments") not in keys
    assert key(task, 1, "bind", "A", "arguments") in keys


@pytest.mark.parametrize("unsent", [False, True])
def test_attempt_consumes_keys(tmp_path, unsent):
    service, task, ex = configured(tmp_path)
    sent_requests = []
    model_calls_before = ex.plan_state().model_calls

    def send(_, *, before_send, on_usage, **kwargs):
        before_send()
        if unsent:
            raise ConnectionError
        sent_requests.append(1)
        on_usage({"total_tokens": 4})
        return {"text": "ok"}

    if unsent:
        with pytest.raises(ConnectionError):
            ex.model("plan.0", send, correction_keys=(KB, KA, KA))
    else:
        assert ex.model("plan.0", send, correction_keys=(KB, KA, KA)) == {"text": "ok"}
        assert ex.model("plan.0", send) == {"text": "ok"}
        assert ex.plan_state().model_calls == model_calls_before + 1 and len(sent_requests) == 1

    with service._write() as db:
        if unsent:
            task_budget.settle(db, ex.tid, "plan.0", 1, {"sent": False})
        assert spent(db, task) == (frozenset() if unsent else frozenset({KA, KB}))
        row = ledger.call(db, ex.tid, "plan.0")
        if not unsent:
            assert json.loads(row["checkpoint"]) == {
                "text": "ok",
                "correction_keys": [KA, KB],
                "attempt": 1,
            }
            assert decision_items.read(row["checkpoint"]) == {"text": "ok"}
    if unsent:
        assert ex.plan_state().model_calls == model_calls_before
        ex.model("plan.0", success, correction_keys=(KB, KA))
        with service._write() as db:
            assert spent(db, task) == frozenset({KA, KB})
            assert json.loads(ledger.call(db, ex.tid, "plan.0")["checkpoint"])["attempt"] == 2


def test_retry_reordered_after_wait(tmp_path):
    service, task, ex = configured(tmp_path, calls=12)
    ex.model("plan.0", success, correction_keys=(KA, KB))
    with service._write() as db:
        successor(db, ex.tid, task, "next")
        assert task_budget.release(db, task, "next", progress="subgoal", receipt="file.1")
    next_ex = service._gateway(service.claim())
    for keys in ((KB, KA), (KA,), (KB, "c" * 64)):
        with pytest.raises(Failure, match="budget_exhausted"):
            next_ex.model("plan.0", success, correction_keys=keys)
    assert next_ex.plan_state().model_calls == 0
    next_ex.model("plan.0", success, correction_keys=("c" * 64,))
    with service._write() as db:
        assert task_budget.remaining(db, task).max_model_calls == 10


@pytest.mark.parametrize("known_usage", [False, True])
@pytest.mark.parametrize("retry_keys", [(KB,), ()])
def test_unknown_stops_before_retry(tmp_path, known_usage, retry_keys):
    service, task, ex = configured(tmp_path)
    sent = []

    def timeout(_, *, before_send, on_usage, **kwargs):
        before_send()
        sent.append(True)
        if known_usage:
            on_usage({"total_tokens": 1})
        raise TimeoutError

    with pytest.raises(TimeoutError):
        ex.model("plan.0", timeout, correction_keys=(KA,))
    with service._write() as db:
        assert ledger.abandon(db, ex.tid)
        with pytest.raises(Failure, match="external_result_unknown"):
            spent(db, task)
    with pytest.raises(Failure, match="external_result_unknown"):
        ex.model("plan.1", timeout, correction_keys=retry_keys)
    assert len(sent) == 1


def test_claim_rollback_and_fences(tmp_path):
    service, task, ex = configured(tmp_path)
    with service._write() as db:
        db.execute("""CREATE TRIGGER rollback_correction BEFORE UPDATE OF correction_keys
            ON runtime_call_attempts BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="test rollback"):
        ex.model("plan.0", success, correction_keys=(KA,))
    with service._write() as db:
        db.execute("DROP TRIGGER rollback_correction")
        assert not db.execute("SELECT 1 FROM runtime_call_attempts").fetchone()
        assert spent(db, task) == frozenset()
        assert ledger.call(db, ex.tid, "plan.0")["checkpoint"] is None
    allowed = iter([True, False])
    with pytest.raises(Failure, match="stage_scope_changed"):
        ex.model("plan.0", success, authorized=lambda _: next(allowed), correction_keys=(KA,))
    assert ex.plan_state().model_calls == 0
    ex.model("plan.0", success, correction_keys=(KA,))


def test_closing_slots_are_never_spent_on_a_correction(tmp_path):
    service, task, ex = configured(tmp_path, calls=2)
    with pytest.raises(Failure, match="budget_exhausted"):
        ex.model("plan.0", success, correction_keys=(KA,))
    ex.model("answer", success)
    ex.model("verify", success)
    with service._write() as db:
        assert spent(db, task) == frozenset()


def test_settled_failure_keeps_only_diagnostics_and_dispatch_link(tmp_path):
    service, task, ex = configured(tmp_path)

    def invalid(_, **kwargs):
        success(_, **kwargs)
        raise Failure("model_output_invalid", stage="native")

    with pytest.raises(Failure, match="model_output_invalid"):
        ex.model("plan.0", invalid, correction_keys=(KA,))
    with service._write() as db:
        row = ledger.call(db, ex.tid, "plan.0")
        assert row["state"] == "failed"
        assert json.loads(row["checkpoint"]) == {
            "correction_keys": [KA],
            "attempt": 1,
            "issue": {"stage": "native", "reason": "model_output_invalid", "used": 0},
        }
        assert spent(db, task) == frozenset({KA})


def test_revoke_scrubs_payload_but_keeps_correction_spent(tmp_path):
    service, task, ex = configured(tmp_path)
    allowed = iter([True, True, False])
    with pytest.raises(Failure, match="stage_scope_changed"):
        ex.model("plan.0", success, authorized=lambda _: next(allowed), correction_keys=(KA,))
    ex.record_issue("plan.0", "source", "missing")
    with service._write() as db:
        row = ledger.call(db, ex.tid, "plan.0")
        assert row["invalidated"] and row["checkpoint"] is None
        assert spent(db, task) == frozenset({KA})
        assert ex.native_history(db, task)[0]["children"] == []
    with pytest.raises(Failure, match="stage_scope_changed"):
        ex.model("plan.0", success)
    with pytest.raises(Failure, match="budget_exhausted"):
        ex.model("plan.1", success, correction_keys=(KA,))


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM runtime_calls",
        "DELETE FROM runtime_call_attempts",
        "UPDATE runtime_call_attempts SET correction_keys=NULL",
        "UPDATE runtime_calls SET checkpoint=NULL",
        "UPDATE runtime_calls SET checkpoint=json_remove(checkpoint,'$.correction_keys')",
        "UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.attempt',2)",
    ],
)
def test_broken_attempt_link_cannot_grant_another_correction(tmp_path, damage):
    service, task, ex = configured(tmp_path)
    ex.model("plan.0", success, correction_keys=(KA,))
    with service._write() as db:
        db.execute(damage)
    with pytest.raises(Failure, match="external_result_unknown"):
        ex.model("plan.1", success, correction_keys=(KA,))
    with service._write() as db:
        assert not db.execute("SELECT 1 FROM runtime_call_attempts WHERE step='plan.1'").fetchone()


def test_attempt_migration_keeps_old_receipts_unattributed():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("""CREATE TABLE runtime_call_attempts(
            turn_id TEXT,step TEXT,attempt INTEGER,state TEXT,max_tokens INTEGER,
            quote TEXT,reserved INTEGER,charged INTEGER,usage TEXT,
            PRIMARY KEY(turn_id,step,attempt))""")
        db.execute("""INSERT INTO runtime_call_attempts VALUES('t','plan.0',1,'settled',42,
            NULL,NULL,NULL,'{"total_tokens":7}')""")
        ledger.migrate(db)
        ledger.migrate(db)
        assert db.execute("SELECT usage,correction_keys FROM runtime_call_attempts").fetchall() == [
            ('{"total_tokens":7}', None)
        ]


def test_cancel_before_dispatch_consumes_nothing(tmp_path):
    from test_task_commands import issue

    from study_route.runtime.contracts import Conflict

    service, task, ex = configured(tmp_path)

    def cancel(_, *, before_send, **kwargs):
        issue(service, ex.pid, ex.tid, "cancel")
        before_send()
        pytest.fail("canceled dispatch")

    with pytest.raises(Conflict):
        ex.model("plan.0", cancel, correction_keys=(KA, KB))
    with service._write() as db:
        assert spent(db, task) == frozenset()
        assert task_budget.remaining(db, task).max_model_calls == 8


def test_lost_association_after_revocation_is_not_a_free_retry(tmp_path):
    service, task, ex = configured(tmp_path)
    allowed = iter([True, True, False])
    with pytest.raises(Failure, match="stage_scope_changed"):
        ex.model("plan.0", success, authorized=lambda _: next(allowed), correction_keys=(KA,))
    with service._write() as db:
        db.execute("UPDATE runtime_call_attempts SET correction_keys=NULL")
        with pytest.raises(Failure, match="external_result_unknown"):
            spent(db, task)


def test_damaged_inflight_metadata_cannot_replace_the_model_payload(tmp_path):
    service, _, ex = configured(tmp_path)

    def tamper(_, **kwargs):
        reply = success(_, **kwargs)
        with service._write() as db:
            db.execute(
                """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.text','stale')"""
            )
        return reply

    with pytest.raises(Failure, match="external_result_unknown"):
        ex.model("plan.0", tamper, correction_keys=(KA,))
    assert ex.checkpoint("plan.0") is None


def test_failed_step_diagnostic_preserves_no_extra_data(tmp_path):
    service, task, ex = configured(tmp_path)

    def fail(_, **kwargs):
        success(_, **kwargs)
        raise Failure("model_output_invalid", stage="native")

    with pytest.raises(Failure, match="model_output_invalid"):
        ex.model("plan.0", fail, correction_keys=(KA,))
    with service._write() as db:
        db.execute("""UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.text','stale')""")
    ex.record_issue("plan.0", "native", "model_output_invalid", 1)
    with service._write() as db:
        assert spent(db, task) == frozenset({KA})
        assert "stale" not in ledger.call(db, ex.tid, "plan.0")["checkpoint"]


@pytest.mark.parametrize("problem", ["proposal_format", "invalid_arguments", "mixed"])
@pytest.mark.parametrize("sent", [True, False])
def test_takeover_of_correction_dispatch(tmp_path, monkeypatch, problem, sent):
    from chat_activity_client import chat_client
    from native_chat import NativeScript
    from test_activity_runs import observed, submit
    from test_agent_loop import answer, call, facts
    from test_chat_support import _capture_services, _take_over
    from test_chat_tool_planning import setup
    from test_chat_web_sources import spec
    from test_group_execution import batch, charges, plan, reads
    from test_workspace_files import base, seed

    from study_route.runtime.contracts import Conflict
    from study_route.runtime.gateway import Execution

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "A.md", "甲")
    duplicate = call("duplicate", "list_files")
    first = (
        batch(duplicate, duplicate)
        if problem == "proposal_format"
        else call("bad", "read_file", file_id=fid)
    )
    options = {}
    if problem == "mixed":
        first = batch(first, call("search", "search_files"))
        options = {"max_model_calls": 3}
    script = NativeScript([first, answer("未读取。"), answer("不应补发")])
    services = _capture_services(monkeypatch)
    usage, send = Execution._usage, Execution._send

    def expire(self, step, *args, **kwargs):
        usage(self, step, *args, **kwargs)
        if step == "plan.1":
            with self.write() as db:
                db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (self.tid,))

    def unsent(self, step, *args, **kwargs):
        send(self, step, *args, **kwargs)
        if step == "plan.1":
            raise Failure("external_result_unknown")

    with chat_client(
        tmp_path, base(pid), script=script, start_worker=False, gateway_options=options
    ) as client:
        run = submit(client, base(pid), spec("dispatch", "请读 A.md"))
        (service,) = services
        old = service.claim()
        with monkeypatch.context() as patch:
            if sent:
                patch.setattr(Execution, "_usage", expire)
                with pytest.raises(Conflict):
                    service.execute(old)
            else:
                patch.setattr(Execution, "_send", unsent)
                assert service.execute(old).reason == "external_result_unknown"
        with service._write() as db:
            if sent:
                row = ledger.call(db, old.turn_id, "plan.1")
                assert row["invalidated"] and row["checkpoint"] is None
            else:
                task_budget.settle(db, old.turn_id, "plan.1", 1, {"sent": False})
        assert len(charges(tmp_path)) == int(sent)
        current = _take_over(service, old)
        recovered = service.execute(current)
        assert len(script.requests) == 2
        packet = facts(script.requests[1])
        if problem == "mixed":
            assert packet["blocked"] == "invalid_arguments"
            assert [item["missing"] for item in packet["tool_feedback"]] == [["query"]]
            assert charges(tmp_path) == [[plan(tmp_path)["items"][1]["correction_key"]]]
        else:
            assert packet["blocked"] == problem
        assert service.finish(current, recovered)
        page = observed(client, run, "completed")
        assert not reads(tmp_path) and len(charges(tmp_path)) == 1
        assert page["usage"]["total_tokens"] == 36
        if sent:
            assert page["reason"] == "partial"
        else:
            with service._write() as db:
                assert ledger.call(db, old.turn_id, "plan.1")["attempts"] == 2


@pytest.mark.parametrize("mode", ["no_budget", "format_spent", "tool"])
def test_completion_repair_budget(tmp_path, mode):
    from chat_activity_client import chat_client
    from test_activity_runs import observed, submit
    from test_agent_loop import facts, output
    from test_chat_web_sources import spec
    from test_group_execution import charges, reads
    from test_native_acceptance import _completion_case
    from test_tool_effects import choice
    from test_workspace_files import base

    pid, prompt, script, _ = _completion_case(tmp_path, mode)
    options = {"max_model_calls": 4} if mode == "no_budget" else {}
    with chat_client(tmp_path, base(pid), script=script, gateway_options=options) as client:
        run = submit(client, base(pid), spec("completion-budget", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        if mode == "tool":
            assert observed(client, run, "failed")["reason"] == "model_output_invalid"
        else:
            assert observed(client, run, "completed")["reason"] == "partial"
            assert "尚未核实" in output(client, run)["text"]
        assert len(script.requests) == (3 if mode == "no_budget" else 4)
        assert not script.requests[-1].get("tools")
        assert "旧自评标记" not in str(script.requests)
        assert not any(facts(r).get("stage") == "verify" for r in script.requests)
        assert len(charges(tmp_path)) == int(mode != "no_budget")
        assert len(reads(tmp_path)) == 3
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM runtime_waits").fetchone()[0] == 1
