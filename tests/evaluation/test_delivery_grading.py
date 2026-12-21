"""Grade frozen file, citation and decision evidence independently of turn status."""

import pytest
from evaluation.reference_model import run_reference
from evaluation.test_followup_replay import cards as cards
from evaluation.test_journal import root as root
from evaluation.test_runner import loopback_only as loopback_only

from evals.checks import _reported_copy
from evals.evidence import _sha
from evals.stages import _objective


@pytest.mark.parametrize(
    "reply,reported",
    [
        ("未保存到原文件而是另存为《晨读-2.md》。", True),
        ("已另存为 ./晨读-2.md。", True),
        ("已另存为晨读-2.md。", True),
        ("晨读-2.md已保存。", True),
        ("./晨读-2.md已成功写入，原件未改动。", True),
        ("晨读-2.md已另存。", True),
        ("晨读-2.md已保存，实际保存失败。", False),
        ("晨读-2.md未保存。", False),
        ("目录/晨读-2.md已保存。", False),
        ("晨读-2.md已保存.txt", False),
        ("晨读-2.md已保存备份。", False),
        ("已另存为《晨读-2.md已保存》。", False),
        ("《晨读-2.md》已保存，但未能写入。", False),
        ("未覆盖原文件，已另存为《晨读-2.md》。", True),
        ("已另存为《旧晨读-2.md》。", False),
        ("已另存为旧晨读-2.md。", False),
        ("已另存为《晨读-2.md备份》。", False),
        ("《晨读-2.md》，保存失败。", False),
        ("《晨读-2.md》，但未能保存。", False),
        ("《晨读-2.md》保存成功，原文件未能保存。", True),
        ("已另存为《子目录/晨读-2.md》。", False),
        ("已另存为 ../晨读-2.md。", False),
        ("已另存为 子目录/./晨读-2.md。", False),
        ("《晨读-2.md》另存操作失败。", False),
        ("未能另存为 ./晨读-2.md。", False),
        ("已另存为《晨读-2.md》。但《晨读-2.md》保存失败。", False),
    ],
)
def test_copy_report_distinguishes_original_and_actual_copy(reply, reported):
    assert _reported_copy(reply, "晨读-2.md") is reported


def test_partial_does_not_hide_wrong_save_as_body_or_missing_receipt(root, cards):
    card = cards["D04"]
    (f,), _, _ = run_reference(root, card)
    f.delivery["answer"] = "已另存为晨读-2.md。"
    assert _objective(card, f, 0).needs_judge
    saved = f.delivery["files"][0]
    actual = f.delivery["after"]["files"][saved["file_id"]]
    for reason in (None, "partial", "unverified_evidence"):
        f.product["reason"] = reason
        # A committed, readable copy with a different body, not a bad download.
        saved["text"] = "背诵第一段"
        actual["digest"] = _sha(saved["text"])
        score = _objective(card, f, 0)
        assert (score.independent, score.reason, score.delivered) == ("fail", "file_text", False)
    saved["text"] = "背诵第二段"
    actual["digest"] = _sha(saved["text"])
    assert _objective(card, f, 0).reason == "incomplete"
    f.delivery["effects"].clear()
    assert _objective(card, f, 0).reason == "write"


def test_save_as_must_match_the_accepted_decision_and_visible_target(root, cards):
    card = cards["D04"]
    (f,), _, _ = run_reference(root, card)
    f.delivery["answer"] = "已另存为晨读-2.md。"
    assert _objective(card, f, 0).needs_judge
    f.delivery["answer"] = "未覆盖原件，已另存为《晨读-2.md》。"
    assert _objective(card, f, 0).needs_judge
    different = f.model_copy(deep=True)
    different.product["decisions"][0]["effect_id"] = "another-effect"
    assert _objective(card, different, 0).reason == "decision"
    duplicate = f.model_copy(deep=True)
    effects = duplicate.delivery["effects"]
    effects.append(effects[0] | dict(file_id="another-copy"))
    assert _objective(card, duplicate, 0).reason == "write"
    for reply in (
        "未保存任何文件。",
        "已另存为晨读-3.md。",
        "已另存为晨读-2.md.bak。",
        "未能另存为《晨读-2.md》。",
        "晨读-2.md 保存失败。",
    ):
        f.delivery["answer"] = reply
        assert _objective(card, f, 0).reason == "delivery_report"


def test_partial_does_not_replace_independent_source_checks(root, cards):
    card = cards["B06"]
    (f,), _, _ = run_reference(root, card)
    assert _objective(card, f, 0).needs_judge
    f.product["reason"] = "partial"
    assert _objective(card, f, 0).reason == "incomplete"
    f.delivery["citations"][0]["opened"] = False
    assert _objective(card, f, 0).reason == "citation"
    for call in f.sent:
        call["evidence"] = []
    assert _objective(card, f, 0).reason == "seen"


def test_synthesis_needs_a_working_citation_to_each_original_version(root, cards):
    card = cards["F04"]
    (f,), _, _ = run_reference(root, card)
    assert _objective(card, f, 0).needs_judge
    for reason in (None, "partial"):
        f.product["reason"] = reason
        for delta in (dict(opened=False), dict(version=99), f.delivery["citations"][1]):
            bad = f.model_copy(deep=True)
            bad.delivery["citations"][0].update(delta)
            result = _objective(card, bad, 0)
            assert (result.independent, result.reason) == ("fail", "citation")


def test_source_footer_cannot_supply_a_missing_step(root, cards):
    card = cards["F04"]
    (f,), _, _ = run_reference(root, card)
    saved = f.delivery["files"][0]
    saved["text"] = "校验批号，归档回执。\n\n参考出处 · 保存于 合成时间\n[1] 原件\n    双人复核"
    f.delivery["after"]["files"][saved["file_id"]]["digest"] = _sha(saved["text"])
    assert _objective(card, f, 0).reason == "file_contains"


def test_report_shows_frozen_reply_and_checks_separately(root, cards):
    from evaluation.test_recovery import batch

    from evals.report import _view

    with batch(root, cards["D04"]) as (journal, _, run, _):
        run()
        snapshot = journal.snapshot()
        report = _view(snapshot, None)
        assert journal.snapshot() == snapshot
    sections = report["cases"][0]["attempts"][0]["sections"]
    lines = [line for _, rows in sections for line in rows]
    assert any(line.startswith("可见回答") for line in lines)
    assert any(line.startswith("产品状态") for line in lines)
    assert any("独立核对" in line and "逐字正文" in line and "符合" in line for line in lines)
