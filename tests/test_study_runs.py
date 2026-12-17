"""Observe the same teaching claim through both HTTP entries and a reopened database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic, sleep

from test_app import api, pdf, project
from test_short_answer_flow import Tutor

from study_route.agent.model import ModelUnavailable
from study_route.db import connect


def submission(client):
    url = "/api/projects/" + project(client)
    card = client.get(url).json()["question"]
    material = client.post(url + "/materials", files={"file": ("讲义.pdf", pdf())}).json()["id"]
    return url, {
        "submission_id": "PRIVATE-REQUEST",
        "answer": "PRIVATE-STUDENT direction changes",
        "question_id": card["question_id"],
        "objective_id": card["objective_id"],
        "material_ids": [material],
    }


def observed(client, run, state, *, usage=None):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        page = client.get(run).raise_for_status().json()
        if page["state"] == state and (usage is None or page["usage"] == usage):
            return page
        sleep(0.01)
    raise AssertionError(page)


def test_canceled_inflight_claim_cannot_publish_teaching_or_reopen_on_replay(tmp_path):
    entered, release = Event(), Event()

    class Blocked(Tutor):
        def reply(self, **kwargs):
            entered.set()
            assert release.wait(8)
            from dataclasses import replace

            return replace(super().reply(**kwargs), usage={"total_tokens": 23})

    tutor = Blocked()
    with api(tmp_path, tutor) as c, ThreadPoolExecutor(1) as pool:
        url, body = submission(c)
        other = "/api/projects/" + project(c)
        entry = url + "/runs/study"
        assert c.post(entry, json={}).status_code == 422
        pending = pool.submit(c.post, entry, json=body)
        try:
            assert entered.wait(4)
            started = c.post(entry, json=body).raise_for_status().json()
            assert started["state"] == "running" and started["usage"] == {}
            assert c.post(entry, json=body | {"answer": "changed"}).status_code == 409
            run = entry + "/" + started["run_id"]
            wrong = other + "/runs/study/" + started["run_id"]
            assert c.get(wrong).status_code == c.post(wrong + "/cancel").status_code == 404
            assert c.post(wrong + "/retry?after=1").status_code == 404
            canceled = c.post(run + "/cancel").raise_for_status().json()
            assert canceled["state"] == "canceled"
            assert c.post(run + "/cancel").json() == canceled
        finally:
            release.set()
        assert pending.result().status_code == 202
        assert canceled["usage"] == {}
        canceled = observed(c, run, "canceled", usage={"total_tokens": 23})
        tail = c.get(run, params={"after": started["last_seq"]}).json()
        assert [event["state"] for event in tail["events"]] == ["canceled"]
        assert tail["cursor"] == tail["last_seq"] and not tail["has_more"]
        assert c.post(entry, json=body).json() == canceled
        assert c.post(run + "/retry", params={"after": tail["cursor"]}).status_code == 409
        assert c.post(url + "/turns", json=body).json()["state"] == "failed"
        assert "PRIVATE" not in str(canceled) and tutor.calls == 1
        snapshot = c.get(url).json()
        assert len(snapshot["turns"]) == 1
        turn = snapshot["turns"][0]
        assert turn["status"] is None and not turn["text"] and turn["next_question_id"] is None
        assert snapshot["question"]["question_id"] == body["question_id"]


def test_study_retry_cursor_and_attempt_budget_survive_reopen(tmp_path):
    class Unavailable(Tutor):
        def reply(self, **kwargs):
            self.calls += 1
            failure = ModelUnavailable("PRIVATE-MODEL-ERROR and PRIVATE-KEY")
            failure.usage = {"total_tokens": 7, "PRIVATE-METER": 99}
            raise failure

    tutor = Unavailable()
    with api(tmp_path, tutor) as c:
        url, body = submission(c)
        entry = url + "/runs/study"
        response = c.post(entry, json=body)
        assert response.status_code == 202
        run = entry + "/" + response.json()["run_id"]
        failed = observed(c, run, "failed")
        assert failed["state"] == "failed" and failed["reason"] == "model_unavailable"
        assert "PRIVATE" not in str(failed)
        assert "PRIVATE" not in c.get(url).json()["turns"][0]["error"]
        assert failed["usage"] == {"total_tokens": 7}
        assert c.post(entry, json=body).json() == failed
    with api(tmp_path, tutor) as c:
        assert c.get(run).json() == failed
        for after in (failed["last_seq"] + 1, 2**80):
            assert c.get(run, params={"after": after}).status_code == 409
        for attempt in (2, 3):
            seq = failed["last_seq"]
            assert c.post(run + "/retry", params={"after": seq - 1}).status_code == 409
            assert c.post(run + "/retry", params={"after": seq}).is_success
            assert c.post(run + "/retry", params={"after": seq}).status_code == 409
            failed = observed(c, run, "failed")
            assert failed["usage"] == {"total_tokens": attempt * 7}
        assert failed["reason"] == "budget_exhausted"
        from test_materials import pdf_bytes

        c.post(
            url + "/materials", files={"file": ("讲义.pdf", pdf_bytes("Later edition."))}
        ).raise_for_status()
        assert c.post(run + "/retry", params={"after": failed["last_seq"]}).status_code == 409
        assert c.get(run).json() == failed and tutor.calls == 3


def test_expired_worker_cannot_commit_without_any_replacement_request(tmp_path):
    entered, release = Event(), Event()

    class Stalled(Tutor):
        def reply(self, **kwargs):
            entered.set()
            assert release.wait(8)
            return super().reply(**kwargs)

    with api(tmp_path, Stalled()) as c, ThreadPoolExecutor(1) as pool:
        url, body = submission(c)
        pending = pool.submit(c.post, url + "/turns", json=body)
        try:
            assert entered.wait(4)
            with closing(connect(tmp_path)) as db, db:
                db.execute("UPDATE study_turns SET lease_until=0")
        finally:
            release.set()
        assert pending.result().status_code == 409
        turn = c.get(url).json()["turns"][0]
        assert turn["state"] == "failed" and turn["next_question_id"] is None
        run = url + "/runs/study/" + turn["id"]
        interrupted = c.get(run).raise_for_status().json()
        assert interrupted["state"] == "interrupted"
        assert c.post(run + "/retry", params={"after": interrupted["last_seq"]}).is_success
        done = observed(c, run, "completed")
        assert done["state"] == "completed"
        assert [e["state"] for e in done["events"]].count("running") == 2
        assert len(c.get(url).json()["turns"]) == 1


def test_legacy_run_without_events_is_readable_without_inventing_steps(tmp_path):
    tutor = Tutor()
    with api(tmp_path, tutor) as c:
        url, body = submission(c)
        original = c.post(url + "/turns", json=body).raise_for_status().json()
    with closing(connect(tmp_path)) as db, db:
        # Reopen a database with the original teaching record and no workflow history.
        db.execute("DROP TABLE IF EXISTS study_run_events")
    with api(tmp_path, tutor) as c:
        run = url + "/runs/study/" + original["id"]
        saved = c.get(run)
        assert saved.status_code == 200
        page = saved.json()
        assert page["state"] == "completed" and page["has_checkpoint"]
        assert page["last_seq"] == page["cursor"] == 0 and page["events"] == []
        assert c.post(url + "/runs/study", json=body).json() == page
        assert tutor.calls == 1


def test_lease_is_checked_after_waiting_for_final_write_lock(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    import pytest
    from test_study import FixedModel, reply

    from study_route.turns import service

    moment = [1.0]
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: moment[0]))
    entered, release, trying_write = Event(), Event(), Event()
    with api(tmp_path, Tutor()) as c:
        url, body = submission(c)

    def open_db():
        db = connect(tmp_path)

        def trace(sql):
            if release.is_set() and (
                sql.startswith("BEGIN IMMEDIATE") or sql.startswith("UPDATE study_turns SET state=")
            ):
                trying_write.set()

        db.set_trace_callback(trace)
        return db

    def delayed(answer, passages):
        entered.set()
        assert release.wait(8)
        return reply(answer, passages)

    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(
            service.submit,
            open_db,
            FixedModel(delayed),
            url.split("/")[-1],
            body["submission_id"],
            body["answer"],
            body["material_ids"],
        )
        try:
            assert entered.wait(3)
            with closing(sqlite3.connect(tmp_path / "study-route.sqlite3")) as lock, lock:
                lock.execute("BEGIN IMMEDIATE")
                release.set()
                assert trying_write.wait(3)
                moment[0] += service.LEASE_SECONDS + 1
        finally:
            release.set()
        with pytest.raises(service.TurnBusy):
            pending.result()


def test_invalid_evidence_keeps_reported_tokens_without_publishing_reply(tmp_path):
    from dataclasses import replace

    class InvalidQuote(Tutor):
        def reply(self, **kwargs):
            result = super().reply(**kwargs)
            return replace(result, evidence_quote="PRIVATE-INVENTED", usage={"total_tokens": 16})

    with api(tmp_path, InvalidQuote()) as c:
        url, body = submission(c)
        receipt = c.post(url + "/runs/study", json=body).raise_for_status().json()
        run = url + "/runs/study/" + receipt["run_id"]
        failed = observed(c, run, "failed")
        assert failed["usage"] == {"total_tokens": 16}
        assert (failed["state"], failed["reason"]) == ("failed", "invalid_output")
        assert "PRIVATE" not in str(failed)
        turn = c.get(url).json()["turns"][0]
        assert turn["usage"] == failed["usage"] and turn["status"] is None


def test_canceled_coverage_receipt_is_counted_without_issuing_second_http_request(tmp_path):
    import json

    import httpx
    from test_agent import envelope

    from study_route.agent.runtime import OpenAICompatibleModel

    entered, release = Event(), Event()
    calls = []

    def provider(request):
        name = json.loads(request.content)["response_format"]["json_schema"]["name"]
        calls.append(name)
        if name == "material_coverage":
            entered.set()
            assert release.wait(8)
        return httpx.Response(200, json=envelope({"status": "full", "missing_basis": ""}))

    model = OpenAICompatibleModel(
        base_url="http://localhost/v1", model="controlled", transport=httpx.MockTransport(provider)
    )
    with api(tmp_path, model) as c, ThreadPoolExecutor(1) as pool:
        url, body = submission(c)
        # The synchronous caller supplies a definite worker-finished boundary.
        active = pool.submit(c.post, url + "/turns", json=body)
        try:
            assert entered.wait(4)
            rid = c.post(url + "/runs/study", json=body).json()["run_id"]
            run = url + "/runs/study/" + rid
            assert c.post(run + "/cancel").json()["usage"] == {}
        finally:
            release.set()
        assert active.result().status_code == 409
        assert calls == ["material_coverage"]
        page = c.get(run).json()
        assert page["state"] == "canceled"
        assert page["usage"] == {"prompt_tokens": 215, "completion_tokens": 72, "total_tokens": 287}
        turn = c.get(url).json()["turns"][0]
        assert turn["status"] is None and turn["next_question_id"] is None
        assert c.get(url + "/operations").json()["usage"] == page["usage"]


def test_disconnect_before_teaching_body(tmp_path):
    import asyncio
    import json

    seen = Event()

    class Recording(Tutor):
        def reply(self, **kw):
            seen.set()
            return super().reply(**kw)

    with api(tmp_path, Recording()) as c:
        url, body = submission(c)
        path = url + "/runs/study"
        asgi = c.app
        body_data = json.dumps(body).encode()

        async def scenario():
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "root_path": "",
                "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
                "client": ("127.0.0.1", 9999),
                "server": ("localhost", 80),
                "state": {},
            }
            incoming = False

            async def receive():
                nonlocal incoming
                if not incoming:
                    incoming = True
                    return {"type": "http.request", "body": body_data, "more_body": False}
                await asyncio.Future()

            async def send(out):
                if out["type"] == "http.response.start":
                    assert out["status"] == 202
                else:
                    raise OSError("subscriber disconnected after admission")

            try:
                await asgi(scope, receive, send)
            except (OSError, ExceptionGroup):
                pass

        asyncio.run(scenario())
        page = c.post(path, json=body).json()
        assert seen.wait(2), page
        observed(c, path + "/" + page["run_id"], "completed")


def test_legacy_submit_only_retries_failures_it_originally_started(tmp_path):
    class Flaky(Tutor):
        def reply(self, **kwargs):
            if self.calls % 2 == 0:
                self.calls += 1
                raise ModelUnavailable("synthetic")
            return super().reply(**kwargs)

    tutor = Flaky()
    with api(tmp_path, tutor) as c:
        url, body = submission(c)
        entry = url + "/runs/study"
        run_id = c.post(entry, json=body).json()["run_id"]
        run = entry + "/" + run_id
        failed = observed(c, run, "failed")
        replay = c.post(url + "/turns", json=body).raise_for_status().json()
        assert replay["state"] == "failed" and tutor.calls == 1
        assert c.get(run).json() == failed
        c.post(run + "/retry", params={"after": failed["last_seq"]}).raise_for_status()
        observed(c, run, "completed")

        manual_url, manual_body = submission(c)
        manual = manual_url + "/turns"
        failed = c.post(manual, json=manual_body).raise_for_status().json()
        assert failed["state"] == "failed"
        done = c.post(manual, json=manual_body).raise_for_status().json()
        assert (done["id"], done["state"], tutor.calls) == (failed["id"], "completed", 4)


def test_legacy_submit_cannot_reclaim_expired_automatic_owner(tmp_path):
    entered, release = Event(), Event()

    class SlowFirst(Tutor):
        def reply(self, **kwargs):
            if not entered.is_set():
                entered.set()
                assert release.wait(8)
            return super().reply(**kwargs)

    with api(tmp_path, SlowFirst()) as c:
        url, body = submission(c)
        entry = url + "/runs/study"
        run = entry + "/" + c.post(entry, json=body).json()["run_id"]
        try:
            assert entered.wait(4)
            with closing(connect(tmp_path)) as db, db:
                db.execute("UPDATE study_turns SET lease_until=0")
            expired = c.get(run).json()
            legacy = c.post(url + "/turns", json=body).raise_for_status().json()
            assert (legacy["state"], legacy["error_code"]) == ("failed", "interrupted")
            assert c.get(run).json() == expired
            c.post(run + "/retry", params={"after": expired["last_seq"]}).raise_for_status()
            observed(c, run, "completed")
        finally:
            release.set()


def test_changed_material_before_worker_reads_blocks_generation_and_stale_retry(
    tmp_path, monkeypatch
):
    from test_materials import pdf_bytes

    from study_route.turns import service

    entered, release = Event(), Event()
    execute = service.execute_background

    def delayed(*args):
        entered.set()
        assert release.wait(8)
        execute(*args)

    monkeypatch.setattr(service, "execute_background", delayed)
    tutor = Tutor()
    with api(tmp_path, tutor) as c:
        url, body = submission(c)
        entry = url + "/runs/study"
        run = entry + "/" + c.post(entry, json=body).json()["run_id"]
        try:
            assert entered.wait(4)
            changed = c.post(
                url + "/materials", files={"file": ("讲义.pdf", pdf_bytes("Changed edition."))}
            )
            assert changed.raise_for_status().json()["id"] == body["material_ids"][0]
        finally:
            release.set()
        failed = observed(c, run, "failed")
        assert failed["reason"] == "material_changed" and tutor.calls == 0
        assert c.post(entry, json=body).json() == failed
        c.post(run + "/retry", params={"after": failed["last_seq"]}).raise_for_status()
        assert c.get(run).json() == failed and tutor.calls == 0


def test_replaced_material_while_model_is_running_fences_new_question_and_evidence(tmp_path):
    from dataclasses import replace

    from test_materials import pdf_bytes

    entered, release = Event(), Event()

    class Slow(Tutor):
        def reply(self, **kwargs):
            entered.set()
            assert release.wait(8)
            return replace(super().reply(**kwargs), usage={"total_tokens": 5})

    with api(tmp_path, Slow()) as c:
        url, body = submission(c)
        entry = url + "/runs/study"
        run = entry + "/" + c.post(entry, json=body).json()["run_id"]
        try:
            assert entered.wait(4)
            c.post(
                url + "/materials", files={"file": ("讲义.pdf", pdf_bytes("New edition."))}
            ).raise_for_status()
        finally:
            release.set()
        page = observed(c, run, "failed")
        assert page["reason"] == "material_changed" and page["usage"] == {"total_tokens": 5}
        turn = c.get(url).json()["turns"][0]
        assert turn["answer"] == body["answer"] and turn["status"] is None
        assert not turn["text"] and turn["next_question_id"] is None


def test_unrecognized_student_excerpt_is_public_invalid_output(tmp_path):
    import httpx
    from test_agent import envelope, model, output

    def provider(_):
        return httpx.Response(200, json=envelope(output(answer_excerpt_id="a99")))

    with api(tmp_path, model(provider)) as c:
        url, body = submission(c)
        # Even if an unavailable ID occurs literally in the learner's answer,
        # it must not be reinterpreted as a quotation.
        body["answer"] += " a99"
        entry = url + "/runs/study"
        receipt = c.post(entry, json=body).raise_for_status().json()
        run = entry + "/" + receipt["run_id"]
        failed = observed(c, run, "failed")
        assert failed["reason"] == "invalid_output"
        assert failed["usage"] == {
            "prompt_tokens": 228,
            "completion_tokens": 76,
            "total_tokens": 304,
        }
        turn = c.get(url).json()["turns"][0]
        assert turn["status"] is None and not turn["text"] and turn["next_question_id"] is None
        assert "作答编号" in turn["error"]
        assert "a99" not in turn["error"] and "PRIVATE" not in turn["error"]
