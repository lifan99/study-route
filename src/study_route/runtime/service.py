"""The single transaction owner for admission, client commands and step publication."""

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from uuid import uuid4

from study_route.tracing.calls import TraceSink

from . import effects, gateway, interactions, ledger, store, task_budget, task_commands, tasks
from .contracts import (
    ActivitySubmission,
    Answer,
    ArtifactCommand,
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
    TaskCommand,
    ToolResponse,
    TurnCommand,
    Wait,
)
from .native import (
    ActivityCapability,
    Execution,
    NativeCapability,
    NativeResult,
    Ownership,
    Publication,
)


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
        activity_admissions: frozenset[str] = frozenset(),
        paused_activities: frozenset[str] = frozenset(),
        native_publishers: Mapping[str, Callable[[sqlite3.Connection, sqlite3.Row], int]]
        | None = None,
        public_readers: Mapping[str, PublicReader] | None = None,
        after_stop: Callable[[Callable[[], sqlite3.Connection], str], None] | None = None,
    ):
        if not 0 < lease_seconds <= 3600:
            raise ValueError("执行期限须大于零且不超过一小时")
        self.open_db = open_db
        self.trace_for_turn: Callable[[str, str], TraceSink | None] | None = None
        self.after_stop = after_stop
        self.projection = projection
        self.capabilities = dict(capabilities)
        self.native_publishers = dict(native_publishers or {})
        self.public_readers = dict(public_readers or {})
        self.closed_capabilities: frozenset[str] = frozenset()
        self.activity_admissions = activity_admissions
        self.paused_activities = paused_activities
        self.accepting = accepting
        self.chat_accepting = accepting
        self.lease_seconds = lease_seconds
        chat = self.capabilities.get("chat")
        self._task_chat = isinstance(chat, gateway.GatewayCapability) and chat.task_chat
        self._instance = uuid4().hex
        self._renew_at = 0.0

    def _renew(self, db, *, stopping=False):
        task_commands.drain(db, self)
        for row in tasks.renew(db, self._instance, stopping=stopping):
            if ledger.abandon(db, row["id"]):
                store.transition(
                    db, self, row, "reconciliation_required", reason="external_result_unknown"
                )
            elif row["phase"] == "running":
                store.transition(db, self, row, "interrupted", reason="worker_lost")

    def start_instance(self) -> None:
        if self._task_chat:
            with self._write() as db:
                self._renew(db)
            self._renew_at = time.monotonic() + tasks.INSTANCE_LEASE / 3

    def stop_instance(self) -> None:
        if self._task_chat:
            with self._write() as db:
                self._renew(db, stopping=True)
            self._renew_at = 0.0

    @contextmanager
    def _write(
        self, *, check_stop: str | None = None, task_id=None
    ) -> Iterator[sqlite3.Connection]:
        checks = {check_stop} if check_stop else set()
        stopped = []
        with closing(self.open_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._task_chat and self.after_stop:
                # Include interventions drained on behalf of another worker.
                checks.update(row["current_turn_id"] for row in db.execute(task_commands.PENDING))
                if task_id:
                    row = db.execute(
                        "SELECT current_turn_id FROM agent_tasks WHERE id=?", (task_id,)
                    ).fetchone()
                    if row:
                        checks.add(row[0])
            yield db
            if self.after_stop:
                for tid in checks:
                    if db.execute(
                        """SELECT 1 FROM runtime_turns t JOIN runtime_effects e ON t.id=e.turn_id
                           JOIN runtime_calls c USING(turn_id,step)
                           WHERE t.id=? AND e.staged=1 AND c.state!='completed'
                           AND (t.phase IN ('canceled','failed') OR c.state='canceled')""",
                        (tid,),
                    ).fetchone():
                        stopped.append(tid)
        # Releasing an invalidated stage is safe only after the command commits.
        for tid in stopped:
            self.after_stop(self.open_db, tid)

    def publish(self, db, row):
        if self._task_chat and row["capability"] == "chat":
            task_commands.after_transition(db, row["id"], self.capabilities["chat"].ports)
        publisher = self.native_publishers.get(row["capability"], self.projection.publish)
        return publisher(db, row)

    def enqueue_native(
        self, db, pid, tid, name, route, *, submission: ActivitySubmission | None = None
    ):
        cap = self.capabilities.get(name)
        if not isinstance(cap, NativeCapability) or not cap.supports_route(route):
            raise Denied("原执行能力或路由尚未注册")
        row = db.execute(
            """INSERT INTO runtime_turns(id,project_id,capability,capability_version,replay_safe,
               prompt,phase,native_route,artifact,artifact_revision,submission)
               VALUES(?,?,?,?,?,?,'queued',?,?,?,?) RETURNING *""",
            (
                tid,
                pid,
                name,
                cap.version,
                cap.replay_safe,
                submission.prompt if submission else "",
                route,
                "{}" if submission else None,
                0 if submission else None,
                submission.model_dump_json() if submission else None,
            ),
        ).fetchone()
        return store.transition(db, self, row, "queued")

    def admit(self, project_id: str, req: Submission | ActivitySubmission) -> Snapshot:
        """Resolve the authorized native receipt before the new-admission switch.

        Both transports share the activity's project-scoped send key. A matching V1
        receipt stays with V1. The native projection and queued work appear together.
        """
        with self._write() as db:
            return self.admit_locked(db, project_id, req)

    def admit_locked(self, db, project_id, req):
        """Caller holds BEGIN IMMEDIATE across the compatibility routing decision."""
        if req.capability in self.native_publishers:
            raise Denied("请使用此能力的专用入口")
        prior = self.projection.prior(db, project_id, req.submission_id)
        if prior is not None:
            if prior["engine_version"] != 2:
                raise Conflict("原发送已由旧入口接收")
            row = store.load(db, project_id, prior["turn_id"])
            if row["submission"] is not None:
                submitted = ActivitySubmission.model_validate(req.model_dump(exclude_unset=True))
                if json.loads(row["submission"]) != submitted.model_dump(mode="json"):
                    raise Conflict("同一发送的内容或权限已改变")
                return self.public_snapshot(
                    db, row, Snapshot.model_validate_json(row["admission_receipt"])
                )
            if isinstance(req, ActivitySubmission):
                raise Conflict("同一发送的内容或权限已改变")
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
        if isinstance(req, Submission) and req.has_task_options:
            if not self._task_chat:
                raise Denied("当前协议未开放任务许可和限额")
            if req.selection and req.selection.digest is not None:
                raise Conflict("新任务不可沿用其他任务的许可")
        cap = self.capabilities.get(req.capability)
        if isinstance(cap, ActivityCapability):
            return self._admit_activity(db, project_id, req, cap)
        if isinstance(req, ActivitySubmission):
            raise Denied("此能力未接受这些工具或附件")
        accepting = self.chat_accepting if req.capability == "chat" else self.accepting
        if not accepting or cap is None or req.capability in self.closed_capabilities:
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
        if self._task_chat and req.capability == "chat":
            task_id = tasks.admit(
                db, project_id, req.session_id, req.submission_id, tid, req.model_dump()
            )
            task_budget.configure_requested(db, task_id, req.limits, cap)
        self.projection.reserve(db, project_id, tid, req, editions)
        if self._task_chat and req.capability == "chat":
            task_commands.pin(db, tid)
            # A known admission blocker must be visible before the first task read.
            # Otherwise the worker can invalidate a just-issued cancellation revision.
            if ledger.scope(db, tid)["dispatch_blocker"]:
                task_commands.pause_revoked(db, task_commands.current(db, tid))
        return store.snapshot(store.transition(db, self, row, "queued"))

    def _admit_activity(self, db, project_id, req, cap):
        if req.capability not in self.activity_admissions:
            raise Denied("此能力已停止接收新回合")
        tid = uuid4().hex
        req = ActivitySubmission.model_validate(req.model_dump(exclude_unset=True))
        route = cap.reserve(db, project_id, tid, req)
        updated = self.enqueue_native(db, project_id, tid, req.capability, route, submission=req)
        receipt = store.snapshot(updated)
        self.projection.record_operation(db, updated)
        db.execute(
            "UPDATE runtime_turns SET admission_receipt=? WHERE id=?",
            (receipt.model_dump_json(), tid),
        )
        return receipt

    def _public_visibility(self, db, row, sources: list[dict]) -> PublicVisibility:
        policy = self.public_readers.get(row["capability"])
        return policy(db, row, sources) if policy else PublicVisibility()

    def saved_visibility(
        self, db, pid: str, tid: str, sources: list[dict], *, output: dict | None = None
    ) -> PublicVisibility:
        """Check a saved projection inside the caller's read transaction."""
        try:
            row = store.load(db, pid, tid)
        except KeyError:
            return PublicVisibility("unavailable")
        # The history and activity projections may only return the exact published
        # references. Never validate the runtime row and display a different URL.
        if output is not None and any(
            output.get(key, []) != json.loads(row[key])
            for key in ("sources", "external_sources", "file_sources")
        ):
            return PublicVisibility("unavailable")
        return self._public_visibility(db, row, sources)

    def can_resume_chat(self, db, row) -> bool:
        """A worker can only claim the exact route pinned at admission, including tool protocol."""
        chat = self.capabilities.get("chat")
        pinned = ledger.scope(db, row["id"])
        return bool(
            isinstance(chat, gateway.GatewayCapability)
            and chat.version == row["capability_version"]
            and pinned is not None
            and pinned["route_id"] == chat.ports.route_id
        )

    def public_snapshot(self, db, row, snapshot: Snapshot | None = None) -> Snapshot:
        result = snapshot if snapshot is not None else store.snapshot(row)
        if (
            snapshot is None
            and row["capability"] == "chat"
            and result.allowed_actions
            and result.phase != "reconciliation_required"
            and not self.can_resume_chat(db, row)
        ):
            result = result.model_copy(
                update={"reason": "capability_changed", "allowed_actions": ["cancel"]}
            )
        if (
            result.text is not None
            or result.question is not None
            or result.sources
            or result.artifact
            or result.external_sources
            or result.file_sources
        ) and not (self._public_visibility(db, row, result.sources).answer_visible):
            return result.model_copy(
                update={
                    "sources": [],
                    "external_sources": [],
                    "file_sources": [],
                    "text": None,
                    "question": None,
                    "artifact": None,
                }
            )
        return result

    def command(self, project_id: str, tid: str, cmd: TurnCommand) -> Snapshot:
        with self._write(check_stop=tid if cmd.action == "cancel" else None) as db:
            row = store.load(db, project_id, tid)
            if row["capability"] in self.native_publishers:
                raise Denied("请使用此能力的专用入口")
            return self.public_snapshot(db, row, self._apply(db, row, cmd, "v2"))

    def task_command(
        self, project_id: str, cmd: TaskCommand, *, session_id=None, project=None
    ) -> dict:
        if not self._task_chat:
            raise Denied("任务命令尚未开放")
        with self._write(task_id=cmd.task_id) as db:
            if session_id is not None:
                for target in (cmd.task_id, cmd.other_task_id):
                    if (
                        target
                        and tasks.snapshot(db, project_id, target)["session_id"] != session_id
                    ):
                        raise KeyError("此会话中找不到任务")
            return task_commands.apply(
                db,
                project_id,
                cmd,
                publisher=self,
                ports=self.capabilities["chat"].ports,
                project=project,
            )

    def resume_options(self, db, task, cmd):
        """Only a confirmed scope can start a fresh segment. Never mutate an old pin."""
        pid, tid = task["project_id"], task["current_turn_id"]
        cap = self.capabilities["chat"]
        if not self.chat_accepting or "chat" in self.closed_capabilities:
            raise Denied("工作区未开放聊天")
        diff = task_commands.differences(db, task, cap.ports)
        if cmd.limits:
            task_budget.configure_requested(db, task["id"], cmd.limits, cap)
        choice = cmd.selection
        if not choice and not cmd.recipient_revision:
            if task["state"] == "interrupted" and not set(diff["changes"]) - {"budget"}:
                refresh = getattr(cap.ports, "refresh_materials", None)
                if refresh and (materials := refresh(db, task)):
                    old = store.load(db, pid, tid)
                    if old["capability_version"] != cap.version:
                        raise Conflict("原聊天版本不可继续")
                    effects.discard(db, tid)
                    db.execute(
                        "UPDATE runtime_calls SET state='canceled' WHERE turn_id=? AND state='prepared'",
                        (tid,),
                    )
                    try:
                        self._start_segment(
                            db, task, old, "unblocked", "editions:" + tid, materials
                        )
                    except gateway.Failure as exc:
                        raise Conflict("仍有未结算的操作或缺少可用额度") from exc
            return
        if (
            not choice
            or not choice.mode
            or not cmd.recipient_revision
            or choice.digest != diff["digest"]
        ):
            raise Conflict("请重新核对接收方和本任务的许可")
        # Only a new user grant can replace a frozen admission. A live reply,
        # argument, file preview or attachment is never part of the new prompt.
        successor = uuid4().hex
        req = Submission(
            capability="chat",
            submission_id=successor,
            session_id=task["session_id"],
            prompt=task["goal"],
            selection=choice,
            recipient_revision=cmd.recipient_revision,
            web_requested=choice.web_requested,
            memory=choice.memory,
            # New consent can replace access but cannot waive the evidence requirement.
            **self.projection.source_constraints(db, pid, tid),
        )
        editions = cap.ports.pin(db, pid, req)
        old_pin = ledger.scope(db, tid)
        old_options = json.loads(old_pin["selection"])[-1]
        prior_choice = old_options.get("selection", {})
        prior_choice.pop("digest", None)
        # Library grants are sets, including when reading an older, unsorted pin.
        prior_grants = set(prior_choice.pop("library_ids", ()))
        if (
            not set(diff["changes"]) - {"budget"}
            and prior_grants == set(choice.library_ids)
            and prior_choice
            == choice.model_dump(exclude={"digest", "library_ids"}, exclude_none=True)
            and json.loads(old_pin["editions"]) == editions
        ):
            # Confirming the same settings cannot release a fresh turn or discard a wait.
            return
        if cap.ports.dispatch_blocker(pid, editions):
            raise Conflict("聊天接收方或来源不可用")
        old = store.load(db, pid, tid)
        if old["capability_version"] != cap.version:
            raise Conflict("原聊天版本不可继续")
        new = db.execute(
            """INSERT INTO runtime_turns(id,project_id,capability,capability_version,replay_safe,prompt,phase)
               VALUES(?,?,'chat',?,?,?,'queued') RETURNING *""",
            (successor, pid, cap.version, cap.replay_safe, task["goal"]),
        ).fetchone()
        ledger.pin(db, successor, req, editions, cap.ports.limits, cap.ports.route_id, None)
        db.execute("INSERT INTO agent_task_turns VALUES(?,?)", (successor, task["id"]))
        self.projection.reserve(db, pid, successor, req, editions)
        db.execute(
            "UPDATE agent_tasks SET current_turn_id=?,authority=NULL WHERE id=?",
            (successor, task["id"]),
        )
        task_commands.pin(db, successor)
        if not task_budget.release(
            db, task["id"], successor, progress="unblocked", receipt="consent:" + choice.digest
        ):
            raise Conflict("仍有未结算的操作或缺少可用额度")
        effects.discard(db, tid)
        db.execute(
            "UPDATE runtime_calls SET state='canceled' WHERE turn_id=? AND state='prepared'", (tid,)
        )
        store.transition(db, self, old, "completed", reason="continued")
        store.transition(db, self, new, "queued")

    def tool_response(self, project_id: str, tid: str, cmd: ToolResponse) -> Snapshot:
        with self._write() as db:
            row = store.load(db, project_id, tid)
            if row["capability"] != "chat":
                raise Conflict("请使用对应活动的命令")
            return self._apply(db, row, cmd, "activity")

    def legacy_command(
        self,
        project_id: str,
        tid: str,
        action: str,
        *,
        after: int | None = None,
        answer: str | None = None,
        terminal_ok: bool = False,
        command_id: str | None = None,
        displayed_revision: int | None = None,
    ) -> Snapshot:
        """Translate the observed legacy event to its exact revision and wait slot."""
        with self._write(check_stop=tid if action == "cancel" else None) as db:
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
                    "SELECT revision,wait_id,artifact_revision,phase FROM runtime_events WHERE turn_id=? AND legacy_seq=?",
                    (tid, after),
                ).fetchone()
                if observed is None:
                    raise Conflict("找不到所观察的活动阶段")
                revision, wait_id, artifact_revision, observed_phase = observed
                if displayed_revision is not None and displayed_revision != artifact_revision:
                    raise Conflict("所查看的产物版本与命令阶段不符")
                if (
                    action == "retry"
                    and row["artifact"] is not None
                    and observed_phase == "completed"
                ):
                    action = "retry-partial"
            fallback = f"{action}-{after}" if after is not None else action
            key = command_id or (f"{tid}-{fallback}" if row["artifact"] is not None else fallback)
            cmd: TurnCommand
            if action == "answer" and wait_id and answer is not None:
                cmd = Answer(
                    action="answer",
                    command_id=key,
                    expected_revision=revision,
                    wait_id=wait_id,
                    answer=answer,
                )
            elif (
                action in {"confirm-proposal", "confirm", "retry-partial"}
                and after
                and artifact_revision
            ):
                cmd = ArtifactCommand(
                    action=action,
                    command_id=key,
                    expected_revision=revision,
                    wait_id=wait_id,
                    artifact_revision=artifact_revision,
                )
            elif action in {"cancel", "retry"}:
                # The old cancel has no observed cursor. A repeated cancel returns current state.
                if action == "cancel" and row["artifact"] is not None and after is None:
                    prior = db.execute(
                        """SELECT request FROM runtime_commands WHERE turn_id=? AND origin='activity'
                           AND command_id=?""",
                        (tid, key),
                    ).fetchone()
                    if prior:
                        revision = json.loads(prior[0])["expected_revision"]
                if (
                    action == "cancel"
                    and row["artifact"] is None
                    and (
                        row["phase"] == "canceled"
                        or (terminal_ok and row["phase"] in {"completed", "failed"})
                    )
                ):
                    return store.snapshot(row)
                cmd = Stop(action=action, command_id=key, expected_revision=revision)
            else:
                raise Conflict("当前活动没有这个命令或等待问题")
            return self._apply(db, row, cmd, "legacy")

    def apply_native_command(self, db, row, cmd):
        return self._apply(db, row, cmd, "native")

    def _apply(
        self, db: sqlite3.Connection, row: sqlite3.Row, cmd: TurnCommand | ToolResponse, origin: str
    ) -> Snapshot:
        tid = row["id"]
        request = cmd.model_dump_json()
        # Preserve historical receipts in their original namespace. Activity transports
        # share the same key for every newly accepted command on a structured turn.
        if row["artifact"] is not None or isinstance(cmd, ToolResponse):
            origin = "activity"
            other = db.execute(
                """SELECT 1 FROM runtime_commands c JOIN runtime_turns t ON t.id=c.turn_id
                   WHERE c.origin='activity' AND c.command_id=? AND t.project_id=? AND t.id<>?""",
                (cmd.command_id, row["project_id"], tid),
            ).fetchone()
            if other:
                raise Conflict("操作编号已用于本项目的其他回合")
        saved = db.execute(
            "SELECT request,receipt FROM runtime_commands WHERE turn_id=? AND origin=? AND command_id=?",
            (tid, origin, cmd.command_id),
        ).fetchone()
        if saved:
            if saved["request"] != request:
                raise Conflict("命令编号已用于不同内容")
            return Snapshot.model_validate_json(saved["receipt"])
        if isinstance(cmd, Answer):
            if db.execute(
                "SELECT 1 FROM runtime_waits WHERE turn_id=? AND wait_id=?", (tid, cmd.wait_id)
            ).fetchone():
                raise Conflict("请使用原问题卡回答")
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
        # Previously accepted commands above may return their receipt. A new answer
        # or retry must never strand an old turn in a queue no worker can claim.
        if (
            row["capability"] == "chat"
            and cmd.action in {"answer", "retry"}
            and not self.can_resume_chat(db, row)
        ):
            raise Conflict("旧聊天不能继续，请新开对话")
        if cmd.expected_revision != row["revision"] or cmd.action not in store.actions(row):
            raise Conflict("回合阶段已改变或不可执行此命令")
        if self._task_chat and cmd.action == "answer":
            task_commands.require_input(db, tid)
        if isinstance(cmd, ToolResponse):
            cap = self.capabilities.get("chat")
            if (
                not isinstance(cap, gateway.GatewayCapability)
                or cap.version != row["capability_version"]
            ):
                raise Conflict("此聊天不能继续")
            scope = ledger.scope(db, tid)
            if not scope or scope["route_id"] != cap.ports.route_id or scope["dispatch_blocker"]:
                raise Conflict("聊天权限已改变")
            try:
                gateway.verified_editions(db, cap, row["project_id"], tid, scope, action="resume")
                answer = interactions.accept(db, store.snapshot(row), cmd, ports=cap.ports)
            except gateway.Failure:
                raise Conflict("聊天权限已改变") from None
        if isinstance(cmd, Answer):
            answer = cmd.answer
            if cmd.wait_id != row["wait_id"]:
                raise Conflict("等待问题已改变")
            db.execute("UPDATE runtime_turns SET answer=? WHERE id=?", (cmd.answer, tid))
        if isinstance(cmd, ArtifactCommand):
            if cmd.wait_id != row["wait_id"] or cmd.artifact_revision != row["artifact_revision"]:
                raise Conflict("等待位置或产物版本已改变")
            cap = self.capabilities.get(row["capability"])
            if not isinstance(cap, ActivityCapability) or cap.version != row["capability_version"]:
                raise Conflict("原能力版本尚未安装")
            if (
                not cap.can_continue
                or cmd.action not in cap.commands
                or not cap.supports_route(row["native_route"])
            ):
                raise Conflict("此实现不接受该命令或路由")
            cap.prepare_command(db, row, cmd)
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
        if isinstance(cmd, (Answer, ToolResponse)):
            db.execute(
                "INSERT INTO runtime_answers VALUES(?,?,?,?)",
                (tid, cmd.wait_id, answer, result.model_dump_json()),
            )
        if updated["artifact"] is not None or isinstance(cmd, ToolResponse):
            self.projection.record_operation(db, updated)
        self._receipt(db, tid, origin, cmd, request, result)
        return result

    @staticmethod
    def _receipt(
        db: sqlite3.Connection,
        tid: str,
        origin: str,
        cmd: TurnCommand | ToolResponse,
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
        if self._renew_at and time.monotonic() >= self._renew_at:
            self.start_instance()
        query = "SELECT id FROM runtime_turns WHERE phase='running' AND lease_until<=? LIMIT 1"
        with closing(self.open_db()) as reader:
            if reader.execute(query, (time.time(),)).fetchone() is None and not (
                self._task_chat and reader.execute(task_commands.PENDING).fetchone()
            ):
                return
        with self._write() as db:
            if self._task_chat:
                task_commands.drain(db, self)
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
            if isinstance(cap, ActivityCapability) and not cap.can_continue:
                return False
            if row["native_route"] is not None or isinstance(cap, NativeCapability):
                return isinstance(cap, NativeCapability) and cap.supports_route(row["native_route"])
            route = cap.ports.route_id if isinstance(cap, gateway.GatewayCapability) else None
            return route == row["route_id"]

        def select(db, *, locked=False):
            candidates = db.execute("""SELECT t.id,t.project_id,t.capability,t.capability_version,t.native_route,s.route_id
                FROM runtime_turns t LEFT JOIN runtime_gateway_scopes s ON s.turn_id=t.id
                WHERE t.phase IN ('queued','interrupted') ORDER BY t.rowid""")
            for candidate in candidates:
                tid = candidate["id"]
                if tid in local_running:
                    continue
                if self._task_chat and candidate["capability"] == "chat":
                    if not tasks.claimable(db, tid):
                        continue
                    task = task_commands.current(db, tid)
                    if task_commands.authority_changed(db, task):
                        # Wake the writer even if this worker cannot run the old
                        # route. A different local route alone never revokes it.
                        if not locked:
                            return candidate
                        task_commands.pause_revoked(db, task)
                        continue
                if not matches(candidate):
                    continue
                return candidate
            return None

        with closing(self.open_db()) as reader:
            if select(reader) is None:
                return None
        with self._write() as db:
            # A peer may have taken the hinted job or its session. Re-run the full
            # selection while holding the write lock, including pinned route checks.
            if (
                self._task_chat
                and not tasks.instance_valid(db, self._instance)
                and (
                    self._renew_at or db.execute("SELECT 1 FROM agent_instances LIMIT 1").fetchone()
                )
            ):
                # A direct claim outside running() must not adopt a dead cohort.
                self._renew(db)
                self._renew_at = time.monotonic() + tasks.INSTANCE_LEASE / 3
            selected = select(db, locked=True)
            if selected is None:
                return None
            cap = self.capabilities[selected["capability"]]
            row = store.load(db, selected["project_id"], selected["id"])
            task = (
                task_commands.current(db, row["id"])
                if self._task_chat and row["capability"] == "chat"
                else None
            )
            if task and not task_commands.activate(db, task, cap.ports):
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
                StepInput(task["goal"] if task else owned["prompt"], owned["answer"]),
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
            execution = self._gateway(claim)
            trace = self.trace_for_turn
            if trace and claim.capability is self.capabilities.get("chat"):
                with suppress(Exception):
                    execution.trace_sink = trace(claim.project_id, claim.turn_id)
            return execution.run(claim.context)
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
                    if self._public_visibility(db, row, []).scope != "visible":
                        refs = []
                    else:
                        editions = gateway.verified_editions(db, cap, project_id, tid, pinned)
                        cap.ports.read(db, project_id, editions, refs, for_model=False)
                except gateway.Failure:
                    refs = []
            return ledger.history(db, tid, refs)

    def _continue_chat(self, db, claim, row, continuation):
        """End one segment and queue its charged successor in a single fenced write."""
        tid = claim.turn_id
        task = task_commands.boundary(db, tid, claim.generation)
        progress, receipt = continuation
        execution = self._gateway(claim)
        goal = execution.review_goal(db)
        if not goal["original_allowed"] or goal["needs_input"]:
            raise gateway.Failure("scope_changed")
        if progress == "subgoal" and not any(
            receipt == "effect:" + e["effect_id"] for e in goal["effects"]
        ):
            raise gateway.Failure("external_result_unknown")
        return self._start_segment(db, task, row, progress, receipt)

    def _start_segment(self, db, task, row, progress, receipt, materials=None):
        editions, passages = materials or (None, None)
        tid = row["id"]
        successor = uuid4().hex
        new = db.execute(
            """INSERT INTO runtime_turns(id,project_id,capability,capability_version,replay_safe,prompt,phase)
               SELECT ?,project_id,capability,capability_version,replay_safe,?,'queued'
               FROM runtime_turns WHERE id=? RETURNING *""",
            (successor, task["goal"], tid),
        ).fetchone()
        db.execute(
            """INSERT INTO runtime_gateway_scopes
               SELECT ?,selection,coalesce(?,editions),limits_json,route_id,dispatch_blocker
               FROM runtime_gateway_scopes WHERE turn_id=?""",
            (successor, json.dumps(editions) if editions is not None else None, tid),
        )
        db.execute("INSERT INTO agent_task_turns VALUES(?,?)", (successor, task["id"]))
        refs = ledger.evidence(db, tid)
        self.projection.continue_chat(db, tid, successor, editions)
        if editions is not None:
            refs = [
                ref
                for ref in refs
                if ref["passage_id"] in passages
                and editions.get(ref["material_id"]) == ref["version"]
            ]
        if refs:
            db.execute(
                """INSERT INTO runtime_calls(turn_id,step,state,generation,checkpoint)
                          VALUES(?,'search.seed','completed',0,?)""",
                (successor, json.dumps(refs)),
            )
        db.execute("UPDATE agent_tasks SET current_turn_id=? WHERE id=?", (successor, task["id"]))
        if not task_budget.release(db, task["id"], successor, progress=progress, receipt=receipt):
            raise gateway.Failure("budget_exhausted")
        store.transition(db, self, row, "completed", reason="continued")
        store.transition(db, self, new, "queued")
        return True

    def finish(
        self, claim: Claim, decision: Finish | Wait | gateway.Outcome | NativeResult | None
    ) -> bool:
        """A late or canceled executor has no publication rights, even without a replacement.

        Check time only after taking the write lock. Publication, old projection, domain
        artifact and event all commit together. Provider IO belongs outside this method.
        """
        with self._write(
            check_stop=claim.turn_id
            if isinstance(claim.capability, gateway.GatewayCapability)
            else None
        ) as db:
            row = store.load(db, claim.project_id, claim.turn_id)
            if not store.owns(row, claim.generation):
                return False
            if (
                self._task_chat
                and row["capability"] == "chat"
                and task_commands.interrupt(db, self, row)
            ):
                return False
            if isinstance(claim.capability, NativeCapability):
                if ledger.abandon(db, row["id"]):
                    phase, reason = "reconciliation_required", "external_result_unknown"
                elif isinstance(decision, claim.capability.result_type):
                    owner = Ownership(claim.project_id, claim.turn_id, claim.generation)
                    publication = claim.capability.commit(db, owner, decision)
                    if isinstance(publication, Publication):
                        db.execute(
                            """UPDATE runtime_turns SET artifact=?,artifact_revision=artifact_revision+1,
                            artifact_actions=?,artifact_state=? WHERE id=?""",
                            (
                                json.dumps(publication.artifact, ensure_ascii=False),
                                json.dumps(publication.actions),
                                publication.public_state,
                                row["id"],
                            ),
                        )
                        store.transition(
                            db,
                            self,
                            row,
                            publication.phase,
                            reason=publication.reason,
                            wait_id=uuid4().hex if publication.phase == "waiting_input" else None,
                        )
                        return True
                    phase, reason = publication
                else:
                    phase, reason = "failed", "processing_failed"
                store.transition(db, self, row, phase, reason=reason)
                return True
            if isinstance(claim.capability, gateway.GatewayCapability):
                result = decision if isinstance(decision, gateway.Outcome) else gateway.Outcome()
                if (
                    self._task_chat
                    and row["capability"] == "chat"
                    and result.reason == "waiting_model"
                ):
                    task_commands.wait_for_model(db, claim.turn_id)
                    store.transition(db, self, row, "interrupted", reason="waiting_model")
                    return True
                if self._task_chat and row["capability"] == "chat" and result.continuation:
                    db.execute("SAVEPOINT successor")
                    try:
                        return self._continue_chat(db, claim, row, result.continuation)
                    except gateway.Failure as exc:
                        db.execute("ROLLBACK TO successor")
                        result = gateway.Outcome(reason=exc.reason)
                    finally:
                        db.execute("RELEASE successor")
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
                    self,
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
                    self,
                    row,
                    "reconciliation_required",
                    reason="external_result_unknown",
                )
            return True
