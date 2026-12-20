"""Read authorized preferences or propose the user's own words."""

import sqlite3
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from study_route.activities import memory, tool_scope
from study_route.runtime import effects, store
from study_route.tools import ToolDefinition, ToolInputInvalid, ToolRejected, ToolResult
from study_route.tools.catalog import ToolFact, WriteTool, effect_fact, fields


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(default="", max_length=240)


class Write(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(default="", max_length=320)
    scope: memory.Owner = "workspace"
    operation: Literal["create", "overwrite", "delete"] = "create"
    memory_id: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def valid(self):
        if self.operation == "create":
            if self.memory_id is not None or self.version is not None:
                raise ValueError("新建不能指定已有记忆")
        elif not self.memory_id or not self.version:
            raise ValueError("请选择原记忆及版本")
        if (
            (self.operation == "delete") != (not self.text.strip())
            or self.text != self.text.strip()
            or "\0" in self.text
        ):
            raise ValueError("请提供有效的偏好原话，删除时不填正文")
        return self


def _normalize(args, context):
    # A website, assistant response or another file cannot supply the preference.
    if args.text and args.text not in context.prompt:
        raise ToolRejected("tool_not_visible")
    data = args.model_dump(exclude_none=True, exclude={"text"})
    if args.operation == "create":
        data["scope"] = effects.preference_scope(context.prompt)
        data["span"] = list(
            effects.preference_span(context.prompt, args.text, data["scope"] + "_memory")
        )
    elif args.text:
        start = context.prompt.index(args.text)
        data["span"] = [start, start + len(args.text)]
    return data


def _restore(args, context):
    span = args.pop("span", None)
    if span is not None:
        if (
            not isinstance(span, list)
            or len(span) != 2
            or any(type(n) is not int for n in span)
            or not 0 <= span[0] < span[1] <= len(context.prompt)
        ):
            raise ToolInputInvalid("偏好原话已改变")
        args["text"] = context.prompt[span[0] : span[1]]
    return args


def _after_commit(open_db, gateway, pid, receipt):
    """An edited preference can invalidate write previews in other workspaces."""
    if receipt["operation"] not in {"delete", "overwrite"} or receipt["duplicate"]:
        return
    affected = None if receipt["area"] == "personal_memory" else pid
    try:
        tool_scope.discard_revoked_waits(open_db, gateway, affected)
    except sqlite3.Error:
        # The grant check still blocks resume. Startup repeats the sweep.
        pass


def rejected_change(bound, fact: ToolFact) -> bool:
    """Only the discarded, settled proposal records a user rejection."""
    return (
        bound.tool == "write_memory"
        and bound.receipt_only
        and fact.kind == "effect"
        and fact.status == "rejected"
        and not fact.complete
        and not fact.data
    )


def _write_fact(bound, result):
    receipt = result.receipt or {}
    args = bound.arguments
    # A create proposal can become an overwrite only after the runtime
    # resolves a conflict and commits the user's confirmed replacement.
    replaced = (
        args.get("operation") == "create"
        and receipt.get("operation") == "overwrite"
        and type(receipt.get("version")) is int
        and receipt["version"] > 1
        and receipt.get("duplicate") is False
    )
    matches = (
        not bound.receipt_only
        and receipt.get("area") == args["scope"] + "_memory"
        and (receipt.get("operation") == args["operation"] or replaced)
        and bool(receipt.get("memory_id"))
        and (not args["memory_id"] or args["memory_id"] == receipt["memory_id"])
    )
    return effect_fact(result, matches=matches)


def _preferences(bound, result):
    info = result.information or {}
    memories = [fields(m, "memory_id", "version", "scope", "text") for m in info["memories"]]
    refs = tuple(f"memory:{m['memory_id']}:{m['version']}" for m in memories)
    data = dict(kind="preferences", memories=memories)
    return ToolFact("preferences", "ok" if memories else "empty", refs, data, True)


def definitions(gateway):
    def execute(bound, execution):
        def read(db, pid, editions, passage):
            scope = tool_scope.pin(db, pid, execution.tid, gateway.model.route_id)
            prompt = store.load(db, pid, scope.tid)["prompt"]
            prefs = memory.effective(db, scope, bound.arguments["query"], prompt=prompt)
            return {
                "refs": [],
                "information": {"kind": "preferences", "memories": [p.model_dump() for p in prefs]},
            }

        result = execution.read_tool(bound.slot, read)
        return ToolResult("read", information=result["information"])

    return (
        ToolDefinition(
            "read_memory",
            "1.0.0",
            "查询当前可用偏好。当前要求优先，其次是本区约定，再到个人偏好。",
            Query,
            "read",
            lambda view: view.may_use_memory,
            lambda args, ctx: args.model_dump(),
            lambda args, ctx: args,
            execute,
            project=_preferences,
        ),
        ToolDefinition(
            "write_memory",
            "1.0.0",
            "保存本轮用户偏好原话 text。默认 workspace，明确跨工作区才用 personal。临时要求不保存。overwrite 或 delete 必须有原 memory_id 和 version。删除只在明确要求时发起。",
            Write,
            "write",
            lambda view: view.may_use_memory,
            _normalize,
            _restore,
            WriteTool(
                tool_scope.for_write,
                memory.draft,
                memory.version,
                memory.save,
                after_commit=_after_commit,
            ),
            project=_write_fact,
        ),
    )
