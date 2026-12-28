"""Opt-in trial caps share chat's physical-attempt ledger and SQLite writer."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Barrier

import pytest
from test_chat_tool_planning import setup
from test_task_budget import success
from test_task_queue import worker

from study_route.activities import tool_scope
from study_route.activities.runtime_bridge import ActivityProjection
from study_route.db import connect
from study_route.private_spaces import provision
from study_route.runtime import pilot_quota, task_budget
from study_route.runtime.contracts import Conflict, Submission
from study_route.runtime.gateway import Failure

PRICE = task_budget.Quote(10, 2, 3)  # Up to 26 for two output tokens. success uses 12.


def test_only_allocate_fresh_private_owner_and_never_reset_on_restart(tmp_path):
    with closing(connect(tmp_path)) as db, pytest.raises(ValueError):
        pilot_quota.install(db, 100)
    root = tmp_path / "student"
    provision(root, "student")
    with closing(connect(root)) as db:
        with pytest.raises(ValueError):
            pilot_quota.read(db)
        for bad in (None, True, -1, 1.0, "1", 2**63):
            with pytest.raises(ValueError):
                pilot_quota.install(db, bad)
        pilot_quota.install(db, 100)
    with closing(connect(root)) as db:
        pilot_quota.install(db, 100)
        for other in (0, 101):
            with pytest.raises(ValueError):
                pilot_quota.install(db, other)
        report = pilot_quota.read(db)
        assert report["cap"] == report["remaining"] == 100
        assert report["charged"] == report["held"] == report["physical_sends"] == 0


def test_install_respects_caller_rollback(tmp_path):
    root = tmp_path / "owner"
    provision(root, "owner")
    with closing(connect(root)) as db:
        db.execute("BEGIN IMMEDIATE")
        pilot_quota.install(db, 10)
        db.rollback()
        with pytest.raises(ValueError):
            pilot_quota.read(db)
        pilot_quota.install(db, 0)
        assert pilot_quota.read(db)["remaining"] == 0


def workspace(tmp_path, cap, *, quote=PRICE, grant=True, trial=True):
    root = tmp_path / "owner"
    provision(root, "owner")
    with closing(connect(root)) as db:
        if cap is not None:
            pilot_quota.install(db, cap)
    pid, _, _ = setup(root, None)
    return open_worker(root, pid, quote=quote, grant=grant, trial=trial)


def open_worker(root, pid, *, quote=PRICE, grant=True, trial=True):
    service = worker(root, pid)
    original = service.capabilities["chat"]
    ports = replace(original.ports, require_confirmation=trial and grant)
    service.projection = ActivityProjection(chat_gateway=ports)
    service.capabilities["chat"] = replace(original, ports=ports, guard=ports.guard, quote=quote)
    with service._write() as db:
        current = tool_scope.status(db, pid, ports)
        if grant and not current["enabled"]:
            current = tool_scope.confirm(db, pid, ports, True, current["revision"])
        assert current["enabled"] == grant

    def start(name, **extra):
        request = Submission(
            capability="chat",
            submission_id=name,
            session_id=name,
            prompt=name,
            recipient_revision=current["revision"] if grant else None,
            **extra,
        )
        tid = service.admit(pid, request).turn_id
        claim = service.claim()
        assert claim.turn_id == tid
        return service._gateway(claim)

    return service, start


def usage(service):
    with closing(service.open_db()) as db:
        return pilot_quota.read(db)


def forbidden(_, *, before_send, **kwargs):
    before_send()
    pytest.fail("unexpected physical send")


def test_multiple_claimed_tasks_charge_failed_verify_once_and_keep_reads(tmp_path):
    service, start = workspace(tmp_path, 38)
    direct, check, last = start("explain"), start("review"), start("further")

    def answer(_, *, before_send, on_usage, **kwargs):
        before_send(record=lambda db: tool_scope.remember_inputs(db, direct.tid, "answer", ()))
        on_usage({"prompt_tokens": 3, "completion_tokens": 2})
        return {"text": "ok"}

    assert direct.model("answer", answer, verify=False, max_tokens=2) == {"text": "ok"}

    def failed(_, *, before_send, on_usage, **kwargs):
        before_send()
        on_usage({"prompt_tokens": 10, "completion_tokens": 2})
        raise Failure("model_output_invalid")

    with pytest.raises(Failure, match="model_output_invalid"):
        check.model("verify.1", failed, max_tokens=2)
    with pytest.raises(Failure):
        check.model("verify.1", forbidden, max_tokens=2)
    with pytest.raises(Failure, match="budget_exhausted"):
        last.model("answer", forbidden, verify=False, max_tokens=1)
    assert direct.model("answer", forbidden) == {"text": "ok"}
    assert last.interaction("interaction.1") is None
    report = usage(service)
    assert report["charged"] == report["cap"] == 38
    assert report["held"] == report["remaining"] == 0
    assert report["physical_sends"] == report["settled_sends"] == 2
    assert (report["prompt_tokens"], report["completion_tokens"]) == (13, 4)


@pytest.mark.parametrize(
    "cap,quote",
    [(25, PRICE), (0, task_budget.Quote(10, 0, 0)), (1000, None)],
)
def test_disallow_insufficient_cap_zero_and_unpriced_before_send(tmp_path, cap, quote):
    service, start = workspace(tmp_path, cap, quote=quote)
    with pytest.raises(Failure, match="budget_exhausted"):
        start("explain").model("answer", forbidden, verify=False, max_tokens=2)
    assert usage(service)["physical_sends"] == 0


def test_higher_allocation_never_overrides_task_and_live_limits(tmp_path):
    service, start = workspace(tmp_path, 1_000_000)
    low = start("limited", limits={"max_microunits": 25})
    with pytest.raises(Failure, match="budget_exhausted"):
        low.model("answer", forbidden, verify=False, max_tokens=2)
    call = start("runtime")
    call.ports = replace(call.ports, max_model_calls=0)
    with pytest.raises(Failure, match="budget_exhausted"):
        call.model("answer", forbidden, verify=False, max_tokens=2)
    assert usage(service)["physical_sends"] == 0


def test_unallocated_private_spaces_remain_compatible_and_cannot_retrofit(tmp_path):
    service, start = workspace(tmp_path, None, quote=None, trial=False)
    assert start("ordinary").model("answer", success, verify=False) == {"text": "ok"}
    with service._write() as db, pytest.raises(ValueError):
        pilot_quota.install(db, 200)


def test_trial_route_without_owner_cap_cannot_downgrade_to_personal(tmp_path):
    _, start = workspace(tmp_path, None)
    with pytest.raises(Failure, match="egress_denied"):
        start("trial").model("answer", forbidden, verify=False, max_tokens=2)


@pytest.mark.parametrize("implicit", [True, False])
def test_older_route_cannot_skip_explicit_confirmation_or_revision(tmp_path, implicit):
    service, _ = workspace(tmp_path, 200, trial=False, grant=not implicit)
    ports = service.capabilities["chat"].ports
    (pid,) = ports.allowed_projects
    with service._write() as db:
        if implicit:
            tool_scope.observe(db, ports)
        status = tool_scope.status(db, pid, ports)
        assert status["enabled"]
    request = Submission(
        capability="chat",
        submission_id="old",
        prompt="old",
        recipient_revision=status["revision"] if implicit else None,
    )
    service.admit(pid, request)
    with pytest.raises(Failure):
        service._gateway(service.claim()).model("answer", forbidden, verify=False, max_tokens=2)
    assert usage(service)["physical_sends"] == 0


@pytest.mark.parametrize("problem", ["disabled", "no_consent", "legacy"])
def test_no_send_after_revocation_or_downgrade(tmp_path, problem):
    service, start = workspace(tmp_path, 1_000_000, grant=problem != "no_consent")
    call = start("ordinary")
    if problem == "disabled":
        with service._write() as db:
            db.execute("UPDATE private_owner SET enabled=0")
    if problem == "legacy":
        # Fault injection at the capability boundary. A non-task gateway used to
        # bypass the attempt ledger entirely.
        call._task = False
    with pytest.raises(Failure):
        call.model("answer", forbidden, verify=False, max_tokens=2)
    assert usage(service)["physical_sends"] == 0


def test_two_workers_cannot_share_last_reservation_and_partial_receipt(tmp_path):
    service, start = workspace(tmp_path, 26)
    first = start("explain")
    _, other = open_worker(tmp_path / "owner", first.pid)
    second = other("another")
    barrier = Barrier(2)
    pending = []

    def send(_, *, before_send, on_usage, **kwargs):
        barrier.wait(timeout=8)
        before_send()
        pending.append(on_usage)
        on_usage({"total_tokens": 5})
        return {"text": "wait"}

    def run(call):
        try:
            return call.model("answer", send, verify=False, max_tokens=2)["text"]
        except Failure as exc:
            return exc.reason

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, [first, second])) == ["budget_exhausted", "wait"]
    (callback,) = pending
    report = usage(service)
    assert report["held_sends"] == report["physical_sends"] == 1
    assert report["held"] == 26 and report["remaining"] == report["charged"] == 0
    callback({"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 4})
    assert usage(service) == report
    callback({"prompt_tokens": 3, "completion_tokens": 2})
    callback({"prompt_tokens": 0, "completion_tokens": 0})
    billed = usage(service)
    assert (billed["charged"], billed["held"], billed["remaining"]) == (12, 0, 14)
    assert billed["physical_sends"] == billed["settled_sends"] == 1


def test_unknown_retained_after_restart_until_unsent_proven(tmp_path):
    service, start = workspace(tmp_path, 26)
    service.start_instance()
    call = start("interrupted")
    late = []

    def timeout(_, *, before_send, on_usage, **kwargs):
        before_send(record=lambda db: tool_scope.remember_inputs(db, call.tid, "answer", ()))
        late.append(on_usage)
        raise TimeoutError

    with pytest.raises(TimeoutError):
        call.model("answer", timeout, verify=False, max_tokens=2)
    service.stop_instance()
    restarted, again = open_worker(tmp_path / "owner", call.pid)
    restarted.start_instance()
    try:
        assert restarted.claim() is None
        assert restarted.calls(call.pid, call.tid).calls[0].state == "unknown"
        with pytest.raises(Failure, match="budget_exhausted"):
            again("blocked").model("answer", forbidden, verify=False, max_tokens=2)
        with restarted._write() as db:
            pilot_quota.install(db, 26)
            task_budget.settle(db, call.tid, "answer", 2, {"sent": False})
            assert pilot_quota.read(db)["held"] == 26
            task_budget.settle(db, call.tid, "answer", 1, {"sent": False})
            task_budget.settle(db, call.tid, "answer", 1, {"sent": False})
        late[0]({"prompt_tokens": 3, "completion_tokens": 2})
        released = usage(restarted)
        assert released["remaining"] == 26
        assert released["unsent"] == 1 and released["physical_sends"] == 0
        again("new").model("answer", success, verify=False, max_tokens=2)
        billed = usage(restarted)
        assert billed["charged"] == 12 and billed["physical_sends"] == 1
        assert billed["unsent"] == 1 and billed["remaining"] == 14
    finally:
        restarted.stop_instance()


def test_retry_after_proven_unsent_fences_late_attempt_and_consumes_only_one_slot(tmp_path):
    service, start = workspace(tmp_path, 26)
    call = start("again")
    callbacks = []

    def invoke(_, *, before_send, on_usage, **kwargs):
        before_send(record=lambda db: tool_scope.remember_inputs(db, call.tid, "answer", ()))
        callbacks.append(on_usage)
        if len(callbacks) == 1:
            raise ConnectionError
        callbacks[0]({"prompt_tokens": 10, "completion_tokens": 2})
        on_usage({"prompt_tokens": 3, "completion_tokens": 2})
        return {"text": "ok"}

    with pytest.raises(ConnectionError):
        call.model("answer", invoke, verify=False, max_tokens=2)
    with pytest.raises(Failure, match="external_result_unknown"):
        call.model("answer", forbidden, verify=False, max_tokens=2)
    with service._write() as db:
        task_budget.settle(db, call.tid, "answer", 1, {"sent": False})
    assert call.model("answer", invoke, verify=False, max_tokens=2) == {"text": "ok"}
    assert service.calls(call.pid, call.tid).calls[0].attempts == 2
    report = usage(service)
    assert report["unsent"] == report["physical_sends"] == 1
    assert (report["charged"], report["held"], report["remaining"]) == (12, 0, 14)


def test_disable_during_send_records_cost_without_stale_response(tmp_path):
    from study_route.private_spaces import Space, _disable

    service, start = workspace(tmp_path, 26)
    call = start("active")

    def interrupted(_, *, before_send, on_usage, **kwargs):
        before_send()
        assert usage(service)["held"] == 26
        _disable(Space("owner", tmp_path / "owner"))
        on_usage({"prompt_tokens": 3, "completion_tokens": 2})
        return {"text": "late"}

    with pytest.raises(Conflict):
        call.model("answer", interrupted, verify=False, max_tokens=2)
    report = usage(service)
    assert (report["physical_sends"], report["charged"], report["held"]) == (1, 12, 0)
    with closing(service.open_db()) as db:
        row = db.execute("SELECT invalidated,checkpoint FROM runtime_calls").fetchone()
        assert tuple(row) == (1, None)


def test_another_task_can_only_spend_unheld_balance_at_its_own_price(tmp_path):
    service, start = workspace(tmp_path, 52)
    first = start("initial")

    def timeout(_, *, before_send, **kwargs):
        before_send()
        raise TimeoutError

    with pytest.raises(TimeoutError):
        first.model("answer", timeout, verify=False, max_tokens=2)
    _, another = open_worker(tmp_path / "owner", first.pid, quote=task_budget.Quote(12, 1, 7))
    another("second").model("answer", success, verify=False, max_tokens=2)
    report = usage(service)
    assert (report["charged"], report["held"], report["remaining"]) == (17, 26, 9)
    assert report["physical_sends"] == 2 and report["held_sends"] == 1
    with pytest.raises(Failure, match="budget_exhausted"):
        start("more").model("answer", forbidden, verify=False, max_tokens=2)
    with service._write() as db:
        task_budget.settle(db, first.tid, "answer", 1, {"prompt_tokens": 3, "completion_tokens": 2})
    billed = usage(service)
    assert (billed["charged"], billed["held"], billed["remaining"]) == (29, 0, 23)
    assert billed["physical_sends"] == billed["settled_sends"] == 2


def test_external_needs_price_and_uses_the_same_cap_as_a_model_call(tmp_path):
    service, start = workspace(tmp_path, 37)
    request = start("web")
    with pytest.raises(Failure, match="budget_exhausted"):
        request.external(
            "external.1", authorized=lambda _: True, invoke=lambda: pytest.fail("sent")
        )
    request.capability = replace(request.capability, external_microunits=12)
    for _ in range(2):
        assert request.external(
            "external.1", authorized=lambda _: True, invoke=lambda: {"status": "ok"}
        ) == {"status": "ok"}
    with pytest.raises(Failure, match="budget_exhausted"):
        start("chat").model("answer", forbidden, verify=False, max_tokens=2)
    report = usage(service)
    assert (report["physical_sends"], report["charged"], report["remaining"]) == (1, 12, 25)
    assert report["prompt_tokens"] == report["completion_tokens"] == 0


@pytest.mark.parametrize(
    "damage", ["missing_attempt", "unpriced", "missing_charge", "missing_quote", "undercharged"]
)
def test_damaged_history_never_becomes_a_new_allowance(tmp_path, damage):
    service, start = workspace(tmp_path, 100)
    start("first").model("answer", success, verify=False, max_tokens=2)
    with service._write() as db:
        if damage == "missing_attempt":
            db.execute("DELETE FROM runtime_call_attempts")
        elif damage == "unpriced":
            db.execute("UPDATE runtime_call_attempts SET reserved=NULL")
        elif damage == "missing_quote":
            db.execute("UPDATE runtime_call_attempts SET quote=NULL")
        elif damage == "undercharged":
            db.execute("UPDATE runtime_call_attempts SET charged=0")
        else:
            db.execute("UPDATE runtime_call_attempts SET charged=NULL")
    with pytest.raises(ValueError):
        usage(service)
    with pytest.raises(Failure, match="budget_exhausted"):
        start("second").model("answer", forbidden, verify=False, max_tokens=2)


def test_inconsistent_late_receipt_cannot_release_unknown_bound(tmp_path):
    service, start = workspace(tmp_path, 26)
    request = start("lost")

    def partial(_, *, before_send, on_usage, **kwargs):
        before_send()
        on_usage({"total_tokens": 5})
        raise TimeoutError

    with pytest.raises(TimeoutError):
        request.model("answer", partial, verify=False, max_tokens=2)
    with service._write() as db:
        for invalid in (
            {"sent": False},
            {"prompt_tokens": 0, "completion_tokens": 0},
            {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 7},
            {"prompt_tokens": 2, "completion_tokens": 3},
        ):
            task_budget.settle(db, request.tid, "answer", 1, invalid)
            assert pilot_quota.read(db)["held"] == 26
        task_budget.settle(
            db, request.tid, "answer", 1, {"prompt_tokens": 3, "completion_tokens": 2}
        )
    report = usage(service)
    assert (report["held"], report["charged"], report["physical_sends"]) == (0, 12, 1)


def test_real_worker_duplicate_restart_and_read_after_exhaustion(tmp_path):
    from fastapi.testclient import TestClient
    from native_chat import NativeScript
    from test_activity_runs import observed, submit
    from test_agent_loop import answer, output
    from test_chat_tool_planning import scripted_model
    from test_chat_web_sources import spec
    from test_private_spaces import Sessions, homes
    from test_runtime_kernel import BASE, project
    from test_workspace_files import base

    from study_route.activities.chat_turn import ChatGateway
    from study_route.private_spaces import create_private_app

    sessions = Sessions()
    a, b = homes(tmp_path)
    message = "由周期反推频率。"
    script = NativeScript(
        [
            {
                "choices": [answer(message)],
                "usage": {"prompt_tokens": 65536, "completion_tokens": 7, "total_tokens": 65543},
            }
        ]
    )
    ports = ChatGateway(
        model=scripted_model(script),
        all_model_projects=True,
        open_admission=True,
        require_confirmation=True,
    )
    for owner in (a, b):
        with closing(connect(owner.root)) as db:
            pilot_quota.install(db, 65536)
    a = replace(a, chat_gateway=ports, chat_quote=task_budget.Quote(65536, 1, 0))
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as client:
        sessions.login(client, a.subject)
        url = base(project(client))
        recipient = url + "/chat-recipient"
        before = client.get(recipient).raise_for_status().json()
        assert not before["enabled"]
        grant = (
            client.put(recipient, json={"enabled": True, "revision": before["revision"]})
            .raise_for_status()
            .json()
        )
        request = spec("lesson", "我知道周期，接下来呢？", recipient_revision=grant["revision"])
        completed = submit(client, url, request)
        observed(client, completed, "completed")
        assert submit(client, url, request) == completed
        assert len(script.requests) == 1
    with TestClient(create_private_app([a, b], sessions), base_url=BASE) as client:
        sessions.login(client, a.subject)
        assert submit(client, url, request) == completed
        blocked = submit(client, url, request | {"request_id": "more"})
        assert observed(client, blocked, "failed")["reason"] == "budget_exhausted"
        assert output(client, completed)["text"] == message
        assert len(script.requests) == 1
        sessions.login(client, b.subject)
        assert client.get(completed).status_code in (403, 404)
    with closing(connect(a.root)) as db:
        report = pilot_quota.read(db)
        assert report["charged"] == 65536 and report["physical_sends"] == 1
        assert report["remaining"] == report["held"] == 0
    with closing(connect(b.root)) as db:
        report = pilot_quota.read(db)
        assert report["remaining"] == 65536 and report["physical_sends"] == 0
