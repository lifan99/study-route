"""Explicit local provider routes. Installing a manifest performs no network requests."""

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from study_route.runtime.contracts import ReasoningEffort

from .model import ModelUnavailable, check_endpoint, provider_reasoning_efforts
from .runtime import OpenAICompatibleModel

Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
TASKS = {
    "study",
    "activity_chat",
    "learning_lesson",
    "quiz_question",
    "solve_plan",
    "solve_step",
    "research_plan",
    "research_section",
    "book_outline",
    "book_chapter",
    "note_rewrite",
    "teaching_diagram",
    "audio_overview",
}


class Provider(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    model: str = Field(min_length=1, max_length=128)
    reasoning_effort: ReasoningEffort | None = None
    key_env: Annotated[str, Field(pattern=r"^STUDYROUTE_PROVIDER_[A-Z0-9_]+_KEY$")] | None = None


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    providers: dict[Name, Provider] = Field(min_length=1, max_length=16)
    default: Name
    tasks: dict[Name, Name] = Field(default_factory=dict)


def validate(data) -> Manifest:
    config = Manifest.model_validate(data)
    if {
        config.default,
        *config.tasks.values(),
    } - config.providers.keys() or config.tasks.keys() - TASKS:
        raise ValueError("任务或供应商不在配置清单内")
    for p in config.providers.values():
        try:
            check_endpoint(p.url)
        except ModelUnavailable as exc:
            raise ValueError("供应商地址无效") from exc
        if p.reasoning_effort is not None and p.reasoning_effort not in provider_reasoning_efforts(
            p.url, p.model
        ):
            raise ValueError("This provider route does not support the configured reasoning effort")
    return config


def install(path: Path, data) -> None:
    config = validate(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent, delete=False) as f:
        staged = Path(f.name)
        try:
            f.write(config.model_dump_json(indent=2))
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


class RoutedModel:
    configured = True
    status = "使用显式本地任务路由"

    def __init__(self, config: Manifest, transport=None):
        self.config = config
        self.clients = {
            k: OpenAICompatibleModel(
                base_url=p.url,
                model=p.model,
                api_key=os.environ.get(p.key_env, "") if p.key_env else "",
                transport=transport,
                reasoning_effort=p.reasoning_effort,
            )
            for k, p in config.providers.items()
        }

    def client(self, task):
        return self.clients[self.config.tasks.get(task, self.config.default)]

    def compose(self, *, name, **kwargs):
        return self.client(name).compose(name=name, **kwargs)

    def reply(self, **kwargs):
        return self.client("study").reply(**kwargs)


def load(path: Path, transport=None) -> RoutedModel:
    return RoutedModel(validate(json.loads(path.read_text(encoding="utf8"))), transport)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        install(args.output, json.loads(args.input.read_text(encoding="utf8")))
    except (ValueError, OSError):
        parser.exit(2, "任务配置未通过校验或无法保存，原配置仍可用。\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
