"""Known product contracts. Neither a proposal nor an unknown name grants a capability."""

from study_route.agent.chat_model import ChatModelGateway, supports_native
from study_route.tools.searches import chat_tool_catalog

from .observations import linked_calls, position, proposals
from .profile import _digest

# Evidence required even from a synthetic route. Names alone do not grant access.
NATIVE_CHECKS = ("round_trip", "direct_answer", "rejection", "usage", "cancellation")
NATIVE_CATALOG = chat_tool_catalog(None, None)
NATIVE_SPECS = {d.name: d.spec() for d in NATIVE_CATALOG.definitions}


def native_issues(route, *, fixed: bool) -> list[str]:
    missing = [name for name in NATIVE_CHECKS if name not in route.capabilities]
    if fixed:
        # The actual loopback endpoint is validated by offline_guarded and
        # pinned to one worker. This marker is never a live recipient.
        if route.channel != "fixed" or route.endpoint != "https://fixed.invalid/v1":
            missing.append("fixed_route")
    elif route.endpoint and route.model:
        gateway = ChatModelGateway(base_url=route.endpoint, model=route.model)
        if not supports_native(gateway.route_id, gateway.model, gateway.config_revision):
            missing.append("native_route")
    return missing


# Only reviewed versions and channels qualify. Older Facts omit the tool version
# (protocol 3 shipped just 1.0.0), so never default to a future catalog version.
_INITIAL = "1.0.0"
_CONTRACTS = {
    "declare_goal": ("goal", "interaction"),
    "resume_learning": ("learning", "interaction"),
    "ask_user": ("clarification", "interaction"),
    "update_plan": ("planning", "interaction"),
    "search_materials": ("material_body", "local"),
    "read_material_page": ("material_body", "read"),
    "kb_files": ("material_directory", "read"),
    "search_web_summaries": ("web_summary", "external"),
    "web_fetch": ("web_body", "external"),
    "list_files": ("file_directory", "read"),
    "search_files": ("file_search", "read"),
    "read_file": ("file_body", "read"),
    "write_file": ("file_write", "write"),
    "read_memory": ("memory_read", "read"),
    "write_memory": ("memory_write", "write"),
}
# Translate the reviewed catalog channel once. Never normalize observed
# ledger prefixes: only "search" records local material searches.
_REGISTRY = {
    (d.name, d.version): (_CONTRACTS[d.name][0], "search" if d.channel == "local" else d.channel)
    for d in NATIVE_CATALOG.definitions
    if d.version == _INITIAL and d.name in _CONTRACTS and d.channel == _CONTRACTS[d.name][1]
}
TOOLS = frozenset(name for name, _ in _REGISTRY)


def capability(name: str, version: str) -> str | None:
    contract = _REGISTRY.get((name, version))
    return contract[0] if contract else None


def selected(row: dict) -> str | None:
    return capability(row.get("tool"), row.get("version", _INITIAL))


def _prefix(slot: str | None) -> str:
    return (slot or "").partition(".")[0]


def executed(row: dict) -> str | None:
    """An actual tool start needs a matching ledger channel, even on failure."""
    contract = _REGISTRY.get((row.get("tool"), row.get("version", _INITIAL)))
    if not contract or type(row.get("attempts")) is not int or row["attempts"] < 1:
        return None
    effect, prefix = contract
    return effect if _prefix(row.get("step")) == prefix else None


def file_result_matches(arguments, data):
    """Compare the file target, using only registered defaults for omitted fields."""
    fields = NATIVE_CATALOG.get("read_file").parameters.model_fields
    offset = arguments.get("offset", fields["offset"].default)
    limit = arguments.get("limit", fields["limit"].default)
    text = data.get("text")
    end = data.get("next_offset")
    return (
        data.get("kind") == "file"
        and not data.keys() & {"files", "page_ref", "passage_count"}
        and isinstance(data.get("file_id"), str)
        and data["file_id"] == arguments.get("file_id")
        and type(data.get("version")) is int
        and data["version"] == arguments.get("version")
        and type(data.get("offset")) is int
        and data["offset"] == offset
        and isinstance(text, str)
        and type(limit) is int
        and len(text) <= limit
        and (end is None or type(end) is int and end == offset + len(text))
    )


def page_result_matches(arguments, data, editions):
    """The only view substitution is a requested image falling back to text."""
    ref = data.get("page_ref")
    status = data.get("status")
    if ref is None:
        return status == "unavailable" and not data.keys() - {"status", "page_error"}
    if (
        not isinstance(ref, dict)
        or ref.keys() != {"material_id", "version", "page", "view"}
        or data.keys() & {"files", "kind", "file_id", "text"}
        or ref["material_id"] != arguments.get("material_id")
        or type(ref["page"]) is not int
        or ref["page"] != arguments.get("page")
        or not isinstance(ref["version"], str)
        or not ref["version"]
        or editions is None
        or editions.get(ref["material_id"]) != ref["version"]
    ):
        return False
    view = arguments.get("view", "text")
    offset = arguments.get("offset", 0)
    count = data.get("passage_count")
    if offset or data.keys() & {"offset", "next_offset"}:
        end = data.get("next_offset")
        if (
            view != "text"
            or type(offset) is not int
            or offset < 0
            or type(data.get("offset")) is not int
            or data["offset"] != offset
            or type(count) is not int
            or count <= 0
            or "next_offset" not in data
            or data.get("truncated") is not (end is not None)
            or (end is not None and (type(end) is not int or end != offset + count))
        ):
            return False
    if ref["view"] == "image":
        return (
            view == "image"
            and status in (None, "vision_unavailable")
            and "passage_count" not in data
        )
    if ref["view"] != "text" or type(count) is not int or count < 0:
        return False
    if view == "image":
        return status == "vision_unavailable"
    return view == "text" and status == ("text" if count else "no_text")


def page_target(material_id, version, page):
    return _digest([material_id, version, page])


def file_receipt_matches(tool):
    """A legacy empty passage list can prove completion, never the presence of text."""
    if tool.get("hits") != [] or "listing_count" in tool:
        return False
    if "file_has_text" not in tool:
        return tool.get("status") == "empty"
    present = tool["file_has_text"]
    return type(present) is bool and tool.get("status") == ("found" if present else "empty")


def _read_matches(action, tool, proposed):
    name = tool["tool"]
    if name not in ("read_file", "read_material_page"):
        return True
    digests = action.get("read_digests")
    if not isinstance(digests, list) or proposed["arguments_digest"] not in digests:
        return False
    if tool.get("status") in ("unavailable", "denied"):
        return True
    if name == "read_file":
        return file_receipt_matches(tool)
    hits = tool.get("hits")
    if "listing_count" in tool or not isinstance(hits, list):
        return False
    target = action.get("page_target")
    return (
        bool(target)
        and tool.get("status") == ("found" if hits else "empty")
        and all(
            isinstance(hit, dict)
            and hit.get("step") == action["slot"]
            and page_target(hit.get("material_id"), hit.get("version"), hit.get("page")) == target
            for hit in hits
        )
    )


def child_records(f):
    """Missing ordinals cannot turn an indexed decision back into a legacy one."""
    actions = f.product.get("actions", [])
    steps = [row.get("step") for row in actions if row.get("step")]
    return (
        len(set(steps)) != len(steps)
        or any(
            "ordinal" in row or "turn_id" in row or "read_digests" in row
            for row in (*actions, *f.tools)
        )
        or any(
            len(events) > 1 or any("ordinal" in event for event in events)
            for r in f.responses
            if r.get("action") == "use_tool" and (events := r.get("native"))
        )
    )


def matching_action(f, tool):
    """Require one slot, one decision position and its independently observed proposal."""
    slot, key = tool.get("step"), position(tool)
    if not key or not slot:
        return None
    actions = f.product.get("actions", [])
    bound = [a for a in actions if a.get("slot") == slot or position(a) == key]
    if len(bound) != 1:
        return None
    action = bound[0]
    if (
        action.get("slot") != slot
        or position(action) != key
        or action.get("action") != "use_tool"
        or action.get("tool") != tool.get("tool")
        or action.get("goal_revision") != tool.get("goal_revision")
        or action.get("version", _INITIAL) != tool.get("version", _INITIAL)
    ):
        return None
    step, ordinal, ref = key
    group = [a for a in actions if a.get("step") == step]
    starts = [t for t in f.tools if t.get("plan_step") == step]
    if not child_records(f):
        if len(group) != 1 or len(starts) != 1:
            return None
        # Early single-action snapshots predate physical call keys. Where a key
        # exists, an older schema still cannot excuse a mismatched generation.
        if not any(row.get("call_key") for row in (*f.sent, *f.responses)):
            return action
        matches = [p for _, r in linked_calls(f) if r["step_id"] == step for p in proposals(r)]
        if (
            len(matches) != 1
            or position(matches[0]) != key
            or matches[0]["tool"] != tool.get("tool")
        ):
            return None
        return action
    if (
        not ref
        or "ordinal" not in action
        or "ordinal" not in tool
        or tool.get("turn_id") != f.run_id
        or action.get("turn_id") != f.run_id
        or sum(position(a) is not None and position(a)[2] == ref for a in actions) != 1
    ):
        return None
    if [a.get("slot") for a in group if a.get("action") == "use_tool"] != [
        t.get("step") for t in starts
    ]:
        return None
    matches = [r for _, r in linked_calls(f) if r.get("step_id") == step]
    if len(matches) != 1 or matches[0].get("goal_revision") != action.get("goal_revision"):
        return None
    proposed = proposals(matches[0])
    if (
        [position(p) for p in proposed] != [position(a) for a in group]
        or ordinal >= len(proposed)
        or proposed[ordinal]["tool"] != tool.get("tool")
        or not _read_matches(action, tool, proposed[ordinal])
    ):
        return None
    return action


def receipt(f, effect: str, count: int | None) -> bool | None:
    """Verify a completed, uniquely bound slot. Body/bytes are checked separately."""
    actions = f.product.get("actions", [])
    dispatched = [a for a in actions if a.get("action") == "use_tool"]
    attempts = [t for t in f.tools if t.get("attempts")]
    prefixes = {prefix for name, prefix in _REGISTRY.values() if name == effect}
    if effect == "file_write" and count is not None:
        # The write ledger records actual starts even for an unfamiliar version.
        # A proposal alone cannot establish a duplicate.
        total = sum(t["attempts"] for t in attempts if _prefix(t.get("step")) == "write")
        if total > count or len(f.delivery.get("effects", [])) > count:
            return False
    # Do not join a verified slot to a window that might have come from
    # an unknown slot on the same channel, even if both actions were reads.
    if any(_prefix(t.get("step")) in prefixes and not executed(t) for t in attempts) or any(
        _prefix(a.get("slot")) in prefixes and selected(a) is None for a in dispatched
    ):
        return None
    rows = [t for t in attempts if selected(t) == effect]
    starts = [a for a in dispatched if selected(a) == effect]
    if not rows and not starts:
        return None if any(selected(t) is None for t in f.tools) else False
    # Count every claimed slot, so an unrelated completed read cannot cover
    # the loss of the target read's receipt, even when the window survived.
    if (
        f.product.get("receipt_state") != "recorded"
        or [a.get("slot") for a in starts] != [t.get("step") for t in rows]
        or len({t.get("step") for t in rows}) != len(rows)
    ):
        return None
    for t in rows:
        if executed(t) != effect or t.get("state") != "completed" or not matching_action(f, t):
            return None
        if effect == "file_write":
            if (
                t.get("status") != "applied"
                or not t.get("effect_id")
                # _write verifies the target file, version and operation against
                # this same, unique delivery effect. Another ID is not proof.
                or [e.get("effect_id") for e in f.delivery.get("effects", [])] != [t["effect_id"]]
            ):
                return None
        elif effect in ("web_summary", "material_body"):
            hits = t.get("hits")
            if not isinstance(hits, list) or t.get("status") != ("found" if hits else "empty"):
                return None
        elif effect == "file_body":
            if not file_receipt_matches(t):
                return None
        elif effect == "web_body":
            if t.get("status") != "unavailable":
                return None
        elif effect in ("material_directory", "file_directory") and "listing_count" in t:
            size = t["listing_count"]
            if (
                type(size) is not int
                or size < 0
                or t.get("status") != ("found" if size else "empty")
            ):
                return None
        elif t.get("status") != "empty" or t.get("hits") != []:
            # Legacy directory reads return an explicit empty passage list.
            return None
    return count is None or sum(t["attempts"] for t in rows) == count
