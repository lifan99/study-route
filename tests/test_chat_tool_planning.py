"""Offline acceptance for the opt-in ordinary-chat tool-planning route.

Every server here is disposable loopback HTTP with the real turn worker. Model
transports return the formal OpenAI-compatible envelope with a JSON content string.
No live model, search provider or user database is used.
"""

import json
import multiprocessing
import os
import shutil
import socket
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict, Field
from test_runtime_kernel import BASE, observed, project
from test_turn_gateway_http import upload

from study_route.activities.chat_turn import ChatGateway, _audit_tool_slots
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.db import connect
from study_route.materials import library, turn_evidence
from study_route.runtime.gateway import Failure
from study_route.tools import (
    BindContext,
    BoundTool,
    ToolCatalog,
    ToolConfigurationError,
    ToolDefinition,
    ToolInputInvalid,
    ToolResult,
    TurnView,
)

OFFLINE = "http://127.0.0.1/v1"
TEST_PROTOCOL = 9001
CTX = multiprocessing.get_context("spawn")
NOTE = "月标规程规定，积水时不得启动纸轮。"
PROMPT = "请说明指定规程里纸轮的启动条件。"
DRILL_WINDOW = "演练：请说明指定规程里纸轮的启动条件。"
WEB_PROMPT = "请帮我查：SQLite 最新稳定版。"
WEB_QUERY = "SQLite 最新稳定版"
QUOTE = "SQLite 9 is the latest stable release."
HIT = {
    "title": "SQLite releases",
    "url": "https://sqlite.org/wiki.php?id=releases#stable",
    "text": QUOTE,
}


class ModelScript:
    """A formal envelope transport. Counts every physical model request."""

    def __init__(self, plan, *, answer=None, verify=None, raw_plan: str | None = None):
        self._plan = plan
        self._answer = answer
        self._verify = verify
        self.raw_plan = raw_plan
        self.packets: list[dict] = []
        self.stages: list[str] = []
        self.systems: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        messages = payload["messages"]
        assert [message["role"] for message in messages] == ["system", "user"]
        packet = json.loads(messages[-1]["content"])
        self.systems.append(messages[0]["content"])
        self.packets.append(packet)
        self.stages.append(packet["stage"])
        if packet["stage"] == "plan":
            body = self.raw_plan if self.raw_plan is not None else self._plan(packet, self)
            content = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        elif packet["stage"] == "answer":
            body = (self._answer or _answer_body)(packet)
            content = json.dumps(body, ensure_ascii=False)
        elif packet["stage"] == "verify":
            body = (self._verify or _verify_body)(packet)
            content = json.dumps(body, ensure_ascii=False)
        else:
            raise AssertionError(packet["stage"])
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    @property
    def plan_calls(self) -> int:
        return self.stages.count("plan")


def _answer_body(packet: dict) -> dict:
    if packet.get("web_evidence"):
        hit = packet["web_evidence"][0]
        return {
            "text": hit["text"],
            "citations": [{"web_id": hit["id"], "quote": hit["text"]}],
        }
    passages = packet.get("passages", [])
    if not passages:
        return {"text": "离线固定回答。", "citations": []}
    excerpts = [(p["id"], p["text"][:300]) for p in passages]
    return {
        "text": "\n".join(quote for _, quote in excerpts),
        "citations": [{"passage_id": pid, "quote": quote} for pid, quote in excerpts],
    }


def _verify_body(packet: dict) -> dict:
    return {
        "answers_question": True,
        "checks": [
            {"claim": i, "verdict": "supported", "sources": [0]}
            for i in range(len(packet["claims"]))
        ],
    }


def setup(root: Path, text: str | None = NOTE):
    with TestClient(
        create_app(root, OpenAICompatibleModel(base_url="", model=""), research_sources={}),
        base_url=BASE,
    ) as client:
        pid = project(client)
        doc = upload(client, pid, text) if text else None
        foreign = project(client)
    return pid, doc, foreign


def local_answer(packet: dict) -> dict:
    return {
        "action": "use_tool",
        "tool": "search_materials",
        "arguments": {"query": "月标"},
        "source_required": False,
    }


def answer_plan(packet: dict, _script) -> dict:
    return {"action": "answer", "source_required": bool(packet["searches"])}


def scripted_model(script) -> ChatModelGateway:
    """Use the same loopback model identity for activity and native wire tests."""
    return ChatModelGateway(
        enabled=True,
        base_url=OFFLINE,
        model="fixed-chat",
        transport=httpx.MockTransport(script),
    )


def counting_gateway(pid, mids, script, counts) -> ChatGateway:
    class Counting(ChatGateway):
        def search(self, db, project_id, editions, prompt):
            counts["local"] += 1
            return super().search(db, project_id, editions, prompt)

    return Counting(
        model=scripted_model(script),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(mids)},
    )


@contextmanager
def loopback(
    root: Path,
    gate: ChatGateway,
    *,
    web=None,
    extra: tuple[ToolDefinition, ...] = (),
    protocol: int | None = TEST_PROTOCOL,
    lease: float = 15,
):
    app = create_app(
        root,
        OpenAICompatibleModel(base_url="", model=""),
        runtime_v2=True,
        chat_gateway=gate,
        enabled_activities={"chat"},
        research_sources={"web": web} if web is not None else {},
        chat_tool_protocol=protocol,
        chat_tool_definitions=extra,
        runtime_lease_seconds=lease,
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 20
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.02)
            if not server.started:
                raise RuntimeError("loopback_start")
            with httpx.Client(base_url=base, timeout=15, trust_env=False) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(5)
            if thread.is_alive():
                raise RuntimeError("loopback_shutdown")


def submit(client: httpx.Client, pid: str, doc=None, *, key="turn", prompt=PROMPT, **edits):
    body = {
        "capability": "chat",
        "submission_id": key,
        "prompt": prompt,
        "session_id": "synthetic",
    }
    if doc is not None:
        body["material_ids"] = [doc["id"]]
        body["editions"] = {doc["id"]: doc["version"]}
    body.update(edits)
    response = client.post(f"/api/v2/projects/{pid}/turns", json=body)
    response.raise_for_status()
    tid = response.json()["turn_id"]
    return tid, f"/api/v2/projects/{pid}/turns/{tid}"


def calls(client, url):
    return client.get(url + "/calls").raise_for_status().json()


def set_web(client, enabled: bool):
    path = "/api/chat-settings"
    revision = client.get(path).raise_for_status().json()["revision"]
    return (
        client.put(path, json={"web_search_enabled": enabled, "revision": revision})
        .raise_for_status()
        .json()
    )


def slot_rows(journal):
    return [
        row
        for row in journal["calls"]
        if row["step"].startswith("search") or row["step"].startswith("external")
    ]


def test_tool_route_is_namespaced_and_reassembly_does_not_derive_twice():
    model = ChatModelGateway(
        enabled=True,
        base_url=OFFLINE,
        model="fixed-chat",
        transport=httpx.MockTransport(lambda _: None),
    )
    old = ChatGateway(model=model)
    new = ChatGateway(model=model, tool_protocol_version=TEST_PROTOCOL, tool_catalog=ToolCatalog())
    assert old.route_id == model.route_id
    assert new.route_id.startswith("toolplan-") and new.route_id != model.route_id
    assert replace(new, web_accepting=True).route_id == new.route_id
    with pytest.raises(ToolConfigurationError):
        ChatGateway(model=None, tool_protocol_version=TEST_PROTOCOL, tool_catalog=ToolCatalog())


def test_direct_answer_and_required_gap_never_touch_tools(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    counts = {"local": 0}
    script = ModelScript(lambda packet, _s: {"action": "answer", "source_required": False})
    with loopback(tmp_path, counting_gateway(pid, [], script, counts)) as client:
        _, url = submit(client, pid, prompt="为什么会有影子？")
        view = observed(client, url, "completed")
        assert view["text"] == "离线固定回答。" and view["sources"] == []
        assert script.packets[0]["tools"] == []
        assert script.stages == ["plan", "answer"]
        assert counts["local"] == 0
    counts = {"local": 0}
    script = ModelScript(lambda packet, _s: {"action": "answer", "source_required": True})
    with loopback(tmp_path, counting_gateway(pid, [], script, counts)) as client:
        _, url = submit(client, pid, key="required", source_required=True)
        view = observed(client, url, "completed")
        assert view["reason"] == "missing_evidence" and view["sources"] == []
        assert script.stages == ["plan"] and counts["local"] == 0


def test_cross_project_admission_denied_before_any_transport(tmp_path):
    pid, doc, foreign = setup(tmp_path)
    counts = {"local": 0}
    script = ModelScript(lambda packet, _s: {"action": "answer", "source_required": False})
    with loopback(tmp_path, counting_gateway(pid, [doc["id"]], script, counts)) as client:
        response = client.post(
            f"/api/v2/projects/{foreign}/turns",
            json={
                "capability": "chat",
                "submission_id": "foreign",
                "prompt": PROMPT,
                "session_id": "s",
                "material_ids": [doc["id"]],
                "editions": {doc["id"]: doc["version"]},
            },
        )
        assert response.status_code in (403, 404)
        assert script.stages == [] and counts["local"] == 0


@pytest.mark.parametrize(
    ("body", "raw", "phase", "reason"),
    [
        (
            {
                "action": "use_tool",
                "tool": "no_such_tool",
                "arguments": {"query": "月标"},
                "source_required": False,
            },
            None,
            "completed",
            "missing_evidence",
        ),
        (
            {
                "action": "use_tool",
                "tool": "search_web_summaries",
                "arguments": {"query": "SQLite 最新稳定版"},
                "source_required": False,
            },
            None,
            "completed",
            "web_search_not_allowed",
        ),
        (
            {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "月标"},
                "source_required": False,
                "slot": "search.9",
            },
            None,
            "failed",
            "model_output_invalid",
        ),
        (
            {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "月标"},
                "source_required": False,
                "question": "还问吗？",
            },
            None,
            "failed",
            "model_output_invalid",
        ),
        (
            {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": 7},
                "source_required": False,
            },
            None,
            "failed",
            "model_output_invalid",
        ),
        (
            {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "x" * 241},
                "source_required": False,
            },
            None,
            "failed",
            "model_output_invalid",
        ),
        (
            None,
            '{"action":"answer","source_required":false,"action":"answer"}',
            "failed",
            "model_output_invalid",
        ),
    ],
)
def test_invalid_or_hidden_plans_never_execute_tools(tmp_path, body, raw, phase, reason):
    pid, doc, _ = setup(tmp_path)
    counts = {"local": 0}
    sent = []

    def lookup(query):
        sent.append(query)
        return [HIT]

    if raw is not None:
        script = ModelScript(
            lambda packet, _s: {"action": "answer", "source_required": False}, raw_plan=raw
        )
    else:
        script = ModelScript(lambda packet, _s: body)
    with loopback(
        tmp_path, counting_gateway(pid, [doc["id"]], script, counts), web=lookup
    ) as client:
        _, url = submit(client, pid, doc)
        view = observed(client, url, phase)
        assert view["reason"] == reason and view["sources"] == []
        assert script.plan_calls == 1
        assert counts["local"] == 0 and sent == []
        journal = calls(client, url)
        assert journal["evidence"] == []
        assert not any(row["step"].startswith(("search", "external")) for row in journal["calls"])


@pytest.mark.parametrize(
    ("sequence", "expected", "model_calls"),
    [
        (["answer"], 0, 2),
        (["search:月标", "answer"], 1, 4),
        (["search:月标", "search:月标", "answer"], 2, 5),
        (["search:月标", "search:量子绒舟", "answer"], 2, 5),
        (["search:月标", "search:纸轮", "answer"], 2, 5),
    ],
)
def test_local_tool_search_matrix(tmp_path, sequence, expected, model_calls):
    pid, doc, _ = setup(tmp_path)
    counts = {"local": 0}
    plan = list(sequence)

    def decide(packet, _script):
        action = plan.pop(0)
        if action.startswith("search:"):
            return {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": action.split(":", 1)[1]},
                "source_required": False,
            }
        return {"action": "answer", "source_required": bool(packet["searches"])}

    script = ModelScript(decide)
    with loopback(tmp_path, counting_gateway(pid, [doc["id"]], script, counts)) as client:
        _, url = submit(client, pid, doc)
        view = observed(client, url, "completed")
        journal = calls(client, url)
        rows = [
            row
            for row in journal["calls"]
            if row["step"].startswith("search") and row["step"] != "search.seed"
        ]
        assert len(rows) == counts["local"] == expected
        assert sum(row["attempts"] for row in rows) == expected
        assert all(row["state"] == "completed" for row in rows)
        assert len(script.stages) == model_calls
        assert all(
            row["usage"].get("total_tokens") == 18
            for row in journal["calls"]
            if not row["step"].startswith("search")
        )
        assert script.packets[0]["tools"][0]["name"] == "search_materials"
        if expected:
            assert view["text"] == NOTE
            (ref,) = view["sources"]
            assert (ref["material_id"], ref["version"], ref["quote"]) == (
                doc["id"],
                doc["version"],
                NOTE,
            )
            saved = client.get(f"/api/projects/{pid}/chats/synthetic").json()["messages"][0]
            assert [step["kind"] for step in saved["retrieval"]["steps"]] == [
                "initial",
                "followup",
            ][:expected]
            assert saved["retrieval"]["steps"][0]["status"] == "found"
        else:
            assert view["sources"] == []
        # Reading the old projection and receipt never starts another dispatch.
        assert client.get(url).json() == view
        assert calls(client, url) == journal
        assert counts["local"] == expected


def test_selected_seed_does_not_start_a_search(tmp_path):
    pid, doc, _ = setup(tmp_path)
    counts = {"local": 0}
    script = ModelScript(lambda packet, _s: {"action": "answer", "source_required": True})
    with loopback(tmp_path, counting_gateway(pid, [doc["id"]], script, counts)) as client:
        units = (
            client.get(
                f"/api/projects/{pid}/materials/{doc['id']}/versions/{doc['version']}/units/1"
            )
            .raise_for_status()
            .json()
        )
        block = next(item for item in units["blocks"] if NOTE in item["text"])
        source = {
            "material_id": doc["id"],
            "version": doc["version"],
            "unit": 1,
            "passage_id": block["id"],
        }
        _, url = submit(client, pid, doc, source=source, source_required=True)
        view = observed(client, url, "completed")
        assert view["sources"][0]["quote"] == NOTE
        journal = calls(client, url)
        assert journal["calls"][0]["step"] == "search.seed"
        assert journal["calls"][0]["state"] == "completed"
        assert journal["calls"][0]["attempts"] == 0
        assert not any(
            row["step"].startswith("search.") and row["step"] != "search.seed"
            for row in journal["calls"]
        )
        assert counts["local"] == 0


def test_clarify_then_local_search_keeps_resolved_question_and_source(tmp_path):
    pid, doc, _ = setup(tmp_path)
    counts = {"local": 0}
    resolved = "按指定规程，纸轮能否在积水时启动？"

    def decide(packet, _script):
        if packet.get("clarification") is None:
            return {
                "action": "clarify",
                "source_required": True,
                "question": "请指明要核对哪一版合成规程？",
            }
        if not packet["searches"]:
            return {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "月标"},
                "source_required": True,
                "resolved_question": resolved,
            }
        return {"action": "answer", "source_required": True}

    script = ModelScript(decide)
    with loopback(tmp_path, counting_gateway(pid, [doc["id"]], script, counts)) as client:
        _, url = submit(client, pid, doc)
        wait = observed(client, url, "waiting_input")
        client.post(
            url + "/commands",
            json={
                "action": "answer",
                "command_id": "clarified",
                "expected_revision": wait["revision"],
                "wait_id": wait["wait_id"],
                "answer": "只核对积水时是否允许启动。",
            },
        ).raise_for_status()
        view = observed(client, url, "completed")
        assert view["sources"][0]["quote"] == NOTE
        assert counts["local"] == 1
        assert script.plan_calls == 3
        assert script.packets[-1]["resolved_question"] == resolved
        journal = calls(client, url)
        (search,) = [row for row in journal["calls"] if row["step"] == "search.1"]
        assert (search["state"], search["attempts"]) == ("completed", 1)


def test_web_tool_uses_exact_phrase_and_bounds_summaries(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    sent = []
    rows = [
        HIT,
        HIT,
        HIT | {"url": "http://127.0.0.1/private"},
        HIT
        | {
            "url": "https://engine.example/search?q=SQLite+%E6%9C%80%E6%96%B0%E7%A8%B3%E5%AE%9A%E7%89%88"
        },
        {"title": "T" * 300, "url": "https://example.org/one", "text": "x" * 1500},
        {"title": "Other", "url": "https://example.org/two", "text": "other summary"},
    ]

    def lookup(query):
        sent.append(query)
        return rows

    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        }
    )
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0}), web=lookup) as client:
        set_web(client, True)
        _, url = submit(client, pid, prompt=WEB_PROMPT)
        view = observed(client, url, "completed")
        assert sent == [WEB_QUERY]
        (source,) = view["external_sources"]
        assert source["quote"] == QUOTE and source["url"] == HIT["url"]
        assert len(source["title"]) <= 240
        journal = calls(client, url)
        (external,) = [row for row in journal["calls"] if row["step"] == "external.1"]
        assert (external["state"], external["attempts"], external["usage"]) == (
            "completed",
            1,
            {},
        )
        assert set(script.packets[0]["tools"][0]) == {
            "name",
            "version",
            "description",
            "parameters",
        }
        for _ in range(2):
            assert client.get(url).json()["external_sources"] == view["external_sources"]
        assert client.get(url + "/events").status_code == 200
        assert calls(client, url) == journal
        assert sent == [WEB_QUERY]
        set_web(client, False)
        assert client.get(url).json()["external_sources"] == view["external_sources"]
        assert sent == [WEB_QUERY]


def prompt_tool_examples(system: str) -> dict[str, dict]:
    """Read the two use_tool examples from the exact system prompt the model received."""
    examples = {}
    for line in system.splitlines():
        for label, key in (
            ("本地资料工具：", "local"),
            ("公开网页摘要工具：", "web"),
        ):
            if line.startswith(label):
                examples[key] = json.loads(line[len(label) :])
    return examples


def test_web_plan_built_from_the_published_example_reaches_the_provider(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    sent = []

    def lookup(query):
        sent.append(query)
        return [HIT]

    def plan(packet, script):
        system = script.systems[-1]
        assert "source_required 表示「本轮必须依赖已授权的本地资料」" in system
        assert "公开网页检索不是本地资料义务" in system
        examples = prompt_tool_examples(system)
        assert examples["local"]["source_required"] is True
        assert examples["web"]["source_required"] is False
        web = next(tool for tool in packet["tools"] if "网页" in tool["description"])
        body = dict(examples["web"])
        body["tool"] = web["name"]
        body["arguments"] = {"query": WEB_QUERY}
        return body

    script = ModelScript(plan)
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0}), web=lookup) as client:
        set_web(client, True)
        _, url = submit(client, pid, prompt=WEB_PROMPT)
        view = observed(client, url, "completed")
        assert sent == [WEB_QUERY]
        (source,) = view["external_sources"]
        assert source["quote"] == QUOTE and source["url"] == HIT["url"]
        assert prompt_tool_examples(script.systems[0])["web"]["source_required"] is False
        assert "search_web_summaries" in {tool["name"] for tool in script.packets[0]["tools"]}
        journal = calls(client, url)
        (external,) = [row for row in journal["calls"] if row["step"] == "external.1"]
        assert (external["state"], external["attempts"]) == ("completed", 1)


def test_false_web_plan_cannot_override_an_existing_local_obligation(tmp_path):
    pid, doc, _ = setup(tmp_path)
    sent = []

    def lookup(query):
        sent.append(query)
        return [HIT]

    def plan(packet, script):
        examples = prompt_tool_examples(script.systems[-1])
        assert examples["web"]["source_required"] is False
        body = dict(examples["web"])
        body["tool"] = "search_web_summaries"
        body["arguments"] = {"query": WEB_QUERY}
        return body

    script = ModelScript(plan)
    with loopback(
        tmp_path, counting_gateway(pid, [doc["id"]], script, {"local": 0}), web=lookup
    ) as client:
        set_web(client, True)
        _, url = submit(client, pid, doc, source_required=True)
        view = observed(client, url, "completed")
        assert view["reason"] == "web_search_not_allowed"
        assert view["external_sources"] == []
        assert sent == []
        assert script.stages == ["plan"]
        assert "search_web_summaries" not in {tool["name"] for tool in script.packets[0]["tools"]}
        assert "一旦本轮已有本地资料义务" in script.systems[0]
        assert not any(row["step"] == "external.1" for row in calls(client, url)["calls"])


@pytest.mark.parametrize("mode", ["rewrite", "whole", "private", "required", "disabled"])
def test_web_tool_denials_never_touch_the_provider(tmp_path, mode):
    pid, doc, _ = setup(tmp_path, NOTE if mode == "private" else None)
    sent = []

    def lookup(query):
        sent.append(query)
        return [HIT]

    query = {"rewrite": "SQLite rewritten", "whole": WEB_PROMPT}.get(mode, WEB_QUERY)
    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": query},
            "source_required": False,
        }
    )
    mids = [doc["id"]] if doc else []
    with loopback(
        tmp_path, counting_gateway(pid, mids, script, {"local": 0}), web=lookup
    ) as client:
        if mode != "disabled":
            set_web(client, True)
        edits: dict[str, Any] = {}
        if mode == "private":
            edits["material_ids"] = [doc["id"]]
            edits["editions"] = {doc["id"]: doc["version"]}
        if mode == "required":
            edits["source_required"] = True
        _, url = submit(client, pid, prompt=WEB_PROMPT, **edits)
        view = observed(client, url, "completed")
        assert view["reason"] == "web_search_not_allowed"
        assert view["external_sources"] == []
        assert sent == []
        assert not any(row["step"] == "external.1" for row in calls(client, url)["calls"])
        if mode in {"private", "required", "disabled"}:
            assert "search_web_summaries" not in {
                tool["name"] for tool in script.packets[0]["tools"]
            }


@pytest.mark.parametrize(
    ("status", "phase", "reason"),
    [
        ("empty", "completed", "web_search_empty"),
        ("known", "completed", "web_search_unavailable"),
        ("timeout", "reconciliation_required", "external_result_unknown"),
    ],
)
def test_web_provider_empty_known_failure_and_unknown_are_distinct(tmp_path, status, phase, reason):
    pid, _, _ = setup(tmp_path, None)
    sent = []

    def lookup(query):
        sent.append(query)
        if status == "empty":
            return []
        request = httpx.Request("POST", "https://search.example/")
        if status == "known":
            raise httpx.HTTPStatusError(
                "synthetic upstream", request=request, response=httpx.Response(503)
            )
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        }
    )
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0}), web=lookup) as client:
        set_web(client, True)
        _, url = submit(client, pid, prompt=WEB_PROMPT)
        view = observed(client, url, phase)
        assert view["reason"] == reason and view["external_sources"] == []
        assert sent == [WEB_QUERY]
        assert script.plan_calls == 1
        if status == "timeout":
            assert "retry" not in view["allowed_actions"]
            _, again = submit(client, pid, prompt=WEB_PROMPT)
            assert again == url
            assert sent == [WEB_QUERY]
        else:
            journal = calls(client, url)
            (external,) = [row for row in journal["calls"] if row["step"] == "external.1"]
            assert (external["state"], external["attempts"]) == ("completed", 1)


def test_web_consent_revoked_after_provider_received_is_not_published(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    started, release = Event(), Event()
    sent = []

    def lookup(query):
        sent.append(query)
        started.set()
        assert release.wait(10)
        return [HIT]

    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        }
    )
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0}), web=lookup) as client:
        set_web(client, True)
        tid, url = submit(client, pid, prompt=WEB_PROMPT)
        assert started.wait(8)
        set_web(client, False)
        release.set()
        view = observed(client, url, "completed")
        assert view["reason"] == "web_search_revoked" and view["external_sources"] == []
        assert sent == [WEB_QUERY]
        assert submit(client, pid, prompt=WEB_PROMPT)[0] == tid
        journal = calls(client, url)
        (external,) = [row for row in journal["calls"] if row["step"] == "external.1"]
        assert (external["state"], external["attempts"]) == ("completed", 1)
        assert sent == [WEB_QUERY]


def test_web_cancel_after_provider_received_is_not_reissued(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    started, release = Event(), Event()
    sent = []

    def lookup(query):
        sent.append(query)
        started.set()
        assert release.wait(10)
        return [HIT]

    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        }
    )
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0}), web=lookup) as client:
        set_web(client, True)
        tid, url = submit(client, pid, prompt=WEB_PROMPT)
        assert started.wait(8)
        running = client.get(url).raise_for_status().json()
        client.post(
            url + "/commands",
            json={
                "action": "cancel",
                "command_id": "stop",
                "expected_revision": running["revision"],
            },
        ).raise_for_status()
        release.set()
        view = observed(client, url, "canceled")
        assert view["external_sources"] == [] and sent == [WEB_QUERY]
        journal = calls(client, url)
        (external,) = [row for row in journal["calls"] if row["step"] == "external.1"]
        assert (external["state"], external["attempts"]) == ("unknown", 1)
        assert submit(client, pid, prompt=WEB_PROMPT)[0] == tid
        assert sent == [WEB_QUERY]


def test_web_off_then_on_during_plan_never_sends(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    started, release = Event(), Event()
    sent = []

    def decide(packet, _script):
        started.set()
        assert release.wait(10)
        return {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        }

    with loopback(
        tmp_path, counting_gateway(pid, [], ModelScript(decide), {"local": 0}), web=sent.append
    ) as client:
        set_web(client, True)
        _, url = submit(client, pid, prompt=WEB_PROMPT)
        assert started.wait(8)
        set_web(client, False)
        set_web(client, True)
        release.set()
        view = observed(client, url, "completed")
        assert view["reason"] == "web_search_revoked"
        assert view["external_sources"] == [] and sent == []


def test_web_provider_route_change_keeps_queued_request_unsent(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    original_sent, replacement_sent = [], []

    def original_lookup(query):
        original_sent.append(query)
        return [HIT]

    def replacement_lookup(query):
        replacement_sent.append(query)
        return [HIT]

    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        }
    )
    gate = counting_gateway(pid, [], script, {"local": 0})
    first_app = create_app(
        tmp_path,
        OpenAICompatibleModel(base_url="", model=""),
        runtime_v2=True,
        chat_gateway=gate,
        enabled_activities={"chat"},
        research_sources={"web": original_lookup},
        chat_tool_protocol=TEST_PROTOCOL,
    )
    first = TestClient(first_app, base_url=BASE)
    set_web(first, True)
    tid, url = submit(first, pid, prompt=WEB_PROMPT)
    assert first.get(url).json()["phase"] == "queued"
    first.close()
    replacement = counting_gateway(
        pid,
        [],
        ModelScript(
            lambda p, _s: {
                "action": "use_tool",
                "tool": "search_web_summaries",
                "arguments": {"query": WEB_QUERY},
                "source_required": False,
            }
        ),
        {"local": 0},
    )
    with loopback(tmp_path, replacement, web=replacement_lookup) as client:
        view = observed(client, url, "completed")
        assert view["reason"] == "web_search_not_allowed"
        assert view["external_sources"] == []
        assert original_sent == [] and replacement_sent == []


class OrdinalArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    ordinal: int = Field(ge=0, le=1)


def fixture_tool(state: dict) -> ToolDefinition:
    def visible(view: TurnView) -> bool:
        return view.material_count > 0 and view.history_count == 0 and not view.has_fixed_source

    def normalize(arguments: OrdinalArguments, context) -> dict:
        return arguments.model_dump()

    def restore(arguments: dict, context) -> dict:
        return arguments

    def execute(bound: BoundTool, execution) -> ToolResult:
        state["calls"] += 1
        ordinal = bound.arguments["ordinal"]

        def start(db, pid, editions, selected):
            mid, version = next(iter(editions.items()))
            rows = db.execute(
                """SELECT p.id,p.material_id,p.version FROM material_passages p
                   WHERE p.material_id=? AND p.version=? AND p.evidence_use='eligible'
                   ORDER BY p.rowid""",
                (mid, version),
            ).fetchall()
            row = rows[ordinal]
            passages = library.read_passages(
                db,
                pid,
                [mid],
                [
                    {
                        "id": row["id"],
                        "material_id": row["material_id"],
                        "version": row["version"],
                    }
                ],
            )
            ref = turn_evidence.reference(passages[0])
            if state.get("mode") == "fake":
                ref = ref | {"text_sha256": "0" * 64}
            if state.get("mode") == "foreign":
                ref = ref | {"material_id": "foreign"}
            return {"refs": [ref]}

        execution.read_tool(bound.slot, start)
        return ToolResult("read")

    return ToolDefinition(
        name="fixture_locator",
        version="1.0.0",
        description="测试专用受限选段定位，不访问网络。",
        parameters=OrdinalArguments,
        channel="read",
        visible=visible,
        normalize=normalize,
        restore=restore,
        execute=execute,
    )


def test_third_tool_is_a_real_registered_implementation(tmp_path):
    pid, doc, _ = setup(tmp_path, "甲段：蓝箱编号为青一。\n\n乙段：红箱编号为朱二。")
    counts = {"local": 0}
    state = {"calls": 0}
    plan = ["tool", "answer"]

    def decide(packet, _script):
        action = plan.pop(0)
        if action == "tool":
            return {
                "action": "use_tool",
                "tool": "fixture_locator",
                "arguments": {"ordinal": 1},
                "source_required": False,
            }
        return {"action": "answer", "source_required": True}

    script = ModelScript(decide)
    sent = []
    with loopback(
        tmp_path,
        counting_gateway(pid, [doc["id"]], script, counts),
        web=sent.append,
        extra=(fixture_tool(state),),
    ) as client:
        _, url = submit(client, pid, doc)
        view = observed(client, url, "completed")
        assert state["calls"] == 1 and counts["local"] == 0 and sent == []
        assert view["sources"][0]["quote"] == "乙段：红箱编号为朱二。"
        journal = calls(client, url)
        (search,) = [row for row in journal["calls"] if row["step"] == "read.1"]
        assert (search["state"], search["attempts"]) == ("completed", 1)
        assert journal["evidence"][0]["passage_id"] == view["sources"][0]["passage_id"]
        assert "fixture_locator" not in Path("src/study_route/activities/chat_turn.py").read_text()
        assert "fixture_locator" not in Path("src/study_route/agent/chat_model.py").read_text()
    # A fresh submission after removing the registration only guesses the name.
    bare = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "fixture_locator",
            "arguments": {"ordinal": 1},
            "source_required": False,
        }
    )
    with loopback(tmp_path, counting_gateway(pid, [doc["id"]], bare, counts)) as client:
        _, url = submit(client, pid, doc, key="unregistered")
        view = observed(client, url, "completed")
        assert view["reason"] == "missing_evidence" and view["sources"] == []
        assert state["calls"] == 1 and counts["local"] == 0
        journal = calls(client, url)
        assert not any(
            row["step"] != "search.seed" and row["step"].startswith(("search", "external"))
            for row in journal["calls"]
        ), journal


def test_third_tool_uses_bound_ordinal_to_select_each_paragraph(tmp_path):
    paragraphs = ["甲段：青箱编号为甲一。", "乙段：朱箱编号为乙二。"]
    pid, doc, _ = setup(tmp_path, "\n\n".join(paragraphs))
    counts = {"local": 0}
    state = {"calls": 0}
    sent = []

    def plan_with(ordinal):
        def plan(packet, _script):
            if packet["passages"]:
                return {"action": "answer", "source_required": True}
            return {
                "action": "use_tool",
                "tool": "fixture_locator",
                "arguments": {"ordinal": ordinal},
                "source_required": False,
            }

        return plan

    for ordinal, expected in enumerate(paragraphs):
        script = ModelScript(plan_with(ordinal))
        with loopback(
            tmp_path,
            counting_gateway(pid, [doc["id"]], script, counts),
            web=sent.append,
            extra=(fixture_tool(state),),
        ) as client:
            _, url = submit(
                client,
                pid,
                doc,
                key=f"ordinal-{ordinal}",
                session_id=f"ordinal-{ordinal}",
            )
            view = observed(client, url, "completed")
            assert state["calls"] == ordinal + 1
            assert counts["local"] == 0 and sent == []
            (source,) = view["sources"]
            assert source["quote"] == expected
            journal = calls(client, url)
            (search,) = [row for row in journal["calls"] if row["step"] == "read.1"]
            assert (search["state"], search["attempts"]) == ("completed", 1)
            assert len(journal["evidence"]) == 1
            assert journal["evidence"][0]["passage_id"] == source["passage_id"]
            assert journal["evidence"][0]["summary"] == expected
            assert not any(row["step"] == "external.1" for row in journal["calls"])


@pytest.mark.parametrize("mode", ["fake", "foreign"])
def test_third_tool_forged_or_foreign_evidence_is_blocked_before_ledger(tmp_path, mode):
    pid, doc, _ = setup(tmp_path, "甲段：蓝箱编号为青一。\n\n乙段：红箱编号为朱二。")
    counts = {"local": 0}
    state = {"calls": 0, "mode": mode}
    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "fixture_locator",
            "arguments": {"ordinal": 1},
            "source_required": False,
        }
    )
    with loopback(
        tmp_path,
        counting_gateway(pid, [doc["id"]], script, counts),
        extra=(fixture_tool(state),),
    ) as client:
        _, url = submit(client, pid, doc)
        view = observed(client, url, "failed")
        assert view["reason"] == "scope_changed" and view["sources"] == []
        assert state["calls"] == 1 and counts["local"] == 0
        assert "answer" not in script.stages and "verify" not in script.stages
        journal = calls(client, url)
        assert journal["evidence"] == []
        assert not any(row["step"].startswith("read.") for row in journal["calls"])


def test_search_and_read_use_distinct_slots(tmp_path):
    pid, doc, _ = setup(tmp_path, "甲段：蓝箱编号为青一。\n\n乙段：红箱编号为朱二。")
    counts = {"local": 0}
    state = {"calls": 0}
    plan = ["production", "fixture", "answer"]

    def decide(packet, _script):
        action = plan.pop(0)
        if action == "production":
            return {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "月标"},
                "source_required": False,
            }
        if action == "fixture":
            return {
                "action": "use_tool",
                "tool": "fixture_locator",
                "arguments": {"ordinal": 1},
                "source_required": False,
            }
        return {"action": "answer", "source_required": True}

    script = ModelScript(decide)
    with loopback(
        tmp_path,
        counting_gateway(pid, [doc["id"]], script, counts),
        extra=(fixture_tool(state),),
    ) as client:
        _, url = submit(client, pid, doc, prompt="请说明月标和乙段。")
        view = observed(client, url, "completed")
        assert counts["local"] == 1 and state["calls"] == 1
        journal = calls(client, url)
        rows = [row for row in journal["calls"] if row["step"].startswith(("search.", "read."))]
        assert [(row["step"], row["attempts"]) for row in rows] == [
            ("search.1", 1),
            ("read.1", 1),
        ]
        assert len(view["sources"]) >= 1


@pytest.mark.parametrize(("budget", "expected"), [(2, "completed"), (1, "failed")])
def test_local_retry_after_failure_respects_remaining_physical_budget(
    tmp_path, budget, expected, monkeypatch
):
    pid, doc, _ = setup(tmp_path, "甲段：蓝箱编号为青一。\n\n乙段：红箱编号为朱二。")
    counts = {"local": 0}
    search = ChatGateway.search
    attempts = []

    def fails_once(self, *args):
        attempts.append(1)
        if len(attempts) == 1:
            raise Failure("execution_failed")
        return search(self, *args)

    monkeypatch.setattr(ChatGateway, "search", fails_once)
    script = ModelScript(
        lambda packet, _s: (
            {"action": "answer", "source_required": True}
            if packet["searches"]
            else {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "朱二"},
                "source_required": False,
            }
        )
    )
    gate = counting_gateway(pid, [doc["id"]], script, counts)
    gate = replace(gate, max_searches=budget)
    with loopback(tmp_path, gate) as client:
        _, url = submit(client, pid, doc)
        first = observed(client, url, "failed")
        assert first["reason"] == "execution_failed"
        assert "retry" in first["allowed_actions"]
        client.post(
            url + "/commands",
            json={
                "action": "retry",
                "command_id": "retry-local",
                "expected_revision": first["revision"],
            },
        ).raise_for_status()
        view = observed(client, url, expected)
        journal = calls(client, url)
        (search,) = [row for row in journal["calls"] if row["step"] == "search.1"]
        if budget == 2:
            assert view["sources"][0]["quote"] == "乙段：红箱编号为朱二。"
            assert (search["state"], search["attempts"]) == ("completed", 2)
        else:
            assert view["reason"] == "budget_exhausted"
            assert (search["state"], search["attempts"]) == ("failed", 1)


def test_plan_cannot_borrow_another_binding_or_an_orphan_slot():
    class Args(BaseModel):
        model_config = ConfigDict(strict=True, extra="forbid")
        query: str = Field(min_length=1, max_length=240)

    def definition(name):
        return ToolDefinition(
            name=name,
            version="1.0.0",
            description="合成工具。",
            parameters=Args,
            channel="local",
            visible=lambda view: True,
            normalize=lambda arguments, context: {"query": arguments.query},
            restore=lambda arguments, context: {"query": arguments["query"]},
            execute=lambda bound, execution: ToolResult("local"),
        )

    catalog = ToolCatalog((definition("first_tool"), definition("second_tool")))
    prior = BoundTool(
        tool="first_tool",
        version="1.0.0",
        channel="local",
        slot="search.1",
        arguments={"query": "A"},
        plan_arguments={"query": "A"},
    )
    context = BindContext(view=TurnView(), prompt="", prior=(prior,), max_local_starts=2)
    with pytest.raises(ToolInputInvalid):
        catalog.restore(
            {
                "tool": "second_tool",
                "tool_version": "1.0.0",
                "channel": "local",
                "slot": "search.1",
                "arguments": {"query": "B"},
            },
            context,
        )

    class Orphan:
        def plan_checkpoints(self):
            return []

        def local_slots(self):
            return [{"step": "search.1", "state": "completed", "attempts": 1}]

    with pytest.raises(Failure):
        _audit_tool_slots(Orphan(), catalog, 1, "")


def _chat_child(root, pid, mids, sock, scenario, local_count, plan_count):
    def respond(request):
        packet = json.loads(json.loads(request.content)["messages"][-1]["content"])
        if packet["stage"] == "plan":
            with plan_count.get_lock():
                plan_count.value += 1
            if not packet["searches"]:
                body = {
                    "action": "use_tool",
                    "tool": "search_materials",
                    "arguments": {"query": "月标"},
                    "source_required": False,
                }
            elif packet.get("clarification") is None:
                body = {
                    "action": "clarify",
                    "source_required": True,
                    "question": "请指明要核对哪一版合成规程？",
                }
            else:
                body = {"action": "answer", "source_required": True}
        elif packet["stage"] == "answer":
            body = _answer_body(packet)
        else:
            body = _verify_body(packet)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(body, ensure_ascii=False)},
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    class Counting(ChatGateway):
        def search(self, db, project_id, editions, prompt):
            with local_count.get_lock():
                local_count.value += 1
            return super().search(db, project_id, editions, prompt)

    gate = Counting(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(respond),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(mids)},
    )
    app = create_app(
        root,
        OpenAICompatibleModel(base_url="", model=""),
        runtime_v2=True,
        chat_gateway=gate,
        enabled_activities={"chat"},
        research_sources={},
        chat_tool_protocol=TEST_PROTOCOL,
    )
    uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none")).run(
        sockets=[sock]
    )


@contextmanager
def chat_process(root, pid, mids, *, scenario="wait"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        local_count = CTX.Value("i", 0)
        plan_count = CTX.Value("i", 0)
        proc = CTX.Process(
            target=_chat_child,
            args=(root, pid, tuple(mids), sock, scenario, local_count, plan_count),
        )
        proc.start()
        try:
            with httpx.Client(base_url=base, timeout=15, trust_env=False) as client:
                deadline = monotonic() + 20
                while proc.is_alive() and monotonic() < deadline:
                    try:
                        client.get("/api/projects").raise_for_status()
                        break
                    except httpx.ConnectError:
                        sleep(0.03)
                yield client, proc, local_count, plan_count
        finally:
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
            if proc.is_alive():
                proc.kill()
            proc.join(10)
            proc.close()


@pytest.mark.parametrize("change", ["same", "new_edition", "revoked"])
def test_two_process_wait_resumes_without_rerunning_search(tmp_path, change):
    pid, doc, _ = setup(tmp_path)
    with chat_process(tmp_path, pid, [doc["id"]]) as (first, proc, local, plans):
        tid, url = submit(first, pid, doc)
        wait = observed(first, url, "waiting_input")
        assert local.value == 1 and plans.value == 2
        assert wait["question"]
        journal = calls(first, url)
        (search,) = [row for row in journal["calls"] if row["step"] == "search.1"]
        assert (search["state"], search["attempts"]) == ("completed", 1)
        proc.terminate()
        proc.join(5)
    if change == "new_edition":
        with TestClient(
            create_app(tmp_path, OpenAICompatibleModel(base_url="", model=""), research_sources={}),
            base_url=BASE,
        ) as client:
            newer = upload(client, pid, "新规程允许空载启动。", doc["name"])
            assert newer["id"] == doc["id"] and newer["version"] != doc["version"]
    mids = [] if change == "revoked" else [doc["id"]]
    with chat_process(tmp_path, pid, mids, scenario="resume") as (second, _, local2, plans2):
        second.post(
            url + "/commands",
            json={
                "action": "answer",
                "command_id": "reply",
                "expected_revision": wait["revision"],
                "wait_id": wait["wait_id"],
                "answer": "只核对积水时是否允许启动。",
            },
        ).raise_for_status()
        if change == "same":
            view = observed(second, url, "completed")
            assert view["sources"][0]["quote"] == NOTE
            assert local2.value == 0 and plans2.value == 1
        else:
            view = observed(second, url, "failed")
            assert view["reason"] == (
                "scope_changed" if change == "new_edition" else "egress_denied"
            )
            assert local2.value == 0 and plans2.value == 0
        journal = calls(second, url)
        (search,) = [row for row in journal["calls"] if row["step"] == "search.1"]
        assert (search["state"], search["attempts"]) == ("completed", 1)


def _duplicate_plan(packet, _script):
    if len(packet["searches"]) == 2:
        return {"action": "answer", "source_required": True}
    return {
        "action": "use_tool",
        "tool": "search_materials",
        "arguments": {"query": "月标"},
        "source_required": False,
    }


def _duplicate_child(root, pid, mids, sock, pause, entered, release, lease, stages, local_count):
    class Counting(ChatGateway):
        def search(self, db, project_id, editions, prompt):
            with local_count.get_lock():
                local_count.value += 1
            return super().search(db, project_id, editions, prompt)

    def respond(request):
        packet = json.loads(json.loads(request.content)["messages"][-1]["content"])
        if packet["stage"] == "plan":
            with stages.get_lock():
                stages[0] += 1
            body = _duplicate_plan(packet, None)
        elif packet["stage"] == "answer":
            with stages.get_lock():
                stages[1] += 1
            body = _answer_body(packet)
        else:
            with stages.get_lock():
                stages[2] += 1
            body = _verify_body(packet)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(body, ensure_ascii=False)},
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    gate = Counting(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(respond),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(mids)},
    )
    if pause:
        # Hold at the answer path after plan.2 is checkpointed but before the answer
        # stage starts. The parent kills this process here, so no answer dispatch is
        # ever recorded.
        from study_route.activities import chat_turn as chat_turn_module

        original = chat_turn_module._finish
        armed = {"value": True}

        def held(*args, **kwargs):
            if armed["value"]:
                armed["value"] = False
                entered.set()
                release.wait(30)
                # Die at the fault point: plan.2 is durable, no answer was dispatched.
                os._exit(17)
            return original(*args, **kwargs)

        chat_turn_module._finish = held
    app = create_app(
        root,
        OpenAICompatibleModel(base_url="", model=""),
        runtime_v2=True,
        chat_gateway=gate,
        enabled_activities={"chat"},
        research_sources={},
        chat_tool_protocol=TEST_PROTOCOL,
        runtime_lease_seconds=lease,
    )
    uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none")).run(
        sockets=[sock]
    )


@contextmanager
def duplicate_process(root, pid, mids, *, pause, lease=30):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        entered, release = CTX.Event(), CTX.Event()
        stages, local_count = CTX.Array("i", 3), CTX.Value("i", 0)
        proc = CTX.Process(
            target=_duplicate_child,
            args=(
                root,
                pid,
                tuple(mids),
                sock,
                pause,
                entered,
                release,
                lease,
                stages,
                local_count,
            ),
        )
        proc.start()
        try:
            with httpx.Client(base_url=base, timeout=15, trust_env=False) as client:
                deadline = monotonic() + 20
                while proc.is_alive() and monotonic() < deadline:
                    try:
                        client.get("/api/projects").raise_for_status()
                        break
                    except httpx.ConnectError:
                        sleep(0.03)
                yield client, proc, entered, release, stages, local_count
        finally:
            release.set()
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
            if proc.is_alive():
                proc.kill()
            proc.join(10)
            proc.close()


def test_repeated_plan_after_process_restart_uses_the_same_answer_path(tmp_path):
    pid, doc, _ = setup(tmp_path)
    control_counts = {"local": 0}
    control = ModelScript(_duplicate_plan)
    with loopback(
        tmp_path, counting_gateway(pid, [doc["id"]], control, control_counts), lease=30
    ) as client:
        _, control_url = submit(client, pid, doc, key="control", session_id="control")
        control_view = observed(client, control_url, "completed")
        control_calls = calls(client, control_url)
        assert control_counts["local"] == 2
        assert [row["step"] for row in control_calls["calls"]] == [
            "plan.0",
            "search.1",
            "plan.1",
            "search.2",
            "plan.2",
            "answer",
            "verify",
        ]

    with duplicate_process(tmp_path, pid, [doc["id"]], pause=True) as (
        first,
        proc,
        entered,
        release,
        stages,
        local_count,
    ):
        tid, url = submit(first, pid, doc, key="interrupted", session_id="interrupted")
        assert entered.wait(10)
        # The fault point is after plan.2 committed and before any answer dispatch.
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute("SELECT phase FROM runtime_turns WHERE id=?", (tid,)).fetchone()[0]
                == "running"
            )
            by_step = {
                row["step"]: dict(row)
                for row in db.execute(
                    "SELECT step,state,attempts FROM runtime_calls WHERE turn_id=?", (tid,)
                )
            }
        assert (by_step["search.1"]["state"], by_step["search.1"]["attempts"]) == (
            "completed",
            1,
        )
        assert (by_step["plan.1"]["state"], by_step["plan.1"]["attempts"]) == (
            "completed",
            1,
        )
        assert "answer" not in by_step and by_step["plan.2"]["state"] == "completed"
        assert stages[0] == 3 and local_count.value == 2
        release.set()
        proc.join(10)
        assert proc.exitcode == 17
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (tid,))
        route = db.execute(
            "SELECT route_id FROM runtime_gateway_scopes WHERE turn_id=?", (tid,)
        ).fetchone()[0]
    assert route.startswith("toolplan-")

    with duplicate_process(tmp_path, pid, [doc["id"]], pause=False) as (
        second,
        _proc,
        _entered,
        _release,
        resumed_stages,
        resumed_local,
    ):
        assert submit(second, pid, doc, key="interrupted", session_id="interrupted") == (
            tid,
            url,
        )
        view = observed(second, url, "completed")
        assert resumed_stages[0] == 0
        assert (resumed_stages[1], resumed_stages[2]) == (1, 1)
        assert resumed_local.value == 0
        journal = calls(second, url)
        assert [row["step"] for row in journal["calls"]] == [
            "plan.0",
            "search.1",
            "plan.1",
            "search.2",
            "plan.2",
            "answer",
            "verify",
        ]
        assert all(row["attempts"] == 1 for row in journal["calls"])
        assert view["sources"] == control_view["sources"]
        assert [row["step"] for row in journal["calls"]] == [
            row["step"] for row in control_calls["calls"]
        ]
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT route_id FROM runtime_gateway_scopes WHERE turn_id=?", (tid,)
                ).fetchone()[0]
                == route
            )


def _drill_child(root, pid, mids, sock, accepting, block_prompt, started, release, counters):
    """Serve the current protocol and optionally pause the first plan after dispatch."""

    def respond(request):
        packet = json.loads(json.loads(request.content)["messages"][-1]["content"])
        if packet["stage"] == "plan":
            with counters.get_lock():
                counters[0] += 1
            if block_prompt and packet["prompt"] == block_prompt and not packet["searches"]:
                started.set()
                assert release.wait(30)
            assert packet["tool_protocol"] == 3
            body = local_answer(packet) if not packet["searches"] else answer_plan(packet, None)
        elif packet["stage"] == "answer":
            with counters.get_lock():
                counters[1] += 1
            body = _answer_body(packet)
        else:
            with counters.get_lock():
                counters[2] += 1
            body = _verify_body(packet)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(body, ensure_ascii=False)},
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    class Counting(ChatGateway):
        def search(self, db, project_id, editions, prompt):
            with counters.get_lock():
                counters[3] += 1
            return super().search(db, project_id, editions, prompt)

    gate = Counting(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(respond),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(mids)},
    )
    inert = OpenAICompatibleModel(base_url="", model="")
    options = {
        "chat_gateway": gate,
        "enabled_activities": {"chat"},
        "research_sources": {},
        "runtime_lease_seconds": 60,
    }
    app = create_app(root, inert, runtime_v2=accepting, **options)
    uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", ws="none")).run(
        sockets=[sock]
    )


@contextmanager
def drill_process(root, pid, mids, *, accepting=True, block_prompt=None):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        started, release = CTX.Event(), CTX.Event()
        counters = CTX.Array("i", 4)
        proc = CTX.Process(
            target=_drill_child,
            args=(
                root,
                pid,
                tuple(mids),
                sock,
                accepting,
                block_prompt,
                started,
                release,
                counters,
            ),
        )
        proc.start()
        try:
            with httpx.Client(base_url=base, timeout=15, trust_env=False) as client:
                deadline = monotonic() + 20
                while proc.is_alive() and monotonic() < deadline:
                    try:
                        client.get("/api/projects").raise_for_status()
                        break
                    except httpx.ConnectError:
                        sleep(0.03)
                yield client, proc, started, release, counters
        finally:
            release.set()
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
            if proc.is_alive():
                proc.kill()
            proc.join(10)
            proc.close()


def drill_body(doc, key, prompt):
    return {
        "activity": "chat",
        "request_id": key,
        "prompt": prompt,
        "session_id": key,
        "tools": ["materials"],
        "material_ids": [doc["id"]],
        "editions": {doc["id"]: doc["version"]},
    }


def test_current_workers_share_one_inflight_chat_and_its_receipt(tmp_path):
    pid, doc, _ = setup(tmp_path)
    path = f"/api/projects/{pid}/runs/activity"
    body = drill_body(doc, "shared-send", DRILL_WINDOW)
    with drill_process(tmp_path, pid, [doc["id"]], block_prompt=DRILL_WINDOW) as (
        owner,
        _,
        started,
        release,
        owner_counts,
    ):
        tid = owner.post(path, json=body).raise_for_status().json()["run_id"]
        assert started.wait(10)
        url = f"/api/v2/projects/{pid}/turns/{tid}"
        with drill_process(tmp_path, pid, [doc["id"]]) as (peer, _, _, _, peer_counts):
            before = peer.get(url).raise_for_status().json()
            assert before["phase"] == "running"
            assert peer.post(path, json=body).raise_for_status().json()["run_id"] == tid
            assert (
                peer.get(path + "/receipts/shared-send").raise_for_status().json()["run_id"] == tid
            )
            release.set()
            done = observed(peer, url, "completed")
            assert done["text"] == done["sources"][0]["quote"] == NOTE
            assert done["sources"][0]["material_id"] == doc["id"]
            journal = calls(peer, url)
            assert [(row["step"], row["attempts"]) for row in journal["calls"]] == [
                ("plan.0", 1),
                ("search.1", 1),
                ("plan.1", 1),
                ("answer", 1),
                ("verify", 1),
            ]
            assert peer.post(path, json=body).raise_for_status().json()["run_id"] == tid
            assert calls(peer, url) == journal
            assert tuple(owner_counts) == (2, 1, 1, 1)
            assert tuple(peer_counts) == (0, 0, 0, 0)


def test_paused_chat_refuses_new_admissions_and_keeps_current_receipt(tmp_path):
    pid, doc, _ = setup(tmp_path)
    path = f"/api/projects/{pid}/runs/activity"
    turns = f"/api/v2/projects/{pid}/turns"
    body = drill_body(doc, "seed", PROMPT)
    with drill_process(tmp_path, pid, [doc["id"]]) as (client, _, _, _, counts):
        tid = client.post(path, json=body).raise_for_status().json()["run_id"]
        url = turns + "/" + tid
        assert observed(client, url, "completed")["sources"][0]["quote"] == NOTE
        journal = calls(client, url)
        assert tuple(counts) == (2, 1, 1, 1)
    with drill_process(tmp_path, pid, [doc["id"]], accepting=False) as (paused, _, _, _, counts):
        assert (
            paused.post(
                turns, json={"capability": "chat", "submission_id": "native", "prompt": PROMPT}
            ).status_code
            == 403
        )
        assert paused.post(path, json=drill_body(doc, "ordinary", PROMPT)).status_code == 403
        for key in ("ordinary", "native"):
            assert paused.get(path + "/receipts/" + key).status_code == 404
        assert paused.post(path, json=body).raise_for_status().json()["run_id"] == tid
        assert calls(paused, url) == journal
        assert tuple(counts) == (0, 0, 0, 0)
        with closing(connect(tmp_path)) as db:
            activities = db.execute(
                "SELECT id,engine_version FROM activity_runs WHERE project_id=?", (pid,)
            )
            assert [tuple(row) for row in activities] == [(tid, 2)]
            turns = db.execute("SELECT id FROM runtime_turns WHERE project_id=?", (pid,))
            assert [row[0] for row in turns] == [tid]


def test_local_all_empty_results_stay_a_known_gap(tmp_path):
    pid, doc, _ = setup(tmp_path)
    counts = {"local": 0}
    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_materials",
            "arguments": {"query": "不存在的合成词"},
            "source_required": False,
        }
    )
    with loopback(tmp_path, counting_gateway(pid, [doc["id"]], script, counts)) as client:
        _, url = submit(client, pid, doc)
        view = observed(client, url, "completed")
        assert view["reason"] == "missing_evidence" and view["sources"] == []
        journal = calls(client, url)
        (search,) = [row for row in journal["calls"] if row["step"] == "search.1"]
        assert (search["state"], search["attempts"]) == ("completed", 1)
        assert journal["evidence"] == [] and counts["local"] == 2


@pytest.mark.parametrize("mode", ["bad_id", "bad_quote", "link"])
def test_web_wrong_identity_quote_or_model_link_never_publishes(tmp_path, mode):
    pid, _, _ = setup(tmp_path, None)
    sent = []

    def lookup(query):
        sent.append(query)
        return [HIT]

    def answer(packet):
        hit = packet["web_evidence"][0]
        if mode == "bad_id":
            return {
                "text": QUOTE,
                "citations": [{"web_id": "web-99", "quote": QUOTE}],
            }
        if mode == "bad_quote":
            return {
                "text": QUOTE,
                "citations": [{"web_id": hit["id"], "quote": "not in summary"}],
            }
        return {
            "text": "see https://model.example/claimed",
            "citations": [{"web_id": hit["id"], "quote": QUOTE}],
        }

    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        },
        answer=answer,
    )
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0}), web=lookup) as client:
        set_web(client, True)
        _, url = submit(client, pid, prompt=WEB_PROMPT)
        view = observed(client, url, "completed")
        assert view["reason"] == "unverified_evidence" and view["external_sources"] == []
        assert sent == [WEB_QUERY] and "verify" not in script.stages
        journal = calls(client, url)
        (external,) = [row for row in journal["calls"] if row["step"] == "external.1"]
        assert (external["state"], external["attempts"]) == ("completed", 1)


def test_web_lost_lease_after_provider_received_keeps_one_send(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    started, release = Event(), Event()
    sent = []

    def lookup(query):
        sent.append(query)
        started.set()
        assert release.wait(10)
        return [HIT]

    script = ModelScript(
        lambda packet, _s: {
            "action": "use_tool",
            "tool": "search_web_summaries",
            "arguments": {"query": WEB_QUERY},
            "source_required": False,
        }
    )
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0}), web=lookup) as client:
        set_web(client, True)
        tid, url = submit(client, pid, prompt=WEB_PROMPT)
        assert started.wait(8)
        with closing(connect(tmp_path)) as db, db:
            db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (tid,))
        view = observed(client, url, "reconciliation_required")
        release.set()
        sleep(0.2)
        assert client.get(url).json()["phase"] == "reconciliation_required"
        assert view["external_sources"] == [] and sent == [WEB_QUERY]
        journal = calls(client, url)
        (external,) = [row for row in journal["calls"] if row["step"] == "external.1"]
        assert (external["state"], external["attempts"]) == ("unknown", 1)
        assert submit(client, pid, prompt=WEB_PROMPT)[0] == tid
        assert sent == [WEB_QUERY]


def test_saved_plan_cannot_borrow_an_occupied_local_slot(tmp_path):
    pid, doc, _ = setup(tmp_path)
    counts = {"local": 0}

    def decide(packet, _script):
        if not packet["searches"]:
            return {
                "action": "use_tool",
                "tool": "search_materials",
                "arguments": {"query": "月标"},
                "source_required": False,
            }
        return {
            "action": "clarify",
            "source_required": True,
            "question": "请指明要核对哪一版合成规程？",
        }

    with loopback(
        tmp_path, counting_gateway(pid, [doc["id"]], ModelScript(decide), counts)
    ) as client:
        tid, url = submit(client, pid, doc)
        wait = observed(client, url, "waiting_input")
        assert counts["local"] == 1
    borrowed = {
        "action": "use_tool",
        "source_required": True,
        "tool_protocol": TEST_PROTOCOL,
        "tool": "search_materials",
        "tool_version": "1.0.0",
        "channel": "local",
        "slot": "search.1",
        "arguments": {"query": "另一组参数"},
    }
    with closing(connect(tmp_path)) as db, db:
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts,max_tokens,usage,checkpoint)
               VALUES(?,?,'completed',1,1,0,'{}',?)""",
            (tid, "plan.2", json.dumps(borrowed, ensure_ascii=False)),
        )
    with loopback(
        tmp_path,
        counting_gateway(
            pid,
            [doc["id"]],
            ModelScript(lambda packet, _s: {"action": "answer", "source_required": True}),
            counts,
        ),
    ) as client:
        client.post(
            url + "/commands",
            json={
                "action": "answer",
                "command_id": "reply",
                "expected_revision": wait["revision"],
                "wait_id": wait["wait_id"],
                "answer": "只核对积水时是否允许启动。",
            },
        ).raise_for_status()
        view = observed(client, url, "failed")
        assert view["reason"] == "model_output_invalid" and view["sources"] == []
        assert counts["local"] == 1
        journal = calls(client, url)
        (search,) = [row for row in journal["calls"] if row["step"] == "search.1"]
        assert (search["state"], search["attempts"]) == ("completed", 1)
        assert not any(row["step"] == "search.2" for row in journal["calls"])
        assert journal["evidence"][0]["summary"] == NOTE


@pytest.fixture
def prior_chat_database(tmp_path):
    fixture = Path(__file__).parent / "fixtures/chat_tool_planning"
    manifest = json.loads((fixture / "legacy.json").read_text())
    shutil.copyfile(fixture / "legacy.db", tmp_path / "zhibu.sqlite3")
    # Adapt only the synthetic test copy; product startup must not migrate a legacy data directory.
    with closing(connect(tmp_path)) as db, db:
        from library_fixture import mark_project_materials

        mark_project_materials(db)
    return manifest


@pytest.mark.parametrize("native", [False, True], ids=["public", "native"])
@pytest.mark.parametrize(
    ("action", "key"), [("answer", "local-waiting"), ("retry", "local-retryable")]
)
def test_old_chat_commands_refuse_before_writing(
    tmp_path, prior_chat_database, native, action, key
):
    pid = prior_chat_database["project_id"]
    tid = prior_chat_database["turns"][key]["turn_id"]
    script = ModelScript(answer_plan)
    with loopback(
        tmp_path, counting_gateway(pid, [], script, {"local": 0}), protocol=None
    ) as client:
        url = f"/api/v2/projects/{pid}/turns/{tid}"
        progress = f"/api/projects/{pid}/runs/activity/{tid}"
        turn = client.get(url).raise_for_status().json()
        public = client.get(progress).raise_for_status().json()
        assert turn["phase"] == ("waiting_input" if action == "answer" else "failed")
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT capability_version FROM runtime_turns WHERE id=?", (tid,)
                ).fetchone()[0]
                == 1
            )
            original = list(db.iterdump())
        command = {"action": action, "command_id": "repeat", "expected_revision": turn["revision"]}
        if action == "answer":
            command.update(wait_id=turn["wait_id"], answer="合成答复")
        if native:
            response = client.post(url + "/commands", json=command)
        elif action == "answer":
            response = client.post(
                progress + "/answer",
                json={"after": public["last_seq"], "answer": command["answer"]},
            )
        else:
            response = client.post(progress + "/retry", params={"after": public["last_seq"]})
        after = client.get(url).raise_for_status().json()
        with closing(connect(tmp_path)) as db:
            unchanged = list(db.iterdump()) == original
        assert (
            response.status_code,
            after["phase"],
            after["last_seq"] - turn["last_seq"],
            unchanged,
        ) == (409, turn["phase"], 0, True)
        assert response.json()["detail"] == "旧聊天不能继续，请新开对话"
        assert after == turn and client.get(progress).raise_for_status().json() == public
        if action == "answer":
            cancel = (
                client.post(
                    url + "/commands",
                    json={
                        "action": "cancel",
                        "command_id": "cancel",
                        "expected_revision": turn["revision"],
                    },
                )
                if native
                else client.post(progress + "/cancel")
            )
            cancel.raise_for_status()
            assert client.get(url).raise_for_status().json()["phase"] == "canceled"
        assert script.packets == []


def test_prior_capability_keeps_frozen_checkpoints_while_current_work_finishes(
    tmp_path, prior_chat_database
):
    manifest = prior_chat_database
    pid, turns = manifest["project_id"], manifest["turns"]
    ids = [v["turn_id"] for v in turns.values()]
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [], script, {"local": 0})

    def stored():
        with closing(connect(tmp_path)) as db:
            return {
                table: [
                    dict(row)
                    for row in db.execute(
                        f"SELECT * FROM {table} WHERE {column} IN (SELECT value FROM json_each(?)) ORDER BY rowid",
                        (json.dumps(ids),),
                    )
                ]
                for table, column in (
                    ("runtime_turns", "id"),
                    ("runtime_calls", "turn_id"),
                    ("runtime_events", "turn_id"),
                    ("runtime_commands", "turn_id"),
                )
            }

    before = stored()
    with loopback(tmp_path, gate, protocol=None) as client:
        tid, url = submit(client, pid, key="current-only", prompt="本次新聊天")
        assert observed(client, url, "completed")["text"] == "离线固定回答。"
        assert tid not in ids and script.stages == ["plan", "answer"]
        assert all(packet["prompt"] == "本次新聊天" for packet in script.packets)
        for key, phase in (
            ("local-queued", "queued"),
            ("local-waiting", "waiting_input"),
            ("local-retryable", "failed"),
            ("web-unknown", "reconciliation_required"),
        ):
            prior = (
                client.get(f"/api/v2/projects/{pid}/turns/" + turns[key]["turn_id"])
                .raise_for_status()
                .json()
            )
            assert prior["phase"] == phase
        after = stored()
        # The old fixture predates file citations. Compare every original column.
        for row in after["runtime_turns"]:
            assert row.pop("file_sources") == "[]"
        assert after == before


def test_unknown_model_receipt_is_not_resent_under_a_new_decoder(tmp_path):
    pid, _, _ = setup(tmp_path, None)

    def failing(_request):
        raise httpx.ReadTimeout(
            "synthetic model timeout", request=httpx.Request("POST", OFFLINE + "/chat/completions")
        )

    first = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(failing),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={},
    )
    with loopback(tmp_path, first) as client:
        _, url = submit(client, pid, prompt=PROMPT)
        view = observed(client, url, "reconciliation_required")
        assert view["reason"] == "external_result_unknown"
        journal = calls(client, url)
        (plan,) = [row for row in journal["calls"] if row["step"] == "plan.0"]
        assert (plan["state"], plan["attempts"]) == ("unknown", 1)
    second_script = ModelScript(lambda packet, _s: {"action": "answer", "source_required": False})
    second = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(second_script),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={},
    )
    with loopback(tmp_path, second) as client:
        assert client.get(url).json()["phase"] == "reconciliation_required"
        sleep(0.2)
        assert second_script.stages == []
        assert client.get(url + "/calls").json()["calls"] == journal["calls"]


@pytest.mark.parametrize(("action", "state"), [("answer", "awaiting_answer"), ("retry", "failed")])
def test_v1_chat_continuation_cannot_write_or_dispatch(tmp_path, monkeypatch, action, state):
    from unittest.mock import Mock

    from study_route.activities import jobs
    from study_route.api import activity_views

    pid, _, _ = setup(tmp_path, None)
    tid = "synthetic-v1"
    spec = jobs.Request(activity="chat", request_id=tid, prompt="合成旧问题")
    with closing(connect(tmp_path)) as db, db:
        db.execute(
            """INSERT INTO activity_runs(id,project_id,request_id,activity,spec,editions,state,output,engine_version)
               VALUES(?,?,?,'chat',?,'{}',?,?,1)""",
            (
                tid,
                pid,
                tid,
                spec.model_dump_json(),
                state,
                json.dumps({"kind": "clarification", "text": "合成澄清"}),
            ),
        )
        jobs.event(db, tid, state, "waiting" if action == "answer" else "failed")
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [], script, {"local": 0})
    # Observe scheduling at the API boundary without letting an obsolete worker run.
    dispatcher = Mock()
    monkeypatch.setattr(activity_views, "Thread", dispatcher)
    with loopback(tmp_path, gate) as client:
        base = f"/api/projects/{pid}/runs/activity/{tid}"
        before = client.get(base).raise_for_status().json()
        with closing(connect(tmp_path)) as db:
            original = list(db.iterdump())
        cursor = before["last_seq"]
        response = (
            client.post(base + "/answer", json={"answer": "合成答复", "after": cursor})
            if action == "answer"
            else client.post(base + "/retry", params={"after": cursor})
        )
        after = client.get(base).raise_for_status().json()
        with closing(connect(tmp_path)) as db:
            stored_answers = db.execute(
                "SELECT count(*) FROM chat_clarifications WHERE run_id=?", (tid,)
            ).fetchone()[0]
            unchanged = list(db.iterdump()) == original
        assert (
            response.status_code,
            after["state"],
            after["last_seq"],
            stored_answers,
            dispatcher.call_count,
        ) == (409, before["state"], cursor, 0, 0)
        assert response.json()["detail"] == "旧聊天不能继续，请新开对话"
        assert unchanged and after == before and not script.packets
        if action == "answer":
            assert client.post(base + "/cancel").raise_for_status().json()["state"] == "canceled"
        _, url = submit(client, pid, key="new-v2", prompt="新问题")
        assert observed(client, url, "completed")["text"]
        assert all(p["prompt"] == "新问题" for p in script.packets)
