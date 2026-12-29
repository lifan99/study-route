"""Local study workbench: HTTP transport, project scope and application composition."""

import json
import os
import sys
import time
from contextlib import asynccontextmanager, closing, nullcontext, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Annotated, Literal

if TYPE_CHECKING:
    from study_route.activities.chat_turn import ChatGateway
    from study_route.activities.web_fetch import PublicTransport
    from study_route.runtime.task_budget import Quote


from fastapi import (
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pypdf import PdfReader

from study_route.activities import (
    chat_context,
    chat_settings,
    chat_visibility,
    jobs,
    learning_handoff,
    lessons,
    margins,
    media,
    organizer,
    paths,
    quiz,
    reading,
    research,
    tool_scope,
)
from study_route.activities.runtime_bridge import ActivityProjection
from study_route.activities.turn_tools import TurnGateway
from study_route.agent import vision
from study_route.agent.runtime import ModelUnavailable, TutorModel, configured_model
from study_route.api import schemas
from study_route.api.activity_views import activity_routes
from study_route.api.chat_settings import chat_settings_routes, recipient_routes, vision_routes
from study_route.api.file_views import file_routes
from study_route.api.material_views import link_issue, material_routes, source_reader
from study_route.api.organizer_views import organizer_routes
from study_route.api.path_views import learning_routes
from study_route.api.pdf_preview import read_page, region_pdf
from study_route.api.quiz_views import quiz_routes
from study_route.api.reading_views import reading_routes
from study_route.api.source_library_views import source_library_routes
from study_route.api.study_runs import public_turn, study_routes
from study_route.api.turn_views import turn_routes
from study_route.db import connect, default_data_dir
from study_route.legacy_names import LEGACY_ENV_PREFIX
from study_route.materials import editions as library_editions
from study_route.materials import library, ocr
from study_route.runtime import bridge, contracts, gateway, worker
from study_route.runtime import store as runtime_store
from study_route.runtime.service import TurnService
from study_route.source_library import catalog as library_catalog
from study_route.source_library import folders, management
from study_route.source_library import selection as library_selection
from study_route.tools import ToolDefinition
from study_route.tools.searches import chat_tool_catalog
from study_route.tracing.console import TraceConsole
from study_route.tracing.store import TraceStore
from study_route.turns import native as study_native
from study_route.turns import projection as study_projection
from study_route.turns import questions, service
from study_route.workspace_files import store as file_store
from study_route.workspace_files import writes as file_writes

MAX_MATERIAL_BYTES = 24 * 1024 * 1024


class ProjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=160)
    goal: str = Field(min_length=1, max_length=1500)


class ObjectiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    goal: str = Field(min_length=1, max_length=1500)


class ReviewDisclosure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_turn_id: str = Field(min_length=1, max_length=128)
    in_reply_to: str | None = Field(max_length=128)
    delivery: Literal["uncertain", "delivered"]


class ChatHandoffRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=128)


class QuestionRequest(BaseModel):
    handoff: ChatHandoffRef | None = None
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    path_id: str | None = Field(default=None, min_length=1, max_length=128)
    question_id: str | None = Field(default=None, min_length=1, max_length=128)
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=128, pattern=r"\S")
    objective_id: str = Field(min_length=1, max_length=128)
    in_reply_to: str | None = Field(max_length=128)


def create_app(
    data_dir: Path | None = None,
    model: TutorModel | None = None,
    *,
    enabled_activities: set[str] | None = None,
    research_sources: dict[str, research.Provider] | None = None,
    voice_renderer=media.synthesize,
    runtime_v2: bool = False,
    study_v2: bool = False,
    study_installed: bool = True,
    study_permits=None,
    runtime_capabilities: dict[str, contracts.Capability] | None = None,
    runtime_lease_seconds: float = 180,
    activity_capabilities=None,
    activity_admissions: frozenset[str] = frozenset(),
    paused_activities: frozenset[str] = frozenset(),
    solve_v2: bool = False,
    research_v2: bool = False,
    book_v2: bool = False,
    activity_permits=None,
    turn_gateway: TurnGateway | None = None,
    chat_gateway: "ChatGateway | None" = None,
    chat_quote: "Quote | None" = None,
    chat_web_transport: "PublicTransport | None" = None,
    allow_chat_web: bool = True,
    allow_chat_web_fetch: bool = True,
    chat_external_microunits: int | None = None,
    chat_tool_definitions: tuple[ToolDefinition, ...] = (),
    local_trace: TraceConsole | None = None,
    trace_console: bool = False,
    model_label: str | None = None,
) -> FastAPI:
    if any(name.startswith(LEGACY_ENV_PREFIX) for name in os.environ):
        raise ValueError("请将旧版环境变量的前缀改为 STUDYROUTE_ 并移除旧变量后再启动。")
    demo = os.getenv("STUDYROUTE_SHARED_DEMO") == "1"
    sample = TemporaryDirectory(prefix="study-route-sample-") if demo else None
    root = Path(sample.name) if sample else (data_dir or default_data_dir()).resolve()
    root.mkdir(exist_ok=True, parents=True)
    open_db = partial(connect, root)
    with closing(open_db()) as db, db:
        fields = {r[1] for r in db.execute("PRAGMA table_info(materials)")}
        if fields and "library_id" not in fields:
            raise ValueError("检测到旧版资料，请选择新数据目录，原目录未改动。")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        library.init_db(db)
        service.init_db(db)
        home = library_catalog.bootstrap(db)
        file_store.migrate(db)
        file_writes.migrate(db)
        if demo:
            db.execute("UPDATE projects SET title='共享样例（只读）' WHERE id=?", (home,))
        library_editions.recover_candidates(db, root)
        management.retry_cleanup(db, root)
        quiz.init_db(db)
        jobs.init_db(db)
        reading.init_db(db)
        organizer.init_db(db)
        bridge.migrate(db)
        runtime_store.migrate(db)
        file_writes.reconcile(db, root)
        chat_context.migrate(db)
        chat_settings.migrate(db)
        if demo:
            from study_route.shared_sample import populate

            populate(db, root, home)
        has_native = db.execute("SELECT 1 FROM study_execution LIMIT 1").fetchone() is not None
        has_v2 = db.execute("SELECT 1 FROM runtime_turns LIMIT 1").fetchone() is not None
    sources = research.configured_sources() if research_sources is None else research_sources
    web_provider = sources.get("web")
    capabilities: dict[str, contracts.Capability | gateway.GatewayCapability] = dict(
        runtime_capabilities or {}
    )
    if turn_gateway is not None:
        if "gateway_acceptance" in capabilities:
            raise ValueError("验收能力已注册，不能同时安装两个实现")
        capabilities["gateway_acceptance"] = gateway.GatewayCapability(turn_gateway)
    if capabilities.keys() & jobs.TOOLS.keys():
        raise ValueError("本批只能显式注册独立能力，已有活动仍由原引擎执行")
    from study_route.runtime.native import ActivityCapability

    activities = dict(activity_capabilities or {})
    if any(not isinstance(cap, ActivityCapability) for cap in activities.values()):
        raise ValueError("活动执行实现须声明产物与兼容接入")
    if activities.keys() & (capabilities.keys() | {"chat", "study"}):
        raise ValueError("同一能力不能安装两个执行实现")
    if paused_activities & activity_admissions:
        raise ValueError("同一活动不能同时接单和排空")
    if activity_admissions - activities.keys():
        raise ValueError("开放的活动缺少兼容实现")
    capabilities.update(activities)
    configured = os.environ.get("STUDYROUTE_ACTIVITIES")
    enabled = enabled_activities
    if enabled is None:
        enabled = (
            set(jobs.TOOLS)
            if configured is None
            else {name.strip() for name in configured.split(",") if name.strip()}
        )
    if enabled - jobs.TOOLS.keys():
        raise ValueError("工作区配置了未知的活动名称")
    from study_route.activities.chat_turn import ChatGateway, workflow
    from study_route.agent.chat_model import ChatModelGateway

    chat_accepting = runtime_v2 or chat_gateway is None or chat_gateway.open_admission
    if chat_gateway is None:
        chat_gateway = ChatGateway(model=ChatModelGateway(), open_admission=True)
    elif chat_gateway.model is None:
        chat_gateway = replace(chat_gateway, model=ChatModelGateway())
    chat_gateway = replace(
        chat_gateway,
        vision=vision.Vision(root, False, None)
        if demo
        else chat_gateway.vision or vision.configured(root),
        web_provider=web_provider,
        web_accepting=allow_chat_web and chat_accepting and "chat" in enabled,
        shared_demo=demo,
    )
    if chat_gateway.tool_catalog is None:
        catalog = chat_tool_catalog(
            chat_gateway,
            web_provider,
            tuple(chat_tool_definitions),
            web_transport=chat_web_transport,
            allow_fetch=allow_chat_web_fetch,
        )
        chat_gateway = replace(chat_gateway, tool_catalog=catalog)
    elif chat_tool_definitions:
        raise ValueError("工具目录已经装配，不能二次派生")
    if not allow_chat_web_fetch and chat_gateway.tool_catalog.get("web_fetch"):
        raise ValueError("当前实例不允许装配网页正文读取工具")
    if chat_accepting:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tool_scope.observe(db, chat_gateway)
            library_selection.observe_model_policy(
                db,
                chat_gateway.library_policy,
                previous_routes=chat_gateway.history_routes,
            )
    if chat_accepting:
        tool_scope.discard_revoked_waits(open_db, chat_gateway)
    chat = gateway.GatewayCapability(
        chat_gateway,
        version=2,
        workflow=workflow,
        guard=chat_gateway.guard,
        quote=chat_quote,
        external_microunits=chat_external_microunits,
        publish_evidence=chat_gateway.publish_evidence,
    )
    capabilities["chat"] = chat
    chat_version = chat.version
    tutor = model if model is not None else configured_model()
    from study_route.activities.book_native import BookActivity
    from study_route.activities.durable import SolveActivity
    from study_route.activities.research_native import ResearchActivity

    for factory, accepting in (
        (SolveActivity, solve_v2),
        (ResearchActivity, research_v2),
        (BookActivity, book_v2),
    ):
        name = factory.name
        if name not in activities:
            capabilities[name] = factory(
                tutor, enabled, sources, activity_permits or (lambda *_: False)
            )
        if accepting:
            if name in paused_activities:
                raise ValueError("同一活动不能同时接单和排空")
            activity_admissions = activity_admissions | {name}
    study = study_native.StudyCapability(tutor, study_permits or (lambda pid, editions: False))
    if "study" in capabilities:
        raise ValueError("正式学习只允许通过教学执行入口注册")
    if study_installed:
        capabilities["study"] = study
    runtime = TurnService(
        open_db,
        ActivityProjection(web_route=chat_gateway.web_route, chat_gateway=chat_gateway),
        capabilities,
        accepting=runtime_v2,
        activity_admissions=frozenset(activity_admissions - (jobs.TOOLS.keys() - enabled)),
        paused_activities=paused_activities,
        native_publishers={"study": study_projection.publish},
        lease_seconds=runtime_lease_seconds,
        after_stop=file_writes.after_stop,
        public_readers={
            "chat": partial(
                chat_visibility.runtime_visibility,
                chat_gateway=chat_gateway,
                gateway_version=chat_version,
            )
        },
    )

    runtime.chat_accepting = chat_accepting

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if sample:
            with sample:
                yield
            return
        # Only the local app factory owns a personal trace store. Embedded
        # workspaces (including evaluations) must inject their own isolated store.
        trace = local_trace
        if trace is None and data_dir is None:
            try:
                trace = TraceConsole(TraceStore(root))
            except Exception:
                if trace_console:
                    with suppress(OSError, ValueError):
                        print("本机追踪初始化失败，聊天仍可使用。", file=sys.stderr)
        tracing = trace.running(runtime, trace_console) if trace else nullcontext()
        with tracing, worker.running(runtime):
            yield

    app = FastAPI(
        title="StudyRoute",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        responses={status: {"model": schemas.ApiError} for status in (403, 422)},
    )

    exposed = runtime_v2 or has_v2 or bool(runtime.activity_admissions)
    app.include_router(turn_routes(open_db, runtime), include_in_schema=exposed)
    view_owner = source_reader(runtime)
    app.include_router(material_routes(open_db, root, view_owner))
    app.include_router(quiz_routes(open_db, tutor))
    runtime.closed_capabilities = frozenset({"chat"} - enabled)
    app.include_router(
        activity_routes(
            open_db,
            tutor,
            enabled,
            sources,
            voice_renderer,
            runtime,
        )
    )
    can_browse = bool(
        allow_chat_web
        and runtime.chat_accepting
        and chat_gateway.model.enabled
        and (chat_gateway.all_model_projects or chat_gateway.allowed_projects)
        and "chat" in enabled
        and not demo
    )
    app.include_router(
        chat_settings_routes(
            open_db,
            configured=web_provider is not None,
            available=web_provider is not None and can_browse,
            fetch=can_browse and chat_gateway.web_fetch_available,
        )
    )
    app.include_router(recipient_routes(open_db, chat_gateway, priced=chat_quote is not None))
    app.include_router(file_routes(open_db))
    app.include_router(organizer_routes(open_db))
    app.include_router(reading_routes(open_db, tutor, enabled, root, runtime))
    app.include_router(learning_routes(open_db, tutor))

    @app.middleware("http")
    async def local_workspace(request: Request, call_next):
        # Browsers can target loopback from other sites. Only our own page may change it.
        if request.url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return JSONResponse({"detail": "请从本机地址打开 StudyRoute"}, status_code=403)
        if demo and (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            or "folders" in request.url.path.split("/")
        ):
            return JSONResponse({"detail": "共享样例只读"}, status_code=403)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            same_origin = f"{request.url.scheme}://{request.url.netloc}"
            if request.headers.get("sec-fetch-site") == "cross-site" or (
                origin is not None and origin != same_origin
            ):
                return JSONResponse({"detail": "此请求来自其他网页"}, status_code=403)
        response = await call_next(request)
        if (
            chat_accepting
            and request.method in {"PUT", "PATCH", "DELETE"}
            and 200 <= response.status_code < 300
        ):
            # Shared preferences can affect another project's active wait.
            project = (
                None
                if "memories" in request.url.path.split("/")
                else request.path_params.get("project_id")
            )
            await run_in_threadpool(
                tool_scope.discard_revoked_waits, open_db, chat_gateway, project
            )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse({"detail": "请检查提交内容的字段、长度与格式"}, status_code=422)

    @app.exception_handler(library.SourceChanged)
    async def stale_source(request: Request, exc: library.SourceChanged):
        if "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(
                '<!doctype html><meta charset="utf-8"><title>来源已更新</title>'
                "<h1>来源已更新</h1><p>请在资料库打开当前文件，或用当前资料重新提问。</p>",
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(KeyError)
    @app.exception_handler(FileNotFoundError)
    async def not_found(request, exc):
        if "/versions/" in request.url.path and "text/html" in request.headers.get("accept", ""):
            return HTMLResponse(
                '<!doctype html><meta charset="utf-8"><h1>原版本已不可用</h1>', status_code=404
            )
        return JSONResponse({"detail": "当前项目中找不到这份记录或材料"}, status_code=404)

    @app.exception_handler(contracts.Conflict)
    @app.exception_handler(service.SubmissionConflict)
    @app.exception_handler(service.TurnBusy)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ModelUnavailable)
    async def unavailable(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.exception_handler(contracts.Denied)
    @app.exception_handler(jobs.Denied)
    async def disabled_activity(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(PermissionError)
    async def denied_folder(request, exc):
        return JSONResponse({"detail": "不允许访问该本机目录"}, status_code=403)

    @app.exception_handler(ValidationError)
    async def invalid_model_fields(request, exc):
        return JSONResponse({"detail": "生成内容的字段未通过核对，可重试。"}, status_code=422)

    @app.exception_handler(ValueError)
    async def invalid_input(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.get("/api/status", response_model=schemas.ModelStatus)
    def status():
        if demo:
            return {
                "shared_demo": True,
                "local_folders_enabled": False,
                "model_configured": False,
                "chat_model_configured": False,
                "model": "",
                "message": "共享样例，只读",
            }
        return {
            "local_folders_enabled": folders.enabled(),
            "model_configured": getattr(tutor, "configured", True),
            "chat_model_configured": bool(chat_gateway.model and chat_gateway.model.enabled),
            "model": os.environ.get("STUDYROUTE_MODEL", "") if model_label is None else model_label,
            "message": getattr(tutor, "status", ""),
        }

    @app.get("/api/projects/{project_id}/operations")
    def operations(project_id: str):
        from study_route.agent.routing import RoutedModel
        from study_route.version import audit

        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            service.get_project(db, project_id)
            totals = {}
            states = dict(
                db.execute(
                    "SELECT state,count(*) FROM study_turns WHERE project_id=? GROUP BY state",
                    (project_id,),
                )
            )
            receipts = db.execute(
                """SELECT u.counts FROM study_run_usage u JOIN study_turns t ON t.id=u.turn_id
                   WHERE t.project_id=?
                   UNION ALL
                   SELECT json_extract(t.result,'$.usage') FROM study_turns t
                   WHERE t.project_id=? AND t.engine_version=1 AND NOT EXISTS
                     (SELECT 1 FROM study_run_usage u WHERE u.turn_id=t.id)
                   UNION ALL
                   SELECT c.usage FROM runtime_calls c JOIN study_turns t ON t.id=c.turn_id
                   WHERE t.project_id=? AND t.engine_version=2""",
                (project_id, project_id, project_id),
            )
            for (counts,) in receipts:
                for key, n in json.loads(counts or "{}").items():
                    if (
                        key in {"prompt_tokens", "completion_tokens", "total_tokens"}
                        and type(n) is int
                        and n >= 0
                    ):
                        totals[key] = totals.get(key, 0) + n
            modules = sorted(enabled)
            routes = tutor.config.tasks if isinstance(tutor, RoutedModel) else {}
            return {
                "usage": totals,
                "scope": "study_turns",
                "turns": states,
                "modules": modules,
                "routes": routes,
                "configured": getattr(tutor, "configured", True),
                "version": audit(
                    Path(__file__).parent,
                    Path(
                        os.environ.get(
                            "STUDYROUTE_WEB_DIR", Path(__file__).resolve().parents[2] / "web/dist"
                        )
                    ),
                ),
            }

    @app.get("/api/projects", response_model=list[schemas.Project])
    def projects():
        with closing(open_db()) as db:
            return service.list_projects(db)

    @app.post("/api/projects", status_code=201, response_model=schemas.Project)
    def create_project(body: ProjectRequest):
        with closing(open_db()) as db, db:
            project = service.create_project(db, body.title, body.goal)
            if chat_accepting:
                tool_scope.bind_project(db, project["id"], chat_gateway)
            return project

    @app.get(
        "/api/projects/{project_id}",
        response_model=schemas.Snapshot,
        responses={404: {"model": schemas.ApiError}},
    )
    def snapshot(project_id: str, objective_id: str | None = None):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            state = service.snapshot(db, project_id, objective_id)
        state["turns"] = [public_turn(t) for t in state["turns"]]
        return state

    @app.get("/api/projects/{project_id}/objectives", response_model=list[schemas.Objective])
    def objectives(project_id: str):
        with closing(open_db()) as db:
            service.get_project(db, project_id)
            return questions.list_objectives(db, project_id)

    @app.post(
        "/api/projects/{project_id}/objectives", status_code=201, response_model=schemas.Objective
    )
    def create_objective(project_id: str, body: ObjectiveRequest):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return questions.add_objective(db, service.get_project(db, project_id), body.goal)

    @app.post(
        "/api/projects/{project_id}/questions",
        response_model=schemas.QuestionCard,
        responses={404: {"model": schemas.ApiError}, 409: {"model": schemas.ApiError}},
    )
    def issue_question(project_id: str, body: QuestionRequest):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT * FROM study_issue_requests WHERE project_id=? AND request_id=?",
                (project_id, body.request_id),
            ).fetchone()
            if body.handoff and not prior:
                ref = body.handoff
                target = learning_handoff.resolve(
                    db, project_id, ref.chat, ref.message, body.path_id
                )
                if (
                    target["mode"] != "new"
                    or target["session_id"] != body.session_id
                    or target["objective_id"] != body.objective_id
                    or target["question_id"] != body.question_id
                    or target["parent_id"] != body.in_reply_to
                    or not runtime.saved_visibility(db, project_id, ref.message, []).answer_visible
                ):
                    raise questions.SubmissionConflict("学习目标已变化，请重新选择。")
            card = questions.issue(
                db,
                service.get_project(db, project_id),
                body.request_id,
                body.objective_id,
                body.in_reply_to,
                body.question_id,
            )
            if prior:
                saved = db.execute(
                    "SELECT session_id,path_id FROM issue_context WHERE project_id=? AND request_id=?",
                    (project_id, body.request_id),
                ).fetchone()
                if (tuple(saved) if saved else (None, None)) != (body.session_id, body.path_id):
                    raise questions.SubmissionConflict("同一发题编号的会话或路径已改变")
            else:
                if body.path_id:
                    paths.require_goal(db, project_id, body.path_id, body.objective_id)
                if body.session_id or body.path_id:
                    db.execute(
                        "INSERT INTO issue_context VALUES(?,?,?,?,?,(SELECT coalesce(max(seq),0) FROM study_turns))",
                        (project_id, body.request_id, body.session_id, body.path_id, time.time()),
                    )
                lessons.bind_display(
                    db, project_id, body.objective_id, body.session_id, card["question_id"]
                )
            return card

    @app.get(
        "/api/projects/{project_id}/materials",
        response_model=list[schemas.Material],
        responses={404: {"model": schemas.ApiError}},
    )
    def materials(project_id: str):
        with closing(open_db()) as db:
            service.get_project(db, project_id)
            return library.list_materials(db, project_id)

    def upload_material(db, pid, name, raw, protect_name, replace_version):
        service.get_project(db, pid)

        def check_version(conn, version):
            old = conn.execute(
                "SELECT version FROM materials WHERE project_id=? AND name=?", (pid, name.strip())
            ).fetchone()
            if replace_version is not None and (old is None or old[0] != replace_version):
                raise contracts.Conflict("文件版次已改变，请刷新后再替换")
            if protect_name and old and old[0] != version and replace_version is None:
                raise contracts.Conflict(
                    "同名文件内容不同。请选择加入已有文件、确认替换版次或换名上传"
                )

        def published(conn, project, mid, version):
            margins.update_edition(conn, project, mid, version)

        return library.ingest(
            db, root, pid, name, raw, before_publish=check_version, after_publish=published
        )

    app.include_router(vision_routes(open_db, chat_gateway.vision))
    app.include_router(source_library_routes(open_db, root, MAX_MATERIAL_BYTES))

    @app.post(
        "/api/projects/{project_id}/materials",
        status_code=201,
        response_model=schemas.Material,
        responses={404: {"model": schemas.ApiError}, 413: {"model": schemas.ApiError}},
    )
    def upload(
        request: Request,
        project_id: str,
        file: Annotated[UploadFile, File()],
        protect_name: bool = False,
        replace_version: str | None = None,
    ):
        if "library_id" in request.query_params:
            raise HTTPException(422, "请从资料库上传文件")
        raw = file.file.read(MAX_MATERIAL_BYTES + 1)
        if len(raw) > MAX_MATERIAL_BYTES:
            raise HTTPException(413, "每份材料最大为 24 MiB")
        with closing(open_db()) as db, db:
            return upload_material(
                db, project_id, file.filename or "", raw, protect_name, replace_version
            )

    edition = "/api/projects/{project_id}/materials/{material_id}/versions/{version}"

    @app.get(
        edition + "/pdf",
        response_class=FileResponse,
        responses={
            200: {
                "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}
            },
            404: {"model": schemas.ApiError},
        },
    )
    def preview(
        project_id: str,
        material_id: str,
        version: str,
        turn_id: str | None = None,
        page: int | None = None,
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project_id = view_owner(
                db, project_id, material_id, version, turn_id, page=(page or 0) if turn_id else None
            )
            path = library.resolve_pdf(db, root, project_id, material_id, version)
        return FileResponse(path, media_type="application/pdf", content_disposition_type="inline")

    @app.get(
        edition + "/quality",
        response_model=schemas.QualityReport,
        responses={404: {"model": schemas.ApiError}},
    )
    def quality(
        project_id: str,
        material_id: str,
        version: str,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        turn_id: str | None = None,
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project_id = view_owner(db, project_id, material_id, version, turn_id)
            issues = library.page_issues(db, project_id, material_id, version)
        return {
            "issues": [link_issue(i) for i in issues[offset : offset + limit]],
            "total": len(issues),
        }

    @app.get(
        edition + "/pages/{page}/region",
        response_class=Response,
        responses={
            200: {
                "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}
            },
            404: {"model": schemas.ApiError},
        },
    )
    def region(
        project_id: str,
        material_id: str,
        version: str,
        page: Annotated[int, PathParam(ge=1)],
        left: schemas.Unit,
        top: schemas.Unit,
        right: schemas.Unit,
        bottom: schemas.Unit,
        turn_id: str | None = None,
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project_id = view_owner(
                db, project_id, material_id, version, turn_id, page=(page or 0) if turn_id else None
            )
            path = library.resolve_pdf(db, root, project_id, material_id, version)
        box = schemas.ordered_box((left, top, right, bottom))
        return Response(
            region_pdf(path, page, box),
            media_type="application/pdf",
            headers={"Content-Disposition": "inline"},
        )

    @app.post(
        edition + "/pages/{page}/ocr",
        response_model=schemas.OcrPreview,
        responses={
            404: {"model": schemas.ApiError},
            503: {"model": schemas.ApiError},
        },
    )
    def ocr_preview(
        project_id: str,
        material_id: str,
        version: str,
        page: Annotated[int, PathParam(ge=1)],
        left: schemas.Unit | None = None,
        top: schemas.Unit | None = None,
        right: schemas.Unit | None = None,
        bottom: schemas.Unit | None = None,
        turn_id: str | None = None,
    ):
        with closing(open_db()) as db, db:
            db.execute("BEGIN")
            project_id = view_owner(
                db, project_id, material_id, version, turn_id, page=(page or 0) if turn_id else None
            )
            path = library.resolve_pdf(db, root, project_id, material_id, version)
        if left is None and top is None and right is None and bottom is None:
            box = None
        elif left is not None and top is not None and right is not None and bottom is not None:
            box = schemas.ordered_box((left, top, right, bottom))
        else:
            raise ValueError("请指定完整的识别区域，或选择整页。")
        with path.open("rb") as original:
            read_page(PdfReader(original), page)
        try:
            return {"text": ocr.recognize_region(path, page, box)}
        except ocr.OcrUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc

    app.include_router(study_routes(open_db, tutor, runtime, study, study_v2, has_native))

    @app.post(
        "/api/projects/{project_id}/turns/{turn_id}/receipt",
        status_code=204,
        response_class=Response,
        responses={404: {"model": schemas.ApiError}},
    )
    def acknowledge(project_id: str, turn_id: str):
        with closing(open_db()) as db, db:
            service.acknowledge(db, project_id, turn_id)
        return Response(status_code=204)

    @app.post("/api/projects/{project_id}/reviews", status_code=204, response_class=Response)
    def review_hint(project_id: str, body: ReviewDisclosure):
        with closing(open_db()) as db, db:
            service.record_review(
                db, project_id, body.source_turn_id, body.in_reply_to, body.delivery
            )
        return Response(status_code=204)

    web_dir = Path(
        os.environ.get("STUDYROUTE_WEB_DIR", Path(__file__).resolve().parents[2] / "web/dist")
    )
    if (web_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="workbench")
    else:

        @app.get("/", include_in_schema=False)
        def frontend_pending():
            return JSONResponse(
                {"detail": "先在 web 目录运行 npm ci 和 npm run build，再重启 StudyRoute。"},
                status_code=503,
            )

    return app


def main() -> None:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="启动 StudyRoute 本机学习工作台")
    parser.add_argument("--study-v2", action="store_true", help="为新正式作答启用共享执行服务")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--trace-console", action="store_true", help="允许本机交互终端选择聊天会话并复盘"
    )
    parser.add_argument("--chat-v2-project", action="append", default=[], metavar="PROJECT_ID")
    parser.add_argument(
        "--chat-v2-material", action="append", default=[], metavar="PROJECT_ID:MATERIAL_ID"
    )
    parser.add_argument(
        "--study-model-material",
        action="append",
        default=[],
        metavar="PROJECT_ID:MATERIAL_ID",
        help="允许教学模型使用此项目的指定材料，可重复",
    )
    parser.add_argument("--book-v2", action="store_true", help="为新教材启用共享执行")
    parser.add_argument("--research-v2", action="store_true", help="为新研究启用共享执行")
    parser.add_argument("--solve-v2", action="store_true", help="为新解题启用共享执行")
    parser.add_argument(
        "--activity-model-project", action="append", default=[], metavar="ACTIVITY:PROJECT_ID"
    )
    parser.add_argument(
        "--activity-model-material",
        action="append",
        default=[],
        metavar="ACTIVITY:PROJECT_ID:MATERIAL_ID",
    )
    parser.add_argument(
        "--activity-model-attachment",
        action="append",
        default=[],
        metavar="ACTIVITY:PROJECT_ID:ATTACHMENT_ID",
    )
    parser.add_argument(
        "--chat-model-all-projects",
        action="store_true",
        help="明确允许所有项目（含新项目）发送聊天提问。资料仍须单独授权",
    )
    parser.add_argument(
        "--chat-private-input-project",
        action="append",
        default=[],
        metavar="PROJECT_ID",
        help="允许此项目将本轮明确选择的临时附件或导入对话交给聊天模型",
    )
    args = parser.parse_args()

    def parse_grants(entries, size):
        tuples = [tuple(entry.split(":")) for entry in entries]
        if any(len(item) != size or not all(item) for item in tuples):
            parser.error("活动外发授权的能力、项目或来源编号不完整")
        return set(tuples)

    activity_projects = parse_grants(args.activity_model_project, 2)
    materials = parse_grants(args.activity_model_material, 3)
    attachments = parse_grants(args.activity_model_attachment, 3)

    def activity_permits(name, pid, req, editions):
        return (
            (name, pid) in activity_projects
            and all((name, pid, mid) in materials for mid in editions)
            and all((name, pid, aid) in attachments for aid in req.attachment_ids)
        )

    study_grants = {}
    for grant in args.study_model_material:
        project, sep, material = grant.partition(":")
        if not project or not sep or not material or ":" in material:
            parser.error("--study-model-material 需要项目编号:材料编号")
        study_grants.setdefault(project, set()).add(material)
    from study_route.activities.chat_turn import ChatGateway
    from study_route.agent.chat_model import ChatModelGateway

    projects = frozenset(args.chat_v2_project)
    grants: dict[str, set[str]] = {}
    for grant in args.chat_v2_material:
        pid, sep, mid = grant.partition(":")
        if (
            not pid
            or not sep
            or not mid
            or ":" in mid
            or (pid not in projects and not args.chat_model_all_projects)
        ):
            parser.error("--chat-v2-material 需要已授权的项目编号:资料编号")
        grants.setdefault(pid, set()).add(mid)
    private = frozenset(args.chat_private_input_project)
    if not args.chat_model_all_projects and not private <= projects:
        parser.error("临时来源的项目须先开放聊天模型")
    # A dedicated chat endpoint never inherits another endpoint's credentials.
    dedicated = any(
        os.getenv(k)
        for k in (
            "STUDYROUTE_CHAT_MODEL_BASE_URL",
            "STUDYROUTE_CHAT_MODEL_API_KEY",
            "STUDYROUTE_CHAT_MODEL",
        )
    )
    prefix = (
        "STUDYROUTE_CHAT_MODEL"
        if dedicated or not os.getenv("STUDYROUTE_MODEL_BASE_URL")
        else "STUDYROUTE_MODEL"
    )
    chat_base = os.getenv(prefix + "_BASE_URL", "https://api.deepseek.com/v1").strip()
    chat_key = os.getenv(prefix + "_API_KEY", "").strip()
    from study_route.agent.model import endpoint_identity, provider_reasoning_efforts

    identity = endpoint_identity(chat_base)
    chat_name = os.getenv(prefix, "deepseek-flash").strip()
    model_enabled = bool(
        chat_name
        and identity
        and (
            identity[1] != "api.deepseek.com"
            or (chat_key and provider_reasoning_efforts(chat_base, chat_name))
        )
    )
    chat_gateway = ChatGateway(
        model=ChatModelGateway(
            enabled=model_enabled,
            base_url=chat_base,
            model=chat_name,
            api_key=chat_key,
        ),
        open_admission=True,
        all_model_projects=args.chat_model_all_projects,
        allowed_projects=projects,
        private_input_projects=private,
        model_materials={pid: frozenset(mids) for pid, mids in grants.items()},
    )
    uvicorn.run(
        create_app(
            runtime_v2=bool(projects or args.chat_model_all_projects),
            chat_gateway=chat_gateway,
            study_v2=args.study_v2,
            trace_console=args.trace_console,
            solve_v2=args.solve_v2,
            research_v2=args.research_v2,
            book_v2=args.book_v2,
            activity_permits=activity_permits,
            study_permits=lambda pid, editions: (
                pid in study_grants and editions.keys() <= study_grants[pid]
            ),
        ),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
    )
