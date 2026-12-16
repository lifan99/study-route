"""Evidence-only local retrieval for an authorized project and its pinned editions."""

import hashlib
import json
import sqlite3

from . import library
from .quotes import source_reference


class ScopeChanged(ValueError):
    """A selected edition or saved passage can no longer be used for this turn."""


def pin_scope(
    db: sqlite3.Connection,
    project_id: str,
    material_ids: list[str],
    requested_editions: dict[str, str] | None,
) -> dict[str, str]:
    """Resolve only the selected materials in the server-authorized project at admission."""
    if requested_editions is None:
        requested_editions = dict(
            db.execute(
                """SELECT id,version FROM current_materials
                   WHERE project_id=? AND id IN (SELECT value FROM json_each(?))""",
                (project_id, json.dumps(material_ids)),
            )
        )
    if set(material_ids) != requested_editions.keys():
        raise ScopeChanged("所选资料或版本与本回合范围不符。")
    check_scope(db, project_id, requested_editions)
    return dict(requested_editions)


def check_scope(db: sqlite3.Connection, project_id: str, editions: dict[str, str]) -> None:
    """Recheck visibility, active source membership and version through the library."""
    if isinstance(editions, library.LibraryEditions):
        matched = dict(
            db.execute(
                """SELECT m.id,v.version FROM materials m JOIN json_each(?) j ON j.key=m.id
          JOIN material_versions v ON v.material_id=m.id AND v.version=j.value WHERE m.library_id IS NOT NULL""",
                (json.dumps(editions),),
            )
        )
        if matched != editions:
            raise ScopeChanged("原始版本已不可用")
        return
    if editions != library.current_versions(db, project_id, list(editions)):
        raise ScopeChanged("所选资料已不可用或版本已改变。")


def reference(passage: dict) -> dict:
    text = passage["text"]
    # The excerpt identifies a hit to readers. The digest also protects its omitted suffix.
    return source_reference(passage) | {
        "summary": text[:96],
        "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _read_candidates(
    db: sqlite3.Connection, project_id: str, material_ids: list[str], hits: list[dict]
) -> list[dict]:
    passages = library.read_passages(db, project_id, material_ids, hits)
    if len(passages) != len(hits):
        # Partial evidence after a revocation or parser change must not look like a weak result.
        raise ScopeChanged("部分原文、解析或引用资格已改变。")
    return passages


def search(
    db: sqlite3.Connection, project_id: str, editions: dict[str, str], query: str
) -> list[dict]:
    """Rank eligible passages in SQLite and return bounded, JSON-serializable references."""
    check_scope(db, project_id, editions)
    if not editions:
        return []
    from langchain_core.documents import Document
    from rag_tool import EvidenceRetriever

    selected = list(editions)
    if isinstance(editions, library.LibraryEditions):
        project_id = editions

    def lookup(terms: str) -> list[Document]:
        hits = library.search_candidates(db, project_id, selected, terms, editions=editions)
        refs = (reference(row) for row in _read_candidates(db, project_id, selected, hits))
        return [
            Document(id=ref["passage_id"], page_content=ref["summary"], metadata=ref)
            for ref in refs
        ]

    # This explicitly registered local FTS retriever never opens an embedding or tracing service.
    docs = EvidenceRetriever(lookup=lookup).search_local(query)
    check_scope(db, project_id, editions)
    return [doc.metadata for doc in docs]


def read_evidence(
    db: sqlite3.Connection, project_id: str, editions: dict[str, str], refs: list[dict]
) -> list[dict]:
    """Reopen exactly the saved order, validating current authorization, location and full text."""
    check_scope(db, project_id, editions)
    hits = []
    for ref in refs:
        material_id, version = ref.get("material_id"), ref.get("version")
        if material_id not in editions or editions[material_id] != version:
            raise ScopeChanged("引用不属于本回合获准的资料版本。")
        hits.append({"id": ref.get("passage_id"), "material_id": material_id, "version": version})
    owner = editions if isinstance(editions, library.LibraryEditions) else project_id
    passages = _read_candidates(db, owner, list(editions), hits)
    verified = []
    for ref, passage in zip(refs, passages, strict=True):
        if reference(passage) != ref:
            raise ScopeChanged("原文、解析或引用位置与检查点不符。")
        verified.append(ref | {"text": passage["text"]})
    return verified
