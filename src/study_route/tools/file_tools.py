"""Read tools for the active project's managed files."""

from dataclasses import asdict
from functools import partial
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from study_route.activities import chat_evidence, tool_scope
from study_route.agent.runtime import encode_context
from study_route.runtime.gateway import Failure
from study_route.tools import ToolDefinition, ToolResult
from study_route.tools.catalog import WriteTool
from study_route.workspace_files import paths, store, writes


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


class Write(_Params):
    path: str = Field(min_length=1, max_length=240)
    operation: Literal["create", "append", "overwrite", "delete"]
    content: str = Field(default="", max_length=32000)
    citations: list[chat_evidence.Citation] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def valid_draft(self):
        paths.relative(self.path)
        if self.operation == "delete" and (self.citations or self.content):
            raise ValueError("删除操作不接受正文")
        if self.operation != "delete" and (not self.content or "\0" in self.content):
            raise ValueError("请提供有效文本")
        return self


def repeated_save_as(plan, prior, observations):
    """Only an applied create with a different target proves a save-as decision."""
    if plan.get("tool") != "write_file":
        return False
    proposed = plan["arguments"]
    if proposed["operation"] not in {"create", "overwrite"}:
        return False
    applied = {
        item["slot"]: item["data"]
        for item in observations
        if item["tool"] == "write_file" and item["status"] == "applied"
    }
    for bound in prior:
        receipt = applied.get(bound.slot)
        if not receipt or (bound.tool, bound.version) != (plan["tool"], plan["tool_version"]):
            continue
        target = receipt.get("target")
        original = bound.plan_arguments["path"]
        if (
            receipt.get("area") == "file"
            and receipt.get("operation") == "create"
            and receipt.get("version") == 1
            and target
            and target != original
            and proposed["path"] in {original, target}
            and proposed == (bound.plan_arguments | {"path": proposed["path"]})
        ):
            return True
    return False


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
        ToolDefinition(
            name="write_file",
            version="1.0.0",
            description="保存工作区文件，path 是相对路径。create 新建，append 只传增量，overwrite 覆盖，delete 仅限用户明确要求。引文写入 citations，链接和页码由服务器生成。带引文请用 .md 或 .txt。",
            channel="write",
            parameters=Write,
            visible=lambda view: view.may_use_files,
            normalize=lambda args, ctx: args.model_dump(),
            restore=lambda args, ctx: args,
            execute=WriteTool(
                tool_scope.for_write,
                writes.draft,
                writes.version,
                writes.apply,
                stage=writes.prepare,
                after_commit=lambda open_db, _ports, _pid, receipt: writes.after_commit(
                    open_db, receipt["effect_id"]
                ),
            ),
        ),
        tool(
            "list_files",
            "列出工作区文本文件。folder 可填相对子目录，翻页将上次返回的 next_cursor 传给 cursor。目录与名称仅供查找。",
            Directory,
            store.list_files,
        ),
        tool(
            "search_files",
            "在工作区文本文件中按原文查找，返回每份命中的首个字符位置。翻页将上次返回的 next_cursor 传给 cursor。需要正文时再读取。",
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
