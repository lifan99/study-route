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
    assert "并列原句即可" in guide and "不再重述" in guide
    assert "单方陈述只标该来源的编号" in guide
    assert "重述也须就近标注" in guide
    assert "保存状态由系统" not in guide


def test_saved_comparison_uses_the_attributed_sentences_as_the_answer():
    guide = request_guide(saved=True)
    assert "并列原句即可" in guide and "不再重述" in guide
    assert "各句点明来源" in guide and "各自的原句放入 citations" in guide
    assert "不写操作状态、文件名或引用编号" in guide
    assert "单方陈述只标" not in guide and "跨来源比较" not in guide


@pytest.mark.parametrize("saved", [False, True])
def test_explicit_gap_check_still_requires_full_scope(saved):
    guide = request_guide("检查网页是否遗漏教材列出的验收项目，保存核对结果。", saved=saved)
    assert "用户明确要求查缺" in guide and "核实指定范围" in guide
    assert "不能把检索未命中当作原文未记载" in guide


@pytest.mark.parametrize("saved", [False, True])
def test_single_source_does_not_trigger_comparison(saved):
    guide = request_guide("只按教材整理验收项目并保存。", saved=saved, results=())
    assert "并列原句即可" not in guide and "跨来源比较" not in guide
    assert "分别说明有据的值和原文未注明的字段" in guide


def test_rejected_draft_keeps_its_own_repair_instructions():
    guide = request_guide(tool_feedback=[dict(reason="invalid_draft", tool="write_file")])
    assert "当前是草稿纠错轮" in guide and "并列原句即可" not in guide
