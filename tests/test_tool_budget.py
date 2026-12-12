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
from study_route.runtime.gateway import Failure, GatewayCapability, Outcome
from study_route.tools import ToolCatalog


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
    with loopback(tmp_path, gate, protocol=3) as api:
        tid = submit(api, pid, doc)
        url = urls(pid)[1] + "/turns/" + tid
        wait = observed(api, url, "waiting_input")
    if legacy:
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                """UPDATE runtime_gateway_scopes SET limits_json=json_remove(
                    limits_json,'$.max_external','$.max_actions') WHERE turn_id=?""",
                (tid,),
            )
    live = gateway(
        material, ["search:月标"], sent, max_external=2, max_actions=9, max_model_calls=4
    )
    with loopback(tmp_path, live, protocol=3) as api:
        api.post(
            url + "/commands",
            json={
                "action": "answer",
                "answer": "雨天",
                "wait_id": wait["wait_id"],
                "expected_revision": wait["revision"],
                "command_id": "reply",
            },
        ).raise_for_status()
        assert observed(api, url, "completed")["sources"]
    assert sent == [("plan", 4000)] * 2 + [("answer", 8000), ("verify", 8000)]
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
    with loopback(tmp_path, gate, protocol=3) as api:
        tid = submit(api, pid, prompt="你好")
        assert (
            observed(api, urls(pid)[1] + "/turns/" + tid, "completed")["text"] == "离线固定回答。"
        )
    assert sent == [("plan", 1500), ("answer", 1500)]


def test_no_decision_without_evidence_reports_gap(tmp_path, material):
    pid, doc = material
    sent = []
    gate = gateway(material, [], sent, max_model_calls=2)
    with loopback(tmp_path, gate, protocol=3) as api:
        tid = submit(api, pid, doc)
        assert (
            observed(api, urls(pid)[1] + "/turns/" + tid, "completed")["reason"]
            == "missing_evidence"
        )
    assert sent == []


def test_exact_action_boundaries(tmp_path, material):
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
        tool_protocol_version=3,
    )
    assert replace(ports, tool_protocol_version=2).limits.max_external == 1
    assert replace(ports, max_actions=13, max_external=5).limits == ports.limits

    def workflow(execution, request):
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
            before_send()
            model_caps.append(max_tokens)
            return {}

        execution.model("plan.0", invoke)
        execution.model("vision.page", invoke)
        execution.model("vision.page", invoke)
        return Outcome(question="继续？")

    cap = GatewayCapability(
        ports, workflow=workflow, external_steps=frozenset(f"external.{i}" for i in range(1, 6))
    )
    app = isolated_app(tmp_path, runtime_v2=True, runtime_capabilities={"fixture": cap})
    with TestClient(app, base_url=BASE) as api:
        url = urls(pid)[1] + "/turns"
        tid = (
            api.post(
                url, json={"capability": "fixture", "submission_id": "budget", "prompt": "合成"}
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
