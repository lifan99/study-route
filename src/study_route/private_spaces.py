"""Opt-in, local, single-gateway hosting. No public login endpoints or child listeners.

An operator provisions roots and supplies an authenticator. A login session selects
one installed app. Its worker keeps using the same database after HTTP returns.
"""

import asyncio
import hashlib
import html
import os
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass, field, replace
from pathlib import Path

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Mount

from .activities.chat_turn import ChatGateway
from .activities.research import DeepSeekSearch
from .agent.runtime import OpenAICompatibleModel
from .agent.vision import Vision
from .app import create_app
from .db import DATABASE, connect
from .runtime import task_commands
from .runtime.task_budget import Quote
from .source_library import folders
from .turns import runs as study_runs


@dataclass(frozen=True)
class Identity:
    """From the trusted session verifier. session_id changes at each login."""

    subject: str
    session_id: str


def session_tag(identity: Identity) -> str:
    return hashlib.sha256(repr((identity.subject, identity.session_id)).encode()).hexdigest()


@dataclass(frozen=True)
class SummarySearch:
    """A host-supplied proxy and an explicit upper charge per external attempt."""

    provider: DeepSeekSearch = field(repr=False)
    microunits: int

    def __post_init__(self):
        if not isinstance(self.provider, DeepSeekSearch) or self.provider.transport is None:
            raise ValueError("受邀搜索须单独绑定摘要代理")
        if type(self.microunits) is not int or not 0 < self.microunits < 2**63:
            raise ValueError("受邀搜索缺少单次费用上界")


@dataclass(frozen=True)
class Space:
    subject: str
    root: Path
    chat_gateway: ChatGateway | None = None
    chat_quote: Quote | None = None
    pilot_mode: str | None = None
    summary_search: SummarySearch | None = None


def _subject(subject: str):
    if not subject or subject.strip() != subject:
        raise ValueError("请显式指定空间的唯一所有者")


def provision(root: Path, subject: str):
    """Claim only a brand new directory, never the first account to arrive."""
    _subject(subject)
    root.mkdir(mode=0o700)
    _bind(root, subject)


def _bind(root, subject):
    with closing(connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE private_owner(
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            subject TEXT NOT NULL, enabled INTEGER NOT NULL)""")
        db.execute("INSERT INTO private_owner VALUES(1,?,1)", (subject,))


def _enabled(space: Space):
    path = space.root / DATABASE
    if path.resolve() != path.absolute() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("请使用已分配的独立数据目录")
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            owner = db.execute("SELECT subject,enabled FROM private_owner").fetchall()
    except sqlite3.Error as e:
        raise ValueError("私人空间尚未分配或不可读") from e
    if len(owner) != 1 or owner[0][0] != space.subject:
        raise ValueError("私人空间与预先分配的身份不符")
    return owner[0][1] == 1


def _disable(space):
    # This transaction runs under the same SQLite writer as task admission,
    # model dispatch, commit_once and publication. Already sent calls may settle.
    with closing(connect(space.root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if (
            db.execute(
                "UPDATE private_owner SET enabled=0 WHERE subject=?", (space.subject,)
            ).rowcount
            != 1
        ):
            raise ValueError("空间归属已改变")
        db.execute("UPDATE chat_recipients SET enabled=0,revision=revision+1")
        for task in db.execute("""SELECT id FROM agent_tasks WHERE state IN
            ('queued','running','interrupted','waiting_input')""").fetchall():
            task_commands.pause_revoked(db, task)
        # Formal study has a separate legacy worker, outside the chat queue.
        for pid, tid in db.execute("""SELECT project_id,id FROM study_turns
                WHERE engine_version=1 AND state='running'""").fetchall():
            study_runs.cancel(db, pid, tid)


def _instance(space):
    chat = space.chat_gateway or ChatGateway(open_admission=True)
    chat = replace(chat, vision=Vision(space.root, False, None))
    search = space.summary_search
    if search is not None and space.pilot_mode != "deepseek-flash":
        raise ValueError("只能为在线受邀空间绑定摘要代理")
    return create_app(
        space.root,
        model=OpenAICompatibleModel(base_url="", model=""),
        model_label="",
        research_sources={"web": search.provider} if search else {},
        chat_external_microunits=search.microunits if search else None,
        enabled_activities={"chat"},
        runtime_v2=True,
        chat_gateway=chat,
        chat_quote=space.chat_quote,
        allow_chat_web=space.pilot_mode is None or search is not None,
        allow_chat_web_fetch=space.pilot_mode is None,
    )


def _stale(status: int):
    return JSONResponse(
        {"detail": "当前登录已失效，请重新进入私人空间。"},
        status_code=status,
        headers={"X-Study-Session": "stale", "Cache-Control": "no-store"},
    )


class _Router:
    def __init__(self, spaces, authenticate):
        if os.getenv("STUDYROUTE_SHARED_DEMO") == "1" or folders.enabled():
            raise ValueError("请单独运行私人空间，关闭共享演示与本机目录同步")
        self.authenticate = authenticate
        self.spaces = {}
        self.locks = {}
        self.stopping = set()
        enabled = []
        for space in spaces:
            _subject(space.subject)
            root = space.root.resolve()
            if space.subject in self.spaces or any(
                root.is_relative_to(item.root) or item.root.is_relative_to(root)
                for item in self.spaces.values()
            ):
                raise ValueError("空间身份或目录重复")
            if _enabled(space):
                enabled.append(space)
            self.spaces[space.subject] = replace(space, root=root)
            self.locks[space.subject] = asyncio.Lock()
        self.instances = {s.subject: _instance(s) for s in enabled}
        index = (
            Path(
                os.environ.get(
                    "STUDYROUTE_WEB_DIR", Path(__file__).resolve().parents[2] / "web/dist"
                )
            )
            / "index.html"
        )
        self.index = index.read_text(encoding="utf-8") if index.is_file() else None

    @asynccontextmanager
    async def lifespan(self, _):
        async with AsyncExitStack() as stack:
            for app in self.instances.values():
                await stack.enter_async_context(app.router.lifespan_context(app))
            yield

    async def disable(self, subject):
        """Operator control on the owning event loop, never an HTTP command."""
        self.stopping.add(subject)
        async with self.locks[subject]:
            if subject in self.instances:
                await asyncio.to_thread(_disable, self.spaces[subject])
                del self.instances[subject]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        request = HTTPConnection(scope)
        if request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return await _stale(403)(scope, receive, send)
        identity = self.authenticate(request)
        if not isinstance(identity, Identity) or not identity.session_id:
            return await _stale(401)(scope, receive, send)
        name = identity.subject
        if name not in self.instances or name in self.stopping:
            return await _stale(403)(scope, receive, send)
        # The tab marker can reject an old page. It can never choose a space.
        tag = session_tag(identity)
        tags = request.headers.getlist("x-study-session")
        dest = request.headers.get("sec-fetch-dest")
        requires_tag = scope["method"] not in ("GET", "HEAD") or (
            dest == "empty"
            and request.headers.get("sec-fetch-mode") != "navigate"
            and request.url.path.startswith("/api/")
        )
        if (tags or requires_tag) and tags != [tag]:
            return await _stale(409)(scope, receive, send)

        async def no_cache(event):
            if event["type"] == "http.response.start":
                headers = MutableHeaders(scope=event)
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "SAMEORIGIN"
            await send(event)

        # A heartbeat must not time out behind an upload, OCR or download.
        path = request.url.path
        if path == "/_space/session":
            return await Response(status_code=204, headers={"X-Study-Session": tag})(
                scope, receive, no_cache
            )
        async with self.locks[name]:
            app = self.instances.get(name)
            if app is None or name in self.stopping:
                return await _stale(403)(scope, receive, send)
            if self.authenticate(request) != identity:
                return await _stale(401)(scope, receive, send)
            # A browser opening a source in its own tab needs the same logout
            # guard as the workbench. The nested frame requests the actual
            # document with its own fresh session check. Downloads stay native.
            page = path in ("/", "/index.html") or (dest == "document" and path.startswith("/api/"))
            if self.index is not None and page and scope["method"] == "GET":
                meta = f'<meta name="study-route-session" content="{tag}">'
                if mode := self.spaces[name].pilot_mode:
                    meta += (
                        f'<meta name="study-route-pilot" content="{html.escape(mode)}" '
                        f'data-account="{html.escape(name)}">'
                    )
                return await HTMLResponse(self.index.replace("<head>", "<head>" + meta, 1))(
                    scope, receive, no_cache
                )
            headers = [
                (key, value)
                for key, value in scope["headers"]
                if key.lower() not in (b"cookie", b"authorization", b"x-study-session")
            ]
            await app(dict(scope, headers=headers), receive, no_cache)


def create_private_app(
    spaces: Iterable[Space], authenticate: Callable[[HTTPConnection], Identity | None]
):
    """Bind explicit principals to local apps. The host supplies login verification."""
    router = _Router(spaces, authenticate)
    app = Starlette(routes=[Mount("/", app=router)], lifespan=router.lifespan)
    app.disable = router.disable
    return app
