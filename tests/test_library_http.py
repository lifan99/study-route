import pytest
from fastapi.testclient import TestClient
from library_fixture import put_selection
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
        put_selection(
            c, access, json={"library_ids": [lid], "default_library_ids": [lid]}
        ).raise_for_status()
        choice = base + "/chat-library-selection/s"
        off = {"mode": "none", "library_ids": []}
        put_selection(c, choice, json=off).raise_for_status()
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


def test_stale_chat_selection_never_reopens_a_closed_library(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        pid = c.post("/api/projects", json={"title": "revision", "goal": "learn"}).json()["id"]
        lid = c.post("/api/source-libraries", json={"name": "science"}).json()["id"]
        base = f"/api/projects/{pid}"
        access = base + "/library-access"
        assign = {"library_ids": [lid], "default_library_ids": []}
        put_selection(c, access, json=assign).raise_for_status()
        url = base + "/chat-library-selection/s"
        other = base + "/chat-library-selection/other"
        off = {"mode": "none", "library_ids": []}
        on = {"mode": "selected", "library_ids": [lid]}
        initial = c.get(url).raise_for_status()
        assert initial.json() == {"mode": "inherit", "library_ids": []}
        stale = {"If-Match": initial.headers["etag"]}
        other_tag = c.get(other).headers["etag"]
        closed = c.put(url, json=off, headers=stale).raise_for_status()
        assert closed.json() == off
        assert closed.headers["etag"] == c.get(url).headers["etag"]
        assert c.put(url, json=on, headers=stale).status_code == 412
        assert c.get(url).json() == off
        assert c.get(other).headers["etag"] == other_tag

        # Reaffirming a close cancels an older pending grant, even though the
        # value did not change. A fresh, deliberate grant is still possible.
        old = {"If-Match": closed.headers["etag"]}
        again = c.put(url, json=off, headers=old).raise_for_status()
        assert c.put(url, json=on, headers=old).status_code == 412
        current = {"If-Match": again.headers["etag"]}
        assert c.put(url, json=on, headers=current).raise_for_status().json() == on
        put_selection(c, url, json=off).raise_for_status()
        assert c.put(url, json=on, headers=current).status_code == 412
        assert c.get(url).json() == off

        # Inheriting a different workspace default also needs a fresh decision.
        tag = c.get(url).headers["etag"]
        put_selection(c, access, json={**assign, "default_library_ids": [lid]}).raise_for_status()
        assert c.put(url, json=initial.json(), headers={"If-Match": tag}).status_code == 412
        assert c.get(url).json() == off


def test_workspace_write_checks_allowed_and_default_libraries_together(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        pid = c.post("/api/projects", json={"title": "notes", "goal": "learn"}).json()["id"]
        url = f"/api/projects/{pid}/library-access"
        a, b = [
            c.post("/api/source-libraries", json={"name": name}).json()["id"]
            for name in ("lecture", "practice")
        ]
        empty = c.get(url).raise_for_status()
        assert empty.headers["cache-control"] == "no-store"
        assert c.get(url).headers["etag"] == empty.headers["etag"]

        def save(previous, allowed, defaults):
            return c.put(
                url,
                headers={"If-Match": previous.headers["etag"]},
                json={"library_ids": allowed, "default_library_ids": defaults},
            )

        allowed = save(empty, [a, b], []).raise_for_status()
        assert save(empty, [a], []).status_code == 412
        assert save(allowed, [a, b], []).headers["etag"] == allowed.headers["etag"]
        chosen = save(allowed, [a, b], [a]).raise_for_status()
        assert save(allowed, [b], [b]).status_code == 412
        assert chosen.headers["etag"] == c.get(url).headers["etag"]
        assert chosen.json() == c.get(url).json()
        # Assignment would revoke a before validation of the new defaults fails.
        assert save(chosen, [b], [a]).status_code == 422
        assert c.get(url).json() == chosen.json()
        revoked = save(chosen, [], []).raise_for_status()
        assert save(chosen, [a, b], [a]).status_code == 412
        assert c.get(url).json() == revoked.json()
        assert revoked.json()["library_ids"] == revoked.json()["default_library_ids"] == []

        current = revoked.headers["etag"]
        for conditions in ([""], ["*"], [current, '"other"']):
            response = c.put(
                url,
                json={"library_ids": [b], "default_library_ids": [b]},
                headers=[("If-Match", value) for value in conditions],
            )
            assert response.status_code == 412
        assert c.get(url).json() == revoked.json()


@pytest.mark.parametrize("workspace", [True, False], ids=["workspace", "session"])
def test_selection_requires_one_version_before_changing_state(tmp_path, workspace):
    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as c:
        pid = c.post("/api/projects", json={"title": "notes", "goal": "learn"}).json()["id"]
        if workspace:
            path = "/library-access"
            lid = c.post("/api/source-libraries", json={"name": "notes"}).json()["id"]
            update = {"library_ids": [lid], "default_library_ids": [lid]}
        else:
            path = "/chat-library-selection/notes"
            update = {"mode": "none", "library_ids": []}
        url = f"/api/projects/{pid}{path}"
        initial = c.get(url).raise_for_status()
        tag = initial.headers["etag"]
        assert (
            c.put(url, json=update, headers={"Origin": "https://other.invalid"}).status_code == 403
        )
        missing = c.put(url, json=update)
        assert missing.status_code == 428
        assert missing.headers["cache-control"] == "no-store"
        for values in ([""], ["*"], [tag, tag], [tag, '"other"'], [f"{tag}, {tag}"]):
            headers = [("If-Match", value) for value in values]
            assert c.put(url, json=update, headers=headers).status_code == 412
        current = c.get(url).raise_for_status()
        assert current.json() == initial.json()
        assert current.headers["etag"] == tag
        saved = c.put(url, json=update, headers={"If-Match": tag}).raise_for_status()
        assert saved.headers["etag"] != tag
        assert c.put(url, json=initial.json()).status_code == 428
        assert c.get(url).json() == saved.json()
