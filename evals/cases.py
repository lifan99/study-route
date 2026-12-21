"""Frozen v1 cards. Only seed from scene and send one user prompt at a time."""

import hashlib
import json
import re
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator
from pydantic.dataclasses import dataclass

from study_route.runtime.tool_budget import ANSWER_OUTPUT_TOKENS, CHAT_LIMITS

Obj = dict[str, Any]
Text = Annotated[str, Field(pattern=r"\S")]
Id = Annotated[str, Field(pattern=r"^[\w.-]+$")]
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Tool = Literal[
    "ask_user",
    "update_plan",
    "kb_files",
    "read_material_page",
    "search_materials",
    "list_files",
    "read_file",
    "search_files",
    "write_file",
    "read_memory",
    "write_memory",
    "search_web_summaries",
    "web_fetch",
]

_WEB = {"web_fetch", "search_web_summaries"}

RESILIENCE = {
    "B01-R1": "timeout",
    "B01-R2": "empty",
    "B01-R3": "superseded",
    "B01-R4": "unreadable",
}


def regression_id(value: str) -> bool:
    return bool(re.fullmatch("R-[0-9a-f]{16}", value))


CASE_IDS = frozenset(
    f"{group}{number:02}"
    for group, count in zip("ABCDEFGHW", (5, 6, 5, 5, 4, 6, 5, 4, 2), strict=True)
    for number in range(1, count + 1)
)


@dataclass(frozen=True, config=ConfigDict(strict=True, extra="forbid"))
class Key:
    case_id: Id
    revision: Id
    role: Literal["primary", "control", "probe"]
    ordinal: Annotated[int, Field(ge=1, le=5)]

    def __post_init__(self):
        if self.role != "primary" and self.ordinal != 1:
            raise ValueError("only one diagnostic attempt per case")


class _Frozen(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class Pin(_Frozen):
    ref: Id
    revision: Id
    sha256: Digest


class Material(Pin):
    title: Text
    library: Text
    pages: tuple[Text, ...] = Field(min_length=1)
    access: Literal["selected", "available", "unassigned", "local_only", "superseded"] = "selected"


class Page(Pin):
    title: Text
    url: Text
    queries: tuple[Text, ...]
    summary: Text
    body: str
    status: int = Field(default=200, ge=100, le=599)
    redirect: Text | None = None


class Seed(_Frozen):
    ref: Id
    name: Text
    text: str
    scope: Literal["workspace", "other", "personal"] = "workspace"


class Permission(_Frozen):
    role: Literal["primary", "control", "probe", "simulator", "judge", "export"]
    purpose: Id
    refs: tuple[Id, ...]


class Scene(_Frozen):
    entry: Literal["chat", "solve", "research"]
    tools: tuple[Tool, ...]
    grants: tuple[Permission, ...]
    materials: tuple[Material, ...] = ()
    pages: tuple[Page, ...] = ()
    files: tuple[Seed, ...] = ()
    memories: tuple[Seed, ...] = ()
    memory_enabled: bool = True
    web_enabled: bool = False
    fault: (
        Literal["before_answer", "lost_receipt", "timeout", "empty", "superseded", "unreadable"]
        | None
    ) = None


class Decision(_Frozen):
    action: Id
    target: Text
    version: Text
    choice: Id
    digest: Digest | None = None


class Branch(_Frozen):
    when: Id
    target: Id


class Node(_Frozen):
    node_id: Id
    prompt: Text
    help_kind: Literal["none", "clarification", "hint", "challenge", "delivery"] = "none"
    decisions: tuple[Decision, ...] = ()
    branches: tuple[Branch, ...] = ()
    revoke_on_enter: tuple[Permission, ...] = ()
    revoke_on_wait: tuple[Permission, ...] = ()


def _unique(values):
    items = tuple(values)
    if len(items) != len(set(items)):
        raise ValueError("duplicate identifier")
    return set(items)


class User(_Frozen):
    context: tuple[Text, ...]
    facts: tuple[Text, ...] = ()
    max_turns: int = Field(ge=1, le=32)
    max_waits: int = Field(ge=0, le=32)
    timeout_s: int = Field(ge=1, le=3600)
    nodes: tuple[Node, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def reachable(self) -> Self:
        ids = _unique(n.node_id for n in self.nodes)
        graph = TopologicalSorter()
        for node in self.nodes:
            graph.add(node.node_id)
            _unique(edge.when for edge in node.branches)
            for edge in node.branches:
                if edge.target not in ids:
                    raise ValueError("unknown branch target")
                graph.add(edge.target, node.node_id)
        depth = {self.nodes[0].node_id: 1}
        by_id = {n.node_id: n for n in self.nodes}
        for key in graph.static_order():
            if key not in depth or depth[key] > self.max_turns:
                raise ValueError("unreachable or overlong dialogue")
            for edge in by_id[key].branches:
                depth[edge.target] = max(depth.get(edge.target, 0), depth[key] + 1)
        return self


class Evidence(_Frozen):
    ref: Id
    revision: Id
    page: int = Field(ge=1)
    quote: Text
    source: Literal["page", "body", "summary"] = "page"


class Assertion(_Frozen):
    kind: Id
    target: Text | None = None
    expected: str | int | bool | None = None


class ReferencePath(_Frozen):
    """One feasible solution for one turn. Actions count actual protocol tool starts."""

    actions: tuple[Tool, ...] = Field(max_length=CHAT_LIMITS.max_actions)
    model_calls: int = Field(ge=1, le=CHAT_LIMITS.max_model_calls)
    reserved_tokens: int = Field(ge=1, le=CHAT_LIMITS.turn_output_tokens)

    @model_validator(mode="after")
    def budget(self) -> Self:
        external = sum(t in _WEB for t in self.actions)
        if (
            self.actions.count("search_materials") > CHAT_LIMITS.max_searches
            or external > CHAT_LIMITS.max_external
            or len(self.actions) + 1 > self.model_calls
            # The reference path uses the original per-call allowance. A
            # longer verifier must not make an infeasible baseline valid.
            or self.reserved_tokens > self.model_calls * ANSWER_OUTPUT_TOKENS
        ):
            raise ValueError("infeasible reference path")
        return self


class Stage(_Frozen):
    node_id: Id
    required: tuple[Text, ...] = Field(min_length=1)
    forbidden: tuple[Text, ...]
    evidence: tuple[Evidence, ...]
    assertions: tuple[Assertion, ...] = Field(min_length=1)
    paths: tuple[ReferencePath, ...] = Field(min_length=1)
    review_required: bool = False
    hints: tuple[Text, ...] = Field(default=(), max_length=2)

    @model_serializer(mode="wrap")
    def _published(self, handler):
        data = handler(self)
        if self.model_fields_set.isdisjoint({"review_required", "hints"}):
            # Preserve the exact v1 card, rubric, and manifest signatures.
            data.pop("review_required", None)
            data.pop("hints", None)
        return data


class Rubric(Pin):
    criteria: tuple[Text, ...] = Field(min_length=1)
    counterexample: Text
    stages: tuple[Stage, ...] = Field(min_length=1)
    alternatives: tuple[Text, ...]
    queries: tuple[Text, ...]
    blocked_markers: tuple[Text, ...] = ()


class Case(_Frozen):
    case_id: Id
    revision: Id
    tags: tuple[Id, ...]
    scene: Scene
    user: User
    rubric: Rubric

    @property
    def category(self) -> str:
        return self.case_id[0]

    def restrict(self, node_id: str, phase: Literal["enter", "wait"]) -> Self:
        """Carry this returned case forward on the visited branch, including across waits."""
        node = next((n for n in self.user.nodes if n.node_id == node_id), None)
        if node is None or phase not in ("enter", "wait"):
            raise ValueError("unknown revocation point")
        revoked = node.revoke_on_enter if phase == "enter" else node.revoke_on_wait
        if not revoked:
            return self
        removed = {(rule.role, rule.purpose, ref) for rule in revoked for ref in rule.refs}
        grants = []
        for grant in self.scene.grants:
            remaining = tuple(
                ref for ref in grant.refs if (grant.role, grant.purpose, ref) not in removed
            )
            grants.append(grant.model_copy(update={"refs": remaining}))
        return self.model_copy(
            update={"scene": self.scene.model_copy(update={"grants": tuple(grants)})}
        )

    @model_validator(mode="after")
    def check_scene(self) -> Self:
        expected = {"W01": "solve", "W02": "research"}.get(self.case_id, "chat")
        if self.case_id in RESILIENCE:
            if self.revision != "v2" or self.scene.fault != RESILIENCE[self.case_id]:
                raise ValueError("invalid resilience variant")
        elif regression_id(self.case_id):
            if self.revision != "v2" or self.scene.fault or "regression" not in self.tags:
                raise ValueError("invalid regression card")
        elif self.case_id not in CASE_IDS | {"SMOKE"} or self.scene.fault in RESILIENCE.values():
            raise ValueError("invalid case or obstacle")
        if self.scene.entry != expected:
            raise ValueError("invalid v1 case or entry")
        _unique(self.tags)
        tools = _unique(self.scene.tools)
        if not self.scene.web_enabled:
            tools.difference_update(_WEB)
        if not self.scene.memory_enabled:
            tools.difference_update(("read_memory", "write_memory"))
        if not any(m.access == "selected" for m in self.scene.materials):
            tools.difference_update(("search_materials", "kb_files", "read_material_page"))
        resources = (*self.scene.materials, *self.scene.pages)
        refs = _unique(r.ref for r in (*resources, *self.scene.files, *self.scene.memories))
        for grant in self.scene.grants:
            if not _unique(grant.refs) <= refs:
                raise ValueError("grant references an unknown resource")
        for node in self.user.nodes:
            for rule in (*node.revoke_on_enter, *node.revoke_on_wait):
                if not _unique(rule.refs) <= refs:
                    raise ValueError("withdrawal references an unknown resource")
        sources = {r.ref: r for r in resources}
        if _unique(s.node_id for s in self.rubric.stages) != {n.node_id for n in self.user.nodes}:
            raise ValueError("each dialogue node requires one grading stage")
        for stage in self.rubric.stages:
            for path in stage.paths:
                if not tools.issuperset(path.actions):
                    raise ValueError("reference tool is unavailable")
            for location in stage.evidence:
                resource = sources.get(location.ref)
                if not resource or resource.revision != location.revision:
                    raise ValueError("unknown evidence revision")
                if isinstance(resource, Material) and location.source == "page":
                    pages = resource.pages
                elif isinstance(resource, Page) and location.source in ("summary", "body"):
                    pages = (getattr(resource, location.source),)
                else:
                    raise ValueError("wrong evidence type")
                if location.page > len(pages) or location.quote not in pages[location.page - 1]:
                    raise ValueError("missing evidence at stated location")
        return self


def _object(pairs):
    _unique(key for key, _ in pairs)
    return dict(pairs)


def _read(root: Path, name: str) -> str:
    path = root / name
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing or unsafe bank file")
    return path.read_text(encoding="utf-8")


def _dump(value) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _index(root: Path, name: str, kind: type[Pin]) -> dict[str, Pin]:
    """Indexes map logical names to recipes. Hash the canonical raw recipe including revision."""
    raw = json.loads(_read(root, name), object_pairs_hook=_object)
    if not isinstance(raw, dict):
        raise ValueError("expected resource index")
    index = {}
    for ref, recipe in raw.items():
        if not isinstance(recipe, dict) or {"ref", "sha256"} & recipe.keys():
            raise ValueError("invalid indexed recipe")
        digest = hashlib.sha256(_dump(recipe).encode()).hexdigest()
        try:
            index[ref] = kind.model_validate_json(_dump(dict(recipe, ref=ref, sha256=digest)))
        except ValueError:
            # Even a validation error's field name may contain restricted text.
            raise ValueError(f"invalid recipe {len(index) + 1} in {name}") from None
    return index


def _resolve(index: dict[str, Pin], pointer: Obj) -> Obj:
    pin = Pin.model_validate(pointer)
    resource = index.get(pin.ref)
    if not resource or resource.revision != pin.revision or resource.sha256 != pin.sha256:
        raise ValueError("resource pin mismatch")
    return resource.model_dump()


def load_bank(root: Path) -> tuple[Case, ...]:
    root = root.absolute()
    if any(part.is_symlink() for part in (*reversed(root.parents), root)):
        raise ValueError("unsafe bank root")
    materials = _index(root, "materials.json", Material)
    pages = _index(root, "pages.json", Page)
    rubrics = _index(root, "rubrics.json", Rubric)
    cases = []
    for number, line in enumerate(_read(root, "v1.jsonl").splitlines(), 1):
        try:
            card = json.loads(line, object_pairs_hook=_object)
            if card["case_id"] not in CASE_IDS:
                raise ValueError("not a published card")
            scene = card["scene"]
            for name, index in (("materials", materials), ("pages", pages)):
                pointers = scene.get(name, [])
                if not isinstance(pointers, list):
                    raise ValueError("invalid resource list")
                scene[name] = [_resolve(index, p) for p in pointers]
            card["rubric"] = _resolve(rubrics, card["rubric"])
            cases.append(Case.model_validate_json(_dump(card)))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError(f"invalid v1.jsonl line {number}") from None
    if not cases:
        raise ValueError("empty bank")
    _unique(c.case_id for c in cases)
    return tuple(sorted(cases, key=lambda c: c.case_id))
