"""Plan receipts from the offline chat entry and their safe report projection."""

import json
from pathlib import Path

import pytest
from evaluation.fixed_model import simple
from evaluation.test_dialogue import exercise
from evaluation.test_journal import root as root
from evaluation.test_report import make_journal
from evaluation.test_report import observe as save_attempt

from evals import report
from evals.cases import load_bank
from evals.observations import receipt
from evals.profile import _digest
from evals.report import _behavior

PRIVATE = "secret-plan-filename.md"
ANSWER = {"action": "answer", "source_required": False}


@pytest.fixture(scope="module")
def chat_case():
    return next(case for case in load_bank(Path("evals/bank")) if case.case_id == "A01")


def observe(case, content, *, finish="stop"):
    body = {
        "choices": [{"finish_reason": finish, "message": {"content": content}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }
    return receipt(
        bytearray(json.dumps(body).encode()),
        {
            "stage": "plan",
            "tool_protocol": 3,
            "tools": [{"name": "list_files"}, {"name": "update_plan"}],
        },
        case,
        200,
        "",
        None,
    )


@pytest.mark.parametrize(
    ("content", "finish", "issue"),
    [
        (PRIVATE, "length", "invalid_envelope"),
        (PRIVATE, "stop", "invalid_json"),
        ('{"action":"answer","action":"answer"}', "stop", "invalid_json"),
        (json.dumps([PRIVATE]), "stop", "non_object"),
        (json.dumps(ANSWER | {"action": PRIVATE}), "stop", "plan_action"),
        (json.dumps(ANSWER | {"source_required": "false"}), "stop", "plan_source"),
        (json.dumps(ANSWER | {"update_plan": [PRIVATE]}), "stop", "plan_update"),
    ],
)
def test_invalid_plan_does_not_publish_bad_fields_or_drop_usage(chat_case, content, finish, issue):
    result = observe(chat_case, content, finish=finish)
    assert result["status"] == "invalid"
    assert result.get("plan_issue") == issue
    assert result["usage"]["total_tokens"] == 10
    assert PRIVATE not in json.dumps(result)
    assert not result.get("attached_plan")


def test_omitted_labels_never_count_as_plan_or_leak_into_journal(root, chat_case):
    def respond(packet):
        if packet["stage"] == "plan" and not packet["tool_results"]:
            return dict(
                action="use_tool",
                tool="list_files",
                arguments={},
                source_required=False,
                update_plan={"steps": [PRIVATE]},
            )
        return simple(packet)

    (turn,), events, _ = exercise(root, chat_case, respond)
    plan, _, answer = turn.responses
    assert plan["status"] == "ok" and plan["plan_issue"] == "plan_label_omitted"
    assert plan["attached_plan"] is False and answer.get("plan_issue") is None
    assert PRIVATE not in json.dumps(events)
    assert plan["accounting"] == "complete"


def behavior(responses):
    entry = dict(
        independent="pass",
        hints=0,
        autonomy_penalty=False,
        timing={"task": {"median_ms": 10}},
        input=7,
        output=3,
        unknown_usage=0,
    )
    return "\n".join(_behavior([dict(responses=responses, tools=[], product={})], entry))


def test_standalone_and_attached_updates_are_each_counted_once(chat_case):
    steps = {"steps": ["回答"]}
    standalone = dict(action="use_tool", tool="update_plan", arguments=steps, source_required=False)
    results = [
        observe(chat_case, json.dumps(plan))
        for plan in (standalone, ANSWER | {"update_plan": steps}, ANSWER)
    ]
    assert "提出 2 次计划更新" in behavior(results)
    assert "旧记录" not in behavior(results)


def test_historical_counts_are_lower_bounds():
    rows = [
        dict(stage="plan", action="use_tool", tool="update_plan", status="ok"),
        dict(stage="plan", action="answer", status="ok"),
        dict(stage="plan", action="update_plan", status="ok"),
        dict(stage="plan", action="use_tool", tool="update_plan", status="invalid"),
    ]
    lines = behavior(rows)
    assert "已确认提出 1 次计划更新" in lines and "旧记录" in lines


def test_report_only_shows_known_plan_diagnostics_for_authorized_turns(root, tmp_path):
    journal, bank = make_journal(root, ("G01",))
    save_attempt(journal, bank["G01"], 1, False)
    snapshot = journal.snapshot()
    events = {e["event"]: e["value"] for e in snapshot["attempts"][0]["events"]}
    fact = events["facts:G01-attempt-1"]
    fact["responses"] = [
        dict(stage="plan", step_id="plan.0", status="ok", plan_issue="plan_label_omitted"),
        dict(stage="plan", step_id="plan.1", status="invalid", plan_issue="invalid_json"),
        dict(stage="plan", step_id=PRIVATE, status="invalid", plan_issue=PRIVATE),
    ]

    def render(name):
        events["grading:seal"]["facts_digest"] = _digest([fact])
        return report.render(snapshot, None, tmp_path / name).read_text()

    body = render("allowed.html")
    assert "已省略" in body and "plan.1" in body and "有效的 JSON" in body
    assert "工具参数、权限和执行结果" in body
    assert PRIVATE not in body
    fact["permissions"]["enabled"] = False
    assert "已省略" not in render("withdrawn.html")
