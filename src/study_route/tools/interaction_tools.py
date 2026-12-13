"""Strict protocol 3 tools for temporary steps and ordinary questions."""

from typing import Annotated

from pydantic import Field

from study_route.runtime.contracts import Questions, WireModel

from .catalog import ToolDefinition, ToolFact, ToolResult, fields

Label = Annotated[
    str, Field(min_length=1, max_length=80, pattern=r"^[\p{L}\p{N} ，、。？！：）（【】《》()·-]+$")
]


class PlanUpdate(WireModel):
    steps: list[Label] = Field(min_length=1, max_length=12)
    reason: Label | None = None


def _ask(bound, execution):
    response = execution.interaction(bound.slot)
    if response is None:
        return ToolResult("interaction", wait={"kind": "answer", **bound.arguments})
    return ToolResult(
        "interaction",
        information={"answers": response["answers"], "questions": bound.arguments["questions"]},
    )


def _plan(bound, execution):
    receipt = execution.interaction(bound.slot, plan=bound.arguments)
    return ToolResult("interaction", information=receipt)


def _question_fact(bound, result):
    info = result.information or {}
    data = fields(info, "answers", "questions")
    return ToolFact("question", result.status, (), data, bool(data.get("answers")))


def _plan_fact(bound, result):
    data = fields(result.information or {}, "revision", "steps")
    return ToolFact("plan", result.status, (), data, data.get("steps") == bound.arguments["steps"])


def definitions():
    def tool(name, description, schema, execute, project):
        return ToolDefinition(
            name=name,
            version="1.0.0",
            description=description,
            parameters=schema,
            channel="interaction",
            visible=lambda _: True,
            normalize=lambda args, _: args.model_dump(exclude_none=True),
            restore=lambda args, _: args,
            execute=execute,
            project=project,
        )

    return (
        tool(
            "ask_user",
            "关键条件无法推断时一次询问相关问题，支持选项、推荐理由和补充输入。普通回答不授权操作。",
            Questions,
            _ask,
            _question_fact,
        ),
        tool(
            "update_plan",
            "调整本轮临时步骤。优先在已有动作上附加同结构的 update_plan，不为报告进度单独调用。",
            PlanUpdate,
            _plan,
            _plan_fact,
        ),
    )
