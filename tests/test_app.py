"""Exercise the loopback API through HTTP and a real, temporary study database."""

import importlib.util
from io import BytesIO
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas


def api(root, model=None):
    assert importlib.util.find_spec("study_route.app"), "study HTTP entry point missing"
    from study_route.app import create_app

    return TestClient(create_app(data_dir=root, model=model), base_url="http://127.0.0.1:8787")


def project(client, title="运动"):
    response = client.post("/api/projects", json={"title": title, "goal": "解释速度变化"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def pdf():
    raw = BytesIO()
    doc = canvas.Canvas(raw)
    doc.drawString(65, 720, "Velocity changes when direction changes.")
    doc.save()
    return raw.getvalue()


def test_projects_persist_across_app_instances(tmp_path):
    with api(tmp_path) as first:
        project_id = project(first)
    with api(tmp_path) as second:
        assert second.get("/api/projects").json()[0]["id"] == project_id
        state = second.get(f"/api/projects/{project_id}").json()
        assert state["project"]["goal"] == "解释速度变化"
        assert state["turns"] == [] and state["prompt"]


def test_source_preview_only_in_its_project(tmp_path):
    with api(tmp_path) as client:
        own, other = project(client), project(client, "其他材料")
        raw = pdf()
        response = client.post(
            f"/api/projects/{own}/materials",
            files={"file": ("lecture.pdf", raw, "application/pdf")},
        )
        assert response.status_code == 201, response.text
        source = response.json()
        path = f"/materials/{source['id']}/versions/{source['version']}/pdf"
        assert client.get(f"/api/projects/{own}{path}").content == raw
        assert client.get(f"/api/projects/{other}{path}").status_code == 404


def test_unconfigured_model_preserves_the_submission(tmp_path, monkeypatch):
    for key in ("STUDYROUTE_MODEL", "STUDYROUTE_MODEL_API_KEY", "STUDYROUTE_MODEL_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    with api(tmp_path) as client:
        assert not client.get("/api/status").json()["model_configured"]
        pid = project(client)
        request = {
            "submission_id": str(uuid4()),
            "answer": "我想先比较两次的位置",
            "material_ids": [],
        }
        result = client.post(f"/api/projects/{pid}/turns", json=request)
        assert result.status_code in (200, 503), result.text
        history = client.get(f"/api/projects/{pid}").json()["turns"]
        assert len(history) == 1 and history[0]["answer"] == request["answer"]
        assert history[0]["state"] == "failed"


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://unrelated.example"},
        {"Host": "unrelated.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_other_websites_cannot_write_to_local_workspace(tmp_path, headers):
    with api(tmp_path) as client:
        before = client.get("/api/projects").json()
        response = client.post("/api/projects", headers=headers, json={"title": "X", "goal": "Y"})
        assert response.status_code in (400, 403)
        assert client.get("/api/projects").json() == before


def test_submission_keeps_the_students_exact_original_before_model_failure(tmp_path, monkeypatch):
    for key in ("STUDYROUTE_MODEL", "STUDYROUTE_MODEL_API_KEY", "STUDYROUTE_MODEL_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    with api(tmp_path) as client:
        pid = project(client)
        original = "  仪表盘没有变化。\n我想比较两次运动。  "
        client.post(
            f"/api/projects/{pid}/turns",
            json={
                "submission_id": "draft-1",
                "answer": original,
                "material_ids": [],
            },
        )
        turns = client.get(f"/api/projects/{pid}").json()["turns"]
        assert turns[0]["answer"] == original


def test_model_input_limit_is_explained_before_a_turn_is_reserved(tmp_path):
    with api(tmp_path) as client:
        pid = project(client)
        prefix = f"/api/projects/{pid}"
        res = client.post(
            prefix + "/turns",
            json={
                "submission_id": "long",
                "answer": "字" * 4097,
                "material_ids": [],
            },
        )
        assert res.status_code == 422
        assert client.get(prefix).json()["turns"] == []


def test_stale_tab_cannot_submit_against_an_old_question(tmp_path):
    from study_route.agent.runtime import TutorReply

    class AskAgain:
        def reply(self, **kwargs):
            return TutorReply("insufficient", "", "再说说你的理由。", "clarification", [], "", {})

    with api(tmp_path, AskAgain()) as client:
        pid = project(client)
        url = f"/api/projects/{pid}/turns"
        body = {
            "submission_id": "first",
            "answer": "不确定",
            "material_ids": [],
            "in_reply_to": None,
        }
        assert client.post(url, json=body).status_code == 200
        stale = client.post(url, json=body | {"submission_id": "second"})
        assert stale.status_code == 409
        assert len(client.get(f"/api/projects/{pid}").json()["turns"]) == 1


def test_completing_transfer_reveals_only_its_own_support(tmp_path):
    from study_route.agent.runtime import TutorReply

    class Tutor:
        def reply(self, *, answer, passages, **kwargs):
            source = passages[0]
            ref = {"passage_id": source["id"], "quote": "Velocity changes when direction changes."}
            return TutorReply(
                "sufficient",
                answer,
                "说说理由。",
                "clarification",
                [],
                "比较另一辆转弯的汽车。",
                {},
                support=[ref],
                coverage="full",
            )

    with api(tmp_path, Tutor()) as client:
        pid = project(client)
        base = f"/api/projects/{pid}"
        material = client.post(base + "/materials", files={"file": ("reader.pdf", pdf())}).json()
        body = {
            "submission_id": "first",
            "answer": "Velocity changes when the car turns because the car changes direction.",
            "material_ids": [material["id"]],
        }
        first = client.post(base + "/turns", json=body).json()
        assert first["state"] == "completed"
        assert first["support"] == [] and not first["citations"]
        assert client.get(base).json()["turns"][0]["support"] == []
        client.post(f"{base}/turns/{first['id']}/receipt")
        last = client.post(
            base + "/turns", json=body | {"submission_id": "second", "in_reply_to": first["id"]}
        ).json()
        assert last["next_action"] == "complete_goal"
        history = client.get(base).json()["turns"]
        assert history[0]["support"] == []
        assert history[1]["support"][0]["quote"] == "Velocity changes when direction changes."


def test_reviewing_another_projects_hint_is_not_allowed(tmp_path):
    with api(tmp_path) as client:
        scope = project(client, "另一个项目")
        url = f"/api/projects/{scope}/reviews"
        body = {"source_turn_id": "not-this-project", "in_reply_to": None, "delivery": "read-it"}
        assert client.post(url, json=body).status_code == 422
        assert client.post(url, json=body | {"delivery": "uncertain"}).status_code == 404
