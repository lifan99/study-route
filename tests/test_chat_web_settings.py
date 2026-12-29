from fastapi.testclient import TestClient

from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.app import create_app


def test_workspace_web_setting_is_strict_cas_and_persists(tmp_path):
    fetch = True

    def build(**overrides):
        options = {
            "research_sources": {"web": lambda q: []},
            "runtime_v2": True,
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


def test_summary_only_host_never_reuses_a_previous_public_grant(tmp_path):
    from contextlib import closing

    from study_route.activities import chat_settings
    from study_route.db import connect

    def client(fetch):
        app = create_app(
            tmp_path,
            research_sources={"web": lambda query: []},
            allow_chat_web_fetch=fetch,
            runtime_v2=True,
            chat_gateway=ChatGateway(
                model=ChatModelGateway(
                    enabled=True, base_url="http://localhost:1/v1", model="fixed"
                ),
                all_model_projects=True,
            ),
        )
        return TestClient(app, base_url="http://localhost")

    path = "/api/chat-settings"
    with client(True) as c:
        enabled = c.put(path, json={"web_mode": "public", "revision": 0}).raise_for_status().json()
    with client(False) as c:
        settings = c.get(path).json()
        assert settings["web_search_available"] and not settings["web_fetch_available"]
        with closing(connect(tmp_path)) as db:
            assert not chat_settings.web_grant(db, route="summary-proxy", fetch=False).available
        result = c.put(path, json={"web_mode": "summary", "revision": enabled["revision"]})
        assert result.raise_for_status().json()["web_mode"] == "summary"
        with closing(connect(tmp_path)) as db:
            grant = chat_settings.web_grant(db, route="summary-proxy", fetch=False)
            assert grant.available and grant.mode == "summary" and not grant.fetch
