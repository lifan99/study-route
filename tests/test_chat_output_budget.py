"""Observe output limits on the ordinary chat HTTP path using only synthetic data."""

import json
from contextlib import closing
from decimal import Decimal

import httpx
import pytest
from chat_activity_client import answer_wait
from fastapi.testclient import TestClient
from test_chat_turn_http import submit
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import edition_count, isolated_app, upload

from scripts.verify_chat_turn import AuditTransport, Budget, Case, fixed_body, fixed_response
from scripts.verify_turn_gateway import OFFLINE, local_api
from study_route.activities.chat_turn import ChatGateway
from study_route.activities.turn_tools import TurnGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.db import connect


@pytest.fixture
def scope(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
        return pid, upload(c, pid, "月标规程禁止雨天启动。", "规程.txt")


def gateway(scope, actions, sent, *, truncated=False, verify_tokens=0, **limits):
    """A local provider records only stage and max_tokens from the actual outgoing JSON."""
    pid, doc = scope
    plans = iter(actions)

    def provider(request):
        body = json.loads(request.content)
        packet = json.loads(body["messages"][1]["content"])
        sent.append((packet.get("stage", "decide"), body["max_tokens"]))
        verify = packet.get("stage") == "verify"
        if truncated or (verify and verify_tokens > body["max_tokens"]):
            cap = body["max_tokens"]
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "length", "message": {"content": "{"}}],
                    "usage": {"completion_tokens": cap},
                },
            )
        action = next(plans) if packet.get("stage", "decide") == "decide" else "answer"
        response = fixed_response(fixed_body(packet, action))
        if verify and verify_tokens:
            data = response.json()
            data["usage"] = {
                "prompt_tokens": 10,
                "completion_tokens": verify_tokens,
                "total_tokens": verify_tokens + 10,
            }
            return httpx.Response(200, json=data)
        return response

    model = ChatModelGateway(
        enabled=True, base_url=OFFLINE, model="fixed-chat", transport=httpx.MockTransport(provider)
    )
    gate = ChatGateway(
        model=model,
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({doc["id"]})},
        **limits,
    )
    return gate


def test_chat_reserves_output_for_answer_and_review(tmp_path, scope):
    pid, doc = scope
    sent = []
    gate = gateway(scope, ["clarify", "search:月标", "search:绒舟", "answer"], sent)
    with local_api(tmp_path, chat_gateway=gate) as api:
        tid = submit(api, pid, doc)
        url = urls(pid)[1] + "/turns/" + tid
        observed(api, url, "waiting_input")
        answer_wait(api, urls(pid)[0] + "/runs/activity/" + tid, "雨天启动").raise_for_status()
        assert observed(api, url, "completed")["sources"][0]["version"] == doc["version"]
        assert sent == [("decide", 4000)] * 4 + [("verify", 16000)]
        calls = api.get(url + "/calls").raise_for_status().json()["calls"]
        assert sum(r["max_tokens"] for r in calls) == 32000
        assert gate.turn_output_tokens == 48000
        assert gate.max_model_calls == 8 and gate.max_searches == 2


@pytest.mark.parametrize(
    "cap, needed, success", [(8000, 8001, False), (16000, 8001, True), (16000, 16001, False)]
)
def test_long_verification_respects_frozen_limit_and_records_usage(
    tmp_path, scope, cap, needed, success
):
    pid, doc = scope
    sent = []
    gate = gateway(
        scope, ["search:月标", "answer"], sent, stage_output_tokens=cap, verify_tokens=needed
    )
    with local_api(tmp_path, chat_gateway=gate) as api:
        tid = submit(api, pid, doc)
        url = urls(pid)[1] + "/turns/" + tid
        view = observed(api, url, "completed" if success else "failed")
        assert sent == [("decide", 4000), ("decide", 4000), ("verify", cap)]
        receipts = api.get(url + "/calls").raise_for_status().json()["calls"]
        (check,) = [r for r in receipts if r["step"].startswith("verify.")]
        assert check["max_tokens"] == cap
        assert check["usage"]["completion_tokens"] == min(cap, needed)
        if success:
            assert view["sources"][0]["version"] == doc["version"]
        else:
            assert view["reason"] == "model_output_truncated" and not view["text"]


def test_operator_stage_and_remaining_turn_budget_restrict_chat(tmp_path, scope):
    expected = [("decide", 1100), ("decide", 785), ("verify", 1100)]
    pid, doc = scope
    sent = []
    gate = gateway(
        scope,
        ["search:月标", "answer"],
        sent,
        stage_output_tokens=1100,
        turn_output_tokens=3456,
    )
    with local_api(tmp_path, chat_gateway=gate) as api:
        tid = submit(api, pid, doc)
        assert observed(api, urls(pid)[1] + "/turns/" + tid, "completed")["sources"]
    assert sent == expected


def test_pre_upgrade_chat_without_a_stage_policy_keeps_its_original_caps(tmp_path, scope):
    pid, doc = scope
    sent = []
    old = gateway(scope, ["clarify"], sent, stage_output_tokens=384, turn_output_tokens=6144)
    with local_api(tmp_path, chat_gateway=old) as api:
        tid = submit(api, pid, doc)
        url = urls(pid)[1] + "/turns/" + tid
        wait = observed(api, url, "waiting_input")
    # Recreate the persisted pre-upgrade shape: domain caps 384/768 were implicit,
    # while the gateway stored only its 768 ceiling and the 6144 turn allowance.
    with closing(connect(tmp_path)) as db, db:
        db.execute(
            "UPDATE runtime_chat_context SET context=json_remove(context,'$.stage_output_cap') WHERE turn_id=?",
            (tid,),
        )
        db.execute(
            "UPDATE runtime_gateway_scopes SET limits_json=json_set(limits_json,'$.stage_output_tokens',768) WHERE turn_id=?",
            (tid,),
        )
        db.execute(
            "UPDATE runtime_gateway_scopes SET route_id=? WHERE turn_id=?",
            (old.legacy_library_route, tid),
        )
    upgraded = gateway(scope, ["search:月标", "answer"], sent)
    with local_api(tmp_path, chat_gateway=upgraded) as api:
        state = api.get(url).raise_for_status().json()
        assert state["reason"] == "capability_changed" and state["allowed_actions"] == ["cancel"]
        assert (
            api.post(
                url + "/commands",
                json=dict(
                    action="answer",
                    answer="合成条件",
                    wait_id=wait["wait_id"],
                    expected_revision=wait["revision"],
                    command_id="after-upgrade",
                ),
            ).status_code
            == 409
        )
        assert api.get(url + "/calls").json()["calls"][0]["max_tokens"] == 384
    assert sent == [("decide", 384)]
    assert (TurnGateway().stage_output_tokens, TurnGateway().turn_output_tokens) == (768, 1024)


def test_truncated_chat_plan_preserves_usage_and_cannot_publish(tmp_path, scope):
    plan_cap = 4000
    pid, doc = scope
    sent = []
    with local_api(tmp_path, chat_gateway=gateway(scope, [], sent, truncated=True)) as api:
        tid = submit(api, pid, doc)
        url = urls(pid)[1] + "/turns/" + tid
        view = observed(api, url, "failed")
        assert view["reason"] == "model_output_truncated" and not view["text"]
        assert edition_count(tmp_path, tid) == 0
        assert sent == [("decide", plan_cap)]
        (receipt,) = api.get(url + "/calls").json()["calls"]
        assert receipt["usage"]["completion_tokens"] == receipt["max_tokens"] == plan_cap


def test_native_chat_rejects_foreign_selection_before_dispatch(tmp_path, scope):
    pid, doc = scope
    sent = []
    with local_api(tmp_path, chat_gateway=gateway(scope, [], sent)) as api:
        other = project(api)
        foreign = upload(api, other, "合成外项目文本。", "外项目.txt")
        denied = api.post(
            urls(pid)[1] + "/turns",
            json={
                "capability": "chat",
                "submission_id": "outside",
                "prompt": "合成选材",
                "material_ids": [foreign["id"]],
                "editions": {foreign["id"]: foreign["version"]},
            },
        )
        assert denied.status_code == 409 and sent == []
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM runtime_turns").fetchone()[0] == 0


def test_acceptance_uses_remaining_output_for_repair_and_checks_the_wire():
    from scripts.verify_chat_turn import stage_output_caps

    steps = [dict(step=f"plan.{i}", attempts=1, max_tokens=4000) for i in range(5)]
    steps += [
        dict(step="verify.plan.4", attempts=1, max_tokens=16000),
        dict(step="verify.plan.4.repair", attempts=1, max_tokens=12000),
    ]
    records = [
        dict(
            stage="verify" if s["step"].startswith("verify.") else "decide",
            output_cap=s["max_tokens"],
        )
        for s in steps
    ]
    assert stage_output_caps(records, steps)
    for wrong in (8000, 12001, 16000):
        changed = [*records[:-1], dict(stage="verify", output_cap=wrong)]
        assert not stage_output_caps(changed, steps)
        assert not stage_output_caps(changed, [*steps[:-1], dict(steps[-1], max_tokens=wrong)])
    assert not stage_output_caps(records[:-1], steps)
    plain = [dict(stage="decide", output_cap=8000)]
    assert stage_output_caps(plain, [dict(step="answer.0", attempts=1, max_tokens=8000)])
    assert not stage_output_caps(plain, [dict(step="plan.0", attempts=1, max_tokens=8000)])


def test_chat_acceptance_transport_accepts_8000_and_blocks_excess():
    wire = AuditTransport(False, Budget(1, Decimal(0), Decimal(0), Decimal(0)))
    case = Case(id="cap", prompt="合成", searches=0)
    wire.begin(case, {})
    messages = [
        {"role": "system", "content": "合成"},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "tool_protocol": 4,
                    "prompt": case.prompt,
                    "source_required": False,
                    "passages": [],
                }
            ),
        },
    ]

    def send(cap):
        return wire.handle_request(
            httpx.Request(
                "POST",
                OFFLINE + "/chat/completions",
                json={"max_tokens": cap, "messages": messages},
            )
        )

    with pytest.raises(httpx.RequestError):
        send(8001)
    assert wire.budget.forwarded == 0
    assert send(8000).status_code == 200
    with pytest.raises(httpx.RequestError):
        send(8000)
    assert wire.budget.forwarded == 1
