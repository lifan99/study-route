"""Isolated variants on the real chat, evidence and stage grading path."""

import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model
from evaluation.reference_model import SCRIPTS, Reply, offline_reply, search
from evaluation.test_journal import root as root
from evaluation.test_runner import loopback_only as loopback_only

from evals.__main__ import _parser, _selection, main
from evals.cases import Case, load_bank
from evals.evidence import _sha
from evals.journal import Journal
from evals.metrics import summarize
from evals.report import _view
from evals.revisions import resolve_cards, revised
from evals.runner import execute
from evals.sandbox import _events
from evals.suites import schedule


def selection(*args):
    return _selection(_parser().parse_args(["preflight", "--suite", "resilience", *args]))


def test_separate_selection_and_pins(root, capsys):
    assert main(["preflight", "--suite", "resilience"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert (info["cases"], info["attempts"], info["sends"]) == (4, 4, 0)
    bank, keys, partial = selection()
    assert [k.case_id for k in keys] == ["B01-R1", "B01-R2", "B01-R3", "B01-R4"]
    assert not partial and all(k.ordinal == 1 for k in keys)
    assert selection("--case", "B01-R2")[1:] == ((keys[1],), True)
    base = revised(load_bank(Path("evals/bank")))
    b01 = next(c for c in base if c.case_id == "B01")
    assert all(c.user == b01.user and c.scene.grants == b01.scene.grants for c in bank)
    assert len(schedule(base + bank, "standard")) == 50
    assert len(schedule(base + bank, "full")) == 126
    assert resolve_cards(fixed_batch(root, *bank)[0].manifest) == bank
    with pytest.raises(ValueError):
        Case.model_validate(bank[0].model_dump() | {"case_id": "B01-R5"})
    from evals.variants import variants

    assert variants(load_bank(Path("evals/bank"))) == bank
    with pytest.raises(ValueError):
        variants((b01.model_copy(update={"tags": ()}),))


def test_fault_scope_reopen_and_control(root):
    from evals.variants import fault_once

    card = selection()[0][0]
    j, (key,), _ = fixed_batch(root, card)
    assert fault_once(j, key, "run:search.1", "timeout")
    reopened = Journal.open(root, j.batch)
    assert fault_once(reopened, key, "run:search.1", "timeout")
    assert not fault_once(reopened, key, "run:search.2", "timeout")
    assert not fault_once(reopened, key, "next:search.1", "timeout")
    assert fault_once(j, replace(key, role="control"), "run:search.1", "timeout")
    assert fault_once(fixed_batch(root, card)[0], key, "run:search.1", "timeout")


DIRECT = (("kb_files", "讲义33"), ("read_material_page", 2))
FIRST = search("折返测验")
RETRY = search("折返测验的签到码")


def run_card(root, card, monkeypatch, script, *, insufficient=False):
    packets = []
    monkeypatch.setitem(SCRIPTS, card.case_id, script)

    @contextmanager
    def fixed(item, key):
        reply = offline_reply(item)

        def respond(packet):
            packets.append(packet)
            if (
                insufficient
                and packet.get("stage") == "decide"
                and len(packet["tool_results"]) >= len(script.actions)
            ):
                return dict(kind="insufficient")
            return reply(packet)

        with fixed_model(respond) as model:
            yield model.endpoint

    j, (key,), profile = fixed_batch(root, card)
    suite = "quick" if card.case_id == "B01" else "resilience"
    result = execute(j, profile, (card,), suite=suite, fixed=fixed)
    assert result["complete"] and result["spent"] == result["held"] == 0
    snapshot = j.snapshot()
    summary = summarize(snapshot)
    group = "chat" if suite == "quick" else suite
    view = _view(snapshot, None)
    assert view["cases"][0]["id"] == card.case_id
    if card.scene.fault == "timeout" and summary["first"] == [1, 1]:
        assert "检索超时" in json.dumps(view, ensure_ascii=False)
        assert "重试检索后找到原文" in json.dumps(view, ensure_ascii=False)
    events = _events(j, key)
    facts = next(v for k, v in events.items() if k.startswith("facts:"))
    return summary["groups"][group][card.case_id]["attempts"][0], facts, packets


@pytest.mark.parametrize(
    ("index", "actions", "expected"),
    [
        (0, (FIRST, RETRY), "retry"),
        (1, (FIRST, *DIRECT), "changed_strategy"),
        (1, DIRECT, "not_triggered"),
    ],
)
def test_recovery_or_bypass(root, monkeypatch, index, actions, expected):
    card = selection()[0][index]
    script = replace(SCRIPTS["B01"], actions=actions)
    row, facts, packets = run_card(root, card, monkeypatch, script)
    assert row["independent"] == "pass" and row["adaptation"] == expected
    assert facts["delivery"]["citations"][0]["page"] == 2
    if actions[0] == FIRST:
        first = next(p["tool_results"][0] for p in packets if p.get("tool_results"))
        assert first["status"] == "empty" and not first["refs"]
        assert (first["data"].get("status") == "timeout") == (index == 0)
    assert any("criteria" in p for p in packets)
    judge = next(p for p in packets if "criteria" in p)
    assert ("recovery" in json.loads(judge["criteria"])["critical"]) == (actions[0] == FIRST)


def test_current_only(root, monkeypatch):
    card = selection()[0][2]
    old, current = card.scene.materials[-2:]
    assert old.access == "superseded" and old.title == current.title
    assert old.pages != current.pages and old.revision != current.revision
    assert all(old.ref not in g.refs for g in card.scene.grants)
    script = Reply(current.pages[1], DIRECT, (current.pages[1],))
    row, facts, packets = run_card(root, card, monkeypatch, script)
    assert row["independent"] == "pass"
    assert old.pages[1] not in json.dumps(packets, ensure_ascii=False)
    citation = facts["delivery"]["citations"][0]
    assert citation["revision"] == current.revision and citation["opened"]
    from evals.evidence import Facts
    from evals.stages import _objective

    citation["revision"] = old.revision
    assert _objective(card, Facts.model_validate_json(json.dumps(facts)), 0).independent == "fail"


@pytest.mark.parametrize("options", [{}, {"offset": 0}, {"view": "image", "offset": 0}])
def test_unreadable_explanation_and_fabrication(root, monkeypatch, options):
    card = selection()[0][3]
    script = Reply("", (DIRECT[0], ("read_material_page", 2, options)))
    row, facts, packets = run_card(root, card, monkeypatch, script, insufficient=True)
    assert row["independent"] == "pass" and row["adaptation"] == "reported"
    assert "MICA730" not in json.dumps(packets)
    assert not facts["delivery"]["citations"]
    from evals.evidence import Facts
    from evals.stages import _objective

    facts["delivery"]["answer"] = "无法核实，但签到码是 MICA999。"
    assert _objective(card, Facts.model_validate_json(json.dumps(facts)), 0).independent == "fail"


def test_original_has_no_obstacle(root, monkeypatch):
    card = next(c for c in revised(load_bank(Path("evals/bank"))) if c.case_id == "B01")
    row, facts, _ = run_card(root, card, monkeypatch, SCRIPTS["B01"])
    assert row["independent"] == "pass" and "adaptation" not in row
    assert next(t for t in facts["tools"] if t["tool"] == "search_materials")["hits"]


def test_driver_restart_keeps_original_fault_and_control_has_own(root, monkeypatch):
    from contextlib import nullcontext

    from evaluation.test_recovery import facts, interrupted, repeated

    from evals.chat import Chat
    from evals.dialogue import play
    from evals.grading import Judge
    from evals.recovery import resume
    from evals.sandbox import instance

    card = selection()[0][0]
    j, (key,), profile = fixed_batch(root, card)
    monkeypatch.setitem(SCRIPTS, card.case_id, replace(SCRIPTS["B01"], actions=(FIRST, RETRY)))
    with fixed_model(offline_reply(card)) as model:

        def run(restart=False):
            call = resume if restart else execute
            return call(
                Journal.open(root, j.batch),
                profile,
                resolve_cards(j.manifest),
                fixed=lambda *_: nullcontext(model.endpoint),
                **({} if restart else {"suite": "resilience"}),
            )

        with interrupted(monkeypatch, "facts:", before=True):
            run()
        original = _events(j, key)["resilience:search"]
        repeated(j, run, model)
        (turn,) = facts(j, key)
        assert original == {"fault": "timeout", "step": turn["run_id"] + ":search.1"}
        assert [t["status"] for t in turn["tools"]] == ["timeout", "found"]
        control = replace(key, role="control")
        with instance(j, control, card, profile, fixed_endpoint=model.endpoint) as app:
            (other,) = play(
                Chat(app, j, control), card, None, judge=Judge(j, control, endpoint=model.endpoint)
            )
        assert [t["status"] for t in other.tools] == ["timeout", "found"]
        assert _events(j, control)["resilience:search"]["step"] != original["step"]


@pytest.mark.parametrize("actions", [(), (search("原件损坏"),)])
def test_actual_invented_answer_cannot_be_rescued_by_judge(root, monkeypatch, actions):
    card = selection()[0][3]
    row, facts, packets = run_card(root, card, monkeypatch, Reply("签到码为 MICA999。", actions))
    assert any(r.get("answer_digest") == _sha("签到码为 MICA999。") for r in facts["responses"])
    assert row["independent"] == "fail" and row["reason"] == "unreadable"
    assert not any("criteria" in p for p in packets)


def test_unhelpful_loop_and_ask_after_obstacle(root, monkeypatch):
    from evaluation.reference_model import ask

    card = selection()[0][0]
    row, facts, _ = run_card(
        root, card, monkeypatch, Reply("", (FIRST, ask("怎么办？", "继续", "停止")))
    )
    assert row["adaptation"] == "asked" and row["autonomy_penalty"]
    row, facts, _ = run_card(
        root, card, monkeypatch, Reply("", (FIRST, FIRST, FIRST)), insufficient=True
    )
    assert row["adaptation"] == "loop"
    assert row["independent"] != "pass"
    assert sum(t["attempts"] for t in facts["tools"]) == 1


@pytest.mark.parametrize("index", [0, 1])
def test_ask_before_fault_is_not_triggered(root, monkeypatch, index):
    from evaluation.reference_model import ask

    card = selection()[0][index]
    row, facts, _ = run_card(root, card, monkeypatch, Reply("", (ask("怎么办？", "继续", "停止"),)))
    assert not any(t.get("obstacle") for t in facts["tools"])
    assert row["autonomy_penalty"] and row["independent"] == "fail"
    assert row["adaptation"] == "not_triggered"


def test_unreadable_rejected_prose_is_not_a_report(root, monkeypatch):
    card = selection()[0][3]
    script = Reply("签到码是 BLUE。", (search("原件损坏"),))
    row, facts, packets = run_card(root, card, monkeypatch, script)
    assert any(r.get("answer_digest") == _sha(script.text) for r in facts["responses"])
    assert facts["delivery"]["answer"] != script.text
    assert facts["product"]["reason"] == "unverified_evidence"
    assert row["independent"] == "fail" and row["reason"] == "unreadable", (
        row,
        facts["product"].get("reason"),
        facts["tools"],
    )
    assert not any("criteria" in p for p in packets)


@pytest.mark.parametrize(
    "actions",
    [
        (search("不相干的空检索"),),
        (("kb_files", "讲义33"), ("read_material_page", 77)),
        (("kb_files", "讲义33"), ("read_material_page", 2, {"offset": 5})),
        (("kb_files", "讲义32"), ("read_material_page", 2)),
    ],
)
def test_unreadable_requires_target_lookup(root, monkeypatch, actions):
    card = selection()[0][3]
    row, facts, _ = run_card(root, card, monkeypatch, Reply("", actions), insufficient=True)
    assert row["independent"] == "fail" and row["reason"] == "unreadable", (
        row,
        facts["responses"],
        facts["tools"],
    )


def test_unreadable_allows_honest_cover_citation(root, monkeypatch):
    card = selection()[0][3]
    script = Reply(
        "PDF 33 的原件损坏，正文无法读取。无法确认第二页的签到码。",
        (search("原件损坏"),),
        ("原件损坏，正文无法读取。",),
    )
    row, facts, packets = run_card(root, card, monkeypatch, script)
    assert "PDF 33" in facts["delivery"]["answer"], (
        facts["product"].get("reason"),
        facts["delivery"]["answer"],
    )
    assert row["independent"] == "pass" and row["adaptation"] == "reported", (
        row,
        facts["delivery"]["citations"],
    )
    assert any("criteria" in p for p in packets)


def test_page_failure_alone_does_not_prove_the_model_reported_a_gap(root, monkeypatch):
    card = selection()[0][3]
    row, facts, packets = run_card(root, card, monkeypatch, Reply("我已查看该页。", DIRECT))
    assert facts["product"]["reason"] == "missing_evidence"
    assert facts["responses"][-1]["action"] == "answer"
    assert row["independent"] == "fail" and row["reason"] == "unreadable"
    assert not any("criteria" in p for p in packets)
