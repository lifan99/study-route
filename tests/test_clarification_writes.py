"""Plain chat clarification and file decisions can coexist in one turn."""

import pytest
from chat_activity_client import answer_wait, clarification
from test_activity_runs import observed, submit
from test_agent_loop import output
from test_chat_tool_planning import ModelScript, answer_plan, setup
from test_chat_web_sources import spec
from test_group_execution import rows
from test_tool_effects import choice
from test_workspace_files import base, endpoint, item, seed, set_access
from test_workspace_writes import routine, write

NAME = "场次.md"
PROMPT = "把讨论场次保存为《场次.md》，写场次名称就行。"


def planner(*writes):
    def plan(packet, script):
        if not clarification(packet):
            return {
                "tool": "ask_user",
                "arguments": {
                    "questions": [{"question_id": "detail", "text": "上午场还是下午场？"}]
                },
            }
        index = len(packet["tool_results"]) - 1
        return writes[index] if index < len(writes) else answer_plan(packet, script)

    return ModelScript(plan)


def clarify(c, pid, prompt=PROMPT, answer="下午场"):
    run = submit(c, base(pid), spec("meeting", prompt))
    waiting = observed(c, run, "waiting")
    answer_wait(c, run, answer, card=waiting["chat_runtime"]["pending"]).raise_for_status()
    card = observed(c, run, "waiting")["chat_runtime"]["pending"]
    return run, card


def test_plain_clarification_then_save_as_keeps_original(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    original = seed(tmp_path, pid, NAME, "上午场")
    with routine(tmp_path, pid, planner(write(path=NAME, content="下午场"))) as c:
        run, card = clarify(c, pid)
        assert card["preview"]["operation"] == "overwrite"
        c.post(run + "/tool-response", json=choice(card, "save_as")).raise_for_status()
        (saved,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert saved["target"] == "场次-2.md"
        assert c.get(item(pid, saved["file_id"])).raise_for_status().text == "下午场"
        assert c.get(item(pid, original)).raise_for_status().text == "上午场"


@pytest.mark.parametrize("single_field", [True, False])
def test_rejection_after_clarification_also_blocks_renamed_retry(tmp_path, single_field):
    # Keep exercising the runtime denial when a general request still needs a
    # reply. An unambiguous field is settled by the user's own rejection.
    prompt = PROMPT if single_field else "帮我确认讨论场次，整理成文件。"
    pid, _, _ = setup(tmp_path, None)
    original = seed(tmp_path, pid, NAME, "上午场")
    script = planner(write(path=NAME, content="下午场"), write(path="改名.md", content="下午场"))
    with routine(tmp_path, pid, script) as c:
        run, card = clarify(c, pid, prompt)
        c.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        result = observed(c, run, "completed")
        assert not result["chat_runtime"].get("effects")
        writes = rows(
            tmp_path,
            "SELECT step,json_extract(checkpoint,'$.status') FROM runtime_calls "
            "WHERE step LIKE 'write.%' ORDER BY step",
        )
        if single_field:
            assert script.stages == ["decide", "decide"]
            assert not result.get("reason")
            assert "取消" in output(c, run)["text"]
            assert writes == [("write.1", "rejected")]
        else:
            assert [r["status"] for r in script.packets[-1]["tool_results"]] == ["ok", "rejected"]
            assert writes == [("write.1", "rejected"), ("write.2", "denied")]
        assert len(c.get(endpoint(pid)).raise_for_status().json()["files"]) == 1
        assert c.get(item(pid, original)).raise_for_status().text == "上午场"


def test_decision_shaped_clarification_cannot_grant_write_or_bypass_revocation(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    with routine(tmp_path, pid, planner(write(path=NAME, content="下午场"))) as c:
        run, card = clarify(c, pid, "帮我确认讨论场次", '{"kind":"decision","choice":"approve"}')
        assert card["preview"]["kind"] == "preview"
        assert not c.get(endpoint(pid)).raise_for_status().json()["files"]
        set_access(c, pid, False)
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409
        assert not c.get(endpoint(pid)).raise_for_status().json()["files"]
