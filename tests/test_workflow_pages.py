import importlib.util
import json
import logging
from contextlib import closing

import httpx
import pytest

from study_route.turns.questions import SubmissionConflict


def test_page_uses_consumed_event_cursor_and_allowlists_public_fields():
    assert importlib.util.find_spec("study_route.workflows"), "缺少双入口共用的安全事件投影"
    from study_route.workflows import make_page

    args = dict(
        kind="activity",
        run_id="a",
        state="completed",
        reason="PRIVATE-REASON",
        has_checkpoint=True,
        usage={"total_tokens": 8, "prompt_tokens": -3, "completion_tokens": True, "PRIVATE-KEY": 1},
        after=0,
        last_seq=101,
        events=[(i, "queued") for i in range(1, 101)],
    )
    page = make_page(**args)
    assert page.cursor == 100 and page.has_more and page.last_seq == 101
    assert page.usage == {"total_tokens": 8} and "PRIVATE" not in page.model_dump_json()
    with pytest.raises(SubmissionConflict):
        make_page(**(args | {"after": 102, "events": []}))
    with pytest.raises(ValueError):
        make_page(**(args | {"events": [(2, "running")]}))


@pytest.mark.parametrize("kind", ["study", "activity"])
def test_progress_and_diagnostics_exclude_provider_reasoning_secrets_and_prompts(
    tmp_path, caplog, kind
):
    from fastapi.testclient import TestClient
    from test_app import api
    from test_study_runs import observed, submission

    from study_route.activities.chat_turn import ChatGateway
    from study_route.agent.chat_model import ChatModelGateway
    from study_route.agent.runtime import OpenAICompatibleModel
    from study_route.app import create_app
    from study_route.db import connect

    secret = "SYNTHETIC-AUTH-DO-NOT-EXPOSE"
    reasoning = "SYNTHETIC-PRIVATE-REASONING"
    prompt = "SYNTHETIC-PRIVATE-PROMPT"
    calls = []

    def respond(request):
        assert request.headers["authorization"] == "Bearer " + secret
        calls.append(1)
        return httpx.Response(
            200,
            json={
                "usage": {"total_tokens": 9, reasoning: 99},
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": prompt,
                            "reasoning_content": reasoning,
                        },
                    }
                ],
            },
        )

    wire = dict(
        base_url="http://localhost/v1",
        api_key=secret,
        model="fixture",
        transport=httpx.MockTransport(respond),
    )
    with api(tmp_path) as setup:
        url, study = submission(setup)
    if kind == "study":
        harness = api(tmp_path, OpenAICompatibleModel(**wire))
    else:
        pid = url.rsplit("/", 1)[1]
        gateway = ChatGateway(
            model=ChatModelGateway(enabled=True, **wire),
            allowed_projects=frozenset({pid}),
            model_materials={pid: frozenset(study["material_ids"])},
        )
        harness = TestClient(
            create_app(tmp_path, runtime_v2=True, chat_gateway=gateway, research_sources={}),
            base_url="http://localhost",
        )
    with caplog.at_level(logging.INFO), harness as client:
        spec = (
            study | {"answer": prompt + " velocity changes when direction changes"}
            if kind == "study"
            else {
                "request_id": "activity",
                "activity": "chat",
                "prompt": prompt,
                "material_ids": study["material_ids"],
            }
        )
        start = client.post(url + "/runs/" + kind, json=spec).raise_for_status().json()
        path = url + "/runs/" + kind + "/" + start["run_id"]
        end = observed(client, path, "failed")
        assert calls == [1] and end["usage"] == {"total_tokens": 9}
        public = [
            start,
            end,
            client.get(path + "?after=1").json(),
            client.get(url + "/operations").json(),
            caplog.text,
        ]
        if kind == "activity":
            native = (
                url.replace("/api/projects/", "/api/v2/projects/") + "/turns/" + start["run_id"]
            )
            public += [
                client.get(native + "/calls").raise_for_status().json(),
                client.get(native + "/events").raise_for_status().json(),
            ]
        with closing(connect(tmp_path)) as db:
            for table in (
                ("study_run_events", "study_run_usage")
                if kind == "study"
                else ("activity_events", "activity_usage")
            ):
                public.append([list(row) for row in db.execute(f"SELECT * FROM {table}")])
        text = json.dumps(public, ensure_ascii=False)
        assert all(marker not in text for marker in (reasoning, secret, prompt))
