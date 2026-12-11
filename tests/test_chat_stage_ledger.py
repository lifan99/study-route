"""A local workflow exercises the shared durable model receipts through the HTTP service."""

import pytest
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import isolated_app

from study_route.activities.turn_tools import TurnGateway
from study_route.runtime import gateway


class LocalModel:
    enabled = True
    route_id = "local-stages"


def test_wait_resume_reuses_planner_and_reserves_remaining_turn_output(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as setup:
        pid = project(setup)
    caps = []

    def invoke(passages, *, max_tokens, before_send, on_usage):
        before_send()
        caps.append(max_tokens)
        on_usage({"completion_tokens": 3})
        return {"text": "合成回执", "citations": []}

    def workflow(execution, context):
        execution.model("plan", invoke, max_tokens=8)
        if context.answer is None:
            return gateway.Outcome(question="合成澄清？")
        return gateway.Outcome(reply=execution.model("answer", invoke, max_tokens=20))

    ports = TurnGateway(
        model=LocalModel(),
        allowed_projects=frozenset({pid}),
        stage_output_tokens=12,
        turn_output_tokens=15,
        max_model_calls=2,
    )
    cap = gateway.GatewayCapability(ports, workflow=workflow)
    app = isolated_app(tmp_path, runtime_v2=True, runtime_capabilities={"fixture": cap})
    with TestClient(app, base_url=BASE) as c:
        old, new = urls(pid)
        tid = (
            c.post(
                new + "/turns",
                json={
                    "submission_id": "budget",
                    "prompt": "合成",
                    "capability": "fixture",
                },
            )
            .raise_for_status()
            .json()["turn_id"]
        )
        url = new + "/turns/" + tid
        paused = observed(c, url, "waiting_input")
        c.post(
            url + "/commands",
            json={
                "action": "answer",
                "command_id": "reply",
                "expected_revision": paused["revision"],
                "wait_id": paused["wait_id"],
                "answer": "合成答复",
            },
        ).raise_for_status()
        assert observed(c, url, "completed")["text"] == "合成回执"
        assert caps == [8, 7]
        rows = c.get(url + "/calls").raise_for_status().json()["calls"]
        assert [(r["step"], r["state"], r["attempts"]) for r in rows] == [
            ("plan", "completed", 1),
            ("answer", "completed", 1),
        ]
        assert c.get(old + "/runs/activity/" + tid).json()["usage"] == {"completion_tokens": 6}


@pytest.mark.parametrize(
    ("failure", "phase", "reason", "state", "sends"),
    [
        ("revoked", "failed", "scope_changed", "failed", []),
        ("unknown", "reconciliation_required", "external_result_unknown", "unknown", ["plan.0"]),
        ("budget", "failed", "budget_exhausted", "completed", ["plan.0"]),
    ],
)
def test_named_planner_checks_live_grant_and_never_reissues_unknown_or_excess_calls(
    tmp_path,
    failure,
    phase,
    reason,
    state,
    sends,
):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as setup:
        pid = project(setup)
    started = []
    revoked = False

    def guard(db, project_id, tid):
        assert project_id == pid
        if revoked:
            raise gateway.Failure("scope_changed")

    def invoke(passages, *, max_tokens, before_send, on_usage):
        nonlocal revoked
        revoked = failure == "revoked"
        before_send()
        started.append("plan.0")
        if failure == "unknown":
            # Simulate a connection drop after the provider received the request.
            raise TimeoutError
        return {"choice": "answer"}

    def workflow(execution, _):
        execution.model("plan.0", invoke)
        execution.model("plan.1", invoke)
        pytest.fail("a second stage escaped the frozen model call budget")

    ports = TurnGateway(model=LocalModel(), allowed_projects=frozenset({pid}), max_model_calls=1)
    cap = gateway.GatewayCapability(ports, workflow=workflow, guard=guard)
    app = isolated_app(tmp_path, runtime_v2=True, runtime_capabilities={"fixture": cap})
    with TestClient(app, base_url=BASE) as c:
        url = urls(pid)[1] + "/turns"
        body = {"submission_id": "plan-limit", "prompt": "合成", "capability": "fixture"}
        tid = c.post(url, json=body).raise_for_status().json()["turn_id"]
        view = observed(c, url + "/" + tid, phase)
        assert view["reason"] == reason and view["text"] is None
        assert c.post(url, json=body).json()["turn_id"] == tid
        (row,) = c.get(url + "/" + tid + "/calls").raise_for_status().json()["calls"]
        assert (row["step"], row["state"], row["attempts"]) == ("plan.0", state, len(sends))
        assert started == sends
