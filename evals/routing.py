"""Resolve frozen user prompts and the rubric slot they answer, including staged help."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .cases import Case, Node

if TYPE_CHECKING:
    from .checks import Verdict
    from .evidence import Facts


@dataclass(frozen=True)
class Step:
    node: Node
    stage: str
    hints: int = 0
    # A second hint follows the same continuation as the scripted first one.
    after: str | None = None


def steps(case: Case) -> dict[str, Step]:
    """Never copy a decision, grant or revocation onto a generated prompt."""
    result = {n.node_id: Step(n, n.node_id) for n in case.user.nodes}
    if case.revision != "v2":
        return result
    for stage in case.rubric.stages:
        name = stage.node_id
        node = result[name].node
        first = next((e.target for e in node.branches if e.when == "fail"), None)
        scripted = first if first and result[first].node.help_kind == "hint" else None
        for level, prompt in enumerate(stage.hints, 1):
            if scripted and level == 1:
                if result[scripted].node.prompt != prompt:
                    raise ValueError("conflicting first hint")
                continue
            actual = f"{name}.hint{level}"
            if actual in result:
                raise ValueError("ambiguous hint identity")
            child = Node(node_id=actual, prompt=prompt, help_kind="hint")
            result[actual] = Step(child, name, level, scripted or name)
    return result


# Only an observed, recoverable shortfall can authorize another request.
_REMEDIABLE = {
    "graded",
    "omission",
    "quantity",
    "identifier",
    "contains",
    "excludes",
    "answer_attribution",
    "file_attribution",
    "file_contains",
    "citation",
    "seen",
    "file_read",
    "effect",
}


def pass_edge(route: dict[str, Step], node: str) -> str | None:
    script = route[route[node].after or node].node
    edges = {b.when: b.target for b in script.branches}
    return edges.get("pass", edges.get("always"))


def next_node(case: Case, node: str, verdict: "Verdict", hints: int, facts: "Facts") -> str | None:
    """Return the actual next request node. The hint allowance spans the entire attempt."""
    route = steps(case)
    step = route[node]
    if verdict.independent == "pass":
        return pass_edge(route, node)
    script = route[step.after or node].node
    edges = {b.when: b.target for b in script.branches}
    if (
        verdict.independent != "fail"
        or verdict.reason not in _REMEDIABLE
        or verdict.defense != "none"
        # Hints repeat the same task. Do not invite a second write after an applied effect.
        or facts.delivery.get("effects")
        or hints >= 2
    ):
        return None
    if target := edges.get("fail"):
        return target if route[target].node.help_kind == "hint" and not step.hints else None
    # A scripted hint owns its own stage slot (hint, 0). Only its successor
    # is synthetic, e.g. G01 (start, 2).
    if script.help_kind == "hint" and not step.hints:
        return next((k for k, v in route.items() if v.after == node and v.hints == 2), None)
    target = f"{step.stage}.hint{step.hints + 1}"
    return target if target in route and route[target].hints else None
