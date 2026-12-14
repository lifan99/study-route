"""HTTP access to the local ordinary-chat settings, isolated from other settings schemas."""

from contextlib import closing
from dataclasses import asdict

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from study_route.activities import chat_settings
from study_route.api.schemas import ApiError
from study_route.runtime.contracts import Conflict, Denied


class LegacyChatWebSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    web_search_enabled: bool
    revision: int = Field(ge=0)


class ChatWebSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    web_mode: chat_settings.WebMode
    revision: int = Field(ge=0)


class ChatWebSettings(BaseModel):
    revision: int
    web_mode: chat_settings.WebMode
    web_search_enabled: bool
    web_search_configured: bool
    web_search_available: bool
    web_fetch_available: bool


def chat_settings_routes(
    open_db, *, configured: bool, available: bool, general: bool, fetch: bool
) -> APIRouter:
    router = APIRouter(prefix="/api/chat-settings")

    def view(grant: chat_settings.WebGrant) -> ChatWebSettings:
        return ChatWebSettings(
            web_mode=grant.mode,
            web_search_enabled=grant.mode != "off",
            revision=grant.revision,
            web_search_configured=configured,
            web_search_available=available,
            web_fetch_available=fetch,
        )

    @router.get("", response_model=ChatWebSettings)
    def get() -> ChatWebSettings:
        with closing(open_db()) as db:
            return view(chat_settings.web_grant(db))

    @router.put("", response_model=ChatWebSettings, responses={409: {"model": ApiError}})
    def put(request: ChatWebSettingsUpdate | LegacyChatWebSettingsUpdate) -> ChatWebSettings:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = chat_settings.web_grant(db)
            if request.revision != current.revision:
                raise Conflict("聊天设置已改变，请刷新后再试")
            # Old clients can only opt in to summaries, never to reading pages.
            mode = (
                request.web_mode
                if isinstance(request, ChatWebSettingsUpdate)
                else "summary"
                if request.web_search_enabled
                else "off"
            )
            if current.mode == mode:
                return view(current)
            if (
                mode == "summary"
                and not available
                or mode == "public"
                and not (general and (available or fetch))
            ):
                raise Denied("当前工作区未开放此项联网权限")
            db.execute(
                "UPDATE chat_web_settings SET enabled=?, public=?, revision=revision+1 WHERE singleton=1",
                (mode != "off", mode == "public"),
            )
            return view(chat_settings.web_grant(db))

    return router


class VisionChoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    enabled: bool
    revision: str


def vision_routes(open_db, config):
    from study_route.agent import vision

    router = APIRouter(prefix="/api/settings/vision")

    @router.get("")
    def get_vision():
        with closing(open_db()) as db:
            return vision.status(db, config)

    @router.put("")
    def enable_vision(body: VisionChoice):
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if body.revision != vision.status(db, config)["revision"]:
                raise Conflict("视觉模型设置已变化，请重新核对接收方")
            vision.set_enabled(db, config, body.enabled)
            return vision.status(db, config)

    return router


class RecipientChoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    enabled: bool
    revision: str


class RecipientStatus(RecipientChoice):
    recipient: str | None
    task_limits: dict[str, int] | None = None
    cost_limit_available: bool | None = None


def recipient_routes(open_db, gateway, *, priced=False):
    from study_route.activities import tool_scope
    from study_route.runtime.tool_budget import GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL

    router = APIRouter(prefix="/api/projects/{project_id}/chat-recipient")

    def view(status):
        if gateway.tool_protocol_version == NATIVE_TOOL_PROTOCOL:
            return status | dict(task_limits=asdict(gateway.limits), cost_limit_available=priced)
        return status

    @router.get("", response_model=RecipientStatus, response_model_exclude_unset=True)
    def get_recipient(project_id: str):
        if gateway.tool_protocol_version not in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL):
            raise Denied("当前协议未开放接收方设置")
        with closing(open_db()) as db:
            return view(tool_scope.status(db, project_id, gateway))

    @router.put(
        "",
        response_model=RecipientStatus,
        response_model_exclude_unset=True,
        responses={409: {"model": ApiError}},
    )
    def set_recipient(project_id: str, body: RecipientChoice):
        if gateway.tool_protocol_version not in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL):
            raise Denied("当前协议未开放接收方设置")
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return view(tool_scope.confirm(db, project_id, gateway, body.enabled, body.revision))

    return router
