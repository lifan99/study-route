"""Web evidence as seen through the public activity API and the current chat tool."""

import hashlib
import json

import pytest
from chat_activity_client import chat_client, prepare_chat
from test_activity_runs import observed, submit
from test_chat_tool_planning import ModelScript, set_web

from study_route.activities import research

TITLE = "North quay hours"
LINK = "https://example.org/north"
QUOTE = "The north quay opens at noon."
PROMPT = "Please check the public opening hours for North Quay."
ROW = {"title": TITLE, "url": LINK, "text": QUOTE}


def spec(key, prompt, **changes):
    return {
        "activity": "chat",
        "session_id": "private-chat",
        "request_id": key,
        "prompt": prompt,
        **changes,
    }


def plan_web(packet, script):
    if packet["tool_results"]:
        return None
    return {"tool": "search_web_summaries", "arguments": {"query": "North Quay"}}


def web_result(client, url, *, key="lookup"):
    run = submit(client, url, spec(key, PROMPT, tools=["web"]))
    observed(client, run, "completed")
    return (
        client.get(run.replace("/runs/activity/", "/activities/"))
        .raise_for_status()
        .json()["output"]
    )


@pytest.mark.parametrize("payload", [b"null", b"[]", None])
def test_configured_search_response_through_public_chat(tmp_path, monkeypatch, payload):
    url, _ = prepare_chat(tmp_path)
    rows = [
        None,
        {"title": None, "url": LINK, "content": QUOTE},
        {"title": "broken", "url": "https://[", "content": "bad"},
        {"title": TITLE, "url": LINK, "content": QUOTE},
    ]
    calls = []

    def fetch(endpoint, params, *, method):
        calls.append((method, params["q"]))
        return payload if payload is not None else json.dumps({"results": rows}).encode()

    monkeypatch.setattr(research, "_fetch", fetch)
    with chat_client(
        tmp_path, url, script=ModelScript(plan_web), web=research.Searxng("http://localhost:8888")
    ) as c:
        set_web(c, True)
        out = web_result(c, url)
        assert calls == [("POST", "North Quay")]
        if payload is None:
            assert out["kind"] == "answer" and [r["url"] for r in out["external_sources"]] == [LINK]
        else:
            assert out["kind"] == "insufficient_evidence" and "暂不可用" in out["text"]
            assert not out.get("external_sources")


@pytest.mark.parametrize("fault", ["blank_excerpt", "bad_port"])
def test_unusable_search_results_leave_all_five_slots_for_valid_hits(tmp_path, fault):
    url, _ = prepare_chat(tmp_path)
    invalid = [
        ROW | {"url": f"https://example.org/{i}", "text": " " * 1650 + QUOTE}
        if fault == "blank_excerpt"
        else ROW | {"url": f"https://example.org:99999/{i}"}
        for i in range(5)
    ]
    body = QUOTE + " Other visible words." * 90
    rows = [*invalid, ROW | {"text": body}]
    script = ModelScript(
        plan_web,
        answer=lambda p: {
            "text": QUOTE,
            "citations": [
                {"web_id": p["tool_results"][0]["data"]["hits"][0]["id"], "quote": QUOTE}
            ],
        },
    )
    with chat_client(tmp_path, url, script=script, web=lambda q: rows) as c:
        set_web(c, True)
        out = web_result(c, url)
        (hit,) = script.packets[1]["tool_results"][0]["data"]["hits"]
        (ref,) = out["external_sources"]
        assert hit["text"] == body[:1200].strip()
        assert ref["url"] == LINK and ref["quote"] == QUOTE
        assert ref["version"] == hashlib.sha256(hit["text"].encode()).hexdigest()


@pytest.mark.parametrize("fault", ["hidden", "uncited", "meaning"])
def test_unverified_web_text_is_never_published(tmp_path, fault):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(
        plan_web,
        answer=lambda p: {
            "text": QUOTE,
            "citations": []
            if fault == "uncited"
            else [{"web_id": p["tool_results"][0]["data"]["hits"][0]["id"], "quote": QUOTE}],
        },
        verify=lambda _: {
            "answers_question": True,
            "checks": [{"claim": 0, "verdict": "unrelated", "sources": [0]}],
        },
    )
    body = "X" * 1250 + QUOTE if fault == "hidden" else QUOTE
    with chat_client(tmp_path, url, script=script, web=lambda _: [ROW | {"text": body}]) as c:
        set_web(c, True)
        out = web_result(c, url)
        assert out["kind"] == "insufficient_evidence" and QUOTE not in out["text"]
        assert not out.get("external_sources") and not out["sources"]
        assert ("verify" in script.stages) == (fault == "meaning")


def test_same_completed_receipt_replays_after_web_provider_is_removed(tmp_path):
    url, _ = prepare_chat(tmp_path)
    script, queries = ModelScript(plan_web), []
    body = spec("sent", PROMPT, tools=["web"])
    with chat_client(tmp_path, url, script=script, web=lambda q: queries.append(q) or [ROW]) as c:
        set_web(c, True)
        run = submit(c, url, body)
        done = observed(c, run, "completed")
    with chat_client(tmp_path, url, script=script) as c:
        assert c.get(run).raise_for_status().json() == done
        assert submit(c, url, body) == run
        assert c.post(url + "/runs/activity", json=body | {"prompt": "changed"}).status_code == 409
        assert c.post(url + "/runs/activity", json=body | {"request_id": "new"}).status_code == 403
        assert queries == ["North Quay"] and script.stages == ["decide", "decide", "verify"]


def test_chat_rejects_unconfigured_web_and_ungranted_papers(tmp_path):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(plan_web)
    with chat_client(tmp_path, url, script=script) as c:
        for tool in ("web", "papers"):
            assert (
                c.post(
                    url + "/runs/activity", json=spec("denied", PROMPT, tools=[tool])
                ).status_code
                == 403
            )
        assert not script.stages


def test_pinned_passage_cannot_dispatch_web_search(tmp_path):
    url, quiz = prepare_chat(tmp_path)
    (mid,) = quiz["material_ids"]
    queries = []
    with chat_client(tmp_path, url, [mid], script=ModelScript(plan_web), web=queries.append) as c:
        set_web(c, True)
        version = c.get(url + "/materials").json()[0]["version"]
        block = c.get(f"{url}/materials/{mid}/versions/{version}/units/1").json()["blocks"][0]
        source = {"material_id": mid, "version": version, "unit": 1, "passage_id": block["id"]}
        response = c.post(
            url + "/activities",
            json=spec(
                "selection", PROMPT, material_ids=[mid], source=source, tools=["materials", "web"]
            ),
        )
        assert response.status_code == 403 and not queries
