"""Offline feasibility experiment. No HTTP ingress or public credential collection."""

from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

import httpx
from fastapi.testclient import TestClient
from test_chat_tool_planning import ModelScript, submit
from test_runtime_kernel import observed

from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app


def run_private_sample(root, who):
    """Each visitor is its own OS process, model instance, worker and data directory."""
    import os
    from tempfile import TemporaryDirectory

    # This is a disposable proof worker, not a shared application process.
    for name in tuple(os.environ):
        if name.startswith("STUDYROUTE_"):
            del os.environ[name]
    os.environ["STUDYROUTE_LOCAL_FOLDERS"] = "0"
    token = "synthetic-not-a-real-key-" + who
    recipient = "https://api.deepseek.com/v1"
    script = ModelScript(lambda packet, state: None)
    dispatches = []

    def mock_provider(req):
        assert req.url == httpx.URL(recipient + "/chat/completions")
        assert req.headers["authorization"] == "Bearer " + token
        dispatches.append(1)
        return script(req)

    transport = httpx.MockTransport(mock_provider)
    kwargs = dict(base_url=recipient, model="deepseek-flash", api_key=token, transport=transport)
    route = ChatGateway(
        model=ChatModelGateway(enabled=True, **kwargs), all_model_projects=True, open_admission=True
    )
    with TemporaryDirectory(dir=root, prefix="visitor-") as guestdir:
        from pathlib import Path

        data = Path(guestdir)
        app = create_app(
            data,
            model=OpenAICompatibleModel(**kwargs),
            chat_gateway=route,
            enabled_activities={"chat"},
            research_sources={},
            runtime_v2=True,
        )
        with TestClient(app, base_url="http://localhost") as client:
            status = client.get("/api/status").raise_for_status()
            assert token not in status.text
            assert status.json()["model_configured"] and status.json()["chat_model_configured"]
            pid = (
                client.post("/api/projects", json={"title": who, "goal": who})
                .raise_for_status()
                .json()["id"]
            )
            _, result = submit(client, pid, prompt="为什么会有影子？")
            final = observed(client, result, "completed")
            assert final["text"] == "离线固定回答。"
            titles = [p["title"] for p in client.get("/api/projects").raise_for_status().json()]
        # No visitor token gets written to the app's SQLite database or other workspace files.
        assert not any(token.encode() in f.read_bytes() for f in data.rglob("*") if f.is_file())
        assert dispatches
    return pid, titles


def test_two_visitors_use_independent_agent_processes_and_only_their_own_key(tmp_path):
    with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as pool:
        futures = [pool.submit(run_private_sample, tmp_path, name) for name in ("demo-A", "demo-B")]
        (a, first), (b, second) = [future.result(timeout=50) for future in futures]
    assert a != b
    assert first == ["demo-A", "默认工作区"] and second == ["demo-B", "默认工作区"]
    assert not list(tmp_path.iterdir())
