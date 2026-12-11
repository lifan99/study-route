"""Chat adapters for the existing authorized material and web searches."""

from functools import partial

from pydantic import BaseModel, ConfigDict, Field

from zhibu.activities import chat_web
from zhibu.tools import ToolCatalog, ToolDefinition, ToolRejected, ToolResult, TurnView

SEARCH_MATERIALS = ("search_materials", "1.0.0")
SEARCH_WEB_SUMMARIES = ("search_web_summaries", "1.0.0")


class ChatToolQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=1, max_length=240)


class ChatWebQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=3, max_length=96)


def chat_tool_catalog(
    gateway,
    web_provider,
    extra: tuple[ToolDefinition, ...] = (),
) -> ToolCatalog:
    """Compose the fixed production definitions with trusted domain readers."""

    def visible_materials(view: TurnView) -> bool:
        return view.may_search_local

    def visible_web(view: TurnView) -> bool:
        return view.may_search_web and view.web_authorized

    def normalize_materials(arguments, context) -> dict:
        return {"query": " ".join(arguments.query.split())}

    def restore_materials(arguments: dict, context) -> dict:
        return {"query": arguments["query"]}

    def normalize_web(arguments, context) -> dict:
        span = chat_web.phrase_span(context.prompt, arguments.query)
        if span is None:
            raise ToolRejected("web_search_not_allowed")
        return {"web_span": span}

    def restore_web(arguments: dict, context) -> dict:
        span = arguments.get("web_span")
        if not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span):
            raise ToolRejected("web_search_not_allowed")
        query = chat_web.from_span(context.prompt, arguments.get("web_span"))
        if query is None:
            raise ToolRejected("web_search_not_allowed")
        return {"query": query}

    def execute_materials(bound, execution) -> ToolResult:
        execution.local(
            bound.slot,
            lambda db, pid, editions: gateway.search(db, pid, editions, bound.arguments["query"]),
        )
        return ToolResult("local", search_query=bound.arguments["query"])

    def execute_web(bound, execution) -> ToolResult:
        if web_provider is None or bound.authorized is None:
            return ToolResult("external", receipt={"status": "revoked", "hits": []})
        receipt = execution.external(
            bound.slot,
            authorized=bound.authorized,
            invoke=partial(chat_web.lookup, web_provider, bound.arguments["query"]),
        )
        return ToolResult("external", receipt=receipt)

    definitions = (
        ToolDefinition(
            name=SEARCH_MATERIALS[0],
            version=SEARCH_MATERIALS[1],
            description="按本轮获准的项目资料检索原文片段，只读、不访问网络。",
            parameters=ChatToolQuery,
            channel="local",
            visible=visible_materials,
            normalize=normalize_materials,
            restore=restore_materials,
            execute=execute_materials,
        ),
        ToolDefinition(
            name=SEARCH_WEB_SUMMARIES[0],
            version=SEARCH_WEB_SUMMARIES[1],
            description="检索公开网页摘要；只发送当前问题中的合规连续公开短语。",
            parameters=ChatWebQuery,
            channel="external",
            visible=visible_web,
            normalize=normalize_web,
            restore=restore_web,
            execute=execute_web,
        ),
        *extra,
    )
    return ToolCatalog(definitions)
