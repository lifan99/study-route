"""离线标注样本的输入协议，消息数组顺序即发生顺序。"""

import json
from collections.abc import Iterable, Iterator
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from study_route.evidence.rules import Delivery, Sufficiency
from study_route.tutoring import Stage

NonBlankText = Annotated[str, Field(pattern=r"\S")]
Identifier = Annotated[str, Field(pattern=r"^\S+$")]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Message(Record):
    id: Identifier
    text: NonBlankText


class KeyHint(Message):
    kind: Literal["key_hint"]
    delivery: Delivery


class Clarification(Message):
    kind: Literal["clarification"]


class StudentAnswer(Message):
    kind: Literal["answer"]
    sufficiency: Sufficiency


StudyMessage = Annotated[KeyHint | Clarification | StudentAnswer, Field(discriminator="kind")]


def require_unique_ids(ids: Iterable[str], subject: str) -> None:
    seen = set()
    for item in ids:
        if item in seen:
            raise PydanticCustomError("duplicate_id", "{subject} ID 重复", {"subject": subject})
        seen.add(item)


class Attempt(Record):
    id: Identifier
    learner: NonBlankText
    goal: NonBlankText
    situation: NonBlankText
    stage: Stage
    messages: list[StudyMessage] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_message_ids(self) -> Self:
        require_unique_ids((message.id for message in self.messages), "同一次尝试中的消息")
        return self


class Transcript(Record):
    version: Annotated[int, Field(ge=1, le=1)]
    attempts: list[Attempt] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_attempt_ids(self) -> Self:
        require_unique_ids((attempt.id for attempt in self.attempts), "尝试")
        return self


# 诊断中只显示协议声明的字段名。未知字段名也可能含学生原话。
_SCHEMA_FIELDS = frozenset(
    name
    for model in (Transcript, Attempt, KeyHint, Clarification, StudentAnswer)
    for name in model.model_fields
)


class TranscriptFormatError(ValueError):
    """可以直接显示给样本编写者的 JSON 格式错误。"""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            field = f"字段 {name}" if name in _SCHEMA_FIELDS else "字段"
            raise TranscriptFormatError(f"JSON：同一对象内的{field}重复")
        result[name] = value
    return result


def parse_transcript(raw: bytes) -> Transcript:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except TranscriptFormatError:
        raise
    except json.JSONDecodeError as error:
        raise TranscriptFormatError(
            f"JSON 第 {error.lineno} 行第 {error.colno} 列：语法错误"
        ) from None
    except UnicodeDecodeError:
        raise TranscriptFormatError("JSON：样本必须使用 UTF-8 编码") from None
    except (ValueError, RecursionError):
        raise TranscriptFormatError("JSON：数值过长或嵌套过深") from None
    return Transcript.model_validate(data)


def validation_diagnostics(error: ValidationError) -> Iterator[str]:
    for issue in error.errors(include_input=False, include_context=False, include_url=False):
        code = issue["type"]
        location = issue["loc"]
        if code == "extra_forbidden":
            location = location[:-1]  # 最后一段来自输入中的未知字段名。
        path = [str(part) for part in location if isinstance(part, int) or part in _SCHEMA_FIELDS]
        if code in ("union_tag_invalid", "union_tag_not_found"):
            path.append("kind")
        yield f"{'.'.join(path) or 'JSON'}: {code}"
