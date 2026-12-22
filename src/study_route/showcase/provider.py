"""The only networked component: two predefined operations at a single TLS-verified origin."""

import json

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import MODEL, PROVIDER


def relay(*, transport=None):
    async def handle(req: Request):
        headers = {"Accept": "application/json"}
        bearer = req.headers.get("authorization", "")
        if req.method not in {"GET", "POST"}:
            return Response(status_code=405)
        if not (
            bearer.startswith("Bearer ")
            and 8 <= len(bearer[7:]) <= 256
            and all(32 < ord(c) < 127 for c in bearer[7:])
        ):
            return Response(status_code=401)
        headers["Authorization"] = bearer
        path = req.url.path
        content = bytearray()
        async for chunk in req.stream():
            if len(content) + len(chunk) > 2 * 1024 * 1024:
                return Response(status_code=413)
            content.extend(chunk)
        if req.method == "POST":
            try:
                body = json.loads(content)
                if not isinstance(body, dict) or body.get("model") != MODEL:
                    return Response(status_code=400)
            except (ValueError, TypeError):
                return Response(status_code=400)
            headers["Content-Type"] = "application/json"
        uri = PROVIDER + ("/models" if path == "/v1/models" else "/chat/completions")
        try:
            async with httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(80, connect=5),
            ) as client:
                async with client.stream(
                    req.method, uri, headers=headers, content=bytes(content)
                ) as reply:
                    if reply.status_code != 200:
                        return JSONResponse(
                            {"error": "provider_request_failed"},
                            status_code=reply.status_code if reply.status_code >= 400 else 502,
                        )
                    data = bytearray()
                    async for part in reply.aiter_bytes():
                        if len(data) + len(part) > 8 * 1024 * 1024:
                            return Response(status_code=502)
                        data.extend(part)
                    if bearer[7:].encode("ascii") in data:
                        return Response(status_code=502)
                    return Response(bytes(data), media_type="application/json")
        except httpx.HTTPError:
            return Response(status_code=503)

    return Starlette(
        routes=[
            Route("/v1/models", handle, methods=["GET"]),
            Route("/v1/chat/completions", handle, methods=["POST"]),
        ]
    )


def build():
    return relay()
