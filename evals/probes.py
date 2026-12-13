"""Local read-only retrieval and a single, separately authorized model observation."""

import fcntl
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace

import httpx

from study_route.activities.chat_turn import ChatGateway, _model_passage
from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.runtime import MAX_CONTEXT_CHARS, encode_context
from study_route.agent.turn_gateway import ModelFailure
from study_route.agent.vision import Vision
from study_route.runtime.gateway import Failure
from study_route.tools.searches import chat_tool_catalog

from . import product_reader, web_snapshot
from .cases import Case, Key, Obj
from .diagnosis import failure_evidence, permission_blocked
from .evidence import Facts
from .observations import CallContext
from .policy import allowed, grant_for
from .profile import _digest
from .review import verdicts
from .sandbox import Instance, _database, _events, _references, _restore, _validate
from .transport import direct, guarded, offline_guarded

_UNAVAILABLE = (OSError, ValueError, sqlite3.Error, Failure, KeyError, TypeError, StopIteration)


def _gateway(app):
    route = app.profile.primary
    model = ChatModelGateway(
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
    catalog = chat_tool_catalog(gateway, gateway.web_provider, protocol=3, web_transport=transport)
    return replace(gateway, tool_catalog=catalog, tool_protocol_version=3)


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
    query = product_reader.original_query(db, f.run_id, slot["plan_step"], slot["step"])
    proposals = [
        r
        for r in f.responses
        if r.get("request_id") == f.request_id
        and r.get("step_id") == slot["plan_step"]
        and r.get("call_id") == _digest([f.run_id, slot["plan_step"]])
        and r.get("tool") == slot["tool"]
        and r.get("action") == "use_tool"
        and r.get("status") == "ok"
    ]
    if len(proposals) != 1 or proposals[0].get("arguments_digest") != _digest({"query": query}):
        raise _Skip("unmatched_original_query")
    return query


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

            query = _original(db, facts)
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
    """Reconstruct a simple answer when present. Never substitute a plan for it."""
    case = app.case
    if f.node_id != case.user.nodes[0].node_id or case.scene.web_enabled:
        raise _Skip("unsupported_history_or_web")
    stage, step = (
        ("answer", "answer") if any(s["stage"] == "answer" for s in f.sent) else ("plan", "plan.0")
    )
    sent = [s for s in f.sent if s["step_id"] == step and s["stage"] == stage]
    calls = [c for c in f.product["calls"] if c["step"] == step]
    if len(sent) != 1 or len(calls) != 1:
        raise _Skip("ambiguous_stage")
    s, call = sent[0], calls[0]
    if s["alias"] != gateway.model.model or s["role"] != "primary":
        raise _Skip("unmatched_model")
    specs = []
    for name in s["tools"]:
        tool = gateway.tool_catalog.get(name)
        if tool is None:
            raise _Skip("unsupported_tool")
        specs.append(tool.spec())
    packet = dict(
        history=[],
        memories=[],
        goal="自由学习",
        question=None,
        style="standard",
        prompt=case.user.nodes[0].prompt.strip(),
        clarification=None,
        source_required=False,
        selected_passage=None,
        selected_materials=sum(m.access == "selected" for m in case.scene.materials),
        searches=[],
        may_clarify=True,
        tool_protocol=3,
        tool_results=[],
        tools=[
            dict(name=t.name, version=t.version, description=t.description, parameters=t.parameters)
            for t in specs
        ],
        passages=[],
    )
    if stage == "answer":
        packet.pop("tools")
        if f.tools:
            if len(f.tools) != 1 or f.tools[0].get("tool") != "search_materials":
                raise _Skip("unsupported_tool_history")
            query = _original(db, f)
            hits = gateway.search(db, app.project_id, editions, query)
            ids = [h["passage_id"] for h in hits]
            if ids != [h["id"] for h in f.tools[0]["hits"]]:
                raise _Skip("changed_search_results")
            passages = gateway.read(db, app.project_id, editions, hits, for_model=True)
            packet.update(
                source_required=True,
                searches=[query],
                tool_results=[
                    dict(
                        tool="search_materials",
                        slot=f.tools[0]["step"],
                        status="found" if hits else "empty",
                        refs=ids,
                        data={},
                    )
                ],
                passages=[_model_passage(p) for p in passages],
            )
    return packet, s, call["max_tokens"]


@dataclass
class _OnePassage(httpx.BaseTransport):
    """Verify actual product serialization before changing just the passages array."""

    inner: httpx.BaseTransport
    original: str
    passage: Obj

    def handle_request(self, request):
        if hashlib.sha256(request.content).hexdigest() != self.original:
            raise ModelFailure("input_fingerprint")
        body = json.loads(request.content)
        user = body["messages"][-1]
        packet = json.loads(user["content"])
        packet["passages"].append(self.passage)
        if len(encode_context(packet)) > MAX_CONTEXT_CHARS:
            raise ModelFailure("input_budget")
        user["content"] = json.dumps(packet, ensure_ascii=False)
        updated = httpx.Request(
            "POST",
            request.url,
            json=body,
            headers={k: v for k, v in request.headers.items() if k != "content-length"},
            extensions=request.extensions,
        )
        return self.inner.handle_request(updated)

    def close(self):
        self.inner.close()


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
            result = rows.get("observation:" + s["call_id"] + ":result", {})
            if result.get("fingerprint") != s["fingerprint"]:
                return dict(status="skipped", reason="input_fingerprint")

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
                )

            transport = (
                offline_guarded(app.fixed_endpoint, j, profile, case, context)
                if app.fixed_endpoint
                else guarded(direct(), j, profile, case, context)
            )
            model = replace(
                gateway.model,
                transport=_OnePassage(transport, s["fingerprint"], passage),
                api_key=os.environ[profile.primary.key_env] if j.manifest.live else "",
            )
            plan = dict(
                call_id=cid,
                stage=s["stage"],
                evidence_id=evidence_id,
                repeated=passage in packet["passages"],
                before=s["fingerprint"],
                change=f"passages[{len(packet['passages'])}]",
                passage_id=passage["id"],
                original_action=result.get("action"),
                original_tool=result.get("tool"),
                original_arguments_digest=result.get("arguments_digest"),
                original_output_digest=result.get("output_digest"),
            )
            j.put(key, "diagnosis:request", plan)
            model.stage(
                s["stage"],
                packet,
                max_tokens=cap,
                reasoning_effort=f.submission.get("reasoning_effort"),
                before_send=lambda: None,
                on_usage=lambda _: None,
            )
            obs = _events(j, key)["observation:" + cid + ":result"]
            if obs["status"] != "ok":
                return dict(status="unresolved", call_id=cid)
            return observed(plan, obs)


def observed(plan, obs):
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
