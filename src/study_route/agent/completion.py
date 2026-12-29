"""Evidence checks for the proposed answer. No storage, dispatch or authorization."""

import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from study_route.runtime.file_requests import (
    DefinitionInsertion,
    FieldReplacement,
    FieldRequest,
    LiteralEdit,
    field_request,
    literal_edit,
)
from study_route.tools.catalog import ToolFact

Quote = Annotated[str, Field(min_length=1, max_length=2000)]


class Conclusion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    quote: Quote
    status: Literal["done", "missing", "partial", "wait"]


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    revision: int = Field(default=1, ge=1)
    items: list[Conclusion] = Field(max_length=24)
    missing: list[Quote] = Field(max_length=24)


@dataclass(frozen=True)
class Decision:
    state: Literal["complete", "continue", "partial", "wait"]
    missing: tuple[str, ...] = ()
    reason: str | None = None


def directory_complete(facts: tuple[ToolFact, ...], name: str) -> bool:
    """Use one live scope. A terminal page never proves coverage on its own."""
    total = None
    cursor = 0
    seen = set()
    for fact in facts:
        page = fact.data
        if fact.kind != "directory" or page.get("name") != name:
            continue
        if fact.status not in ("ok", "empty") or page["offset"] != cursor:
            return False
        total = page["total"] if total is None else total
        if total != page["total"]:
            return False
        seen.update(f["id"] for f in page["files"])
        cursor += len(page["files"])
        if len(seen) != cursor or cursor > total:
            return False
        if fact.complete:
            return page["next_offset"] is None and cursor == total
        if page["next_offset"] != cursor or not page["files"]:
            return False
    return False


def _requires_review(goal, facts):
    return bool(
        goal.get("compound")
        or goal.get("items")
        or goal.get("required_effects")
        or any(e["revision"] == goal["revision"] for e in goal.get("effects", ()))
        or any(f.kind == "effect" for f in facts)
    )


def _available(goal):
    return bool(goal.get("original_allowed", True) and goal.get("original"))


def review_input(goal: dict, facts: tuple[ToolFact, ...], *, declarations=()) -> dict | None:
    """Only authorized facts from the final window. Reuse tool_results for source text."""
    if not _available(goal):
        return None
    return {
        "original": goal["original"],
        "current": goal.get("current", goal["original"]),
        "revision": goal.get("revision", 1),
        # Quotes have an independent source in the user goal. A model's kind and
        # check can contain arbitrary private text from a now-retired input node.
        "items": [
            item if item in declarations else {"quote": item["quote"]}
            for item in goal.get("items", ())
            if item["quote"] in goal.get("current", goal["original"])
        ],
        "review_required": _requires_review(goal, facts),
        "verified": [
            dict(
                kind=f.kind,
                status=f.status,
                complete=f.complete,
                data=f.data if f.kind == "effect" and f.status == "applied" else {},
            )
            for f in facts
        ],
    }


def _matches(required, fact):
    return (
        fact.kind == "effect"
        and fact.status == "applied"
        and fact.complete
        and fact.refs == ("effect:" + required["effect_id"],)
        and all(
            required[key] == fact.data.get(key)
            for key in ("area", "target", "operation", "version")
        )
    )


def _declares_action(item, request, receipt):
    if item["check"] != request["operation"] and (
        not receipt or item["check"] != receipt["operation"]
    ):
        return False
    # Declarations are verbatim spans. The host strips sentence endings when
    # extracting a request. Normalize only for matching, never for authorization.
    quote = item["quote"].rstrip("。！! ").strip()
    action = request["quote"].rstrip("。！! ").strip()
    return bool(quote and action and (quote in action or action in quote))


def _effect_links(goal, facts):
    """Match host requests to current receipts before considering the model's labels."""
    revision = goal.get("revision", 1)
    receipts = goal.get("effects", ())
    # A declined draft is not an applied effect. Match every decision once
    # to the private, live proof for this revision, never to an assertion of success.
    if goal.get("declined", {}) is None:
        return None
    declined = {"declined:" + eid: indices for eid, indices in goal.get("declined", {}).items()}
    closed = []
    writes = []
    for f in facts:
        if f.kind != "effect":
            continue
        if f.status == "rejected":
            if f.complete or f.data or len(f.refs) != 1 or f.refs[0] not in declined:
                return None
            closed.append(declined.pop(f.refs[0]))
        else:
            writes.append(f)
    if declined:
        return None
    if any(not any(_matches(e, f) for e in receipts) for f in writes):
        return None
    verified = [e for e in receipts if any(_matches(e, f) for f in writes)]
    if any(e["revision"] == revision and e not in verified for e in receipts):
        return None
    # A receipt can satisfy a host constraint and its corresponding declaration,
    # never two independent constraints or two independent declarations.
    pending = []
    matched = []
    for index, request in enumerate(goal.get("required_effects", ())):
        candidates = [e for e in verified if e["effect_id"] in request["candidates"]]
        if not candidates:
            alternatives = [indices for indices in closed if index in indices]
            if request["candidates"] or len(alternatives) > 1:
                return None
            if alternatives:
                closed.remove(alternatives[0])
            else:
                pending.append(request)
                matched.append((request, None))
            continue
        if len(candidates) != 1:
            return None
        receipt = candidates[0]
        verified.remove(receipt)
        matched.append((request, receipt))
    # An unmatched receipt may be the very operation reported as missing.
    if pending and (verified or goal.get("declined")):
        return None
    return tuple(pending), matched


def operation_states(goal: dict, facts: tuple[ToolFact, ...]) -> list[dict]:
    """Project the same proof used for completion, without private targets or receipt IDs."""
    requests = goal.get("required_effects", ())
    if not requests:
        return []
    current = goal["current"]
    links = _effect_links(goal, facts)
    status = {}
    if links is not None:
        status = {id(request): "applied" if receipt else "pending" for request, receipt in links[1]}
    offsets = {}
    states = []
    for request in requests:
        quote = request["quote"]
        start = current.find(quote, offsets.get(quote, 0))
        # Some earlier obligations are normalized or expanded from a list.
        # A missing verbatim match must not manufacture a span.
        item = dict(
            area=request["area"],
            operation=request["operation"],
            status=status.get(id(request), "declined" if links is not None else "unverified"),
        )
        if start >= 0:
            offsets[quote] = start + len(quote)
            item["span"] = [start, offsets[quote]]
        states.append(item)
    return states


def pending_effects(goal, facts) -> tuple[dict, ...] | None:
    """Unattempted requests only. None means an operation could not be reconciled."""
    links = _effect_links(goal, facts)
    if links is None:
        return None
    pending, matched = links
    return pending if _declared_actions_match(goal, matched) else None


def _declared_actions_match(goal, pairs) -> bool:
    matched = list(pairs)
    for item in goal.get("items", ()):
        if item["kind"] != "effect":
            continue
        pair = next(((r, e) for r, e in matched if _declares_action(item, r, e)), None)
        if pair is None:
            return False
        matched.remove(pair)
    return True


def _applied_effect(goal: dict, facts: tuple[ToolFact, ...]) -> dict | None:
    """One live operation for this revision, even without a parsed imperative."""
    if (
        not _available(goal)
        or goal.get("needs_input")
        or goal.get("declined")
        or len(goal.get("effects", ())) != 1
        or len(goal.get("required_effects", ())) > 1
        or any(f.kind == "wait" for f in facts)
    ):
        return None
    effect = goal["effects"][0]
    if effect["revision"] != goal["revision"] or (
        goal.get("required_effects")
        and goal["required_effects"][0]["candidates"] != [effect["effect_id"]]
    ):
        return None
    links = _effect_links(goal, facts)
    if links is None or links[0]:
        return None
    return effect


def applied_file(goal: dict, facts: tuple[ToolFact, ...]) -> dict | None:
    """Single live file receipt for this revision, independent of semantic completion."""
    effect = _applied_effect(goal, facts)
    if (
        effect
        and effect["area"] == "file"
        and effect["operation"] in ("create", "append", "overwrite")
    ):
        return effect
    return None


@dataclass(frozen=True, repr=False)
class SaveStatus:
    text: str
    copy_target: str | None = None


def save_status(goal: dict, facts: tuple[ToolFact, ...]) -> SaveStatus | None:
    """Use the approved copy name or a neutral receipt, never a model's label."""
    effect = _applied_effect(goal, facts)
    if not effect or effect["operation"] not in ("create", "append", "overwrite"):
        return None
    if effect["area"] == "file":
        if effect.get("saved_as"):
            return SaveStatus(f"已另存为{effect['target']}。", copy_target=effect["target"])
        return SaveStatus("文件已保存。")
    if effect["area"] in ("workspace_memory", "personal_memory"):
        return SaveStatus("偏好已保存。")
    return None


def created_file(goal: dict, facts: tuple[ToolFact, ...]) -> str | None:
    """One matched creation proves the save, never the contents of the file."""
    effect = applied_file(goal, facts)
    if (
        effect
        and effect["operation"] == "create"
        and goal.get("required_effects")
        and pending_effects(goal, facts) == ()
    ):
        return effect["target"]
    return None


def saved_answer_blocker(goal: dict, facts: tuple[ToolFact, ...], draft: dict) -> str | None:
    """None permits independent source review only. Never log a draft or its quotes."""
    effect = applied_file(goal, facts)
    if not effect or effect["operation"] != "create" or not goal.get("required_effects"):
        return "effect_unproven"
    if draft.get("kind") != "answer" or draft.get("partial"):
        return "answer_incomplete"
    if not draft.get("citations"):
        return "citations_missing"
    if goal["current"] != goal["original"] or "directory" in goal:
        return "goal_mismatch"
    (request,) = goal["required_effects"]
    if (
        request["operation"] != "create"
        or effect["target"] not in request["quote"]
        or request["quote"] not in goal["current"]
    ):
        return "target_mismatch"
    items = goal.get("items", ())
    actions = [i for i in items if i["kind"] != "answer"]
    if actions:
        if len(actions) != 1 or actions[0]["kind"] != "effect":
            return "extra_obligation"
        # A shorter verbatim span must still identify the complete, unique target
        # in this save clause. A generic verb or a comparison never suffices.
        quote = actions[0]["quote"].rstrip("。！! ").strip()
        if quote != request["quote"] and not (
            effect["target"] in quote and matches_action(goal["current"], request, quote)
        ):
            return "declaration_mismatch"
    try:
        review = Review.model_validate(draft.get("review"))
    except ValidationError:
        return "review_invalid"
    if review.revision != goal["revision"]:
        return "review_stale"
    expected = {i["quote"] for i in items} or {goal["current"]}
    if (
        len(review.items) != len(expected)
        or {i.quote for i in review.items if i.status == "done"} != expected
        or any(q in goal["current"] for q in review.missing)
    ):
        return "review_incomplete"
    return None


def _literal_request(
    goal: dict, *, include_field=False
) -> LiteralEdit | FieldReplacement | DefinitionInsertion | FieldRequest | None:
    """Only a single, unchanged user instruction can close without a model reply."""
    if (
        "directory" in goal
        or not goal.get("original_allowed")
        or goal["current"] != goal["original"]
        or len(goal.get("required_effects", ())) != 1
    ):
        return None
    edit = literal_edit(goal["current"])
    if edit is None and include_field:
        edit = field_request(goal["current"])
    (request,) = goal["required_effects"]
    if not edit or request["area"] != "file" or request["operation"] != edit.operation:
        return None
    return edit


def selected_field(field, results, revision, *, window=None) -> str | None:
    """Use only the latest intact clarification in this revision.

    A fresh proposal also requires a visible answer in its fitted model window.
    Local verification of an applied overwrite runs before retiring its inputs.
    """
    for entry in reversed(results):
        if entry.revision != revision or entry.bound.tool != "ask_user":
            continue
        if not entry.fact.complete or entry.fact.status != "ok":
            return None
        if window is not None and (
            entry.node not in window.parents
            or entry.fact not in window.facts
            or entry.observation not in window.packet["tool_results"]
        ):
            return None
        return field.answer(entry.fact.data)
    return None


def matches_field_write(prompt, results, revision, bound) -> bool:
    if bound.tool != "write_file" or not (field := field_request(prompt)):
        return False
    args = bound.arguments
    return (
        args["path"] == field.path
        and not args.get("citations")
        and selected_field(field, results, revision) == args["content"]
    )


def single_edit(
    goal: dict, facts: tuple[ToolFact, ...]
) -> tuple[LiteralEdit | FieldReplacement | DefinitionInsertion | FieldRequest, dict] | None:
    """A full literal instruction can account for exactly one matching write."""
    # The full user instruction and the approved operation take precedence
    # over a model's label (including "answer" or the pre-collision operation).
    if (edit := _literal_request(goal, include_field=True)) and (
        effect := applied_file(goal, facts)
    ):
        return edit, effect
    return None


@dataclass(frozen=True)
class Delivery:
    text: str
    reason: Literal["partial"] | None = None


def verify_edit(
    edit: LiteralEdit | FieldReplacement | DefinitionInsertion,
    target: str,
    delta: str,
    published: str,
    *,
    previous_digest: str | None = None,
    sources: tuple[dict, ...] = (),
) -> Delivery:
    """Use the committed target for the reply, and the user's text as ground truth."""
    copy = edit.path is not None and target != edit.path
    if isinstance(edit, DefinitionInsertion):
        if (
            not copy
            and previous_digest
            and len(sources) == 1
            and "passage_id" in sources[0]
            and (verified := edit.candidate(delta, previous_digest, sources[0]["quote"]))
            and verified[0] == published
        ):
            return Delivery("文件已保存，新增定义与引句逐字一致，其他内容未改动。")
        return Delivery("文件已保存，但新增定义或原文格式尚未核实。", "partial")
    if isinstance(edit, FieldReplacement):
        matches = edit.matches(published, previous_digest) if previous_digest else None
        if matches is None:
            return Delivery("文件已保存，原件或修改目标尚未核实。", "partial")
        matches = matches and not copy and published == delta
    else:
        matches = edit.matches(delta, published)
    if not matches:
        location = f"副本已保存为《{target}》" if copy else "文件已保存"
        return Delivery(f"{location}，但写入结果未满足指定的内容或格式要求。", "partial")
    if edit.operation == "append":
        return Delivery("已在文件末尾按要求追加一行，内容已核对。")
    if copy:
        return Delivery(f"已按你的选择另存为《{target}》，内容已核对。")
    return Delivery(f"文件已保存为《{target}》，内容已核对。")


def confirmed_files(goal, facts) -> tuple[str, ...]:
    """Return distinct published file names, never a count of tool calls."""
    requests = goal.get("required_effects", ())
    effects = goal.get("effects", ())
    if (
        len(requests) < 2
        or len(effects) != len(requests)
        or not _available(goal)
        or goal.get("declined")
        or goal.get("needs_input")
        or any(f.kind == "wait" for f in facts)
        or any(r["area"] != "file" or r["operation"] != "create" for r in requests)
        or any(
            e["area"] != "file"
            or e["revision"] != goal["revision"]
            or e["operation"] not in ("create", "overwrite")
            for e in effects
        )
        or len({e["target"] for e in effects}) != len(effects)
        or pending_effects(goal, facts) != ()
    ):
        return ()
    return tuple(e["target"] for e in effects)


def unattempted_save(goal, facts) -> str | None:
    """Only the absence of *all* write slots across the task proves no attempt."""
    if (
        not _available(goal)
        or goal.get("write_attempted") is not False
        or goal.get("needs_input")
        or goal.get("effects")
        or goal.get("declined") != {}
        or len(goal.get("required_effects", ())) != 1
        or any(f.kind in {"wait", "effect"} for f in facts)
    ):
        return None
    (request,) = goal["required_effects"]
    if (
        request["area"] == "file"
        and request["operation"] == "create"
        and pending_effects(goal, facts) == (request,)
        and matches_action(goal["current"], request, request["quote"])
    ):
        return request["quote"]
    return None


def file_gap(goal, facts, *, invalid_draft: bool) -> Delivery | None:
    """Report reconciled writes only. Unknown and refused operations are not failures."""
    if not goal.get("original_allowed") or goal.get("declined") != {}:
        return None
    if not goal["effects"] and invalid_draft:
        return Delivery("草稿的引用或内容未通过核对，文件未保存。", "partial")
    requests = goal["required_effects"]
    if not requests or any(r["area"] != "file" or r["operation"] != "create" for r in requests):
        return None
    pending = pending_effects(goal, facts)
    if not pending:
        return None
    saved = len(requests) - len(pending)
    if saved:
        return Delivery(
            f"已核实保存 {saved} 份文件，另有 {len(pending)} 份尚未确认保存。请查看保存回执。",
            "partial",
        )
    if not goal["effects"]:
        return Delivery("本次没有保存文件。", "partial")
    return None


_CANCELED_SAVE = Delivery("按你的选择取消了保存，原件未变。")


def _canceled_save(goal: dict) -> Delivery:
    if goal.get("declined_creation"):
        return Delivery("按你的选择取消了保存。")
    return _CANCELED_SAVE


def literal_refusal(goal, facts) -> Delivery | None:
    """A verified rejection settles the sole requested edit, even after reading the file."""
    if (
        not goal.get("declined")
        or len(goal["declined"]) != 1
        or goal["effects"]
        or goal.get("needs_input")
        or any(f.kind == "wait" for f in facts)
        or not _literal_request(goal, include_field=True)
    ):
        return None
    # A declined single field, like a literal edit, needs no further proposal.
    # The runtime revalidated the original version. Only the matching decision
    # and its live tool fact can close this request, never a denied retry.
    links = _effect_links(goal, facts)
    return _canceled_save(goal) if links and not links[0] else None


def single_file_refusal(goal: dict) -> bool:
    """Limit independent delivery to one decision. Only declined_delivery proves it."""
    return (
        len(goal.get("declined") or ()) == 1
        and not goal["effects"]
        and len(goal["required_effects"]) <= 1
        and sum(item["kind"] == "effect" for item in goal.get("items", ())) <= 1
    )


def declined_delivery(goal, facts) -> Delivery | None:
    """A verified refusal closes the proposal, but cannot count as a saved file."""
    if (
        not goal.get("declined")
        or not _available(goal)
        or goal.get("needs_input")
        or any(f.kind == "wait" for f in facts)
    ):
        return None
    requests = goal["required_effects"]
    links = _effect_links(goal, facts)
    if links is None or links[0]:
        return None
    # No open requests. Only here may a declaration name an operation
    # closed by refusal. It still cannot match a receipt in pending_effects.
    matched = links[1]
    closed = [(r, None) for r in requests if not any(r is m for m, _ in matched)]
    accounted = _declared_actions_match(goal, matched + closed)
    if not requests or not accounted:
        # The live decision proves the single refusal independently of how the
        # model described the task. An unmatched declaration stays incomplete.
        if single_file_refusal(goal):
            return Delivery("已按你的选择取消这次文件操作。", None if accounted else "partial")
        return None
    if any(r["area"] != "file" or r["operation"] == "delete" for r in requests):
        return Delivery("未执行你拒绝的操作。", "partial")
    saved = len(goal["effects"])
    canceled = len(goal["declined"])
    if (
        saved + canceled != len(requests)
        or "directory" in goal
        or any(item["kind"] not in ("answer", "effect") for item in goal.get("items", ()))
    ):
        return Delivery("未执行你拒绝的操作，其余要求尚未全部核实。", "partial")
    if saved:
        return Delivery(
            f"已核实保存 {saved} 份文件，另有 {canceled} 份已按你的选择取消保存。", "partial"
        )
    return _canceled_save(goal)


def refusal_only(goal: dict, receipt: Delivery, rules: dict) -> Delivery:
    """A decision on a file alone cannot account for an independent answer."""
    requests = goal.get("required_effects", ())
    if not requests:
        # We know the decision, but cannot subtract an unbound request
        # from the user's words to prove that this was the entire task.
        return Delivery(receipt.text + "\n尚不能确认答复是否完整。", "partial")
    remainder = goal["current"]
    for request in requests:
        remainder = remainder.replace(request["quote"], "", 1)
    if (
        rules.get("examples") == "requested"
        or any(item["kind"] == "answer" for item in goal.get("items", ()))
        or re.search(r"\w", remainder)
    ):
        return Delivery(receipt.text + "\n其余要求的文字答复尚未交付。", "partial")
    return receipt


def standalone_question(goal: dict, draft: dict) -> bool:
    """A source lookup cannot settle another deliverable or a declared gap."""
    return not (
        goal.get("items")
        or goal.get("required_effects")
        or goal.get("effects")
        or (draft.get("review") or {}).get("missing")
    )


def reviewed_answer(
    goal: dict,
    draft: dict,
    text: str,
    *,
    absence_verified: bool,
    review_gap: bool,
    limitation: str,
    receipt: Delivery | None,
    unread: str | None,
) -> Delivery:
    """Resolve a cited answer once. An omission can settle only the question it answers."""
    resolved = absence_verified and standalone_question(goal, draft)
    gap = review_gap or (draft["partial"] and not resolved)
    parts = [receipt.text] if receipt else []
    parts.append(text)
    if gap:
        parts.append(limitation)
    if unread:
        parts.append(unread)
    incomplete = gap or unread or (receipt and receipt.reason)
    return Delivery("\n".join(parts), "partial" if incomplete else None)


def receipt_text(goal: dict, facts: tuple[ToolFact, ...]) -> str | None:
    """A named deletion has no body to verify. A write never proves its contents."""
    required = goal.get("required_effects")
    if (
        not _available(goal)
        or not required
        or goal.get("needs_input")
        or goal.get("declined")
        or "directory" in goal
        or any(item["kind"] != "effect" for item in goal.get("items", ()))
        or any(f.kind == "wait" for f in facts)
        or pending_effects(goal, facts) != ()
    ):
        return None
    # Only the host's matched clauses can account for the current request.
    # An omitted method or follow-up still leaves words outside those clauses.
    remaining = goal.get("current", goal["original"]).strip()
    for request in required:
        quote = request["quote"]
        if request["operation"] != "delete" or not remaining.startswith(quote):
            return None
        remaining = remaining[len(quote) :].lstrip(" ，。；、,;\n！!")
    return None if remaining else "已按要求完成操作。"


def _file_complete(item, facts):
    """A terminal slice proves only its own end, not a whole file."""
    path = item["check"]
    # File obligations quote exactly one relative path, including its directories.
    if path != item["quote"]:
        return False
    cursor = 0
    identity = None
    for fact in facts:
        data = fact.data
        if fact.kind != "file_slice" or data.get("path") != path:
            continue
        key = f"{data['file_id']}:{data['version']}"
        if data["offset"] == 0 and identity == key:
            # A preview followed by a new full window is valid only for
            # the same immutable file. Never join two editions or paths.
            cursor = 0
        size = len(data["text"])
        if (
            fact.status not in ("ok", "empty")
            or identity not in (None, key)
            or data["offset"] != cursor
            or f"file:{key}" not in fact.refs
            or (size and f"slice:{key}:{cursor}:{size}" not in fact.refs)
        ):
            return False
        identity = key
        cursor += size
        if fact.complete:
            return data["next_offset"] is None
        if not size or data["next_offset"] != cursor:
            return False
    return False


def _page_observed(check, facts):
    """Join only visible, validated windows of the same authorized text page."""
    pages = {}
    for fact in facts:
        if fact.kind != "material_page" or fact.status not in ("ok", "text"):
            continue
        data = fact.data
        # Pre-pagination text reads always started at zero. Keep their saved receipts intact.
        start = data.get("offset", 0)
        if start == 0 and fact.complete and check in fact.refs:
            return True
        if fact.status != "text" or not data.get("passage_count"):
            continue
        ref = data["page_ref"]
        key = (ref["material_id"], ref["version"], ref["page"])
        pages.setdefault(key, []).append((start, fact))
    for windows in pages.values():
        cursor, matched = 0, False
        # The cursor is the length of the covered prefix, independent of read order.
        for start, window in sorted(windows, key=lambda item: item[0]):
            if start > cursor:
                break
            cursor = max(cursor, start + window.data["passage_count"])
            matched |= check in window.refs
            if window.complete and matched:
                return True
    return False


def _observed(item, facts):
    kind, check = item["kind"], item["check"]
    if kind == "directory":
        return directory_complete(facts, "" if check == "*" else check)
    if kind == "file_slice":
        return _file_complete(item, facts)
    if kind == "material_page":
        return _page_observed(check, facts)
    return any(
        f.kind == kind and f.status in ("found", "ok", "text") and f.complete and check in f.refs
        for f in facts
    )


def matches_action(current, request, quote):
    """Match a unique omission only against the final action, not preceding comparisons."""
    clause = re.split(r"[，。；,;\n]", request["quote"])[-1].strip()
    quote = quote.rstrip("。！! ").strip()
    return (
        request["quote"] in current
        and bool(quote)
        and quote in clause
        and current.find(quote) == current.rfind(quote)
    )


def assess(goal: dict, facts: tuple[ToolFact, ...], review: dict | None) -> Decision:
    """The host supplies the validated answer and live facts, never a plan's checkmarks."""
    partial = Decision("partial")
    if not _available(goal):
        return partial
    if goal.get("needs_input") or any(f.kind == "wait" for f in facts):
        return Decision("wait")
    # A missing or mismatched receipt must never lead to a second write or a
    # new self-assessment. A request alone may still be waiting for input.
    pending = pending_effects(goal, facts)
    if (pending is None or (pending and goal.get("insufficient"))) and (
        goal.get("effects")
        or goal.get("declined", {}) is None
        or any(f.kind == "effect" for f in facts)
    ):
        return Decision("partial", reason="effect_unproven")
    if goal.get("insufficient"):
        return partial if goal.get("corrected") or goal.get("exhausted") else Decision("continue")

    items = goal.get("items", [])
    current = goal.get("current", goal["original"])
    missing = []
    conclusions = {}
    # A declined preview is closed, never an invitation to reassess the write.
    unreported = partial if goal.get("declined") else Decision("partial", reason="review_missing")
    invalid = partial if goal.get("declined") else Decision("partial", reason="review_invalid")
    if review is not None:
        try:
            checked = Review.model_validate(review)
        except ValidationError:
            return invalid
        if checked.revision != goal.get("revision", 1):
            return invalid
        if any(q not in current for q in checked.missing):
            return Decision("wait")
        conclusions = {x.quote: x.status for x in checked.items}
        if len(conclusions) != len(checked.items) or any(q not in current for q in conclusions):
            return invalid
        if "wait" in conclusions.values():
            return Decision("wait")
        if "partial" in conclusions.values():
            # A cited draft may describe the work done while explicitly naming
            # an unattempted save. Only that exact open clause may continue.
            # A missing receipt, a refusal or a general "partial" is not a retry.
            open_saves = {
                r["quote"].rstrip("。！! ").strip()
                for r in pending or ()
                if r.get("area") == "file" and r["operation"] == "create"
            }
            if (
                not pending
                or len(open_saves) != len(pending)
                or {q.rstrip("。！! ").strip() for q in checked.missing} != open_saves
                or "missing" in conclusions.values()
            ):
                return partial
        missing.extend(q for q, status in conclusions.items() if status == "missing")
        missing.extend(checked.missing)
    # Never infer permission to retry from a missing receipt. The model must
    # explicitly identify each open clause, with no ambiguity about its target.
    if pending is None or any(
        not any(matches_action(current, request, q) for q in missing) for request in pending
    ):
        return Decision("partial", reason="effect_unproven")
    if review is None and _requires_review(goal, facts):
        return unreported
    if review is not None and not items and not conclusions and not missing:
        return unreported

    needs_review = False
    if "directory" in goal and not directory_complete(facts, goal["directory"]):
        missing.append(current)
    handoffs = dict(goal.get("handoffs", {}))
    for item in items:
        kind, quote = item["kind"], item["quote"]
        omitted = quote not in conclusions
        if kind == "learning":
            refs = handoffs.pop(item["check"], None)
            if not refs or not any(
                f.kind == kind and f.status == "ok" and f.complete and f.refs == tuple(refs)
                for f in facts
            ):
                return Decision("partial", reason="evidence_gap")
        elif kind == "answer":
            if omitted:
                missing.append(quote)
            continue
        elif kind != "effect" and not _observed(item, facts):
            if not omitted and quote not in missing and kind != "directory":
                return Decision("partial", reason="evidence_gap")
            missing.append(quote)
            continue
        if omitted:
            needs_review = True
    if missing:
        # A declaration may span the whole task. Even the host's write request
        # can include preceding comparison clauses. Only suppress a gap that
        # points unambiguously to the final, confirmed action clause.
        closed = [r for r in goal.get("required_effects", ()) if r not in pending]
        remaining = tuple(
            q
            for q in dict.fromkeys(missing)
            if not any(matches_action(current, r, q) for r in closed)
        )
        if not remaining:
            return unreported
        return Decision(
            "partial" if goal.get("exhausted") or goal.get("corrected") else "continue",
            remaining,
            reason="work_missing",
        )
    if needs_review:
        return unreported
    if goal.get("compound") and not items:
        return partial
    if not goal.get("answer", "").strip() or goal.get("partial"):
        return partial
    return Decision("complete")
