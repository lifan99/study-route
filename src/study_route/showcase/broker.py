"""Guest entry point. The owner installation is not a possible upstream."""

import asyncio
import contextlib
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route
from starlette.staticfiles import StaticFiles

from .lease import Refused, Slot, Unavailable

COOKIE = "__Host-studyroute-visitor"
MAX_BODY = 12 * 1024 * 1024
POLICY = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
}


def form(active, message="", code=200):
    content = (
        "<h1>管理临时试用</h1><p>当前浏览器正使用你自己的 DeepSeek Key。退出将停止任务，清除本次试用的密钥、对话和文件。</p>"
        '<form action="/_trial/end" method="post"><button>退出并清除本次试用</button></form>'
        if active
        else "<h1>使用自己的 DeepSeek API Key</h1><p>无需注册。密钥会交给本演示服务器临时处理，仅用于向 DeepSeek 查询模型和发送你主动提交的任务。"
        "用量由你的 DeepSeek 账户承担，建议使用单独的低额度密钥。</p><p>一次接待一位访客；15 分钟没有写入操作或试用满 30 分钟即结束。"
        "工作区、资料和对话随试用销毁，请勿上传私人资料。当前提供普通 Agent 对话和本地资料工具，不开放联网抓取及本机目录。</p>"
        '<form action="/_trial/start" method="post"><label>DeepSeek API Key<input name="key" type="password" '
        'autocomplete="off" required minlength="8" maxlength="256"></label><button>验证并进入临时工作区</button></form>'
    )
    html = (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>StudyRoute · 临时试用</title><style>body{font:17px/1.7 system-ui,sans-serif;color:#223328;background:#fafbf8;"
        "max-width:37rem;margin:8vh auto;padding:0 22px}h1{line-height:1.3;font-size:1.65rem}label,input{display:block}"
        "input,button{font:inherit;padding:.5rem .7rem;border:1px solid #678677;border-radius:5px}input{width:min(90%,30rem);"
        "margin:.5rem 0 1rem}button{background:#215b43;color:#fff}a{color:#225741}</style><main>"
        + content
        + ('<p role="alert">' + message + "</p>" if message else "")
        + '<p><a href="/">返回学习工作台</a></p></main></html>'
    )
    return HTMLResponse(
        html,
        status_code=code,
        headers={
            **POLICY,
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        },
    )


def make_app(*, origin, sample, peer, web, temp):
    origin_url = urlsplit(origin)
    if origin_url.scheme != "https" or origin_url.path or not origin_url.hostname:
        raise ValueError("A dedicated HTTPS origin without a path is required")
    slot = Slot(peer, web, temp)
    static = StaticFiles(directory=web / "assets")
    index = (web / "index.html").read_bytes()

    @asynccontextmanager
    async def lifespan(app):
        async def expire():
            while True:
                await asyncio.sleep(3)
                await slot.sweep()

        sweeper = asyncio.create_task(expire())
        try:
            yield
        finally:
            sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweeper
            await slot.close()

    async def handle(request: Request):
        path = request.url.path
        method = request.method
        if request.headers.get("host") != origin_url.netloc:
            return PlainTextResponse("站点不匹配", 421, headers=POLICY)
        write = method not in {"GET", "HEAD"}
        if write and (
            request.headers.get("origin") != origin
            or request.headers.get("sec-fetch-site") == "cross-site"
        ):
            return PlainTextResponse("请在本站页面提交", 403, headers=POLICY)
        token = request.cookies.get(COOKIE)
        guest = slot.match(token)
        if path == "/" and method in {"GET", "HEAD"}:
            marker = (
                b'<meta name="studyroute-trial" content="'
                + (b"guest" if guest else b"sample")
                + b'">'
            )
            return Response(
                index.replace(b"</head>", marker + b"</head>", 1),
                media_type="text/html",
                headers=POLICY,
            )
        if path.startswith("/assets/") and method in {"GET", "HEAD"}:
            return await static.get_response(path[len("/assets/") :], request.scope)
        if path == "/_trial" and method == "GET":
            return form(bool(guest))
        if path == "/_trial/end" and method == "POST":
            await slot.release(token)
            reply = RedirectResponse(
                "/", 303, headers={**POLICY, "Clear-Site-Data": '"cache", "storage"'}
            )
            reply.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
            return reply
        if path == "/_trial/start" and method == "POST":
            if guest:
                return form(True)
            if (
                request.headers.get("content-type", "").split(";")[0]
                != "application/x-www-form-urlencoded"
            ):
                return form(False, "请使用本站表单。", 415)
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 1024:
                    return form(False, "输入过长。", 413)
                raw.extend(chunk)
            try:
                entries = parse_qs(raw.decode("ascii"), max_num_fields=1, strict_parsing=True)
                values = entries.get("key", [])
                key = values[0].encode("ascii") if len(values) == 1 else b""
            except (UnicodeError, ValueError):
                key = b""
            raw.clear()
            if not (8 <= len(key) <= 256 and all(32 < b < 127 for b in key)):
                return form(False, "请输入有效的 API Key。", 400)
            try:
                sid = await slot.claim(key)
            except Refused:
                return form(False, "DeepSeek 未接受这把密钥。没有创建工作区。", 401)
            except Unavailable:
                return form(False, "席位忙碌或当前无法联系提供方。仍可浏览公共样例。", 503)
            finally:
                del key
            reply = RedirectResponse(
                "/", 303, headers={**POLICY, "Clear-Site-Data": '"cache", "storage"'}
            )
            reply.set_cookie(
                COOKIE, sid, secure=True, httponly=True, samesite="strict", max_age=1800, path="/"
            )
            return reply
        if path.startswith("/_trial"):
            return PlainTextResponse("Not found", 404, headers=POLICY)
        if write and not guest:
            return PlainTextResponse(
                "公开样例只读；如需发送消息请先开始临时试用。", 403, headers=POLICY
            )
        # One worker cannot reach the owner service or the public network. The socket path
        # comes exclusively from a matched server-issued cookie, never from the URL.
        upstream = guest or sample
        if write:
            slot.match(token, touch=True)
        raw_path = request.scope["raw_path"] + (
            b"?" + request.scope["query_string"] if request.scope["query_string"] else b""
        )
        url = httpx.URL(scheme="http", host="localhost", raw_path=raw_path)
        headers = {
            k: v for k, v in request.headers.items() if k in {"content-type", "accept", "range"}
        }
        # A version is useful only if the following write keeps its precondition.
        selection = method in {"GET", "PUT"} and re.fullmatch(
            r"/api/projects/[^/]+/(?:library-access|chat-library-selection/.+)",
            request.scope["path"],
        )
        if selection and method == "PUT" and "if-match" in request.headers:
            headers["if-match"] = ", ".join(request.headers.getlist("if-match"))
        if write:
            headers["origin"] = "http://localhost"
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_BODY:
                return PlainTextResponse("单次请求超过试用大小限制。", 413, headers=POLICY)
            data.extend(chunk)
        client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(upstream)), timeout=45, trust_env=False
        )

        async def finish(resp):
            await resp.aclose()
            await client.aclose()

        try:
            resp = await client.send(
                client.build_request(method, url, headers=headers, content=bytes(data)), stream=True
            )
            allowed = {
                k: v
                for k, v in resp.headers.items()
                if k
                in {
                    "content-type",
                    "content-disposition",
                    "content-range",
                    "accept-ranges",
                    "x-frame-options",
                    "content-security-policy",
                }
            }
            if selection and "etag" in resp.headers:
                allowed["etag"] = resp.headers["etag"]
            return StreamingResponse(
                resp.aiter_bytes(),
                status_code=resp.status_code,
                headers={**POLICY, **allowed},
                background=BackgroundTask(finish, resp),
            )
        except httpx.RequestError:
            await client.aclose()
            return PlainTextResponse("临时工作区暂不可用；返回首页重新进入。", 503, headers=POLICY)

    return Starlette(
        routes=[
            Route("/{rest:path}", handle, methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"])
        ],
        lifespan=lifespan,
    )


def build():
    return make_app(
        origin=os.environ["SHOWCASE_ORIGIN"],
        sample=Path("/run/sample/app.sock"),
        peer=Path("/run/provider/provider.sock"),
        web=Path("/app/public-web"),
        temp=Path("/tmp"),
    )
