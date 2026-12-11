import json
import subprocess
import sys
from pathlib import Path

import pytest

EXPLANATION = "速率相同，速度方向变了，所以速度发生变化。"


def answer(message_id="a", sufficiency="sufficient", text=EXPLANATION):
    return {"id": message_id, "kind": "answer", "text": text, "sufficiency": sufficiency}


def hint(delivery, message_id="h"):
    return {"id": message_id, "kind": "key_hint", "text": "想想速度的方向。", "delivery": delivery}


def attempt(messages, attempt_id="one", stage="transfer"):
    return {
        "id": attempt_id,
        "learner": "学生",
        "goal": "解释速度与加速度",
        "situation": "汽车以不变速率转弯",
        "stage": stage,
        "messages": messages,
    }


def replay(tmp_path, attempts):
    return replay_raw(tmp_path, json.dumps({"version": 1, "attempts": attempts}))


def replay_raw(tmp_path, raw):
    path = tmp_path / "study.json"
    path.write_text(raw, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "study_route.replay", str(path)], capture_output=True, text=True
    )


def decisions(tmp_path, attempts):
    run = replay(tmp_path, attempts)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_same_answer_changes_next_action_only_with_prior_help(tmp_path):
    transcript = [
        attempt([hint("delivered"), answer()], "assisted"),
        attempt([answer()], "fresh"),
    ]
    first, second = decisions(tmp_path, transcript)
    assert (first["status"], first["next_action"]) == ("assisted", "verify_in_new_situation")
    assert (second["status"], second["next_action"]) == ("independent", "complete_goal")
    assert first["key_hint_ids"] == ["h"]
    assert second["key_hint_ids"] == []
    assert first["answer_text"] == second["answer_text"] == EXPLANATION
    assert first["attempt_id"] == "assisted" and second["answer_id"] == "a"


@pytest.mark.parametrize(
    ("prior", "status", "reason", "action"),
    [
        ([hint("uncertain")], "unconfirmed", "hint_delivery_uncertain", "verify_in_new_situation"),
        ([hint("not_delivered")], "independent", "no_key_help", "complete_goal"),
        (
            [{"id": "c", "kind": "clarification", "text": "你指的是哪一段？"}],
            "independent",
            "no_key_help",
            "complete_goal",
        ),
    ],
)
def test_delivery_and_clarification_change_evidence(tmp_path, prior, status, reason, action):
    (row,) = decisions(tmp_path, [attempt([*prior, answer()])])
    assert (row["status"], row["reason"], row["next_action"]) == (status, reason, action)


def test_a_later_hint_does_not_rewrite_prior_answers(tmp_path):
    first, later = decisions(tmp_path, [attempt([answer("a1"), hint("delivered"), answer("a2")])])
    assert (first["status"], first["key_hint_ids"]) == ("independent", [])
    assert (later["status"], later["key_hint_ids"]) == ("assisted", ["h"])


def test_acknowledgement_in_new_situation_is_not_evidence(tmp_path):
    (row,) = decisions(tmp_path, [attempt([answer(sufficiency="insufficient", text="我懂了")])])
    assert (row["status"], row["next_action"]) == ("unconfirmed", "ask_for_explanation")


def test_initial_explanation_leaves_transfer_to_verify(tmp_path):
    (row,) = decisions(tmp_path, [attempt([answer()], stage="initial")])
    assert (row["status"], row["next_action"]) == ("independent", "verify_in_new_situation")


@pytest.mark.parametrize(
    "bad",
    [
        [attempt([answer("same"), hint("delivered", "same")])],
        [attempt([answer()]), attempt([answer()])],
        [attempt([hint("invalid"), answer()])],
        [attempt([{"id": "blank", "kind": "answer", "text": "   ", "sufficiency": "sufficient"}])],
    ],
)
def test_invalid_input_returns_no_partial_results(tmp_path, bad):
    result = replay(tmp_path, bad)
    assert result.returncode == 2
    assert result.stderr.strip()
    assert not result.stdout.strip()


def test_bundled_example_keeps_two_learners_and_their_actual_decisions():
    sample = Path(__file__).resolve().parents[1] / "examples" / "circular-motion.json"
    run = subprocess.run(
        [sys.executable, "-m", "study_route.replay", str(sample)], capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr
    rows = json.loads(run.stdout)
    observed = [(r["learner"], r["answer_id"], r["status"], r["next_action"]) for r in rows]
    assert observed == [
        ("甲", "a1", "unconfirmed", "ask_for_explanation"),
        ("甲", "a2", "assisted", "verify_in_new_situation"),
        ("乙", "b1", "independent", "complete_goal"),
        ("甲", "a3", "unconfirmed", "ask_for_explanation"),
        ("甲", "a4", "independent", "complete_goal"),
    ]
    assert rows[1]["answer_text"] == rows[2]["answer_text"]


@pytest.mark.parametrize(
    ("original", "repeated"),
    [
        ('"version": 1', '"version": 1, "version": 1'),
        (
            '"sufficiency": "sufficient"',
            '"sufficiency": "insufficient", "sufficiency": "sufficient"',
        ),
    ],
    ids=["root", "nested-message"],
)
def test_duplicate_json_field_rejects_the_whole_file(tmp_path, original, repeated):
    raw = json.dumps({"version": 1, "attempts": [attempt([answer("first"), answer("last")])]})
    before, match, after = raw.rpartition(original)
    assert match
    run = replay_raw(tmp_path, before + repeated + after)
    assert run.returncode == 2
    assert run.stdout == ""
    assert "重复" in run.stderr


@pytest.mark.parametrize(
    ("source", "diagnostic"),
    [
        ("message-kind", "attempts.0.messages.1.kind: union_tag_invalid"),
        ("extra-field", "attempts.0.messages.1: extra_forbidden"),
    ],
)
def test_validation_diagnostic_reports_location_without_private_text(tmp_path, source, diagnostic):
    marker = "学生合成原话X71"
    message = answer("last")
    if source == "message-kind":
        message["kind"] = marker
    else:
        message[marker] = "额外字段"
    run = replay(tmp_path, [attempt([answer("first"), message])])
    assert run.returncode == 2
    assert run.stdout == ""
    assert run.stderr.strip() == diagnostic
    assert marker not in run.stderr


def test_invalid_json_reports_line_and_column_without_source_text(tmp_path):
    run = replay_raw(tmp_path, '{\n  "version": 学生合成原话X71\n}')
    assert run.returncode == 2
    assert run.stdout == ""
    assert "第 2 行第 14 列" in run.stderr
    assert "学生合成原话X71" not in run.stderr


def test_duplicate_unknown_field_name_stays_private(tmp_path):
    run = replay_raw(tmp_path, '{"学生合成原话X71": 1, "学生合成原话X71": 2}')
    assert run.returncode == 2
    assert run.stdout == ""
    assert "重复" in run.stderr
    assert "学生合成原话X71" not in run.stderr
