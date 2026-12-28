"""Check the instructions sent over native HTTP, without a live provider."""

import json

import pytest
from native_chat import NativeScript
from test_native_gateway import ANSWER, ask, route

from study_route.tools import ToolCatalog, file_tools

WRITE = ToolCatalog(file_tools.definitions(None)).get("write_file").spec()
COMPARE = "对照教材和网站的验收要求，注明出处并保存一份说明。"
PASSAGE = {"id": "p1", "text": "收货时核对箱号。"}
PAGE = {"data": {"kind": "page", "id": "w1", "text": "交付前检查封条。"}}


def request_guide(prompt=COMPARE, *, saved=False, results=(PAGE,), **extra):
    facts = dict(current=prompt, passages=[PASSAGE], tool_results=list(results), **extra)
    script = NativeScript([ANSWER])
    ask(route(script), dict(facts=facts, tools=() if saved else (WRITE,), report_save=saved))
    (request,) = script.requests
    if saved:
        assert "tools" not in request
    else:
        assert [tool["function"]["name"] for tool in request["tools"]] == ["write_file"]
    system, user = request["messages"]
    assert system["role"] == "system" and json.loads(user["content"]) == facts
    return system["content"]


def test_mixed_draft_keeps_each_statement_with_its_own_source():
    guide = request_guide()
    assert "跨来源比较" in guide and "citations" in guide
    assert "write_file" in guide and "保存状态由系统" not in guide
    # Changing the subject does not inject a solved example into the instructions.
    assert guide == request_guide("逐项比较两种修辞的定义，并写一段读后笔记。")
    assert all(
        s not in guide for s in ("收货", "出库", "批号", PASSAGE["text"], PAGE["data"]["text"])
    )


def test_saved_comparison_uses_the_attributed_sentences_as_the_answer():
    guide = request_guide(saved=True)
    assert "保存状态由系统" in guide and "write_file" not in guide
    assert "passage_id" in guide and "web_id" in guide
    assert "跨来源比较" not in guide


@pytest.mark.parametrize("saved", [False, True])
def test_explicit_gap_check_still_requires_full_scope(saved):
    guide = request_guide("检查网页是否遗漏教材列出的验收项目，保存核对结果。", saved=saved)
    assert "已读完整范围" in guide and "检索未命中" in guide


@pytest.mark.parametrize("saved", [False, True])
def test_single_source_does_not_trigger_comparison(saved):
    guide = request_guide("只按教材整理验收项目并保存。", saved=saved, results=())
    assert "跨来源比较" not in guide
    assert "passages[].id" in guide and "已读完整范围" in guide


def test_rejected_draft_keeps_its_own_repair_instructions():
    repair = request_guide(tool_feedback=[dict(reason="invalid_draft", tool="write_file")])
    assert "再次调用 write_file" in repair
    assert "再次调用 write_file" not in request_guide()
    assert "再次调用 write_file" not in request_guide(
        tool_feedback=[dict(reason="invalid_draft", tool="write_memory")]
    )
