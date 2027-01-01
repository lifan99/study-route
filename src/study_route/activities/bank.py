"""Import a reviewed question file into the same bank used by Quiz and Practice."""

import csv
import io
import json
from itertools import islice
from pathlib import Path
from uuid import uuid4

from openpyxl import load_workbook
from pydantic import BaseModel, Field

from study_route.activities import previews, review
from study_route.activities.quiz import Identifier, QuestionType, Text
from study_route.materials.containers import check_container
from study_route.turns import questions, store


class Card(BaseModel):
    prompt: Text
    question_type: QuestionType
    explanation: str = Field(max_length=2000, default="")
    tags: list[Identifier] = Field(max_length=32)
    options: list[Text] = Field(max_length=4)
    answers: list[Text] = Field(max_length=12)


class Import(BaseModel):
    cards: list[Card] = Field(min_length=1, max_length=500)
    token: str = Field(pattern="^[0-9a-f]{64}$")


def read_rows(name, raw):
    ext = Path(name).suffix.lower()
    if ext == ".xlsx":
        check_container(raw, "xlsx")
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=False)
        try:
            if len(wb.worksheets) != 1:
                raise ValueError("请每次导入一张工作表")
            sheet = wb.active
            if sheet.max_column and sheet.max_column > 6:
                raise ValueError("表头列数过多")
            return list(islice(sheet.values, 502))
        finally:
            wb.close()
    if ext not in (".csv", ".tsv", ".txt"):
        raise ValueError("请选择 CSV、TSV、制表文本或 XLSX")
    try:
        return list(
            islice(
                csv.reader(
                    io.StringIO(raw.decode("utf-8-sig"), newline=""),
                    delimiter="," if ext == ".csv" else "\t",
                    strict=True,
                ),
                502,
            )
        )
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("表格文本格式无效") from exc


def _answer_key(kind, answers):
    # Only fill-in answers are case-insensitive in the stored grading key.
    if kind == "fill_in_blank":
        return [value.strip().casefold() for value in answers]
    return answers


def _check_grading(db, oid, cards):
    """A repeated question can gain tags, but its original scoring must still apply."""
    first = {}
    for line, card in enumerate(cards, 2):
        kind = card["question_type"]
        if kind not in ("choice", "concept", "fill_in_blank"):
            continue
        key = kind, card["prompt"]
        if key in first:
            previous, earlier = first[key]
            origin = f"第 {previous} 行"
            options, answers = earlier["options"], earlier["answers"]
        else:
            first[key] = line, card
            row = db.execute(
                """SELECT q.public_fields, q.grading
                   FROM imported_cards i JOIN study_questions q ON q.id=i.question_id
                   WHERE i.objective_id=? AND i.kind=? AND i.prompt=?""",
                (oid, *key),
            ).fetchone()
            if not row:
                continue
            origin = "题库记录"
            choices = json.loads(row["public_fields"]).get("options", {})
            options = [choices[k] for k in "ABCD"] if kind == "choice" else []
            answers = json.loads(row["grading"])["answers"]

        if card["options"] != options:
            field = "选项内容或顺序"
        elif _answer_key(kind, card["answers"]) != _answer_key(kind, answers):
            field = "答案"
        else:
            continue
        raise questions.SubmissionConflict(
            f"第 {line} 行的{field}与{origin}不一致。整批未导入，请核对后重新上传。"
        )


def preview(db, pid, oid, name, raw):
    questions.objective_for(db, store.get_project(db, pid), oid)
    if len(raw) > 2 * 1024**2:
        raise ValueError("文件超过 2 MiB")
    rows = read_rows(name, raw)
    if not 2 <= len(rows) <= 501:
        raise ValueError("每批需要 1 到 500 道题")
    header = rows[0]
    if len(set(header)) != len(header) or not {"prompt", "question_type"} <= set(header) <= set(
        Card.model_fields
    ):
        raise ValueError("题表的表头无效")
    cards = []
    for index, row in enumerate(rows[1:], 2):
        try:
            data = {
                k: str(v).strip() if v is not None else "" for k, v in zip(header, row, strict=True)
            }
            for k in ("answers", "options", "tags"):
                data[k] = [x.strip() for x in data.get(k, "").split("|") if x.strip()]
            card = Card.model_validate(data)
            kind = card.question_type
            if kind == "choice" and (
                len(set(card.options)) != 4
                or len(card.answers) != 1
                or card.answers[0] not in list("ABCD")
            ):
                raise ValueError()
            if kind != "choice" and card.options:
                raise ValueError()
            if kind == "concept" and card.answers not in (["true"], ["false"]):
                raise ValueError()
            if kind == "fill_in_blank" and (
                not card.answers or card.prompt.count("____") != len(card.answers)
            ):
                raise ValueError()
            cards.append(card.model_dump())
        except ValueError as exc:
            raise ValueError(f"第 {index} 行题面、题型或答案无效") from exc
    _check_grading(db, oid, cards)
    return {"cards": cards, "token": previews.sign(db, ["import", pid, oid], 1, cards)}


def confirm(db, pid, oid, body):
    questions.objective_for(db, store.get_project(db, pid), oid)
    cards = [c.model_dump() for c in body.cards]
    fresh = previews.accept(db, ["import", pid, oid], 1, cards, body.token, 1)
    if not fresh:
        return json.loads(
            db.execute("SELECT result FROM bank_batches WHERE token=?", (body.token,)).fetchone()[0]
        )
    # Another batch may have been confirmed after preview. Recheck under the write lock.
    _check_grading(db, oid, cards)
    paper = db.execute(
        "SELECT quiz_id FROM imported_papers WHERE objective_id=?", (oid,)
    ).fetchone()
    qz = paper[0] if paper else uuid4().hex
    if not paper:
        db.execute(
            "INSERT INTO quiz_sets VALUES(?,?,?,?,?)",
            (qz, pid, oid, uuid4().hex, store.encode({"difficulty": "medium", "material_ids": []})),
        )
        db.execute("INSERT INTO imported_papers VALUES(?,?)", (oid, qz))
    result = {}
    for card in body.cards:
        row = db.execute(
            "SELECT question_id,tags,explanation FROM imported_cards WHERE objective_id=? AND kind=? AND prompt=?",
            (oid, card.question_type, card.prompt),
        ).fetchone()
        if row:
            qid, tags, exp = row
            tags = sorted(set(json.loads(tags)) | set(card.tags))
            db.execute(
                "UPDATE imported_cards SET tags=? WHERE question_id=?", (store.encode(tags), qid)
            )
        else:
            qid = uuid4().hex
            tags = sorted(set(card.tags))
            exp = card.explanation
            fields = (
                {"options": dict(zip("ABCD", card.options, strict=True))} if card.options else {}
            )
            db.execute(
                """INSERT INTO study_questions(id,objective_id,prompt,question_type,purpose,public_fields,grading) VALUES(?,?,?,?,'practice',?,?)""",
                (
                    qid,
                    oid,
                    card.prompt,
                    card.question_type,
                    store.encode(fields),
                    store.encode({"answers": card.answers, "rubric": exp, "sources": []}),
                ),
            )
            db.execute(
                "INSERT INTO quiz_items SELECT ?,count(*),? FROM quiz_items WHERE quiz_id=?",
                (qz, qid, qz),
            )
            db.execute(
                "INSERT INTO imported_cards VALUES(?,?,?,?,?,?)",
                (qid, oid, card.question_type, card.prompt, store.encode(tags), exp),
            )
        result[qid] = {"question_id": qid, "tags": tags, "explanation": exp}
    receipt = {"quiz_id": qz, "cards": list(result.values())}
    db.execute("INSERT INTO bank_batches VALUES(?,?)", (body.token, store.encode(receipt)))
    return receipt


def recall(db, pid, oid):
    questions.objective_for(db, store.get_project(db, pid), oid)
    grouped = {}
    for qid, when, score, status in db.execute(
        """SELECT question_id,submitted_at,json_extract(result,'$.score'),json_extract(result,'$.status') FROM study_turns WHERE project_id=? AND objective_id=? AND state='completed' AND question_id IS NOT NULL ORDER BY submitted_at,seq""",
        (pid, oid),
    ):
        if score in ("correct", "incorrect"):
            quality = 0.0 if score == "incorrect" else 1.0 if status == "independent" else 0.4
            grouped.setdefault(qid, []).append((when, quality, quality == 0.4))
    return sorted(
        (
            {"question_id": qid, "due": review.schedule("memory", events, 0.9)[0]}
            for qid, events in grouped.items()
        ),
        key=lambda x: x["due"],
    )
