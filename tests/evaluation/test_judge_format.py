import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from evals.cases import load_bank
from evals.checks import DIMENSIONS
from evals.grading import _checked_reply, _packet, _Reply, evaluate
from evals.revisions import revised


@pytest.mark.parametrize("dims", [{"understanding": True}, {"content": True, "tools": False}])
def test_each_criterion_has_exact_applicability(dims):
    case = next(c for c in revised(load_bank(Path("evals/bank"))) if c.case_id == "A01")
    f = SimpleNamespace(
        node_id="start", run_id="one", tools=[], delivery={"visible": True, "answer": "你好"}
    )
    payload, refs = _packet(case, (f,), set(), dims)
    c = json.loads(payload["criteria"])
    layout = c["response_shape"]
    assert set(layout) == {"independent", "scores"}
    assert set(layout["scores"]) == set(DIMENSIONS)
    for d, s in layout["scores"].items():
        if d not in dims:
            assert s is None
        else:
            assert set(s) == {"score", "reason", "evidence_ids"}
            layout["scores"][d] = {
                "score": 2 if dims[d] else 1,
                "reason": "按要求回应",
                "evidence_ids": ["E1"],
            }
    assert c["critical"] == dims
    layout["independent"] = "pass"
    assert evaluate(_Reply.model_validate(layout).model_dump()["scores"], dims, refs) == "pass"
    layout["scores"]["continuity"] = layout["scores"][next(iter(dims))]
    with pytest.raises(ValueError):
        evaluate(layout["scores"], dims, refs)


def test_nonsecret_judge_diagnostics_and_strict_scores():
    dims = {"content": True}
    refs = {"E1": {}}
    score = {"score": 2, "reason": "valid", "evidence_ids": ["E1"]}
    scores = dict.fromkeys(DIMENSIONS)
    scores["content"] = score
    reply = dict(independent="pass", scores=scores)
    assert _checked_reply(reply, dims, refs)[0] is not None
    for change, code in [
        ({"extra": "not-retained"}, "response_schema"),
        ({"scores": {"content": score}}, "dimension_keys"),
        ({"scores": scores | {"planning": score}}, "applicability"),
        ({"scores": scores | {"content": score | {"evidence_ids": ["E404"]}}}, "evidence_ids"),
        ({"independent": "fail"}, "inconsistent_total"),
    ]:
        assert _checked_reply(reply | change, dims, refs) == (None, code)


@pytest.mark.parametrize("active", [{"content": True}, {"tools": False, "recovery": True}])
def test_serialized_judge_instructions_match_the_score_keys(active):
    case = next(c for c in revised(load_bank(Path("evals/bank"))) if c.case_id == "D04")
    fact = SimpleNamespace(
        node_id="start", run_id="one", tools=[], delivery={"visible": True, "answer": "已另存。"}
    )
    payload, _ = _packet(case, (fact,), set(), active)
    criteria = json.loads(payload["criteria"])
    scores = criteria["response_shape"]["scores"]
    # The canonical JSON encoder sorts object keys. A positional description
    # cannot align both the template and the original dimension list.
    assert "按顺序" not in criteria["rules"]
    assert set(criteria["score_fields"]) == set(active)
    assert set(criteria["null_fields"]) == set(DIMENSIONS) - active.keys()
    for key, field in scores.items():
        if key in active:
            assert field is not None
            assert criteria["score_fields"][key]["minimum"] == (2 if active[key] else 1)
        else:
            assert field is None
    if "content" in active:
        assert criteria["score_fields"]["content"]["label"] == "最终内容"
