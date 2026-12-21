"""Server-side debits and final-stage reservations, using only synthetic data."""

from contextlib import closing
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from test_chat_output_budget import gateway
from test_chat_tool_planning import loopback
from test_chat_turn_http import submit
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import isolated_app, upload

from study_route.activities.chat_turn import ChatGateway
from study_route.db import connect
from study_route.runtime import ledger
from study_route.runtime.gateway import Failure, Outcome
from study_route.tools import ToolCatalog


@pytest.mark.parametrize("verify", [True, False])
def test_reported_tool_rounds_preserve_the_final_stages(verify):
    from study_route.runtime.tool_budget import stage_cap, tool_rounds

    limits = ChatGateway().limits
    for used in range(limits.max_model_calls + 1):
        for remaining in (0, 1, 2, 3, limits.turn_output_tokens):
            reserved = limits.turn_output_tokens - remaining
            rounds = tool_rounds(limits, used, reserved, verify=verify)
            assert bool(rounds) == bool(stage_cap(limits, used, reserved, "decide", verify=verify))
            if rounds:
                assert stage_cap(limits, used + rounds, reserved + rounds, "answer", verify=verify)
                assert not stage_cap(
                    limits, used + rounds, reserved + rounds, "decide", verify=verify
                )


def test_reserve_final_stages():
    from study_route.runtime.tool_budget import stage_cap

    limits = ChatGateway().limits
    assert stage_cap(limits, 5, 20000, "plan") == 4000
    assert stage_cap(limits, 6, 24000, "plan") == 0
    assert stage_cap(limits, 6, 24000, "answer") == 8000
    assert stage_cap(limits, 6, 24000, "vision") == 0
    assert stage_cap(limits, 6, 24000, "plan", verify=False) == 4000
    assert stage_cap(limits, 5, 45000, "plan") == 1000
    assert stage_cap(limits, 6, 46000, "answer") == 1000
    assert stage_cap(limits, 7, 47000, "verify") == 1000
    assert stage_cap(limits, 7, 32000, "verify") == 16000
    assert stage_cap(limits, 6, 24000, "vision", verify=False) == 1024
    assert stage_cap(replace(limits, stage_output_tokens=8000), 7, 32000, "verify") == 8000
    assert stage_cap(replace(limits, stage_output_tokens=12000), 3, 12000, "verify") == 12000


@pytest.fixture
def material(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as api:
        pid = project(api)
        return pid, upload(api, pid, "月标规程禁止雨天启动。", "规程.txt")


@pytest.mark.parametrize("legacy", [True, False])
def test_limits_survive_recovery(tmp_path, material, legacy):
    pid, doc = material
    sent = []
    gate = gateway(material, ["clarify"], sent)
    with loopback(tmp_path, gate) as api:
        tid = submit(api, pid, doc)
        url = urls(pid)[1] + "/turns/" + tid
        observed(api, url, "waiting_input")
    if legacy:
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                """UPDATE runtime_gateway_scopes SET limits_json=json_remove(
                    limits_json,'$.max_external','$.max_actions') WHERE turn_id=?""",
                (tid,),
            )
    live = gateway(
        material, ["search:月标", "answer"], sent, max_external=2, max_actions=9, max_model_calls=5
    )
    with loopback(tmp_path, live) as api:
        from chat_activity_client import answer_wait, continue_after_restart

        base = urls(pid)[0]
        run = base + "/runs/activity/" + tid
        assert sent == [("decide", 4000)]
        if legacy:
            # Stripping fields also invalidates the sealed grant for this native task.
            from test_task_api import command, listing

            (task,) = listing(api, base, "session")
            assert command(api, base, task, "resume", sid="session").status_code == 409
            assert sent == [("decide", 4000)]
        else:
            continue_after_restart(api, base, session="session", run=run)
            answer_wait(api, run, "雨天").raise_for_status()
            result = observed(api, url, "completed")
            assert result["sources"], (sent, result["reason"])
            assert sent == [("decide", 4000)] * 3 + [("verify", 16000)]
    with closing(connect(tmp_path)) as db:
        effective = ledger.pinned_limits(ledger.scope(db, tid)).restricted_by(live.limits)
        assert (effective.max_external, effective.max_actions) == (1 if legacy else 2, 9)


@pytest.mark.parametrize("actions", [0, 12])
def test_simple_answer_only_reserves_one_call(tmp_path, material, actions):
    sent = []
    gate = gateway(
        material, ["answer"], sent, max_actions=actions, max_model_calls=2, turn_output_tokens=3000
    )
    pid, _ = material
    with loopback(tmp_path, gate) as api:
        tid = submit(api, pid, prompt="你好")
        assert (
            observed(api, urls(pid)[1] + "/turns/" + tid, "completed")["text"] == "离线固定回答。"
        )
    assert sent == [("decide", 1500 if actions else 3000)]


def test_no_decision_without_evidence_reports_gap(tmp_path, material):
    pid, doc = material
    sent = []
    gate = gateway(material, ["answer"], sent, max_model_calls=2)
    with loopback(tmp_path, gate) as api:
        from test_chat_tool_planning import submit as submit_required

        tid, _ = submit_required(api, pid, doc, source_required=True)
        assert (
            observed(api, urls(pid)[1] + "/turns/" + tid, "completed")["reason"]
            == "missing_evidence"
        )
    assert sent == [("decide", 8000)]


def test_exact_action_boundaries(tmp_path, material, monkeypatch):
    pid, _ = material
    starts = []
    denied = []
    model_caps = []

    class Ports(ChatGateway):
        def read_scope(self, db, pid, tid, editions):
            return editions, None

    ports = Ports(
        model=gateway(material, [], []).model,
        allowed_projects=frozenset({pid}),
        tool_catalog=ToolCatalog(()),
    )
    assert replace(ports).limits.max_external == 4
    assert replace(ports, max_actions=13, max_external=5).limits == ports.limits

    def workflow(execution, request):
        # Advertise an extra synthetic slot to isolate the debit check from catalog limits.
        execution.capability = replace(
            execution.capability, external_steps=frozenset(f"external.{i}" for i in range(1, 6))
        )

        def external():
            starts.append("external")
            return {"status": "empty"}

        def read(*args):
            starts.append("read")
            return {"refs": []}

        for i in (1, 1, 2, 3, 4, 5):
            try:
                execution.external(f"external.{i}", authorized=lambda db: True, invoke=external)
            except Failure as exc:
                denied.append(("external", i, exc.reason))
        for i in (1, 1, *range(2, 10)):
            try:
                execution.read_tool(f"read.{i}", read)
            except Failure as exc:
                denied.append(("read", i, exc.reason))

        def invoke(passages, *, max_tokens, before_send, on_usage):
            from study_route.activities import tool_scope

            before_send(record=lambda db: tool_scope.remember_inputs(db, execution.tid, step, ()))
            model_caps.append(max_tokens)
            on_usage({"total_tokens": 1, "completion_tokens": 1, "prompt_tokens": 0})
            return {"received": True}

        for step in ("plan.0", "vision.page", "vision.page"):
            execution.model(step, invoke, max_tokens=1024 if step == "vision.page" else None)
        return Outcome(question="继续？")

    from study_route.activities import chat_turn

    monkeypatch.setattr(chat_turn, "workflow", workflow)
    from study_route.app import create_app

    app = create_app(
        tmp_path,
        runtime_v2=True,
        enabled_activities={"chat"},
        research_sources={},
        chat_gateway=ports,
    )
    with TestClient(app, base_url=BASE) as api:
        url = urls(pid)[1] + "/turns"
        tid = (
            api.post(
                url,
                json={
                    "capability": "chat",
                    "session_id": "budget",
                    "submission_id": "budget",
                    "prompt": "合成",
                },
            )
            .raise_for_status()
            .json()["turn_id"]
        )
        observed(api, url + "/" + tid, "waiting_input")
    assert (starts.count("external"), len(starts)) == (4, 12)
    assert denied == [("external", 5, "budget_exhausted"), ("read", 9, "budget_exhausted")]
    with closing(connect(tmp_path)) as db, db:
        db.executemany(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts)
            VALUES(?,?,'completed',1,1)""",
            [(tid, step) for step in ("interaction.1", "write.1")],
        )
        assert model_caps == [4000, 1024]
        assert ledger.spent(db, tid) == (0, 2, 5024)
        assert ledger.action_counts(db, tid) == (4, 14)
