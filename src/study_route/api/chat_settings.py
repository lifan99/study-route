"""HTTP access to the local ordinary-chat settings, isolated from other settings schemas."""

from contextlib import closing

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from study_route.activities import chat_settings
from study_route.api.schemas import ApiError
from study_route.runtime.contracts import Conflict, Denied


class ChatWebSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    web_search_enabled: bool = Field(strict=True)
    revision: int = Field(ge=0, strict=True)


class ChatWebSettings(ChatWebSettingsUpdate):
    web_search_configured: bool
    web_search_available: bool


def chat_settings_routes(open_db, *, configured: bool, available: bool) -> APIRouter:
    router = APIRouter(prefix="/api/chat-settings")

    def view(enabled: bool, revision: int) -> ChatWebSettings:
        return ChatWebSettings(
            web_search_enabled=enabled,
            revision=revision,
            web_search_configured=configured,
            web_search_available=available,
        )

    @router.get("", response_model=ChatWebSettings)
    def get() -> ChatWebSettings:
        with closing(open_db()) as db:
            return view(*chat_settings.consent(db))

    @router.put("", response_model=ChatWebSettings, responses={409: {"model": ApiError}})
    def put(request: ChatWebSettingsUpdate) -> ChatWebSettings:
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            enabled, revision = chat_settings.consent(db)
            if request.revision != revision:
                raise Conflict("聊天设置已改变，请刷新后再试")
            if enabled == request.web_search_enabled:
                return view(enabled, revision)
            if request.web_search_enabled and not available:
                raise Denied("当前工作区未开放普通对话的网页检索")
            db.execute(
                "UPDATE chat_web_settings SET enabled=?,revision=revision+1 WHERE singleton=1",
                (request.web_search_enabled,),
            )
            return view(request.web_search_enabled, revision + 1)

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


def recipient_routes(open_db, gateway):
    from study_route.activities import tool_scope
    from study_route.runtime.tool_budget import GENERAL_TOOL_PROTOCOL

    router = APIRouter(prefix="/api/projects/{project_id}/chat-recipient")

    @router.get("", response_model=RecipientStatus)
    def get_recipient(project_id: str):
        if gateway.tool_protocol_version != GENERAL_TOOL_PROTOCOL:
            raise Denied("当前协议未开放接收方设置")
        with closing(open_db()) as db:
            return tool_scope.status(db, project_id, gateway)

    @router.put("", response_model=RecipientStatus, responses={409: {"model": ApiError}})
    def set_recipient(project_id: str, body: RecipientChoice):
        if gateway.tool_protocol_version != GENERAL_TOOL_PROTOCOL:
            raise Denied("当前协议未开放接收方设置")
        with closing(open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return tool_scope.confirm(db, project_id, gateway, body.enabled, body.revision)

    return router
