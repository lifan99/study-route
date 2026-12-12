"""Protocol 3 model projections. Only tool-provided information is public data."""

from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from study_route.tools import BoundTool, ToolResult, library_tools

_OBSERVATION_LIMIT = 4096


def observe(bound: BoundTool, result: ToolResult) -> dict:
    data = result.information or {}
    # A page includes up to 6,000 visible characters and a bounded set of links.
    # fit_packet still enforces the same whole-stage limit for every tool.
    limit = (
        9000 if result.channel == "external" and data.get("kind") == "page" else _OBSERVATION_LIMIT
    )
    data = library_tools.directory_data(bound, data)
    observation = {
        "tool": bound.tool,
        "slot": bound.slot,
        "status": result.status,
        "refs": list(result.refs[:16]),
        "data": data,
    }
    if not isinstance(result.status, str) or not 1 <= len(result.status) <= 64:
        observation["status"] = "invalid"
    if len(result.refs) > 16:
        observation["truncated"] = True
    if len(encode_context(observation)) <= limit:
        return observation
    if directory := library_tools.fit_directory(observation, limit):
        return directory
    # Keep locators intact. Never shorten an opaque identifier into a different one.
    observation.update(truncated=True, data={}, refs=[])
    for ref in result.refs[:16]:
        if len(encode_context(observation)) + len(encode_context(ref)) < 1024:
            observation["refs"].append(ref)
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
