"""Server-side sessions for the single-process invited pilot.

An operator gives each participant a random, revocable access code. Only a
digest survives shutdown. Browser sessions, unlike course data, never do.
"""

import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from urllib.parse import parse_qs

from starlette.requests import HTTPConnection, Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from study_route.private_spaces import Identity, session_tag

COOKIE = "study_pilot"
HEADERS = {
    "Cache-Control": "no-store",
    # A form submitted with no-referrer would carry a null Origin in Chromium.
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
}


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


@dataclass(frozen=True)
class Login:
    identity: Identity
    expires: float


class Sessions:
    def __init__(
        self,
        members: dict[str, str],
        blocked: Callable[[str], bool],
        *,
        duration: int = 8 * 3600,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.members = members
        self.blocked = blocked
        self.duration = duration
        self.clock = clock
        self.active: dict[str, Login] = {}

    def __call__(self, request: HTTPConnection) -> Identity | None:
        key = request.cookies.get(COOKIE, "")
        login = self.active.get(key)
        if not login:
            return None
        if login.expires <= self.clock() or self.blocked(login.identity.subject):
            self.active.pop(key, None)
            return None
        return login.identity

    def forget(self, subject: str):
        for key in list(self.active):
            if self.active[key].identity.subject == subject:
                del self.active[key]

    @staticmethod
    def form(*, invalid=False):
        html = files(__package__).joinpath("login.html").read_text("utf-8")
        error = "访问码无效或已停用，请核对后重试。" if invalid else ""
        return HTMLResponse(
            html.replace("{{error}}", error), status_code=401 if invalid else 200, headers=HEADERS
        )

    async def login(self, request: Request) -> Response:
        if (
            request.headers.get("content-type", "").split(";")[0]
            != "application/x-www-form-urlencoded"
        ):
            return self.form(invalid=True)
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 512:
                return self.form(invalid=True)
            body.extend(part)
        codes = parse_qs(body.decode("utf-8", "replace")).get("code", [])
        if len(codes) != 1:
            return self.form(invalid=True)
        subject = self.members.get(digest(codes[0].strip()))
        if subject is None or self.blocked(subject):
            return self.form(invalid=True)
        self.active.pop(request.cookies.get(COOKIE, ""), None)
        now = self.clock()
        self.active = {k: v for k, v in self.active.items() if v.expires > now}
        token = secrets.token_urlsafe(32)
        self.active[token] = Login(
            Identity(subject, secrets.token_urlsafe(24)), now + self.duration
        )
        response = RedirectResponse("/#/", status_code=303, headers=HEADERS)
        response.set_cookie(
            COOKIE,
            token,
            path="/",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            max_age=self.duration,
        )
        return response

    def logout(self, request: Request) -> Response:
        identity = self(request)
        if not identity or request.headers.getlist("x-study-session") != [session_tag(identity)]:
            return Response(status_code=409, headers=HEADERS | {"X-Study-Session": "stale"})
        self.active.pop(request.cookies[COOKIE])
        response = Response(status_code=204, headers=HEADERS)
        response.delete_cookie(
            COOKIE, path="/", httponly=True, samesite="strict", secure=request.url.scheme == "https"
        )
        return response

    def gate(self, inner):
        async def entry(scope, receive, send):
            if scope["type"] != "http":
                return await inner(scope, receive, send)
            request = Request(scope, receive)
            # Check both Host and the browser's origin before consuming a code
            # or accepting a private action. The nested gateway still checks
            # the original page marker and revalidates the session in its lock.
            ok = len(request.headers.getlist("host")) == 1 and request.url.hostname in {
                "127.0.0.1",
                "localhost",
                "::1",
            }
            if request.method not in {"GET", "HEAD"}:
                ok = (
                    ok
                    and request.headers.getlist("origin")
                    == [f"{request.url.scheme}://{request.url.netloc}"]
                    and request.headers.get("sec-fetch-site", "same-origin") == "same-origin"
                )
            if not ok:
                response = PlainTextResponse(
                    "请从本机原页面操作。", status_code=403, headers=HEADERS
                )
            elif request.method == "POST" and scope["path"] == "/_space/login":
                response = await self.login(request)
            elif request.method == "POST" and scope["path"] == "/_space/logout":
                response = self.logout(request)
            elif (
                request.method == "GET"
                and scope["path"] in {"/", "/index.html"}
                and not self(request)
            ):
                response = self.form()
            else:
                return await inner(scope, receive, send)
            await response(scope, receive, send)

        return entry
