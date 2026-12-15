"""Read only the shareable portion of the existing local-chat retrieval receipts."""

import json
import sqlite3
from typing import TYPE_CHECKING

from study_route.runtime import delivery_issue, ledger
from study_route.runtime.contracts import ReadScope
from study_route.runtime.gateway import Failure
from study_route.workspace_files import store as file_store

from . import chat_web, tool_scope

if TYPE_CHECKING:
    from .chat_turn import ChatGateway


def checked_read(db, pid, tid, gateway, pinned, refs):
    """Verify complete receipt fingerprints for both projections, without reranking."""
    return gateway.read(
        db,
        pid,
        gateway.guard(db, pid, tid, check_memory=False) or json.loads(pinned["editions"]),
        refs,
        for_model=False,
    )


def checked_steps(
    db, pid: str, tid: str, gateway, pinned, *, state="completed", include_reads=True
) -> list[dict]:
    """Validate all fingerprints before deduplication. Never use draft text or rerank."""
    rows = [
        (row, ledger.evidence_refs(row))
        for row in ledger.evidence_rows(db, tid, include_reads=include_reads)
    ]
    checked_read(db, pid, tid, gateway, pinned, [ref for _, refs in rows for ref in refs])
    steps = []
    seen = set()
    searches = 0
    for row, refs in rows:
        if row["step"].startswith("read."):
            kind = "read"
        elif row["step"] == "search.seed" and row["attempts"] == 0:
            kind = "reused"
        else:
            searches += 1
            kind = "initial" if searches == 1 else "followup"

        sources = []
        for ref in refs:
            identity = (ref["material_id"], ref["version"], ref["passage_id"])
            if identity not in seen:
                sources.append(public_reference(ref))
                seen.add(identity)
        if kind == "reused":
            status = "reused"
        elif row["state"] == "completed":
            status = "found" if sources else "repeated" if refs else "empty"
        elif state in {"queued", "running"}:
            status = "running"
        else:
            status = "failed" if state == "failed" else "unfinished"
        steps.append(dict(kind=kind, status=status, attempts=row["attempts"], sources=sources))
    return steps


def _other_reads(db, tid):
    """Use the input union already checked by checked_read, never proposed citations."""
    seen = tool_scope.recorded_refs(db, tid)
    web, files = [], []
    for hit in chat_web.completed_hits(db, tid):
        try:
            quote = chat_web.visible_hit(hit, seen)[:240]
            web.extend(chat_web.cited([{"web_id": hit["id"], "quote": quote}], [hit], typed=True))
        except Failure:
            # Unseen results, including links from a fetched page, are not evidence.
            continue
    slices = [ref for ref in seen if ref.startswith("slice:")]
    if slices:
        scope = tool_scope.stored_scope(db, tid)
        for ref in slices:
            _, fid, version, offset, size = ref.split(":")
            if f"file:{fid}:{version}" not in seen:
                continue
            part = file_store.read_file(db, scope, fid, int(version), int(offset), int(size))
            if len(part.text) == int(size):
                files.append(
                    dict(file_id=fid, path=part.path, version=part.version, offset=part.offset)
                )
    return {
        **({"web_sources": web} if web else {}),
        **({"file_sources": files} if files else {}),
    }


def process(
    db: sqlite3.Connection,
    pid: str,
    tid: str,
    *,
    state: str,
    visible: ReadScope,
    gateway: "ChatGateway | None",
    engine: int,
    reason: str | None = None,
) -> dict:
    if visible != "visible":
        return {"status": visible, "steps": []}
    pinned = ledger.scope(db, tid) if engine == 2 else None
    if pinned is None or gateway is None or not gateway.model_project(pid):
        return {"status": "unrecorded", "steps": []}
    keep_reads = reason == "unverified_evidence" or (
        reason == "budget_exhausted" and delivery_issue.failed_review(db, tid)
    )
    try:
        steps = checked_steps(db, pid, tid, gateway, pinned, state=state, include_reads=keep_reads)
        extra = _other_reads(db, tid) if keep_reads else {}
        return {"status": "recorded", "steps": steps, **extra}
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        return {"status": "unavailable", "steps": []}


def public_reference(ref: dict) -> dict:
    # A source excerpt records a read independently of any published answer.
    keys = (
        "material_id",
        "version",
        "passage_id",
        "name",
        "page",
        "kind",
        "box",
        "parser_version",
        "locator",
    )
    return {k: ref[k] for k in keys if k in ref} | {"quote": ref["summary"]}
