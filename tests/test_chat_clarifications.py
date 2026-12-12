"""Submit, refresh, answer and cancel the same chat through workbench HTTP routes."""

import json
from threading import Event

from chat_activity_client import chat_client, prepare_chat
from test_activity_runs import observed, submit
from test_chat_tool_planning import ModelScript


def clarify(packet, script):
    if packet["prompt"] == "Which condition?" and not packet["clarification"]:
        return {"action": "clarify", "question": "Which label?", "source_required": False}
    return {"action": "answer", "source_required": False}


def request(key="clarify"):
    return dict(activity="chat", request_id=key, prompt="Which condition?", session_id="reader")


def test_wait_survives_reopen_and_only_the_observed_answer_drives_one_continuation(tmp_path):
    url, _ = prepare_chat(tmp_path)
    other, _ = prepare_chat(tmp_path)
    script = ModelScript(clarify)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        waiting = observed(c, run, "waiting")
        detail = run.replace("/runs/activity/", "/activities/")
        before = c.get(detail).json()
        assert before["output"] == {"kind": "clarification", "text": "Which label?"}
        assert c.post(detail + "/display", json={"delivery": "delivered"}).status_code == 422
    with chat_client(tmp_path, url, script=script) as c:
        assert c.get(run).json() == waiting and c.get(detail).json() == before
        cursor = waiting["last_seq"]
        body = {"after": cursor, "answer": "Private label 472"}
        assert c.post(run.replace(url, other) + "/answer", json=body).status_code == 404
        for change in ({"tools": ["web"]}, {"answer": "   "}):
            assert c.post(run + "/answer", json=body | change).status_code == 422
        for wrong in (cursor - 1, cursor + 1):
            assert c.post(run + "/answer", json=body | {"after": wrong}).status_code == 409
        assert c.post(run + "/retry", params={"after": cursor}).status_code == 409
        assert c.get(run).json() == waiting and script.stages == ["plan"]
        receipt = c.post(run + "/answer", json=body).raise_for_status().json()
        done = observed(c, run, "completed")
        replay = c.post(run + "/answer", json=body).raise_for_status().json()
        assert replay == c.get(run, params={"after": cursor}).raise_for_status().json()
        assert replay["run_id"] == receipt["run_id"]
        assert c.post(run + "/answer", json=body | {"answer": "Different"}).status_code == 409
        assert submit(c, url, request()) == run and c.get(run).json() == done
        assert [e["state"] for e in done["events"]] == [
            "queued",
            "running",
            "waiting",
            "queued",
            "running",
            "completed",
        ]
        assert script.stages == ["plan", "plan", "answer"]
        assert script.packets[-1]["clarification"]["answer"] == body["answer"]
        assert body["answer"] not in json.dumps(done) and c.get(url).json()["turns"] == []


def test_canceled_wait_rejects_the_observed_answer_without_execution(tmp_path):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(clarify)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        wait = observed(c, run, "waiting")
        stopped = c.post(run + "/cancel").raise_for_status().json()
        assert stopped["state"] == "canceled"
        assert (
            c.post(run + "/answer", json={"after": wait["last_seq"], "answer": "index"}).status_code
            == 409
        )
        assert c.get(run).json() == stopped and script.stages == ["plan"]


def test_duplicate_inflight_answer_and_cancel_fence_late_reply(tmp_path):
    url, _ = prepare_chat(tmp_path)
    entered, release = Event(), Event()

    def delayed(packet, script):
        if packet["clarification"]:
            entered.set()
            assert release.wait(8)
        return clarify(packet, script)

    script = ModelScript(delayed)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, request())
        wait = observed(c, run, "waiting")
        body = {"after": wait["last_seq"], "answer": "Synthetic late clarification"}
        try:
            receipt = c.post(run + "/answer", json=body).raise_for_status().json()
            assert entered.wait(5)
            progress = c.get(run, params={"after": wait["last_seq"]}).raise_for_status().json()
            assert progress["state"] == "running" and progress["run_id"] == receipt["run_id"]
            assert c.post(run + "/answer", json=body).raise_for_status().json() == progress
            assert c.post(run + "/answer", json=body | {"answer": "other"}).status_code == 409
            stopped = c.post(run + "/cancel").raise_for_status().json()
        finally:
            release.set()
    with chat_client(tmp_path, url, script=script) as c:
        page = c.get(run).json()
        assert page["state"] == "canceled" and page["last_seq"] == stopped["last_seq"]
        assert script.stages == ["plan", "plan"]
        detail = run.replace("/runs/activity/", "/activities/")
        assert c.get(detail).json()["output"].get("kind") != "answer"
        assert c.post(detail + "/display", json={"delivery": "delivered"}).status_code == 422


def test_followup_recalls_clarified_condition_only_within_current_memory_epoch(tmp_path):
    url, _ = prepare_chat(tmp_path)
    script = ModelScript(clarify)
    with chat_client(tmp_path, url, script=script) as c:
        memory = (
            c.post(
                url + "/organizer/memories",
                json={"source": "合成", "text": "合成", "enabled": True},
            )
            .raise_for_status()
            .json()
        )
        run = submit(c, url, request())
        wait = observed(c, run, "waiting")
        c.post(
            run + "/answer", json={"after": wait["last_seq"], "answer": "index 472"}
        ).raise_for_status()
        parent = observed(c, run, "completed")["run_id"]
        child = request("next") | {"parent_run_id": parent, "prompt": "index followup"}
        observed(c, submit(c, url, child), "completed")
        assert script.packets[-1]["history"][-1]["clarifications"][-1]["answer"] == "index 472"
        c.delete(
            url + "/organizer/memories/" + memory["id"], params={"version": memory["version"]}
        ).raise_for_status()
        observed(c, submit(c, url, child | {"request_id": "after-delete"}), "completed")
        assert not script.packets[-1]["history"]
