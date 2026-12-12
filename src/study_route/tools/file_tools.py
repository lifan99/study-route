"""Read tools for the active project's managed files."""

from dataclasses import asdict
from functools import partial

from pydantic import BaseModel, ConfigDict, Field

from study_route.activities import tool_scope
from study_route.agent.runtime import encode_context
from study_route.runtime.gateway import Failure
from study_route.tools import ToolDefinition, ToolResult
from study_route.workspace_files import store


class _Params(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Directory(_Params):
    folder: str = Field(default="", max_length=240)
    cursor: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class Search(_Params):
    query: str = Field(min_length=1, max_length=240)
    cursor: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class Read(_Params):
    file_id: str = Field(pattern="^[0-9a-f]{32}$")
    version: int = Field(ge=1, lt=2**63)
    offset: int = Field(default=0, ge=0, le=1048576)
    limit: int = Field(default=1600, ge=1, le=1600)


def _execute(gateway, operation, bound, execution):
    def read(db, pid, editions, passage):
        scope = tool_scope.pin(db, pid, execution.tid, gateway.model.route_id)
        try:
            result = operation(db, scope, **bound.arguments)
        except Failure:
            raise
        except (FileNotFoundError, ValueError):
            return {"refs": [], "information": {"status": "unavailable", "kind": "file_status"}}
        data = asdict(result)
        if isinstance(result, store.FileSlice):
            data["kind"] = "file"
            # Escape-heavy UTF-8 may be larger on the wire. Never advance past unseen text.
            while len(encode_context(data)) > 3600:
                data["text"] = data["text"][: len(data["text"]) // 2]
                data["next_offset"] = result.offset + len(data["text"])
        else:
            data["kind"] = "file_list"
        return {"refs": [], "information": data}

    data = execution.read_tool(bound.slot, read)["information"]
    return ToolResult("read", information=data, status=data.get("status", "ok"))


def definitions(gateway):
    def tool(name, description, params, operation):
        return ToolDefinition(
            name=name,
            version="1.0.0",
            description=description,
            channel="read",
            parameters=params,
            visible=lambda view: view.may_use_files,
            normalize=lambda args, ctx: args.model_dump(exclude_none=True),
            restore=lambda args, ctx: args,
            execute=partial(_execute, gateway, operation),
        )

    return (
        tool(
            "list_files",
            "列出工作区文本文件。folder 可填相对子目录，翻页传 next_cursor。目录与名称仅供查找。",
            Directory,
            store.list_files,
        ),
        tool(
            "search_files",
            "在工作区文本文件中按原文查找，返回每份命中的首个字符位置。翻页传 next_cursor。需要正文时再读取。",
            Search,
            store.search_files,
        ),
        tool(
            "read_file",
            "读取指定工作区文件的已知 file_id 和 version。offset 从零按字符计数，可用 next_offset 继续读取。仅 text 可引用。",
            Read,
            store.read_file,
        ),
    )
