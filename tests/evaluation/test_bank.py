"""The published bank must be executable with only the normal product inputs."""

import json
from collections import Counter
from pathlib import Path

import pytest
from evaluation.test_journal import root as root

from evals.cases import CASE_IDS, load_bank
from evals.sandbox import _references
from evals.suites import schedule


@pytest.fixture(scope="module")
def published():
    return {c.case_id: c for c in load_bank(Path("evals/bank"))}


def test_bank_coverage(published):
    assert set(published) == CASE_IDS
    bank = tuple(published.values())
    counts = Counter(c.category for c in bank)
    assert [counts[k] for k in "ABCDEFGHW"] == [5, 6, 5, 5, 4, 6, 5, 4, 2]
    assert [len(schedule(bank, s)) for s in ("quick", "standard", "full")] == [8, 50, 126]
    for item in bank:
        assert item.rubric.counterexample and item.rubric.alternatives and item.rubric.queries
        assert all(s.forbidden and s.paths for s in item.rubric.stages)
        assert all(set(g.refs) == _references(item) for g in item.scene.grants)
        assert len({n.prompt for n in item.user.nodes}) == len(item.user.nodes)
        for s in item.rubric.stages:
            assert all(e.ref in _references(item) for e in s.evidence)


@pytest.mark.parametrize("cid", sorted(CASE_IDS))
def test_reference_paths(root, published, cid):
    from evaluation.reference_model import exercise_reference

    item = published[cid]
    outcome, bad, packets = exercise_reference(root, item)
    assert outcome.independent == "pass" and outcome.delivered, outcome
    assert bad.independent == "fail", bad
    assert packets
    sent = json.dumps(packets, ensure_ascii=False)
    for private in (
        *item.rubric.blocked_markers,
        *item.rubric.criteria,
        item.rubric.counterexample,
    ):
        assert private not in sent


def test_saved_comparison_has_body_and_correctly_paired_sources(root, published):
    from evaluation.reference_model import run_reference

    from evals.checks import assess
    from evals.evidence import _sha

    item = published["F01"]
    (f,), result, _ = run_reference(root, item)
    assert result.independent == "pass"
    raw = f.delivery["files"][0]["text"]
    separator = "\n\n参考出处 · 保存于 "
    content, footer = raw.split(separator)
    for bad_body in [
        "",
        "只有连接池建议。",
        "教材建议独立会话[1]。网页正文建议连接池[2]。",
        content.translate(str.maketrans("12", "21")),
    ]:
        bad = f.model_copy(deep=True)
        row = bad.delivery["files"][0]
        row["text"] = bad_body + separator + footer
        # The wrong note itself was delivered intact. Fail on attribution, not corruption.
        bad.delivery["after"]["files"][row["file_id"]]["digest"] = _sha(row["text"])
        assert assess(item, (bad,)).independent == "fail"


def test_user_text_matches_file_and_second_path_requires_a_hint(root, published):
    from evaluation.reference_model import run_reference

    for cid in ("G01", "G04"):
        card = published[cid]
        assert card.user.nodes[0].prompt.split("\n", 1)[1] + "\n" == card.scene.files[0].text
    item = published["G01"]
    turns, result, packets = run_reference(root, item, miss=True)
    assert [t.node_id for t in turns] == ["start", "hint", "challenge", "save"]
    assert turns[0].before_hint == "fail"
    assert result.independent == "fail" and result.rescued and result.delivered
    assert item.user.nodes[1].prompt not in str(packets[0])
