import hashlib
import json
from contextlib import closing
from threading import Event

import httpx
import pytest
from chat_activity_client import continue_after_restart
from fastapi.testclient import TestClient
from test_chat_tool_planning import scripted_model
from test_chat_web_sources import spec
from test_runtime_kernel import observed, project
from test_turn_gateway_http import upload

from study_route.activities.chat_turn import ChatGateway
from study_route.app import create_app
from study_route.db import connect

PROMPT = "请帮我查：SQLite 最新稳定版。"
QUERY = "SQLite 最新稳定版"
QUOTE = "SQLite 9 is the latest stable release."
HIT = {
    "title": "SQLite releases",
    "url": "https://sqlite.org/wiki.php?id=releases#stable",
    "text": QUOTE,
}


class Planner:
    """Model calls run through the native HTTP gateway, including its pre-send fence."""

    def __init__(self, query=QUERY, *, action="web", quote=QUOTE):
        self.query, self.action, self.quote = query, action, quote
        self.packets = []
        self.requests = []
        self.gateway = scripted_model(self)

    def __getattr__(self, key):
        return getattr(self.gateway, key)

    def decide(self, packet, **kwargs):
        return self.gateway.decide(packet, **kwargs)

    def stage(self, stage, packet, **kwargs):
        return self.gateway.stage(stage, packet, **kwargs)

    def __call__(self, request):
        from test_agent_loop import answer, call, facts

        body = json.loads(request.content)
        self.requests.append(body)
        packet = facts(body)
        stage = packet.get("stage", "draft" if packet["tool_results"] else "initial")
        self.packets.append((stage, packet))
        if stage == "verify":
            result = answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            )
        elif stage == "initial" and self.action == "web":
            result = call("search", "search_web_summaries", query=self.query)
        elif hits := (packet["tool_results"] or [{"data": {}}])[-1]["data"].get("hits", []):
            result = answer(
                dict(text=QUOTE, citations=[dict(web_id=hits[0]["id"], quote=self.quote)])
            )
        else:
            result = answer(dict(text="普通回答。", citations=[]))
        return httpx.Response(
            200,
            json={
                "choices": [result],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )


def web_app(root, pid, planner, lookup, *, opted=True, material=None):
    gate = ChatGateway(
        model=planner,
        max_model_calls=3,
        allowed_projects=frozenset([pid] if opted else []),
        model_materials={pid: frozenset({material})} if material else {},
    )
    return create_app(
        root,
        runtime_v2=True,
        chat_gateway=gate,
        research_sources={"web": lookup},
    )


def set_enabled(client, enabled):
    path = "/api/chat-settings"
    revision = client.get(path).raise_for_status().json()["revision"]
    return (
        client.put(path, json={"web_search_enabled": enabled, "revision": revision})
        .raise_for_status()
        .json()
    )


def init_project(root):
    with TestClient(create_app(root, research_sources={}), base_url="http://localhost") as client:
        return project(client)


def submit_web(client, pid, *, key="new", prompt=PROMPT, **edits):
    response = (
        client.post(
            f"/api/v2/projects/{pid}/turns",
            json={"capability": "chat", "submission_id": key, "prompt": prompt, "session_id": "s"}
            | edits,
        )
        .raise_for_status()
        .json()
    )
    return response["turn_id"], f"/api/v2/projects/{pid}/turns/" + response["turn_id"]


@pytest.mark.parametrize(
    ("enabled", "action", "query", "count", "reason"),
    [
        (False, "web", QUERY, 0, "model_output_invalid"),
        (True, "answer", QUERY, 0, None),
        (True, "web", "SQLite rewritten", 0, "partial"),
        (True, "web", PROMPT, 0, "partial"),
        (True, "web", QUERY, 1, None),
    ],
)
def test_model_chooses_one_exact_current_phrase_only(
    tmp_path, enabled, action, query, count, reason
):
    pid = init_project(tmp_path)
    planner = Planner(query, action=action)
    sent = []

    def lookup(query):
        sent.append(query)
        return [
            HIT,
            HIT | {"url": "http://127.0.0.1/private"},
            HIT
            | {
                "url": "https://engine.example/search?q=SQLite+%E6%9C%80%E6%96%B0%E7%A8%B3%E5%AE%9A%E7%89%88"
            },
        ]

    with TestClient(web_app(tmp_path, pid, planner, lookup), base_url="http://localhost") as client:
        if enabled:
            set_enabled(client, True)
        tid, url = submit_web(client, pid)
        result = observed(client, url, "completed" if enabled else "failed")
        assert result["reason"] == reason
        assert sent == [QUERY] * count
        if count:
            expected = result["external_sources"]
            assert len(expected) == 1
            assert expected[0]["provider"] == "web" and expected[0]["quote"] == QUOTE
            assert expected[0]["url"] == HIT["url"] and result["sources"] == []
            assert expected[0]["version"] == hashlib.sha256(QUOTE.encode()).hexdigest()
            old = f"/api/projects/{pid}"
            assert (
                client.get(old + "/activities/" + tid).json()["output"]["external_sources"]
                == expected
            )
            assert client.get(old + "/chats/s").json()["messages"][0]["web_sources"] == expected
            calls = client.get(url + "/calls").json()
            web_step = [row for row in calls["calls"] if row["step"] == "external.1"]
            assert web_step == [
                {
                    "step": "external.1",
                    "state": "completed",
                    "attempts": 1,
                    "max_tokens": 0,
                    "usage": {},
                }
            ]
            assert calls["evidence"] == [] and QUERY not in str(calls)
            set_enabled(client, False)
            assert client.get(url).json()["external_sources"] == expected


@pytest.mark.parametrize("route", ["activities", "runs/activity"])
def test_v2_opted_in_project_cannot_create_new_v1_web_lineage(tmp_path, route):
    pid = init_project(tmp_path)
    with TestClient(
        web_app(tmp_path, pid, Planner(), lambda q: []), base_url="http://localhost"
    ) as client:
        response = client.post(
            f"/api/projects/{pid}/{route}",
            json={"activity": "chat", "request_id": "explicit", "prompt": PROMPT, "tools": ["web"]},
        )
        assert response.status_code == 403
        assert client.get(f"/api/projects/{pid}/runs/activity/receipts/explicit").status_code == 404


class PausedStage(Planner):
    def __init__(self, pause_stage):
        super().__init__()
        self.pause_stage = pause_stage
        self.started = Event()
        self.release = Event()

    def decide(self, packet, **kwargs):
        self.pause("draft" if packet["facts"]["tool_results"] else "initial")
        return super().decide(packet, **kwargs)

    def stage(self, stage, packet, **kwargs):
        self.pause(stage)
        return super().stage(stage, packet, **kwargs)

    def pause(self, stage):
        if stage == self.pause_stage and not self.started.is_set():
            self.started.set()
            assert self.release.wait(10)


def test_off_then_on_revokes_queued_web_grant_without_changing_receipt(tmp_path):
    pid, planner, sent = init_project(tmp_path), PausedStage("initial"), []

    def lookup(query):
        sent.append(query)
        return [HIT]

    with TestClient(web_app(tmp_path, pid, planner, lookup), base_url="http://localhost") as client:
        set_enabled(client, True)
        tid, url = submit_web(client, pid)
        assert planner.started.wait(5)
        set_enabled(client, False)
        set_enabled(client, True)
        planner.release.set()
        result = observed(client, url, "interrupted")
        assert result["text"] is None
        assert submit_web(client, pid)[0] == tid
        assert not sent and result["external_sources"] == []
        _, fresh = submit_web(client, pid, key="fresh", session_id="new")
        assert observed(client, fresh, "completed")["external_sources"]
        assert sent == [QUERY]


@pytest.mark.parametrize("action", ["revoke", "cancel", "expire"])
def test_inflight_web_never_reissued_or_published_after_losing_authority(tmp_path, action):
    pid, started, release, sent = init_project(tmp_path), Event(), Event(), []

    def lookup(query):
        sent.append(query)
        started.set()
        assert release.wait(10)
        return [HIT]

    app = web_app(tmp_path, pid, Planner(), lookup)
    with TestClient(app, base_url="http://localhost") as client:
        set_enabled(client, True)
        tid, url = submit_web(client, pid)
        assert started.wait(5)
        running = client.get(url).json()
        assert running["phase"] == "running"
        match action:
            case "revoke":
                set_enabled(client, False)
                set_enabled(client, True)
                phase, expected_reason, slot_state = "interrupted", None, "completed"
            case "cancel":
                client.post(
                    url + "/commands",
                    json={
                        "action": "cancel",
                        "command_id": "stop",
                        "expected_revision": running["revision"],
                    },
                ).raise_for_status()
                phase, expected_reason, slot_state = "canceled", "canceled", "unknown"
            case "expire":
                with closing(connect(tmp_path)) as db, db:
                    db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (tid,))
                phase, expected_reason, slot_state = (
                    "reconciliation_required",
                    "external_result_unknown",
                    "unknown",
                )
                observed(client, url, phase)
        release.set()
        result = observed(client, url, phase)
        assert result["reason"] == expected_reason
        assert result["external_sources"] == [] and QUOTE not in str(result)
        assert submit_web(client, pid)[0] == tid
        assert sent == [QUERY]
        with closing(connect(tmp_path)) as db:
            slot = db.execute(
                "SELECT state,checkpoint FROM runtime_calls WHERE turn_id=? AND step='external.1'",
                (tid,),
            ).fetchone()
        assert slot["state"] == slot_state
        assert QUOTE not in (slot["checkpoint"] or "")


def test_recovery_reopens_completed_search_without_another_dispatch(tmp_path):
    pid, planner, sent = init_project(tmp_path), PausedStage("draft"), []

    def lookup(query):
        sent.append(query)
        return [HIT]

    with TestClient(web_app(tmp_path, pid, planner, lookup), base_url="http://localhost") as client:
        set_enabled(client, True)
        tid, url = submit_web(client, pid)
        assert planner.started.wait(5)
        assert any(
            row["step"] == "external.1" and row["state"] == "completed"
            for row in client.get(url + "/calls").json()["calls"]
        )
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (tid,))
        observed(client, url, "interrupted")
        planner.release.set()
        from test_task_api import command, listing

        base = f"/api/projects/{pid}"
        (task,) = listing(client, base, "s")
        assert task["current_turn_id"] == tid
        if "resume" in task["allowed"]:
            command(client, base, task, "resume", sid="s").raise_for_status()
        assert observed(client, url, "completed")["external_sources"][0]["quote"] == QUOTE
        assert [stage for stage, _ in planner.packets] == ["initial", "draft", "verify"]
        assert sent == [QUERY]
        assert submit_web(client, pid)[0] == tid


@pytest.mark.parametrize(
    ("response", "phase", "reason"),
    [
        ("empty", "completed", "web_search_empty"),
        ("known", "completed", "web_search_unavailable"),
        ("timeout", "reconciliation_required", "external_result_unknown"),
    ],
)
def test_provider_empty_known_failure_and_unknown_are_distinct(tmp_path, response, phase, reason):
    pid, sent = init_project(tmp_path), []

    def lookup(query):
        sent.append(query)
        if response == "empty":
            return []
        request = httpx.Request("POST", "https://search.example/search")
        if response == "known":
            raise httpx.HTTPStatusError(
                "private upstream text must stay hidden",
                request=request,
                response=httpx.Response(status_code=503),
            )
        raise httpx.ReadTimeout("private transport text must stay hidden", request=request)

    with TestClient(
        web_app(tmp_path, pid, Planner(), lookup), base_url="http://localhost"
    ) as client:
        set_enabled(client, True)
        tid, url = submit_web(client, pid)
        result = observed(client, url, phase)
        assert result["reason"] == reason
        if phase == "completed":
            from test_task_api import listing

            (task,) = listing(client, f"/api/projects/{pid}", "s")
            assert task["state"] == "partial" and task["reason"] == reason
            assert not any(r["kind"] == "answer" for r in task["results"])
        assert not result["external_sources"]
        assert "private" not in str(result)
        assert submit_web(client, pid)[0] == tid
        assert sent == [QUERY]


def test_only_current_phrase_leaves_even_with_goal_history_and_memory(tmp_path):
    goal, prior, remembered = "GOAL-MARKER", "HISTORY-MARKER", "MEMORY-MARKER"
    old = TestClient(create_app(tmp_path, research_sources={}), base_url="http://localhost")
    pid = old.post("/api/projects", json={"title": "web-fixture", "goal": goal}).json()["id"]
    old.post(
        f"/api/projects/{pid}/organizer/memories",
        json={
            "source": "fixture",
            "text": remembered,
            "enabled": True,
        },
    ).raise_for_status()
    planner, sent = Planner(action="answer"), []

    def lookup(query):
        sent.append(query)
        return [HIT]

    with TestClient(web_app(tmp_path, pid, planner, lookup), base_url="http://localhost") as client:
        _, prior_url = submit_web(client, pid, key="prior", prompt=prior)
        observed(client, prior_url, "completed")
        set_enabled(client, True)
        planner.action = "web"
        _, url = submit_web(client, pid)
        observed(client, url, "completed")
        packet = planner.packets[-3][1]
        assert packet["goal"] == goal and packet["history"][0]["prompt"] == prior
        assert packet["memories"][0]["text"] == remembered
        assert sent == [QUERY]
        planner.action = "answer"
        _, next_url = submit_web(client, pid, key="next", prompt="下一题是普通常识。")
        observed(client, next_url, "completed")
        packet = planner.packets[-1][1]
        assert packet["history"][-1] == {"prompt": PROMPT}
        assert QUOTE not in str(packet)


@pytest.mark.parametrize(
    "scope", ["current_material", "history_material", "private_prompt", "source_required"]
)
def test_private_scope_does_not_permit_web_action(tmp_path, scope):
    pid, planner, sent = init_project(tmp_path), Planner(), []
    seed = TestClient(create_app(tmp_path, research_sources={}), base_url="http://localhost")
    mid = upload(seed, pid, "Not for web search.")["id"]
    app = web_app(tmp_path, pid, planner, sent.append, material=mid)
    with TestClient(app, base_url="http://localhost") as client:
        set_enabled(client, True)
        if scope == "history_material":
            planner.action = "answer"
            _, previous = submit_web(client, pid, key="scoped", material_ids=[mid])
            observed(client, previous, "completed")
            planner.action = "web"
        edits = {
            "current_material": {"material_ids": [mid]},
            "history_material": {},
            "private_prompt": {"prompt": PROMPT + " 我家的密码请勿公开。"},
            "source_required": {"source_required": True},
        }
        _, url = submit_web(client, pid, **edits[scope])
        if scope == "private_prompt":
            result = observed(client, url, "completed")
            assert result["reason"] == "partial" and not result["external_sources"]
        else:
            assert observed(client, url, "failed")["reason"] == "model_output_invalid"
        assert not sent


def test_reject_model_citation_not_in_saved_snippet(tmp_path):
    pid = init_project(tmp_path)
    with TestClient(
        web_app(tmp_path, pid, Planner(quote="No such heading."), lambda _: [HIT]),
        base_url="http://localhost",
    ) as client:
        set_enabled(client, True)
        _, url = submit_web(client, pid)
        result = observed(client, url, "completed")
        assert result["reason"] == "unverified_evidence"
        assert result["external_sources"] == []


def test_web_parent_cannot_grant_consent_or_project_access_to_a_followup(tmp_path):
    pid, planner, queries = init_project(tmp_path), Planner(), []
    path = f"/api/projects/{pid}/runs/activity"

    def lookup(query):
        queries.append(query)
        return [HIT]

    def denied(client, key, parent):
        request = spec(key, PROMPT, tools=["web"], parent_run_id=parent)
        assert client.post(path, json=request).status_code == 403
        assert client.get(path + "/receipts/" + key).status_code == 404

    with TestClient(web_app(tmp_path, pid, planner, lookup), base_url="http://localhost") as client:
        set_enabled(client, True)
        tid = (
            client.post(path, json=spec("parent", PROMPT, tools=["web"]))
            .raise_for_status()
            .json()["run_id"]
        )
        url = f"/api/v2/projects/{pid}/turns/{tid}"
        assert observed(client, url, "completed")["external_sources"][0]["quote"] == QUOTE
        before = list(planner.packets)
        set_enabled(client, False)
        denied(client, "revoked-consent", tid)
        assert planner.packets == before and queries == [QUERY]
        set_enabled(client, True)
    with TestClient(
        web_app(tmp_path, pid, planner, lookup, opted=False), base_url="http://localhost"
    ) as client:
        assert client.get("/api/chat-settings").json()["web_search_enabled"]
        denied(client, "revoked-project", tid)
        assert planner.packets == before and queries == [QUERY]


@pytest.mark.parametrize("stage", ["draft", "verify"])
def test_revoking_web_consent_before_web_model_send_blocks_that_stage(tmp_path, stage):
    pid, planner, sent = init_project(tmp_path), PausedStage(stage), []

    def lookup(query):
        sent.append(query)
        return [HIT]

    with TestClient(web_app(tmp_path, pid, planner, lookup), base_url="http://localhost") as client:
        set_enabled(client, True)
        _, url = submit_web(client, pid)
        assert planner.started.wait(5)
        set_enabled(client, False)
        set_enabled(client, True)
        planner.release.set()
        result = observed(client, url, "interrupted")
        assert result["text"] is None
        assert result["external_sources"] == [] and stage not in [
            name for name, _ in planner.packets
        ]
        assert sent == [QUERY]


def test_late_web_model_response_keeps_usage_but_discards_payload(tmp_path):
    pid, started, release = init_project(tmp_path), Event(), Event()

    class LateModel(Planner):
        def decide(self, packet, **kwargs):
            result = super().decide(packet, **kwargs)
            if packet["facts"]["tool_results"]:
                started.set()
                assert release.wait(10)
            return result

    with TestClient(
        web_app(tmp_path, pid, LateModel(), lambda _: [HIT]),
        base_url="http://localhost",
    ) as client:
        set_enabled(client, True)
        tid, url = submit_web(client, pid)
        assert started.wait(5)
        set_enabled(client, False)
        release.set()
        result = observed(client, url, "interrupted")
        assert result["text"] is None and result["external_sources"] == []
        assert QUOTE not in str(result)
        with closing(connect(tmp_path)) as db:
            row = db.execute(
                "SELECT state,checkpoint,usage FROM runtime_calls WHERE turn_id=? AND step IN ('plan.1','answer.1')",
                (tid,),
            ).fetchone()
        assert row["state"] == "completed" and row["checkpoint"] is None
        assert "completion_tokens" in row["usage"]


def test_web_prompt_uses_native_tools_and_separate_verification(tmp_path):
    pid, planner = init_project(tmp_path), Planner()
    with TestClient(
        web_app(tmp_path, pid, planner, lambda _: [HIT]), base_url="http://localhost"
    ) as client:
        set_enabled(client, True)
        _, url = submit_web(client, pid)
        assert observed(client, url, "completed")["external_sources"]
    first, draft, verify = planner.requests
    assert "search_web_summaries" in [t["function"]["name"] for t in first["tools"]]
    assert "use_tool" not in first["messages"][0]["content"]
    assert "web_id" in draft["messages"][0]["content"]
    assert "tools" not in verify and "checks" in verify["messages"][0]["content"]


def test_searxng_transmits_query_as_bounded_form_post_without_logging_url(monkeypatch, caplog):
    from study_route.activities import research

    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"results": []})

    real = httpx.Client
    monkeypatch.setattr(
        research.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
    )
    provider = research.Searxng("https://search.example")
    caplog.set_level("INFO", logger="httpx")
    assert provider.chat_search(QUERY) == []
    assert requests[0].method == "POST" and requests[0].url.query == b""
    assert requests[0].content.startswith(b"q=SQLite+")
    assert "HTTP Request: POST" in caplog.text and "SQLite" not in caplog.text


def test_provider_route_change_does_not_rebind_queued_request(tmp_path, monkeypatch):
    from study_route.activities import research

    pid, sent = init_project(tmp_path), []

    def lookup(self, query):
        sent.append((self.route_id, query))
        return [HIT]

    monkeypatch.setattr(research.Searxng, "chat_search", lookup)
    original = research.Searxng("https://search.example")
    replacement = research.Searxng("https://replacement.example")
    assert original.route_id != replacement.route_id
    # Without starting its worker, the first application can queue but not send.
    first = TestClient(web_app(tmp_path, pid, Planner(), original), base_url="http://localhost")
    set_enabled(first, True)
    tid, url = submit_web(first, pid)
    assert first.get(url).json()["phase"] == "queued"
    with TestClient(
        web_app(tmp_path, pid, Planner(), replacement), base_url="http://localhost"
    ) as second:
        assert observed(second, url, "queued")["text"] is None
        continue_after_restart(second, f"/api/projects/{pid}", session="s", run=url)
        assert observed(second, url, "failed")["reason"] == "model_output_invalid"
        assert submit_web(second, pid)[0] == tid
        assert not sent
