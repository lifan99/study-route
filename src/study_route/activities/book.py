"""A confirmed outline compiles into individually checkpointed teaching chapters."""

from json import JSONDecodeError

from pydantic import BaseModel, Field, ValidationError

from study_route.agent.model import ModelUnavailable
from study_route.evidence.adjudication import checked_quotes, source_reference

from .authoring import compose
from .lessons import Reference
from .quiz import Text


class SourcedText(BaseModel):
    text: Text
    sources: list[Reference] = Field(max_length=5)


class Outline(BaseModel):
    title: Text
    chapters: list[Text] = Field(min_length=1, max_length=12)


def retry_indices(output: dict) -> list[int]:
    return [i for i, chapter in enumerate(output.get("chapters", [])) if chapter.get("gap")]


def next_index(output: dict) -> int:
    pending = output.get("chapter_retries")
    return pending[0] if pending else len(output["chapters"])


def step(model, context: dict, output: dict, sources: list[dict]) -> tuple[str, dict]:
    if not sources:
        raise ValueError("教材需要合格的选材")
    if "outline" not in output:
        samples = {}
        for passage in sources:
            samples.setdefault(passage["material_id"], passage)
        exploration = [
            {"sources": [source_reference(p) | {"quote": p["text"][:240]}]}
            for p in samples.values()
        ]
        if "proposal" not in output:
            return "awaiting_confirmation", {
                "proposal": {
                    "goal": context["prompt"],
                    "materials": [
                        {"material_id": p["material_id"], "version": p["version"]}
                        for p in samples.values()
                    ],
                },
                "chapters": [],
            }
        plan = compose(
            model,
            "book_outline",
            "参考所选材料的探索样本拟教材标题与章节；不要安排样本不支持的主题。",
            context
            | {"passages": [{"id": p["id"], "text": p["text"][:1600]} for p in samples.values()]},
            Outline,
        )
        return "awaiting_confirmation", output | {
            "outline": plan.model_dump(),
            "exploration": exploration,
            "chapters": [],
        }

    index = next_index(output)
    title = output["outline"]["chapters"][index]
    chapters = list(output["chapters"])
    page = compile_chapter(model, context, sources, title)
    next_output = dict(output)
    pending = next_output.pop("chapter_retries", None)
    if pending:
        chapters[index] = page
        if pending[1:]:
            next_output["chapter_retries"] = pending[1:]
    else:
        chapters.append(page)
    done = len(chapters) == len(output["outline"]["chapters"]) and not next_output.get(
        "chapter_retries"
    )
    return ("completed" if done else "queued"), next_output | {"chapters": chapters}


def compile_chapter(model, context: dict, sources: list[dict], title: str) -> dict:
    try:
        chapter = compose(
            model,
            "book_chapter",
            "依据本章找到的材料编写正文，并逐字引用支持正文的原文。",
            context | {"chapter": title},
            SourcedText,
        )
    except ModelUnavailable:
        return failed_chapter(title, "本章生成服务暂不可用。")
    except (JSONDecodeError, ValidationError):
        return failed_chapter(title, "本章内容未通过格式核对。")
    try:
        citations = checked_quotes(
            [s.model_dump() for s in chapter.sources], {p["id"]: p for p in sources}
        )
    except ValueError:
        citations = []
    if not citations:
        return failed_chapter(title, "本章引文未通过核对。")
    return {"title": title, "text": chapter.text, "sources": citations}


def failed_chapter(title: str, gap: str) -> dict:
    return {"title": title, "text": "", "sources": [], "gap": gap}
