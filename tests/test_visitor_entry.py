"""Model HTTP is mocked at the dedicated socket. The child runs the actual application and agent."""

import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from multiprocessing import get_context
from pathlib import Path

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from test_chat_tool_planning import submit
from test_runtime_kernel import observed

from study_route.showcase.broker import COOKIE, make_app
from study_route.showcase.provider import relay


def fake_supplier(sock):
    import uvicorn

    async def answer(req: Request):
        if req.headers.get("authorization") not in {
            "Bearer synthetic-test-A",
            "Bearer synthetic-test-B",
        }:
            return JSONResponse({}, status_code=401)
        if req.url.path == "/v1/models":
            return JSONResponse({"data": [{"id": "deepseek-flash"}]})
        body = await req.json()
        assert body["model"] == "deepseek-flash"
        return JSONResponse(
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "这是供应商模拟答复。"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 10},
            }
        )

    app = Starlette(
        routes=[
            Route("/v1/models", answer, methods=["GET"]),
            Route("/v1/chat/completions", answer, methods=["POST"]),
        ]
    )
    uvicorn.run(app, uds=str(sock), log_level="critical", access_log=False)


def sample_server(sock):
    import os

    import uvicorn

    os.environ["STUDYROUTE_SHARED_DEMO"] = "1"
    os.environ["STUDYROUTE_LOCAL_FOLDERS"] = "0"
    uvicorn.run(
        "study_route.app:create_app",
        factory=True,
        uds=str(sock),
        log_level="critical",
        access_log=False,
    )


@contextmanager
def serve(fn, path):
    p = get_context("spawn").Process(target=fn, args=(path,))
    p.start()
    try:
        for _ in range(180):
            if path.is_socket():
                break
            time.sleep(0.05)
        assert path.is_socket()
        yield
    finally:
        p.terminate()
        p.join(3)
        if p.is_alive():
            p.kill()
            p.join()


def check_guest_selection(client, pid):
    url = f"/api/projects/{pid}/chat-library-selection/week%2Fnotes"
    original = client.get(url).raise_for_status()
    condition = {"If-Match": original.headers["etag"]}
    off = {"mode": "none", "library_ids": []}
    saved = client.put(url, json=off, headers=condition).raise_for_status()
    assert saved.headers["etag"] != original.headers["etag"]
    assert client.put(url, json=original.json()).status_code == 428
    stale = client.put(url, json=original.json(), headers=condition)
    assert stale.status_code == 412
    current = client.get(url).raise_for_status()
    assert current.headers["etag"] == saved.headers["etag"]
    assert current.json() == off


def test_guest_entry_and_retirement(tmp_path, monkeypatch):
    # Simulate a long build directory even on machines with a short default TMPDIR.
    build_tmp = tmp_path / ("资料" * 20)
    build_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(build_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(build_tmp))
    origin = "https://showcase.example"
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<head></head>")
    # Include the nested guests/sr-guest-*/app.sock in the Unix socket path budget.
    with tempfile.TemporaryDirectory(prefix="sr-proof-", dir="/tmp") as rt:
        root = Path(rt)
        sample = root / "s.sock"
        provider = root / "p.sock"
        guests = root / "guests"
        guests.mkdir()
        with serve(sample_server, sample), serve(fake_supplier, provider):
            app = make_app(origin=origin, sample=sample, peer=provider, web=web, temp=guests)
            with TestClient(app, base_url=origin, headers={"Origin": origin}) as client:
                assert client.get("/api/status").json()["shared_demo"]
                assert 'content="sample"' in client.get("/").text
                assert (
                    client.post("/_trial/start", data={"key": "synthetic-invalid"}).status_code
                    == 401
                )
                time.sleep(2.1)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    reply = pool.submit(
                        client.post,
                        "/_trial/start",
                        data={"key": "synthetic-test-A"},
                        follow_redirects=False,
                    ).result(24)
                assert reply.status_code == 303 and COOKIE in client.cookies
                flag = reply.headers["set-cookie"]
                assert "HttpOnly" in flag and "Secure" in flag
                assert 'content="guest"' in client.get("/").text
                status = client.get("/api/status").json()
                assert (
                    status["model_configured"]
                    and status["chat_model_configured"]
                    and not status.get("shared_demo")
                )
                a = client.post("/api/projects", json={"title": "A 的资料", "goal": "A"}).json()[
                    "id"
                ]
                check_guest_selection(client, a)
                _, turn = submit(client, a, prompt="为什么会有影子？")
                response = observed(client, turn, "completed")
                assert response["text"] == "这是供应商模拟答复。"
                # Separate browser cookies, one app lifespan and one event loop for the slot.
                # Entering a second TestClient would start another expiry task on a new loop.
                with closing(TestClient(app, base_url=origin, headers={"Origin": origin})) as other:
                    other.portal = client.portal
                    assert COOKIE not in other.cookies
                    assert other.get("/api/status").json()["shared_demo"]
                    assert all(item["id"] != a for item in other.get("/api/projects").json())
                    # A quick chat can finish within Slot.claim's two-second cooldown.
                    # Test occupancy alone, then retry immediately after release.
                    time.sleep(2.1)
                    assert (
                        other.post("/_trial/start", data={"key": "synthetic-test-B"}).status_code
                        == 503
                    )
                    assert client.post("/_trial/end", follow_redirects=False).status_code == 303
                    assert COOKIE not in client.cookies
                    assert not list(guests.iterdir())
                    assert (
                        other.post(
                            "/_trial/start",
                            data={"key": "synthetic-test-B"},
                            follow_redirects=False,
                        ).status_code
                        == 303
                    )
                    assert COOKIE in other.cookies
                    assert all(item["id"] != a for item in other.get("/api/projects").json())
                    assert client.get("/api/status").json()["shared_demo"]
                    assert other.post("/_trial/end", follow_redirects=False).status_code == 303
                    assert COOKIE not in other.cookies
                assert not list(guests.iterdir())
                assert client.get("/api/status").json()["shared_demo"]


def test_provider_relay_has_only_two_fixed_operations():
    urls = []

    async def upstream(req):
        urls.append((req.method, str(req.url)))
        return httpx.Response(200, json={"data": []}, request=req)

    with TestClient(relay(transport=httpx.MockTransport(upstream))) as api:
        header = {"Authorization": "Bearer synthetic-only"}
        assert api.get("/v1/models", headers=header).status_code == 200
        assert (
            api.post(
                "/v1/chat/completions", headers=header, json={"model": "deepseek-flash"}
            ).status_code
            == 200
        )
        assert (
            api.post(
                "/v1/chat/completions", headers=header, json={"model": "unsupported"}
            ).status_code
            == 400
        )
    assert urls == [
        ("GET", "https://api.deepseek.com/v1/models"),
        ("POST", "https://api.deepseek.com/v1/chat/completions"),
    ]
