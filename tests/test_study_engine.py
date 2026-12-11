"""Characterize both student entry points on the same issued question and response."""

from contextlib import closing

import pytest
from e2e.study_provider import provider
from fastapi.testclient import TestClient
from test_agent import envelope, output
from test_app import api
from test_short_answer_flow import Tutor
from test_study_runs import observed, submission

from study_route.app import create_app
from study_route.db import connect


@pytest.mark.parametrize("first", ["turns", "runs/study"])
def test_same_teaching_receipt_across_entries(tmp_path, first):
    tutor = Tutor()
    with api(tmp_path, tutor) as client:
        url, body = submission(client)
        body["answer"] = "  " + body["answer"] + "  "
        first_receipt = client.post(url + "/" + first, json=body).raise_for_status().json()
        tid = first_receipt.get("run_id") or first_receipt["id"]
        observed(client, url + "/runs/study/" + tid, "completed")
        turn = client.post(url + "/turns", json=body).raise_for_status().json()
        assert (turn["id"], turn["question_id"], turn["answer"]) == (
            tid,
            body["question_id"],
            body["answer"],
        )
        assert client.post(url + "/runs/study", json=body).json()["run_id"] == tid
        assert (
            client.post(url + "/turns", json=body | {"answer": body["answer"].strip()}).status_code
            == 409
        )
        assert len(client.get(url).json()["turns"]) == tutor.calls == 1


def client(root, model, **options):
    options.setdefault("study_permits", lambda pid, editions: True)
    return TestClient(
        create_app(root, model, research_sources={}, **options), base_url="http://127.0.0.1"
    )


@pytest.mark.parametrize("with_usage", [True, False])
def test_schema_202_is_unknown_across_both_routes_and_restart(tmp_path, with_usage):
    def reply(name, data):
        packet = envelope({"status": "full", "missing_basis": ""})
        if not with_usage:
            del packet["usage"]
        return 202, packet

    with provider(reply) as (model, calls):
        with client(tmp_path, model, study_v2=True) as c:
            url, body = submission(c)
            entry = url + "/runs/study"
            receipt = c.post(entry, json=body).raise_for_status().json()
            assert receipt["engine_version"] == 2
            run = entry + "/" + receipt["run_id"]
            pending = observed(c, run, "interrupted")
            assert pending["reason"] == "external_result_unknown"
            assert pending["allowed_actions"] == ["cancel"]
            assert bool(pending["usage"]) is with_usage
            assert c.post(url + "/turns", json=body | {"in_reply_to": None}).status_code == 409
            assert c.post(entry, json=body | {"submission_id": "other"}).status_code == 409
        with client(tmp_path, model, study_v2=False, study_installed=False) as c:
            assert c.post(entry, json=body).json() == pending
            assert c.post(run + "/retry", params={"after": pending["last_seq"]}).status_code == 409
            old = c.post(url + "/turns", json=body).json()
            assert old["id"] == receipt["run_id"] and old["answer"] == body["answer"]
            assert old["status"] is old["next_question_id"] is None
            assert (
                c.get(
                    entry,
                    params={k: body[k] for k in ("objective_id", "question_id", "submission_id")},
                ).json()
                == pending
            )
            assert c.post(run + "/cancel").json()["state"] == "canceled"
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT state FROM runtime_calls").fetchall()[0][0] == "unknown"
            assert db.execute("SELECT count(*) FROM study_turns").fetchone()[0] == 1
            row = db.execute("SELECT prompt,answer FROM runtime_turns").fetchone()
            assert tuple(row) == ("", None)
        assert calls == ["material_coverage"]


def test_invalid_suggestion_retries_only_after_explicit_command(tmp_path):
    def reply(name, data):
        if name == "material_coverage":
            return 200, envelope({"status": "full", "missing_basis": ""})
        return 200, envelope(output(answer_excerpt_id="a99"))

    with provider(reply) as (model, calls), client(tmp_path, model, study_v2=True) as c:
        url, body = submission(c)
        first = c.post(url + "/turns", json=body).raise_for_status().json()
        run = url + "/runs/study/" + first["id"]
        failed = observed(c, run, "failed")
        assert failed["reason"] == "suggestion_invalid", failed
        assert c.post(url + "/runs/study", json=body).json() == failed
        c.post(run + "/retry", params={"after": failed["last_seq"]}).raise_for_status()
        exhausted = observed(c, run, "failed")
        assert "retry" not in exhausted["allowed_actions"]
        assert calls == ["material_coverage", "teaching_suggestion", "teaching_suggestion"]
