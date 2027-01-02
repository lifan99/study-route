"""A formal study turn preserves model policy at the dispatch fence."""

import hashlib
import json
from contextlib import closing
from threading import Event

import httpx
import pytest
from test_agent import envelope, output
from test_study_engine import client
from test_study_runs import observed, submission

from study_route.agent.routing import RoutedModel, validate
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.db import connect
from study_route.runtime.service import TurnService

OFFICIAL = "https://api.deepseek.com/v1"
GENERIC = "http://127.0.0.1:9999/v1"
MODEL = "deepseek-v4-pro"
DISABLED = {"type": "disabled"}
ENABLED = {"type": "enabled"}


def answer_model(*, invalid=False):
    requests = []

    def respond(request):
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        requests.append(
            (name, body["max_tokens"], body.get("thinking"), body.get("reasoning_effort"))
        )
        if name == "material_coverage":
            return httpx.Response(200, json=envelope({"status": "full", "missing_basis": ""}))
        return httpx.Response(
            200,
            json=envelope(
                output(
                    answer_excerpt_id="a99" if invalid else "a1",
                    support=[{"passage_id": "p1", "quote": "Velocity changes"}],
                )
            ),
        )

    return httpx.MockTransport(respond), requests


def submit(c, entry):
    url, body = submission(c)
    reply = c.post(f"{url}/{entry}", json=body).raise_for_status().json()
    tid = reply.get("run_id") or reply["id"]
    return f"{url}/runs/study/{tid}"


@pytest.mark.parametrize(
    ("entry", "study_v2"), [("turns", False), ("turns", True), ("runs/study", True)]
)
def test_default_coverage_off_and_formal_budget_at_both_product_entries(tmp_path, entry, study_v2):
    transport, requests = answer_model()
    model = OpenAICompatibleModel(base_url=OFFICIAL, model=MODEL, transport=transport)
    with client(tmp_path, model, study_v2=study_v2) as c:
        run = submit(c, entry)
        observed(c, run, "completed")
    assert requests == [
        ("material_coverage", 90, DISABLED, None),
        ("teaching_suggestion", 8192, None, None),
    ]


def partial_model(*, valid_suggestion=False):
    requests = []

    def respond(request):
        name = json.loads(request.content)["response_format"]["json_schema"]["name"]
        requests.append(name)
        if name == "material_coverage":
            return httpx.Response(
                200, json=envelope({"status": "partial", "missing_basis": "速度变化"})
            )
        if valid_suggestion:
            return httpx.Response(200, json=envelope(output(answer_excerpt_id="a2", support=[])))
        return httpx.Response(503)

    model = OpenAICompatibleModel(
        base_url=GENERIC, model=MODEL, transport=httpx.MockTransport(respond)
    )
    return model, requests


def test_partial_without_subgoals_preserves_answer_and_only_spends_coverage(tmp_path):
    model, requests = partial_model()
    with client(tmp_path, model, study_v2=True) as c:
        url, body = submission(c)
        run = c.post(url + "/runs/study", json=body).raise_for_status().json()
        observed(c, url + "/runs/study/" + run["run_id"], "completed")
        (turn,) = c.get(url).json()["turns"]
        assert turn["answer"] == body["answer"] and not turn["evidence_quote"]
        assert turn["status"] == "unconfirmed" and turn["help_kind"] == "clarification"
        assert "「速度变化」" in turn["text"] and not turn["support"] and not turn["citations"]
        assert turn["usage"] == {"prompt_tokens": 215, "completion_tokens": 72, "total_tokens": 287}
    with client(tmp_path, model, study_v2=True) as c:
        assert c.post(url + "/turns", json=body).raise_for_status().json() == turn
    with closing(connect(tmp_path)) as db:
        assert [
            tuple(row)
            for row in db.execute("SELECT step,state,attempts,max_tokens FROM runtime_calls")
        ] == [("material_coverage.1", "completed", 1, 90)]
    assert requests == ["material_coverage"]


@pytest.mark.parametrize("saved", [True, False])
def test_restart_keeps_a_legacy_partial_suggestion_or_reconciles_its_send(
    tmp_path, monkeypatch, saved
):
    model, requests = partial_model(valid_suggestion=saved)
    finished = Event()
    reply = OpenAICompatibleModel.reply

    def legacy_reply(self, **kwargs):
        # Reproduce the old unconditional second stage, with the real request digest.
        kwargs["resume_suggestion"] = True
        return reply(self, **kwargs)

    with monkeypatch.context() as old:
        old.setattr(OpenAICompatibleModel, "reply", legacy_reply)
        old.setattr(TurnService, "finish", lambda *_: finished.set())
        with client(tmp_path, model, study_v2=True) as c:
            url, body = submission(c)
            body["answer"] += "。再比较方向。"
            run_id = c.post(url + "/runs/study", json=body).raise_for_status().json()["run_id"]
            assert finished.wait(5)
            assert requests == ["material_coverage", "teaching_suggestion"]
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (run_id,))
    with client(tmp_path, model, study_v2=True) as c:
        run = observed(c, url + "/runs/study/" + run_id, "completed" if saved else "interrupted")
        (turn,) = c.get(url).json()["turns"]
        assert turn["answer"] == body["answer"]
        if saved:
            assert turn["status"] == "unconfirmed" and turn["evidence_quote"] == "再比较方向。"
            assert run["usage"]["total_tokens"] == 574
        else:
            assert run["reason"] == "external_result_unknown" and run["allowed_actions"] == [
                "cancel"
            ]
            assert not turn["status"] and not turn["text"]
    assert requests == ["material_coverage", "teaching_suggestion"]


def test_openai_compatible_endpoint_does_not_receive_deepseek_keys(tmp_path):
    transport, requests = answer_model()
    model = OpenAICompatibleModel(base_url=GENERIC, model=MODEL, transport=transport)
    with client(tmp_path, model, study_v2=True) as c:
        observed(c, submit(c, "runs/study"), "completed")
    assert requests == [
        ("material_coverage", 90, None, None),
        ("teaching_suggestion", 8192, None, None),
    ]


def routed_model(transport, effort):
    return RoutedModel(
        validate(
            {
                "default": "generic",
                "providers": {
                    "generic": {"url": GENERIC, "model": MODEL},
                    "study-model": {"url": OFFICIAL, "model": MODEL, "reasoning_effort": effort},
                },
                "tasks": {"study": "study-model"},
            }
        ),
        transport=transport,
    )


def test_formal_reasoning_setting_and_one_existing_retry_keep_reservation(tmp_path):
    transport, requests = answer_model(invalid=True)
    model = routed_model(transport, "low")
    with client(tmp_path, model, study_v2=True) as c:
        run = submit(c, "runs/study")
        failed = observed(c, run, "failed")
        assert failed["reason"] == "suggestion_invalid"
        c.post(run + "/retry", params={"after": failed["last_seq"]}).raise_for_status()
        assert "retry" not in observed(c, run, "failed")["allowed_actions"]
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT SUM(attempts),SUM(max_tokens) FROM runtime_calls").fetchone()[
            :
        ] == (3, 90 + 2 * 8192)
    assert requests == [
        ("material_coverage", 90, DISABLED, None),
        ("teaching_suggestion", 8192, ENABLED, "low"),
        ("teaching_suggestion", 8192, ENABLED, "low"),
    ]


def test_legacy_queued_route_keeps_old_payload_policy_after_restart(tmp_path):
    transport, requests = answer_model()
    model = routed_model(transport, "low")
    # The 641b308 teaching route was a digest of just these two fields.
    legacy = hashlib.sha256(
        json.dumps({"url": OFFICIAL, "model": MODEL}, separators=(",", ":")).encode()
    ).hexdigest()
    waiting = client(tmp_path, model, study_v2=True)
    try:
        run = submit(waiting, "runs/study")
        assert not requests
    finally:
        waiting.close()
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE study_execution SET route_id=?", (legacy,))
        db.execute("UPDATE runtime_turns SET native_route=?", (legacy,))
    with client(tmp_path, model, study_v2=True) as c:
        observed(c, run, "completed")
    assert requests == [
        ("material_coverage", 90, None, None),
        ("teaching_suggestion", 760, None, None),
    ]


def test_changed_provider_reasoning_policy_does_not_resume_a_pinned_attempt(tmp_path):
    transport, requests = answer_model(invalid=True)
    with client(tmp_path, routed_model(transport, "low"), study_v2=True) as c:
        run = submit(c, "runs/study")
        failed = observed(c, run, "failed")
        assert failed["reason"] == "suggestion_invalid"
    with client(tmp_path, routed_model(transport, "high"), study_v2=True) as c:
        assert c.post(run + "/retry", params={"after": failed["last_seq"]}).status_code == 409
        assert c.get(run).json() == failed
    assert requests == [
        ("material_coverage", 90, DISABLED, None),
        ("teaching_suggestion", 8192, ENABLED, "low"),
    ]
