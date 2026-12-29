from fastapi.testclient import TestClient

from study_route.app import create_app
from study_route.shared_sample import QUOTE, SESSION


def test_shared_sample_can_follow_citation_and_note_without_a_provider(monkeypatch, tmp_path):
    monkeypatch.setenv("STUDYROUTE_SHARED_DEMO", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "0")
    with TestClient(create_app(data_dir=tmp_path), base_url="http://localhost") as http:

        def get(path):
            response = http.get(path)
            assert response.status_code == 200, (path, response.text)
            return response.json()

        status = get("/api/status")
        assert status["shared_demo"]
        assert not any(
            status[k]
            for k in ("local_folders_enabled", "model_configured", "chat_model_configured")
        )
        workspace = "/api/projects/" + get("/api/workspace-default")["project_id"]
        assert get(workspace + "/chats")["sessions"][0]["session_id"] == SESSION
        params = {"session_id": SESSION}
        assert http.delete(workspace + "/chats", params=params).status_code == 403
        assert http.put(workspace + "/chat-archive?archived=true", params=params).status_code == 403
        message = get(workspace + "/chats/" + SESSION)["messages"][0]
        assert "预置示例，非实时生成" in message["text"]
        source = message["sources"][0]
        path = workspace + "/materials/{material_id}/versions/{version}/units/{page}/view".format(
            **source
        )
        response = http.get(
            path, params={"turn_id": message["id"], "passage_id": source["passage_id"]}
        )
        assert response.status_code == 200 and QUOTE in response.text
        assert get(workspace + "/notes")[0]["title"].startswith("最短路复习卡")
        lib = get("/api/source-libraries")[0]
        assert get("/api/source-libraries/" + lib["id"] + "/files")[0]["name"] == "练习数据.csv"
        assert http.post("/api/projects", json={}).status_code == 403
    assert list(tmp_path.iterdir()) == []
