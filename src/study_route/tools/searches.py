"""Chat adapters for the existing authorized material and web searches."""

from functools import partial

from pydantic import BaseModel, ConfigDict, Field

from study_route.activities import chat_web, learning_handoff
from study_route.runtime.tool_budget import GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL
from study_route.tools import (
    ToolCatalog,
    ToolDefinition,
    ToolRejected,
    ToolResult,
    TurnView,
    file_tools,
    interaction_tools,
    library_tools,
    memory_tools,
    web_tools,
)

SEARCH_WEB_SUMMARIES = ("search_web_summaries", "1.0.0")


class ChatWebQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=3, max_length=96)


def chat_tool_catalog(
    gateway,
    web_provider,
    extra: tuple[ToolDefinition, ...] = (),
    *,
    protocol: int = 2,
    web_transport=None,
) -> ToolCatalog:
    """Compose the fixed production definitions with trusted domain readers."""

    def visible_web(view: TurnView) -> bool:
        return view.may_search_web and view.web_authorized

    def normalize_web(arguments, context) -> dict:
        if context.public_sources is not None:
            binding = chat_web.public_binding(
                arguments.query, context.prompt, context.public_sources.terms
            )
            if not binding:
                raise ToolRejected("web_search_not_allowed", question=chat_web.public_question())
            return binding
        span = chat_web.phrase_span(context.prompt, arguments.query)
        if span is None:
            raise ToolRejected("web_search_not_allowed")
        return {"web_span": span}

    def restore_web(arguments: dict, context) -> dict:
        span = arguments.get("web_span")
        if not isinstance(span, list) or len(span) != 2 or any(type(n) is not int for n in span):
            raise ToolRejected("web_search_not_allowed")
        if context.public_sources is not None:
            index = arguments.get("origin")
            if type(index) is not int or not 0 <= index <= len(context.public_sources.terms):
                raise ToolRejected("web_search_not_allowed")
            source = (context.prompt, *context.public_sources.terms)[index]
            query = chat_web.public_query(
                source[span[0] : span[1]], context.prompt, context.public_sources.terms
            )
        else:
            query = chat_web.from_span(context.prompt, span)
        if query is None:
            raise ToolRejected("web_search_not_allowed")
        return {"query": query}

    def execute_web(bound, execution) -> ToolResult:
        if web_provider is None or bound.authorized is None:
            return ToolResult("external", receipt={"status": "revoked", "hits": []})
        receipt = execution.external(
            bound.slot,
            authorized=bound.authorized,
            invoke=partial(
                chat_web.lookup, web_provider, bound.arguments["query"], slot=bound.slot
            ),
        )
        hits = receipt["hits"]
        return ToolResult(
            "external",
            receipt=receipt,
            status=receipt["status"],
            refs=tuple(hit["id"] for hit in hits),
            information={"hits": [chat_web.model_hit(hit) for hit in hits]},
        )

    general = protocol in (GENERAL_TOOL_PROTOCOL, NATIVE_TOOL_PROTOCOL)
    definitions = (
        *library_tools.definitions(gateway, native=protocol == NATIVE_TOOL_PROTOCOL),
        ToolDefinition(
            name=SEARCH_WEB_SUMMARIES[0],
            version=SEARCH_WEB_SUMMARIES[1],
            description="检索公开网页摘要。只允许当前问题中的合规公开短语。public_web 为 true 时还可选此前公开结果中的连续短语。",
            parameters=ChatWebQuery,
            channel="external",
            visible=visible_web,
            normalize=normalize_web,
            restore=restore_web,
            execute=execute_web,
            project=web_tools.summary_fact,
            produces_evidence=True,
        ),
        *(
            interaction_tools.definitions(native=protocol == NATIVE_TOOL_PROTOCOL)
            if general
            else ()
        ),
        *(
            file_tools.definitions(gateway, native=protocol == NATIVE_TOOL_PROTOCOL)
            if general
            else ()
        ),
        *(
            (interaction_tools.learning_definition(learning_handoff.dispatch),)
            if protocol == NATIVE_TOOL_PROTOCOL
            else ()
        ),
        *(memory_tools.definitions(gateway) if general else ()),
        *(web_tools.definitions(transport=web_transport) if general else ()),
        *extra,
    )
    return ToolCatalog(definitions)
