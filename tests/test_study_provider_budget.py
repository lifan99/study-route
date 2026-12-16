"""A formal study turn preserves model policy at the dispatch fence."""

import hashlib
import json
from contextlib import closing

import httpx
import pytest
from test_agent import envelope, output
from test_study_engine import client
from test_study_runs import observed, submission

from study_route.agent.routing import RoutedModel, validate
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.db import connect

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
