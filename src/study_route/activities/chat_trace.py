"""Read only the shareable portion of the existing local-chat retrieval receipts."""

import json
import sqlite3
from typing import TYPE_CHECKING

from study_route.runtime import ledger
from study_route.runtime.contracts import ReadScope
from study_route.runtime.gateway import Failure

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


def process(
    db: sqlite3.Connection,
    pid: str,
    tid: str,
    *,
    state: str,
    visible: ReadScope,
    gateway: "ChatGateway | None",
    engine: int,
) -> dict:
    if visible != "visible":
        return {"status": visible, "steps": []}
    pinned = ledger.scope(db, tid) if engine == 2 else None
    if pinned is None or gateway is None or not gateway.model_project(pid):
        return {"status": "unrecorded", "steps": []}
    rows = [
        (row, json.loads(row["checkpoint"]) if row["state"] == "completed" else [])
        for row in ledger.search_rows(db, tid)
    ]
    try:
        # Verify precisely what the shared ledger persisted; do not rerank or return the
        # text/metadata from model checkpoints, or present raw queries as public reasoning.
        checked_read(db, pid, tid, gateway, pinned, [ref for _, refs in rows for ref in refs])
        steps = []
        seen: set[tuple[str, str, str]] = set()
        count = 0
        for row, refs in rows:
            reused = row["step"] == "search.seed" and row["attempts"] == 0
            if not reused:
                count += 1
            new_refs = []
            for ref in refs:
                identity = (ref["material_id"], ref["version"], ref["passage_id"])
                if identity not in seen:
                    new_refs.append(ref)
                    seen.add(identity)
            if reused:
                status = "reused"
            elif row["state"] == "completed":
                status = "found" if new_refs else "repeated" if refs else "empty"
            elif state in {"queued", "running"}:
                status = "running"
            else:
                status = "failed" if state == "failed" else "unfinished"
            steps.append(
                {
                    "kind": "reused" if reused else "initial" if count == 1 else "followup",
                    "status": status,
                    "attempts": row["attempts"],
                    "sources": [public_reference(ref) for ref in new_refs],
                }
            )
        return {"status": "recorded", "steps": steps}
    except Failure:
        return {"status": "unavailable", "steps": []}


def public_reference(ref: dict) -> dict:
    # The short source excerpt is a search hit, not a citation from the published answer.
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
