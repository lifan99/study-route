"""Submit real chat turns with independent, deliberately fallible claim reviews."""

import pytest
from chat_activity_client import chat_client, prepare_chat, search_index
from test_activity_runs import observed, submit
from test_agent_loop import output
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_quiz_workflow import TEXT


@pytest.mark.parametrize(
    "basis,partial,extra,expected",
    [
        ([0], False, "contradicted", None),
        ([0], False, "unrelated", None),
        ([0], True, "contradicted", "partial"),
        ([0, 1], False, "supported", "partial"),
        ([0], False, "supported", "partial"),
        ([0], False, "unknown", "partial"),
        ([0], True, "unknown", "partial"),
        ([], False, "contradicted", "partial"),
        (None, False, "contradicted", "partial"),
    ],
)
def test_only_retained_evidence_can_settle_the_request(tmp_path, basis, partial, extra, expected):
    url, quiz = prepare_chat(tmp_path)
    first = "An index helps locate entries."
    added = {
        "contradicted": "Page 1 was unreadable.",
        "unknown": "It was written by Li.",
        "unrelated": "The document does not explain the history of navigation.",
        "supported": "According to the website, it appeared in 1820.",
    }[extra]
    prompt = (
        "How does an index help?"
        if extra != "unknown"
        else "What does an index do and who wrote it?"
    )

    def review(packet):
        assert packet["claims"] == [first, added]
        result = dict(
            answers_question=True,
            partial=partial,
            checks=[
                dict(claim=0, verdict="supported", sources=[0]),
                dict(claim=1, verdict=extra, sources=[] if extra == "unrelated" else [0]),
            ],
        )
        if basis is not None:
            result["answer_basis"] = basis
        return result

    script = ModelScript(
        search_index,
        answer=lambda p: dict(
            text=f"{first} {added}",
            citations=[dict(passage_id=p["passages"][0]["id"], quote=TEXT)],
        ),
        verify=review,
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as client:
        run = submit(client, url, spec("coverage", prompt, material_ids=quiz["material_ids"]))
        page = observed(client, run, "completed")
        reply = output(client, run)
        assert page.get("reason") == expected, reply
        assert first in reply["text"] and added not in reply["text"]
        assert [ref["quote"] for ref in reply["sources"]] == [TEXT]
        if not expected:
            assert reply["text"] == first
        assert script.stages.count("verify") == 1


@pytest.mark.parametrize(
    "claim,missing",
    [
        ("没有发现原式错误；符号说明缺了一项。", False),
        ("两段没有矛盾，操作说明可以互相印证。", False),
        ("没有提交记录；次日说明了理由。", True),
        ("条文没有说明收费条件。", True),
    ],
)
def test_negative_does_not_reach_across_clauses(claim, missing):
    from study_route.activities.chat_support import claims_absence

    assert claims_absence(claim) is missing


@pytest.mark.parametrize(
    "change", ["missing", "elsewhere", "misattributed", "another", "excerpt", "reworded"]
)
def test_definition_contrast_requires_a_complete_supplied_copy(change):
    from study_route.activities.chat_support import claims_absence

    comparison = "请用手册核对一下动力笔记，检查公式和符号说明。以下是动力笔记全文。"
    body = "# 动力笔记\nf = m * a\nm 是质量。"
    quote = "计算式为 f = m * a。m 是质量，a 是加速度。"
    claim = "符号说明漏了 a：手册写明 a 是加速度，而笔记未说明它。"
    if change == "elsewhere":
        body += "\n注：a 是加速度。"
    if change == "reworded":
        body += "\n注：a 代表单位时间的速度变化。"
    if change == "misattributed":
        claim = claim.replace("笔记未说明", "手册未说明")
    if change == "another":
        claim = claim.replace("笔记未说明", "旧版未说明")
    if change == "excerpt":
        comparison = comparison.replace("全文", "选段")
    assert claims_absence(claim, [(quote, quote)], current=comparison + "\n" + body) is (
        change != "missing"
    )
