"""Native chat task reservations across leases and turns with synthetic calls."""

import pytest
from test_chat_tool_planning import setup
from test_task_queue import submit, worker

from study_route.runtime.gateway import Failure


def running(root):
    pid, _, _ = setup(root, None)
    service = worker(root, pid)
    submit(service, pid, "A")
    claim = service.claim()
    return service, claim, service._gateway(claim)


def success(_, *, before_send, on_usage, **kwargs):
    before_send()
    on_usage({"prompt_tokens": 3, "completion_tokens": 2})
    return {"text": "ok"}


def test_reserve_final_and_verify(tmp_path):
    _, _, execution = running(tmp_path)
    for i in range(6):
        execution.model(f"decide.{i}", success, max_tokens=100)
    with pytest.raises(Failure, match="budget_exhausted"):
        execution.model("decide.6", success)
    assert execution.model("answer", success)["text"] == "ok"
    assert execution.model("verify", success)["text"] == "ok"
    limits = execution.admitted_limits()
    assert (
        limits.max_model_calls,
        limits.max_searches,
        limits.max_external,
        limits.max_actions,
        limits.stage_output_tokens,
        limits.turn_output_tokens,
    ) == (8, 2, 4, 12, 16000, 48000)


def configured(root, *, calls=8, money=None, quote=None, script=None, **limits):
    from dataclasses import replace

    from study_route.runtime import task_budget
    from study_route.runtime.tool_budget import CHAT_LIMITS

    pid, _, _ = setup(root, None)
    service = worker(root, pid, script)
    service.capabilities["chat"] = replace(service.capabilities["chat"], quote=quote)
    tid = submit(service, pid, "A")
    with service._write() as db:
        task_id = db.execute("SELECT task_id FROM agent_task_turns").fetchone()[0]
        task_budget.configure(
            db, task_id, replace(CHAT_LIMITS, max_model_calls=calls, **limits), max_microunits=money
        )
    claim = service.claim()
    assert claim.turn_id == tid
    return service, task_id, service._gateway(claim)


def successor(db, tid, task_id, new):
    # T10 owns the actual continuation. Reproduce its existing turn and scope links.
    db.execute(
        """INSERT INTO runtime_turns(id,project_id,capability,capability_version,replay_safe,prompt,phase)
      SELECT ?,project_id,capability,capability_version,replay_safe,prompt,'queued'
      FROM runtime_turns WHERE id=?""",
        (new, tid),
    )
    db.execute(
        """INSERT INTO runtime_gateway_scopes
      SELECT ?,selection,editions,limits_json,route_id,dispatch_blocker FROM runtime_gateway_scopes
      WHERE turn_id=?""",
        (new, tid),
    )
    db.execute("INSERT INTO agent_task_turns VALUES(?,?)", (new, task_id))
    from study_route.activities.runtime_bridge import ActivityProjection
    from study_route.runtime.contracts import Submission

    pid = db.execute("SELECT project_id FROM runtime_turns WHERE id=?", (tid,)).fetchone()[0]
    ActivityProjection().reserve(
        db,
        pid,
        new,
        Submission(capability="chat", prompt="A", session_id="one", submission_id=new),
        {},
    )
    db.execute("UPDATE agent_tasks SET current_turn_id=?,state='queued' WHERE id=?", (new, task_id))


def test_split_and_charge_once(tmp_path):
    from study_route.runtime import task_budget as b
    from study_route.runtime import task_commands

    service, task_id, execution = configured(tmp_path, calls=12)
    for i in range(6):
        execution.model(f"decide.{i}", success)
    execution.model("answer", success)
    execution.model("verify", success)
    with pytest.raises(Failure, match="budget_exhausted"):
        execution.model("verify.2", success)
    with service._write() as db:
        assert b.remaining(db, task_id).max_model_calls == 4
        successor(db, execution.tid, task_id, "next")
        assert not b.release(db, task_id, "next", progress="reorder", receipt="change")
        assert (
            "budget" in task_commands.differences(db, task_commands.current(db, "next"))["changes"]
        )
        assert b.release(db, task_id, "next", progress="subgoal", receipt="file.1")
    follow = service._gateway(service.claim())
    assert follow.plan_state().limits.max_model_calls == 4
    for step in ["decide.0", "decide.1", "answer", "verify"]:
        follow.model(step, success)
    with pytest.raises(Failure, match="budget_exhausted"):
        follow.model("verify.2", success)
    with service._write() as db:
        b.settle(db, "next", "verify", 1, {"completion_tokens": 1, "prompt_tokens": 1})
        assert b.remaining(db, task_id).max_model_calls == 0
        successor(db, "next", task_id, "last")
        assert not b.release(db, task_id, "last", progress="evidence", receipt="file.1")
        assert not b.release(db, task_id, "last", progress="unblocked", receipt="new")
        assert (
            "budget" in task_commands.differences(db, task_commands.current(db, "last"))["changes"]
        )


def test_action_channels_and_retry(tmp_path):
    from study_route.runtime import task_budget as b

    service, task_id, execution = configured(tmp_path, max_actions=4, max_external=1)
    for _ in range(2):
        execution.external("external.1", authorized=lambda _: True, invoke=lambda: {"status": "ok"})
    with pytest.raises(Failure, match="budget_exhausted"):
        execution.external(
            "external.2", authorized=lambda _: True, invoke=lambda: pytest.fail("sent")
        )
    with service._write() as db:
        assert b.reserve(db, execution.tid, "search.0", 1, {})
        assert not b.reserve(db, execution.tid, "search.0", 1, {})
        assert b.reserve(db, execution.tid, "search.0", 2, {})
        assert not b.reserve(db, execution.tid, "search.1", 1, {})
        assert b.reserve(db, execution.tid, "write.1", 1, {})
        assert b.reserve(db, execution.tid, "interaction.1", 1, {})
        assert not b.reserve(db, execution.tid, "read.1", 1, {})
        left = b.remaining(db, task_id)
        assert (left.max_external, left.max_actions, left.max_searches) == (0, 0, 0)
    with pytest.raises(Failure, match="budget_exhausted"):
        execution.interaction("interaction.2")


def test_duplicate_call_id_billed_but_never_replayed(tmp_path):
    from native_chat import NativeScript
    from test_native_gateway import TASK
    from test_native_protocol import choice, proposal

    from study_route.agent.native import ModelFailure
    from study_route.runtime import task_budget as b

    script = NativeScript([choice(proposal()), choice(proposal())])
    quote = b.Quote(100, 2, 3)
    service, task_id, execution = configured(tmp_path, quote=quote, money=100000, script=script)

    def request(_, **kwargs):
        return execution.ports.model.decide(
            TASK | {"seen": ["c1"] if script.requests else []}, **kwargs
        )

    assert execution.model("decide.0", request)["call"]["call_id"] == "c1"
    with pytest.raises(ModelFailure, match="model_output_invalid"):
        execution.model("decide.1", request)
    with service._write() as db:
        b.settle(db, execution.tid, "decide.1", 1, {"prompt_tokens": 0, "completion_tokens": 0})
        assert b.billing(db, task_id) == (86, 0, False)
        assert b.remaining(db, task_id).max_model_calls == 6
    with pytest.raises(Failure):
        execution.model("decide.1", request)
    assert len(script.requests) == 2


@pytest.mark.parametrize("ceiling,priced", [(100000, False), (48599, True)])
def test_price_and_closing_cost_required_before_dispatch(tmp_path, ceiling, priced):
    from study_route.runtime import task_budget as b

    sends = []
    quote = b.Quote(100, 2, 3) if priced else None
    service, task_id, execution = configured(tmp_path, quote=quote, money=ceiling)

    def invoke(_, before_send, **kwargs):
        before_send()
        sends.append(1)
        return {}

    with pytest.raises(Failure, match="budget_exhausted"):
        execution.model("decide.0", invoke)
    assert not sends
    with service._write() as db:
        assert b.remaining(db, task_id).max_model_calls == 8


def test_unknown_is_not_free_and_late_receipt_only_settles_original(tmp_path):
    from study_route.runtime import task_budget as b

    service, task_id, execution = configured(tmp_path, money=100000, quote=b.Quote(100, 2, 3))
    late = []

    def invoke(_, before_send, on_usage, **kwargs):
        before_send()
        late.append(on_usage)
        return {"text": "synthetic"}

    execution.model("decide.0", invoke, max_tokens=100)
    with service._write() as db:
        assert b.billing(db, task_id) == (0, 500, True)
    with pytest.raises(Failure):
        execution.model("decide.1", invoke)
    assert len(late) == 1
    late[0]({"prompt_tokens": 0, "completion_tokens": 0})
    late[0]({"prompt_tokens": 1, "completion_tokens": 1})
    with service._write() as db:
        assert b.billing(db, task_id) == (0, 0, False)
    execution.model("answer", success)
    with service._write() as db:
        assert b.billing(db, task_id) == (12, 0, False)


def test_interrupted_non_checkpoint_call_settles(tmp_path):
    from test_task_commands import issue, task

    from study_route.runtime import ledger
    from study_route.runtime.contracts import Conflict

    service, claim, execution = running(tmp_path)

    def invoke(_, before_send, on_usage, **kwargs):
        before_send()
        issue(service, claim.project_id, execution.tid, "pause")
        on_usage({"total_tokens": 11})
        return {"text": "obsolete"}

    with pytest.raises(Conflict):
        execution._model("answer", invoke, None, checkpoint=False)
    assert not service.finish(claim, None)
    assert task(service, execution.tid)["state"] == "interrupted"
    with service._write() as db:
        row = ledger.call(db, execution.tid, "answer")
        assert row["state"] == "completed" and row["checkpoint"] is None
    assert service.calls(claim.project_id, execution.tid).calls[0].usage == {"total_tokens": 11}


def test_explicit_unsent_and_safe_ceiling_change(tmp_path):
    from dataclasses import replace

    from study_route.runtime import task_budget as b
    from study_route.runtime.contracts import Conflict
    from study_route.runtime.tool_budget import CHAT_LIMITS

    service, task_id, execution = configured(tmp_path, quote=b.Quote(100, 2, 3), money=100000)
    tid = execution.tid
    with service._write() as db:
        units = {"max_tokens": 100, "quote": b.Quote(100, 2, 3)}
        assert b.reserve(db, tid, "decide.1", 1, units)
        b.settle(db, tid, "decide.1", 1, None)
        assert not b.reserve(db, tid, "decide.1", 2, units)
        b.settle(db, tid, "decide.1", 1, {"sent": False})
        assert b.remaining(db, task_id).max_model_calls == 8
        assert not b.reserve(db, tid, "decide.1", 1, units)
        assert b.reserve(db, tid, "decide.1", 2, units)
        b.settle(db, tid, "decide.1", 1, {"prompt_tokens": 1, "completion_tokens": 3})
        assert b.billing(db, task_id) == (0, 500, True)
        with pytest.raises(Conflict):
            b.configure(
                db, task_id, replace(CHAT_LIMITS, max_model_calls=12), max_microunits=100000
            )
        db.execute("UPDATE agent_tasks SET state='interrupted' WHERE id=?", (task_id,))
        with pytest.raises(Conflict):
            b.configure(db, task_id, CHAT_LIMITS, max_microunits=499)
        b.settle(db, tid, "decide.1", 2, {"prompt_tokens": 1, "completion_tokens": 3})
        with pytest.raises(Conflict):
            b.configure(db, task_id, replace(CHAT_LIMITS, max_model_calls=0), max_microunits=100000)
        b.configure(db, task_id, replace(CHAT_LIMITS, max_model_calls=12), max_microunits=100000)
        assert b.remaining(db, task_id).max_model_calls == 11
        assert b.billing(db, task_id) == (11, 0, False)


def test_attempt_number_survives_unsent_restart_and_late_first_callback(tmp_path):
    from test_task_commands import issue

    from study_route.runtime import ledger, task_budget

    service, claim, execution = running(tmp_path)
    tid = execution.tid
    callbacks = []

    def unsent(_, before_send, on_usage, **kwargs):
        before_send()
        callbacks.append(on_usage)
        raise ConnectionError

    with pytest.raises(ConnectionError):
        execution.model("decide.1", unsent)
    with service._write() as db:
        task_budget.settle(db, tid, "decide.1", 1, {"sent": False})
        assert ledger.spent(db, tid) == (0, 0, 0)
    callbacks[0]({"total_tokens": 999})
    assert service.calls(claim.project_id, tid).calls[0].usage == {}
    issue(service, claim.project_id, tid, "pause")
    assert not service.finish(claim, None)
    issue(service, claim.project_id, tid, "resume")
    resumed = service.claim()
    assert resumed.generation > claim.generation

    def sent(_, before_send, on_usage, **kwargs):
        before_send()
        callbacks[0]({"total_tokens": 999})
        on_usage({"total_tokens": 5})
        return {"text": "new"}

    assert service._gateway(resumed).model("decide.1", sent) == {"text": "new"}
    with service._write() as db:
        assert ledger.spent(db, tid) == (0, 1, 4000)
    call = service.calls(claim.project_id, tid).calls[0]
    assert call.attempts == 2 and call.usage == {"total_tokens": 5}


def test_pausing_after_non_checkpoint_return_does_not_lose_bill(tmp_path):
    from test_task_commands import issue, task

    service, claim, execution = running(tmp_path)
    execution._model("answer", success, None, checkpoint=False)
    issue(service, claim.project_id, execution.tid, "pause")
    assert not service.finish(claim, None)
    assert task(service, execution.tid)["state"] == "interrupted"


def test_partial_bill_then_complete_usage(tmp_path):
    from study_route.runtime import task_budget as b

    service, task_id, execution = configured(tmp_path, quote=b.Quote(100, 2, 3), money=100000)

    def invoke(_, before_send, on_usage, **kwargs):
        before_send()
        on_usage({"total_tokens": 5})
        with service._write() as db:
            assert b.billing(db, task_id) == (0, 500, True)
        on_usage({"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5})
        return {"text": "ok"}

    execution.model("decide.0", invoke, max_tokens=100)
    with service._write() as db:
        assert b.billing(db, task_id) == (12, 0, False)


def test_final_only_token_and_money_boundary(tmp_path):
    from study_route.runtime import task_budget as b

    service, task_id, execution = configured(
        tmp_path, quote=b.Quote(100, 2, 3), money=230, calls=1, turn_output_tokens=10
    )
    with pytest.raises(Failure, match="budget_exhausted"):
        execution.model("answer", success)

    def invoke(_, max_tokens, **kwargs):
        assert max_tokens == 10
        return success(_, **kwargs)

    execution.model("answer", invoke, verify=False)
    with service._write() as db:
        assert b.billing(db, task_id) == (12, 0, False)


def test_repinning_scope_cannot_grant_another_segment(tmp_path):
    from study_route.runtime import task_budget as b

    service, task_id, execution = configured(tmp_path, calls=12)
    execution.model("decide.1", success)
    with service._write() as db:
        assert b.billing(db, task_id) == (None, 0, False)
        successor(db, execution.tid, task_id, "second")
        db.execute("UPDATE agent_tasks SET scope_turn_id='second' WHERE id=?", (task_id,))
        assert not b.reserve(db, "second", "decide.1", 1, {"max_tokens": 1})
        assert b.release(db, task_id, "second", progress="unblocked", receipt="receipt")
        assert b.reserve(db, "second", "decide.1", 1, {"max_tokens": 1})
        b.settle(db, "second", "decide.1", 1, {"total_tokens": 1})
        successor(db, "second", task_id, "third")
        assert not b.release(db, task_id, "third", progress="subgoal", receipt="receipt")
        assert b.release(db, task_id, "third", progress="evidence", receipt="file.2")


def test_old_unknown_result_blocks_even_with_known_usage(tmp_path):
    from study_route.runtime import ledger
    from study_route.runtime import task_budget as b

    service, task_id, execution = configured(tmp_path, calls=12)

    def pending(_, before_send, on_usage, **kwargs):
        before_send()
        on_usage({"total_tokens": 5})
        raise TimeoutError

    with pytest.raises(TimeoutError):
        execution.model("decide.1", pending)
    with service._write() as db:
        assert ledger.abandon(db, execution.tid)
        successor(db, execution.tid, task_id, "second")
        assert not b.release(db, task_id, "second", progress="subgoal", receipt="receipt")


@pytest.mark.parametrize(
    "ceiling, stage_cap, allowed",
    [(84599, 16000, False), (84600, 16000, True), (60600, 8000, True)],
)
def test_separate_answer_and_verification_reservations(tmp_path, ceiling, stage_cap, allowed):
    from study_route.runtime.task_budget import Quote

    _, _, execution = configured(
        tmp_path, money=ceiling, quote=Quote(100, 2, 3), stage_output_tokens=stage_cap
    )
    dispatched = []

    def send(*args, max_tokens, **kwargs):
        result = success(*args, **kwargs)
        dispatched.append(max_tokens)
        return result

    if not allowed:
        with pytest.raises(Failure, match="budget_exhausted"):
            execution.model("decide.1", send)
    else:
        for step in ("decide.1", "answer", "verify.answer"):
            execution.model(step, send)
    assert dispatched == ([4000, 8000, stage_cap] if allowed else [])


def test_external_flat_rate_and_definite_non_dispatch(tmp_path):
    from dataclasses import replace

    from study_route.runtime import task_budget as b

    service, task_id, execution = configured(tmp_path, quote=b.Quote(100, 2, 3), money=72413)

    def invoke():
        return {}

    with pytest.raises(Failure, match="budget_exhausted"):
        execution.external("external.1", authorized=lambda _: True, invoke=invoke)
    execution.capability = replace(execution.capability, external_microunits=13)

    def uncertain():
        raise TimeoutError

    with pytest.raises(TimeoutError):
        execution.external("external.1", authorized=lambda _: True, invoke=uncertain)
    with service._write() as db:
        assert b.billing(db, task_id) == (0, 13, True)
        b.settle(db, execution.tid, "external.1", 1, {"sent": False})
        assert b.billing(db, task_id) == (0, 0, False)
    execution.external("external.1", authorized=lambda _: True, invoke=invoke)
    with service._write() as db:
        assert b.billing(db, task_id) == (13, 0, False)
        assert b.remaining(db, task_id).max_external == 3


@pytest.mark.parametrize("partial", [False, True])
def test_definite_unsent_after_shutdown_requires_fresh_owner(tmp_path, partial):
    from test_task_commands import issue

    from study_route.runtime import ledger, store
    from study_route.runtime import task_budget as b
    from study_route.runtime.contracts import Conflict

    service, task_id, stale = configured(tmp_path, quote=b.Quote(100, 2, 3), money=100000)
    tid, step = stale.tid, "decide.1"
    receipts = []

    def timeout(_, before_send, on_usage, **kwargs):
        before_send()
        receipts.append(on_usage)
        if partial:
            on_usage({"total_tokens": 5})
        raise TimeoutError

    with pytest.raises(TimeoutError):
        stale.model(step, timeout, max_tokens=100)
    service.stop_instance()  # Calls ledger.abandon before a reconciler can respond.
    with service._write() as db:
        row = store.load(db, stale.pid, tid)
        assert row["phase"] == "reconciliation_required"
        assert ledger.call(db, tid, step)["state"] == "unknown"
        b.settle(db, tid, step, 2, {"sent": False})
        assert b.billing(db, task_id) == (0, 500, True)
        b.settle(db, tid, step, 1, {"sent": False})
        if partial:
            assert ledger.call(db, tid, step)["state"] == "unknown"
            assert b.billing(db, task_id) == (0, 500, True)
            return
        assert b.billing(db, task_id) == (0, 0, False)
        assert ledger.call(db, tid, step)["state"] == "prepared"
        b.settle(db, tid, step, 1, {"sent": False})
        assert b.remaining(db, task_id).max_model_calls == 8
        assert store.load(db, stale.pid, tid)["phase"] == "reconciliation_required"
        # The trusted reconciler owns the existing phase transition. A cost
        # notification alone must never revive an executor or remove a pause.
        store.transition(db, service, row, "interrupted", reason="worker_lost")
    receipts[0]({"prompt_tokens": 3, "completion_tokens": 2})
    assert service.calls(stale.pid, tid).calls[0].usage == {}
    with pytest.raises(Conflict):
        stale.model(step, success)
    assert service.claim() is None
    issue(service, stale.pid, tid, "resume")
    resumed = service.claim()
    assert resumed.generation > stale.generation
    service._gateway(resumed).model(step, success)
    with service._write() as db:
        b.settle(db, tid, step, 1, {"sent": False})
        assert ledger.call(db, tid, step)["attempts"] == 2
        assert b.billing(db, task_id) == (12, 0, False)
        assert b.remaining(db, task_id).max_model_calls == 7
