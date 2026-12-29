"""Registered library operations; the execution host supplies the verified edition set."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from study_route.activities import chat_context
from study_route.agent.runtime import encode_context
from study_route.materials import library, pages
from study_route.tools import ToolDefinition, ToolResult, TurnView
from study_route.tools.catalog import ToolFact, fields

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


def is_directory(item):
    return item.get("kind") == "directory" or (
        "kind" not in item and item.get("tool") == DIRECTORY_TOOL
    )


def directory_refs(item):
    if is_directory(item):
        for entry in item["data"].get("files", ()):
            yield "material:" + entry["id"]


def fit_directory(observation: dict, limit: int) -> dict | None:
    """The next query starts after the last file actually shown to the model."""
    if not is_directory(observation):
        return None
    page = observation["data"]
    files = page["files"]
    if not files:
        return observation
    if "complete" in observation:
        observation = observation | {"complete": False}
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


def directory_fact(bound, result):
    """Completeness is local to the filter and offset, even on the final page."""
    info = result.information or {}
    offset = bound.arguments.get("offset", 0)
    total = info.get("total")
    if type(total) is not int or total < 0 or not isinstance(info.get("files"), list):
        return ToolFact("information", "invalid", (), {}, False)
    files = [
        fields(entry, "id", "name", "version", "relative_directory", "library_name", "pages")
        for entry in info["files"]
    ]
    if any(not all(f.get(k) for k in ("id", "name", "version")) for f in files):
        return ToolFact("information", "invalid", (), {}, False)
    data = dict(
        files=files,
        total=total,
        name=bound.arguments.get("name", ""),
        offset=offset,
        next_offset=info.get("next_offset"),
    )
    status = result.status if files or result.status != "ok" else "empty"
    item = dict(
        tool=bound.tool,
        slot=bound.slot,
        kind="directory",
        status=status,
        complete=False,
        refs=[],
        data=data,
    )
    if len(encode_context(item)) > 4096:
        item = fit_directory(item, 4096)
    shown = item["data"]
    complete = (
        item["status"] in ("ok", "empty")
        and shown["next_offset"] is None
        and offset + len(shown["files"]) == total
        and not info.get("truncated")
        and not item.get("truncated")
    )
    return ToolFact("directory", item["status"], tuple(directory_refs(item)), shown, complete)


def _valid_page_window(args, info, count):
    reported = info.get("passage_count", 0)
    if type(reported) is not int or reported != count:
        return False
    offset = args.get("offset", 0)
    if "offset" not in info and "next_offset" not in info:
        # Preserve the original observation and review digest of pre-pagination reads.
        return offset == 0
    end = info.get("next_offset")
    return (
        args["view"] == "text"
        and info.get("status") == "text"
        and count > 0
        and type(info.get("offset")) is int
        and info["offset"] == offset
        and "next_offset" in info
        and info.get("truncated") is (end is not None)
        and (end is None or (type(end) is int and end == offset + count))
    )


def page_fact(bound, result):
    info = result.information or {}
    page = info.get("page_ref")
    if not page:
        return ToolFact(
            "material_page",
            info.get("status", "unavailable"),
            (),
            fields(info, "status", "page_error"),
            False,
        )
    args = bound.arguments
    fallback = info.get("status") == "vision_unavailable" and page.get("view") == "text"
    if (
        any(page.get(k) != args[k] for k in ("material_id", "page"))
        or not page.get("version")
        or (page.get("view") != args["view"] and not fallback)
        or not _valid_page_window(args, info, len(result.refs))
    ):
        return ToolFact("material_page", "invalid", (), {}, False)
    data = fields(
        info,
        "status",
        "passage_count",
        "page_error",
        "truncated",
        "interpretation",
        "notice",
        "offset",
        "next_offset",
    )
    data["page_ref"] = fields(page, "material_id", "version", "page", "view")
    refs = ("material:" + page["material_id"], *("passage:" + rid for rid in result.refs))
    status = info.get("status", "ok")
    complete = bool(result.refs or data.get("interpretation")) and not data.get("truncated")
    return ToolFact("material_page", status, refs, data, complete and status in ("ok", "text"))


def search_fact(bound, result):
    refs = tuple("passage:" + rid for rid in result.refs)
    status = result.status if result.status != "ok" else ("found" if refs else "empty")
    return ToolFact(
        "passages", status, refs, {"passage_count": len(refs)}, status in ("found", "empty")
    )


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
    # Keep the original bound arguments and their digest for an initial read.
    offset: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)

    @model_validator(mode="after")
    def text_only_offset(self):
        if self.offset and self.view != "text":
            raise ValueError("仅文字页支持续读")
        return self


def read_page(bound, execution):
    def read(db, pid, editions, passage_id):
        if passage_id:
            return {"refs": [], "information": {"status": "unavailable"}}
        args = bound.arguments
        mid = args["material_id"]
        if mid in editions:
            chat_context.check_current_editions(db, editions, {mid})
        fallback = args["view"] == "image" and not (editions.pin and editions.pin.vision)
        view = "text" if fallback else args["view"]
        result = pages.read_page(db, editions, mid, args["page"], view, **fields(args, "offset"))
        info = result["information"]
        if info.get("status") in ("unavailable", "no_text") and not (
            fallback and info.get("page_ref")
        ):
            info["page_error"] = info["status"]
        if fallback and info.get("page_ref"):
            info["status"] = "vision_unavailable"
            info.pop("offset", None)
            info.pop("next_offset", None)
        return result

    result = execution.read_tool(bound.slot, read)
    info = result["information"]
    locator = info.get("page_ref", {})
    if any(
        any(ref[k] != locator.get(k) for k in ("material_id", "version", "page"))
        for ref in result["refs"]
    ):
        return ToolResult("read", information={"status": "invalid"})
    return ToolResult(
        "read", information=info, refs=tuple(ref["passage_id"] for ref in result["refs"])
    )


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
        # local() returns the cumulative evidence. Only the current slot tells
        # whether *this* search found anything, including after a restart.
        rows = execution.checkpoint(bound.slot)
        return ToolResult(
            "local",
            search_query=bound.arguments["query"],
            refs=tuple(r["passage_id"] for r in rows or ()),
        )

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
            project=search_fact,
            produces_evidence=True,
        ),
        ToolDefinition(
            name=PAGE_TOOL,
            version="1.0.0",
            description="核对获准资料指定页。页码从1起，默认文字。offset 从零按可引用段落计，用 next_offset 续读同页。仅在需要图表、照片或扫描页时用 image。不能引用邻页。",
            parameters=Page,
            channel="read",
            visible=lambda view: (
                view.has_library and not view.has_fixed_source and view.material_count > 0
            ),
            normalize=lambda args, ctx: args.model_dump(),
            restore=lambda args, ctx: args,
            execute=read_page,
            project=page_fact,
            produces_evidence=True,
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
            project=directory_fact,
        ),
    )
