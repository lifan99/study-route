"""Rebuild typed sources from this turn's immutable evidence and actual model inputs."""

import hashlib
import json
import re
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from study_route.runtime import ledger
from study_route.runtime.contracts import Conflict, Publication
from study_route.runtime.file_requests import DefinitionInsertion, literal_edit
from study_route.runtime.gateway import Failure
from study_route.workspace_files import store as file_store

from . import chat_context, chat_web, tool_scope
from .chat_support import comparison_clauses, names_one_file, shared_entry, supplied_notes
from .tool_scope import ToolScope


class PassageCitation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    passage_id: str = Field(min_length=1, max_length=256)
    quote: str = Field(min_length=1, max_length=1600)


class WebCitation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    web_id: str = Field(min_length=1, max_length=64)
    quote: str = Field(min_length=1, max_length=1200)


class FileCitation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    file_id: str = Field(min_length=1, max_length=128)
    version: int = Field(ge=1)
    offset: int = Field(ge=0)
    quote: str = Field(min_length=1, max_length=1600)


Citation = PassageCitation | WebCitation | FileCitation
_CITATIONS = TypeAdapter(list[Citation])


@dataclass(frozen=True)
class CheckedRefs:
    citations: list[dict]
    sources: list[dict]
    external_sources: list[dict]
    file_sources: list[dict]
    material_required: bool = False
    selected_materials: frozenset[str] = frozenset()
    restricted: bool = True

    def levels(self):
        return {
            ref["citation_index"]: kind
            for refs, kind in ((self.sources, "material"), (self.file_sources, "file"))
            for ref in refs
        } | {ref["citation_index"]: ref["kind"] for ref in self.external_sources}


def _material(db, scope, ctx, editions, saved, citation):
    record = saved.get(citation.passage_id)
    if not record or (ctx.get("source") and ctx["source"]["passage_id"] != citation.passage_id):
        raise Failure("model_output_invalid")
    try:
        ((actual, quote),) = chat_context.checked_citations(
            db, scope.pid, editions, [record | {"quote": citation.quote}], window=1600
        )
    except Conflict:
        raise Failure("model_output_invalid") from None
    if actual != record:
        raise Failure("scope_changed")
    return {k: v for k, v in actual.items() if k not in {"summary", "text_sha256"}} | {
        "quote": quote
    }


def in_window(packet: dict, citations: list[dict]) -> bool:
    """Check canonical quotations against one fitted request, never the turn's union."""
    passages = {p["id"]: p["text"] for p in packet.get("passages", ())}
    web = {hit["id"]: hit["text"] for hit in chat_web.observations(packet)}
    slices = [
        o["data"]
        for o in packet.get("tool_results", ())
        if o["data"].get("kind") == "file" and o["data"].get("text")
    ]
    for citation in citations:
        quote = citation["quote"]
        if "passage_id" in citation:
            if quote not in passages.get(citation["passage_id"], ""):
                return False
        elif "web_id" in citation:
            if quote not in web.get(citation["web_id"], ""):
                return False
        elif not any(
            data["file_id"] == citation["file_id"]
            and data["version"] == citation["version"]
            and (offset := citation["offset"] - data["offset"]) >= 0
            and data["text"].startswith(quote, offset)
            for data in slices
        ):
            return False
    return True


def normalize_file_quotes(packet: dict, citations: list[dict]) -> list[dict]:
    """Correct a final draft's position only within an unambiguous, fully visible file.

    This grants no access. Both review and publication must verify the corrected refs.
    """
    corrected = citations.copy()
    # Keep complete, uniquely located rows as independent anchors.
    rows = []
    passage = [c for c in citations if "passage_id" in c]
    for i, raw in enumerate(citations):
        if "file_id" not in raw:
            continue
        try:
            ref = FileCitation.model_validate(raw)
        except ValidationError:
            continue
        if ref.model_dump() != raw:
            continue
        texts = [
            data["text"]
            for item in packet.get("tool_results", ())
            if (data := item["data"]).get("kind") == "file"
            and isinstance(data.get("text"), str)
            and (data["file_id"], data["version"]) == (ref.file_id, ref.version)
            and item.get("complete")
            and not item.get("truncated")
            and data["offset"] == 0
            and data.get("next_offset") is None
        ]
        if len(texts) != 1:
            continue
        text = texts[0]
        if text.startswith(ref.quote, ref.offset):
            continue
        start = text.find(ref.quote)
        if start < 0 or start != text.rfind(ref.quote):
            continue
        # If the proposed slice overruns the file, require the reported
        # start itself to point into the unique verbatim match.
        length = len(ref.quote)
        if (
            (start == 0 or text[start - 1] == "\n")
            and (start + length == len(text) or text[start + length] == "\n")
            and "\n" not in ref.quote
        ):
            rows.append((start, i, ref))
        if ref.offset + length > len(text) and not start <= ref.offset < start + length:
            continue
        corrected[i] = raw | {"offset": start}
    # A comparison can cite two neighboring rows with two overrun offsets.
    # Require the same complete read, unique lines and a visible source.
    if len(rows) == 2 and len(passage) == 1 and len(citations) == 3:
        try:
            source = PassageCitation.model_validate(passage[0])
        except ValidationError:
            return corrected
        if source.model_dump() != passage[0] or not in_window(packet, passage):
            return corrected
        (a, i, first), (b, j, second) = sorted(rows)
        same_file = (first.file_id, first.version) == (second.file_id, second.version)
        if same_file and a + len(first.quote) + 1 == b:
            corrected[i] = citations[i] | {"offset": a}
            corrected[j] = citations[j] | {"offset": b}
    return corrected


def align_insertion(packet: dict, prompt: str, arguments: dict) -> dict:
    """Restore one adopted quote only if it proves the exact short insertion."""
    citations = arguments.get("citations")
    body = arguments.get("content")
    if (
        arguments.get("operation") != "overwrite"
        or not isinstance(body, str)
        or len(body) > 32000
        or not isinstance(citations, list)
        or len(citations) != 1
        or not isinstance(citations[0], dict)
        or citations[0].keys() != {"passage_id", "quote"}
        or not isinstance(edit := literal_edit(prompt), DefinitionInsertion)
    ):
        return arguments
    # The read and the entire earlier quotation must both be in this window.
    # Approval still checks the actual version, original bytes and live grant.
    originals = [
        row["data"]["text"]
        for row in packet.get("tool_results", ())
        if row["tool"] == "read_file"
        and row["status"] == "ok"
        and row["complete"]
        and not row.get("truncated")
        and row["data"].get("path") == arguments.get("path")
        and row["data"].get("offset") == 0
        and row["data"].get("next_offset") is None
        and row["data"].get("text")
    ]
    (short,) = citations
    texts = [p["text"] for p in packet.get("passages", ()) if p["id"] == short["passage_id"]]
    if len(originals) != 1 or len(texts) != 1:
        return arguments
    digest = hashlib.sha256(originals[0].encode()).hexdigest()
    matches = [
        q
        for q in packet.get("previous_quotes", ())
        if q["passage_id"] == short["passage_id"]
        and q["quote"] in texts[0]
        and (verified := edit.candidate(body, digest, q["quote"]))
        and verified[1] == short["quote"]
        and texts[0].count(verified[1]) == 1
    ]
    return arguments | {"citations": matches} if len(matches) == 1 else arguments


def _visible_named_file(packet: dict) -> dict | None:
    files = [
        (item, data)
        for item in packet.get("tool_results", ())
        if (data := item["data"]).get("kind") == "file"
        and data.get("path")
        and names_one_file(packet["current"], data["path"])
    ]
    if len(files) != 1:
        return None
    item, data = files[0]
    body = data.get("text")
    if (
        not body
        or not item.get("complete")
        or item.get("truncated")
        or data.get("offset") != 0
        or data.get("next_offset") is not None
    ):
        return None
    return data


def explicit_entry(packet: dict) -> tuple[dict, dict, str] | None:
    """Find both halves of a literal lookup without interpreting an uncited draft."""
    if not (data := _visible_named_file(packet)):
        return None
    body = data["text"]
    if supplied_notes(packet["current"]) != body.rstrip("\n"):
        return None
    clauses = comparison_clauses(packet["current"])
    if len(clauses) != 2:
        return None
    question = re.sub(
        r"[《“]?" + re.escape(data["path"]) + r"[》”]?\s*[中里]?", "", clauses[0], count=1
    )
    target = re.fullmatch(
        r"请?(?:对照|核对|查阅)\s*([\w.-]+?)\s*(?:(?:核实|检查)(?:我有没有记错|一下)?)?", clauses[1]
    )
    if not target:
        return None
    matches = []
    for row in packet.get("passages", ()):
        value = shared_entry(question, body, body, row["text"], visible=packet["passages"])
        if value and len(value) <= 1600 and body.count(value) == row["text"].count(value) == 1:
            file = dict(
                file_id=data["file_id"],
                version=data["version"],
                offset=body.index(value),
                quote=value,
            )
            matches.append((file, dict(passage_id=row["id"], quote=value), target[1]))
    return matches[0] if len(matches) == 1 else None


def _quoted_file_ref(packet: dict, passage: dict, text: str) -> dict | None:
    """Bind a verbatim comparison only to one fully visible, named file.

    A stated match isn't evidence. Let ordinary reference validation reopen
    the exact slice before review, and never look for a match outside the turn.
    """
    if not (data := _visible_named_file(packet)):
        return None
    body = data["text"]
    quotes = {
        quote
        for quote in re.findall(r'[“「"]([^”」"\n]{2,1600})[”」"]', text)
        if quote == quote.strip()
        and passage["quote"].count(quote) == 1
        and body.find(quote) >= 0
        and body.find(quote) == body.rfind(quote)
    }
    if len(quotes) != 1:
        return None
    (quote,) = quotes
    return dict(
        file_id=data["file_id"], version=data["version"], offset=body.index(quote), quote=quote
    )


def align_comparison(packet: dict, citations: list[dict], text: str) -> list[dict]:
    """Complete a comparison before review using only already visible evidence."""
    if not re.search(r"比对|对比|对照|比较|核对|核查|校对|相比|跟.+比", packet.get("current", "")):
        return citations
    if len(citations) == 1 and "passage_id" in citations[0] and in_window(packet, citations):
        if extra_ref := _quoted_file_ref(packet, citations[0], text):
            return [*citations, extra_ref]
    if len(citations) != 2:
        return citations
    file = next((c for c in citations if "file_id" in c), None)
    source = next((c for c in citations if "passage_id" in c), None)
    if not file or not source or not in_window(packet, citations):
        return citations
    first = file["quote"]
    for item in packet["tool_results"]:
        row = item["data"]
        if row.get("kind") != "file" or (row["file_id"], row["version"]) != (
            file["file_id"],
            file["version"],
        ):
            continue
        start = file["offset"] - row["offset"]
        if start < 0 or not row["text"].startswith(first, start):
            continue
        rest = row["text"][start + len(first) :]
        if not rest.startswith("\n"):
            continue
        extra, newline, _ = rest[1:].partition("\n")
        if not newline and (
            row.get("next_offset") is not None or not item.get("complete") or item.get("truncated")
        ):
            continue
        boundary = r"(?=$|[。；，！？,;!?\s\[”」]|\.(?!\d))"
        full = first + "\n" + extra
        if (
            not extra.rstrip("。.")
            or len(full) > 1600
            or extra != extra.strip()
            or not re.search(re.escape(extra.rstrip("。.")) + boundary, text)
        ):
            continue
        if not re.search(
            re.escape(first) + r"[。.\n\s]*" + re.escape(extra) + boundary, source["quote"]
        ):
            continue
        return [c | {"quote": full} if c is file else c for c in citations]
    return citations


def verify_refs(
    db, scope: ToolScope, citations: list[dict], *, action="commit", indices=None
) -> CheckedRefs:
    """Resolve model IDs only. File drafts default to live commit permissions.

    Only the trusted publication pipeline supplies original review indices after
    unsupported claims have been removed. Historical reads do not renew grants.
    """
    ctx, verified, seen = tool_scope.require(db, scope, action, ())
    if not isinstance(citations, list) or len(citations) > 5:
        raise Failure("model_output_invalid")
    try:
        proposals = _CITATIONS.validate_python(citations)
    except ValidationError:
        raise Failure("model_output_invalid") from None
    if indices is None:
        indices = list(range(len(proposals)))
    if (
        len(indices) != len(proposals)
        or any(type(i) is not int or i not in range(5) for i in indices)
        or sorted(set(indices)) != indices
    ):
        raise Failure("model_output_invalid")
    saved = (
        {ref["passage_id"]: ref for ref in ledger.evidence(db, scope.tid)}
        if any(isinstance(c, PassageCitation) for c in proposals)
        else {}
    )
    hits = (
        {hit["id"]: hit for hit in chat_web.completed_hits(db, scope.tid)}
        if any(isinstance(c, WebCitation) for c in proposals)
        else {}
    )
    # Check the same limitation on publication and again on file commit. A
    # valid file slice or web receipt cannot stand in for a requested passage.
    strict = bool(ctx.get("materials_only") or ("materials_only" in ctx and ctx.get("source")))
    if strict and any(not isinstance(c, PassageCitation) for c in proposals):
        raise Failure("model_output_invalid")
    # A positive request permits additional sources but a generated document
    # still needs a material citation. Use the frozen request, not the fact a
    # tool volunteered a search in an otherwise ordinary conversation.
    required = strict or ("materials_only" in ctx and ctx.get("source_required", False))
    checked = CheckedRefs(
        [],
        [],
        [],
        [],
        material_required=required,
        selected_materials=frozenset(ctx["editions"]),
        restricted=strict or "materials_only" not in ctx,
    )
    for i, citation in zip(indices, proposals, strict=True):
        if isinstance(citation, PassageCitation):
            if "passage:" + citation.passage_id not in seen:
                raise Failure("model_output_invalid")
            ref = _material(
                db,
                scope,
                ctx,
                verified if verified is not None else ctx["editions"],
                saved,
                citation,
            )
            destination = checked.sources
        elif isinstance(citation, WebCitation):
            ref = chat_web.verify_snapshot(hits, seen, citation)
            destination = checked.external_sources
        else:
            ref = file_store.verify_slice(db, scope, seen, citation)
            destination = checked.file_sources
        destination.append(ref | {"citation_index": i})
        checked.citations.append(citation.model_dump() | {"quote": ref["quote"]})
    if (
        action == "commit"
        and proposals
        and not checked.sources
        and chat_context.requires_source(db, scope.tid, {})
    ):
        raise Failure("uncited_answer")
    return checked


def publish(db, scope: ToolScope, reply: dict) -> Publication:
    """Re-open all adopted citations after the last model call, inside publication."""
    checked = verify_refs(db, scope, reply["citations"], action="publish", indices=reply["indices"])
    if (
        not checked.citations
        or (reply["material_required"] and not checked.sources)
        or (checked.external_sources and chat_web.contains_model_link(reply["text"]))
    ):
        raise Failure("model_output_invalid")
    return Publication(
        reply["text"], checked.sources, checked.external_sources, checked.file_sources
    )


def matches_saved(db, scope, row):
    """A stored label, page, destination or file version cannot substitute for its receipt."""
    sources, web, files = (
        json.loads(row[name]) for name in ("sources", "external_sources", "file_sources")
    )
    if not (sources or web or files):
        return True
    try:
        refs = sorted(sources + web + files, key=lambda r: r["citation_index"])
        proposals = []
        for ref in refs:
            if "passage_id" in ref:
                keys = ("passage_id", "quote")
            elif "web_id" in ref:
                keys = ("web_id", "quote")
            else:
                keys = ("file_id", "version", "offset", "quote")
            proposals.append({k: ref[k] for k in keys})
        checked = verify_refs(
            db, scope, proposals, action="history", indices=[r["citation_index"] for r in refs]
        )
        return (sources, web, files) == (
            checked.sources,
            checked.external_sources,
            checked.file_sources,
        )
    except (Failure, KeyError, TypeError, ValueError):
        return False
