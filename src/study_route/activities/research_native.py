"""Bind the existing section writer and its selected search providers to durable calls."""

import json

import httpx

from study_route.agent.model import ModelUnavailable
from study_route.runtime import gateway
from study_route.runtime.contracts import Denied
from study_route.runtime.native import Publication

from . import research
from .durable import RetryActivity, digest


def provider_routes(tools, providers):
    routes = {}
    for name in set(tools) & {"web", "papers"}:
        route = getattr(providers.get(name), "route_id", None)
        if not route:
            raise Denied("研究来源缺少已注册的路由标识")
        routes[name] = route
    return routes


class ResearchActivity(RetryActivity):
    name = "research"
    names = ("research_plan", "research_section")
    pending_key = "retry_indices"

    def retry_indices(self, artifact):
        sections = artifact.get("sections", [])
        return [i for i in research.retry_indices(artifact) if not sections[i]["text"].strip()]

    def reserve(self, db, pid, tid, request):
        routes = provider_routes(request.tools, self.providers)
        route = super().reserve(db, pid, tid, request)
        db.execute("INSERT INTO research_provider_pins VALUES(?,?)", (tid, json.dumps(routes)))
        return route

    def authorize(self, db, pid, req, editions):
        super().authorize(db, pid, req, editions)
        pin = db.execute(
            """SELECT p.routes FROM research_provider_pins p JOIN activity_runs a
                          ON a.id=p.run_id WHERE a.project_id=? AND a.request_id=?""",
            (pid, req.request_id),
        ).fetchone()
        if pin:
            try:
                current = provider_routes(req.tools, self.providers)
            except Denied as exc:
                raise gateway.Failure("scope_changed") from exc
            if current != json.loads(pin[0]):
                raise gateway.Failure("scope_changed")

    def external_steps(self, revision, req):
        return frozenset(
            f"external.{name}.{revision}.{n}"
            for name in set(req.tools) & {"web", "papers"}
            for n in (1, 2)
        )

    def step(self, author, context, artifact, sources, req, stages):
        providers = {}
        for name in set(req.tools) & {"web", "papers"}:
            providers[name] = search_port(stages, name, self.providers[name], author.revision)
        phase, output = research.advance(author, context, artifact, sources, req.tools, providers)
        public_state = reason = None
        if phase == "completed":
            sections = output["sections"]
            if not any(
                s["text"].strip() and (s["sources"] or s["external_sources"]) for s in sections
            ):
                public_state = "failed"
                reason = (
                    "source_gap" if any(s["unavailable"] for s in sections) else "missing_evidence"
                )
            elif any(s["gap"] or s["unavailable"] for s in sections):
                public_state, reason = "partial", "source_gap"
        actions = ("retry-partial",) if phase == "completed" and self.retry_indices(output) else ()
        return Publication(phase, output, reason, actions, public_state)


def search_port(stages, name, provider, revision):
    ordinal = 0

    def authorized(db):
        editions = json.loads(
            db.execute("SELECT editions FROM activity_runs WHERE id=?", (stages.tid,)).fetchone()[0]
        )
        try:
            stages.ports.read(db, stages.pid, editions, [], for_model=True)
        except gateway.Failure:
            return False
        return True

    def query(text):
        nonlocal ordinal
        ordinal += 1

        def checked_provider(term):
            try:
                return provider(term)
            except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError) as exc:
                raise ModelUnavailable(
                    "检索发送结果待核对", reason="external_result_unknown"
                ) from exc

        def fetch():
            hits, unavailable = research.collect(text, [name], {name: checked_provider})
            return {
                "status": "unavailable" if unavailable else "ok",
                "hits": hits,
                "query": digest(text),
            }

        receipt = stages.external(
            f"external.{name}.{revision}.{ordinal}", authorized=authorized, invoke=fetch
        )
        if receipt["status"] == "revoked" or receipt.get("query") != digest(text):
            raise ModelUnavailable("检索授权或输入已改变", reason="scope_changed")
        if receipt["status"] == "unavailable":
            raise OSError("研究来源暂不可用")
        return receipt["hits"]

    return query
