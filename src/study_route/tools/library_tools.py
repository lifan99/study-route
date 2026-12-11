"""Registered library operations; the execution host supplies the verified edition set."""

from pydantic import BaseModel, ConfigDict, Field

from study_route.materials import library
from study_route.tools import ToolDefinition, ToolResult, TurnView

SEARCH_MATERIALS = ("search_materials", "1.0.0")


class ChatToolQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=1, max_length=240)


class FilePage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    offset: int = Field(default=0, ge=0)
    name: str = Field(default="", max_length=100)


def file_catalog(bound, execution):
    def read(db, pid, editions, _passage):
        return {
            "refs": [],
            "information": library.file_page(
                db, editions, bound.arguments["name"], bound.arguments["offset"]
            ),
        }

    result = execution.read_tool(bound.slot, read)
    return ToolResult("read", information=result["information"])


def definitions(gateway):
    def visible_materials(view: TurnView) -> bool:
        return view.may_search_local

    def normalize_materials(arguments, context) -> dict:
        return {"query": " ".join(arguments.query.split())}

    def restore_materials(arguments: dict, context) -> dict:
        return {"query": arguments["query"]}

    def execute_materials(bound, execution) -> ToolResult:
        execution.local(
            bound.slot,
            lambda db, pid, editions: gateway.search(db, pid, editions, bound.arguments["query"]),
        )
        return ToolResult("local", search_query=bound.arguments["query"])

    return (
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
            name="kb_files",
            version="1.0.0",
            description="列出本轮获准资料库文件，可按名称过滤或翻页。目录仅供查找，不是引文。",
            parameters=FilePage,
            channel="read",
            visible=lambda view: view.has_library and not view.has_fixed_source,
            normalize=lambda args, ctx: args.model_dump(),
            restore=lambda args, ctx: args,
            execute=file_catalog,
        ),
    )
