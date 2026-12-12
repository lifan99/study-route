"""Registered library operations; the execution host supplies the verified edition set."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from study_route.agent.runtime import encode_context
from study_route.materials import library, pages
from study_route.tools import ToolDefinition, ToolResult, TurnView

DIRECTORY_TOOL = "kb_files"
PAGE_TOOL = "read_material_page"
SEARCH_MATERIALS = ("search_materials", "1.0.0")


class ChatToolQuery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    query: str = Field(min_length=1, max_length=240)


class FilePage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    offset: int = Field(default=0, ge=0)
    name: str = Field(default="", max_length=100)


def directory_data(bound, data):
    if bound.tool == DIRECTORY_TOOL:
        return data | {"offset": bound.arguments["offset"], "name": bound.arguments["name"]}
    return data


def directory_refs(item):
    if item.get("tool") == DIRECTORY_TOOL:
        for entry in item["data"]["files"]:
            yield "material:" + entry["id"]


def fit_directory(observation: dict, limit: int) -> dict | None:
    """The next query starts after the last file actually shown to the model."""
    if observation.get("tool") != DIRECTORY_TOOL:
        return None
    page = observation["data"]
    files = page["files"]
    if not files:
        return observation
    for size in reversed(range(1, len(files))):
        data = page | {"files": files[:size], "next_offset": page["offset"] + size}
        candidate = observation | {"data": data, "truncated": True}
        if len(encode_context(candidate)) <= limit:
            return candidate
    # No entry fits. Repeating the same offset would immediately hit read reuse.
    return observation | {
        "status": "model_input_budget_exhausted",
        "truncated": True,
        "data": page | {"files": [], "next_offset": None},
    }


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


class Page(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    material_id: str = Field(min_length=1, max_length=128)
    page: int = Field(ge=1)
    view: Literal["text", "image"] = "text"


def read_page(bound, execution):
    def read(db, pid, editions, passage_id):
        if passage_id:
            return {"refs": [], "information": {"status": "unavailable"}}
        args = bound.arguments
        fallback = args["view"] == "image" and not (editions.pin and editions.pin.vision)
        result = pages.read_page(
            db, editions, args["material_id"], args["page"], "text" if fallback else args["view"]
        )
        info = result["information"]
        if info.get("status") in ("unavailable", "no_text") and not (
            fallback and info.get("page_ref")
        ):
            info["page_error"] = info["status"]
        if fallback and result["information"].get("page_ref"):
            result["information"]["status"] = "vision_unavailable"
        return result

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
            name=PAGE_TOOL,
            version="1.0.0",
            description="核对获准资料指定页。页码从1起，默认文字。仅在需要图表、照片或扫描页时用 image。不能引用邻页。",
            parameters=Page,
            channel="read",
            visible=lambda view: (
                view.has_library and not view.has_fixed_source and view.material_count > 0
            ),
            normalize=lambda args, ctx: args.model_dump(),
            restore=lambda args, ctx: args,
            execute=read_page,
        ),
        ToolDefinition(
            name=DIRECTORY_TOOL,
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
