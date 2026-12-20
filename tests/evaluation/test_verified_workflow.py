"""A saved workflow and its visible, cited summary must agree."""

import pytest
from evaluation.fixed_model import answer
from evaluation.reference_model import SCRIPTS, citations, offline_reply
from evaluation.test_followup_replay import cards as cards
from evaluation.test_journal import root as root
from evaluation.test_recovery import batch, facts
from evaluation.test_runner import loopback_only as loopback_only


@pytest.mark.parametrize(
    "style",
    [
        "plain",
        "intro",
        "numbered",
        "lines",
        "own_line",
        "own_line_wrong",
        "own_line_deadline",
        "wrong_count",
        "extra",
        "review_gap",
    ],
)
def test_verified_workflow_summary_preserves_real_gaps(root, cards, style):
    card, script = cards["F04"], SCRIPTS["F04"]
    default = offline_reply(card)
    plain = "\n".join(script.quotes)
    intro = "三份变更可串成以下顺序："
    items = [f"{i}. {q}" for i, q in enumerate(script.quotes, 1)]
    text = {
        "plain": plain,
        "intro": intro + " ".join(script.quotes),
        "numbered": intro + " ".join(items),
        "lines": "\n".join(items),
        "own_line": intro + "\n" + "\n".join(items),
        "own_line_wrong": "四份变更可串成以下顺序：\n" + "\n".join(items),
        "own_line_deadline": "三份变更必须在 5 天内完成：\n" + "\n".join(items),
        "wrong_count": "以下是四步流程。\n" + plain,
        "extra": plain + "\n全程必须在 5 天内完成。",
        "review_gap": plain,
    }[style]

    def respond(packet):
        if packet.get("stage") == "verify":
            checks = []
            for i, claim in enumerate(packet["claims"]):
                refs = [n for n, q in enumerate(script.quotes) if q in claim]
                verdict = "supported" if refs else "unrelated"
                checks.append(dict(claim=i, sources=refs, verdict=verdict))
            return dict(answers_question=True, partial=style == "review_gap", checks=checks)
        if packet.get("stage") == "decide" and any(
            r["tool"] == "write_file" for r in packet["tool_results"]
        ):
            return answer(packet, text, citations(packet, script))
        return default(packet)

    with batch(root, card, respond) as (journal, key, run, _):
        run()
        (turn,) = facts(journal, key)
        product, delivery = turn["product"], turn["delivery"]
        (saved,) = delivery["files"]
        (receipt,) = delivery["effects"]
        assert saved["verified"] and saved["effect_id"] == receipt["effect_id"]
        body, refs = saved["text"].split("\n\n参考出处 · ", 1)
        before = delivery["before"]["files"]
        assert len(before) == 3 and all(
            delivery["after"]["files"][fid] == before[fid] for fid in before
        )
        assert all(q in refs for q in script.quotes)
        assert body == "接收时先校验批号[1]。审批改为双人复核[2]。交付后归档回执[3]。"
        assert len(delivery["citations"]) == 3 and all(c["opened"] for c in delivery["citations"])
        assert [c["quote"] for c in delivery["citations"]] == list(script.quotes)
        assert "已保存" in delivery["answer"]
        if style in {"wrong_count", "extra", "review_gap", "own_line_wrong", "own_line_deadline"}:
            assert product["reason"] == "partial"
            assert all(word not in delivery["answer"] for word in ("四步", "四份", "5 天"))
        else:
            assert not product.get("reason")
            expected = "\n".join(items) if style == "own_line" else text
            assert expected in delivery["answer"] and "缺少可核对" not in delivery["answer"]
