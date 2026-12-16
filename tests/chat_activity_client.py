"""Synthetic project with the real chat worker and a scripted HTTP model transport."""

from contextlib import closing, contextmanager
from dataclasses import replace

from fastapi.testclient import TestClient
from test_chat_tool_planning import ModelScript, answer_plan, counting_gateway
from test_quiz_workflow import setup_quiz
from test_runtime_kernel import BASE

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app


def prepare_chat(root):
    with TestClient(
        create_app(root, OpenAICompatibleModel(base_url="", model=""), research_sources={}),
        base_url=BASE,
    ) as client:
        return setup_quiz(client)


def search_index(packet, script):
    if packet["searches"] or packet.get("selected_passage"):
        return None
    return {"tool": "search_materials", "arguments": {"query": "index"}}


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


def continue_after_restart(c, url, *, session="private-chat", run=None):
    """Explicit user continuation through the same queue as the browser."""
    from test_task_api import command, listing

    matches = [
        task
        for task in listing(c, url, session)
        if task["pause_reason"] == "restart" and (not run or run.endswith(task["current_turn_id"]))
    ]
    (task,) = matches
    return (
        command(c, url, task, "resume", sid=session, command_id=f"resume-{task['revision']}")
        .raise_for_status()
        .json()
    )


def answer_wait(c, run, text, *, card=None, command="resolve"):
    if card is None:
        card = c.get(run).raise_for_status().json()["chat_runtime"]["pending"]
    (question,) = card["questions"]
    return c.post(
        run + "/tool-response",
        json=dict(
            command_id=command,
            kind="answer",
            wait_id=card["wait_id"],
            expected_revision=card["expected_revision"],
            answers=[dict(question_id=question["question_id"], option_ids=[], text=text)],
        ),
    )


def clarification(packet):
    return next(
        (
            r["data"]["answers"][0]["text"]
            for r in packet["tool_results"]
            if r["tool"] == "ask_user" and r["data"].get("answers")
        ),
        None,
    )
