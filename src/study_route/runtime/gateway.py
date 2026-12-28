"""Run bounded tool and model stages under one lease without holding SQLite over IO."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager, closing, contextmanager
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from study_route.tracing.calls import CallKey, TraceSink, bind_call, confirm_attempt

from . import (
    corrections,
    decision_items,
    delivery_issue,
    effects,
    interactions,
    ledger,
    pilot_quota,
    store,
    task_budget,
    task_commands,
    tasks,
)
from .contracts import (
    Conflict,
    ProvisionalUsage,
    Publication,
    Publisher,
    StepInput,
    Submission,
    WaitCard,
)
from .ledger import Limits
from .tool_budget import stage_cap

StageAuthorization = Callable[[sqlite3.Connection], bool]
STAGE_SCOPE_CHANGED = "stage_scope_changed"


def verified_editions(db, cap, pid, tid, pinned, *, action="read"):
    editions = json.loads(pinned["editions"])
    kwargs = (
        {"action": action}
        if cap.task_chat and cap.guard == getattr(cap.ports, "guard", None)
        else {}
    )
    verified = cap.guard(db, pid, tid, **kwargs) if cap.guard else None
    if verified is not None:
        if verified != editions:
            raise Failure("scope_changed")
        return verified
    return editions


class Failure(ValueError):
    """A stable, non-sensitive domain reason safe for the public progress view."""

    def __init__(self, reason: str, *, stage: str | None = None, used: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.stage = stage
        self.used = used


def validate_native_slots(history, actions):
    """Correlate the entire task before recovery executes even its first tool."""
    # The two-column validator also accepts legacy cursors without action details.
    if not isinstance(actions, dict):
        actions = dict.fromkeys((tid, step) for tid, step in actions)
    physical = {
        (tid, step) for tid, step in actions if ledger.is_action(step) and step != "search.seed"
    }
    seen = set()
    next_step, starts = {}, {}
    for index, row in enumerate(history):
        tid = row["turn_id"]
        number = next_step.get(tid, 0)
        if row["step"] not in (f"plan.{number}", f"answer.{number}"):
            raise Failure("model_output_invalid")
        next_step[tid] = number + 1
        row["children"] = []
        if row["state"] in ("prepared", "failed", "canceled"):
            continue
        if row["state"] != "completed":
            raise Failure("model_output_invalid")
        if row.get("invalidated"):
            if row["checkpoint"] is not None:
                raise Failure("model_output_invalid")
            continue
        plan = decision_items.read(row["checkpoint"])
        group = decision_items.items(plan)
        if group and row["step"].startswith("answer."):
            raise Failure("model_output_invalid")
        unfinished = False
        stopped = False
        for item in group:
            cid = item.get("native_id")
            if not isinstance(cid, str) or not cid or cid in seen:
                raise Failure("model_output_invalid")
            seen.add(cid)
            if unfinished and item.get("state") != "pending":
                raise Failure("model_output_invalid")
            if stopped and item.get("state") not in ("pending", "skipped"):
                raise Failure("model_output_invalid")
            slot = item.get("slot")
            key = tid, slot
            if slot:
                channel = "search" if item["channel"] == "local" else item["channel"]
                count = starts.get((tid, channel), 0) + 1
                if slot != f"{channel}.{count}":
                    raise Failure("model_output_invalid")
                starts[tid, channel] = count
            action = actions.get(key)
            child = item | dict(
                action_state=None,
                result=None,
                binding=None,
                effect_id=None,
                action_invalidated=False,
            )
            if action:
                child.update(action)
            row["children"].append(child)
            if not slot:
                unfinished |= item.get("state") == "pending"
                continue
            state = child["action_state"]
            if state not in (None, "completed", "prepared", "failed", "canceled"):
                raise Failure("model_output_invalid")
            if child["action_invalidated"]:
                if (
                    state != "completed"
                    or item["channel"] != "external"
                    or child["result"] is not None
                ):
                    raise Failure("model_output_invalid")
            elif state == "completed" and not child["result"]:
                raise Failure("external_result_unknown")
            if child["effect_id"] and (
                item["channel"] != "write" or child["binding"] != item["binding_digest"]
            ):
                raise Failure("external_result_unknown")
            if state and item["channel"] == "write" and not child["effect_id"]:
                raise Failure("external_result_unknown")
            if item.get("state") == "completed" and state != "completed":
                raise Failure("external_result_unknown")
            if item.get("state") == "waiting" and state not in (
                "prepared",
                "completed",
                "canceled",
            ):
                raise Failure("external_result_unknown")
            # A failed or fenced call may end its group. Only an actual
            # completed receipt allows another binding in that same decision.
            stopped = state != "completed" or child["action_invalidated"]
            if not stopped and "items" in plan:
                child["state"] = "completed"
            if state == "prepared" and index != len(history) - 1:
                raise Failure("model_output_invalid")
            unfinished = key not in physical or state == "prepared"
            physical.discard(key)
        if unfinished and index + 1 < len(history) and history[index + 1]["turn_id"] == tid:
            raise Failure("model_output_invalid")
    if physical:
        raise Failure("model_output_invalid")


def native_records(db, task):
    """One verified ledger view for both recovery and reusable passage selection."""
    task_id = task["id"]
    history = [
        dict(row)
        for row in db.execute(
            """SELECT p.turn_id,p.step,p.state,p.checkpoint,p.invalidated,
            a.rowid < (SELECT rowid FROM agent_task_turns WHERE turn_id=?) AS before_consent,
            charge.correction_keys AS sent_keys
            FROM agent_task_turns a JOIN runtime_calls p USING(turn_id)
            LEFT JOIN runtime_call_attempts charge ON charge.turn_id=p.turn_id
                AND charge.step=p.step AND charge.attempt=p.attempts AND charge.state='settled'
            WHERE a.task_id=? AND (p.step GLOB 'plan.*' OR p.step GLOB 'answer.*')
            ORDER BY a.rowid,p.rowid""",
            (tasks.authorized_start(db, task), task_id),
        )
    ]
    actions = {
        (tid, slot): dict(
            action_state=state,
            result=result,
            binding=binding,
            effect_id=eid,
            action_invalidated=invalidated,
        )
        for tid, slot, state, result, binding, eid, invalidated in db.execute(
            """SELECT c.turn_id,c.step,c.state,c.checkpoint,e.binding,e.effect_id,c.invalidated
               FROM runtime_calls c JOIN agent_task_turns t USING(turn_id)
               LEFT JOIN runtime_effects e USING(turn_id,step)
               WHERE t.task_id=?""",
            (task_id,),
        )
        if ledger.is_action(slot)
    }
    validate_native_slots(history, actions)
    # A charged action with a lost call row can never become a fresh slot.
    missing = db.execute(
        """SELECT a.step FROM runtime_call_attempts a JOIN agent_task_turns t USING(turn_id)
           LEFT JOIN runtime_calls c USING(turn_id,step)
           WHERE t.task_id=? AND c.step IS NULL AND a.state<>'unsent'""",
        (task_id,),
    )
    if any(ledger.is_action(step) and step != "search.seed" for (step,) in missing):
        raise Failure("external_result_unknown")
    return history


class Ports(Protocol):
    limits: Limits
    route_id: str

    def dispatch_blocker(self, pid: str, editions: dict) -> str | None: ...
    def pin(self, db: sqlite3.Connection, pid: str, req: Submission) -> dict[str, str]: ...
    def read(
        self, db: sqlite3.Connection, pid: str, editions: dict, refs: list[dict], *, for_model: bool
    ) -> list[dict]: ...
    def search(
        self, db: sqlite3.Connection, pid: str, editions: dict, prompt: str
    ) -> list[dict]: ...
    def answer(
        self,
        prompt: str,
        passages: list[dict],
        *,
        max_tokens: int,
        before_send: Callable[[], None],
        on_usage: Callable[[dict[str, int]], None],
    ) -> dict: ...
    def result(self, reply: dict, passages: list[dict]) -> tuple[str, list[dict]]: ...


class ModelStage(Protocol):
    def __call__(
        self,
        passages: list[dict],
        /,
        *,
        max_tokens: int,
        before_send: Callable[[], None],
        on_usage: Callable[[dict[str, int]], None],
    ) -> dict: ...


@dataclass(frozen=True)
class Outcome:
    reply: dict | None = None
    reason: str | None = None
    question: str | None = None
    completion_reason: str | None = None
    wait: dict | None = None
    wait_step: str | None = None
    continuation: tuple[str, str] | None = None
    declined: dict[str, list[int]] | None = None
    answer_step: str | None = None


@dataclass(frozen=True)
class PlanState:
    """A read-only snapshot for composing the next plan under the current fence."""

    editions: dict[str, str]
    remaining_searches: int
    evidence_count: int
    model_calls: int
    reserved_tokens: int
    limits: Limits = Limits()
    remaining_external: int = 1
    remaining_actions: int = 12


@dataclass(frozen=True)
class GatewayCapability:
    ports: Ports
    version: int = 1
    # A durable sent intent overrides replay_safe for every external stage.
    replay_safe: bool = True
    workflow: Callable[["Execution", StepInput], Outcome] | None = None
    guard: Callable[[sqlite3.Connection, str, str], dict | None] | None = None
    publish_evidence: (
        Callable[[sqlite3.Connection, str, str, dict, list[dict]], Publication] | None
    ) = None
    external_steps: frozenset[str] | None = None
    quote: task_budget.Quote | None = None
    external_microunits: int | None = None

    @property
    def task_chat(self) -> bool:
        """Only ordinary chat is assembled with a task tool catalog."""
        return getattr(self.ports, "tool_catalog", None) is not None

    def __post_init__(self):
        if self.external_steps is None:
            count = self.ports.limits.max_external if self.task_chat else 1
            object.__setattr__(
                self, "external_steps", frozenset(f"external.{i + 1}" for i in range(count))
            )


class Execution:
    def __init__(
        self,
        open_db: Callable[[], sqlite3.Connection],
        write: Callable[[], AbstractContextManager[sqlite3.Connection]],
        capability: GatewayCapability,
        pid: str,
        tid: str,
        generation: int,
        *,
        trace_sink: TraceSink | None = None,
    ):
        self.trace_sink = trace_sink
        self._task = capability.task_chat
        self.open_db, self.write = open_db, write
        self.capability, self.ports = capability, capability.ports
        self.pid, self.tid, self.generation = pid, tid, generation

    def _owned(self, db: sqlite3.Connection) -> dict | None:
        if self._task:
            return task_commands.boundary(db, self.tid, self.generation)
        if not store.owns(store.load(db, self.pid, self.tid), self.generation):
            raise Conflict("回合执行权已失效")

    def _scope(self, db: sqlite3.Connection, *, action="read") -> tuple[dict, Limits, str | None]:
        # Keep the host-verified edition type through live reads and historical receipts.
        pinned = ledger.scope(db, self.tid)
        if pinned["route_id"] != self.ports.route_id:
            raise Failure("scope_changed")
        limits = ledger.pinned_limits(pinned).restricted_by(self.ports.limits)
        editions = verified_editions(db, self.capability, self.pid, self.tid, pinned, action=action)
        return editions, limits, pinned["dispatch_blocker"]

    def admitted_limits(self) -> Limits:
        """Use the admission-time limits to reconstruct decisions; each new send rechecks live limits."""
        with closing(self.open_db()) as db:
            pinned = ledger.scope(db, self.tid)
            return ledger.pinned_limits(pinned)

    def _passages(
        self, db: sqlite3.Connection, *, for_model: bool, checked_scope=None
    ) -> list[dict]:
        editions, _, blocked = checked_scope or self._scope(db)
        if for_model and blocked:
            raise Failure(blocked)
        return self.ports.read(
            db, self.pid, editions, ledger.evidence(db, self.tid), for_model=for_model
        )

    def passages(self, *, for_model: bool = False) -> list[dict]:
        """Return authorized originals in immutable checkpoint order, without reranking."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            self._owned(db)
            return self._passages(db, for_model=for_model)

    def plan_state(self) -> PlanState:
        """Read the current limits and saved evidence without opening a write transaction."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            self._owned(db)
            editions, limits, _ = self._scope(db)
            if self._task:
                limits = task_budget.effective(db, self.tid, limits)
            starts, calls, reserved, external, actions = ledger.totals(db, self.tid)
            evidence = ledger.evidence(db, self.tid)
            return PlanState(
                editions=dict(editions),
                remaining_searches=max(0, limits.max_searches - starts),
                evidence_count=len(evidence),
                model_calls=calls,
                reserved_tokens=reserved,
                limits=limits,
                remaining_external=max(0, limits.max_external - external),
                remaining_actions=max(0, limits.max_actions - actions),
            )

    def checkpoint(self, step: str, *, correction_key: str | None = None) -> dict | None:
        """Return a completed receipt, or restore a matching correction's failure."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            self._owned(db)
            row = ledger.call(db, self.tid, step)
            if row is None or row["invalidated"] or row["checkpoint"] is None:
                return None
            if correction_key is None:
                return json.loads(row["checkpoint"]) if row["state"] == "completed" else None
            # The caller already checked the settled attempt ledger. A charge
            # from a different step or segment is not this step's failure.
            receipt = json.loads(row["checkpoint"])
            if receipt.get("correction_keys") != [correction_key]:
                return None
            if row["state"] == "failed":
                issue = receipt.get("issue")
                reason = issue.get("reason") if isinstance(issue, dict) else None
                if reason not in ("model_refused", "model_output_truncated"):
                    reason = "model_output_invalid"
                raise Failure(reason)
            return receipt if row["state"] == "completed" else None

    def call_state(self, step: str) -> dict | None:
        """Distinguish an existing receipt from permission to start a new operation."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            self._owned(db)
            row = ledger.call(db, self.tid, step)
            return dict(state=row["state"], attempts=row["attempts"]) if row else None

    def native_history(self, db, task_id: str) -> list[dict]:
        """Reconstruct normalized decisions, never provider conversations or credentials."""
        task = task_commands.boundary(db, self.tid, self.generation)
        if task_id != task["id"]:
            raise Conflict("任务执行权已失效")
        if task_budget.unsettled(db, task_id):
            raise Failure("external_result_unknown")
        return native_records(db, task)

    def bind_item(self, step: str, ordinal: int, item: dict, *, write=None) -> None:
        """Persist one host binding under the task fence, before any action debit."""
        with self.write() as db:
            task = task_commands.boundary(db, self.tid, self.generation)
            self._scope(db)
            if not step.startswith("plan."):
                raise Failure("model_output_invalid")
            decision_items.bind(db, self.tid, task["goal_revision"], step, ordinal, item)
            if write is not None:
                # Bind and reserve atomically. A rejected draft rolls back the slot, arguments
                # and action debit together. No approval, staging or publish runs here.
                if not self._native_guard() or item.get("binding_digest") != write.digest():
                    raise Failure("scope_changed")
                try:
                    effects.reserve_write(db, self, write)
                except Conflict:
                    raise Failure("scope_changed") from None
            # Validate the updated links before committing any new position.
            history = self.native_history(db, task["id"])
            if not history or (history[-1]["turn_id"], history[-1]["step"]) != (self.tid, step):
                raise Failure("model_output_invalid")

    def prior_goal(self, revision):
        """Re-open an old binding under its own user text, never as a new instruction."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            task = task_commands.boundary(db, self.tid, self.generation)
            tid = task["scope_turn_id"]
            if revision == 1:
                return store.load(db, self.pid, tid)["prompt"]
            row = db.execute(
                """SELECT json_extract(request,'$.text') FROM runtime_commands
                   WHERE turn_id=? AND origin='task' AND json_extract(receipt,'$.kind')='amend'
                   AND json_extract(receipt,'$.goal_revision')=?""",
                (tid, revision),
            ).fetchone()
            if not row:
                raise Failure("scope_changed")
            return row[0]

    def record_issue(self, step: str, stage: str, reason: str, used: int = 0) -> None:
        """Attach a post-response check to the decision or review it judged."""
        with self.write() as db:
            delivery_issue.mark(db, self.tid, step, stage, reason, used, generation=self.generation)

    def spent_corrections(self) -> frozenset[str]:
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            task = task_commands.boundary(db, self.tid, self.generation)
            return corrections.spent(db, task["id"])

    def require_settled(self):
        """An adapter may accept late usage. A task cannot act on it until then."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            task = task_commands.boundary(db, self.tid, self.generation)
            if task_budget.unsettled(db, task["id"]):
                raise Failure("external_result_unknown")

    def next_segment(self, receipts, *, verify):
        """Allow a successor only for earned progress and explicitly extended credit."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            task = task_commands.boundary(db, self.tid, self.generation)
            remaining = task_budget.remaining(db, task["id"])
            limits = task_budget.effective(db, self.tid, self._scope(db)[1])
            _, calls, _ = ledger.spent(db, self.tid)
            if (
                remaining.max_model_calls <= limits.max_model_calls - calls
                or min(remaining.max_model_calls, self.ports.limits.max_model_calls) < 2 + verify
                or not remaining.max_actions
            ):
                return None
            used = {
                r[0]
                for r in db.execute(
                    "SELECT receipt FROM agent_task_segments WHERE task_id=?", (task["id"],)
                )
            }
            return next((progress for progress in receipts if progress[1] not in used), None)

    def check_action_budget(self, db: sqlite3.Connection, limits: Limits, step: str) -> None:
        """Check new tool starts inside the same transaction that records the debit."""
        if self._task:
            saved = ledger.call(db, self.tid, step)
            previous = saved["attempts"] if saved else 0
            units = {
                "limits": limits,
                "quote": self.capability.quote,
                "external_microunits": self.capability.external_microunits,
            }
            if not task_budget.reserve(db, self.tid, step, previous + 1, units):
                raise Failure("budget_exhausted")

    def local(
        self,
        step: str,
        start: Callable[[sqlite3.Connection, str, dict], list[dict]],
    ) -> list[dict]:
        """Run one trusted local read in the shared receipt/budget/fence transaction.

        `start` receives a query-only connection plus the host-pinned project and editions.
        The returned references are re-read through the existing authorized reader before
        anything is checkpointed, so a foreign or altered fingerprint cannot enter evidence.
        A completed slot is a receipt read, not a new budget start.
        """
        if step != "search" and not step.startswith("search."):
            raise ValueError("invalid local step")
        with self.write() as db:
            self._owned(db)
            editions, limits, _ = self._scope(db)
            current = self.ports.read(
                db, self.pid, editions, ledger.evidence(db, self.tid), for_model=False
            )
            saved = ledger.call(db, self.tid, step)
            if not editions or (saved and saved["state"] == "completed"):
                return current
            if saved and saved["state"] in {"sent", "unknown"}:
                raise Failure("external_result_unknown")
            # A failed local query can start again only on the user's accepted
            # retry of the latest failure. A new lease alone grants no retry.
            if (
                self._task
                and saved
                and saved["state"] == "failed"
                and not db.execute(
                    """SELECT 1 FROM runtime_commands r
                   WHERE r.turn_id=? AND json_extract(r.request,'$.action')='retry'
                     AND json_extract(r.receipt,'$.phase')='queued'
                     AND json_extract(r.request,'$.expected_revision')=(
                         SELECT max(revision) FROM runtime_events
                         WHERE turn_id=r.turn_id AND phase='failed')
                     AND json_extract(r.receipt,'$.revision')=
                         json_extract(r.request,'$.expected_revision')+1""",
                    (self.tid,),
                ).fetchone()
            ):
                raise Failure("execution_failed")
            starts, _, _ = ledger.spent(db, self.tid)
            if self._task or not saved or not saved["attempts"]:
                self.check_action_budget(db, limits, step)
            if starts >= limits.max_searches:
                raise Failure("budget_exhausted")
            self._owned(db)
            db.execute(
                """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts)
                VALUES(?,?,'prepared',?,1) ON CONFLICT(turn_id,step) DO UPDATE SET
                generation=excluded.generation, attempts=attempts+1""",
                (self.tid, step, self.generation),
            )
        with closing(self.open_db()) as reader:
            reader.execute("PRAGMA query_only=ON")
            reader.execute("BEGIN")
            refs = start(reader, self.pid, editions)
        with self.write() as db:
            self._owned(db)
            self._scope(db)
            if not isinstance(refs, list) or len(refs) > 5:
                raise Failure("model_output_invalid")
            # This is the host's trusted read, independent of the tool's start callback.
            self.ports.read(db, self.pid, editions, refs, for_model=False)
            db.execute(
                """UPDATE runtime_calls SET state='completed',checkpoint=?
                WHERE turn_id=? AND step=?""",
                (json.dumps(refs, ensure_ascii=False), self.tid, step),
            )
            aggregated = self.ports.read(
                db, self.pid, editions, ledger.evidence(db, self.tid), for_model=False
            )
            self._owned(db)
            return aggregated

    def _native_guard(self):
        return (
            self._task
            and self.capability.guard
            and self.capability.guard == getattr(self.ports, "guard", None)
        )

    def _require_trial_guard(self, db):
        # A legacy executor cannot provide a priced task receipt. Conversely,
        # a pilot route must not silently operate on an unallocated database.
        if not self._native_guard() and pilot_quota.installed(db):
            raise Failure("egress_denied")
        if getattr(self.ports, "require_confirmation", False) and not pilot_quota.installed(db):
            raise Failure("egress_denied")

    def review_goal(self, db: sqlite3.Connection) -> dict:
        """Read under a task fence. Repeat in the send transaction for the final packet."""
        current = task_commands.boundary(db, self.tid, self.generation)
        goal = tasks.goal(db, self.tid)
        if not self._native_guard():
            return goal
        origin = tasks.authorized_start(db, current, include_editions=True)
        if origin != current["scope_turn_id"]:
            # This consent covers the goal being continued, not superseded user input.
            goal["original"] = store.load(db, self.pid, origin)["prompt"]
        for tid in dict.fromkeys((self.tid, origin)):
            pinned = ledger.scope(db, tid)
            if (
                not pinned
                or pinned["dispatch_blocker"]
                or pinned["route_id"] != self.ports.route_id
            ):
                return goal
            verified_editions(db, self.capability, self.pid, tid, pinned, action="send")
        declined = effects.declined_files(db, self.pid, self.tid, goal["revision"], self.ports)
        if declined and declined.includes_creation:
            goal["declined_creation"] = True
        return goal | {"original_allowed": True, "declined": declined.matches if declined else None}

    def update_plan(self, revision: int, update: dict) -> int:
        with self.write() as db:
            self._owned(db)
            self._scope(db, action="publish")
            return interactions.set_plan(db, self.tid, revision=revision, **update)

    def interaction(
        self, step: str, *, plan: dict | None = None, declaration: dict | None = None
    ) -> dict | None:
        """Reserve a question once and resume it only from its own accepted answer."""
        if declaration is not None and (not self._task or plan is not None):
            raise Failure("model_output_invalid")
        if not step.startswith("interaction."):
            raise Failure("model_output_invalid")
        binding = None
        if self._task and (declaration is not None or plan is not None):
            binding = interactions.binding(plan, declaration)
        with self.write() as db:
            self._owned(db)
            _, limits, _ = self._scope(db, action="resume")
            saved = ledger.call(db, self.tid, step)
            if saved:
                if saved["state"] == "prepared" and plan is None and declaration is None:
                    return None
                if saved["state"] != "completed":
                    raise Failure("model_output_invalid")
                if plan is not None or declaration is not None:
                    receipt = json.loads(saved["checkpoint"])
                    if self._task and (
                        receipt.pop("binding", None) != binding
                        or receipt.pop("goal_revision", None)
                        != task_commands.current(db, self.tid)["goal_revision"]
                    ):
                        raise Failure("model_output_invalid")
                    return receipt
                response = interactions.responses(db, self.tid).get(step)
                if not response or response["kind"] != "answer":
                    raise Failure("model_output_invalid")
                return response
            self.check_action_budget(db, limits, step)
            result = None
            if declaration is not None:
                current = task_commands.current(db, self.tid)
                revision = tasks.revise(db, current["id"], current["goal_revision"], declaration)
                result = {"revision": revision, "count": len(declaration["items"])}
            elif plan is not None:
                revision = (
                    interactions.plan_revision(db, self.tid, step)
                    if self._task
                    else db.execute(
                        "SELECT count(*) FROM runtime_calls WHERE turn_id=? AND step GLOB 'plan.*' AND state='completed'",
                        (self.tid,),
                    ).fetchone()[0]
                )
                version = interactions.set_plan(db, self.tid, revision=revision, **plan)
                result = {"revision": version, "steps": plan["steps"]}
            checkpoint = result
            if binding is not None:
                checkpoint = result | {
                    "binding": binding,
                    "goal_revision": task_commands.current(db, self.tid)["goal_revision"],
                }
            db.execute(
                """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts,checkpoint)
                VALUES(?,?,?,?,1,?)""",
                (
                    self.tid,
                    step,
                    "completed" if result else "prepared",
                    self.generation,
                    json.dumps(checkpoint) if checkpoint else None,
                ),
            )
            return result

    def handoff(self, bound, dispatch: Callable) -> dict:
        """Run a local child under the parent's lease, action debit and wait slot."""
        if not self._native_guard() or not bound.slot.startswith("interaction."):
            raise Failure("model_output_invalid")
        with self.write() as db:
            task = task_commands.boundary(db, self.tid, self.generation)
            _, limits, _ = self._scope(db, action="resume")
            step = bound.slot
            binding = dict(
                tool=bound.tool, goal_revision=task["goal_revision"], binding=bound.digest()
            )
            saved = ledger.call(db, self.tid, step)
            response = None
            if saved:
                raw = json.loads(saved["checkpoint"])
                if any(raw.get(k) != v for k, v in binding.items()) or "handoff" not in raw:
                    raise Failure("model_output_invalid")
                if saved["state"] == "prepared" or not raw["handoff"].get("wait"):
                    return raw["handoff"]
                # Only interactions.accept may settle a pending selection.
                response = interactions.responses(db, self.tid).get(step)
                if saved["state"] != "completed" or not response or response["kind"] != "answer":
                    raise Failure("model_output_invalid")
            else:
                self.check_action_budget(db, limits, step)
            result = dispatch(db, task, bound.plan_arguments, response)
            checkpoint = json.dumps(binding | {"handoff": result})
            db.execute(
                """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts,checkpoint)
                    VALUES(?,?,?,?,1,?)
                    ON CONFLICT(turn_id,step) DO UPDATE SET checkpoint=excluded.checkpoint,
                    state=excluded.state, generation=excluded.generation""",
                (
                    self.tid,
                    step,
                    "prepared" if result.get("wait") else "completed",
                    self.generation,
                    checkpoint,
                ),
            )
            return result

    def mutate(self, bound) -> dict:
        if not self._native_guard():
            raise Failure("scope_changed")
        try:
            return effects.execute(self, bound)
        except Conflict:
            raise Failure("scope_changed") from None

    def read_tool(self, step: str, start: Callable) -> dict:
        """Read a bounded observation and verified references under one ownership fence."""
        if not step.startswith("read."):
            raise ValueError("invalid read step")
        with self.write() as db:
            self._owned(db)
            checked = self._scope(db)
            self._passages(db, for_model=True, checked_scope=checked)
            selected, passage_id = self.ports.read_scope(db, self.pid, self.tid, checked[0])
            saved = ledger.call(db, self.tid, step)
            if saved:
                if saved["state"] != "completed":
                    raise Failure("external_result_unknown")
                return json.loads(saved["checkpoint"])
            self.check_action_budget(db, checked[1], step)
            db.execute("PRAGMA query_only=ON")
            try:
                result = start(db, self.pid, selected, passage_id)
            finally:
                db.execute("PRAGMA query_only=OFF")
            if not isinstance(result, dict) or result.keys() - {"refs", "information"}:
                raise Failure("model_output_invalid")
            if "information" in result and not isinstance(result["information"], dict):
                raise Failure("model_output_invalid")
            refs = result.get("refs")
            if (
                not isinstance(refs, list)
                or len(refs) > 5
                or any(
                    not isinstance(ref, dict)
                    or (passage_id is not None and ref.get("passage_id") != passage_id)
                    for ref in refs
                )
            ):
                raise Failure("model_output_invalid")
            self.ports.read(db, self.pid, selected, refs, for_model=True)
            payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
            if len(payload) > 16000:
                raise Failure("model_input_budget_exhausted")
            self._owned(db)
            db.execute(
                """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts,checkpoint)
                   VALUES(?,?,'completed',?,1,?)""",
                (self.tid, step, self.generation, payload),
            )
            return result

    def search(self, step: str, query: str) -> list[dict]:
        """A stable slot reopens its checkpoint. Only a new local start consumes search budget."""
        return self.local(
            step,
            lambda db, pid, editions: self.ports.search(db, pid, editions, query),
        )

    def allows_external(self, authorized: StageAuthorization) -> bool:
        """Check the lease and live grants again before each hop, without a new slot."""
        with closing(self.open_db()) as db:
            db.execute("BEGIN")
            try:
                self._owned(db)
                _, _, blocked = self._scope(db)
                return not blocked and authorized(db)
            except (Failure, Conflict):
                return False

    @contextmanager
    def _returned(self, step, attempt=1):
        """Only the exact dispatched generation may settle a returned but fenced call."""
        with self.write() as db:
            if self._task and step.startswith("external."):
                task_budget.settle(db, self.tid, step, attempt, {})
            try:
                self._owned(db)
            except Conflict:
                if not self._task:
                    raise
                # No response body, no replay permission. Missing model usage
                # remains unresolved, as does any call that never returned.
                db.execute(
                    """UPDATE runtime_calls SET state='completed',checkpoint=NULL,invalidated=1
                       WHERE turn_id=? AND step=? AND generation=? AND state='sent'
                         AND attempts=? AND (step GLOB 'external.*' OR usage<>'{}')""",
                    (self.tid, step, self.generation, attempt),
                )
            else:
                yield db
                return
        # Raise only after committing the settlement. The old worker must stop.
        raise Conflict("任务已中断，不能继续使用本次响应")

    def external(
        self,
        step: str,
        *,
        authorized: Callable[[sqlite3.Connection], bool],
        invoke: Callable[[], dict],
    ) -> dict:
        """An external non-model slot has one fenced send and no token reservation."""
        if step not in self.capability.external_steps:
            raise ValueError("invalid external step")
        revoked = {"status": "revoked", "hits": []}
        with self.write() as db:
            self._owned(db)
            _, limits, _ = self._scope(db)
            saved = ledger.call(db, self.tid, step)
            if saved and saved["state"] == "completed":
                if saved["checkpoint"] is None:
                    raise Failure(STAGE_SCOPE_CHANGED)
                return json.loads(saved["checkpoint"]) if authorized(db) else revoked
            if saved and (not self._task or saved["state"] != "prepared"):
                raise Failure("external_result_unknown")
            if ledger.sent(db, self.tid):
                raise Failure("external_result_unknown")
            if not authorized(db):
                return revoked
            self._require_trial_guard(db)
            self.check_action_budget(db, limits, step)
            attempt = db.execute(
                """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts)
                VALUES(?,?,'sent',?,1) ON CONFLICT(turn_id,step) DO UPDATE SET
                state='sent',generation=excluded.generation,attempts=attempts+1 RETURNING attempts""",
                (self.tid, step, self.generation),
            ).fetchone()[0]
        receipt = invoke()
        with self._returned(step, attempt) as db:
            # A worker that sees a response knows the send occurred. If revoked, keep
            # only that terminal status, not the contents, and never send a second time.
            try:
                _, _, blocked = self._scope(db)
                valid = not blocked and authorized(db)
            except Failure:
                valid = False
            if not valid:
                receipt = revoked
            self._owned(db)
            saved = db.execute(
                """UPDATE runtime_calls SET state='completed',checkpoint=?
                   WHERE turn_id=? AND step=? AND generation=? AND attempts=? AND state='sent'""",
                (json.dumps(receipt, ensure_ascii=False), self.tid, step, self.generation, attempt),
            )
            if saved.rowcount != 1:
                raise Failure("external_result_unknown")
        return receipt

    def _cap(
        self, db: sqlite3.Connection, step: str, stage_limit: int | None, *, verify=True
    ) -> int:
        _, limits, _ = self._scope(db)
        _, starts, reserved = ledger.spent(db, self.tid)
        cap = min(limits.stage_output_tokens, limits.turn_output_tokens - reserved)
        if self._task:
            limits = task_budget.effective(db, self.tid, limits)
            cap = stage_cap(limits, starts, reserved, task_budget.stage(step), verify=verify)
        if stage_limit is not None:
            cap = min(cap, stage_limit)
        if cap <= 0 or starts >= limits.max_model_calls:
            raise Failure("budget_exhausted")
        return cap

    def _send(
        self,
        step: str,
        cap: int,
        authorized: StageAuthorization | None,
        *,
        record=None,
        verify=True,
        attempt=1,
        correction_keys: tuple[str, ...] = (),
    ) -> None:
        with self.write() as db:
            self._owned(db)
            self._require_trial_guard(db)
            if authorized and not authorized(db):
                raise Failure(STAGE_SCOPE_CHANGED)
            self._passages(db, for_model=True, checked_scope=self._scope(db, action="send"))
            if record:
                record(db)
            if self._cap(db, step, cap, verify=verify) != cap:
                raise Failure("budget_exhausted")
            task = self._owned(db)
            if task and task_budget.unsettled(db, task["id"]):
                raise Failure("external_result_unknown")
            if self._task and not task_budget.reserve(
                db,
                self.tid,
                step,
                attempt,
                {
                    "max_tokens": cap,
                    "verify": verify,
                    "quote": self.capability.quote,
                    "limits": self.ports.limits,
                },
            ):
                raise Failure("budget_exhausted")
            claimed = db.execute(
                """UPDATE runtime_calls SET state='sent',attempts=attempts+1,max_tokens=?,generation=?
                   WHERE turn_id=? AND step=? AND state='prepared' AND attempts=?
                   RETURNING attempts""",
                (cap, self.generation, self.tid, step, attempt - 1 if self._task else 0),
            ).fetchone()
            if claimed is None:
                raise Failure("external_result_unknown")
            if self._task:
                corrections.claim(db, self.tid, step, attempt, correction_keys)
        if self.trace_sink is not None:
            confirm_attempt(CallKey(self.tid, step, self.generation, claimed["attempts"]))

    def _usage(self, step: str, counts: dict[str, int], *, attempt=1) -> None:
        # A late receipt can report its original dispatch's cost, never grant publication rights.
        if self._task and isinstance(counts, ProvisionalUsage):
            # A later final bill can legitimately differ from these counters.
            # Neither settle nor merge them with a future trusted receipt.
            return
        counts = {
            k: v
            for k, v in counts.items()
            if k in {"prompt_tokens", "completion_tokens", "total_tokens"}
            and type(v) is int
            and v >= 0
        }
        if counts:
            with self.write() as db:
                prior = ledger.call(db, self.tid, step)
                if (
                    not prior
                    or prior["generation"] != self.generation
                    or prior["attempts"] != attempt
                ):
                    return
                if (
                    self._task
                    and not db.execute(
                        """SELECT 1 FROM runtime_call_attempts
                    WHERE turn_id=? AND step=? AND attempt=? AND state='held'""",
                        (self.tid, step, attempt),
                    ).fetchone()
                ):
                    return
                if prior["usage"] != "{}":
                    # A second notification may complete a partial bill, but never
                    # replace an accepted usage receipt or change an existing count.
                    if not self._task:
                        return
                    partial = json.loads(prior["usage"])
                    if any(counts.get(k, v) != v for k, v in partial.items()):
                        return
                    counts = partial | counts
                db.execute(
                    """UPDATE runtime_calls SET usage=? WHERE turn_id=? AND step=?""",
                    (json.dumps(counts), self.tid, step),
                )
                if self._task:
                    task_budget.settle(db, self.tid, step, attempt, counts)

    def model(
        self,
        step: str,
        invoke: ModelStage,
        *,
        max_tokens: int | None = None,
        authorized: StageAuthorization | None = None,
        verify: bool = True,
        correction_keys: tuple[str, ...] = (),
    ) -> dict:
        """Checkpoint a parsed stage response. Reopening it never sends or reserves twice."""
        return self._model(
            step,
            invoke,
            max_tokens,
            checkpoint=True,
            authorized=authorized,
            verify=verify,
            correction_keys=correction_keys,
        )

    def _model(
        self,
        step: str,
        invoke: ModelStage,
        max_tokens: int | None,
        *,
        checkpoint: bool,
        authorized: StageAuthorization | None = None,
        verify: bool = True,
        correction_keys: tuple[str, ...] = (),
    ) -> dict:
        if ledger.is_action(step) or (correction_keys and not self._task):
            raise ValueError("invalid model step")
        with self.write() as db:
            self._owned(db)
            if authorized and not authorized(db):
                raise Failure(STAGE_SCOPE_CHANGED)
            passages = self._passages(db, for_model=True)
            saved = ledger.call(db, self.tid, step)
            if saved and saved["state"] == "completed":
                if saved["invalidated"] or saved["checkpoint"] is None:
                    raise Failure(STAGE_SCOPE_CHANGED)
                if self._task:
                    return decision_items.read(saved["checkpoint"])
                return json.loads(saved["checkpoint"])
            if ledger.sent(db, self.tid):
                raise Failure("external_result_unknown")
            if self._task and saved and saved["state"] != "prepared":
                raise Failure("model_dispatch_unverified")
            cap = self._cap(db, step, max_tokens, verify=verify)
            db.execute(
                """INSERT INTO runtime_calls(turn_id,step,state,generation)
                VALUES(?,?,'prepared',?) ON CONFLICT(turn_id,step) DO NOTHING""",
                (self.tid, step, self.generation),
            )
        # An untraced nested execution must also mask an outer call's receiver.
        key = CallKey(self.tid, step, self.generation, (saved["attempts"] if saved else 0) + 1)
        with bind_call(key, self.trace_sink):
            try:
                reply = invoke(
                    passages,
                    max_tokens=cap,
                    before_send=lambda *, record=None: self._send(
                        step,
                        cap,
                        authorized,
                        record=record,
                        verify=verify,
                        attempt=key.attempt,
                        correction_keys=correction_keys,
                    ),
                    on_usage=lambda counts: self._usage(step, counts, attempt=key.attempt),
                )
            except Exception as exc:
                if self._task and getattr(exc, "reason", None) in {
                    "model_output_invalid",
                    "model_output_truncated",
                    "model_refused",
                }:
                    with self.write() as db:
                        failed = db.execute(
                            """UPDATE runtime_calls SET state='failed'
                            WHERE turn_id=? AND step=? AND generation=? AND attempts=? AND state='sent' AND usage<>'{}'""",
                            (self.tid, step, self.generation, key.attempt),
                        )
                        if failed.rowcount and isinstance(exc, Failure) and exc.stage:
                            delivery_issue.mark(db, self.tid, step, exc.stage, exc.reason, exc.used)
                raise
            if self._task and not checkpoint:
                # A lost owner may settle usage but never return a publishable payload.
                with self._returned(step, key.attempt) as db:
                    db.execute(
                        """UPDATE runtime_calls SET state='completed',checkpoint=NULL,invalidated=? WHERE
                         turn_id=? AND step=? AND generation=? AND attempts=? AND state='sent' AND usage<>'{}'""",
                        (int(bool(correction_keys)), self.tid, step, self.generation, key.attempt),
                    )
            if checkpoint:
                with self._returned(step, key.attempt) as db:
                    revoked = bool(authorized and not authorized(db))
                    if not revoked:
                        self._passages(db, for_model=True)
                    self._owned(db)
                    payload = reply
                    if correction_keys and not revoked:
                        payload = reply | corrections.confirmed_link(
                            db, self.tid, step, key.attempt, correction_keys
                        )
                    # Structured failures share the same lease, settlement and
                    # allowlist as exceptions. An unknown bill is not a diagnosis.
                    issue = None
                    if self._task and not revoked and "issue" in payload:
                        payload = payload.copy()
                        issue = payload.pop("issue")
                    saved = db.execute(
                        """UPDATE runtime_calls SET state='completed',checkpoint=?,invalidated=? WHERE
                           turn_id=? AND step=? AND generation=? AND attempts=? AND state='sent'""",
                        (
                            None if revoked else json.dumps(payload, ensure_ascii=False),
                            int(revoked),
                            self.tid,
                            step,
                            self.generation,
                            key.attempt,
                        ),
                    )
                    if saved.rowcount != 1:
                        raise Failure("model_dispatch_unverified")
                    if isinstance(issue, dict):
                        delivery_issue.mark(
                            db,
                            self.tid,
                            step,
                            issue.get("stage"),
                            issue.get("reason"),
                            issue.get("used"),
                            generation=self.generation,
                        )
                if revoked:
                    # Retain the accepted dispatch/usage but never its now-revoked payload.
                    raise Failure(STAGE_SCOPE_CHANGED)
            return reply

    def run(self, context: StepInput) -> Outcome:
        try:
            if self.capability.workflow:
                self.passages()
                return self.capability.workflow(self, context)
            # Preserve the original gateway's evidence requirement and atomic final receipt.
            self.search("search", context.prompt)
            with closing(self.open_db()) as db:
                db.execute("BEGIN")
                editions, _, _ = self._scope(db)
                if editions and not ledger.evidence(db, self.tid):
                    self.ports.read(db, self.pid, editions, [], for_model=False)
                    raise Failure("missing_evidence")

            def answer(passages: list[dict], **kwargs) -> dict:
                return self.ports.answer(context.prompt, passages, **kwargs)

            return Outcome(reply=self._model("answer", answer, None, checkpoint=False))
        except Failure as exc:
            return Outcome(reason=exc.reason)

    def publish(
        self, db: sqlite3.Connection, projection: Publisher, row: sqlite3.Row, result: Outcome
    ) -> bool:
        """Publish only after current scope, original quotes and the lease have been rechecked."""
        reason = result.reason
        publication = None
        question = None
        card = None
        if reason is None and (
            result.reply is not None or result.question is not None or result.wait is not None
        ):
            try:
                if self.capability.workflow is not None and ledger.sent(db, self.tid):
                    raise Failure("external_result_unknown")
                passages = self._passages(
                    db, for_model=True, checked_scope=self._scope(db, action="publish")
                )
                if result.declined and self.review_goal(db).get("declined") != result.declined:
                    raise Failure("scope_changed")
                if self.capability.workflow is None:
                    sent = ledger.call(db, self.tid, "answer")
                    allowed = {"sent", "completed"} if self._task else {"sent"}
                    if (
                        not sent
                        or sent["state"] not in allowed
                        or sent["generation"] != self.generation
                    ):
                        raise Failure("model_dispatch_unverified")
                if result.wait is not None:
                    if self.generation >= store.MAX_CLAIMS:
                        raise Failure("budget_exhausted")
                    if not result.wait_step:
                        raise Failure("model_output_invalid")
                    payload = result.wait
                    if result.wait_step.startswith("write."):
                        payload = effects.preview(db, self.tid, result.wait_step)
                    elif payload.get("kind") != "answer":
                        raise Failure("model_output_invalid")
                    card = WaitCard(
                        wait_id=uuid4().hex,
                        expected_revision=store.snapshot(row).revision + 1,
                        **payload,
                    )
                elif result.question is not None:
                    if (
                        not isinstance(result.question, str)
                        or not 0 < len(result.question.strip()) <= 2000
                    ):
                        raise Failure("model_output_invalid")
                    if self.generation >= store.MAX_CLAIMS:
                        raise Failure("budget_exhausted")
                    question = result.question
                elif self.capability.publish_evidence is not None:
                    publication = self.capability.publish_evidence(
                        db, self.pid, self.tid, result.reply, passages
                    )
                else:
                    publication = Publication(*self.ports.result(result.reply, passages))
            except Failure as exc:
                reason = exc.reason
        if not store.owns(row, self.generation):
            return False
        if reason and result.answer_step and result.reply is not None:
            category = reason if reason in {"scope_changed", "egress_denied"} else "rejected"
            delivery_issue.mark(
                db, self.tid, result.answer_step, "publish", category, 0, generation=self.generation
            )
        if card is not None:
            wait_id = interactions.park(db, self.tid, result.wait_step, card)
            store.transition(
                db, projection, row, "waiting_input", reason="tool_input_required", wait_id=wait_id
            )
            return True
        if question is not None:
            store.transition(
                db,
                projection,
                row,
                "waiting_input",
                reason="clarification_required",
                wait_id=uuid4().hex,
                question=question,
            )
            return True
        if publication is not None:
            if self.capability.workflow is None:
                db.execute(
                    "UPDATE runtime_calls SET state='completed' WHERE turn_id=? AND step='answer'",
                    (self.tid,),
                )
            db.execute(
                "UPDATE runtime_calls SET state='canceled' WHERE turn_id=? AND state='prepared'",
                (self.tid,),
            )
            store.transition(
                db,
                projection,
                row,
                "completed",
                text=publication.text,
                sources=publication.sources,
                external_sources=publication.external_sources,
                file_sources=publication.file_sources,
                reason=result.completion_reason,
            )
            return True
        if not reason:
            reason = "external_result_unknown" if ledger.sent(db, self.tid) else "gateway_failed"
        if reason == "external_result_unknown":
            ledger.abandon(db, self.tid)
            store.transition(db, projection, row, "reconciliation_required", reason=reason)
        else:
            db.execute(
                """UPDATE runtime_calls SET state='failed' WHERE turn_id=?
                          AND state IN ('sent','prepared')""",
                (self.tid,),
            )
            store.transition(db, projection, row, "failed", reason=reason)
        return True
