"""Plan receipts from the offline chat entry and their safe report projection."""

import json
from pathlib import Path

import pytest
from evaluation.fixed_model import tool
from evaluation.test_dialogue import exercise
from evaluation.test_journal import root as root
from evaluation.test_native_transport import proposal
from evaluation.test_report import make_journal
from evaluation.test_report import observe as save_attempt

from evals import report
from evals.cases import load_bank
from evals.observations import receipt
from evals.profile import _digest
from evals.report import _behavior

PRIVATE = "secret-plan-filename.md"


@pytest.fixture(scope="module")
def chat_case():
    return next(case for case in load_bank(Path("evals/bank")) if case.case_id == "A01")


def observe(case, choice):
    body = {
        "choices": [choice],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }
    return receipt(
        bytearray(json.dumps(body).encode()),
        {
            "stage": "plan",
            "_native": True,
            "tool_protocol": 4,
            "tools": [{"name": "list_files"}, {"name": "update_plan"}],
        },
        case,
        200,
        "",
        None,
    )


@pytest.mark.parametrize(
    "choice",
    [
        dict(finish_reason="length", message={"content": PRIVATE}),
        proposal("update_plan", arguments=PRIVATE),
        proposal("update_plan", arguments='{"steps":[],"steps":[]}'),
        proposal("update_plan", arguments=json.dumps([PRIVATE])),
        proposal(PRIVATE, arguments="{}"),
        proposal("update_plan", cid="", arguments="{}"),
        dict(finish_reason="tool_calls", message=dict(tool_calls=[{"id": PRIVATE}])),
    ],
)
def test_invalid_plan_does_not_publish_bad_fields_or_drop_usage(chat_case, choice):
    result = observe(chat_case, choice)
    assert result["status"] == "invalid"
    assert result["native"][-1]["kind"] == "rejected" and not result.get("action")
    assert result["usage"]["total_tokens"] == 10
    assert PRIVATE not in json.dumps(result)
    assert not result.get("attached_plan")


def test_omitted_labels_never_count_as_plan_or_leak_into_journal(root, chat_case):
    sequence = iter([tool("list_files", update_plan={"steps": [PRIVATE]}), "普通回答。"])
    (turn,), events, _ = exercise(root, chat_case, lambda _: next(sequence))
    plan, answer = turn.responses
    assert plan["status"] == "ok" and plan["tool"] == "list_files"
    assert turn.product["actions"][0]["reason"] == "invalid_arguments" and not turn.tools
    assert "提出 0 次计划更新" in behavior(turn.responses) and answer["action"] == "answer"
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


def test_standalone_and_archived_attached_updates_are_each_counted_once(chat_case):
    standalone = observe(
        chat_case, proposal("update_plan", arguments=json.dumps({"steps": ["回答"]}))
    )
    archived = dict(stage="plan", status="ok", action="answer", attached_plan=True)
    plain = observe(
        chat_case,
        dict(
            finish_reason="stop",
            message={
                "content": json.dumps({"action": "answer", "update_plan": {"steps": ["回答"]}})
            },
        ),
    )
    assert plain["action"] == "answer"
    result = behavior([standalone, archived, plain])
    assert "提出 2 次计划更新" in result
    assert "旧记录" not in result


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
