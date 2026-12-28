"""Observe admission, cancellation, authorization and publication through the study HTTP API."""

import ast
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event, current_thread
from time import monotonic
from types import SimpleNamespace

import pytest
from e2e.study_provider import provider
from pydantic import ValidationError
from test_agent import envelope, output
from test_app import project
from test_study_engine import client
from test_study_runs import observed, submission

from study_route.db import connect
from study_route.runtime import service as kernel
from study_route.runtime import store, worker
from study_route.runtime.contracts import Submission


def valid(name, _):
    if name == "material_coverage":
        return 200, envelope({"status": "full", "missing_basis": ""})
    return 200, envelope(output(support=[{"passage_id": "p1", "quote": "Velocity changes"}]))


@pytest.mark.parametrize("change", ["cancel", "replace", "revoke"])
@pytest.mark.parametrize("stage", ["material_coverage", "teaching_suggestion"])
def test_late_stage_cannot_publish(tmp_path, change, stage):
    entered, release = Event(), Event()
    allowed = [True]

    def paused(name, data):
        if name == stage:
            entered.set()
            assert release.wait(12)
        return valid(name, data)

    with (
        provider(paused) as (model, calls),
        client(tmp_path, model, study_v2=True, study_permits=lambda *_: allowed[0]) as c,
        ThreadPoolExecutor(2) as pool,
    ):
        url, body = submission(c)
        start = Barrier(2)

        def send(path):
            start.wait(5)
            return c.post(url + path, json=body)

        sync = pool.submit(send, "/turns")
        asynchronous = pool.submit(send, "/runs/study")
        try:
            assert entered.wait(8)
            response = sync.result()
            run = response.headers["Location"]
            assert response.status_code == 202 and response.json()["state"] == "running"
            assert run.endswith("/" + asynchronous.result().json()["run_id"])
            assert c.post(url + "/turns", json=body | {"answer": "new"}).status_code == 409
            assert c.post(url + "/turns", json=body | {"submission_id": "other"}).status_code == 409
            other = "/api/projects/" + project(c)
            assert c.get(other + "/runs/study/" + run.rsplit("/", 1)[1]).status_code == 404
            if change == "cancel":
                assert c.post(run + "/cancel").json()["state"] == "canceled"
            elif change == "replace":
                from test_materials import pdf_bytes

                c.post(
                    url + "/materials", files={"file": ("讲义.pdf", pdf_bytes("New edition."))}
                ).raise_for_status()
            else:
                allowed[0] = False
        finally:
            release.set()
        count = 1 if stage == "material_coverage" else 2
        page = observed(
            c,
            run,
            "canceled" if change == "cancel" else "failed",
            usage={
                "total_tokens": 287 * count,
                "prompt_tokens": 215 * count,
                "completion_tokens": 72 * count,
            },
        )
        assert (
            page["reason"]
            == {"cancel": "canceled", "replace": "material_changed", "revoke": "egress_denied"}[
                change
            ]
        )
        assert c.get(url + "/operations").json()["usage"] == page["usage"]
        assert calls == ["material_coverage", "teaching_suggestion"][:count]
        (turn,) = c.get(url).json()["turns"]
        assert (
            turn["answer"] == body["answer"] and turn["status"] is turn["next_question_id"] is None
        )
        assert not turn["text"]


def test_final_sql_failure_rolls_back_and_reuses_result(tmp_path, monkeypatch):
    failed, release = Event(), Event()

    def retry_barrier(stop, error, tid):
        assert error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_TRIGGER
        failed.set()
        assert release.wait(10)

    monkeypatch.setattr(worker, "_wait_for_database", retry_barrier)
    with provider(valid) as (model, calls), client(tmp_path, model, study_v2=True) as c:
        url, body = submission(c)
        with closing(connect(tmp_path)) as lock, lock:
            lock.execute("""CREATE TRIGGER stop_event BEFORE INSERT ON runtime_events
                WHEN NEW.phase='completed' BEGIN SELECT RAISE(ABORT,'fixed test'); END""")
        rid = c.post(url + "/runs/study", json=body).json()["run_id"]
        try:
            assert failed.wait(10)
            with closing(connect(tmp_path)) as lock, lock:
                assert lock.execute(
                    "SELECT state,result FROM study_turns WHERE id=?", (rid,)
                ).fetchone()[:] == ("running", "{}")
                assert not lock.execute(
                    "SELECT 1 FROM study_questions WHERE origin_turn_id=?", (rid,)
                ).fetchone()
                assert not lock.execute(
                    "SELECT 1 FROM runtime_events WHERE phase='completed'"
                ).fetchone()
                lock.execute("DROP TRIGGER stop_event")
        finally:
            release.set()
        observed(c, url + "/runs/study/" + rid, "completed")
        assert calls == ["material_coverage", "teaching_suggestion"]
        assert len(c.get(url).json()["turns"]) == 1


def test_expired_after_waiting_for_sql_lock(tmp_path, monkeypatch):
    from study_route import app

    moment = [1.0]
    # Advance the publication lease without changing the worker's renewal clock.
    clock = SimpleNamespace(time=lambda: moment[0], monotonic=monotonic)
    monkeypatch.setattr(store, "time", clock)
    monkeypatch.setattr(kernel, "time", clock)
    ready, release, trying, finished = Event(), Event(), Event(), Event()
    original_finish = kernel.TurnService.finish
    publisher = None

    def gated(service, claim, result):
        nonlocal publisher
        publisher = current_thread()
        ready.set()
        assert release.wait(8)
        try:
            return original_finish(service, claim, result)
        finally:
            finished.set()

    monkeypatch.setattr(kernel.TurnService, "finish", gated)
    original_claim = kernel.TurnService.claim
    monkeypatch.setattr(
        kernel.TurnService,
        "claim",
        lambda svc, *args: None if ready.is_set() else original_claim(svc, *args),
    )

    def connection(root):
        db = connect(root)
        if current_thread() is publisher and release.is_set():
            db.set_trace_callback(lambda sql: trying.set() if sql == "BEGIN IMMEDIATE" else None)
        return db

    monkeypatch.setattr(app, "connect", connection)
    with (
        provider(valid) as (model, calls),
        client(tmp_path, model, study_v2=True, runtime_lease_seconds=10) as c,
    ):
        url, body = submission(c)
        rid = c.post(url + "/runs/study", json=body).json()["run_id"]
        try:
            assert ready.wait(10)
            with closing(connect(tmp_path)) as lock, lock:
                lock.execute("BEGIN IMMEDIATE")
                release.set()
                assert trying.wait(4)
                assert not finished.is_set()
                lease = lock.execute(
                    "SELECT lease_until FROM runtime_turns WHERE id=? AND phase='running'", (rid,)
                ).fetchone()[0]
                assert moment[0] < lease < 12.0
                moment[0] = 12.0
        finally:
            release.set()
        assert finished.wait(5)
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute("SELECT state FROM study_turns WHERE id=?", (rid,)).fetchone()[0]
                != "completed"
            )
            assert not db.execute(
                "SELECT 1 FROM study_questions WHERE origin_turn_id=?", (rid,)
            ).fetchone()
        assert calls == ["material_coverage", "teaching_suggestion"]


def test_native_queue_stays_owned_while_paused_or_missing(tmp_path):
    with provider(valid) as (model, calls):
        # Admission runs before there is a worker lifespan on this ASGI instance.
        c = client(tmp_path, model, study_v2=True)
        url, body = submission(c)
        rid = c.post(url + "/runs/study", json=body).json()["run_id"]
        with client(tmp_path, model, study_installed=False) as standby:
            run = url + "/runs/study/" + rid
            assert standby.get(run).json()["state"] == "queued"
            assert standby.post(url + "/turns", json=body).status_code == 202
            assert (
                standby.post(url + "/turns", json=body | {"submission_id": "new"}).status_code
                == 409
            )
            assert standby.post(run + "/retry?after=1").status_code == 409
            assert standby.post(run + "/cancel").json()["state"] == "canceled"
            assert standby.get(run).json()["engine_version"] == 2
        assert calls == []


def test_generic_request_and_runtime_import_boundary():
    # The generic wire contract stays independent of the formal-study request.
    task_options = {
        "limits": {"max_model_calls": 1},
        "selection": {"mode": "none"},
        "recipient_revision": "r1",
    }
    assert set(Submission.model_fields) == {
        "capability",
        "submission_id",
        "prompt",
        "material_ids",
        "editions",
        "session_id",
        "parent_run_id",
        "objective_id",
        "question_id",
        "source",
        "source_required",
        "memory",
        "reasoning_effort",
        "web_requested",
        "materials_only",
        "include_parent_question",
        "auto_summary",
        "attachment_ids",
        "materials_requested",
        "import_id",
        *task_options,
    }
    body = {"capability": "acceptance", "submission_id": "generic", "prompt": "x"}
    plain = Submission(**body).model_dump(mode="json")
    chat = body | {"capability": "chat", "web_requested": True}
    assert "include_parent_question" not in plain
    for flag in (False, True):
        with pytest.raises(ValidationError, match="只用于普通对话"):
            Submission(**body, include_parent_question=flag)
    for option in ("auto_summary", "materials_only"):
        assert option not in plain
        for flag in (True, False):
            with pytest.raises(ValidationError, match="只用于普通对话"):
                Submission(**body, **{option: flag})
        assert Submission(**chat, **{option: True}).model_dump(mode="json")[option] is True
        assert option not in Submission(**chat, **{option: False}).model_dump(mode="json")
        for invalid in (0, 1, "true", "false", None):
            with pytest.raises(ValidationError):
                Submission(**chat, **{option: invalid})
    assert task_options.keys().isdisjoint(plain)
    assert Submission(**body, **dict.fromkeys(task_options)).model_dump(mode="json") == plain
    for name, value in task_options.items():
        with pytest.raises(ValidationError, match="只有聊天任务"):
            Submission(**body, **{name: value})

    forbidden = (
        "fastapi",
        "study_route.turns",
        "study_route.activities",
        "study_route.api",
        "study_route.agent",
        "study_route.app",
    )
    for file in (Path(__file__).resolve().parents[1] / "src/study_route/runtime").glob("*.py"):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level >= 2:
                    base = "study_route." + base
                modules = [base, *[base.rstrip(".") + "." + alias.name for alias in node.names]]
            else:
                continue
            assert not any(module.startswith(forbidden) for module in modules), file


def test_native_namespaces_and_exact_session_links(tmp_path):
    from study_route.runtime.contracts import Capability, Finish

    with (
        provider(valid) as (model, calls),
        client(
            tmp_path,
            model,
            study_v2=True,
            runtime_v2=True,
            runtime_capabilities={"acceptance": Capability(1, lambda _: Finish("done"), True)},
        ) as c,
    ):
        url, body = submission(c)
        pid = url.rsplit("/", 1)[1]
        v2 = "/api/v2/projects/" + pid
        # A naked capability never admits a teaching response through the generic request.
        assert (
            c.post(
                v2 + "/turns", json={"capability": "study", "prompt": "x", "submission_id": "bare"}
            ).status_code
            == 403
        )
        path = c.post(
            url + "/paths",
            json={
                "name": "合成路径",
                "strategy": "probe_first",
                "modules": [
                    {
                        "name": "单元",
                        "objectives": [{"objective_id": body["objective_id"], "kind": "concept"}],
                    }
                ],
            },
        ).json()
        body.update(path_id=path["id"], session_id="original", in_reply_to=None)
        c.post(
            url + "/questions",
            json={
                "request_id": "issue",
                **{
                    k: body[k]
                    for k in ("objective_id", "session_id", "question_id", "path_id", "in_reply_to")
                },
            },
        ).raise_for_status()
        turn = c.post(url + "/turns", json=body).raise_for_status().json()
        observed(c, url + "/runs/study/" + turn["id"], "completed")
        activity = (
            c.post(
                v2 + "/turns",
                json={
                    "capability": "acceptance",
                    "prompt": "ordinary",
                    "submission_id": body["submission_id"],
                },
            )
            .raise_for_status()
            .json()
        )
        assert activity["turn_id"] != turn["id"]
        query = {
            k: body[k]
            for k in ("objective_id", "session_id", "question_id", "path_id", "submission_id")
        }
        assert c.get(url + "/runs/study", params=query).json()["run_id"] == turn["id"]
        for key in ("session_id", "path_id", "question_id", "objective_id", "in_reply_to"):
            assert c.get(url + "/runs/study", params=query | {key: "unrelated"}).json() is None
        assert c.post(url + "/turns", json=body | {"session_id": "different"}).status_code == 409
        with closing(connect(tmp_path)) as db:
            assert [
                tuple(r)
                for r in db.execute(
                    "SELECT kind,engine_version FROM turn_run_aliases WHERE project_id=? AND submission_id=? ORDER BY kind",
                    (pid, body["submission_id"]),
                )
            ] == [("activity", 2), ("study", 2)]
            assert (
                db.execute(
                    "SELECT count(*) FROM attempt_paths WHERE turn_id=?", (turn["id"],)
                ).fetchone()[0]
                == 1
            )
            assert (
                db.execute(
                    "SELECT count(*) FROM turn_sessions WHERE turn_id=?", (turn["id"],)
                ).fetchone()[0]
                == 1
            )
        assert calls == ["material_coverage", "teaching_suggestion"]


def test_late_hint_receipt_cannot_upgrade_frozen_uncertain_help(tmp_path):
    pause_coverage, entered, release = Event(), Event(), Event()

    def respond(name, data):
        if name == "material_coverage":
            # Coverage deliberately has no student answer; pause the next request explicitly.
            if pause_coverage.is_set():
                entered.set()
                assert release.wait(10)
            return valid(name, data)
        if "later answer" in str(data["messages"]):
            return valid(name, data)
        ref = {"passage_id": "p1", "quote": "Velocity changes"}
        return 200, envelope(
            output(sufficiency="insufficient", help_kind="key_hint", support=[ref], citations=[ref])
        )

    with provider(respond) as (model, calls), client(tmp_path, model, study_v2=True) as c:
        url, body = submission(c)
        rid = c.post(url + "/runs/study", json=body).json()["run_id"]
        observed(c, url + "/runs/study/" + rid, "completed")
        initial = c.get(url).json()
        assert initial["turns"][0]["help_kind"] == "key_hint"
        next_body = body | {
            "answer": "later answer direction changes",
            "in_reply_to": rid,
            "submission_id": "later",
        }
        pause_coverage.set()
        second = c.post(url + "/runs/study", json=next_body).json()["run_id"]
        try:
            assert entered.wait(5)
            assert c.post(url + "/turns/" + rid + "/receipt").status_code == 204
            assert (
                c.post(
                    url + "/reviews",
                    json={"source_turn_id": rid, "in_reply_to": rid, "delivery": "uncertain"},
                ).status_code
                == 409
            )
        finally:
            release.set()
        observed(c, url + "/runs/study/" + second, "completed")
        with closing(connect(tmp_path)) as db:
            row = db.execute(
                "SELECT prior_help,result FROM study_turns WHERE id=?", (second,)
            ).fetchone()
            assert json.loads(row["prior_help"])[rid] == "uncertain"
            assert json.loads(row["result"])["status"] == "unconfirmed"
        assert calls == ["material_coverage", "teaching_suggestion"] * 2


def test_new_admission_rolls_back_all_rows_if_first_event_fails(tmp_path):
    with provider(valid) as (model, calls):
        app = client(tmp_path, model, study_v2=True)
        url, body = submission(app)
        with closing(connect(tmp_path)) as db, db:
            db.execute("""CREATE TRIGGER reject_first BEFORE INSERT ON runtime_events
                 BEGIN SELECT RAISE(ABORT,'test'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            app.post(url + "/turns", json=body)
        with closing(connect(tmp_path)) as db:
            for table in (
                "study_turns",
                "study_execution",
                "runtime_turns",
                "runtime_events",
                "turn_sessions",
                "attempt_paths",
            ):
                assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert calls == []


def test_closed_egress_allows_local_grade_and_exact_unlinked_recovery(tmp_path):
    from test_app import api
    from test_quiz_workflow import FixedAuthor, setup_quiz

    with api(tmp_path, FixedAuthor()) as setup:
        url, req = setup_quiz(setup)
        card = setup.post(
            url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]}
        ).json()["questions"][0]
    # A book-issued practice card can still be answered after the requested path disappears.
    with closing(connect(tmp_path)) as db, db:
        db.execute(
            "UPDATE study_questions SET grading=json_set(grading,'$.origin','book') WHERE id=?",
            (card["question_id"],),
        )
    with (
        provider(valid) as (model, calls),
        client(tmp_path, model, study_v2=True, study_permits=lambda *_: False) as c,
    ):
        query = {
            "question_id": card["question_id"],
            "objective_id": req["objective_id"],
            "session_id": "original",
            "path_id": "removed-path",
            "submission_id": "local",
        }
        body = query | {
            "answer": next(k for k, v in card["options"].items() if v == "By label"),
            "material_ids": req["material_ids"],
            "in_reply_to": None,
        }
        turn = c.post(url + "/turns", json=body).raise_for_status().json()
        page = observed(c, url + "/runs/study/" + turn["id"], "completed")
        assert c.get(url + "/runs/study", params=query).json() == page
        assert c.get(url + "/runs/study", params=query | {"path_id": "other-path"}).json() is None
        saved = c.post(url + "/turns", json=body).raise_for_status().json()
        assert saved["score"] == "correct" and saved["learning_path_id"] is None
        assert page["engine_version"] == 2 and not page["usage"] and not calls
        assert (
            c.get(url + "/runs/study/" + turn["id"] + "/attempt").json()["options"]
            == card["options"]
        )


def test_unknown_only_blocks_the_original_issued_slot_until_canceled(tmp_path):
    def pending(name, data):
        return 202, envelope({"status": "full", "missing_basis": ""})

    with provider(pending) as (model, calls), client(tmp_path, model, study_v2=True) as c:
        url, body = submission(c)

        def issue(session):
            c.post(
                url + "/questions",
                json={k: body[k] for k in ("question_id", "objective_id")}
                | {"in_reply_to": None, "request_id": session, "session_id": session},
            ).raise_for_status()

        issue("a")
        body.update(session_id="a", in_reply_to=None)
        entry = url + "/runs/study"
        rid = c.post(entry, json=body).json()["run_id"]
        observed(c, entry + "/" + rid, "interrupted")
        assert (
            c.post(entry, json=body | {"submission_id": "new", "answer": "changed"}).status_code
            == 409
        )
        assert (
            c.post(
                entry, json=body | {"session_id": "invented", "submission_id": "new"}
            ).status_code
            == 409
        )
        issue("b")
        another = (
            c.post(entry, json=body | {"submission_id": "other", "session_id": "b"})
            .raise_for_status()
            .json()
        )
        observed(c, entry + "/" + another["run_id"], "interrupted")
        c.post(entry + "/" + rid + "/cancel").raise_for_status()
        assert c.post(entry, json=body).json()["state"] == "canceled"
        new = c.post(entry, json=body | {"submission_id": "explicit-new"}).raise_for_status().json()
        observed(c, entry + "/" + new["run_id"], "interrupted")
        assert calls == ["material_coverage"] * 3


def test_explicit_retry_of_proven_unsent_stage_keeps_original_id(tmp_path, monkeypatch):
    from study_route.agent.model import ModelUnavailable
    from study_route.turns import transport

    real = transport.complete

    def before_network(**kwargs):
        raise ModelUnavailable("synthetic local configuration fault", reason="model_configuration")

    monkeypatch.setattr(transport, "complete", before_network)
    with provider(valid) as (model, calls), client(tmp_path, model, study_v2=True) as c:
        url, body = submission(c)
        entry = url + "/runs/study"
        rid = c.post(entry, json=body).json()["run_id"]
        run = entry + "/" + rid
        page = observed(c, run, "failed")
        assert page["reason"] == "dispatch_not_started" and "retry" in page["allowed_actions"]
        assert not calls and c.post(entry, json=body).json() == page
        monkeypatch.setattr(transport, "complete", real)
        c.post(run + "/retry", params={"after": page["last_seq"]}).raise_for_status()
        observed(c, run, "completed")
        assert calls == ["material_coverage", "teaching_suggestion"]


def test_schema_advertises_async_compatibility_only_for_native_study(tmp_path):
    with provider(valid) as (model, calls):
        for enabled in (False, True):
            with client(tmp_path, model, study_v2=enabled) as c:
                schema = c.app.openapi()
                codes = schema["paths"]["/api/projects/{project_id}/turns"]["post"]["responses"]
                assert {"200", "404", "409", "422", "503"} <= codes.keys()
                assert ("202" in codes) == enabled
                if enabled:
                    assert codes["202"]["headers"]["Location"]["schema"]["type"] == "string"
                    assert codes["202"]["content"] == codes["200"]["content"]
        assert not calls


def test_paused_admission_waits_for_original_model_route(tmp_path):
    with provider(valid) as (original, calls), provider(valid) as (other, unexpected):
        submitter = client(tmp_path, original, study_v2=True)
        url, body = submission(submitter)
        entry = url + "/runs/study"
        rid = submitter.post(entry, json=body).json()["run_id"]
        with client(tmp_path, other, study_v2=False) as standby:
            receipt = standby.post(url + "/turns", json=body)
            assert receipt.status_code == 202 and receipt.headers["Location"].endswith(rid)
            assert standby.get(entry + "/" + rid).json()["state"] == "queued"
            assert not calls and not unexpected
        with client(tmp_path, original, study_v2=False) as restored:
            observed(restored, entry + "/" + rid, "completed")
            assert restored.post(entry, json=body).json()["engine_version"] == 2
            assert calls == ["material_coverage", "teaching_suggestion"] and not unexpected
