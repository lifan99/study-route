"""Public activity API and durable evidence for opt-in ordinary chat web search."""

import hashlib

import pytest
from fastapi.testclient import TestClient
from test_activity_runs import observed, submit
from test_app import project

from zhibu.app import create_app

TITLE = "North quay hours"
LINK = "https://example.org/north"
QUOTE = "The north quay opens at noon."
PROMPT = "When does the north quay open?"
ROW = {"title": TITLE, "url": LINK, "text": QUOTE}


class Author:
    def __init__(self, error=None):
        self.error = error
        self.phases = []

    def compose(self, *, context, **kwargs):
        self.phases.append(context["phase"])
        if context["phase"] == "verify_support":
            return {
                "answers_question": True,
                "checks": [
                    {
                        "claim": 0,
                        "verdict": "unrelated" if self.error == "meaning" else "supported",
                        "sources": [0],
                    }
                ],
            }
        if not context.get("external"):
            return {"text": "Private earlier answer.", "sources": []}
        cited = context["external"][0]
        return {
            "text": QUOTE,
            "sources": []
            if self.error == "uncited"
            else [
                {
                    "passage_id": "other" if self.error == "id" else cited["id"],
                    "quote": "Not on the page" if self.error == "quote" else QUOTE,
                }
            ],
        }


def client_for(tmp_path, model, providers):
    return TestClient(
        create_app(tmp_path, model, research_sources=providers), base_url="http://localhost"
    )


def spec(key, prompt, **changes):
    return {
        "activity": "chat",
        "session_id": "private-chat",
        "request_id": key,
        "prompt": prompt,
        **changes,
    }


def finish(client, url, request):
    endpoint = submit(client, url, request)
    observed(client, endpoint, "completed")
    detail = endpoint.replace("/runs/activity/", "/activities/")
    return detail, client.get(detail).raise_for_status().json()


def test_follow_up_search_sends_only_this_prompt_and_persists_checked_external_quote(tmp_path):
    queries = []

    def lookup(query):
        queries.append(query)
        return [
            ROW,
            {"title": "Other quay", "url": "https://example.org/other", "text": "Unrelated."},
        ]

    with client_for(tmp_path, Author(), {"web": lookup}) as client:
        url = "/api/projects/" + project(client)
        _, previous = finish(client, url, spec("old", "Private earlier prompt."))
        assert not queries
        request = spec("on", PROMPT, parent_run_id=previous["id"], tools=["materials", "web"])
        detail, run = finish(client, url, request)
        expected = {
            "provider": "web",
            "title": TITLE,
            "url": LINK,
            "quote": QUOTE,
            "version": hashlib.sha256(QUOTE.encode()).hexdigest(),
        }
        result = run["output"]
        assert result["text"] == QUOTE and result["sources"] == []
        assert [{k: r[k] for k in expected} for r in result["external_sources"]] == [expected]
        assert finish(client, url, request)[0] == detail
        assert (
            client.post(url + "/runs/activity", json=request | {"tools": ["materials"]}).status_code
            == 409
        )
        _, private = finish(client, url, spec("off", "Stay offline.", parent_run_id=run["id"]))
        assert not private["output"].get("external_sources") and queries == [PROMPT]
    with client_for(tmp_path, Author(), {}) as reopened:
        assert reopened.get(detail).raise_for_status().json()["output"] == result


@pytest.mark.parametrize("mode", ["timeout", "empty", "id", "quote", "meaning", "uncited"])
def test_missing_unavailable_or_unverified_web_evidence_is_a_visible_gap(tmp_path, mode):
    def lookup(query):
        if mode == "timeout":
            raise TimeoutError()
        return [] if mode == "empty" else [ROW]

    author = Author(mode)
    with client_for(tmp_path, author, {"web": lookup}) as client:
        url = "/api/projects/" + project(client)
        _, run = finish(client, url, spec("gap", PROMPT, tools=["web"]))
        out = run["output"]
        assert out["kind"] == "insufficient_evidence" and "网页" in out["text"]
        assert out["external_sources"] == out["sources"] == []
        assert QUOTE not in out["text"]
        if mode in {"timeout", "empty"}:
            assert not author.phases


def test_chat_rejects_unconfigured_web_and_ungranted_papers(tmp_path):
    def unexpected(query):
        pytest.fail("unrequested provider was called")

    with client_for(tmp_path, Author(), {"papers": unexpected}) as client:
        url = "/api/projects/" + project(client)
        for tool in ("web", "papers"):
            response = client.post(
                url + "/runs/activity", json=spec("denied", PROMPT, tools=[tool])
            )
            assert response.status_code == 403, response.text


@pytest.mark.parametrize("mismatch", [False, True])
def test_mixed_sources_keep_each_quote_in_its_own_namespace(tmp_path, mismatch):
    local_fact = "North quay cargo has a private blue stamp."
    public_question = "What are the north quay opening time and the cargo stamp?"
    queries = []

    def lookup(query):
        queries.append(query)
        return [ROW]

    class MixedAuthor:
        def compose(self, *, context, **kwargs):
            if context["phase"] == "verify_support":
                assert [s["quote"] for s in context["sources"]] == [local_fact, QUOTE]
                return {
                    "answers_question": True,
                    "checks": [
                        {"claim": 0, "verdict": "supported", "sources": [0]},
                        {"claim": 1, "verdict": "supported", "sources": [1]},
                    ],
                }
            return {
                "text": local_fact + " " + QUOTE,
                "sources": [
                    {
                        "passage_id": context["passages"][0]["id"],
                        "quote": QUOTE if mismatch else local_fact,
                    },
                    {"passage_id": context["external"][0]["id"], "quote": QUOTE},
                ],
            }

    with client_for(tmp_path, MixedAuthor(), {"web": lookup}) as client:
        url = "/api/projects/" + project(client)
        mat = client.post(url + "/materials", files={"file": ("quay.txt", local_fact.encode())})
        material = mat.raise_for_status().json()
        _, run = finish(
            client,
            url,
            spec(
                "mixed", public_question, tools=["materials", "web"], material_ids=[material["id"]]
            ),
        )
        assert queries == [public_question]
        out = run["output"]
        if mismatch:
            assert out["kind"] == "insufficient_evidence"
            assert out["sources"] == out["external_sources"] == []
        else:
            [local] = out["sources"]
            [external] = out["external_sources"]
            assert (local["material_id"], local["quote"]) == (material["id"], local_fact)
            assert (external["url"], external["quote"]) == (LINK, QUOTE)


def test_quote_outside_visible_web_excerpt_cannot_support_an_answer(tmp_path):
    # The stored snippet is larger than the excerpt passed to this author.
    with client_for(
        tmp_path, Author(), {"web": lambda q: [ROW | {"text": "x" * 1650 + QUOTE}]}
    ) as client:
        url = "/api/projects/" + project(client)
        _, run = finish(client, url, spec("invisible", PROMPT, tools=["web"]))
        assert run["output"]["kind"] == "insufficient_evidence"
        assert not run["output"]["external_sources"]


def test_bad_search_records_do_not_discard_a_valid_configured_searxng_result(tmp_path, monkeypatch):
    import json

    from zhibu.activities import research

    monkeypatch.setenv("ZHIBU_SEARXNG_URL", "http://127.0.0.1:8888")
    rows = [
        None,
        {"title": None, "url": LINK, "content": QUOTE},
        {"title": "broken", "url": "https://[", "content": "bad"},
        {"title": TITLE, "url": LINK, "content": QUOTE},
    ]
    monkeypatch.setattr(
        research, "_fetch", lambda url, params: json.dumps({"results": rows}).encode()
    )
    with client_for(tmp_path, Author(), research.configured_sources()) as client:
        url = "/api/projects/" + project(client)
        _, run = finish(client, url, spec("mixed-provider", PROMPT, tools=["web"]))
        assert run["output"]["kind"] == "answer"
        assert [r["url"] for r in run["output"]["external_sources"]] == [LINK]


def test_pinned_passage_cannot_dispatch_web_search(tmp_path):
    from test_quiz_workflow import setup_quiz

    calls = []
    with client_for(tmp_path, Author(), {"web": lambda q: calls.append(q) or [ROW]}) as client:
        url, _ = setup_quiz(client)
        [material] = client.get(url + "/materials").json()
        mid, version = material["id"], material["version"]
        unit = client.get(f"{url}/materials/{mid}/versions/{version}/units/1").json()
        pointer = {
            "material_id": mid,
            "version": version,
            "unit": 1,
            "passage_id": unit["blocks"][0]["id"],
        }
        reply = client.post(
            url + "/activities",
            json=spec(
                "selection", PROMPT, material_ids=[mid], source=pointer, tools=["materials", "web"]
            ),
        )
        assert reply.status_code == 403 and not calls


def test_same_completed_receipt_replays_after_web_provider_is_removed(tmp_path):
    calls = []
    request = spec("old", PROMPT, tools=["web"])
    queued = spec("queued", PROMPT, tools=["web"])
    with client_for(tmp_path, Author(), {"web": lambda q: calls.append(q) or [ROW]}) as client:
        url = "/api/projects/" + project(client)
        _, run = finish(client, url, request)
        client.post(url + "/activities", json=queued).raise_for_status()
    with client_for(tmp_path, Author(), {}) as client:
        assert submit(client, url, request).endswith("/" + run["id"])
        assert (
            client.post(url + "/runs/activity", json=request | {"prompt": "changed"}).status_code
            == 409
        )
        for original in (queued, request | {"request_id": "new"}):
            assert client.post(url + "/runs/activity", json=original).status_code == 403
        assert calls == [PROMPT]


def test_clarification_resumes_the_saved_search_without_a_second_disclosure(tmp_path):
    calls = []

    class Clarifying(Author):
        def compose(self, *, context, **kwargs):
            if context["phase"] != "verify_support" and not context["clarifications"]:
                return {"kind": "clarification"}
            return super().compose(context=context, **kwargs)

    providers = {"web": lambda q: calls.append(q) or [ROW]}
    with client_for(tmp_path, Clarifying(), providers) as client:
        url = "/api/projects/" + project(client)
        endpoint = submit(client, url, spec("clarify", PROMPT, tools=["web"]))
        detail = endpoint.replace("/runs/activity/", "/activities/")
        waiting = observed(client, endpoint, "waiting")
        assert LINK not in str(client.get(detail).json()) and QUOTE not in str(waiting)
    with client_for(tmp_path, Clarifying(), providers) as client:
        client.post(
            endpoint + "/answer", json={"after": waiting["last_seq"], "answer": "private reply"}
        ).raise_for_status()
        observed(client, endpoint, "completed")
        assert client.get(detail).json()["output"]["external_sources"][0]["quote"] == QUOTE
        assert calls == [PROMPT]


@pytest.mark.parametrize("mode", ["off", "empty", "timeout", "unused_hit", "invalid_local"])
def test_verified_local_answer_survives_a_web_gap(tmp_path, mode):
    from test_quiz_workflow import TEXT, setup_quiz

    calls = []

    def lookup(query):
        calls.append(query)
        if mode == "timeout":
            raise TimeoutError()
        return [ROW] if mode == "unused_hit" else []

    class LocalAnswer:
        def compose(self, *, context, **kwargs):
            if context["phase"] == "verify_support":
                return {
                    "answers_question": True,
                    "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
                }
            return {
                "text": TEXT,
                "sources": [
                    {
                        "passage_id": context["passages"][0]["id"],
                        "quote": "unseen quote" if mode == "invalid_local" else TEXT,
                    }
                ],
            }

    with client_for(tmp_path, LocalAnswer(), {"web": lookup}) as client:
        url, quiz = setup_quiz(client)
        tools = ["materials"] if mode == "off" else ["materials", "web"]
        _, run = finish(
            client, url, spec("index", "index", tools=tools, material_ids=quiz["material_ids"])
        )
        out = run["output"]
        assert calls == ([] if mode == "off" else ["index"])
        assert not out.get("external_sources")
        if mode == "invalid_local":
            assert out["kind"] == "insufficient_evidence" and not out["sources"]
        else:
            assert out["kind"] == "answer" and out["sources"][0]["quote"] == TEXT
            assert bool(out.get("web_notice")) == (mode != "off")


@pytest.mark.parametrize("payload", [b"null", b"[]"])
def test_non_object_searxng_response_returns_a_provider_gap(tmp_path, monkeypatch, payload):
    from zhibu.activities import research

    monkeypatch.setenv("ZHIBU_SEARXNG_URL", "http://127.0.0.1:8888")
    monkeypatch.setattr(research, "_fetch", lambda url, params: payload)
    with client_for(tmp_path, Author(), research.configured_sources()) as client:
        url = "/api/projects/" + project(client)
        _, run = finish(client, url, spec("bad-root", PROMPT, tools=["web"]))
        out = run["output"]
        assert out["kind"] == "insufficient_evidence" and "暂不可用" in out["text"]
        assert out["external_sources"] == []


@pytest.mark.parametrize("fault", ["blank_excerpt", "bad_port"])
def test_unusable_search_results_leave_all_five_slots_for_valid_hits(tmp_path, fault):
    invalid = [
        {
            "title": f"Unusable {i}",
            "url": f"https://example.org/{i}"
            if fault == "blank_excerpt"
            else f"https://example.org:99999/{i}",
            "text": " " * 2000 + QUOTE if fault == "blank_excerpt" else QUOTE,
        }
        for i in range(5)
    ]
    with client_for(tmp_path, Author(), {"web": lambda q: [*invalid, ROW]}) as client:
        url = "/api/projects/" + project(client)
        _, run = finish(client, url, spec("valid-result", PROMPT, tools=["web"]))
        assert run["output"]["kind"] == "answer"
        assert [ref["url"] for ref in run["output"]["external_sources"]] == [LINK]


def test_chat_limits_the_five_hit_budget_to_visible_text_and_hashes_what_the_author_saw(tmp_path):
    hidden = [
        {
            "title": f"Outside view {i}",
            "url": f"https://example.org/hidden-{i}",
            "text": " " * 1650 + "This hidden sentence cannot support the displayed answer.",
        }
        for i in range(5)
    ]
    body = QUOTE + " The rest of the frozen text." * 80
    valid = ROW | {"text": body}
    with client_for(tmp_path, Author(), {"web": lambda q: [*hidden, valid]}) as client:
        url = "/api/projects/" + project(client)
        _, run = finish(client, url, spec("visible-slot", PROMPT, tools=["web"]))
        assert run["output"]["kind"] == "answer"
        [ref] = run["output"]["external_sources"]
        assert (ref["url"], ref["quote"]) == (LINK, QUOTE)
        assert ref["version"] == hashlib.sha256(body[:1600].encode()).hexdigest()


@pytest.mark.parametrize("offline", [True, False])
def test_no_local_answer_distinguishes_web_failure_from_normal_empty_results(tmp_path, offline):
    from test_quiz_workflow import setup_quiz

    class Insufficient:
        def compose(self, **kwargs):
            return {"kind": "insufficient_evidence"}

    def lookup(query):
        if offline:
            raise TimeoutError("test timeout")
        return []

    with client_for(tmp_path, Insufficient(), {"web": lookup}) as client:
        url, quiz = setup_quiz(client)
        _, run = finish(
            client,
            url,
            spec("both-gap", PROMPT, tools=["materials", "web"], material_ids=quiz["material_ids"]),
        )
        out = run["output"]
        assert (
            out["kind"] == "insufficient_evidence"
            and out["sources"] == out["external_sources"] == []
        )
        assert "材料" in out["text"] and "依据" in out["text"] and "网页" in out["text"]
        assert ("暂不可用" in out["text"]) == offline
        if not offline:
            assert "没有可引用结果" in out["text"]
