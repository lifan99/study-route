"""Versioned reading positions, margin annotations and revisable notebook blocks."""

import json
import sqlite3
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from study_route.materials import library
from study_route.turns import questions, store

from .quiz import Identifier, Text


class Pointer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    material_id: Identifier
    version: Identifier
    unit: int = Field(ge=1)
    passage_id: Identifier | None = None
    parser: Identifier | None = None


class BookPlace(BaseModel):
    chapter: int = Field(ge=0)


class Display(BaseModel):
    source: Pointer
    objective_id: Identifier
    session_id: Identifier
    open_id: Identifier | None = None


class Block(BaseModel):
    text: str = Field(max_length=16000)
    source: Pointer | None = None


class Page(BaseModel):
    title: Identifier
    blocks: list[Block] = Field(max_length=64)


class Edit(Page):
    revision: int = Field(ge=1)


class Margin(BaseModel):
    source: Pointer
    text: Text


class Rewrite(BaseModel):
    revision: int = Field(ge=1)
    block: int = Field(ge=0)
    instruction: Text


class Rewritten(BaseModel):
    text: str = Field(min_length=1, max_length=16000)


def init_db(db: sqlite3.Connection) -> None:
    for ddl in [
        "CREATE TABLE IF NOT EXISTS book_places(book_id TEXT PRIMARY KEY REFERENCES activity_runs(id),chapter INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS reading_places(project_id TEXT PRIMARY KEY REFERENCES projects(id),source TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS reading_annotations(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),source TEXT NOT NULL,text TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS annotation_matches(id TEXT PRIMARY KEY REFERENCES reading_annotations(id),version TEXT NOT NULL,status TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS annotation_origins(id TEXT PRIMARY KEY REFERENCES reading_annotations(id),source TEXT NOT NULL,quote TEXT NOT NULL)",
        "CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id))",
        "CREATE TABLE IF NOT EXISTS note_editions(note_id TEXT NOT NULL REFERENCES notes(id),revision INTEGER NOT NULL,body TEXT NOT NULL,author TEXT NOT NULL,PRIMARY KEY(note_id,revision))",
    ]:
        db.execute(ddl)


def check_pointer(db, project_id, pointer):
    if pointer.passage_id and pointer.parser is None:
        parser = library.historical_parser(
            db, project_id, pointer.material_id, pointer.version, pointer.unit, pointer.passage_id
        )
        pointer = pointer.model_copy(update={"parser": parser})
    blocks = library.unit_contents(
        db, project_id, pointer.material_id, pointer.version, pointer.unit, parser=pointer.parser
    )
    if pointer.passage_id and not any(p["id"] == pointer.passage_id for p in blocks):
        raise KeyError("选段不在此版材料中")
    return pointer.model_dump(exclude_none=True)


def read_note(db, project_id, nid, revision=None):
    row = db.execute(
        """SELECT e.* FROM notes n JOIN note_editions e ON e.note_id=n.id
        WHERE n.id=? AND n.project_id=? AND (? IS NULL OR e.revision=?) ORDER BY e.revision DESC LIMIT 1""",
        (nid, project_id, revision, revision),
    ).fetchone()
    if row is None:
        raise KeyError("找不到这版笔记")
    return {
        "id": nid,
        "revision": row["revision"],
        "author": row["author"],
        **json.loads(row["body"]),
    }


def save_note(db, project_id, body: Page, nid=None, revision=None, author="learner"):
    store.get_project(db, project_id)
    for b in body.blocks:
        if b.source:
            check_pointer(db, project_id, b.source)
    if nid:
        if read_note(db, project_id, nid)["revision"] != revision:
            raise questions.SubmissionConflict("笔记已有新版本")
    else:
        nid = uuid4().hex
        revision = 0
        db.execute("INSERT INTO notes VALUES(?,?)", (nid, project_id))
    db.execute(
        "INSERT INTO note_editions VALUES(?,?,?,?)",
        (nid, revision + 1, body.model_dump_json(exclude={"revision"}, exclude_none=True), author),
    )
    return read_note(db, project_id, nid)
