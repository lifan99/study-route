"""Synthetic project with the real chat worker and a scripted HTTP model transport."""

from contextlib import closing, contextmanager
from dataclasses import replace

from fastapi.testclient import TestClient
from native_chat import NativeScript
from test_chat_tool_planning import ModelScript, answer_plan, counting_gateway
from test_quiz_workflow import setup_quiz
from test_runtime_kernel import BASE

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL


def prepare_chat(root):
    with TestClient(
        create_app(root, OpenAICompatibleModel(base_url="", model=""), research_sources={}),
        base_url=BASE,
    ) as client:
        return setup_quiz(client)


def search_index(packet, script):
    if packet["searches"] or packet.get("selected_passage"):
        return {"action": "answer", "source_required": True}
    return {
        "action": "use_tool",
        "tool": "search_materials",
        "arguments": {"query": "index"},
        "source_required": True,
    }


@contextmanager
def chat_client(
    root,
    url,
    materials=(),
    *,
    script=None,
    web=None,
    private=False,
    start_worker=True,
    gateway_options=None,
    **options,
):
    pid = url.rsplit("/", 1)[1]
    if script is None:
        script = ModelScript(search_index if materials else answer_plan)
    if isinstance(script, NativeScript):
        options.setdefault("chat_tool_protocol", NATIVE_TOOL_PROTOCOL)
    gate = counting_gateway(pid, materials, script, {"local": 0})
    if gateway_options:
        gate = replace(gate, **gateway_options)
    if private:
        gate = replace(gate, private_input_projects=frozenset({pid}))
    app = create_app(
        root,
        OpenAICompatibleModel(base_url="", model=""),
        runtime_v2=True,
        chat_gateway=gate,
        research_sources={"web": web} if web else {},
        **options,
    )
    client = TestClient(app, base_url=BASE)
    with client if start_worker else closing(client):
        yield client
