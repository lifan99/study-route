"""Only the host settles a declined note. Usable ordinary answers still go to the student."""

import pytest
from chat_activity_client import chat_client
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, output
from test_chat_tool_planning import setup
from test_chat_turn_policy import scripted
from test_chat_web_sources import spec
from test_declined_answer import decline
from test_group_execution import rows
from test_learning_files import FILE, write
from test_workspace_files import base, endpoint


@pytest.mark.parametrize("status", ["missing", "partial"])
def test_review_gaps_do_not_withdraw_independent_prose(tmp_path, status):
    pid, _, _ = setup(tmp_path, None)
    question = "用自己的话解释力矩。"
    note = f"顺便整理成《{FILE}》。"
    lesson = "同样大的力，沿着垂直门板的方向推，越靠近门把手，力臂越长，就越容易推开门。"
    draft = "这一行只在预览里。"
    review = dict(
        revision=1,
        items=[dict(quote=question, status="done"), dict(quote=note, status=status)],
        missing=[note],
    )
    script = scripted(
        write({}, content=draft, cited=False),
        answer(dict(text="文件已经保存。" + lesson, citations=[], review=review)),
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("notes", question + note))
        decline(client, run)
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        assert lesson in text and "取消" in text
        assert "已经保存" not in text and "已保存" not in text and draft not in text
        assert page.get("reason") == "partial" and not page["chat_runtime"].get("effects")
        assert not client.get(endpoint(pid)).json()["files"]
        assert rows(tmp_path, "SELECT COUNT(*) FROM workspace_file_commits") == [(0,)]
        assert len(script.requests) == 2
        assert all(t["name"] != "write_file" for t in script.packets[-1]["tools"])


def test_refused_note_cannot_reopen_under_a_new_name(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    script = scripted(
        write({}, content="关于力矩", cited=False),
        call("copy", "write_file", operation="create", path="另一份.md", content="关于力矩"),
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("notes", f"解释力矩。顺便整理成《{FILE}》。"))
        decline(client, run)
        assert observed(client, run, "completed")["reason"] == "partial"
        assert len(script.requests) == 2 and "取消" in output(client, run)["text"]
        assert not client.get(endpoint(pid)).json()["files"]
        assert rows(tmp_path, "SELECT COUNT(*) FROM runtime_effects") == [(1,)]
