"""Import an explicitly selected CSL-JSON bibliography without fetching its sources."""

import hashlib
import json
import sqlite3
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from study_route.turns import store
from study_route.turns.questions import SubmissionConflict


class ReferenceItem(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)
    id: str | int
    type: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=2000)


class ImportReferences(BaseModel):
    source: str = Field(min_length=1, max_length=160)
    items: list[ReferenceItem] = Field(min_length=1, max_length=100)


def read_file(source: str, raw: bytes) -> ImportReferences:
    if len(raw) > 512 * 1024:
        raise ValueError("参考文件超过 512 KiB")

    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("参考条目含重复字段")
        return obj

    try:
        items = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
        return ImportReferences(source=source, items=items)
    except (UnicodeError, ValidationError, json.JSONDecodeError, RecursionError):
        raise ValueError("需要 UTF-8 CSL-JSON 数组，每条含原 ID、类型和标题") from None


def save(db: sqlite3.Connection, project_id: str, batch: ImportReferences) -> dict[str, int]:
    store.get_project(db, project_id)
    if len(batch.model_dump_json().encode()) > 512 * 1024:
        raise ValueError("参考条目批次超过 512 KiB")
    created = 0
    source = batch.source.strip()
    if not source:
        raise ValueError("请注明来源库")
    for item in batch.items:
        if not str(item.id).strip() or not item.title.strip() or not item.type.strip():
            raise ValueError("条目需要编号、类型和标题")
        key = hashlib.sha256(store.encode([source, str(item.id)]).encode()).hexdigest()
        spec = {"source": source, "item": item.model_dump(mode="json")}
        prior = db.execute(
            "SELECT spec FROM organizer_records WHERE project_id=? AND category='references' AND request_id=?",
            (project_id, key),
        ).fetchone()
        if prior:
            if json.loads(prior[0]) != spec:
                raise SubmissionConflict("同一来源的参考条目已变更，请核对版本")
        else:
            db.execute(
                "INSERT INTO organizer_records VALUES(?,?,'references',?,?,'active')",
                (uuid4().hex, project_id, key, store.encode(spec)),
            )
            created += 1
    return {"received": len(batch.items), "created": created}
