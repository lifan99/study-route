"""The single transaction owner for admission, client commands and step publication."""

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from uuid import uuid4

from . import gateway, ledger, store
from .contracts import (
    Answer,
    Capability,
    Conflict,
    Denied,
    Finish,
    Projection,
    PublicReader,
    PublicVisibility,
    Snapshot,
    StepInput,
    Stop,
    Submission,
    TurnCommand,
    Wait,
)
from .native import Execution, NativeCapability, NativeResult, Ownership


@dataclass(frozen=True)
class Claim:
    project_id: str
    turn_id: str
    generation: int
    capability: Capability | gateway.GatewayCapability | NativeCapability
    context: StepInput


class TurnService:
    def __init__(
        self,
        open_db: Callable[[], sqlite3.Connection],
        projection: Projection,
        capabilities: Mapping[str, Capability | gateway.GatewayCapability | NativeCapability],
        *,
        accepting: bool,
        lease_seconds: float,
        native_publishers: Mapping[str, Callable[[sqlite3.Connection, sqlite3.Row], int]]
        | None = None,
        public_readers: Mapping[str, PublicReader] | None = None,
    ):
        if not 0 < lease_seconds <= 3600:
            raise ValueError("执行期限须大于零且不超过一小时")
        self.open_db = open_db
        self.projection = projection
        self.capabilities = dict(capabilities)
        self.native_publishers = dict(native_publishers or {})
        self.public_readers = dict(public_readers or {})
        self.closed_capabilities: frozenset[str] = frozenset()
        self.accepting = accepting
        self.lease_seconds = lease_seconds

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self.open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def publish(self, db, row):
        publisher = self.native_publishers.get(row["capability"], self.projection.publish)
        return publisher(db, row)

    def enqueue_native(self, db, pid, tid, name, route):
        cap = self.capabilities.get(name)
        if not isinstance(cap, NativeCapability) or not cap.supports_route(route):
            raise Denied("教学执行实现尚未注册")
        row = db.execute(
            """INSERT INTO runtime_turns(id,project_id,capability,capability_version,replay_safe,
               prompt,phase,native_route) VALUES(?,?,?,?,1,'','queued',?) RETURNING *""",
            (tid, pid, name, cap.version, route),
        ).fetchone()
        store.transition(db, self, row, "queued")

    def admit(self, project_id: str, req: Submission) -> Snapshot:
        """Resolve the authorized native receipt before the new-admission switch.

        Both transports share the activity's project-scoped send key. A matching V1
        receipt stays with V1. The native projection and queued work appear together.
        """
        with self._write() as db:
            if req.capability in self.native_publishers:
                raise Denied("请使用此能力的专用入口")
            prior = self.projection.prior(db, project_id, req.submission_id)
            if prior is not None:
                if prior["engine_version"] != 2:
                    raise Conflict("原发送已由旧入口接收")
                row = store.load(db, project_id, prior["turn_id"])
                scope = ledger.scope(db, row["id"])
                selection_matches = (
                    scope["selection"] == ledger.selection(req)
                    if scope
                    else not req.material_ids and req.editions is None
                )
                if not selection_matches or (row["capability"], row["prompt"]) != (
                    req.capability,
                    req.prompt,
                ):
                    raise Conflict("同一发送的内容或能力已改变")
                return self.public_snapshot(db, row)
            cap = self.capabilities.get(req.capability)
            if not self.accepting or cap is None or req.capability in self.closed_capabilities:
                raise Denied("工作区未开放此能力的新回合")
            editions = {}
            if isinstance(cap, gateway.GatewayCapability):
                editions = cap.ports.pin(db, project_id, req)
            elif req.material_ids or req.editions is not None:
                raise Denied("此能力未获准使用资料")
            tid = uuid4().hex
            row = db.execute(
                """INSERT INTO runtime_turns
                (id,project_id,capability,capability_version,replay_safe,prompt,phase)
                VALUES(?,?,?,?,?,?,'queued') RETURNING *""",
                (tid, project_id, req.capability, cap.version, cap.replay_safe, req.prompt),
            ).fetchone()
            self.projection.reserve(db, project_id, tid, req, editions)
            if isinstance(cap, gateway.GatewayCapability):
                ledger.pin(
                    db,
                    tid,
                    req,
                    editions,
                    cap.ports.limits,
                    cap.ports.route_id,
                    cap.ports.dispatch_blocker(project_id, editions),
                )
            return store.snapshot(store.transition(db, self, row, "queued"))

    def _public_visibility(self, db, row, sources: list[dict]) -> PublicVisibility:
        policy = self.public_readers.get(row["capability"])
        return policy(db, row, sources) if policy else PublicVisibility()

    def saved_visibility(self, db, pid: str, tid: str, sources: list[dict]) -> PublicVisibility:
        """Check a saved projection inside the caller's read transaction."""
        try:
            row = store.load(db, pid, tid)
        except KeyError:
            return PublicVisibility("unavailable")
        return self._public_visibility(db, row, sources)

    def public_snapshot(self, db, row, snapshot: Snapshot | None = None) -> Snapshot:
        result = snapshot if snapshot is not None else store.snapshot(row)
        if (
            result.text is not None
            or result.question is not None
            or result.sources
            or result.external_sources
        ) and not (self._public_visibility(db, row, result.sources).answer_visible):
            return result.model_copy(
                update={"sources": [], "external_sources": [], "text": None, "question": None}
            )
        return result

    def command(self, project_id: str, tid: str, cmd: TurnCommand) -> Snapshot:
        with self._write() as db:
            row = store.load(db, project_id, tid)
            if row["capability"] in self.native_publishers:
                raise Denied("请使用此能力的专用入口")
            return self.public_snapshot(db, row, self._apply(db, row, cmd, "v2"))

    def legacy_command(
        self,
        project_id: str,
        tid: str,
        action: str,
        *,
        after: int | None = None,
        answer: str | None = None,
        terminal_ok: bool = False,
    ) -> Snapshot:
        """Translate the observed legacy event to its exact revision and wait slot."""
        with self._write() as db:
            row = store.load(db, project_id, tid)
            if row["capability"] in self.native_publishers:
                raise Conflict("请使用此能力的专用命令入口")
            revision = row["revision"]
            wait_id = None
            if after is not None:
                # A Python integer may exceed SQLite's integer range. Reject it before binding.
                if not 0 < after <= 2**63 - 1:
                    raise Conflict("找不到所观察的活动阶段")
                observed = db.execute(
                    "SELECT revision,wait_id FROM runtime_events WHERE turn_id=? AND legacy_seq=?",
                    (tid, after),
                ).fetchone()
                if observed is None:
                    raise Conflict("找不到所观察的活动阶段")
                revision, wait_id = observed
            key = f"{action}-{after}" if after is not None else action
            cmd: TurnCommand
            if action == "answer" and wait_id and answer is not None:
                cmd = Answer(
                    action="answer",
                    command_id=key,
                    expected_revision=revision,
                    wait_id=wait_id,
                    answer=answer,
                )
            elif action in {"cancel", "retry"}:
                # The old cancel has no observed cursor. A repeated cancel returns current state.
                if action == "cancel" and (
                    row["phase"] == "canceled"
                    or (terminal_ok and row["phase"] in {"completed", "failed"})
                ):
                    return store.snapshot(row)
                cmd = Stop(action=action, command_id=key, expected_revision=revision)
            else:
                raise Conflict("当前活动没有这个命令或等待问题")
            return self._apply(db, row, cmd, "legacy")

    def apply_native_command(self, db, row, cmd):
        return self._apply(db, row, cmd, "native")

    def _apply(
        self, db: sqlite3.Connection, row: sqlite3.Row, cmd: TurnCommand, origin: str
    ) -> Snapshot:
        tid = row["id"]
        request = cmd.model_dump_json()
        saved = db.execute(
            "SELECT request,receipt FROM runtime_commands WHERE turn_id=? AND origin=? AND command_id=?",
            (tid, origin, cmd.command_id),
        ).fetchone()
        if saved:
            if saved["request"] != request:
                raise Conflict("命令编号已用于不同内容")
            return Snapshot.model_validate_json(saved["receipt"])
        if isinstance(cmd, Answer):
            prior = db.execute(
                "SELECT answer,receipt FROM runtime_answers WHERE turn_id=? AND wait_id=?",
                (tid, cmd.wait_id),
            ).fetchone()
            if prior:
                if prior["answer"] != cmd.answer:
                    raise Conflict("原等待问题已接受另一份答复")
                result = Snapshot.model_validate_json(prior["receipt"])
                self._receipt(db, tid, origin, cmd, request, result)
                return result
        if cmd.expected_revision != row["revision"] or cmd.action not in store.actions(row):
            raise Conflict("回合阶段已改变或不可执行此命令")
        if isinstance(cmd, Answer):
            if cmd.wait_id != row["wait_id"]:
                raise Conflict("等待问题已改变")
            db.execute("UPDATE runtime_turns SET answer=? WHERE id=?", (cmd.answer, tid))
        if cmd.action == "cancel":
            ledger.abandon(db, tid)
            db.execute(
                "UPDATE runtime_calls SET state='canceled' WHERE turn_id=? AND state='prepared'",
                (tid,),
            )
        updated = store.transition(
            db,
            self,
            row,
            "canceled" if cmd.action == "cancel" else "queued",
            reason="canceled" if cmd.action == "cancel" else None,
        )
        result = store.snapshot(updated)
        if isinstance(cmd, Answer):
            db.execute(
                "INSERT INTO runtime_answers VALUES(?,?,?,?)",
                (tid, cmd.wait_id, cmd.answer, result.model_dump_json()),
            )
        self._receipt(db, tid, origin, cmd, request, result)
        return result

    @staticmethod
    def _receipt(
        db: sqlite3.Connection,
        tid: str,
        origin: str,
        cmd: TurnCommand,
        request: str,
        result: Snapshot,
    ) -> None:
        db.execute(
            "INSERT INTO runtime_commands VALUES(?,?,?,?,?)",
            (tid, origin, cmd.command_id, request, result.model_dump_json()),
        )

    def reap_expired(self) -> None:
        """Record the lost execution right even on a host with no installed capability.

        A safe interrupted step waits for its pinned implementation. A potentially
        dispatched external operation remains visible for reconciliation.
        """
        query = "SELECT id FROM runtime_turns WHERE phase='running' AND lease_until<=? LIMIT 1"
        with closing(self.open_db()) as reader:
            if reader.execute(query, (time.time(),)).fetchone() is None:
                return
        with self._write() as db:
            expired = db.execute(
                """SELECT * FROM runtime_turns WHERE phase='running' AND lease_until<=?
                               ORDER BY lease_until LIMIT 32""",
                (time.time(),),
            ).fetchall()
            for row in expired:
                dispatched = ledger.abandon(db, row["id"])
                if row["replay_safe"] and not dispatched:
                    store.transition(db, self, row, "interrupted", reason="worker_lost")
                else:
                    store.transition(
                        db,
                        self,
                        row,
                        "reconciliation_required",
                        reason="external_result_unknown",
                    )

    def claim(self, local_running: frozenset[str] = frozenset()) -> Claim | None:
        """Pick a compatible step without a write lock; atomically recheck its right to run.

        A still-running local callback retains a slot until it exits. A separate
        compatible process may take over a fenced replayable step.
        """

        def matches(row: sqlite3.Row) -> bool:
            cap = self.capabilities.get(row["capability"])
            if cap is None or cap.version != row["capability_version"]:
                return False
            if row["native_route"] is not None or isinstance(cap, NativeCapability):
                return isinstance(cap, NativeCapability) and cap.supports_route(row["native_route"])
            route = cap.ports.route_id if isinstance(cap, gateway.GatewayCapability) else None
            return route == row["route_id"]

        with closing(self.open_db()) as reader:
            candidates = reader.execute("""SELECT t.id,t.project_id,t.capability,t.capability_version,t.native_route,s.route_id
                FROM runtime_turns t LEFT JOIN runtime_gateway_scopes s ON s.turn_id=t.id
                WHERE t.phase IN ('queued','interrupted') ORDER BY t.rowid""")
            selected = next(
                (r for r in candidates if r["id"] not in local_running and matches(r)),
                None,
            )
        if selected is None:
            return None
        cap = self.capabilities[selected["capability"]]
        with self._write() as db:
            row = store.load(db, selected["project_id"], selected["id"])
            if row["phase"] not in {"queued", "interrupted"}:
                return None
            pinned = ledger.scope(db, row["id"])
            if (pinned["route_id"] if pinned else None) != selected["route_id"]:
                return None
            if cap.replay_safe != bool(row["replay_safe"]):
                store.transition(
                    db, self, row, "reconciliation_required", reason="capability_changed"
                )
                return None
            if row["generation"] >= store.MAX_CLAIMS:
                store.transition(db, self, row, "failed", reason="budget_exhausted")
                return None
            if row["phase"] == "interrupted":
                row = store.transition(db, self, row, "queued")
            db.execute(
                "UPDATE runtime_turns SET generation=generation+1,lease_until=? WHERE id=?",
                (time.time() + self.lease_seconds, row["id"]),
            )
            owned = store.transition(db, self, row, "running")
            return Claim(
                owned["project_id"],
                owned["id"],
                owned["generation"],
                cap,
                StepInput(owned["prompt"], owned["answer"]),
            )

    def _gateway(self, claim: Claim) -> gateway.Execution:
        assert isinstance(claim.capability, gateway.GatewayCapability)
        return gateway.Execution(
            self.open_db,
            self._write,
            claim.capability,
            claim.project_id,
            claim.turn_id,
            claim.generation,
        )

    def _native(self, claim):
        return Execution(
            claim.project_id, claim.turn_id, claim.generation, self.open_db, self._write
        )

    def execute(self, claim: Claim) -> Finish | Wait | gateway.Outcome | NativeResult:
        if isinstance(claim.capability, NativeCapability):
            return claim.capability.execute(self._native(claim))
        if isinstance(claim.capability, gateway.GatewayCapability):
            return self._gateway(claim).run(claim.context)
        return claim.capability.step(claim.context)

    def calls(self, project_id: str, tid: str) -> ledger.History:
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            row = store.load(db, project_id, tid)
            cap = self.capabilities.get(row["capability"])
            refs = []
            pinned = ledger.scope(db, tid)
            if (
                pinned
                and isinstance(cap, gateway.GatewayCapability)
                and cap.version == row["capability_version"]
            ):
                refs = ledger.evidence(db, tid)
                try:
                    editions = json.loads(pinned["editions"])
                    if self._public_visibility(db, row, []).scope != "visible":
                        refs = []
                    else:
                        if cap.guard:
                            cap.guard(db, project_id, tid)
                        cap.ports.read(db, project_id, editions, refs, for_model=False)
                except gateway.Failure:
                    refs = []
            return ledger.history(db, tid, refs)

    def finish(
        self, claim: Claim, decision: Finish | Wait | gateway.Outcome | NativeResult | None
    ) -> bool:
        """A late or canceled executor has no publication rights, even without a replacement.

        Check time only after taking the write lock. Publication, old projection, domain
        artifact and event all commit together. Provider IO belongs outside this method.
        """
        with self._write() as db:
            row = store.load(db, claim.project_id, claim.turn_id)
            if not store.owns(row, claim.generation):
                return False
            if isinstance(claim.capability, NativeCapability):
                if ledger.abandon(db, row["id"]):
                    phase, reason = "reconciliation_required", "external_result_unknown"
                elif isinstance(decision, claim.capability.result_type):
                    owner = Ownership(claim.project_id, claim.turn_id, claim.generation)
                    phase, reason = claim.capability.commit(db, owner, decision)
                else:
                    phase, reason = "failed", "processing_failed"
                store.transition(db, self, row, phase, reason=reason)
                return True
            if isinstance(claim.capability, gateway.GatewayCapability):
                result = decision if isinstance(decision, gateway.Outcome) else gateway.Outcome()
                return self._gateway(claim).publish(db, self, row, result)
            if (
                isinstance(decision, Wait)
                and isinstance(decision.question, str)
                and 0 < len(decision.question.strip()) <= 2000
            ):
                if row["generation"] >= store.MAX_CLAIMS:
                    store.transition(db, self, row, "failed", reason="budget_exhausted")
                    return True
                store.transition(
                    db,
                    self.projection,
                    row,
                    "waiting_input",
                    reason="clarification_required",
                    wait_id=uuid4().hex,
                    question=decision.question,
                )
            elif (
                isinstance(decision, Finish)
                and isinstance(decision.text, str)
                and 0 < len(decision.text.strip()) <= 16000
            ):
                store.transition(db, self, row, "completed", text=decision.text)
            elif row["replay_safe"]:
                store.transition(db, self, row, "failed", reason="execution_failed")
            else:
                store.transition(
                    db,
                    self.projection,
                    row,
                    "reconciliation_required",
                    reason="external_result_unknown",
                )
            return True
