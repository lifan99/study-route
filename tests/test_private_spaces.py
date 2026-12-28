"""Two pre-assigned local students. Only the identity source and model are synthetic."""

from contextlib import closing
from secrets import token_urlsafe

import pytest
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, project

from study_route.app import create_app
from study_route.db import connect


class Sessions:
    def __init__(self):
        self.tokens = {}

    def login(self, c, subject):
        from study_route.private_spaces import Identity

        token = token_urlsafe()
        self.tokens[token] = Identity(subject, token_urlsafe())
        c.headers.pop("X-Study-Session", None)
        c.headers["Authorization"] = "Bearer " + token
        r = c.get("/_space/session").raise_for_status()
        assert r.status_code == 204
        tag = r.headers["X-Study-Session"]
        assert token not in tag and tag
        c.headers["X-Study-Session"] = tag
        return tag

    def __call__(self, connection):
        return self.tokens.get(connection.headers.get("authorization", "").removeprefix("Bearer "))


def homes(tmp_path):
    from study_route.private_spaces import Space, provision

    pair = [Space(subject, tmp_path / slot) for subject, slot in [("jia", "one"), ("yi", "two")]]
    for space in pair:
        provision(space.root, space.subject)
    return pair


def test_no_unauthenticated_or_cross_space_access(tmp_path, monkeypatch):
    from study_route.private_spaces import Identity, create_private_app

    monkeypatch.setenv("STUDYROUTE_MODEL", "synthetic-personal-model")
    web = tmp_path / "dist"
    web.mkdir()
    (web / "index.html").write_text("<html><head></head><body>testing</body></html>")
    monkeypatch.setenv("STUDYROUTE_WEB_DIR", str(web))
    sessions = Sessions()
    spaces = homes(tmp_path)
    with TestClient(create_private_app(spaces, sessions), base_url=BASE) as c:
        assert c.get("/api/projects", headers={"X-User": "jia"}).status_code == 401
        sessions.tokens["unknown"] = Identity("unknown", "second")
        assert c.get("/", headers={"Authorization": "Bearer unknown"}).status_code == 403
        tag = sessions.login(c, "jia")
        html = c.get("/")
        assert f'name="study-route-session" content="{tag}"' in html.text
        assert "no-store" in html.headers["cache-control"]
        assert "synthetic-personal-model" not in c.get("/api/status").text
        assert not c.get("/api/status").json()["chat_model_configured"]
        first = project(c)
        sessions.login(c, "yi")
        second = project(c)
        assert first != second
        assert first not in c.get("/api/projects?subject=jia").text
        assert c.get(f"/api/projects/{first}").status_code in (403, 404)
        old = c.post(
            "/api/projects", headers={"X-Study-Session": tag}, json={"title": "old", "goal": "old"}
        )
        assert old.status_code == 409 and old.headers["X-Study-Session"] == "stale"
        assert "old" not in c.get("/api/projects").text
        assert c.get("/_space/session", headers={"X-Study-Session": tag}).status_code == 409
        sessions.login(c, "jia")
        assert first in c.get("/api/projects").text and second not in c.get("/api/projects").text
        sessions.tokens.clear()
        assert c.get(f"/api/projects/{first}").status_code == 401


def test_assignment_is_explicit_and_persistent(tmp_path):
    from study_route.private_spaces import Space, create_private_app, provision

    spaces = homes(tmp_path)
    with pytest.raises(ValueError):
        create_private_app([spaces[0], Space("jia", spaces[1].root)], Sessions())
    with pytest.raises(ValueError):
        create_private_app([spaces[0], Space("other", spaces[0].root)], Sessions())
    with pytest.raises(ValueError):
        create_private_app([Space("other", spaces[0].root)], Sessions())
    old = tmp_path / "legacy"
    with TestClient(create_app(old), base_url=BASE) as c:
        pid = project(c)
        assert c.get("/_space/session").status_code == 404
    with pytest.raises(ValueError):
        create_private_app([Space("first", old)], Sessions())
    with pytest.raises((ValueError, FileExistsError)):
        provision(old, "first")
    with closing(connect(old)) as db:
        assert db.execute("SELECT id FROM projects WHERE id=?", (pid,)).fetchone()


def test_disable_denies_pending_and_reopened_session(tmp_path):
    from study_route.private_spaces import create_private_app

    spaces = homes(tmp_path)
    sessions = Sessions()
    app = create_private_app(spaces, sessions)
    with TestClient(app, base_url=BASE) as c:
        sessions.login(c, "jia")
        pid = project(c)
        c.portal.call(app.disable, "jia")
        assert c.get(f"/api/projects/{pid}").status_code == 403
        sessions.login(c, "yi")
        assert c.get("/api/projects").is_success
    with TestClient(create_private_app(spaces, sessions), base_url=BASE) as c:
        owner = next(token for token, user in sessions.tokens.items() if user.subject == "jia")
        assert (
            c.get("/_space/session", headers={"Authorization": "Bearer " + owner}).status_code
            == 403
        )
        sessions.login(c, "yi")
        assert c.get("/api/projects").is_success


def test_disable_also_stops_background_study(tmp_path, monkeypatch):
    from threading import Event

    from test_study_runs import submission

    from study_route.private_spaces import create_private_app
    from study_route.turns import runs, service

    entered, release, done = Event(), Event(), Event()
    execute = service.execute_background

    def held(*args):
        entered.set()
        try:
            assert release.wait(10)
            execute(*args)
        finally:
            done.set()

    monkeypatch.setattr(service, "execute_background", held)
    spaces = homes(tmp_path)
    sessions = Sessions()
    app = create_private_app(spaces, sessions)
    with TestClient(app, base_url=BASE) as c:
        sessions.login(c, "jia")
        url, body = submission(c)
        page = c.post(url + "/runs/study", json=body).raise_for_status().json()
        try:
            assert entered.wait(5)
            c.portal.call(app.disable, "jia")
        finally:
            release.set()
        assert done.wait(5)
        with closing(connect(spaces[0].root)) as db:
            final = runs.page(db, url.split("/")[-1], page["run_id"])
            assert final.state == "canceled" and not final.usage


def test_private_browser_download_and_preview_are_distinct(tmp_path, monkeypatch):
    from test_workspace_files import item
    from test_workspace_writes import upload

    from study_route.private_spaces import create_private_app

    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html><head></head><body></body></html>")
    monkeypatch.setenv("STUDYROUTE_WEB_DIR", str(web))
    sessions = Sessions()
    with TestClient(create_private_app(homes(tmp_path), sessions), base_url=BASE) as c:
        tag = sessions.login(c, "jia")
        p = project(c)
        file = upload(c, p, "复习.md", b"actual file").raise_for_status().json()
        path = item(p, file["file_id"])
        c.headers.pop("X-Study-Session")
        h = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "empty"}
        assert (
            c.get(path + "?download=true", headers=h).raise_for_status().content == b"actual file"
        )
        assert c.get(path, headers=h | {"Sec-Fetch-Mode": "same-origin"}).status_code == 409
        assert c.get(path, headers=h | {"X-Study-Session": "wrong"}).status_code == 409
        preview = c.get(path, headers=h | {"Sec-Fetch-Dest": "document"}).raise_for_status()
        assert tag in preview.text and "actual file" not in preview.text
        assert "actual file" in c.get(path, headers=h | {"Sec-Fetch-Dest": "iframe"}).text
