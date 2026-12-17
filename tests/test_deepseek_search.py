"""DeepSeek Search uses the public-search contract. No requests leave the test process."""

import json

import httpx
import pytest

from study_route.activities import chat_web, research
from study_route.runtime.gateway import Failure

KEY_NAME = "STUDYROUTE_DEEPSEEK_SEARCH_API_KEY"
KEY = "synthetic-search-credential"
QUERY = "SQLite WAL"
URL = "https://www.sqlite.org/wal.html"


def test_explicit_provider_and_distinct_consent_route(monkeypatch):
    monkeypatch.delenv(KEY_NAME, raising=False)
    monkeypatch.delenv("STUDYROUTE_SEARXNG_URL", raising=False)
    monkeypatch.setenv("STUDYROUTE_CHAT_MODEL_API_KEY", KEY)
    assert "web" not in research.configured_sources()
    monkeypatch.setenv(KEY_NAME, KEY)
    provider = research.configured_sources()["web"]
    assert isinstance(provider, research.DeepSeekSearch)
    assert KEY not in repr(provider)
    assert chat_web.route(provider) == "deepseek:tools/search:v1"
    assert KEY not in chat_web.route(provider)
    monkeypatch.setenv("STUDYROUTE_SEARXNG_URL", "https://search.example")
    with pytest.raises(ValueError) as error:
        research.configured_sources()
    assert KEY not in str(error.value)
    monkeypatch.delenv(KEY_NAME)
    assert chat_web.route(research.configured_sources()["web"]) != chat_web.route(provider)


def test_search_request_summary_and_safe_sources():
    seen = []

    def search(request):
        seen.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://api.deepseek.com/v1/tools/search"
        assert request.headers["authorization"] == "Bearer " + KEY
        assert json.loads(request.content) == {"query": QUERY, "count": 5, "need_content": False}
        row = dict(title="WAL", url=URL, summary="long text", snippet="short", content="body")
        return httpx.Response(
            200,
            json={
                "results": [
                    row,
                    row,
                    row | dict(url="file:///etc/hosts"),
                    row | dict(url=URL + "#read", summary=" ", snippet="short only"),
                    row | dict(summary=None, snippet=None),
                    None,
                ]
            },
        )

    provider = research.DeepSeekSearch(KEY, transport=httpx.MockTransport(search))
    receipt = chat_web.lookup(provider, QUERY)
    assert len(seen) == 1
    assert receipt["status"] == "found"
    assert [r["text"] for r in receipt["hits"]] == ["long text", "short only"]
    assert all(r["url"].startswith(URL) for r in receipt["hits"])
    assert KEY not in repr(receipt) and "body" not in repr(receipt)


@pytest.mark.parametrize(
    "response,expected",
    [
        (httpx.Response(200, json={"results": []}), "empty"),
        (httpx.Response(200, json={"results": {}}), "unavailable"),
        (httpx.Response(200, json={"results": [None]}), "unavailable"),
        (httpx.Response(200, text="[" * 3000), "unavailable"),
        (httpx.Response(200, text="invalid payload"), "unavailable"),
        (httpx.Response(200, content=b"x" * 1_500_001), "unavailable"),
        (httpx.Response(401, text=KEY), "unavailable"),
        (httpx.Response(429, text=KEY), "unavailable"),
        (httpx.Response(307, headers={"Location": "https://other.example"}), "unavailable"),
    ],
)
def test_unusable_results_do_not_retry_or_leak(response, expected):
    seen = []

    def search(request):
        seen.append(request)
        return response

    provider = research.DeepSeekSearch(KEY, transport=httpx.MockTransport(search))
    assert chat_web.lookup(provider, QUERY) == {"status": expected, "hits": []}
    assert len(seen) == 1


def test_search_timeout_is_not_replayed():
    seen = []

    def timeout(request):
        seen.append(request)
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(Failure, match="external_result_unknown"):
        chat_web.lookup(research.DeepSeekSearch(KEY, transport=httpx.MockTransport(timeout)), QUERY)
    assert len(seen) == 1


def test_deepseek_through_chat_requires_consent_and_publishes_source(tmp_path):
    from chat_activity_client import chat_client, prepare_chat
    from test_chat_tool_planning import ModelScript, set_web
    from test_chat_web_sources import LINK, QUOTE, TITLE, plan_web, web_result

    sent = []

    def reply(request):
        sent.append(json.loads(request.content)["query"])
        return httpx.Response(200, json={"results": [dict(title=TITLE, url=LINK, summary=QUOTE)]})

    base, _ = prepare_chat(tmp_path)
    script = ModelScript(plan_web)
    provider = research.DeepSeekSearch(KEY, transport=httpx.MockTransport(reply))
    with chat_client(tmp_path, base, script=script, web=provider) as c:
        settings = c.get("/api/chat-settings").raise_for_status().json()
        assert settings["web_search_available"] and settings["web_mode"] == "off"
        assert not sent
        set_web(c, True)
        out = web_result(c, base)
        assert sent == ["North Quay"]
        assert out["kind"] == "answer"
        assert [source["url"] for source in out["external_sources"]] == [LINK]
        assert KEY not in repr((script.packets, out, settings))
