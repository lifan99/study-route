"""Conversation lifecycle through the public API with a disposable chat worker."""

from chat_activity_client import chat_client
from library_fixture import put_selection
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, append
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_task_api import command, listing
from test_workspace_files import base, item, seed


def page(client, url, **params):
    return client.get(url + "/chats", params=params).raise_for_status().json()


def archive(client, url, sid, value=True):
    return client.put(url + "/chat-archive", params={"session_id": sid, "archived": value})


def test_delete_empty_chat_only_in_owner_project_and_reject_stale_writers(tmp_path):
    pid, _, other = setup(tmp_path, None)
    url = base(pid)
    with chat_client(tmp_path, url, script=NativeScript([])) as c:
        assert not page(c, url)["has_hidden"]
        sid = c.post(url + "/chats").raise_for_status().json()["session_id"]
        key = {"session_id": sid}
        choice = url + "/chat-library-selection/" + sid
        before_delete = c.get(choice).raise_for_status()
        assert page(c, url)["sessions"][0]["empty"] is True
        assert archive(c, url, sid).status_code == 409
        assert c.delete(base(other) + "/chats", params=key).status_code == 404
        assert c.delete(url + "/chats", params=key).status_code == 204
        assert page(c, url) == {"sessions": [], "before": None, "has_hidden": True}
        assert page(c, url, archived=True)["sessions"] == []
        assert archive(c, url, sid, False).status_code == 404
        assert c.get(url + "/chat-history", params=key).status_code == 404
        assert (
            c.put(
                choice,
                json=before_delete.json(),
                headers={"If-Match": before_delete.headers["etag"]},
            ).status_code
            == 404
        )
        body = spec("stale", "来自旧页面的消息", **key)
        assert c.post(url + "/runs/activity", json=body).status_code == 404
        assert page(c, url)["sessions"] == []


def test_archive_restore_keeps_history_tasks_files_and_grants_across_restart(tmp_path):
    pid, _, other = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "笔记.md", "原文")
    sid = "team/tasks"
    key = {"session_id": sid}
    choice = url + "/chat-library-selection/" + sid
    with chat_client(tmp_path, url, script=NativeScript([answer("相似度")])) as c:
        put_selection(c, choice, json={"mode": "none", "library_ids": []}).raise_for_status()
        assert page(c, url)["sessions"][0]["empty"]
        run = submit(c, url, spec("q", "新聊天", **key))
        observed(c, run, "completed")
        # A stale sidebar and even a title identical to a fresh chat are insufficient.
        assert c.delete(url + "/chats", params=key).status_code == 409
        history = c.get(url + "/chat-history", params=key).raise_for_status().json()
        tasks = c.get(url + "/chat-tasks", params=key).raise_for_status().json()
        assert history["messages"][0]["text"] == "相似度" and tasks["tasks"]
        assert archive(c, base(other), sid).status_code == 404
        assert archive(c, url, sid).status_code == 204
        assert not page(c, url)["sessions"]
        assert not c.get(url + "/chat-origins").json()["discussions"]
        assert not page(c, base(other), archived=True)["sessions"]
        assert c.delete(url + "/chats", params=key).status_code == 409

    with chat_client(tmp_path, url, script=NativeScript([answer("第二次回答")])) as c:
        (saved,) = page(c, url, archived=True)["sessions"]
        assert saved["session_id"] == sid and saved["empty"] is False
        assert c.get(url + "/chat-history", params=key).json() == history
        assert c.get(url + "/chat-tasks", params=key).json() == tasks
        assert c.get(item(pid, fid)).raise_for_status().text == "原文"
        assert archive(c, url, sid, False).status_code == 204
        assert c.get(choice).json()["mode"] == "none"
        assert c.get(url + "/chat-origins").json()["discussions"][0]["session_id"] == sid
        assert page(c, url)["sessions"][0]["session_id"] == sid
        assert archive(c, url, sid).status_code == 204
        # Sending from a tab opened before archiving must not hide new work.
        observed(c, submit(c, url, spec("q2", "继续", **key)), "completed")
        assert not page(c, url, archived=True)["sessions"]
        assert len(c.get(url + "/chat-history", params=key).json()["messages"]) == 2


def test_pending_approval_is_not_hidden_or_canceled_by_archive(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "笔记.md", "原文")
    with chat_client(tmp_path, url, script=NativeScript([append("one")])) as c:
        run = submit(c, url, spec("pending", "追加一行"))
        observed(c, run, "waiting")
        task = listing(c, url)[0]
        assert archive(c, url, "private-chat").status_code == 409
        assert listing(c, url) == [task]
        assert page(c, url)["sessions"]
        command(c, url, task, "cancel").raise_for_status()
        assert archive(c, url, "private-chat").status_code == 204
        assert c.get(item(pid, fid, 2)).status_code == 404
