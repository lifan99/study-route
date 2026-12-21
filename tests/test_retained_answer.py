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
        ([0], False, "optional", None),
        ([0], True, "optional", "partial"),
        ([0], False, "scoped", "partial"),
        ([0], False, "unproven", "partial"),
        ([0], False, "mislabelled", "partial"),
        ([0, 1], False, "optional", "partial"),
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
        "unproven": "It was written by Li.",
        "mislabelled": "It was written by Li.",
        "optional": "A printed example might also be on display.",
        "scoped": "The rest of the book does not mention it.",
        "unrelated": "The document does not explain the history of navigation.",
        "supported": "According to the website, it appeared in 1820.",
    }[extra]
    prompt = (
        "How does an index help?"
        if extra not in {"unknown", "unproven", "mislabelled"}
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
        if extra in {"optional", "scoped", "unproven", "mislabelled"}:
            result["checks"][1] = dict(
                claim=1, verdict="unknown", sources=[], requires_full_scope=extra == "scoped"
            )
            if extra != "unproven":
                result["checks"][1]["supplemental"] = True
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


def test_comparison_preserves_other_known_definitions():
    from study_route.activities.chat_support import claims_absence

    quote = "电压 U = I * R。U 是电压，I 是电流，R 是电阻。"
    prompt = (
        "请用教材核对物理笔记，下面是物理笔记全文。\n# 物理笔记\nU = I * R\nU 是电压，R 是电阻。"
    )
    claim = "符号说明少了 I：教材明确说明“I 是电流”，笔记只说明了 U 和 R，未说明 I。"
    assert not claims_absence(claim, [(quote, quote)], current=prompt)
    assert claims_absence(
        claim, [(quote, quote)], current=prompt.replace("是物理笔记", "是化学笔记")
    )
    for wrong in (
        claim.replace("未说明 I", "未说明 R"),
        claim.replace("U 和 R", "U 和 K"),
        claim.replace("U 和 R", "U"),
        claim.replace("U 和 R", "U 和 U"),
        claim.replace("教材明确", "笔记明确"),
        claim.replace("笔记", "教材"),
    ):
        assert claims_absence(wrong, [(quote, quote)], current=prompt)


@pytest.mark.parametrize(
    "case", ["visible", "not_quoted", "version", "different", "later", "unrelated"]
)
def test_corroborating_file_line_requires_an_exact_match_in_both_sources_and_draft(case):
    from study_route.activities.chat_evidence import align_comparison

    line = "代号分别为鹊和雁。"
    extra = "鹊负责起飞，雁负责降落。"
    fragment = line + "\n" + extra + "\n后面还有不相关的文字。"
    cited = {"file_id": "x", "version": 1, "offset": 9, "quote": line}
    passage = {"passage_id": "p", "quote": line + (extra if case != "not_quoted" else "注意天气。")}
    current = "帮我比较文件与教材，列出两项分工。" if case != "unrelated" else "只摘第一句。"
    record = dict(
        kind="file",
        file_id="x",
        version=2 if case == "version" else 1,
        offset=9,
        text=fragment.replace("降落", "降水") if case == "different" else fragment,
    )
    if case == "later":
        record["text"] = line + "\n使用旧版。\n" + extra
    packet = dict(
        current=current,
        tool_results=[dict(data=record, slot="read.1", status="found")],
        passages=[dict(id="p", text=passage["quote"])],
    )
    aligned = align_comparison(packet, [cited, passage], extra)
    assert aligned[0]["quote"] == (line + "\n" + extra if case == "visible" else line)
    assert cited["quote"] == line
    assert align_comparison(packet, [cited, passage], line) == [cited, passage]


@pytest.mark.parametrize("stale", ["slice", "draft", "reference", "complete"])
def test_comparison_never_extends_to_a_prefix_of_a_number(stale):
    from study_route.activities.chat_evidence import align_comparison

    first = "接待安排。"
    number = "限额为 1"
    data = dict(
        kind="file",
        file_id="file",
        version=1,
        offset=0,
        text=first + "\n" + number,
        next_offset=None,
    )
    if stale == "slice":
        data["next_offset"] = len(data["text"])
    refs = [
        dict(file_id="file", version=1, offset=0, quote=first),
        dict(
            passage_id="p",
            quote=first + number + ("0人" if stale in {"slice", "reference"} else ""),
        ),
    ]
    packet = dict(
        current="核对笔记与公告。",
        passages=[dict(id="p", text=refs[1]["quote"])],
        tool_results=[dict(data=data, slot="read.1", status="found", complete=stale != "slice")],
    )
    result = align_comparison(
        packet, refs, number + ("0人" if stale in {"slice", "draft"} else "。")
    )
    assert (result != refs) is (stale == "complete")
