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
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("steps", "请合并三份流程，保存为新流程.md"))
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
        (effect,) = observed(client, run, "completed")["chat_runtime"]["effects"]
        saved = client.get(item(pid, effect["file_id"], 1)).raise_for_status().text
        assert saved.startswith(body)
        assert all(quote in saved[len(body) :] for quote in quotes)
        assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]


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
