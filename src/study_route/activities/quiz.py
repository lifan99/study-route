"""Build a bounded quiz from the project's eligible source passages; publish the set atomically."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from study_route.agent.model import ModelUnavailable, before_model_call
from study_route.api.schemas import QuestionCard
from study_route.materials import library
from study_route.materials.quotes import original_quote, source_reference
from study_route.turns import questions, store
from study_route.turns.basis import read_frozen_sources

QuestionType = Literal["choice", "concept", "fill_in_blank", "short_answer", "written", "coding"]
Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Text = Annotated[str, Field(min_length=1, max_length=2000)]


class QuizRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: Identifier
    objective_id: Identifier
    material_ids: list[Identifier] = Field(min_length=1, max_length=32)
    count: int = Field(ge=1, le=24)
    difficulty: Literal["easy", "medium", "hard"]
    question_types: list[QuestionType] = Field(min_length=1, max_length=6)
    template_material_id: Identifier | None = None


class QuizSet(BaseModel):
    id: str
    objective_id: str
    difficulty: str
    material_ids: list[str]
    questions: list[QuestionCard]


class QuestionDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    prompt: Text
    options: list[Text] = Field(max_length=4)
    answers: list[Text] = Field(max_length=12)
    rubric: Text
    source_id: Identifier
    quote: Text


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS imported_papers(objective_id TEXT PRIMARY KEY REFERENCES study_objectives(id),quiz_id TEXT REFERENCES quiz_sets(id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS imported_cards(question_id TEXT PRIMARY KEY REFERENCES study_questions(id),objective_id TEXT REFERENCES study_objectives(id),kind TEXT,prompt TEXT,tags TEXT,explanation TEXT,UNIQUE(objective_id,kind,prompt))"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS bank_batches(token TEXT PRIMARY KEY,result TEXT)")
    conn.execute("""CREATE TABLE IF NOT EXISTS quiz_sets(
        id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),
        objective_id TEXT NOT NULL REFERENCES study_objectives(id),request_id TEXT NOT NULL,
        specification TEXT NOT NULL, UNIQUE(project_id,request_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS quiz_items(
        quiz_id TEXT NOT NULL REFERENCES quiz_sets(id),position INTEGER NOT NULL,
        question_id TEXT NOT NULL UNIQUE REFERENCES study_questions(id),PRIMARY KEY(quiz_id,position))""")


def read_set(conn: sqlite3.Connection, project_id: str, quiz_id: str) -> dict:
    row = conn.execute(
        "SELECT * FROM quiz_sets WHERE project_id=? AND id=?", (project_id, quiz_id)
    ).fetchone()
    if row is None:
        raise KeyError("找不到这套题")
    request = json.loads(row["specification"])
    items = conn.execute(
        "SELECT question_id FROM quiz_items WHERE quiz_id=? ORDER BY position", (quiz_id,)
    )
    return {
        "id": quiz_id,
        "objective_id": row["objective_id"],
        "difficulty": request["difficulty"],
        "material_ids": request["material_ids"],
        "questions": [
            questions.public_card(conn, row["objective_id"], i["question_id"]) for i in items
        ],
    }


def _replay(conn, project_id, request_id, spec):
    row = conn.execute(
        "SELECT id,specification FROM quiz_sets WHERE project_id=? AND request_id=?",
        (project_id, request_id),
    ).fetchone()
    if row is None:
        return None
    if row["specification"] != spec:
        raise questions.SubmissionConflict("同一组卷编号的目标、选材或题型已改变")
    return read_set(conn, project_id, row["id"])


def _validate(kind, draft, passages):
    source = next((p for p in passages if p["id"] == draft.source_id), None)
    quote = original_quote(source["text"], draft.quote) if source else None
    if not quote:
        raise ValueError("出题引句无法回到本轮材料")
    options = {}
    answers = draft.answers
    if kind == "choice":
        if (
            len(set(draft.options)) != 4
            or len(answers) != 1
            or answers[0] not in ("A", "B", "C", "D")
        ):
            raise ValueError("选择题需要四个不同选项和有效答案键")
        options = dict(zip("ABCD", draft.options, strict=True))
    elif draft.options:
        raise ValueError("此题型无法使用选项")
    elif kind == "concept" and answers not in (["true"], ["false"]):
        raise ValueError("判断题需要明确的真或假")
    elif kind == "fill_in_blank" and (not answers or draft.prompt.count("____") != len(answers)):
        raise ValueError("填空位置与答案数量不符")
    rules = {
        "answers": answers,
        "rubric": draft.rubric,
        "sources": [source_reference(source) | {"quote": quote}],
    }
    return draft.prompt, ({"options": options} if options else {}), rules


def _generate(model, kind, context, passages):
    if not callable(getattr(model, "compose", None)):
        raise ModelUnavailable("当前模型尚未配置出题能力")
    inputs = context | {"question_type": kind}
    for attempt in range(2):
        try:
            response = model.compose(
                name="quiz_question",
                instructions=(
                    "按给定目标、题型、难度和材料出一道题。仿题采用模板结构、另拟内容。"
                    "只在题面呈现条件。选择题按 A 至 D 给四项，判断题答案为 true 或 false，填空用 ____ 按顺序标注。"
                    "书面和编程题给私有评价要点。引用所给材料中的原句及来源标识。"
                ),
                context=inputs,
                schema=QuestionDraft.model_json_schema(),
            )
            draft = QuestionDraft.model_validate(response)
            return _validate(kind, draft, passages)
        except (ValidationError, ValueError) as exc:
            if attempt:
                raise ValueError("题型、答案或原文依据未通过两次核对，本次组卷未签发") from None
            inputs = inputs | {
                "repair": "请复核字段、选项、空位及原文引句。"
                if isinstance(exc, ValidationError)
                else str(exc)
            }
    raise AssertionError("unreachable")


def create_set(
    connect: Callable[[], sqlite3.Connection],
    model,
    project_id: str,
    request: QuizRequest,
    *,
    origin: dict | None = None,
    basis: list[dict] | None = None,
    authorize: Callable[[sqlite3.Connection], None] | None = None,
) -> dict:
    selected = sorted(set(request.material_ids))
    spec = store.encode(request.model_dump() | {"material_ids": selected, "origin": origin})
    with closing(connect()) as conn:
        with conn:
            conn.execute("BEGIN")
            project = store.get_project(conn, project_id)
            objective = questions.objective_for(conn, project, request.objective_id)
            if existing := _replay(conn, project_id, request.request_id, spec):
                return existing
            if authorize:
                authorize(conn)
            allowed = {m["id"]: m["version"] for m in library.list_materials(conn, project_id)}
            required = set(selected)
            if request.template_material_id:
                required.add(request.template_material_id)
            if not required <= allowed.keys():
                raise KeyError("题组材料不在本项目中")
            editions = {mid: allowed[mid] for mid in required}
            passages = (
                read_frozen_sources(conn, project_id, selected, basis)
                if basis is not None
                else library.search(conn, project_id, selected, objective["goal"])
            )
            if not passages:
                raise ValueError("所选材料缺少可用于本目标的出题依据")
            template = []
            if request.template_material_id:
                template = library.eligible_excerpt(conn, project_id, request.template_material_id)
                if not template:
                    raise ValueError("模板缺少可读取的题目")
                if basis is not None and not {p["id"] for p in template} <= {
                    p["id"] for p in passages
                }:
                    raise ValueError("模板超出此次练习的原文范围")
        inputs = {
            "goal": objective["goal"],
            "difficulty": request.difficulty,
            "passages": [{"id": p["id"], "text": p["text"][:1600]} for p in passages],
            "template": [p["text"][:1600] for p in template],
        }
        plan = [
            request.question_types[i % len(request.question_types)] for i in range(request.count)
        ]
        generated = []

        def guard():
            with closing(connect()) as reader:
                reader.execute("BEGIN")
                authorize(reader)
                if not read_frozen_sources(reader, project_id, selected, basis):
                    raise ValueError("练习原据已改变")

        token = before_model_call.set(guard) if authorize else None
        try:
            for position, kind in enumerate(plan):
                prompt, fields, rules = _generate(
                    model,
                    kind,
                    inputs
                    | {
                        "position": position + 1,
                        "total": len(plan),
                        "previous_questions": [q[1] for q in generated],
                    },
                    passages,
                )
                generated.append((kind, prompt, fields, rules))
        finally:
            if token is not None:
                before_model_call.reset(token)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if existing := _replay(conn, project_id, request.request_id, spec):
                return existing
            if authorize:
                authorize(conn)
            current = {m["id"]: m["version"] for m in library.list_materials(conn, project_id)}
            if any(current.get(mid) != version for mid, version in editions.items()):
                raise questions.SubmissionConflict("组卷过程中材料版本已改变，请重新生成")
            quiz_id = uuid4().hex
            conn.execute(
                "INSERT INTO quiz_sets VALUES(?,?,?,?,?)",
                (quiz_id, project_id, request.objective_id, request.request_id, spec),
            )
            for position, (kind, prompt, fields, rules) in enumerate(generated):
                if not read_frozen_sources(conn, project_id, selected, rules["sources"]):
                    raise questions.SubmissionConflict("题目的材料依据已改变")
                if origin:
                    rules["origin"] = origin
                qid = uuid4().hex
                conn.execute(
                    """INSERT INTO study_questions(id,objective_id,prompt,question_type,
                    purpose,public_fields,grading) VALUES(?,?,?,?,'practice',?,?)""",
                    (
                        qid,
                        request.objective_id,
                        prompt,
                        kind,
                        store.encode(fields),
                        store.encode(rules),
                    ),
                )
                conn.execute("INSERT INTO quiz_items VALUES(?,?,?)", (quiz_id, position, qid))
            return read_set(conn, project_id, quiz_id)
