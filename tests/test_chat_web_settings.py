import pytest
from fastapi.testclient import TestClient

from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.app import create_app


@pytest.mark.parametrize("protocol,fetch", [(2, False), (None, True)])
def test_workspace_web_setting_is_strict_cas_and_persists(tmp_path, protocol, fetch):
    def build(**overrides):
        options = {
            "research_sources": {"web": lambda q: []},
            "runtime_v2": True,
            "chat_tool_protocol": protocol,
            "chat_gateway": ChatGateway(
                model=ChatModelGateway(
                    enabled=True, base_url="http://localhost:1/v1", model="fixed"
                ),
                allowed_projects=frozenset({"opt-in-project"}),
            ),
        } | overrides
        return TestClient(create_app(tmp_path, **options), base_url="http://localhost")

    client = build()
    path = "/api/chat-settings"
    initial = {
        "web_search_enabled": False,
        "web_mode": "off",
        "web_fetch_available": fetch,
        "revision": 0,
        "web_search_configured": True,
        "web_search_available": True,
    }
    assert client.get(path).json() == initial
    for invalid in (
        {"web_search_enabled": "true", "revision": 0},
        {"web_search_enabled": True, "revision": False},
        {"web_search_enabled": True, "revision": 0, "query": "not accepted"},
    ):
        assert client.put(path, json=invalid).status_code == 422
    assert (
        client.put(
            path,
            json={"web_search_enabled": True, "revision": 0},
            headers={"Origin": "https://not-local.example"},
        ).status_code
        == 403
    )
    enabled = initial | {"web_search_enabled": True, "web_mode": "summary", "revision": 1}
    assert client.put(path, json={"web_search_enabled": True, "revision": 0}).json() == enabled
    assert client.put(path, json={"web_search_enabled": True, "revision": 0}).status_code == 409
    assert client.put(path, json={"web_search_enabled": True, "revision": 1}).json() == enabled
    assert build().get(path).json() == enabled
    unavailable = build(research_sources={})
    assert unavailable.get(path).json() == enabled | {
        "web_search_configured": False,
        "web_search_available": False,
    }
    assert (
        unavailable.put(path, json={"web_search_enabled": False, "revision": 1}).json()["revision"]
        == 2
    )
    assert (
        unavailable.put(path, json={"web_search_enabled": True, "revision": 2}).status_code == 403
    )


def test_available_requires_v2_opt_in_and_does_not_probe_provider(tmp_path):
    def unreachable(query):
        raise AssertionError("configuration reads must not call the provider")

    app = create_app(
        tmp_path, runtime_v2=True, chat_gateway=ChatGateway(), research_sources={"web": unreachable}
    )
    client = TestClient(app, base_url="http://localhost")
    assert client.get("/api/chat-settings").json() == {
        "web_search_enabled": False,
        "web_mode": "off",
        "web_fetch_available": False,
        "revision": 0,
        "web_search_configured": True,
        "web_search_available": False,
    }
    assert (
        client.put(
            "/api/chat-settings", json={"web_search_enabled": True, "revision": 0}
        ).status_code
        == 403
    )
    schema = app.openapi()
    assert "Settings" in schema["components"]["schemas"]  # Organizer keeps its existing schema.
    assert "ChatWebSettings" in schema["components"]["schemas"]
    assert "409" in schema["paths"]["/api/chat-settings"]["put"]["responses"]


def test_chat_setting_schema_exposes_only_explicit_modes_or_legacy_boolean(tmp_path):
    schema = create_app(tmp_path, study_v2=True).openapi()
    body = schema["paths"]["/api/chat-settings"]["put"]["requestBody"]
    alternatives = body["content"]["application/json"]["schema"]["anyOf"]
    shapes = [schema["components"]["schemas"][item["$ref"].split("/")[-1]] for item in alternatives]
    assert {frozenset(item["required"]) for item in shapes} == {
        frozenset({"web_search_enabled", "revision"}),
        frozenset({"web_mode", "revision"}),
    }
    assert all(item["additionalProperties"] is False for item in shapes)
