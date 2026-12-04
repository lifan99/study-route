"""WF-02: one project-bound chat survives waiting, replay, conflicts, and cancellation."""

import json
from threading import Event

from test_activity_runs import observed, submit
from test_app import api
from test_quiz_workflow import TEXT, setup_quiz


class ClarifyingAuthor:
    def __init__(self, rounds=1):
        self.rounds = rounds
        self.calls = []

    def compose(self, *, name, context, **kwargs):
        assert name == "activity_chat"
        clarifications = context.get("clarifications", [])
        if context.get("phase") == "verify_support":
            return {
                "answers_question": True,
                "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}]
                if context["claims"] == [TEXT]
                else [],
            }
        self.calls.append(context)
        if len(clarifications) < self.rounds:
            # Even when the model includes teaching, the unreceipted question must be neutral.
            return {"kind": "clarification", "text": "Synthetic secret hint", "sources": []}
        return {
            "kind": "answer",
            "text": TEXT,
            "sources": [{"passage_id": context["passages"][0]["id"], "quote": TEXT}],
        }


def request(quiz):
    return dict(
        request_id="chat-wait",
        activity="chat",
        prompt="index",
        session_id="student",
        material_ids=quiz["material_ids"],
    )


def test_wait_survives_reopen_and_only_the_observed_answer_drives_one_continuation(tmp_path):
    author = ClarifyingAuthor(rounds=2)
    with api(tmp_path, author) as c:
        url, quiz = setup_quiz(c)
        spec = request(quiz)
        endpoint = submit(c, url, spec)
        details = endpoint.replace("/runs/activity/", "/activities/")
        waiting = observed(c, endpoint, "waiting")
        assert waiting["reason"] == "clarification_required" and waiting["has_checkpoint"]
        before = c.get(details).raise_for_status().json()
        assert before["state"] == "awaiting_answer"
        question = before["output"]["text"]
        assert question and "Synthetic secret hint" not in question
        assert c.post(details + "/display", json={"delivery": "delivered"}).status_code == 422
        assert submit(c, url, spec) == endpoint
        other, _ = setup_quiz(c)
    with api(tmp_path, author) as c:
        assert c.get(endpoint).json() == waiting
        assert c.get(details).json() == before
        cursor = waiting["last_seq"]
        first = {"after": cursor, "answer": "Which index label?"}
        assert c.post(endpoint.replace(url, other) + "/answer", json=first).status_code == 404
        assert c.post(endpoint + "/answer", json=first | {"tools": ["web"]}).status_code == 422
        assert c.post(endpoint + "/answer", json=first | {"answer": "   "}).status_code == 422
        for wrong in (cursor - 1, cursor + 1):
            assert c.post(endpoint + "/answer", json=first | {"after": wrong}).status_code == 409
        assert c.post(endpoint + "/retry?after=" + str(cursor)).status_code == 409
        assert c.post(endpoint + "/confirm?after=" + str(cursor)).status_code == 409
        assert len(author.calls) == 1 and c.get(endpoint).json() == waiting
        c.post(endpoint + "/answer", json=first).raise_for_status()
        next_wait = observed(c, endpoint, "waiting")
        assert next_wait["last_seq"] > cursor
        assert c.post(endpoint + "/answer", json=first).json()["last_seq"] == next_wait["last_seq"]
        assert c.post(endpoint + "/answer", json=first | {"answer": "Different"}).status_code == 409
        assert c.get(endpoint).json() == next_wait and len(author.calls) == 2
        second = {"after": next_wait["last_seq"], "answer": "The index lookup."}
        c.post(endpoint + "/answer", json=second).raise_for_status()
        done = observed(c, endpoint, "completed")
        assert [e["state"] for e in done["events"]] == [
            "queued",
            "running",
            "waiting",
            "queued",
            "running",
            "waiting",
            "queued",
            "running",
            "completed",
        ]
        assert submit(c, url, spec) == endpoint
        assert (
            c.post(url + "/runs/activity", json=spec | {"prompt": second["answer"]}).status_code
            == 409
        )
        assert c.post(endpoint + "/answer", json=second).json()["run_id"] == done["run_id"]
        assert c.get(endpoint).json() == done and len(author.calls) == 3
        assert [ctx["prompt"] for ctx in author.calls] == [spec["prompt"]] * 3
        assert author.calls[-1]["clarifications"] == [
            {"question": question, "answer": first["answer"]},
            {"question": question, "answer": second["answer"]},
        ]
        result = c.get(details).json()
        assert result["prompt"] == before["prompt"] and result["editions"] == before["editions"]
        assert result["output"]["text"] == TEXT
        assert result["output"]["sources"][0]["version"] in before["editions"].values()
        assert first["answer"] not in json.dumps(done) and second["answer"] not in json.dumps(done)
        assert c.get(url).json()["turns"] == []


def test_canceled_wait_rejects_the_observed_answer_without_execution(tmp_path):
    author = ClarifyingAuthor()
    with api(tmp_path, author) as c:
        url, quiz = setup_quiz(c)
        endpoint = submit(c, url, request(quiz))
        wait = observed(c, endpoint, "waiting")
        stopped = c.post(endpoint + "/cancel").raise_for_status().json()
        assert stopped["state"] == "canceled"
        assert (
            c.post(
                endpoint + "/answer", json={"after": wait["last_seq"], "answer": "index"}
            ).status_code
            == 409
        )
        assert len(author.calls) == 1 and c.get(endpoint).json() == stopped


def test_duplicate_inflight_answer_and_cancel_fence_late_reply(tmp_path, monkeypatch):
    from zhibu.activities import jobs

    entered, release, finished = Event(), Event(), Event()

    class Delayed(ClarifyingAuthor):
        def compose(self, **kw):
            if kw["context"].get("clarifications"):
                entered.set()
                assert release.wait(5)
            return super().compose(**kw)

    with api(tmp_path, Delayed()) as c:
        url, quiz = setup_quiz(c)
        endpoint = submit(c, url, request(quiz))
        wait = observed(c, endpoint, "waiting")
        details = endpoint.replace("/runs/activity/", "/activities/")
        original_output = c.get(details).json()["output"]
        original_drive = jobs.drive
        workers = []

        def drive(*args):
            workers.append(args[4])
            try:
                original_drive(*args)
            finally:
                finished.set()

        monkeypatch.setattr(jobs, "drive", drive)
        body = {"after": wait["last_seq"], "answer": "Synthetic late clarification"}
        c.post(endpoint + "/answer", json=body).raise_for_status()
        try:
            assert entered.wait(5)
            c.post(endpoint + "/answer", json=body).raise_for_status()
            assert c.post(endpoint + "/answer", json=body | {"answer": "other"}).status_code == 409
            stopped = c.post(endpoint + "/cancel").raise_for_status().json()
        finally:
            release.set()
        assert finished.wait(5)
        assert workers == [wait["run_id"]]
        assert c.get(endpoint).json() == stopped and stopped["state"] == "canceled"
        assert c.get(details).json()["output"] == original_output
        assert c.post(details + "/display", json={"delivery": "delivered"}).status_code == 422


def test_followup_recalls_clarified_condition_only_within_current_memory_epoch(tmp_path):
    class Followup(ClarifyingAuthor):
        def compose(self, *, context, **kwargs):
            if context.get("phase") == "answer" and context.get("prompt") == "index followup":
                self.calls.append(context)
                return {
                    "text": TEXT,
                    "sources": [{"passage_id": context["passages"][0]["id"], "quote": TEXT}],
                }
            return super().compose(context=context, **kwargs)

    model = Followup()
    with api(tmp_path, model) as c:
        url, quiz = setup_quiz(c)
        spec = request(quiz)
        memory = (
            c.post(
                url + "/organizer/memories",
                json={"source": "合成", "text": "合成", "enabled": True},
            )
            .raise_for_status()
            .json()
        )
        run = submit(c, url, spec)
        wait = observed(c, run, "waiting")
        c.post(
            run + "/answer", json={"after": wait["last_seq"], "answer": "index 472"}
        ).raise_for_status()
        done = observed(c, run, "completed")
        child = spec | {
            "request_id": "next",
            "parent_run_id": done["run_id"],
            "prompt": "index followup",
        }
        observed(c, submit(c, url, child), "completed")
        history = model.calls[-1]["history"]
        assert history[-1]["clarifications"][-1]["answer"] == "index 472"
        c.delete(url + "/organizer/memories/" + memory["id"]).raise_for_status()
        observed(c, submit(c, url, child | {"request_id": "after-delete"}), "completed")
        assert model.calls[-1]["history"] == []
