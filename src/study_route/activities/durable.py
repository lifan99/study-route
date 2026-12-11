"""Run one existing activity step under its native ownership and persisted call slots."""

import hashlib
import json
from contextlib import closing
from dataclasses import dataclass, replace

from study_route.agent.model import ModelUnavailable, before_model_call, model_usage
from study_route.agent.routing import RoutedModel
from study_route.agent.runtime import OpenAICompatibleModel
from study_route.materials import library
from study_route.runtime import gateway, ledger, store
from study_route.runtime.contracts import ActivitySubmission, Conflict, Denied
from study_route.runtime.native import ActivityCapability, NativeResult, Publication
from study_route.turns import questions
from study_route.turns.basis import read_frozen_sources

from . import jobs, solve


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Result(NativeResult):
    publication: Publication


class Author:
    def __init__(self, stages, model, revision):
        self.stages = stages
        self.model = model
        self.revision = revision
        self.index = 0

    def compose(self, *, name, instructions, context, schema):
        self.index += 1
        key = f"{name}.{self.revision}.{self.index}"
        identity = digest([name, instructions, context, schema])

        def invoke(_, *, max_tokens, before_send, on_usage):
            fence = before_model_call.set(before_send)
            meter = model_usage.set(on_usage)
            try:
                try:
                    reply = self.model.compose(
                        name=name,
                        instructions=instructions,
                        context=context,
                        schema=schema,
                        max_tokens=max_tokens,
                        require_final_200=True,
                    )
                except ModelUnavailable as exc:
                    if exc.reason not in {
                        "model_request_rejected",
                        "model_output_invalid",
                        "model_output_truncated",
                        "model_refused",
                    }:
                        raise
                    return {"identity": identity, "error": exc.reason}
                except json.JSONDecodeError:
                    return {"identity": identity, "error": "model_output_invalid"}
                return {"identity": identity, "reply": reply}
            finally:
                model_usage.reset(meter)
                before_model_call.reset(fence)

        receipt = self.stages.model(key, invoke, max_tokens=2200)
        if receipt["identity"] != identity:
            raise gateway.Failure("scope_changed")
        if "error" in receipt:
            raise ModelUnavailable("模型未返回可用结果", reason=receipt["error"])
        return receipt["reply"]


class Inputs:
    """Recheck the same project grant, original question and passages at each send."""

    limits = ledger.Limits(
        stage_output_tokens=2200, turn_output_tokens=65536, max_model_calls=64, max_searches=0
    )

    def __init__(self, activity, req, sources):
        self.activity = activity
        self.req = req
        self.sources = sources
        self.route_id = activity.route

    def read(self, db, pid, editions, refs, *, for_model):
        self.activity.authorize(db, pid, self.req, editions)
        if self.sources:
            current = library.read_passages(db, pid, self.req.material_ids, self.sources)
            if [(p["id"], p["text"]) for p in current] != [
                (p["id"], p["text"]) for p in self.sources
            ]:
                raise gateway.Failure("scope_changed")
        return self.sources


class DurableActivity(ActivityCapability[Result]):
    result_type = Result
    names: tuple[str, ...]
    name: str

    def __init__(self, model, enabled, providers, permits):
        self.model = model
        self.enabled = enabled
        self.providers = providers
        self.permits = permits

    @property
    def route(self):
        routes = []
        for stage in self.names:
            model = self.model.client(stage) if isinstance(self.model, RoutedModel) else self.model
            if not isinstance(model, OpenAICompatibleModel) or not model.configured:
                return None
            routes.append((stage, model.teaching_route))
        return digest(routes)

    def supports_route(self, route):
        return route is not None and route == self.route

    def original_question(self, db, pid, req):
        if not req.question_id:
            return None
        card = questions.public_card(db, req.objective_id, req.question_id)
        if not card:
            raise gateway.Failure("scope_changed")
        practice = questions.practice_card(db, req.objective_id, req.question_id)
        if practice:
            refs = json.loads(practice["grading"]).get("sources", [])
            if not read_frozen_sources(db, pid, req.material_ids, refs):
                raise gateway.Failure("scope_changed")
        return card

    def authorize(self, db, pid, req, editions):
        try:
            jobs.authorize(req, self.enabled, self.providers)
            jobs.check_scope(db, pid, req, editions)
            attachments = jobs.attachment_text(db, pid, req)
            card = self.original_question(db, pid, req)
            pin = db.execute(
                """SELECT p.* FROM activity_input_pins p JOIN activity_runs a ON a.id=p.run_id
                   WHERE a.project_id=? AND a.request_id=?""",
                (pid, req.request_id),
            ).fetchone()
            if pin and (
                json.loads(pin["question"]) != card
                or pin["attachment_digest"] != digest(attachments)
            ):
                raise gateway.Failure("scope_changed")
        except (jobs.Denied, KeyError) as exc:
            raise gateway.Failure("scope_changed") from exc
        if not self.permits(self.name, pid, req, editions):
            raise gateway.Failure("egress_denied")

    def reserve(self, db, pid, tid, request):
        if not self.route:
            raise Denied("此活动尚未安装可核对发送结果的模型")
        req = jobs.Request(
            activity=self.name,
            request_id=request.submission_id,
            **request.model_dump(exclude={"capability", "submission_id"}),
        )
        view = jobs.start(db, pid, req, self.enabled, self.providers, runtime_id=tid)
        try:
            self.authorize(db, pid, req, view["editions"])
        except gateway.Failure as exc:
            raise Denied("活动所需来源或外发权限不可用") from exc
        db.execute(
            "INSERT INTO activity_input_pins VALUES(?,?,?)",
            (
                tid,
                json.dumps(self.original_question(db, pid, req), ensure_ascii=False),
                digest(jobs.attachment_text(db, pid, req)),
            ),
        )
        return self.route

    def inputs(self, db, pid, req, editions, artifact):
        return jobs.read_scope(db, pid, req, editions, req.prompt)

    def working_artifact(self, db, run_id, artifact):
        return artifact

    def external_steps(self, revision, req):
        return frozenset()

    def step(self, author, context, artifact, sources, req, stages):
        raise NotImplementedError

    def execute(self, execution):
        tid, pid = execution.turn_id, execution.project_id
        with closing(execution.open_db()) as db:
            db.execute("BEGIN")
            row = store.load(db, pid, tid)
            activity = jobs.load(db, pid, tid)
            req = jobs.Request.model_validate_json(activity["spec"])
            editions = json.loads(activity["editions"])
            artifact = self.working_artifact(db, tid, json.loads(activity["output"]))
        try:
            with closing(execution.open_db()) as db:
                db.execute("BEGIN")
                execution.require_owner(db)
                self.authorize(db, pid, req, editions)
                sources, attachments = self.inputs(db, pid, req, editions, artifact)
                context = {
                    "prompt": req.prompt,
                    "passages": [{"id": p["id"], "text": p["text"][:1600]} for p in sources],
                    "attachments": attachments,
                }
                if req.question_id:
                    context["question"] = questions.public_card(
                        db, req.objective_id, req.question_id
                    )
            ports = Inputs(self, req, sources)
            with execution.write() as db:
                execution.require_owner(db)
                if not ledger.scope(db, tid):
                    pinned = ActivitySubmission.model_validate_json(row["submission"])
                    ledger.pin(db, tid, pinned, editions, ports.limits, row["native_route"], None)
            stages = gateway.Execution(
                execution.open_db,
                execution.write,
                gateway.GatewayCapability(
                    ports, external_steps=self.external_steps(row["artifact_revision"], req)
                ),
                pid,
                tid,
                execution.generation,
            )
            author = Author(stages, self.model, row["artifact_revision"])
            return Result(self.step(author, context, artifact, sources, req, stages))
        except (gateway.Failure, ModelUnavailable) as exc:
            return Result(Publication("failed", artifact, reason=exc.reason))
        except (jobs.Denied, KeyError):
            return Result(Publication("failed", artifact, reason="scope_changed"))
        except (ValueError, TypeError, IndexError):
            return Result(Publication("failed", artifact, reason="invalid_output"))

    def commit(self, db, owner, result):
        run = jobs.load(db, owner.project_id, owner.turn_id)
        try:
            self.authorize(
                db,
                owner.project_id,
                jobs.Request.model_validate_json(run["spec"]),
                json.loads(run["editions"]),
            )
        except gateway.Failure as exc:
            return Publication("failed", json.loads(run["output"]), reason=exc.reason)
        return result.publication


class SolveActivity(DurableActivity):
    name = "solve"
    names = ("solve_plan", "solve_step")

    def step(self, author, context, artifact, sources, req, stages):
        phase, output = solve.advance(author, context, artifact, sources)
        return Publication(
            phase,
            output,
            reason=output.get("stop_reason"),
            public_state="partial" if phase == "failed" and output["steps"] else None,
        )


class RetryActivity(DurableActivity):
    """Persist only the still-valid domain indices, outside the public report."""

    commands = frozenset({"retry-partial"})
    pending_key: str

    def retry_indices(self, artifact):
        raise NotImplementedError

    def prepare_command(self, db, row, command):
        if command.action != "retry-partial":
            return super().prepare_command(db, row, command)
        indices = self.retry_indices(json.loads(row["artifact"]))
        if not indices:
            raise Conflict("当前产物没有可补做的部分")
        run = jobs.load(db, row["project_id"], row["id"])
        try:
            self.authorize(
                db,
                row["project_id"],
                jobs.Request.model_validate_json(run["spec"]),
                json.loads(run["editions"]),
            )
        except gateway.Failure as exc:
            raise Denied("活动权限已改变") from exc
        self.save_pending(db, row["id"], indices)

    def save_pending(self, db, rid, indices):
        db.execute(
            "INSERT INTO activity_continuations VALUES(?,?) ON CONFLICT(run_id) DO UPDATE SET pending=excluded.pending",
            (rid, json.dumps(indices)),
        )

    def working_artifact(self, db, run_id, artifact):
        saved = db.execute(
            "SELECT pending FROM activity_continuations WHERE run_id=?", (run_id,)
        ).fetchone()
        if saved and (indices := json.loads(saved[0])):
            return artifact | {self.pending_key: indices}
        return artifact

    def commit(self, db, owner, result):
        publication = super().commit(db, owner, result)
        output = dict(publication.artifact)
        self.save_pending(db, owner.turn_id, output.pop(self.pending_key, []))
        return replace(publication, artifact=output)
