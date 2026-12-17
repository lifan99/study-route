import json
from contextlib import closing

import httpx
import pytest
from test_app import api, pdf, project
from test_short_answer_flow import Tutor


def test_task_route_is_used_and_invalid_replacement_preserves_file(tmp_path):
    from study_route.agent import routing

    data = {
        "providers": {
            "local": {"url": "http://localhost:9010/v1", "model": "local-v1"},
            "alternate": {"url": "http://localhost:9011/v1", "model": "alt-v2"},
        },
        "default": "local",
        "tasks": {"activity_chat": "alternate"},
    }
    path = tmp_path / "routes.json"
    routing.install(path, data)
    baseline = path.read_bytes()
    with pytest.raises(ValueError):
        routing.install(path, data | {"default": "missing"})
    assert path.read_bytes() == baseline
    sent = []

    def response(r):
        sent.append((r.url.port, json.loads(r.content)["model"]))
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}
        )

    router = routing.load(path, httpx.MockTransport(response))
    for task in ("activity_chat", "learning_lesson"):
        router.compose(name=task, instructions="fixed", context={}, schema={})
    assert sent == [(9011, "alt-v2"), (9010, "local-v1")]


def test_turn_usage_replay_and_diagnostic_allowlist(tmp_path):
    class Metered(Tutor):
        def reply(self, **kw):
            result = super().reply(**kw)
            result.usage["total_tokens"] = 17
            return result

    with api(tmp_path, Metered()) as c:
        u = "/api/projects/" + project(c)
        card = c.get(u).json()["question"]
        mid = c.post(u + "/materials", files={"file": ("PRIVATE-MATERIAL.pdf", pdf())}).json()["id"]
        req = {
            "submission_id": "same",
            "question_id": card["question_id"],
            "objective_id": card["objective_id"],
            "material_ids": [mid],
            "answer": "PRIVATE-STUDENT velocity changes when direction changes",
        }
        first = c.post(u + "/turns", json=req).raise_for_status().json()
        assert c.post(u + "/turns", json=req).json() == first
        result = c.get(u + "/operations").raise_for_status().json()
        assert (
            first["usage"] == result["usage"] == {"total_tokens": 17}
            and result["turns"]["completed"] == 1
        )
        assert "PRIVATE-" not in json.dumps(result)


def test_reported_usage_survives_a_failed_execution_and_successful_retry(tmp_path):
    from study_route.agent.model import ModelUnavailable

    class Retry(Tutor):
        def reply(self, **kwargs):
            if not self.calls:
                self.calls += 1
                failure = ModelUnavailable("暂时不可用")
                failure.usage = {"total_tokens": 3}
                raise failure
            result = super().reply(**kwargs)
            result.usage["total_tokens"] = 11
            return result

    with api(tmp_path, Retry()) as c:
        u = "/api/projects/" + project(c)
        q = c.get(u).json()["question"]
        mid = c.post(u + "/materials", files={"file": ("a.pdf", pdf())}).json()["id"]
        req = {
            "question_id": q["question_id"],
            "objective_id": q["objective_id"],
            "submission_id": "retry",
            "answer": "Turning changes the direction of velocity",
            "material_ids": [mid],
        }
        first = c.post(u + "/turns", json=req).json()
        assert first["state"] == "failed" and first["usage"] == {"total_tokens": 3}
        done = c.post(u + "/turns", json=req).json()
        assert done["state"] == "completed" and done["usage"] == {"total_tokens": 14}
        assert c.post(u + "/turns", json=req).json() == done
        assert c.get(u + "/operations").json()["usage"] == done["usage"]


def test_truncated_supplier_reply_keeps_reported_usage():
    import time

    from study_route.agent.model import ModelUnavailable, complete

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "length", "message": {"content": "{"}}],
                "usage": {"total_tokens": 12},
            },
        )
    )
    with pytest.raises(ModelUnavailable) as error:
        complete(
            base_url="http://localhost/v1",
            model="fixed",
            api_key="",
            messages=[],
            schema={},
            name="test",
            max_tokens=10,
            deadline=time.monotonic() + 10,
            transport=transport,
        )
    assert error.value.usage == {"total_tokens": 12}


def test_expired_retry_keeps_usage_when_another_submission_takes_over(tmp_path):
    import sqlite3

    with api(tmp_path, Tutor()) as c:
        u = "/api/projects/" + project(c)
        q = c.get(u).json()["question"]
        mid = c.post(u + "/materials", files={"file": ("a.pdf", pdf())}).json()["id"]
        req = {
            "question_id": q["question_id"],
            "objective_id": q["objective_id"],
            "submission_id": "abandoned",
            "answer": "Turning changes the direction of velocity",
            "material_ids": [mid],
        }
        c.post(u + "/turns", json=req).raise_for_status()
        with closing(sqlite3.connect(tmp_path / "study-route.sqlite3")) as db, db:
            db.execute(
                "UPDATE study_turns SET state='running',owner='abandoned',lease_until=0,result=?",
                (json.dumps({"usage": {"total_tokens": 7}}),),
            )
        c.post(u + "/turns", json=req | {"submission_id": "replacement"}).raise_for_status()
        assert c.get(u + "/operations").json()["usage"]["total_tokens"] >= 7


def test_two_requests_include_usage_from_truncated_second_reply():
    from test_agent import arguments, model

    from study_route.agent.model import ModelUnavailable

    tutor = model(
        lambda request: httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "length", "message": {"content": "{"}}],
                "usage": {"total_tokens": 12},
            },
        )
    )
    with pytest.raises(ModelUnavailable) as error:
        tutor.reply(**arguments())
    assert error.value.usage["total_tokens"] == 17 + 12
