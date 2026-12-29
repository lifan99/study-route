"""Invited search with two authenticated spaces and no external network."""

import json
from dataclasses import replace

import httpx
import pytest
from test_activity_runs import observed, submit
from test_chat_tool_planning import ModelScript, scripted_model
from test_chat_web_sources import LINK, PROMPT, QUOTE, TITLE, plan_web, spec
from test_pilot_entry import grant, group, login, pilot
from test_runtime_kernel import project
from test_workspace_files import base

from study_route.activities.research import DEEPSEEK_SEARCH_URL, DeepSeekSearch
from study_route.pilot import service
from study_route.pilot.registry import report
from study_route.private_spaces import SummarySearch

SETTINGS = "/api/chat-settings"


def test_invited_summary_opt_in_is_per_space_and_cannot_enable_page_reads(tmp_path, monkeypatch):
    root, codes = group(tmp_path, mode="deepseek-flash")
    calls = []
    gate, price = service._model("offline", "", None)
    gate = replace(gate, model=scripted_model(ModelScript(plan_web)))
    monkeypatch.setattr(service, "_model", lambda *args: (gate, price))

    def search_for(subject):
        def broker(request):
            calls.append((subject, request.method, str(request.url), json.loads(request.content)))
            result = {"title": TITLE, "url": LINK, "summary": QUOTE, "content": "omit-full-body"}
            return httpx.Response(200, json={"results": [result]})

        return SummarySearch(DeepSeekSearch("synthetic-transport", httpx.MockTransport(broker)), 17)

    with pilot(root, search_for=search_for) as c:
        login(c, codes["sun"])
        pid = project(c)
        url = base(pid)
        revision = grant(c, pid)
        initial = c.get(SETTINGS).raise_for_status().json()
        assert initial["web_mode"] == "off"
        assert initial["web_search_available"] and not initial["web_fetch_available"]
        request = spec("one", PROMPT, tools=["web"], recipient_revision=revision)
        assert c.post(url + "/runs/activity", json=request).status_code == 403
        update = {"revision": initial["revision"], "web_mode": "public"}
        assert c.put(SETTINGS, json=update).status_code == 403
        update["web_mode"] = "summary"
        enabled = c.put(SETTINGS, json=update).raise_for_status().json()
        assert not calls
        run = submit(c, url, request)
        observed(c, run, "completed")
        assert calls == [
            (
                "sun",
                "POST",
                DEEPSEEK_SEARCH_URL,
                {"query": "North Quay", "count": 5, "need_content": False},
            )
        ]
        msg = c.get(url + "/chats/private-chat").raise_for_status().json()["messages"][0]
        assert msg["web_sources"][0]["url"] == LINK and "omit-full-body" not in str(msg)
        ledger = report(root)["students"]["sun"]
        assert ledger["charged"] == ledger["prompt_tokens"] + 2 * ledger["completion_tokens"] + 17
        assert ledger["held"] == 0
        assert submit(c, url, request) == run
        login(c, codes["moon"])
        assert c.get(SETTINGS).json()["web_mode"] == "off"
        login(c, codes["sun"])
        assert c.get(SETTINGS).json() == enabled
        c.put(
            SETTINGS, json={"revision": enabled["revision"], "web_mode": "off"}
        ).raise_for_status()
        assert (
            c.post(url + "/runs/activity", json=request | {"request_id": "next"}).status_code == 403
        )
        assert len(calls) == 1


def test_offline_trial_and_direct_provider_cannot_bypass_proxy_binding(tmp_path):
    root, _ = group(tmp_path)
    with pytest.raises(ValueError, match="本机演练"), pilot(root, search_for=lambda _: None):
        pytest.fail("offline trial accepted a search binding")

    with pytest.raises(ValueError, match="摘要代理"):
        SummarySearch(DeepSeekSearch("unused"), 17)
    with pytest.raises(ValueError, match="费用上界"):
        SummarySearch(DeepSeekSearch("unused", httpx.MockTransport(lambda request: None)), 0)
