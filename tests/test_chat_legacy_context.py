"""Use both HTTP engines to check cross-engine chat continuation with bounded local fixtures."""

import pytest
from fastapi.testclient import TestClient
from test_chat_web_sources import ROW, Author, finish, spec
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import upload

from zhibu.activities.chat_turn import ChatGateway
from zhibu.app import create_app


class LocalPlanner:
    enabled = True
    route_id = "local-chat-lineage"

    def stage(self, stage, packet, *, before_send, **kwargs):
        before_send()
        if stage == "plan":
            return {"action": "answer", "source_required": packet["source_required"]}
        return {"text": "合成蓝栏", "citations": []}


class LocalAuthor(Author):
    def __init__(self):
        super().__init__()
        self.history = []

    def compose(self, *, context, **kwargs):
        self.history.extend(context.get("history", []))
        return super().compose(context=context, **kwargs)


@pytest.fixture
def routes(tmp_path, request):
    author, queries = LocalAuthor(), []

    def lookup(query):
        queries.append(query)
        return [ROW]

    with TestClient(
        create_app(tmp_path, model=author, research_sources={"web": lookup}), base_url=BASE
    ) as c:
        pid = project(c)
        doc = upload(c, pid, "合成潮汐台铭文为丁香。")
        if getattr(request, "param", False):
            finish(c, urls(pid)[0], spec("web", "合成网页问题", tools=["materials", "web"]))
    gate = ChatGateway(
        model=LocalPlanner(),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({doc["id"]})},
    )
    with TestClient(
        create_app(
            tmp_path,
            model=author,
            runtime_v2=True,
            chat_gateway=gate,
            enabled_activities={"chat"},
            research_sources={"web": lookup},
        ),
        base_url=BASE,
    ) as c:
        yield c, *urls(pid), author, queries, doc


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
def test_v2_parent_cannot_start_legacy_web_or_export_transcript(routes, endpoint, remember):
    c, old, new, author, queries, _ = routes
    parent = native(c, new, memory=remember)
    response = c.post(
        old + endpoint,
        json=spec("web", "新合成问题", parent_run_id=parent["turn_id"], tools=["materials", "web"]),
    )
    assert response.status_code == 403
    assert queries == [] and author.history == []


@pytest.mark.parametrize("endpoint", ["/activities", "/runs/activity"])
def test_source_bound_v2_parent_cannot_switch_to_a_web_answer(routes, endpoint):
    c, old, new, _, queries, _ = routes
    parent = native(c, new, source_required=True)
    assert parent["reason"] == "missing_evidence"
    response = c.post(
        old + endpoint,
        json=spec(
            "web", "合成来源承接", parent_run_id=parent["turn_id"], tools=["materials", "web"]
        ),
    )
    assert response.status_code == 409 and queries == []


def test_v1_cannot_export_selected_editions_under_its_own_model_grant(routes):
    c, old, new, _, queries, doc = routes
    selection = {"material_ids": [doc["id"]], "editions": {doc["id"]: doc["version"]}}
    parent = native(c, new, **selection)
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
    assert response.status_code == 409 and queries == []


@pytest.mark.parametrize("routes", [True], indirect=True)
def test_v1_web_parent_can_switch_off_web_after_v2_rollout(routes):
    c, old, new, author, queries, _ = routes
    tid = c.get(old + "/runs/activity/receipts/web").raise_for_status().json()["run_id"]
    second_spec = spec("local", "合成后续问题", parent_run_id=tid)
    _, second = finish(c, old, second_spec)
    assert c.get(new + "/runs/activity/" + second["id"]).json()["engine_version"] == 1
    assert queries == ["合成网页问题"] and any(
        p["prompt"] == "合成网页问题" for p in author.history
    )
    assert c.post(old + "/runs/activity", json=second_spec).json()["run_id"] == second["id"]
