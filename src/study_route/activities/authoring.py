"""Validate a fixed or configured author's structured output at the activity boundary."""

from typing import TypeVar

from pydantic import BaseModel

from study_route.agent.model import ModelUnavailable

T = TypeVar("T", bound=BaseModel)


def compose(model, name: str, instructions: str, context: dict, schema: type[T]) -> T:
    if not callable(getattr(model, "compose", None)):
        raise ModelUnavailable("当前模型尚未配置此项学习活动")
    return schema.model_validate(
        model.compose(
            name=name, instructions=instructions, context=context, schema=schema.model_json_schema()
        )
    )
