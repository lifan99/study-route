"""Project only registered facts into bounded native model windows."""

from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from study_route.tools import BoundTool, library_tools
from study_route.tools.catalog import ToolFact

_OBSERVATION_LIMIT = 4096


def fact_observation(bound: BoundTool, fact: ToolFact) -> dict:
    """Only domain data goes on the wire. Dependency IDs may include private receipts."""
    item = dict(
        tool=bound.tool,
        slot=bound.slot,
        kind=fact.kind,
        status=fact.status,
        complete=fact.complete,
        refs=[],
        data=fact.data,
    )
    if fact.kind == "information" and len(encode_context(item)) > _OBSERVATION_LIMIT:
        return _fit_information(item)
    return item


def record_inputs(db, tid, step, packet, *, parents):
    """Use inside before_send's write transaction, only after the final fit."""
    from . import tool_scope

    refs = tool_scope.packet_refs(db, tid, packet)
    tool_scope.remember_inputs(db, tid, step, refs, parents=parents)


def _fit_information(item):
    """Bound custom information after projection. Keep opaque IDs whole or omit them."""
    limit = _OBSERVATION_LIMIT
    data = item["data"]
    observation = item | {"complete": False, "truncated": True, "data": {}}
    for key, value in sorted(data.items(), key=lambda pair: len(encode_context(pair[1]))):
        candidate = observation["data"] | {key: value}
        if len(encode_context(observation | {"data": candidate})) <= limit:
            observation["data"] = candidate
        elif key in {"text", "interpretation", "snippet"} and isinstance(value, str):
            room = limit - len(encode_context(observation)) - len(key) - 8
            if room > 6:
                observation["data"][key] = value[: room // 6]
        elif isinstance(value, list):
            items = []
            for item in value:
                candidate = observation["data"] | {key: [*items, item]}
                if len(encode_context(observation | {"data": candidate})) > limit:
                    break
                items.append(item)
            if items:
                observation["data"][key] = items
    return observation


def fit_packet(packet: dict, stage: str) -> dict:
    """Keep question, schemas and evidence before ancillary history or old tool text."""
    packet = packet | {"stage": stage}
    if stage != "plan":
        packet.pop("tools", None)

    def fits():
        return len(encode_context(packet)) <= MAX_CONTEXT_CHARS

    if not fits():
        packet["tools"] = [
            t | {"description": t["description"][:80]} for t in packet.get("tools", ())
        ]
    if not fits():
        packet["history"] = list(packet.get("history", ()))
        while packet["history"] and not fits():
            packet["history"].pop(0)
    if not fits():
        results = packet["tool_results"] = list(packet["tool_results"])
        for i, item in enumerate(results):
            if fits():
                break
            excess = len(encode_context(packet)) - MAX_CONTEXT_CHARS
            if directory := library_tools.fit_directory(item, len(encode_context(item)) - excess):
                results[i] = directory
                continue
            if "complete" in item:
                # No names, IDs, snippets or paths from an omitted result survive.
                results[i] = item | {"data": {}, "refs": [], "complete": False, "truncated": True}
                continue
            locators = {
                key: value
                for key, value in item["data"].items()
                if key
                in {
                    "page",
                    "page_ref",
                    "page_error",
                    "passage_count",
                    "status",
                    "version",
                    "offset",
                    "next_offset",
                }
            }
            results[i] = item | {"data": locators, "truncated": True}
    packet.pop("stage")
    return packet


def fit_facts(packet: dict, results) -> tuple[dict, tuple[ToolFact, ...]]:
    """Reduce completeness and identities together when a displayed window shrinks."""
    window = fit_packet(packet, "decide")
    shown = []
    for entry, item in zip(results, window["tool_results"], strict=True):
        fact = entry.fact
        if item.get("truncated") or item["data"] != fact.data:
            refs = tuple(library_tools.directory_refs(item)) if item.get("data") else ()
            fact = ToolFact(fact.kind, item["status"], refs, item["data"], False)
        shown.append(fact)
    return window, tuple(shown)
