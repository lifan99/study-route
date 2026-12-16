"""Selection, attachment and web boundaries at the workbench chat endpoint."""

import pytest
from chat_activity_client import chat_client, prepare_chat, search_index
from test_activity_runs import observed, submit
from test_chat_tool_planning import ModelScript, answer_plan, set_web
from test_chat_web_sources import PROMPT, QUOTE, ROW, plan_web, spec
from test_quiz_workflow import TEXT


@pytest.mark.parametrize(
    "prompt, answer",
    [
        ("What is a prime number?", "A prime number has exactly two positive divisors."),
        ("什么是隐喻？", "隐喻借一种事物来理解另一种事物。"),
    ],
)
def test_general_answers_need_no_lookup(tmp_path, prompt, answer):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(answer_plan, answer=lambda p: {"text": answer, "citations": []})
    queries = []
    with chat_client(tmp_path, url, script=script, web=queries.append) as c:
        run = submit(c, url, spec("general", prompt))
        observed(c, run, "completed")
        detail = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert (
            detail["text"] == answer
            and not detail["sources"]
            and not detail.get("external_sources")
        )
        assert script.stages == ["decide"] and not queries
        journal = c.get(
            run.replace("/api/projects/", "/api/v2/projects/").replace("/runs/activity/", "/turns/")
            + "/calls"
        ).json()
        assert not journal["evidence"] and all(
            r["step"] in {"plan.0", "answer"} for r in journal["calls"]
        )


@pytest.mark.parametrize("invented", [False, True])
def test_missing_source_cannot_publish_an_invented_reference(tmp_path, invented):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(
        answer_plan,
        answer=lambda _: (
            {"text": "Invented.", "citations": [{"passage_id": "missing", "quote": "X"}]}
            if invented
            else {"kind": "insufficient"}
        ),
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("absent", "According to my missing field notebook, who signed?"))
        observed(c, run, "completed")
        out = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert (
            out["kind"] == "insufficient_evidence"
            and not out["sources"]
            and "Invented" not in out["text"]
        )
        assert script.stages == ["decide"] * (1 if invented else 2)


@pytest.mark.parametrize(
    "material,attachment,web",
    [
        (True, False, False),
        (False, True, False),
        (False, False, True),
        (True, False, True),
        (False, True, True),
        (True, True, False),
        (True, True, True),
    ],
)
def test_chat_uses_only_authorized_input_kinds(tmp_path, material, attachment, web):
    url, quiz = prepare_chat(tmp_path)
    materials = quiz["material_ids"] if material else []

    def plan(packet, model):
        if web:
            return plan_web(packet, model)
        return search_index(packet, model) if material else answer_plan(packet, model)

    def from_attachment(packet):
        return {"text": packet["attachments"][0]["content"], "citations": []}

    script = ModelScript(plan, answer=from_attachment if attachment and not material else None)
    queries = []
    with chat_client(
        tmp_path,
        url,
        materials,
        script=script,
        private=attachment,
        web=lambda q: queries.append(q) or [ROW],
    ) as c:
        set_web(c, True)
        body = spec(
            "scope",
            PROMPT,
            tools=["materials", "web"] if web else ["materials"],
            material_ids=materials,
        )
        if attachment:
            body["attachment_ids"] = [
                c.post(
                    url + "/attachments?session_id=private-chat",
                    files={"file": ("note.txt", b"Locker seven.")},
                )
                .raise_for_status()
                .json()["id"]
            ]
        if web and (material or attachment):
            response = c.post(url + "/runs/activity", json=body)
            assert response.status_code == 403 and not queries and not script.packets
            return
        run = submit(c, url, body)
        observed(c, run, "completed")
        out = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert out["kind"] == "answer"
        if attachment and not material:
            assert out["text"] == "Locker seven."
        packet = script.packets[script.plan_calls - 1]
        assert ("Locker seven." in str(packet)) == attachment
        assert bool(packet["passages"]) == material
        assert queries == (["North Quay"] if web else [])
        assert [r["quote"] for r in out["sources"]] == ([TEXT] if material else [])
        assert [r["quote"] for r in out.get("external_sources", [])] == ([QUOTE] if web else [])
