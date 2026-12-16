from fastapi.testclient import TestClient
from test_materials import pdf_bytes

from study_route.app import create_app


def test_real_upload_selection_and_exact_edition_view(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        home = c.get("/api/workspace-default").raise_for_status().json()["project_id"]
        pid = c.post("/api/projects", json={"title": "b", "goal": "learn"}).json()["id"]
        owned = (
            "/api/source-libraries/"
            + c.post("/api/source-libraries", json={"name": "science"}).json()["id"]
        )
        lid = owned.split("/")[-1]
        base = f"/api/projects/{pid}"
        raw = pdf_bytes("One", "OLD-PAGE-2")

        def upload(content, *paths):
            return (
                c.post(
                    owned + "/files",
                    files=[
                        pair
                        for p in paths
                        for pair in (("files", ("book.pdf", content)), ("paths", (None, p)))
                    ],
                )
                .raise_for_status()
                .json()
            )

        batch = upload(raw, "sub/book.pdf", "sub/book.pdf", "../bad.pdf")
        assert [r["status"] for r in batch] == ["created", "skipped", "failed"]
        mid = batch[0]["material_id"]
        ver = batch[0]["version"]
        suffix = f"/{mid}/versions/{ver}/units/2/view"
        assert c.get(base + "/materials" + suffix).status_code == 404
        assert c.get(owned + "/files" + suffix).status_code == 200
        original = c.get(owned + "/files" + suffix.replace("/units/2/view", "/original"))
        assert original.content.startswith(b"%PDF")
        missing = c.get(
            f"/api/projects/{home}/materials" + suffix + "?turn_id=stale",
            headers={"accept": "text/html"},
        )
        assert missing.status_code == 404 and "原版本已不可用" in missing.text
        assert c.get(f"/api/projects/{home}/materials" + suffix).status_code == 200
        access = base + "/library-access"
        c.put(access, json={"library_ids": [lid], "default_library_ids": [lid]}).raise_for_status()
        choice = base + "/chat-library-selection/s"
        off = {"mode": "none", "library_ids": []}
        c.put(choice, json=off).raise_for_status()
        assert c.get(choice).json() == off
        old = c.get(owned + "/impact").json()
        assert upload(pdf_bytes("One", "NEW-PAGE-2"), "sub/book.pdf")[0]["status"] == "replaced"
        view = c.get(base + "/materials" + suffix).raise_for_status()
        assert "旧版" in view.text
        assert "OLD-PAGE-2" in view.text and "NEW-PAGE-2" not in view.text
        assert c.get(base + "/materials" + suffix + "?turn_id=fake").status_code == 404
        assert c.request("DELETE", owned, json={"confirmed": old["revision"]}).status_code == 409
        revision = c.get(owned + "/impact").json()["revision"]
        assert (
            c.request("DELETE", owned, json={"confirmed": revision}).json()["status"] == "deleted"
        )
        assert c.get(base + "/materials" + suffix).status_code == 404
        assert c.get(access).json()["default_library_ids"] == []
