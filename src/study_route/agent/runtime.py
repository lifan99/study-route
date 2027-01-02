"""围绕当前作答进行一次有材料依据的教学判读。"""

import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from heapq import nsmallest
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from study_route.activities.transfer import transfer_question
from study_route.agent.model import (
    ModelUnavailable,
    check_endpoint,
    complete,
    provider_reasoning_efforts,
)
from study_route.agent.prompt import (
    INSTRUCTIONS,
    PARTIAL_INSTRUCTIONS,
    READING_INSTRUCTIONS,
    TABLE_INSTRUCTIONS,
    coverage_messages,
    examples,
)
from study_route.evidence.rules import is_self_report
from study_route.materials.quotes import original_quote
from study_route.runtime.contracts import ReasoningEffort

Sufficiency = Literal["sufficient", "insufficient", "unknown"]
CoverageLevel = Literal["full", "partial", "missing"]
HelpKind = Literal["clarification", "key_hint", "uncertain"]
NEUTRAL_QUESTION = "你是怎么作出这个判断的？请用自己的话说说理由。"


@dataclass(frozen=True)
class TutorReply:
    sufficiency: Sufficiency
    evidence_quote: str
    text: str
    help_kind: HelpKind
    citations: list[dict]
    transfer_prompt: str
    usage: dict = field(default_factory=dict)
    support: list[dict] = field(default_factory=list)
    coverage: CoverageLevel = "missing"
    readable_basis: bool = False


class TutorModel(Protocol):
    configured: bool
    status: str

    def reply(
        self,
        *,
        goal: str,
        stage: str,
        answer: str,
        history: list[dict],
        passages: list[dict],
        reading_issues: list[dict] | None = None,
    ) -> TutorReply: ...


class _Citation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    passage_id: str = Field(min_length=1, max_length=256)
    quote: str = Field(min_length=1, max_length=1600)


class _Coverage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    status: CoverageLevel
    missing_basis: str = Field(max_length=300)

    @field_validator("status", mode="before")
    @classmethod
    def legacy_coverage(cls, value: object) -> object:
        # 旧响应没有说明是否覆盖了所有子目标，不能据此完成迁移。
        return "partial" if value == "supported" else value


class _ReadingCoverage(_Coverage):
    readable_basis: bool


INVALID_SUGGESTION = "invalid_teaching_suggestion"
INVALID_ANSWER_EXCERPT = "invalid_answer_excerpt"


class _Suggestion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    answer_excerpt_id: str
    support: list[_Citation] = Field(max_length=5)
    sufficiency: Sufficiency
    help_kind: HelpKind
    citations: list[_Citation] = Field(max_length=5)
    text: str = Field(min_length=1, max_length=1200)
    transfer_prompt: str = Field(max_length=1000)


class _PartialSuggestion(_Suggestion):
    # An omitted field from a provider that ignores the schema grants no hint.
    supported_goal: str = Field(default_factory=str, max_length=1500)


def _partial_goals(goal: str, question: str, missing: str) -> tuple[str, ...]:
    # 只允许选完整的并列分句。移除缺项后剩下的背景词不能单独成为学习目标。
    if not missing or (missing not in goal and missing not in question):
        return ()
    options = []
    for task in (goal, question):
        remaining = task.split(missing)
        for clause in re.split(r"[,，。；;！？!?\n]|并且?|以及|\b(?:and|then)\b", task, flags=re.I):
            target = clause.strip()
            if target and target not in missing and any(target in part for part in remaining):
                options.append(target)
    return tuple(dict.fromkeys(options))


def _answer_excerpts(answer: str) -> dict[str, str]:
    sentences = re.split(r"(?<=[。！？!?；;])", answer, maxsplit=11)
    return {
        f"a{i}": sentence.strip() for i, sentence in enumerate(sentences, 1) if sentence.strip()
    }


MAX_CONTEXT_CHARS = 22000


def encode_context(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _context(
    goal: str, stage: str, answer: str, history: list[dict], passages: list[dict]
) -> tuple[dict, dict]:
    if len(goal) > 1500 or len(answer) > 4096:
        raise ModelUnavailable("本轮学习目标或作答过长，请缩短后重试。")
    selected = []
    for rank, row in enumerate(passages[:5], 1):
        passage = {
            "id": f"p{rank}",
            **(
                {"location": row["locator"]["label"][:200]}
                if row.get("locator")
                else {"page": row["page"]}
            ),
            "name": row["name"][:128],
            "text": row["text"][:1600],
        }
        if row.get("kind") == "table":
            passage["kind"] = "table"
        selected.append(passage)
    # 历史仅保留本会话近期作答与帮助。持久化的原文件路径、工具轨迹等不进入请求。
    recent = []
    for turn in history[-6:]:
        recent.append(
            {
                key: turn[key][:360]
                for key in (
                    "stage",
                    "prompt",
                    "answer",
                    "text",
                    "feedback",
                    "help_kind",
                    "action",
                    "delivery",
                    "status",
                )
                if isinstance(turn.get(key), str)
            }
        )
    question = ""
    if stage == "transfer" and history and history[-1].get("stage") == "transfer":
        current = history[-1]
        if "answer" not in current and isinstance(current.get("prompt"), str):
            question = current["prompt"]
            recent[-1].pop("prompt", None)
    data = {
        "goal": goal,
        "question": question,
        "stage": stage,
        "passages": selected,
        "history": recent,
        "answer": _answer_excerpts(answer),
    }
    context = encode_context(data)
    if len(context) > MAX_CONTEXT_CHARS:
        raise ModelUnavailable("本轮上下文超过模型预算，请缩小目标或材料范围。")
    return data, {
        p["id"]: (row["id"], p["text"]) for p, row in zip(selected, passages[:5], strict=True)
    }


def _material_gap(
    focus: str, usage: dict, evidence: str, coverage: CoverageLevel = "missing"
) -> TutorReply:
    message = f"本轮材料缺少可核对「{focus}」的依据。可以补充相关材料，或调整本轮目标。"
    return TutorReply(
        "unknown", evidence, message, "clarification", [], "", usage, coverage=coverage
    )


def _reading_context(issues: list[dict], passages: list[dict]) -> dict:
    pages = {(p["name"], p["page"]) for p in passages}
    names = {p["name"] for p in passages}

    def priority(issue: dict) -> int:
        if (issue["name"], issue["page"]) in pages:
            return 0
        return 1 if issue["name"] in names else 2

    selected = nsmallest(24, issues, key=priority)
    details = [
        {
            "name": issue["name"][:128],
            "kind": issue["kind"][:48],
            **(
                {"location": issue["location"][:200]}
                if issue.get("location")
                else {"page": issue["page"]}
            ),
        }
        for issue in selected
    ]
    result = {"reading_issues": details}
    if omitted := len(issues) - len(details):
        result["reading_issues_summary"] = {"complete_list": False, "omitted": omitted}
    return result


def _reading_gap(usage: dict) -> TutorReply:
    return TutorReply(
        "unknown",
        "",
        "材料里有尚未读清的区域。请打开原页核对，或补充能核对本轮目标的文字。",
        "clarification",
        [],
        "",
        usage,
    )


def _checked_reply(
    content: str,
    answer: str,
    visible_passages: dict,
    usage: dict,
    goal: str,
    context: str,
    coverage: CoverageLevel,
    focus: str,
    readable_basis: bool = False,
    staged: bool = False,
    partial_goals: tuple[str, ...] = (),
) -> TutorReply:
    contract_reason = INVALID_SUGGESTION if staged else "model_unavailable"
    try:
        suggestion_type = _PartialSuggestion if coverage == "partial" else _Suggestion
        suggestion = suggestion_type.model_validate_json(content)
    except ValidationError as exc:
        if any(issue["loc"] == ("answer_excerpt_id",) for issue in exc.errors(include_input=False)):
            raise ModelUnavailable(
                "模型返回的作答编号无效，请重试。", reason=INVALID_ANSWER_EXCERPT
            ) from None
        raise ModelUnavailable("模型返回的判读格式无效，请重试。", reason=contract_reason) from None
    excerpts = _answer_excerpts(answer)
    excerpt_id = suggestion.answer_excerpt_id
    # Providers may accept a schema without enforcing its enum. Never interpret
    # an unknown identifier as raw learner text.
    if excerpt_id and excerpt_id not in excerpts:
        raise ModelUnavailable("模型返回的作答编号无效，请重试。", reason=INVALID_ANSWER_EXCERPT)
    evidence = excerpts.get(excerpt_id, "")

    def original_ref(ref: _Citation) -> dict:
        source = visible_passages.get(ref.passage_id)
        quote = original_quote(source[1], ref.quote) if source is not None else None
        if quote is None:
            raise ModelUnavailable("模型引句无法在本轮材料中核对，请重试。", reason=contract_reason)
        return {"passage_id": source[0], "quote": quote}

    support = [original_ref(ref) for ref in suggestion.support]
    checked_citations = [original_ref(ref) for ref in suggestion.citations]

    if isinstance(suggestion, _PartialSuggestion):
        # 原文可查只证明引句真实。展示时还必须能指到缺项之外、由该引句核对的子目标。
        if suggestion.supported_goal.strip() not in partial_goals or any(
            ref not in support for ref in checked_citations
        ):
            return _material_gap(focus, usage, evidence, coverage)
    if not suggestion.support:
        return _material_gap(focus, usage, evidence)
    sufficiency = suggestion.sufficiency
    if is_self_report(answer):
        sufficiency = "insufficient"
    if sufficiency == "sufficient" and not evidence.strip():
        sufficiency = "unknown"
    # 任意生成的中性追问或迁移题干都可能暗含答案，只公开受控问题。
    # 后台 support 被核对并不等于学习者作答前看到了它。
    help_kind = suggestion.help_kind
    citations = []
    text = NEUTRAL_QUESTION
    if help_kind in {"key_hint", "uncertain"}:
        if suggestion.citations:
            citations = checked_citations
            text = suggestion.text
        elif help_kind == "key_hint":
            raise ModelUnavailable("模型提示缺少可核对的展示引句，请重试。", reason=contract_reason)
        else:
            help_kind = "clarification"
    if coverage == "partial":
        sufficiency = "unknown"
        text = f"本轮材料只覆盖部分目标，关于「{focus}」的依据还不完整。"
        if citations:
            text += "先读所引原句。它能帮助你解释哪一部分？"
        else:
            text += "可以补充相应材料，或缩小本轮目标。"
    transfer = (
        transfer_question(goal, context, [ref.quote for ref in suggestion.support])
        if sufficiency == "sufficient"
        else ""
    )
    return TutorReply(
        sufficiency,
        evidence,
        text,
        help_kind,
        citations,
        transfer,
        usage,
        support,
        coverage,
        readable_basis,
    )


READING_COVERAGE_MAX_TOKENS = 120
TEACHING_SUGGESTION_MAX_TOKENS = 8192


@dataclass(frozen=True)
class TeachingPolicy:
    suggestion_tokens: int = TEACHING_SUGGESTION_MAX_TOKENS
    coverage_effort: ReasoningEffort | None = None
    suggestion_effort: ReasoningEffort | None = None


# The original V2 pinned URL and model only. Already admitted work must still
# finish (or be reconciled) with its exact original request and budget.
_LEGACY_TEACHING_POLICY = TeachingPolicy(suggestion_tokens=760)


class OpenAICompatibleModel:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        transport: httpx.BaseTransport | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> None:
        self._base_url = base_url
        self._model = model
        self._api_key = api_key
        self._transport = transport
        self._reasoning_effort = reasoning_effort
        self.configured = False
        self.status = "尚未配置教学模型。请设置 STUDYROUTE_MODEL_BASE_URL 和 STUDYROUTE_MODEL，再重新启动服务。"
        if base_url and model:
            try:
                check_endpoint(base_url)
            except ModelUnavailable as error:
                self.status = str(error)
            else:
                self.configured = True
                self.status = "已配置教学模型。"

    @property
    def teaching_policy(self) -> TeachingPolicy:
        efforts = provider_reasoning_efforts(self._base_url, self._model)
        return TeachingPolicy(
            coverage_effort="off" if efforts else None,
            suggestion_effort=self._reasoning_effort if self._reasoning_effort in efforts else None,
        )

    def _teaching_route(self, policy: TeachingPolicy | None) -> str:
        identity = {"url": self._base_url, "model": self._model}
        if policy is not None:
            identity = identity | {"protocol": 2, "policy": asdict(policy)}
        return hashlib.sha256(encode_context(identity).encode()).hexdigest()

    @property
    def teaching_route(self) -> str:
        return self._teaching_route(self.teaching_policy)

    def teaching_policy_for(self, route: str) -> TeachingPolicy | None:
        if route == self._teaching_route(None):
            return _LEGACY_TEACHING_POLICY
        policy = self.teaching_policy
        return policy if route == self._teaching_route(policy) else None

    def compose(
        self,
        *,
        name: str,
        instructions: str,
        context: dict,
        schema: dict,
        max_tokens: int = 2200,
        require_final_200: bool = False,
    ) -> dict:
        if not self.configured:
            raise ModelUnavailable(self.status)
        raw, _ = complete(
            base_url=self._base_url,
            model=self._model,
            api_key=self._api_key,
            transport=self._transport,
            name=name,
            schema=schema,
            messages=[
                {"role": "system", "content": instructions},
                {"role": "user", "content": encode_context(context)},
            ],
            max_tokens=max_tokens,
            require_final_200=require_final_200,
            deadline=time.monotonic() + 60,
        )
        return json.loads(raw)

    def reply(
        self,
        *,
        goal: str,
        stage: str,
        answer: str,
        history: list[dict],
        passages: list[dict],
        reading_issues: list[dict] | None = None,
        stage_transport=None,
        teaching_policy: TeachingPolicy | None = None,
        resume_suggestion: bool = False,
    ) -> TutorReply:
        if not self.configured:
            raise ModelUnavailable(self.status)
        data, visible = _context(goal, stage, answer, history, passages)
        if not visible:
            return _reading_gap({}) if reading_issues else _material_gap(goal, {}, "")
        reading_context = _reading_context(reading_issues, passages[:5]) if reading_issues else {}
        if reading_issues and len(encode_context(data | reading_context)) > MAX_CONTEXT_CHARS:
            reading_context = {
                "reading_issues": [],
                "reading_issues_summary": {"complete_list": False, "omitted": len(reading_issues)},
            }
            if len(encode_context(data | reading_context)) > MAX_CONTEXT_CHARS:
                return _reading_gap({})
        data.update(reading_context)
        deadline = time.monotonic() + 60
        usage: dict[str, int] = {}
        policy = teaching_policy or self.teaching_policy

        def ask(
            name: str,
            schema: dict,
            messages: list[dict],
            max_tokens: int,
            effort: ReasoningEffort | None,
        ) -> str:
            send = stage_transport or complete
            content, counts = send(
                base_url=self._base_url,
                model=self._model,
                api_key=self._api_key,
                transport=self._transport,
                name=name,
                schema=schema,
                messages=messages,
                max_tokens=max_tokens,
                deadline=deadline,
                reasoning_effort=effort,
            )
            for key, count in counts.items():
                usage[key] = usage.get(key, 0) + count
            return content

        try:
            has_table = any(p.get("kind") == "table" for p in data["passages"])
            coverage_type = _ReadingCoverage if reading_issues else _Coverage
            raw = ask(
                "material_coverage",
                coverage_type.model_json_schema(),
                coverage_messages(
                    goal,
                    data["passages"]
                    if reading_issues or has_table or any("location" in p for p in data["passages"])
                    else [text for _, text in visible.values()],
                    data["question"],
                    reading_context=reading_context,
                    has_table=has_table,
                ),
                READING_COVERAGE_MAX_TOKENS if reading_issues else 90,
                policy.coverage_effort,
            )
            try:
                coverage = coverage_type.model_validate_json(raw)
            except ValidationError:
                if reading_issues:
                    return _reading_gap(usage)
                raise ModelUnavailable("模型未能核对材料是否充分，请重试。") from None
            missing = coverage.missing_basis.strip()
            # 材料缺项只能来自目标或题面，不能把作答或模型推测变成额外要求。
            focus = (
                missing
                if missing and any(missing in item for item in (goal, data["question"]))
                else goal
            )
            status = coverage.status
            readable_basis = isinstance(coverage, _ReadingCoverage) and coverage.readable_basis
            if reading_issues and (not readable_basis or status != "full" or missing):
                return _reading_gap(usage)
            if status == "missing":
                return _material_gap(focus, usage, "")
            if missing and status == "full":
                status = "partial"
            partial_goals = ()
            if status == "partial":
                partial_goals = _partial_goals(goal, data["question"], missing)
                # 无候选时任何提示都无法通过核对。保留原答，不代替模型选取判读引句。
                if not partial_goals and not resume_suggestion:
                    return _material_gap(focus, usage, "", status)
            data["material_coverage"] = {
                "status": status,
                "missing_basis": focus if status == "partial" else "",
            }
            context = encode_context(data)
            if len(context) > MAX_CONTEXT_CHARS:
                if reading_issues:
                    return _reading_gap(usage)
                raise ModelUnavailable("本轮上下文超过模型预算，请缩小目标或材料范围。")
            instructions = INSTRUCTIONS
            if has_table:
                instructions += "\n" + TABLE_INSTRUCTIONS
            if reading_issues:
                instructions += "\n" + READING_INSTRUCTIONS
            if status == "partial":
                instructions += "\n" + PARTIAL_INSTRUCTIONS
                schema = _PartialSuggestion.model_json_schema()
                schema["required"].append("supported_goal")
                schema["properties"]["supported_goal"]["enum"] = ["", *partial_goals]
            else:
                schema = _Suggestion.model_json_schema()
            schema["properties"]["answer_excerpt_id"]["enum"] = ["", *data["answer"]]
            content = ask(
                "teaching_suggestion",
                schema,
                [
                    {"role": "system", "content": instructions},
                    *([] if status == "partial" else examples()),
                    {"role": "user", "content": context},
                ],
                policy.suggestion_tokens,
                policy.suggestion_effort,
            )
            return _checked_reply(
                content,
                answer,
                visible,
                usage,
                goal,
                context,
                status,
                focus,
                readable_basis,
                staged=stage_transport is not None,
                partial_goals=partial_goals,
            )
        except ModelUnavailable as error:
            for key, count in error.usage.items():
                usage[key] = usage.get(key, 0) + count
            error.usage = usage
            raise


def configured_model() -> TutorModel:
    if manifest := os.environ.get("STUDYROUTE_MODEL_ROUTES"):
        from pathlib import Path

        from .routing import load

        try:
            return load(Path(manifest))
        except (ValueError, OSError) as exc:
            raise ValueError("显式任务配置不可读或无效") from exc
    return OpenAICompatibleModel(
        base_url=os.getenv("STUDYROUTE_MODEL_BASE_URL", "").strip(),
        model=os.getenv("STUDYROUTE_MODEL", "").strip(),
        api_key=os.getenv("STUDYROUTE_MODEL_API_KEY", "").strip(),
    )
