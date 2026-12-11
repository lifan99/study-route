"""Check web consent on chat continuations submitted through the public activity URLs."""

import pytest
from fastapi.testclient import TestClient
from test_chat_web_sources import ROW, spec
from test_chat_web_v2 import set_enabled
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import upload

from study_route.activities.chat_turn import ChatGateway
from study_route.app import create_app


class LocalPlanner:
    enabled = True
    route_id = "local-chat-lineage"

    def __init__(self):
        self.calls = 0

    def stage(self, stage, packet, *, before_send, **kwargs):
        before_send()
        self.calls += 1
        if stage == "plan":
            return {"action": "answer", "source_required": packet["source_required"]}
        return {"text": "合成蓝栏", "citations": []}


@pytest.fixture
def routes(tmp_path):
    planner, queries = LocalPlanner(), []

    def lookup(query):
        queries.append(query)
        return [ROW]

    with TestClient(create_app(tmp_path, research_sources={}), base_url=BASE) as c:
        pid = project(c)
        doc = upload(c, pid, "合成潮汐台铭文为丁香。")
    gate = ChatGateway(
        model=planner,
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({doc["id"]})},
    )
    with TestClient(
        create_app(
            tmp_path,
            runtime_v2=True,
            chat_gateway=gate,
            enabled_activities={"chat"},
            research_sources={"web": lookup},
        ),
        base_url=BASE,
    ) as c:
        yield c, *urls(pid), planner, queries, doc


def native(c, new, **options):
    body = dict(
        capability="chat",
        submission_id="native",
        session_id="private-chat",
        prompt="合成隐私标记青橙",
    )
    tid = c.post(new + "/turns", json=body | options).raise_for_status().json()["turn_id"]
    return observed(c, new + "/turns/" + tid, "completed")


@pytest.mark.parametrize("endpoint", ["/activities", "/runs/activity"])
@pytest.mark.parametrize("remember", [False, True])
def test_public_followup_cannot_send_parent_context_without_web_consent(routes, endpoint, remember):
    c, old, new, planner, queries, _ = routes
    parent = native(c, new, memory=remember)
    calls = planner.calls
    response = c.post(
        old + endpoint,
        json=spec("web", "新合成问题", parent_run_id=parent["turn_id"], tools=["materials", "web"]),
    )
    assert response.status_code == 403
    assert queries == [] and planner.calls == calls
    assert c.get(old + "/runs/activity/receipts/web").status_code == 404


@pytest.mark.parametrize("endpoint", ["/activities", "/runs/activity"])
def test_source_bound_v2_parent_cannot_switch_to_a_web_answer(routes, endpoint):
    c, old, new, planner, queries, _ = routes
    set_enabled(c, True)
    parent = native(c, new, source_required=True)
    calls = planner.calls
    assert parent["reason"] == "missing_evidence"
    response = c.post(
        old + endpoint,
        json=spec(
            "web", "合成来源承接", parent_run_id=parent["turn_id"], tools=["materials", "web"]
        ),
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "本轮来源或会话范围不允许网页检索"
    assert queries == [] and planner.calls == calls


def test_public_followup_cannot_export_selected_editions_with_web_consent(routes):
    c, old, new, planner, queries, doc = routes
    set_enabled(c, True)
    selection = {"material_ids": [doc["id"]], "editions": {doc["id"]: doc["version"]}}
    parent = native(c, new, **selection)
    calls = planner.calls
    assert parent["sources"] == [] and parent["text"] == "合成蓝栏"
    response = c.post(
        old + "/runs/activity",
        json=spec(
            "new-web",
            "查找另一种合成来源",
            parent_run_id=parent["turn_id"],
            tools=["materials", "web"],
            **selection,
        ),
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "本轮来源或会话范围不允许网页检索"
    assert queries == [] and planner.calls == calls
