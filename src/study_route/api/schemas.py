"""Public JSON response models shared by FastAPI and the generated web client."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from study_route.agent.runtime import CoverageLevel, HelpKind, Sufficiency
from study_route.evidence.rules import EvidenceStatus, Reason
from study_route.materials.document import EvidenceUse
from study_route.materials.formats import Preview
from study_route.tutoring import Action, Stage


class ResponseModel(BaseModel):
    # Surface accidental changes instead of silently dropping fields during serialization.
    model_config = ConfigDict(extra="forbid")


class ApiError(ResponseModel):
    detail: str


class ModelStatus(ResponseModel):
    shared_demo: bool = Field(default_factory=bool)
    local_folders_enabled: bool = False
    model_configured: bool
    chat_model_configured: bool
    model: str
    message: str


class Project(ResponseModel):
    id: str
    title: str
    goal: str


class Objective(ResponseModel):
    id: str
    goal: str


class Material(ResponseModel):
    id: str
    name: str
    version: str
    pages: int
    format: str = "pdf"


class MaterialFormats(ResponseModel):
    extensions: list[str]
    previews: dict[str, Preview]


class Locator(BaseModel):
    model_config = ConfigDict(extra="allow")
    unit: Annotated[int, Field(ge=1)]
    kind: str
    label: str


Unit = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


def ordered_box(box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    left, top, right, bottom = box
    if left >= right or top >= bottom:
        raise ValueError("区域须有正的宽度和高度。")
    return box


Box = Annotated[tuple[Unit, Unit, Unit, Unit], AfterValidator(ordered_box)]


class PageIssue(ResponseModel):
    page: Annotated[int, Field(ge=1)]
    kind: Literal[
        "needs_ocr",
        "image",
        "reading_order",
        "table",
        "formula",
        "drawing",
        "encoding",
        "unsupported_layout",
        "legacy",
        "blank",
    ]
    box: Box | None = None
    locator: Locator | None = None
    anchor: str | None = None


class UnitBlock(ResponseModel):
    id: str
    evidence_use: EvidenceUse
    text: str
    kind: str
    locator: Locator | None = None
    box: Box | None = None


class MaterialUnit(ResponseModel):
    unit: int
    blocks: list[UnitBlock]
    issues: list[PageIssue]


class QualityReport(ResponseModel):
    issues: list[PageIssue]
    total: int


class OcrPreview(ResponseModel):
    text: str


class Source(ResponseModel):
    passage_id: str
    material_id: str
    version: str
    page: int
    name: str
    box: Box | None = None
    locator: Locator | None = None
    parser_version: str | None = None
    kind: Literal["text", "table"] | None = None


class Citation(Source):
    quote: str


class CardFields(ResponseModel):
    question_id: str
    objective_id: str
    prompt: str


class TextCard(CardFields):
    question_type: Literal["short_answer", "concept", "fill_in_blank", "written", "coding"]


class ChoiceCard(CardFields):
    question_type: Literal["choice"]
    options: dict[Literal["A", "B", "C", "D"], str]


QuestionCard = Annotated[ChoiceCard | TextCard, Field(discriminator="question_type")]


class Turn(ResponseModel):
    session_id: str | None = None
    learning_path_id: str | None = None
    purpose: Literal["study", "practice"] = "study"
    score: Literal["correct", "incorrect", "unconfirmed"] | None = None
    question_id: str | None = None
    attempt_id: str | None = None
    submitted_at: float | None = None
    next_question_id: str | None = None
    id: str
    submission_id: str
    in_reply_to: str | None
    state: Literal["running", "failed", "completed"]
    answer: str
    material_ids: list[str]
    stage: Stage
    prompt: str
    delivery: Literal["delivered", "uncertain"]
    text: str
    citations: list[Citation]
    retrieved: list[Source]
    support: list[Citation]
    sufficiency: Sufficiency | None
    coverage: CoverageLevel | None = None
    usage: dict[str, int]
    help_kind: HelpKind | None
    status: EvidenceStatus | None
    reason: Reason | None
    evidence_quote: str
    key_hint_ids: list[str]
    next_action: Action | None
    transfer_prompt: str | None
    error: str | None
    error_code: str | None


class Snapshot(ResponseModel):
    objective: Objective
    study_state: Literal["awaiting_answer", "completed", "recovery"]
    question: QuestionCard | None = None
    project: Project
    in_reply_to: str | None
    turns: list[Turn]
    stage: Stage
    prompt: str
