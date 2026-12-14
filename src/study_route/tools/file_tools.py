"""Read tools for the active project's managed files."""

from dataclasses import asdict
from functools import partial
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from study_route.activities import chat_evidence, tool_scope
from study_route.agent.runtime import encode_context
from study_route.runtime.gateway import Failure
from study_route.tools import ToolDefinition, ToolResult
from study_route.tools.catalog import ToolFact, WriteTool, effect_fact, fields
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


def _repeated_save_as(proposed: dict, original: dict, receipt: dict) -> bool:
    """After save-as, the same proposal may refer to the original or the actual copy."""
    target = receipt.get("target")
    return (
        receipt.get("area") == "file"
        and receipt.get("operation") == "create"
        and receipt.get("version") == 1
        and isinstance(target, str)
        and target != original["path"]
        and proposed["operation"] in {"create", "overwrite"}
        and proposed["path"] in {original["path"], target}
        and proposed == original | {"path": proposed["path"]}
    )


def _same_intent(proposed, original, receipt):
    """Changing the model's proposed wording does not renew a user's write instruction."""
    if (
        receipt.get("area") != "file"
        or not isinstance(receipt.get("target"), str)
        or not receipt["target"]
        or type(receipt.get("version")) is not int
        or receipt["version"] < 1
        or receipt.get("operation") not in (original.get("operation"), "overwrite")
    ):
        return False
    return _repeated_save_as(proposed, original, receipt) or (
        proposed["operation"] == original["operation"]
        and proposed["path"] in {original["path"], receipt["target"]}
    )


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


def _write_fact(bound, result):
    receipt = result.receipt or {}
    if bound.receipt_only and result.status == "rejected" and not receipt:
        return ToolFact("effect", "rejected", result.refs, {}, False)
    args = bound.arguments
    # effects.propose turns a create collision into a confirmed overwrite.
    # Only the applied receipt can attest to that transition, never the request.
    collision = (
        args.get("operation") == "create"
        and receipt.get("operation") == "overwrite"
        and type(receipt.get("version")) is int
        and receipt["version"] > 1
    )
    matches = (
        receipt.get("area") == "file"
        and bool(receipt.get("file_id"))
        and not bound.receipt_only
        and (
            (
                receipt.get("target") == args["path"]
                and (receipt.get("operation") == args["operation"] or collision)
            )
            or _repeated_save_as(args, args, receipt)
        )
    )
    return effect_fact(result, matches=matches)


def _file_fact(bound, result):
    info = result.information or {}
    if result.status != "ok":
        return ToolFact("file_slice", result.status, (), {}, False)
    text = info.get("text")
    end = info.get("next_offset")
    args = bound.arguments
    if (
        info.get("kind") != "file"
        or any(info.get(k) != args[k] for k in ("file_id", "version", "offset"))
        or not isinstance(text, str)
        or len(text) > args["limit"]
        or (end is not None and end != args["offset"] + len(text))
    ):
        return ToolFact("file_slice", "invalid", (), {}, False)
    data = fields(info, "file_id", "version", "offset", "path", "text", "next_offset", "kind")
    key = f"{args['file_id']}:{args['version']}"
    refs = ("file:" + key,)
    if text:
        refs += (f"slice:{key}:{args['offset']}:{len(text)}",)
    return ToolFact("file_slice", "ok" if text else "empty", refs, data, end is None)


def _list_fact(bound, result):
    info = result.information or {}
    if result.status != "ok" or info.get("kind") != "file_list":
        return ToolFact("file_list", result.status, (), {}, False)
    files = [fields(f, "file_id", "version", "path", "offset") for f in info["files"]]
    refs = tuple(f"file:{f['file_id']}:{f['version']}" for f in files)
    data = dict(kind="file_list", files=files, next_cursor=info["next_cursor"])
    return ToolFact("file_list", "ok" if files else "empty", refs, data, not data["next_cursor"])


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
            project=_file_fact if operation is store.read_file else _list_fact,
            produces_evidence=operation is store.read_file,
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
            project=_write_fact,
            execute=WriteTool(
                tool_scope.for_write,
                writes.draft,
                writes.version,
                writes.apply,
                stage=writes.prepare,
                unchanged=writes.unchanged,
                matches_receipt=_same_intent,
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
