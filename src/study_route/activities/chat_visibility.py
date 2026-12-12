"""Read permissions for saved chat, independent of live model dispatch."""

import json
import sqlite3
from typing import TYPE_CHECKING

from study_route.materials import library
from study_route.runtime import ledger
from study_route.runtime.contracts import Conflict, PublicVisibility, ReadScope
from study_route.runtime.gateway import Failure
from study_route.runtime.tool_budget import GENERAL_TOOL_PROTOCOL

from . import chat_context, chat_evidence, chat_web, tool_scope

if TYPE_CHECKING:
    from .chat_turn import ChatGateway


def editions_visibility(db: sqlite3.Connection, pid: str, editions: dict[str, str]) -> ReadScope:
    # Classify a replacement even if the storage cleanup removed the old version.
    current = library.current_versions(db, pid, list(editions))
    if not editions.keys() <= current.keys():
        return "unavailable"
    if any(current[mid] != version for mid, version in editions.items()):
        return "version_changed"
    return "visible"


def runtime_visibility(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    sources: list[dict],
    *,
    chat_gateway: "ChatGateway | None",
    gateway_version: int | None,
) -> PublicVisibility:
    pid, tid = row["project_id"], row["id"]
    pinned = ledger.scope(db, tid)
    if pinned is None:
        return PublicVisibility("unavailable")
    editions = json.loads(pinned["editions"])
    if chat_gateway is None or (editions and gateway_version != row["capability_version"]):
        return PublicVisibility("unavailable")
    try:
        verified = chat_gateway.guard(db, pid, tid, check_memory=False, action="history")
    except Failure:
        if editions:
            state = editions_visibility(db, pid, editions)
            if state == "version_changed":
                return PublicVisibility(state)
        return PublicVisibility("unavailable")
    if verified is not None:
        if verified != editions:
            return PublicVisibility("unavailable")
        editions = verified
    else:
        if editions and (
            not chat_gateway.model_project(pid)
            or not editions.keys() <= chat_gateway.model_materials.get(pid, frozenset())
        ):
            return PublicVisibility("unavailable")
        state = editions_visibility(db, pid, editions)
        if state != "visible":
            return PublicVisibility(state)
    if (
        pinned["route_id"] == chat_gateway.route_id
        and chat_gateway.tool_protocol_version == GENERAL_TOOL_PROTOCOL
    ):
        try:
            authority = tool_scope.pin(db, pid, tid, chat_gateway.model.route_id)
        except Failure:
            return PublicVisibility("unavailable")
        return PublicVisibility(citations_valid=chat_evidence.matches_saved(db, authority, row))
    external = json.loads(row["external_sources"])
    if external:
        if sources or editions:
            return PublicVisibility(citations_valid=False)
        hits = chat_web.completed_hits(db, tid)
        return PublicVisibility(citations_valid=chat_web.matches_public(external, hits))
    if not sources:
        return PublicVisibility()
    try:
        cited = chat_context.checked_citations(db, pid, editions, sources)
    except Conflict:
        return PublicVisibility(citations_valid=False)

    # Recheck the full fingerprint of cited passages only. A stale search hit
    # that was never used by the answer must not hide a still-valid citation.
    def key(ref: dict) -> tuple[str, str, str]:
        return ref["material_id"], ref["version"], ref["passage_id"]

    saved = {key(ref): ref for ref in ledger.evidence(db, tid)}
    return PublicVisibility(citations_valid=all(saved.get(key(ref)) == ref for ref, _ in cited))
