"""Temporary steps, ordinary questions and native declarations without write authority."""

from typing import Annotated

from pydantic import Field, model_validator

from study_route.runtime.contracts import Questions, WaitQuestion, WireModel

from .catalog import ToolDefinition, ToolFact, ToolInputInvalid, ToolRejected, ToolResult, fields

Label = Annotated[
    str, Field(min_length=1, max_length=80, pattern=r"^[\p{L}\p{N} ，、。？！：）（【】《》()·-]+$")
]


Selector = Annotated[str, Field(min_length=1, max_length=2000)]


class ResumeLearning(WireModel):
    path: Selector = Field(default_factory=str)
    topic: Selector = Field(default_factory=str)
    session: Selector = Field(default_factory=str)


def _normalize_learning(args, context):
    supplied = args.model_dump(exclude_unset=True)
    if any(value not in context.prompt for value in supplied.values()):
        raise ToolInputInvalid("请使用用户明确指定的路径、知识点或会话")
    return supplied


def _handoff_fact(bound, result):
    data = result.information or {}
    refs = data.get("refs", [])
    ready = (
        data.get("state") == "ready"
        and data.get("issue_id")
        and data.get("next") == "answer_pending"
        and len(refs) == 1
        and refs[0].startswith("issue:")
    )
    # Project only a minimal state. Receipt IDs can be arbitrary user input.
    if not ready:
        return ToolFact("learning", "invalid", (), {}, False)
    return ToolFact("learning", "ok", tuple(refs), fields(data, "state", "next"), True)


def learning_definition(dispatch):
    def execute(bound, execution):
        result = execution.handoff(bound, dispatch)
        if wait := result.get("wait"):
            return ToolResult("interaction", wait=wait)
        return ToolResult("interaction", information=result)

    return ToolDefinition(
        name="resume_learning",
        version="1.0.0",
        channel="interaction",
        description="继续已有待答原题。仅填写用户原话中的路径、知识点或会话编号。目标不唯一时等待用户指定，取消任务即关闭交接。仅返回继续入口，答题须在原题页单独提交。登记交接成果用 learning，check 填 resume_learning。",
        parameters=ResumeLearning,
        visible=lambda view: view.may_resume_learning,
        normalize=_normalize_learning,
        restore=lambda args, _: args,
        execute=execute,
        project=_handoff_fact,
    )


class PlanUpdate(WireModel):
    steps: list[Label] = Field(min_length=1, max_length=12)
    reason: Label | None = None


class StepDetail(WireModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    parent: str | None = None
    expected: str = Field(min_length=1, max_length=200)


class NativePlan(PlanUpdate):
    details: list[StepDetail] | None = Field(None, min_length=1, max_length=12)

    @model_validator(mode="after")
    def valid_details(self):
        if self.details is not None:
            if len(self.details) != len(self.steps):
                raise ValueError("步骤说明数量不符")
            seen = set()
            for item in self.details:
                if item.id in seen or (item.parent is not None and item.parent not in seen):
                    raise ValueError("步骤依赖无效")
                seen.add(item.id)
        return self


class Obligation(WireModel):
    quote: str = Field(min_length=1, max_length=2000)
    kind: str = Field(min_length=1, max_length=64)
    check: str = Field(min_length=1, max_length=200)


class Declaration(WireModel):
    items: list[Obligation] = Field(min_length=1, max_length=24)


# Only these codes may outlive a refused proposal. The rejected arguments never do.
GOAL_HINTS = {
    "items": "items 应为非空数组，每项仅含 quote、kind、check 三个非空字符串。",
    "retain": "已登记的每一项必须原样保留，只能增加必要成果。",
    "quote": "每个 quote 必须是 current 中连续、逐字的原话，各项不能重复。",
    "effect_check": "kind 为 effect 时，check 只能填 create、append、overwrite 或 delete。",
}


class InvalidGoal(ToolInputInvalid):
    def __init__(self, issue: str):
        super().__init__(GOAL_HINTS[issue])
        self.issue = issue


def _normalize_goal(args, context):
    quotes = {item.quote for item in args.items}
    if len(quotes) != len(args.items) or any(q not in context.prompt for q in quotes):
        raise InvalidGoal("quote")
    operations = {"create", "append", "overwrite", "delete"}
    if any(i.kind == "effect" and i.check not in operations for i in args.items):
        raise InvalidGoal("effect_check")
    return args.model_dump()


def _declare(bound, execution):
    receipt = execution.interaction(bound.slot, declaration=bound.arguments)
    return ToolResult("interaction", information=receipt)


def _goal_fact(bound, result):
    data = fields(result.information or {}, "revision", "count")
    return ToolFact(
        "goal", result.status, (), data, data.get("count") == len(bound.arguments["items"])
    )


def clarification(catalog, context, question):
    """Bind a trusted adapter's question under the ordinary visibility and slot limits."""
    definition = catalog.get("ask_user")
    if not definition or not question:
        return None
    try:
        bound = catalog.bind(definition, {"questions": [question]}, context)
    except (ToolInputInvalid, ToolRejected):
        return None
    if any(p.tool == bound.tool and p.arguments == bound.arguments for p in context.prior):
        return None
    return bound


def _ask(bound, execution):
    response = execution.interaction(bound.slot)
    if response is None:
        return ToolResult("interaction", wait={"kind": "answer", **bound.arguments})
    return ToolResult(
        "interaction",
        information={"answers": response["answers"], "questions": bound.arguments["questions"]},
    )


def plan_content(arguments):
    """Step meaning survives new call IDs, local labels and changes of explanation."""
    steps = arguments["steps"]
    details = arguments.get("details") or []
    if not details:
        return tuple((step, None, step) for step in steps)
    index = {d["id"]: i for i, d in enumerate(details)}
    return tuple(
        (step, index.get(d.get("parent")), d["expected"])
        for step, d in zip(steps, details, strict=True)
    )


def _plan(bound, execution):
    receipt = execution.interaction(bound.slot, plan=bound.plan_arguments)
    return ToolResult("interaction", information=receipt)


def _question_fact(bound, result):
    info = result.information or {}
    data = fields(info, "answers", "questions")
    return ToolFact("question", result.status, (), data, bool(data.get("answers")))


def _plan_fact(bound, result):
    data = fields(result.information or {}, "revision", "steps")
    return ToolFact("plan", result.status, (), data, data.get("steps") == bound.arguments["steps"])


def _normalize_interaction(args, context):
    if isinstance(args, Questions) and context.view.neutral_question:
        # No help receipt exists for a question. Neither its options nor its
        # identifiers may carry model-authored teaching across this boundary.
        args = Questions(
            questions=[WaitQuestion(question_id="clarify", text=context.view.neutral_question)]
        )
    return args.model_dump(exclude_none=True)


def definitions():
    def tool(name, description, schema, execute, project):
        return ToolDefinition(
            name=name,
            version="1.0.0",
            description=description,
            parameters=schema,
            channel="interaction",
            visible=lambda _: True,
            normalize=_normalize_interaction,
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
            "仅调整显示步骤，不改变必要成果或授权。details 可指定每步 id、前置 parent 和预期成果 expected。",
            NativePlan,
            _plan,
            _plan_fact,
        ),
        ToolDefinition(
            name="declare_goal",
            version="1.0.0",
            description="复合任务可选登记必要成果。各项 quote 不重复，逐字取自当前目标，kind 为 answer、effect、directory 或所需事实类型。check 填验收要求，effect 填实际操作 create、append、overwrite 或 delete，directory 填完整筛选词或 * 表示无筛选。读完整文件用 file_slice，每份文件单列一项，quote 和 check 都只填同一个完整相对路径。其他来源填精确引用标识，段落用 passage: 加段落编号。不得移除已有项，不能据此批准操作。",
            parameters=Declaration,
            channel="interaction",
            visible=lambda view: view.compound,
            normalize=_normalize_goal,
            restore=lambda args, _: args,
            execute=_declare,
            project=_goal_fact,
        ),
    )
