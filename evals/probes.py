"""Local read-only retrieval and a single, separately authorized model observation."""

import fcntl
import hashlib
import os
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from threading import RLock

import httpx

from study_route.activities.chat_settings import NATIVE_COMPATIBILITY
from study_route.activities.chat_turn import ChatGateway, _model_passage
from study_route.agent import learning
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.native import NativeBatch, NativeCall, NativeExchange
from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from study_route.agent.turn_gateway import ModelFailure
from study_route.agent.vision import Vision
from study_route.runtime.gateway import Failure
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL, tool_rounds
from study_route.tools.searches import chat_tool_catalog
from study_route.tracing.calls import call_reference

from . import product_reader, web_snapshot
from .cases import Case, Key, Obj
from .diagnosis import answer_pairs, failure_evidence, permission_blocked
from .evidence import Facts, verified_observation
from .observations import CallContext, linked_calls, position, proposals
from .policy import allowed, grant_for
from .profile import _digest
from .review import verdicts
from .sandbox import Instance, _database, _events, _references, _restore, _validate
from .transport import direct, guarded, offline_guarded

_UNAVAILABLE = (OSError, ValueError, sqlite3.Error, Failure, KeyError, TypeError, StopIteration)


def comparable(original_hash: str, rebuilt: bytes, matches: int) -> bool:
    return (
        type(matches) is int
        and matches == 1
        and hashlib.sha256(rebuilt).hexdigest() == original_hash
    )


@dataclass(frozen=True, kw_only=True)
class _ProbeModel(ChatModelGateway):
    """Isolate a single passage intervention from capability-dependent instructions."""

    supplement: bool = False

    def _system_message(self, packet, visible):
        if self.supplement:
            facts = packet["facts"]
            packet = packet | dict(facts=facts | dict(passages=facts["passages"][:-1]))
        return super()._system_message(packet, visible)


def _gateway(app):
    route = app.profile.primary
    model = _ProbeModel(
        enabled=True, base_url=app.fixed_endpoint or route.endpoint, model=route.model
    )
    sources, transport = web_snapshot.sources(app.case)
    selected = frozenset(
        m["material_id"] for m in app.materials.values() if m["access"] == "selected"
    )
    gateway = ChatGateway(
        model=model,
        allowed_projects=frozenset([app.project_id]),
        model_materials={app.project_id: selected},
        vision=Vision(app.root, False, None),
        web_provider=sources.get("web"),
        web_accepting=True,
    )
    catalog = chat_tool_catalog(gateway, gateway.web_provider, web_transport=transport)
    return replace(gateway, tool_catalog=catalog)


@contextmanager
def _stopped(app, case, f, *, action):
    """Take the same lock as the worker and verify both the frozen and current scope."""
    j = app.journal
    if (
        not app.client.is_closed
        or app.case != case
        or case.scene.entry != "chat"
        or app.key.role != "primary"
        or (f.key, f.batch, f.session_id) != (app.key, j.batch, app.session_id)
        or app.root != _validate(j, app.key, case, app.profile, app.fixed_endpoint)
    ):
        raise ValueError("not the original isolated attempt")
    with os.fdopen(
        os.open(app.root.with_suffix(".lock"), os.O_RDONLY | os.O_NOFOLLOW), "rb"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = _restore(app.root, j, app.key, app.fixed_endpoint)
        events = _events(j, app.key)
        if (
            any(getattr(app, k) != v for k, v in identity.items())
            or events.get("chat:receipt:" + f.request_id, {}).get("run_id") != f.run_id
            or not allowed(app.effective, app.profile, "primary", "answer", _references(case))
            or not f.delivery.get("visible")
            or f.product.get("unknown")
        ):
            raise ValueError("source unavailable")
        with _database(app.root) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            gateway = _gateway(app)
            editions, _ = gateway.checked_sources(db, app.project_id, f.run_id, action=action)
            selected = {
                m["material_id"]: m["version"]
                for m in app.materials.values()
                if m["access"] == "selected"
            }
            if not editions or editions != selected:
                raise ValueError("changed selection")
            yield db, gateway, editions


class _Skip(ValueError):
    """Only static short codes may leave an unavailable reconstruction."""


def _target(case, f):
    stage = next(s for s in case.rubric.stages if s.node_id == f.node_id)
    target = failure_evidence(stage, f)
    if not target or target.source != "page":
        raise _Skip("ambiguous_evidence")
    return target, _digest(target.model_dump(mode="json"))


def _standard(app, target, db, gateway, editions):
    """Do not infer a query-to-source mapping from list positions."""
    queries = app.case.rubric.queries
    if not queries:
        raise _Skip("no_standard_query")
    mid = app.materials[target.ref]["material_id"]
    matches = []
    for query in dict.fromkeys(queries):
        hits = gateway.search(db, app.project_id, editions, query)
        candidates = [h for h in hits if h["material_id"] == mid and h["page"] == target.page]
        passages = (
            gateway.read(db, app.project_id, editions, candidates, for_model=True)
            if candidates
            else []
        )
        relevant = [p for p in passages if target.quote in p["text"]]
        if relevant or len(queries) == 1:
            matches.append((query, hits, relevant))
    if len(matches) != 1:
        raise _Skip("ambiguous_standard_query")
    return matches[0]


def _original(db, f):
    slots = [
        t
        for t in f.tools
        if t.get("tool") == "search_materials"
        and t.get("state") == "completed"
        and t.get("attempts")
    ]
    if len(slots) != 1:
        raise _Skip("ambiguous_original_query")
    slot = slots[0]
    if "hits" not in slot:
        raise _Skip("unavailable_search_receipt")
    query, native_id = product_reader.original_search(db, f.run_id, slot["plan_step"], slot["step"])
    if call_reference(native_id) != slot.get("call_ref"):
        raise _Skip("unmatched_original_query")
    identity = product_reader.call_keys(db, f.run_id).get(slot["plan_step"])
    if not identity:
        raise _Skip("unmatched_original_query")
    matched = [
        p
        for _, r in linked_calls(f)
        if r.get("call_key") == identity
        and r.get("call_id") == _digest(identity)
        and len(proposals(r)) == 1
        for p in proposals(r)
        if position(p) == position(slot) and p["tool"] == slot["tool"]
    ]
    if len(matched) != 1 or matched[0]["arguments_digest"] != _digest({"query": query}):
        raise _Skip("unmatched_original_query")
    return query, native_id


def search_pair(instance: Instance, case: Case, facts: Facts) -> Obj:
    """Return ordered locators only. Never turn a reference query into a model input."""
    try:
        target, evidence_id = _target(case, facts)
        with _stopped(instance, case, facts, action="read") as (db, gateway, editions):

            def ranked(hits):
                return [
                    dict(
                        rank=i,
                        **{k: h[k] for k in ("material_id", "page", "version", "passage_id")},
                    )
                    for i, h in enumerate(hits, 1)
                ]

            query, _ = _original(db, facts)
            standard, hits, _ = _standard(instance, target, db, gateway, editions)
            return dict(
                status="compared",
                run_id=facts.run_id,
                evidence_id=evidence_id,
                original=ranked(gateway.search(db, instance.project_id, editions, query)),
                standard=ranked(hits),
                same_query=query == standard,
                target=dict(
                    material_id=instance.materials[target.ref]["material_id"],
                    version=instance.materials[target.ref]["version"],
                    page=target.page,
                ),
            )
    except _Skip as error:
        return dict(status="skipped", reason=str(error))
    except _UNAVAILABLE:
        return dict(status="skipped", reason="unavailable_scope_or_query")


def _rebuild(app, f, db, gateway, editions):
    """Recreate a single first decision or the answer after one material search."""
    case = app.case
    if f.node_id != case.user.nodes[0].node_id or case.scene.web_enabled:
        raise _Skip("unsupported_history_or_web")
    if any(len(proposals(r)) > 1 for r in f.responses) or (
        f.tools and (len(f.tools) != 1 or f.tools[0].get("tool") != "search_materials")
    ):
        raise _Skip("unsupported_tool_history")
    # An empty first search is a query comparison. With hits, compare the actual
    # decision that consumed them, even if it still offered native tools.
    with_search = bool(f.tools and f.tools[0].get("hits"))
    step = "plan.0"
    if with_search:
        answers = [s["step_id"] for s, _ in answer_pairs(f, original=True)]
        if len(answers) != 1:
            raise _Skip("ambiguous_stage")
        step = answers[0]
    sent = [s for s in f.sent if s["step_id"] == step and s["stage"] in ("plan", "answer")]
    calls = [c for c in f.product["calls"] if c["step"] == step]
    if len(sent) != 1 or len(calls) != 1:
        raise _Skip("ambiguous_stage")
    s, call = sent[0], calls[0]
    if s["alias"] != gateway.model.model or s["role"] != "primary":
        raise _Skip("unmatched_model")
    identity = product_reader.call_keys(db, f.run_id).get(step)
    if not identity or s.get("call_key") != identity or s["call_id"] != _digest(identity):
        raise _Skip("ambiguous_stage")
    prompt = case.user.nodes[0].prompt.strip()
    strict = learning.materials_only(prompt, selected=f.submission.get("materials_only", False))
    required = bool(
        with_search
        or strict
        or f.submission.get("source_required")
        or learning.requests_materials(prompt)
    )
    specs = []
    verify = required
    for name in s["tools"]:
        tool = gateway.tool_catalog.get(name)
        if tool is None:
            raise _Skip("unsupported_tool")
        specs.append(tool.spec())
        verify = verify or tool.produces_evidence
    # Rebuild the budget at dispatch, before adding the diagnostic passage.
    # Only plan.0 or a single completed search followed by a decision is supported.
    budget = None
    if specs:
        limits = app.journal.manifest.limits
        reserved = 0
        if with_search:
            first = [c for c in f.product["calls"] if c["step"] == "plan.0"]
            if len(first) != 1 or step != "plan.1":
                raise _Skip("unsupported_tool_history")
            reserved = first[0]["max_tokens"]
        used = int(with_search)
        budget = (
            tool_rounds(limits, used, reserved, verify=verify),
            limits.max_actions - used,
        )
    facts = dict(
        history=[],
        memories=[],
        goal="自由学习",
        question=None,
        style="standard",
        prompt=prompt,
        source_required=required,
        selected_passage=None,
        selected_materials=len(editions),
        searches=[],
        tool_protocol=NATIVE_TOOL_PROTOCOL,
        tool_results=[],
        missing=[],
        public_web=False,
        original=prompt,
        current=prompt,
        revision=1,
        items=[],
        review_required=False,
        verified=[],
        # Keep NativeHost.window field order. Probes require byte identity,
        # including the JSON inside the user message, before adding one passage.
        delivery=learning.delivery_view(
            current=prompt, required=required, strict=strict, selected_passage=False, operations=[]
        ),
        passages=[],
    )
    pair = None
    if with_search:
        slot = f.tools[0]
        query, native_id = _original(db, f)
        hits = gateway.search(db, app.project_id, editions, query)
        if [h["passage_id"] for h in hits] != [h["id"] for h in slot["hits"]]:
            raise _Skip("changed_search_results")
        passages = gateway.read(db, app.project_id, editions, hits, for_model=True)
        # The checkpoint's identifier stays in memory and only pairs this same
        # proposal. The original dispatch bytes must independently match below.
        result = dict(
            tool="search_materials",
            slot=slot["step"],
            kind="passages",
            status="found",
            complete=True,
            refs=[],
            data={"passage_count": len(hits)},
        )
        pair = (NativeCall(native_id, "search_materials", {"query": query}), result)
        facts.update(
            searches=[query],
            tool_results=[result],
            verified=[dict(kind="passages", status="found", complete=True, data={})],
            passages=[_model_passage(p) for p in passages],
        )
    return (
        dict(
            facts=facts,
            tools=tuple(specs),
            tool_budget=budget,
            pair=pair,
            reasoning_effort=f.submission.get("reasoning_effort"),
        ),
        s,
        call["max_tokens"],
    )


_FIXED_ROUTE_LOCK = RLock()


@contextmanager
def _route(app, model):
    """Only a pinned loopback worker needs a temporary compatibility entry."""
    if not app.fixed_endpoint:
        yield
        return
    key = (model.route_id, model.model, model.config_revision)
    with _FIXED_ROUTE_LOCK:
        register = key not in NATIVE_COMPATIBILITY
        if register:
            NATIVE_COMPATIBILITY[key] = frozenset({"parallel_tool_calls"})
        try:
            yield
        finally:
            if register:
                NATIVE_COMPATIBILITY.pop(key, None)


def _decide(model, packet, cap, scope):
    packet = packet.copy()
    pair = packet.pop("pair")
    packet.update(
        pairs=(pair,) if pair else None,
        registered=frozenset(t.name for t in packet["tools"]),
        permitted_results=tuple(packet["facts"]["tool_results"]),
    )
    if pair:
        exchange = NativeExchange()
        exchange.remember(
            (
                model.route_id,
                model.model,
                model.config_revision,
                packet["reasoning_effort"],
                scope,
                "groups",
            ),
            [],
            NativeBatch((pair[0],), frozenset()),
            None,
        )
        packet = packet | dict(exchange=exchange, scope_revision=scope, seen={pair[0].call_id})
    return model.decide(packet, max_tokens=cap, before_send=lambda: None, on_usage=lambda _: None)


class _Matched(Exception):
    pass


@dataclass(frozen=True)
class _OnePassage(httpx.BaseTransport):
    """Dry run the real serializer, never forward or rewrite an HTTP request."""

    original: str
    matches: int

    def handle_request(self, request):
        if not comparable(self.original, request.content, self.matches):
            raise ModelFailure("input_fingerprint")
        raise _Matched


@dataclass(frozen=True)
class ProbeSender:
    """One guarded request on the original route. Never execute the resulting proposal."""

    app: Instance

    def __call__(self, request: Obj) -> Obj:
        case, f = request["case"], request["facts"]
        app = self.app
        j, profile = app.journal, app.profile
        key = Key(case.case_id, case.revision, "probe", 1)
        cid = _digest(["supplement", asdict(key)])
        rows = _events(j, app.key)
        probe = _events(j, key)
        snap = j.snapshot()
        registered = j.registered(cid, key, "probe", "chat")
        free = rows.get("diagnosis:free", {})
        v = verdicts(snap).get(app.key)
        refs = _references(case)
        if (
            (snap["pending"] and not (registered and snap["pending"] == [cid]))
            or snap["paused"]
            or rows.get("diagnosis:final", {}).get("product_bug")
            or permission_blocked(f.tools, f.product)
            or not v
            or v.independent != "fail"
            or not allowed(app.effective, profile, "probe", "verify", refs)
            or rows.get("facts:" + f.run_id) != f.model_dump(mode="json")
            or "probe" not in free.get("eligible", [])
            or free.get("run_id") != f.run_id
            or probe.get("diagnosis:claim", {}).get("ordinal") != app.key.ordinal
            or (
                not registered
                and (any(k.startswith("observation:") for k in probe) or cid in snap["calls"])
            )
        ):
            return dict(status="skipped", reason="unavailable_or_claimed")
        with _stopped(app, case, f, action="send") as (db, gateway, editions):
            target, evidence_id = _target(case, f)
            if evidence_id != free.get("evidence_id"):
                raise _Skip("changed_evidence_target")
            _, _, original = _standard(app, target, db, gateway, editions)
            if len(original) != 1:
                raise _Skip("ambiguous_passage" if original else "missing_passage")
            passage = _model_passage(original[0])
            if target.quote not in passage["text"]:
                raise _Skip("truncated_target")
            packet, s, cap = _rebuild(app, f, db, gateway, editions)
            charge = snap["calls"].get(s["call_id"])
            if (
                not charge
                or charge.get("key") != asdict(app.key)
                or charge["state"] != "complete"
                or charge["conflicts"]
            ):
                raise _Skip("input_fingerprint")
            observation = verified_observation(j, s["call_id"], charge, rows)
            if (
                not observation
                or observation.status != "ok"
                or observation.fingerprint != s["fingerprint"]
                or observation.request_id != f.request_id
                or observation.step_id != s["step_id"]
            ):
                raise _Skip("input_fingerprint")
            result = observation.model_dump()
            matches = product_reader.quote_matches(db, editions, target.quote)
            if matches != 1:
                raise _Skip("ambiguous_passage")
            model = replace(
                gateway.model,
                api_key=os.environ[profile.primary.key_env] if j.manifest.live else "",
            )
            scope = _digest([f.request_id, s["call_id"], s["goal_revision"]])
            with _route(app, model):
                try:
                    _decide(
                        replace(model, transport=_OnePassage(s["fingerprint"], matches)),
                        packet,
                        cap,
                        scope,
                    )
                except _Matched:
                    pass
                else:
                    raise _Skip("input_fingerprint")
            facts = packet["facts"]
            added = facts | dict(passages=[*facts["passages"], passage])
            if len(encode_context(added)) > MAX_CONTEXT_CHARS:
                raise _Skip("input_budget")

            def context():
                effective = app.effective
                if not allowed(effective, profile, "primary", "answer", refs):
                    raise ModelFailure("source_revoked")
                return CallContext(
                    key,
                    "probe",
                    "chat",
                    cid,
                    refs,
                    grant_for(effective, profile, "probe", "verify"),
                    effective=effective,
                    request_id=f.request_id,
                    step_id=s["step_id"],
                    max_tokens=cap,
                    goal_revision=s["goal_revision"],
                    task_id=s.get("task_id"),
                )

            transport = (
                offline_guarded(app.fixed_endpoint, j, profile, case, context)
                if app.fixed_endpoint
                else guarded(direct(profile.model_proxy), j, profile, case, context)
            )
            plan = dict(
                call_id=cid,
                stage=s["stage"],
                evidence_id=evidence_id,
                repeated=passage in facts["passages"],
                before=s["fingerprint"],
                change=f"passages[{len(facts['passages'])}]",
                passage_id=passage["id"],
                original_action=result.get("action"),
                original_tool=result.get("tool"),
                original_arguments_digest=result.get("arguments_digest"),
                original_output_digest=result.get("output_digest"),
            )
            j.put(key, "diagnosis:request", plan)
            with _route(app, model):
                _decide(
                    replace(model, transport=transport, supplement=True),
                    packet | dict(facts=added),
                    cap,
                    scope,
                )
            obs = _events(j, key)["observation:" + cid + ":result"]
            if obs["status"] != "ok":
                return dict(status="unresolved", call_id=cid)
            return observed(plan, obs)


def observed(plan, obs):
    if len(proposals(obs)) > 1:
        return dict(status="skipped", reason="unsupported_tool_history")
    return plan | dict(
        status="observed",
        after=obs["fingerprint"],
        action=obs["action"],
        tool=obs["tool"],
        arguments_digest=obs.get("arguments_digest"),
        output_digest=obs.get("output_digest"),
    )


def supplement(case: Case, facts: Facts, send: Callable[[Obj], Obj]) -> Obj:
    """Only an instance-bound sender can verify the current product and role permissions."""
    if type(send) is not ProbeSender:
        return dict(status="skipped", reason="unverified_sender")
    try:
        return send(dict(case=case, facts=facts))
    except ModelFailure as error:
        if error.reason in ("input_fingerprint", "input_budget", "source_revoked"):
            return dict(status="skipped", reason=error.reason)
        return dict(status="unresolved", reason="model_unavailable")
    except _Skip as error:
        return dict(status="skipped", reason=str(error))
    except _UNAVAILABLE:
        return dict(status="skipped", reason="unavailable_scope_or_input")
