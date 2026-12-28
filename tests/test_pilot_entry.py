"""Real forms, server-side sessions, independent SQLite owners, simulated transport."""

import re
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from test_activity_runs import observed, submit
from test_chat_web_sources import spec
from test_runtime_kernel import project
from test_workspace_files import base

from study_route.pilot.auth import COOKIE
from study_route.pilot.registry import (
    exclusive,
    load,
    provision_trial,
    report,
    request_stop,
)
from study_route.pilot.service import application
from study_route.runtime.task_budget import Quote

HOST = "http://127.0.0.1:8998"
TAG = "X-Study-Session"


def group(tmp_path, **opts):
    root = tmp_path / "trial"
    codes = provision_trial(root, {"sun": 1_000_000, "moon": 1_000_000}, 2_500_000, **opts)
    return root, codes


@contextmanager
def pilot(root, **opts):
    with exclusive(root) as trial:
        app = application(root, trial, **opts)
        with TestClient(app, base_url=HOST, headers={"Origin": HOST}) as c:
            yield c


def login(c, code):
    c.headers.pop(TAG, None)
    r = c.post("/_space/login", data={"code": code}, follow_redirects=False)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    now = c.get("/_space/session").raise_for_status()
    tag = now.headers[TAG]
    assert re.fullmatch("[a-f0-9]{64}", tag)
    assert code not in cookie and tag not in cookie
    c.headers[TAG] = tag
    return tag


def grant(c, pid, enabled=True):
    endpoint = base(pid) + "/chat-recipient"
    before = c.get(endpoint).raise_for_status().json()
    after = (
        c.put(endpoint, json={"enabled": enabled, "revision": before["revision"]})
        .raise_for_status()
        .json()
    )
    assert after["enabled"] is enabled and after["cost_limit_available"]
    return after["revision"]


def test_form_origin_expiration_rotation_logout_and_restart(tmp_path, monkeypatch):
    from functools import partial

    from study_route.pilot import service

    now = 100.0
    monkeypatch.setattr(service, "Sessions", partial(service.Sessions, clock=lambda: now))
    root, codes = group(tmp_path)
    with pilot(root, duration=120) as c:
        assert "个人访问码" in c.get("/").text
        assert c.get("/", headers={"Host": "elsewhere.example"}).status_code == 403
        assert c.get("/api/projects", headers={"X-User": "sun"}).status_code == 401
        for origin in ("null", "http://localhost:8998", "http://127.0.0.1:8000"):
            assert (
                c.post(
                    "/_space/login", data={"code": codes["sun"]}, headers={"Origin": origin}
                ).status_code
                == 403
            )
        assert c.post("/_space/login", data={"code": "invalid"}).status_code == 401
        first = login(c, codes["sun"])
        old = c.cookies.get(COOKIE)
        pid = project(c)
        second = login(c, codes["moon"])
        assert first != second and c.cookies.get(COOKIE) != old
        assert c.get("/api/projects", headers={"Cookie": f"{COOKIE}={old}"}).status_code == 401
        assert c.get("/api/projects", headers={TAG: first}).status_code == 409
        assert c.get(base(pid)).status_code in (403, 404)
        assert pid not in c.get("/api/projects?subject=sun").text
        assert c.post("/_space/logout", headers={TAG: first}).status_code == 409
        assert c.post("/_space/logout", headers={"Origin": "null"}).status_code == 403
        c.headers.pop(TAG)
        assert c.post("/api/projects", json={"title": "wrong", "goal": "wrong"}).status_code == 409
        c.headers[TAG] = second
        assert (
            c.post(
                "/api/projects",
                json={"title": "wrong", "goal": "wrong"},
                headers={"sec-fetch-site": "cross-site"},
            ).status_code
            == 403
        )
        assert c.post("/_space/logout").status_code == 204
        assert c.get("/api/projects").status_code == 401
        third = login(c, codes["sun"])
        fresh = c.cookies.get(COOKIE)
        assert pid in c.get("/api/projects").text
        now += 121
        assert c.get("/api/projects", headers={"Cookie": f"{COOKIE}={fresh}"}).status_code == 401
        assert third != first
        login(c, codes["sun"])
        fresh = c.cookies.get(COOKIE)
    with pilot(root) as c:
        assert c.get("/api/projects", headers={"Cookie": f"{COOKIE}={fresh}"}).status_code == 401
        login(c, codes["sun"])
        assert pid in c.get("/api/projects").text


def test_no_silent_recipient_or_duplicate_and_denied_revoked_revision(tmp_path):
    root, codes = group(tmp_path)
    with pilot(root) as c:
        login(c, codes["sun"])
        pid = project(c)
        url = base(pid)
        web = c.get("/api/chat-settings").raise_for_status().json()
        assert not web["web_fetch_available"] and not web["web_search_available"]
        assert (
            c.put(
                "/api/chat-settings", json={"revision": web["revision"], "web_mode": "public"}
            ).status_code
            == 403
        )
        status = c.get(url + "/chat-recipient").json()
        assert not status["enabled"] and "fixed-chat" in status["recipient"]
        initial = spec("first", "常见的分类方法有哪些？")
        for extra in [{}, {"recipient_revision": status["revision"]}]:
            assert c.post(url + "/runs/activity", json=initial | extra).status_code in (403, 409)
        assert not report(root)["charged"]
        consent = grant(c, pid)
        assert c.post(url + "/runs/activity", json=initial).status_code in (403, 409)
        request = initial | dict(recipient_revision=consent)
        run = submit(c, url, request)
        observed(c, run, "completed")
        assert submit(c, url, request) == run
        charged = report(root)
        assert charged["charged"] > 0 and charged["held"] == 0
        assert charged["students"]["sun"]["physical_sends"] == 1
        assert charged["students"]["moon"]["physical_sends"] == 0
        grant(c, pid, False)
        for on in (False, True):
            if on:
                assert grant(c, pid) != consent
            assert c.post(
                url + "/runs/activity", json=request | dict(request_id="later")
            ).status_code in (403, 409)
        assert report(root) == charged


def test_operator_disable_stops_existing_and_future_logins(tmp_path):
    root, codes = group(tmp_path)
    with pilot(root) as c:
        login(c, codes["sun"])
        project(c)
        request_stop(root, "sun")
        assert c.get("/api/projects").status_code in (401, 403)
        end = time.monotonic() + 4
        while report(root)["students"]["sun"]["enabled"]:
            assert time.monotonic() < end
            time.sleep(0.025)
        assert c.post("/_space/login", data={"code": codes["sun"]}).status_code == 401
        login(c, codes["moon"])
        pid = project(c)
    with pilot(root) as c:
        assert c.post("/_space/login", data={"code": codes["sun"]}).status_code == 401
        login(c, codes["moon"])
        assert pid in c.get("/api/projects").text
    assert request_stop(root, "sun")


def test_disallow_overallocation_downgrade_and_duplicate_space(tmp_path):
    with pytest.raises(ValueError):
        provision_trial(tmp_path / "bad", {"sun": 6, "moon": 5}, 10)
    root, codes = group(tmp_path)
    assert all(code not in (root / "trial.json").read_text() for code in codes.values())
    trial = load(root)
    with pytest.raises(ValueError):
        application(root, trial, price=Quote(100, 1, 2))
    trial.member("sun").cap += 1
    with pytest.raises(ValueError):
        application(root, trial)
    trial.member("sun").slot = trial.member("moon").slot
    with pytest.raises(ValueError):
        trial.write(root)
    assert request_stop(root, "sun")
    assert report(root)["students"]["sun"]["enabled"] is False
    other, _ = group(tmp_path / "trial", mode="deepseek-flash")
    with pytest.raises(ValueError):
        application(other, load(other))
    with pytest.raises(ValueError):
        application(other, load(other), price=Quote(100, 1, 2))
    assert report(other)["charged"] == 0


@pytest.mark.parametrize("status", [200, 202, 206])
def test_nonfinal_counts_never_refund_or_fund_the_next_task(tmp_path, monkeypatch, status):
    import httpx

    from study_route.pilot import offline

    root = tmp_path / "trial"
    codes = provision_trial(root, {"sun": 90_000}, 90_000)
    amounts = []

    def processing(request):
        amounts.append(report(root)["held"])
        return httpx.Response(
            status,
            json={
                "status": "processing",
                "usage": {"prompt_tokens": 1000, "completion_tokens": 1, "total_tokens": 1001},
            },
        )

    monkeypatch.setattr(offline, "respond", processing)
    with pilot(root) as c:
        login(c, codes["sun"])
        pid = project(c)
        rev = grant(c, pid)
        request = spec("ask", "什么是相变？", recipient_revision=rev)
        run = submit(c, base(pid), request)
        observed(c, run, "interrupted")
        assert submit(c, base(pid), request) == run
        before = report(root)
        assert before["held"] == amounts[0] > 45_000 and not before["charged"]
    with pilot(root) as c:
        login(c, codes["sun"])
        again = submit(
            c,
            base(pid),
            spec("different", "海拔会影响沸点吗？", session_id="fresh", recipient_revision=rev),
        )
        assert observed(c, again, "failed")["reason"] == "budget_exhausted"
        assert report(root) == before and len(amounts) == 1
