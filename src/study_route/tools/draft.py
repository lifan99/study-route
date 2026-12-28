"""Only structured, bounded feedback may cross a failed draft's lifetime."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

MAX_DRAFT_ISSUES = 12
CitationNumber = Annotated[int, Field(ge=1, le=5)]


class DraftIssue(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    claim: int = Field(ge=1, le=32000)
    reason: Literal[
        "unknown_marker",
        "missing_source",
        "ambiguous_source",
        "wrong_source",
        "negation_changed",
        "unsupported_quantity",
        "incomplete_outline",
    ]
    markers: list[CitationNumber] = Field(default_factory=list, max_length=5)
    candidates: list[CitationNumber] = Field(default_factory=list, max_length=5)
    citation_kinds: list[Literal["material", "file", "page", "summary"]] = Field(
        default_factory=list, max_length=5
    )


issues = TypeAdapter(Annotated[list[DraftIssue], Field(min_length=1, max_length=MAX_DRAFT_ISSUES)])


class InvalidDraft(Exception):
    """Only a read-only draft adapter may request correction, before any effect exists."""

    def __init__(self, problems: list[dict]):
        super().__init__("invalid_draft")
        self.issues = issues.dump_python(
            issues.validate_python(problems, strict=True), exclude_defaults=True
        )
