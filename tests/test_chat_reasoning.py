"""Exercise the visible chat option and the actual provider wire payload without paid calls."""

import json

import httpx
import pytest
from chat_activity_client import answer_wait, clarification, continue_after_restart
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import upload

from scripts.verify_chat_turn import fixed_body, fixed_response
from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.app import create_app


def app_for(root, provider=None, projects=(), materials=None):
    gateway = (
        ChatGateway(
            model=provider,
            allowed_projects=frozenset(projects),
            model_materials=materials or {},
        )
        if provider
        else None
    )
    return create_app(
        root,
        runtime_v2=bool(gateway),
        chat_gateway=gateway,
        enabled_activities={"chat"},
        research_sources={},
    )


def submit(api, pid, **options):
    old, _ = urls(pid)
    return api.post(
        old + "/runs/activity",
        json={
            "activity": "chat",
            "request_id": "ask",
            "session_id": "session",
            "prompt": "合成资料怎么说？",
            **options,
        },
    )


def test_reasoning_is_frozen_per_turn_and_reaches_every_provider_request(tmp_path):
    sent = []

    def complete(req):
        body = json.loads(req.content)
        packet = json.loads(body["messages"][1]["content"])
        sent.append(
            (packet.get("stage", "decide"), body.get("thinking"), body.get("reasoning_effort"))
        )
        action = "answer"
        if (
            packet.get("stage", "decide") == "decide"
            and packet["prompt"] != "另开一轮：为什么有影子？"
        ):
            if not clarification(packet):
                action = "clarify"
            elif not packet["searches"]:
                action = "search:月标"
        return fixed_response(fixed_body(packet, action))

    with TestClient(app_for(tmp_path), base_url=BASE) as api:
        pid = project(api)
        doc = upload(api, pid, "月标规程规定，积水时不得启动纸轮。", "月标.txt")
    model = ChatModelGateway(
        enabled=True,
        base_url="https://api.deepseek.com/v1",
        model="deepseek-flash",
        api_key="fixture",
        transport=httpx.MockTransport(complete),
    )
    old, native = urls(pid)
    settings = {"reasoning_effort": "high", "material_ids": [doc["id"]]}
    permitted = {pid: {doc["id"]}}
    with TestClient(app_for(tmp_path, model, [pid], permitted), base_url=BASE) as api:
        caps = api.get(old + "/capabilities").raise_for_status().json()
        chat = next(cap for cap in caps if cap["name"] == "chat")
        assert chat["reasoning_efforts"] == ["off", "low", "high", "max"]
        tid = submit(api, pid, **settings).raise_for_status().json()["run_id"]
        url = native + "/turns/" + tid
        observed(api, url, "waiting_input")
        assert submit(api, pid, **settings).json()["run_id"] == tid
        assert submit(api, pid, **(settings | {"reasoning_effort": "low"})).status_code == 409
    with TestClient(app_for(tmp_path, model, [pid], permitted), base_url=BASE) as api:
        continue_after_restart(api, old, session="session")
        answer_wait(api, old + "/runs/activity/" + tid, "只核对纸轮。").raise_for_status()
        assert observed(api, url, "completed")["sources"]
        assert api.get(old + "/activities/" + tid).json()["reasoning_effort"] == "high"

        next_turn = (
            submit(
                api,
                pid,
                request_id="new-ask",
                prompt="另开一轮：为什么有影子？",
                reasoning_effort="low",
            )
            .raise_for_status()
            .json()["run_id"]
        )
        assert next_turn != tid
        observed(api, native + "/turns/" + next_turn, "completed")
    assert [stage for stage, *_ in sent] == ["decide"] * 3 + ["verify", "decide"]
    assert [(thinking, effort) for _, thinking, effort in sent] == (
        [({"type": "enabled"}, "high")] * 4 + [({"type": "enabled"}, "low")]
    )


@pytest.mark.parametrize(
    ("effort", "wire"),
    [
        (None, (None, None)),
        ("off", ({"type": "disabled"}, None)),
        ("max", ({"type": "enabled"}, "max")),
    ],
)
def test_auto_off_and_max_share_the_same_stage_reservations(tmp_path, effort, wire):
    sent = []

    def complete(req):
        body = json.loads(req.content)
        sent.append((body.get("thinking"), body.get("reasoning_effort"), body["max_tokens"]))
        packet = json.loads(body["messages"][1]["content"])
        return fixed_response(fixed_body(packet, "answer"))

    with TestClient(app_for(tmp_path), base_url=BASE) as api:
        pid = project(api)
    model = ChatModelGateway(
        enabled=True,
        base_url="https://api.deepseek.com/v1",
        model="deepseek-v4-pro",
        api_key="fixture",
        transport=httpx.MockTransport(complete),
    )
    with TestClient(app_for(tmp_path, model, [pid]), base_url=BASE) as api:
        options = {"reasoning_effort": effort} if effort else {}
        tid = submit(api, pid, prompt="什么是惯性？", **options).raise_for_status().json()["run_id"]
        observed(api, urls(pid)[1] + "/turns/" + tid, "completed")
        assert sent == [(*wire, 8000)]

        # The original question needs material. With no selection and no tool
        # support, show the missing input locally instead of awaiting a model.
        missing = (
            submit(api, pid, request_id="read", session_id="other", **options)
            .raise_for_status()
            .json()["run_id"]
        )
        view = observed(api, urls(pid)[1] + "/turns/" + missing, "completed")
        assert view["reason"] == "missing_evidence" and "资料库" in view["text"]
    assert sent == [(*wire, 8000)]


def test_unsupported_route_and_legacy_refuse_an_explicit_level_before_dispatch(tmp_path):
    def unexpected(_):
        pytest.fail("不支持的路线不能发送模型请求")

    with TestClient(app_for(tmp_path), base_url=BASE) as api:
        pid = project(api)
        assert submit(api, pid, reasoning_effort="high").status_code == 403
    local = ChatModelGateway(
        enabled=True,
        base_url="http://127.0.0.1:9000/v1",
        model="deepseek-flash",
        transport=httpx.MockTransport(unexpected),
    )
    with TestClient(app_for(tmp_path, local, [pid]), base_url=BASE) as api:
        old, _ = urls(pid)
        chat = next(cap for cap in api.get(old + "/capabilities").json() if cap["name"] == "chat")
        assert chat.get("reasoning_efforts", []) == []
        assert submit(api, pid, reasoning_effort="high").status_code == 403
        assert submit(api, pid, reasoning_effort="arbitrary").status_code == 422
        assert api.get(old + "/activities").json() == []


def test_launch_opt_in_installs_chat_gateway_only_for_selected_projects(tmp_path, monkeypatch):
    import sys

    import uvicorn

    from study_route import app as entry

    with TestClient(app_for(tmp_path), base_url=BASE) as api:
        selected, other = project(api), project(api)

    def inspect(app, **_):
        with TestClient(app, base_url=BASE) as api:
            for pid, supported in ((selected, True), (other, False)):
                caps = api.get(urls(pid)[0] + "/capabilities").raise_for_status().json()
                chat = next(cap for cap in caps if cap["name"] == "chat")
                assert bool(chat.get("reasoning_efforts")) is supported
            assert submit(api, other, reasoning_effort="high").status_code == 403

    monkeypatch.setenv("STUDYROUTE_CHAT_MODEL_API_KEY", "synthetic")
    monkeypatch.delenv("STUDYROUTE_CHAT_MODEL", raising=False)
    monkeypatch.delenv("STUDYROUTE_CHAT_MODEL_BASE_URL", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path.parent / (tmp_path.name + "-home")))
    monkeypatch.setattr(entry, "default_data_dir", lambda: tmp_path)
    monkeypatch.setattr(uvicorn, "run", inspect)
    monkeypatch.setattr(sys, "argv", ["study-route", "--chat-v2-project", selected])
    entry.main()
