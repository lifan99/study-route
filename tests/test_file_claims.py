"""Numbered Markdown in cited file drafts, through the activity API and claim checks."""

import pytest
from chat_activity_client import chat_client
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, facts, output
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_group_execution import batch, charges, rows
from test_tool_effects import choice
from test_workspace_files import base, item, seed

from study_route.activities.chat_support import file_claims_match


@pytest.mark.parametrize(
    "first,offset,valid",
    [
        ("1. 接收时先校验批号[1]。", 0, True),
        ("1. 接收时先校验批号，重复 8 次[1]。", 0, False),
        ("1. 接收时不得校验批号[1]。", 0, False),
        ("1. 接收时先校验批号[2]。", 0, False),
        ("1. 接收时先校验批号[4]。", 0, False),
        ("1. 接收时先校验批号[1]。", 1, False),
    ],
)
@pytest.mark.parametrize("numbered", [False, True])
def test_numbered_draft_checks_sources_before_approval(tmp_path, first, offset, valid, numbered):
    pid, _, _ = setup(tmp_path, None)
    quotes = ["接收时先校验批号。", "审批改为双人复核。", "交付后归档回执。"]
    if numbered:
        quotes = [f"{i}) {quote}" for i, quote in enumerate(quotes, 1)]
    files = [seed(tmp_path, pid, f"{i}.md", quote) for i, quote in enumerate(quotes)]
    citations = [
        dict(file_id=fid, version=1, offset=0, quote=quote)
        for fid, quote in zip(files, quotes, strict=True)
    ]
    citations[0]["offset"] = offset
    body = f"# 新流程\n\n{first}\n2. 审批改为双人复核[2]。\n3. 交付后归档回执[3]。"
    prompt = "请合并三份流程，保存为新流程.md"
    summary = "接收时先校验批号，审批改为双人复核，交付后归档回执。"
    # Only plain inputs are reproduced verbatim by this numbered list.
    repair = []
    if valid and not numbered:
        review = dict(items=[dict(quote=prompt, status="done")], missing=[])
        checks = [dict(claim=0, verdict="supported", sources=[0, 1, 2])]
        repair = [
            answer(dict(text=summary, citations=citations, review=review)),
            answer(dict(answers_question=True, checks=checks)),
        ]
    script = NativeScript(
        [
            batch(*(call(fid, "read_file", file_id=fid, version=1) for fid in files)),
            call(
                "save",
                "write_file",
                operation="create",
                path="新流程.md",
                content=body,
                citations=citations,
            ),
            answer("已保存。"),
            *repair,
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("steps", prompt))
        if not valid:
            if offset:
                assert observed(client, run, "failed")["reason"] == "model_output_invalid"
                assert len(script.requests) == 2 and not charges(tmp_path)
            else:
                # The model says "saved" instead of fixing it. Never trust that claim.
                assert observed(client, run, "completed")["reason"] == "partial"
                assert "已保存" not in output(client, run)["text"]
                (retry,) = facts(script.requests[2])["tool_feedback"]
                assert retry["reason"] == "invalid_draft" and retry["issues"][0]["claim"] == 2
                assert len(script.requests) == 3 and len(charges(tmp_path)) == 1
            assert not rows(tmp_path, "SELECT step FROM runtime_effects")
            assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")
            return
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        (effect,) = result["chat_runtime"]["effects"]
        saved = client.get(item(pid, effect["file_id"], 1)).raise_for_status().text
        assert saved.startswith(body)
        assert all(quote in saved[len(body) :] for quote in quotes)
        assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]
        assert saved == card["preview"]["content"]
        text = output(client, run)["text"]
        if numbered:
            assert len(script.requests) == 3 and result["reason"] == "partial"
            assert "已保存" in text and "尚未核实" in text
        else:
            repair_request, verify_request = script.requests[3:]
            assert not repair_request.get("tools")
            assert rows(
                tmp_path, "SELECT step, state FROM runtime_calls WHERE step LIKE 'answer.%'"
            ) == [("answer.3", "completed")]
            packet = facts(repair_request)
            assert packet["current"] == prompt and packet["review_required"]
            *reads, write = packet["tool_results"]
            assert [r["data"]["file_id"] for r in reads] == files
            assert [r["data"]["text"] for r in reads] == quotes
            assert write["tool"] == "write_file" and write["status"] == "applied"
            assert write["data"] == dict(
                area="file", operation="create", target="新流程.md", version=1
            )
            verified = facts(verify_request)
            assert verified["claims"] == [summary] and verified["citations"] == citations
            assert not result.get("reason") and text == "文件已保存。\n" + summary


@pytest.mark.parametrize("prefix", ["1. ", "  12) ", "   3.\t"])
def test_only_list_marker_is_formatting(prefix):
    assert file_claims_match(
        prefix + "每批核对 2 次。[1]", {0: "file", 1: "file"}, ["每批核对 2 次。", "确认签名。"]
    )


@pytest.mark.parametrize(
    "draft",
    [
        "1.5 升[1]。",
        "2026. 校验批号[1]。",
        "版本 2.1 校验批号[1]。",
        "1. 2026 年校验批号[1]。",
        "1. 校验 8. 再核对批号[1]。",
        "1. 校验批号[1]，2) 再核对批号[1]。",
        "1. 重复8次",
        "    2. 校验批号[1]。",
    ],
)
def test_numbers_in_prose_still_need_support(draft):
    assert not file_claims_match(draft, {0: "file", 1: "file"}, ["校验批号。", "确认签名。"])


@pytest.mark.parametrize(
    "body,valid",
    [
        ("1) 接收时先校验批号[1]。\n2) 审批改为双人复核[2]。", True),
        ("1) 接收时先校验批号[2]。\n2) 审批改为双人复核[1]。", False),
        ("接收时先校验批号[2]。", False),
        ("1) 接收时先校验批号 1 次[1]。", False),
        ("1) 接收时不得校验批号[1]。", False),
    ],
)
def test_numbered_quotes_do_not_supply_list_numbers_or_hide_swaps(body, valid):
    quotes = ["1) 接收时先校验批号。", "2) 审批改为双人复核。"]
    assert file_claims_match(body, {0: "file", 1: "file"}, quotes) is valid


@pytest.mark.parametrize("separator", [" ，", " \t;", "；", ", "])
def test_separate_cited_clauses_preserve_evidence_boundaries(separator):
    levels = {0: "material", 1: "page"}
    quotes = ["入库前核对批号。", "登记后归档。"]

    def valid(a, b):
        return file_claims_match(a + separator + b, levels, quotes)

    assert valid("教材建议入库前核对批号[1]", "网页正文建议登记后归档[2]。")
    assert not valid("教材建议入库前核对批号[2]", "网页正文建议登记后归档[1]。")
    assert not valid("教材建议入库前核对批号[1]", "网页正文建议登记后不得归档[2]。")
    assert not valid("教材建议入库前核对批号[1]", "网页正文要求登记后归档 8 次[2]。")


def test_draft_hints_only_expose_valid_indices_and_do_not_invent_support():
    from study_route.activities.chat_support import file_claim_issues

    levels = {0: "page", 1: "material", 2: "summary"}
    quotes = ["登记后归档。", "入库前核对批号。", "明天开始。"]
    issues = file_claim_issues(
        "教材建议入库前核对批号[1]。网页正文要求明天开始[3]。草稿[12345678]。",
        levels,
        quotes,
    )
    kinds = ["page", "material", "summary"]
    assert issues == [
        dict(claim=1, reason="wrong_source", markers=[1], candidates=[2], citation_kinds=kinds),
        dict(claim=2, reason="wrong_source", markers=[3], citation_kinds=kinds),
        dict(claim=3, reason="unknown_marker"),
    ]


@pytest.mark.parametrize(
    "layout",
    [
        "{left} 而{right}。",
        "{left}但{right}。",
        "| 方面 | 教材 | 网页正文 |\n|:---|---:|---|\n| 步骤 | {left} | {right} |",
        "| 来源 | 建议 |\n| --- | --- |\n| 甲 | {left} |\n| 乙 | {right} |",
    ],
)
def test_parallel_draft_claims_keep_their_own_sources(layout):
    levels = {0: "material", 1: "page"}
    quotes = ["入库前核对批号。", "登记后归档。"]

    def valid(left, right):
        return file_claims_match(layout.format(left=left, right=right), levels, quotes)

    left, right = "教材建议入库前核对批号[1]", "网页正文建议登记后归档[2]"
    assert valid(left, right)
    assert not valid(left.replace("[1]", "[2]"), right.replace("[2]", "[1]"))
    assert not valid(left, right.replace("归档", "不得归档"))
    assert not valid(left, right.replace("归档", "归档 9 次"))
    assert not valid(left, right.replace("[2]", "[8]"))
    assert not valid(left.replace("入库前核对批号", "登记后归档"), right)


@pytest.mark.parametrize(
    "bad",
    [
        "| 来源 | 务必保留 8 天 |\n| --- | --- |",
        "| 入库前核对批号[2] | 建议 |\n| --- | --- |",
        "教材建议入库前核对批号而网页正文建议登记后归档[1][2]。",
        "两者都支持人工放行。",
        "教材建议先核对批号[1] 而网页正文要求不经检查即可入库[1]。",
    ],
)
def test_comparison_format_does_not_waive_evidence(bad):
    assert not file_claims_match(
        bad, {0: "material", 1: "page"}, ["入库前核对批号。", "登记后归档。"]
    )


@pytest.mark.parametrize(
    "body,valid",
    [
        ("| 先核对[1]。随后登记[1]。 | 办妥后归档[2]。 |", True),
        ("| 先核对[1]。随后登记[2]。 | 办妥后归档[2]。 |", False),
        ("| 先核对[2]。 | 办妥后归档[1]。 |", False),
        ("| 先核对[1]。 | 办妥后归档[2]。 | 办妥后归档 8 次[2]。 |", False),
    ],
)
def test_every_claim_in_a_source_column_keeps_its_label(body, valid):
    table = "| 教材 | 网页正文 |\n| --- | --- |\n" + body
    assert (
        file_claims_match(table, {0: "material", 1: "page"}, ["核对后登记。", "事后归档。"])
        is valid
    )


def test_every_claim_in_a_source_row_keeps_its_label():
    table = "| 来源 | 建议 |\n| --- | --- |\n| 教材 | 先核对[1]。随后登记[1]。 |\n| 网页正文 | 办妥后归档[2]。 |"
    levels = {0: "material", 1: "page"}
    quotes = ["核对后登记。", "事后归档。"]
    assert file_claims_match(table, levels, quotes)
    assert not file_claims_match(table.replace("登记[1]", "登记[2]"), levels, quotes)


@pytest.mark.parametrize(
    "label,valid",
    [
        ("第 42 页", True),
        ("第42页", True),
        ("第 43 页", False),
        ("第43页", False),
        ("第 42 页要求执行 42 次", False),
        ("第 42 页和第 43 页", False),
    ],
)
def test_page_number_must_match_the_selected_textbook(label, valid):
    from study_route.activities.chat_support import file_claim_issues

    problems = file_claim_issues(
        f"教材{label}建议入库前核对批号[1]。网页正文建议登记后归档[2]。",
        {0: "material", 1: "page"},
        ["入库前核对批号。", "登记后归档。"],
        material_pages={0: 42},
    )
    assert (not problems) is valid


@pytest.mark.parametrize(
    "quote,body,valid",
    [
        ("应延长保温时间。", "缩短保温时间[1]。", False),
        ("应延长保温时间。", "缩短保温时间以加速生产[1]。", False),
        ("应延长保温时间以提高质量。", "缩短保温时间[1]。", False),
        ("降低输出功率。", "提高输出功率[1]。", False),
        ("应延长保温时间。", "适当拉长保温时间[1]。", True),
        ("增加采样次数，减少等待时间。", "减少等待时间[1]。", True),
        ("增加采样次数，减少等待时间。", "减少采样次数[1]。", False),
        ("提高加热功率，缩短加热时间。", "缩短加热时间[1]。", True),
        ("应延长保温时间。", "保温时间应逐步缩短[1]。", False),
        ("保温时间应逐步延长。", "缩短保温时间[1]。", False),
        ("保温时间应延长。", "保温时间缩短[1]。", False),
        ("保温时间应延长。", "保温时间逐步拉长[1]。", True),
        ("提高输出功率，降低散热损耗。", "输出功率提高，散热损耗降低[1]。", True),
        ("提高输出功率，降低散热损耗。", "输出功率提高，散热损耗增加[1]。", False),
        ("提高输出功率，降低备用输出功率。", "备用输出功率降低[1]。", True),
        ("延长保温时间。", "保温时间是否应缩短？[1]", True),
        ("延长保温时间。", "保温时间应逐步缩短以提升产能[1]。", False),
        ("保温时间应延长以便充分反应。", "缩短保温时间[1]。", False),
        ("延长保温时间。", "自测：保温时间应缩短，还是应延长[1]？答案：保温时间应延长[1]。", True),
        ("延长保温时间。", "自测：保温时间应缩短，还是应延长[1]？答案：保温时间应缩短[1]。", False),
        ("延长保温时间。", "保温时间应缩短，还是按照原计划执行[1]。", False),
    ],
)
def test_cited_change_keeps_its_direction_and_object(quote, body, valid):
    assert file_claims_match(body, {0: "material"}, [quote]) is valid


def test_sentence_final_reversal_is_corrected_before_preview(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    quote = "间隔复习时逐步拉长复习间隔。"
    fid = seed(tmp_path, pid, "原文.md", quote)
    ref = dict(file_id=fid, version=1, offset=0, quote=quote)
    body = "自测：间隔复习时，如何调整复习间隔？\n答案：复习间隔应逐步拉长[1]。"

    def save(name, text):
        return call(
            name, "write_file", operation="create", path="复习卡.md", content=text, citations=[ref]
        )

    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            save("wrong", body.replace("拉长", "缩短")),
            save("correct", body),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        prompt = "根据原文.md 整理一张带出处的复习卡，保存为复习卡.md。"
        run = submit(client, base(pid), spec("direction", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"].startswith(body)
        (feedback,) = facts(script.requests[2])["tool_feedback"]
        assert feedback["reason"] == "invalid_draft"
        assert feedback["issues"] == [dict(claim=2, reason="negation_changed", markers=[1])]
        assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")


@pytest.mark.parametrize(
    "body,valid",
    [
        ("讲义要求冷却[1]。", False),
        ("讲义要求冷却[1]。\n参考出处：[2]", False),
        ("讲义要求冷却[1]。\n[2] 见相关链接。", False),
        ("讲义要求冷却[1]。网页正文[2]。", False),
        ("讲义要求冷却[1]。网页正文要求保温[2]。", True),
        ("要求保温。[2] 要求冷却。[1]", True),
    ],
)
def test_saved_comparison_requires_claims_from_both_sources(body, valid):
    from study_route.activities.chat_support import file_claim_issues

    levels = {0: "material", 1: "page"}
    quotes = ["要求冷却。", "要求保温。"]
    issues = file_claim_issues(body, levels, quotes, comparison="比较讲义与官网")
    assert (not issues) is valid
    assert file_claims_match(body, levels, quotes)
