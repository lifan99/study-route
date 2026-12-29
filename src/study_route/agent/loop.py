"""One decision at a time. The activity supplies windows, the runtime owns all effects."""

import json
from dataclasses import dataclass, replace
from functools import partial

from study_route.activities import chat_evidence, chat_turn, task_inputs, tool_steps
from study_route.runtime import corrections, decision_items
from study_route.runtime.contracts import StepInput
from study_route.runtime.gateway import Execution, Failure, Outcome
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL, stage_cap, tool_rounds
from study_route.tools import (
    BoundTool,
    ToolInputInvalid,
    ToolRejected,
    memory_tools,
)
from study_route.tools.catalog import ToolFact

from . import completion, group_execution, learning
from .chat_model import supports_native
from .model_transport import model_connections
from .native import NativeExchange


@dataclass(frozen=True)
class Observation:
    bound: BoundTool
    fact: ToolFact
    node: str
    revision: int
    # Local proof only. Never project the retired selection into a model window.
    matched_field: bool = False

    @property
    def observation(self):
        return tool_steps.fact_observation(self.bound, self.fact)


def _writer(request):
    return "write_file" if request["area"] == "file" else "write_memory"


# A provisional stop can still be superseded by a sibling in the same group.
_GENERIC_LIMIT = Outcome(completion_reason="partial")


def _limited(text=None):
    if text is None:
        return _GENERIC_LIMIT
    return Outcome(
        reply=dict(kind="general", text=text, citations=[]),
        completion_reason="partial",
    )


def _review_gap(window):
    saved = completion.applied_file(window.snapshot, window.facts)
    text = chat_turn.SAVED_UNVERIFIED if saved else "回答是否满足全部要求尚未核实。"
    return Outcome(reply=dict(kind="general", text=text, citations=[]), completion_reason="partial")


def _work_gap(window, missing):
    """A saved reply can outlive today's permission to display a title."""
    goal = window.snapshot
    if not goal.get("original_allowed"):
        return _limited()
    if goal.get("declined"):
        return Outcome(
            reply=dict(
                kind="general",
                text="未执行你拒绝的操作，无需再次确认。",
                citations=[],
            ),
            completion_reason="partial",
            declined=goal["declined"],
        )
    pending = set(missing)
    if any(quote not in goal["current"] for quote in pending):
        return _limited()
    # The user sets the order. Neither model-selected fragments nor free-form
    # declaration fields are safe labels for a persisted reply.
    items = sorted(window.packet["items"], key=lambda i: goal["current"].find(i["quote"]))
    categories = {"answer": "文字答复", "file_slice": "文件内容核对"}
    labels = []
    for index, item in enumerate(items, 1):
        if item["quote"] not in pending:
            continue
        pending.remove(item["quote"])
        category = categories.get(item.get("kind"))
        labels.append(f"第 {index} 项的{category}" if category else f"第 {index} 项要求")
    if pending:
        labels.append("其他交付要求" if labels else "所要求的交付项")
    text = "尚未完成" + "、".join(labels) + "。"
    if goal["effects"]:
        text += "已生效的操作请查看回执。"
    text += "已停止重复尝试，当前无需你确认。"
    return Outcome(reply=dict(kind="general", text=text, citations=[]), completion_reason="partial")


class _Run:
    def __init__(self, execution, request, frozen):
        self.ex = execution
        self.host = chat_turn.NativeHost(execution, frozen)
        self.catalog = self.host.catalog
        self.required = frozen["source_required"] or bool(frozen["source"])
        self.prompt = request.prompt
        self.prior: tuple[BoundTool, ...] = ()
        self.results: list[Observation] = []
        self.missing: tuple[str, ...] = ()
        self.problem = None
        self.corrections = set()
        self.pending_corrections = set()
        self.tool_corrections = {}
        # Recover the original request fragments behind each charged group.
        self.omissions = {}
        self.repairs = group_execution.ArgumentRepairs()
        self.disabled = set()
        self.reported_limits = set()
        self.answer_only = False
        self.plans = {}
        self.paused_plans = set()
        self.confirmed = set()
        self.seen = set()
        self.exchange = NativeExchange()
        self.pairs = None
        self.feedback = []
        self.sent_feedback = 0
        self.number = 0

    def _correction_key(self, reason, missing):
        # Preserve presentation order in the request. Reordering omissions alone
        # cannot renew a correction, including after a wait or a new segment.
        target = json.dumps(sorted(set(missing or self.missing)), separators=(",", ":"))
        stage, family = (
            ("bind", "arguments") if reason == "invalid_arguments" else ("progress", reason)
        )
        return corrections.key(self.task, self.revision, stage, target, family)

    def limited(self, *, missing=False):
        if self.repairs.unread:
            return chat_turn.unread()
        return chat_turn._gap() if missing and self.required else _limited()

    def independent(self, node):
        """Check the whole group after reconciling all of its reads, also on replay."""
        if not self.compound:
            # A new file is outside the frozen listing. An exhausted lookup
            # cannot disprove a live save or replace the final answer review.
            return (
                self.problem == "file_list_empty"
                and not self.repairs.unread
                and self.results[-1].node == node
                and self._window(self.ex.plan_state()).saved_target is not None
            )
        if not any(
            parent == node
            and feedback["reason"] == "correction_exhausted"
            and ("missing" in feedback or key in self.corrections)
            for parent, feedback, key in self.feedback[self.sent_feedback :]
        ):
            return False
        state = self.ex.plan_state()
        window = self._window(state)
        goal = window.snapshot
        pending = completion.pending_effects(goal, window.facts)
        if pending is None:
            return False
        available = {t.name for t in self._tools(state, window)}
        if any(_writer(request) in available for request in pending):
            return True
        unavailable = {
            kind for name, kind in group_execution.TARGET_READS.items() if name not in available
        }
        pending = tuple(
            i["quote"]
            for i in goal["items"]
            if i["kind"] != "effect"
            and i["kind"] not in unavailable
            and not completion._observed(i, window.facts)
        )
        # A prior correction of the group does not prove that every member
        # ran. This continuation is for an independent action, not a new debit.
        return bool(self._actionable(window, pending))

    def _progress(self, reason, missing=(), *, key=None, tool=None):
        key = key or self._correction_key(reason, missing)
        if key in self.corrections or key in self.pending_corrections:
            return False
        self.pending_corrections.add(key)
        if reason == "incomplete" and missing:
            self.omissions[key] = missing
            self.missing = missing
        if reason not in {"incomplete", "needs_input"}:
            self.tool_corrections[key] = (tool, reason)
        self.problem = reason
        return True

    def _applied(self, bound):
        if bound.channel != "write":
            return False
        committed = [
            r
            for r in self.results
            if r.revision == self.revision
            and r.fact.kind == "effect"
            and r.fact.status == "applied"
        ]
        # Slots are turn-local. Compare one receipt at a time across a task.
        for result in committed:
            old = result.bound
            if self.catalog.already_applied(bound, (old,), [result.observation]):
                return True
            if (bound.tool, bound.version) != (old.tool, old.version):
                continue
            if bound.plan_arguments == old.plan_arguments:
                return True
        return False

    def _covered(self, quote, clauses):
        """Every occurrence must be contained in an already identified clause."""
        if quote in clauses:
            return True
        longer = [c for c in clauses if quote in c]
        start = self.prompt.find(quote)
        if not longer or start < 0:
            return False
        while start >= 0:
            end = start + len(quote)
            # A containing clause starts no later than start and ends no earlier
            # than end. Include overlapping occurrences of the same fragment.
            if not any(
                self.prompt.find(c, max(0, end - len(c)), start + len(c)) >= 0 for c in longer
            ):
                return False
            start = self.prompt.find(quote, start + 1)
        return True

    def _tried(self, quote):
        # Include the current dispatch so normalization and replay agree.
        attempted = {
            prior
            for key in self.omissions.keys() & (self.corrections | self.pending_corrections)
            for prior in self.omissions[key]
        }
        return self._covered(quote, attempted) or any(
            self._covered(prior, (quote,)) for prior in attempted if prior in quote
        )

    def _actionable(self, window, missing):
        goal = window.snapshot
        closed = set()
        if goal["required_effects"]:
            pending = completion.pending_effects(goal, window.facts)
            if pending is None:
                return ()
            available = {_writer(r) for r in pending}
            if available:
                available &= {t.name for t in self._tools(self.ex.plan_state(), window)}
            for request in goal["required_effects"]:
                if request not in pending or _writer(request) not in available:
                    closed.update(
                        q for q in missing if completion.matches_action(goal["current"], request, q)
                    )
        if goal.get("declined"):
            # A refusal is final. Continue only distinct, declared non-write work.
            allowed = {i["quote"] for i in goal["items"] if i["kind"] != "effect"}
            closed.update(set(missing) - allowed)
        if self.repairs.unread:
            for tool, kind in group_execution.TARGET_READS.items():
                targets = {
                    i["quote"]: i["check"]
                    for i in goal["items"]
                    if i["kind"] == kind and not completion._observed(i, window.facts)
                }
                closed.update(self.repairs.stalled(self, tool, targets, window))
        return tuple(q for q in missing if q not in closed)

    def _file_gap(self, window):
        return completion.file_gap(
            window.snapshot,
            window.facts,
            invalid_draft=("write_file", "invalid_draft") in self.tool_corrections.values(),
        )

    def _effect_gap(self, window):
        goal = window.snapshot
        if completion.applied_file(goal, window.facts):
            return _review_gap(window)
        if not self.repairs.unread:
            delivery = self._file_gap(window)
            if delivery:
                return chat_turn.delivery_outcome(delivery)
            # An explicit refusal settles just this proposed change. Do not
            # infer cancellation from a failed tool or an earlier revision.
            if goal.get("original_allowed") and not goal["effects"]:
                for result in self.results:
                    if (
                        result.revision == goal["revision"]
                        and result.fact in window.facts
                        and memory_tools.rejected_change(result.bound, result.fact)
                    ):
                        return _limited("已按你的选择取消这次记忆更改，未保存。")
        return self.limited()

    def _assess(self, window, draft):
        goal = window.snapshot | dict(
            answer=draft.get("text", ""),
            partial=draft.get("partial", False),
            insufficient=draft.get("kind") == "insufficient",
        )
        decision = completion.assess(goal, window.facts, draft.get("review"))
        if (
            goal["insufficient"]
            and decision.state == "continue"
            and learning.empty_material_scope(window.packet)
        ):
            return completion.Decision("partial")
        # Record a skipped first reading in the same checkpoint as other
        # omissions. A restart restores it without renewing its budget.
        if (
            (
                decision.state == "complete"
                or (
                    decision.reason == "effect_unproven"
                    and completion.unattempted_save(goal, window.facts)
                )
            )
            and learning.reading_requested(window.packet, goal["current"])
            and window.packet["source_required"]
            and not window.packet.get("passages")
            and not self.results
            and not draft.get("citations")
            and not self._tried(goal["current"])
            and any(
                tool.name == "search_materials"
                for tool in self._tools(self.ex.plan_state(), window)
            )
        ):
            return completion.Decision("continue", (goal["current"],), "work_missing")
        # Do not prompt a write from a bare reference, an unseen passage or
        # a different source. A later proposal still needs its own draft and
        # permission checks. No retry if any write might have been attempted.
        if (
            decision.reason == "effect_unproven"
            and (refs := draft.get("citations"))
            and (not window.packet["source_required"] or any("passage_id" in r for r in refs))
            and chat_evidence.in_window(window.packet, refs)
            and not self.repairs.unread
            # An exhausted registration has already had its final opportunity
            # to act on the original request without a new declaration.
            and "declare_goal" not in self.disabled
            and "write_file" not in self.repairs.unresolved
            and not any(t == "write_file" for t, _ in self.tool_corrections.values())
            and (quote := completion.unattempted_save(goal, window.facts))
            and not self._tried(quote)
            and self._actionable(window, (quote,))
        ):
            return completion.Decision("continue", (quote,), "work_missing")
        if decision.reason == "work_missing" and decision.state == "continue":
            declared = {i["quote"] for i in goal["items"]} & set(decision.missing)
            missing = tuple(
                q for q in decision.missing if q in declared or not self._covered(q, declared)
            )
            fresh = tuple(q for q in self._actionable(window, missing) if not self._tried(q))
            if fresh:
                return replace(decision, missing=fresh)
            return replace(decision, state="partial", missing=missing)
        return decision

    def _completion_used(self, decision):
        return int(
            decision.reason == "work_missing"
            and (
                all(self._tried(q) for q in decision.missing)
                or self._correction_key("incomplete", decision.missing)
                in self.corrections | self.pending_corrections
            )
        )

    def _normalize(self, proposal, window):
        plan = dict(
            tool_protocol=NATIVE_TOOL_PROTOCOL,
            goal_revision=self.revision,
            source_required=self.required,
        )
        if proposal.get("proposal_error") == "format":
            return plan | dict(
                proposal_error="format",
                issue=dict(
                    stage="native",
                    reason="model_output_invalid",
                    used=int(self._format_key() in self.corrections | self.pending_corrections),
                ),
            )
        if "text" in proposal:
            plan = chat_turn._draft(window, proposal["text"])
            if "answer_error" in plan:
                return plan
            draft = plan["draft"]
            decision = self._assess(window, draft)
            if decision.reason:
                plan["issue"] = dict(
                    stage="completion", reason=decision.reason, used=self._completion_used(decision)
                )
            # A tentative self-review may have overlooked a completed save.
            # The same bounded, tool-free recheck must first prove every source
            # is present in the approved body. Never retry a stated missing task.
            tentative = (
                decision.state == "partial"
                and not decision.reason
                and window.saved_target
                and draft.get("kind") == "answer"
                and not (draft.get("partial") and draft.get("citations"))
            )
            if decision.reason in {"review_missing", "review_invalid"} or tentative:
                review = draft.get("review") or {}
                allowed = {"done", "partial"} if tentative else {"done"}
                if (
                    not self.repairs.unread
                    and (tentative or not draft.get("partial"))
                    and review.get("revision", self.revision) == self.revision
                    and not review.get("missing")
                    and all(item["status"] in allowed for item in review.get("items", ()))
                    and self.host.completion_window(window, self.results) is not None
                ):
                    if tentative:
                        plan["issue"] = dict(stage="completion", reason="evidence_gap", used=0)
                    # Retain only the request fingerprint. No draft or prior assessment
                    # is needed to reconstruct this no-tool decision after a takeover.
                    del plan["draft"]
                    return plan | dict(answer_error="completion", window_digest=window.digest)
            if decision.state in {"continue", "wait"}:
                # Record intent only. The next actual send consumes it, even
                # across a pause, owner change or successor segment.
                reason = "needs_input" if decision.state == "wait" else "incomplete"
                if self._correction_key(reason, decision.missing) not in (
                    self.corrections | self.pending_corrections
                ):
                    plan["correction"] = dict(
                        reason=reason, missing=list(decision.missing or self.missing)
                    )
            return plan
        return group_execution.prepare(self, proposal, plan)

    def _format_key(self):
        return corrections.key(self.task, self.revision, "proposal", "", "format")

    def _bind(self, plan, host):
        try:
            bound = self.catalog.restore(plan, host.bind_context())
        except (ToolInputInvalid, ToolRejected):
            raise Failure("model_output_invalid") from None
        if bound.digest() != plan.get("binding_digest"):
            raise Failure("model_output_invalid")
        return bound

    def _accept(self, plan, step, window):
        self.pairs = None
        if "proposal_error" in plan:
            return None if self._progress("proposal_format", key=self._format_key()) else _limited()
        if "items" in plan:
            return group_execution.advance(self, plan, step, window)
        if cid := plan.get("native_id"):
            if cid in self.seen:
                raise Failure("model_output_invalid")
            self.seen.add(cid)
        completion_repair = plan.get("answer_error") == "completion"
        if "answer_error" in plan:
            if plan["window_digest"] != window.digest:
                raise Failure("scope_changed")
            if completion_repair:
                window = self.host.completion_window(window, self.results)
                if window is None or self.repairs.unread:
                    raise Failure("scope_changed")
            key = window.answer_key
            step = f"answer.{self.number}"
            self.number += 1
            if key in self.ex.spent_corrections():
                if not completion_repair:
                    return chat_turn.unverified("answer_shape")
                plan = self.ex.checkpoint(step, correction_key=key)
                if plan is None:
                    return _review_gap(window)
            else:
                try:
                    plan = self.host.repair_answer(window, step, key, completion=completion_repair)
                except Failure as exc:
                    if not completion_repair or exc.reason != "budget_exhausted":
                        raise
                    self.ex.require_settled()
                    return _review_gap(window)
            self.ex.require_settled()
            self.corrections.update(self.ex.spent_corrections())
            if "answer_error" in plan:
                return (
                    _review_gap(window)
                    if completion_repair
                    else chat_turn.unverified("answer_shape")
                )
        if "draft" in plan:
            draft = plan["draft"]
            if review := draft.get("review"):
                current = window.snapshot["current"]
                for item in review["items"]:
                    if isinstance(span := item["quote"], list):
                        if (
                            len(span) != 2
                            or not all(type(i) is int for i in span)
                            or not 0 <= span[0] < span[1] <= len(current)
                        ):
                            raise Failure("model_output_invalid")
                        item["quote"] = current[span[0] : span[1]]
            decision = self._assess(window, draft)
            if (
                decision.state == "complete"
                and window.snapshot["effects"]
                and (
                    # The only successful exit for a literal edit is the
                    # verified published version. A model cannot waive that check.
                    completion.single_edit(window.snapshot, window.facts) is not None
                    or chat_turn.incomplete_copy(window, self.results)
                    or (
                        completion_repair
                        and not any(
                            i["quote"] == window.snapshot["current"] for i in review["items"]
                        )
                    )
                )
            ):
                # Neither the save clause nor a self-review proves the saved contents.
                decision = completion.Decision("partial", reason="review_missing")
            # A correction can deliver a checked answer, never reopen
            # planning or turn missing work into a tool proposal.
            repaired = step.startswith("answer.") and window.answer_key in self.corrections
            if decision.reason and "issue" not in plan:
                used = 1 if repaired else self._completion_used(decision)
                self.ex.record_issue(step, "completion", decision.reason, used)
            if not self.repairs.unread and (
                decision.reason == "effect_unproven" or decision.state == "wait"
            ):
                if result := self.host.review_saved_answer(
                    window, self.results, draft, step, used=int(repaired)
                ):
                    return result
            current_answer = not review or review.get("revision", 1) == window.snapshot["revision"]
            # A closed file operation and an incomplete task can coexist. Route
            # the current answer through the same publication gate as a complete
            # one. Only the host can prove the refusal and check the content.
            if (
                decision.state == "partial"
                and decision.reason != "evidence_gap"
                and current_answer
                and draft.get("kind") == "answer"
                and not self.repairs.unread
                and completion.single_file_refusal(window.snapshot)
                and self.declined_write(window)
            ):
                outcome = self.host.finish(window, draft, step)
                # A rejected action cannot prove a declaration of success. When
                # that is the only blocker the host's receipt settles it. Other
                # task gaps survive even if the independent prose is publishable.
                if decision.reason == "effect_unproven":
                    return outcome
                return replace(outcome, completion_reason=outcome.completion_reason or "partial")
            if decision.reason == "effect_unproven":
                if (
                    not self.repairs.unread
                    and not repaired
                    and draft.get("citations")
                    and completion.unattempted_save(window.snapshot, window.facts)
                    and (gap := self._file_gap(window))
                ):
                    return self.host.finish(window, draft, step, unsaved=gap)
                return self._effect_gap(window)
            # Keep independently verifiable partial claims, never a stale
            # revision or an unproven effect. The ordinary source check still runs.
            cited = current_answer and draft.get("citations")
            cited_partial = draft.get("partial") and cited
            if not cited_partial and (
                decision.reason in {"review_missing", "review_invalid"}
                or (completion_repair and decision.state != "complete")
            ):
                return self.limited() if self.repairs.unread else _review_gap(window)
            if (
                not repaired
                and decision.state == "continue"
                and self._progress("incomplete", decision.missing)
            ):
                return None
            if decision.state == "wait":
                # Waits require a validated interaction, never permission inferred
                # from a textual review or a free-form follow-up.
                saved = completion.applied_file(window.snapshot, window.facts)
                if not repaired and not (saved and step.startswith("answer.")):
                    if self._progress("needs_input"):
                        return None
                return _review_gap(window) if saved else _limited()
            if self.repairs.unread and not draft.get("citations"):
                return self.limited()
            if decision.state != "complete" and not cited_partial:
                if decision.reason == "work_missing":
                    return _work_gap(window, decision.missing)
                if completion.applied_file(window.snapshot, window.facts):
                    return _review_gap(window)
                if draft.get("kind") == "insufficient":
                    return chat_turn.missing_evidence(window.packet)
                return self.limited()
            return self.host.finish(window, draft, step, unread=self.repairs.unread)
        if blocked := plan.get("blocked"):
            if blocked == "duplicate_plan":
                self.paused_plans.add(plan["tool"])
                self.problem = blocked
                return None
            if blocked == "duplicate_read" and self.problem and not self.compound:
                return chat_turn._gap() if self.required else _limited()
            if blocked in {
                "invalid_arguments",
                "already_applied",
                "duplicate_read",
            } and self._progress(blocked):
                return None
            return _limited()
        # Completed legacy single actions are read only through _restore_item.
        raise Failure("model_output_invalid")

    def _relevant(self, fact):
        """A new ID alone is not evidence for a different declared target."""
        if fact.kind == "effect" or not self.items:
            return True
        for item in self.items:
            kind, check = item["kind"], item["check"]
            if kind == "file_slice" and fact.kind in {"file_slice", "file_list"}:
                if any(f.get("path") == check for f in fact.data.get("files", (fact.data,))):
                    return True
            elif kind == fact.kind:
                if kind == "directory" and check == (fact.data.get("name") or "*"):
                    return True
                if check in fact.refs or kind == "learning":
                    return True
        return False

    def _act(self, bound, node, *, historical=None, revision=None):
        result = historical or self.host.execute(bound, self.prompt, node)
        fact = self.catalog.fact(bound, result)
        if result.wait is not None:
            if bound.channel not in {"write", "interaction"}:
                raise Failure("model_output_invalid")
            return Outcome(wait=result.wait, wait_step=bound.slot)
        if fact.kind == "passages" or (
            fact.kind == "material_page" and fact.data.get("passage_count")
        ):
            self.required = True
        entry = Observation(bound, fact, node, revision or self.revision)
        if fact.kind == "effect" and fact.status == "applied":
            receipt = result.receipt
            if receipt.get("area") == "file" and receipt["operation"] in {
                "append",
                "overwrite",
                "delete",
            }:
                if (
                    receipt["operation"] == "overwrite"
                    and entry.revision == self.revision
                    and completion.matches_field_write(
                        self.prompt, self.results, self.revision, bound
                    )
                ):
                    entry = replace(entry, matched_field=True)
                self.results = self.host.retire(self.results, receipt)
                self.exchange.take(None, None)
        self.results.append(entry)
        unresolved = self.repairs.unresolved.get(bound.tool, set())
        before = len(unresolved)
        if entry.revision == self.revision:
            self.repairs.completed(self, bound.tool, fact)
        if fact.kind == "plan" and fact.complete:
            # One initial plan and one correction per interval of real progress.
            # Count every stored revision on recovery, even if two legacy
            # plans differed only in their private annotations.
            plans = self.plans.setdefault(bound.tool, [])
            plans.append(bound.arguments["steps"])
            if len(plans) >= 2:
                self.paused_plans.add(bound.tool)
                self.problem = self.problem or "plan_needs_progress"
        elif len(unresolved) < before or (
            fact.status in {"found", "ok", "applied", "text"}
            and set(fact.refs) - self.confirmed
            and self._relevant(fact)
        ):
            self.confirmed.update(fact.refs)
            self.plans.clear()
            self.paused_plans.clear()
        if fact.kind == "goal" and fact.complete and entry.revision == self.revision:
            self.items = bound.arguments["items"]
            self.compound = len(self.items) > 1
        if fact.status in {"revoked", "denied", "invalid"}:
            self.disabled.add(bound.tool)
            self.problem = fact.status
            return None if self.compound else _limited()
        if fact.status in {"empty", "unavailable"}:
            if not self._progress(fact.kind + "_" + fact.status, tool=bound.tool):
                self.disabled.add(bound.tool)
                self.problem = fact.kind + "_" + fact.status
                if self.compound:
                    return None
                return chat_turn._gap() if self.required else _limited()
        elif fact.kind != "plan":
            self.problem = None

    def _restore(self, history, recovery):
        previous = None
        charged = self.ex.spent_corrections()
        # An unsent repair has a prepared slot but no decision. Re-enter its
        # original parent so the same slot and no-tool fence survive takeover.
        if (
            len(history) >= 2
            and history[-1]["turn_id"] == history[-2]["turn_id"] == self.ex.tid
            and history[-1]["step"].startswith("answer.")
            and history[-2].get("checkpoint")
            and "answer_error" in decision_items.read(history[-2]["checkpoint"])
        ):
            tail = history[-1]
            if tail["state"] == "prepared":
                history = history[:-1]
            elif tail["state"] == "failed":
                # An invalid native response on a no-tool correction must not
                # become permission to request another tool-capable decision.
                issue = json.loads(tail["checkpoint"] or "{}").get("issue", {})
                reason = issue.get("reason")
                if reason not in ("model_refused", "model_output_truncated"):
                    reason = "model_output_invalid"
                raise Failure(reason)
            elif tail["state"] != "completed" or tail["invalidated"]:
                raise Failure("scope_changed")
            elif decision_items.read(history[-2]["checkpoint"])["answer_error"] == "completion":
                # Rebuild the same restricted inputs even when only source verification
                # remains. _accept can reuse only this settled, linked correction.
                if task_inputs.key(self.ex.tid, tail["step"]) not in recovery.reused:
                    raise Failure("scope_changed")
                history = history[:-1]
        for i, row in enumerate(history):
            if i == len(history) - 1:
                # Replay earlier progress in order. Only the latest decision
                # may need a fresh send, checked against all physical attempts.
                self.corrections.update(charged)
            tid, step = row["turn_id"], row["step"]
            here = tid == self.ex.tid
            if tid != previous:
                previous = tid
                self.prior = ()
            if here and row["state"] != "prepared":
                self.number += 1
            # The physical attempt survives loss of the previous owner's
            # checkpoint. Only a settled send can close its pending feedback.
            consumed = charged.intersection(json.loads(row["sent_keys"] or "[]"))
            if row["sent_keys"] is not None:
                # Rebuild the original feedback from the settled attempt.
                # The remaining budget has changed since that request.
                pending = self.pending_corrections.intersection(self.tool_corrections)
                self._discard_tool_corrections(pending - consumed)
            self.corrections.update(consumed)
            answered = consumed & self.pending_corrections
            self.pending_corrections.difference_update(self.corrections)
            if row.get("invalidated") and answered:
                self.sent_feedback = len(self.feedback)
                self.problem = None
                self.missing = ()
                self.repairs.exhausted.update(answered)
                if here and i == len(history) - 1 and not self.pending_corrections:
                    return self.limited()
            if row["state"] != "completed" or row.get("invalidated"):
                continue
            plan = decision_items.read(row["checkpoint"])
            if not {"draft", "answer_error"} & plan.keys():
                self.sent_feedback = len(self.feedback)
            if plan.get("tool_protocol") != NATIVE_TOOL_PROTOCOL or not plan.get("goal_revision"):
                raise Failure("model_output_invalid")
            node = task_inputs.key(tid, step)
            live = (
                not row["before_consent"]
                and node in recovery.reused
                and plan["goal_revision"] == self.revision
            )
            # Re-evaluate a final single-item rejection exactly as before a
            # takeover. _accept records its ID and enforces the spent limit.
            latest = live and here and i == len(history) - 1
            if here and "answer_error" in plan and i == len(history) - 1 and not live:
                raise Failure("scope_changed")
            if latest and (
                {"draft", "proposal_error", "answer_error"} & plan.keys() or plan.get("blocked")
            ):
                return self._accept(plan, step, self._window(self.ex.plan_state()))
            # IDs include unexecuted proposals and older grants. Facts do not.
            self.seen.update(child["native_id"] for child in row["children"])
            if live and "proposal_error" in plan:
                self._progress("proposal_format", key=self._format_key())
            if live and "draft" in plan:
                if correction := plan.get("correction"):
                    self.missing = tuple(correction["missing"])
                    self._progress(correction["reason"], self.missing)
            stop = None
            continued = False
            for child in row["children"]:
                # A committed effect that lost authority stops the whole recovery,
                # even if it belongs to an older turn or has independent siblings.
                if child.get("effect_id") in recovery.needs_revision:
                    return _limited()
                outcome = self._restore_item(
                    row, child, node, live, recovery, plan["goal_revision"], latest=latest
                )
                if outcome and outcome.wait is not None:
                    return outcome
                if outcome:
                    stop = outcome
                else:
                    continued = True
            self.repairs.finish(self)
            if latest and stop and not continued and not self.independent(node):
                return stop
        if previous != self.ex.tid:
            self.prior = ()
        self.pairs = None

    def _restore_item(self, row, item, node, live, recovery, revision, *, latest):
        if "slot" not in item:
            if (
                item.get("state") == "pending"
                and row["turn_id"] == self.ex.tid
                and revision == self.revision
            ):
                # Unbound arguments were deliberately never stored. Close the tail
                # without fabricating receipts or asking a tool to replay a proposal.
                skipped = {k: item[k] for k in ("ordinal", "native_id", "tool") if k in item}
                self.ex.bind_item(row["step"], item["ordinal"], skipped | {"state": "skipped"})
            if live and item.get("state") in ("pending", "skipped"):
                self.feedback.append(
                    (
                        node,
                        dict(ordinal=item["ordinal"], status="not_executed", reason="interrupted"),
                        None,
                    )
                )
            if live and item.get("state") == "blocked":
                outcome, _ = group_execution.blocked(
                    self,
                    node,
                    item,
                    single=row["turn_id"] == self.ex.tid and len(row["children"]) == 1,
                )
                return outcome
            if live and item.get("state", "blocked") == "blocked" and item.get("blocked"):
                if item["blocked"] == "duplicate_plan":
                    self.paused_plans.add(item["tool"])
                    self.problem = item["blocked"]
                else:
                    self._progress(item["blocked"])
            return
        effect = item["effect_id"]
        if row["before_consent"] and item["channel"] != "write":
            return
        if not item["action_state"]:
            # A missing last receipt is not proof that the tool never started.
            if live:
                raise Failure("external_result_unknown")
            return
        host = self.host.tools(
            self.ex.plan_state(),
            self.prior,
            self.results,
            self.required,
            self.prompt if revision == self.revision else self.ex.prior_goal(revision),
        )
        bound = self._bind(item, host)
        self.prior += (bound,)
        if (
            item["action_state"] == "canceled"
            # Only the last live local search can reuse its original slot.
            # The gateway checks the accepted retry and remaining debit.
            or (item["action_state"] == "failed" and not (latest and bound.channel == "local"))
            or item["action_invalidated"]
            or (not live and effect not in recovery.applied)
        ):
            return
        result = None
        if (
            item["action_state"] == "completed"
            or row["turn_id"] != self.ex.tid
            or effect in recovery.applied
        ):
            if item["action_state"] != "completed":
                raise Failure("external_result_unknown")
            receipt = {k: item[k] for k in ("action_state", "result", "binding", "effect_id")}
            result = self.host.historical(row | receipt, bound)
            if result is None:
                return
            if result.wait is not None:
                # Accepting the selection settles the question, not the handoff.
                # Resume the existing slot under the original binding.
                result = None
        return self._act(bound, node, historical=result, revision=revision)

    def _window(self, state):
        window = self.host.window(
            state,
            self.prior,
            self.results,
            self.required,
            self.missing,
            self.problem,
            self.feedback,
            self.sent_feedback,
            resolve_files=not self.repairs.exhausted.isdisjoint(
                self.repairs.unresolved.get("read_file", ())
            ),
        )
        if self.missing:
            # Keep the original correction identity for replay. Only the live
            # subset of that request can guide the next independent action.
            completed = {
                i["quote"]
                for i in window.snapshot["items"]
                if i["quote"] in self.missing and completion._observed(i, window.facts)
            }
            pending = tuple(q for q in self.missing if q not in completed)
            active = self._actionable(window, pending)
            if active != self.missing:
                window = replace(window, packet=window.packet | {"missing": list(active)})
        materials = self.repairs.repair_materials(self, state.editions, window.feedback_keys)
        return replace(window, repair_materials=materials) if materials else window

    def _fit_corrections(self, state, window):
        # Decide only after the final tool set and live input window are known.
        # A cheaper sibling tool cannot make a removed read repairable.
        unavailable = set()
        for key in self.pending_corrections.intersection(self.tool_corrections):
            tool, reason = self.tool_corrections[key]
            if not self.offered or (tool and tool not in self.offered):
                unavailable.add(key)
            elif (
                reason in {"invalid_draft", "web_search_not_allowed"}
                and key not in window.feedback_keys
            ):
                unavailable.add(key)
            elif (
                tool
                and reason == "invalid_arguments"
                and (
                    key not in window.feedback_keys
                    or key not in self.repairs.unresolved.get(tool, ())
                )
            ):
                unavailable.add(key)
        if not unavailable:
            return window
        self._discard_tool_corrections(unavailable)
        return self._window(state)

    def _discard_tool_corrections(self, unavailable):
        if not unavailable:
            return
        self.pending_corrections.difference_update(unavailable)
        self.feedback[self.sent_feedback :] = [
            entry for entry in self.feedback[self.sent_feedback :] if entry[2] not in unavailable
        ]
        remaining = self.pending_corrections.intersection(self.tool_corrections)
        if self.problem in {self.tool_corrections[k][1] for k in unavailable} and not any(
            self.tool_corrections[k][1] == self.problem for k in remaining
        ):
            self.problem = None
        # A group cannot be replayed with one of its corrections removed.
        self.pairs = None

    @staticmethod
    def declined_write(window):
        # Never re-offer the write just because an ordinary request produced
        # no parsed action. Use the same live refusal proof as publication.
        return completion.declined_delivery(window.snapshot, window.facts)

    def declined_retry(self):
        # A blocked proposal holds neither arguments nor a decision. Re-read
        # the actual refusal even on recovery, and revalidate at publication.
        window = self._window(self.ex.plan_state())
        receipt = self.declined_write(window)
        if not receipt:
            return self.limited()
        response = completion.refusal_only(
            window.snapshot, receipt, window.packet.get("delivery", {})
        )
        return replace(chat_turn.delivery_outcome(response), declined=window.snapshot["declined"])

    def _tools(self, state, window):
        """Share the same live tool and evidence budget filters with continuation."""
        if self.answer_only or not state.remaining_actions:
            return ()
        can_verify = stage_cap(
            state.limits, state.model_calls, state.reserved_tokens, "decide", verify=True
        )
        # A newly published version is outside the original read/write grant.
        # Once the one named, evidence-backed creation is proven, the model can
        # still read and answer without proposing to overwrite the new file.
        # saved_target already requires a unique, live match to the approved
        # request, even when the user chose a different name for the copy.
        delivered = window.saved_target or self.declined_write(window)
        return tuple(
            t
            for t in self.catalog.describe(window.host.view)
            if not (delivered and t.name == "write_file")
            and t.name not in self.disabled
            and t.name not in self.paused_plans
            and group_execution.has_budget(self.catalog.get(t.name), state)
            and (can_verify or not self.catalog.get(t.name).produces_evidence)
        )

    def drive(self):
        outcome = self._drive()
        if outcome is not _GENERIC_LIMIT:
            return outcome
        # Resolve only the final generic stop, after all siblings and recovery.
        if not (self.compound or self.required or self.repairs.unread) and any(
            r.bound.tool == "web_fetch" and r.fact.status == "unavailable" for r in self.results
        ):
            if notice := chat_turn.exhausted_search(self._window(self.ex.plan_state())):
                return notice
        return _limited("目标尚未全部核实。已生效的操作请查看回执。")

    def _drive(self):
        goal, history, recovery = self.host.resume()
        self.task = goal["task_id"]
        self.revision = goal["revision"]
        self.prompt = goal["current"]
        self.items = goal["items"]
        self.compound = len(self.items) > 1
        model = self.host.model
        supported = supports_native(model.route_id, model.model, model.config_revision)
        if history:
            outcome = self._restore(history, recovery)
            if outcome:
                return outcome
        while True:
            state = self.ex.plan_state()
            window = self._window(state)
            if not self.repairs.unread and not window.packet["source_required"]:
                refusal = completion.literal_refusal(window.snapshot, window.facts)
                if refusal:
                    return replace(
                        chat_turn.delivery_outcome(refusal), declined=window.snapshot["declined"]
                    )
            if not self.repairs.unread and window.snapshot.get("effects"):
                delivered = self.host.literal_delivery(window, self.results)
                if delivered:
                    return delivered
            if not supported and (
                self.required or window.snapshot["required_effects"] or self.results
            ):
                if (
                    not self.results
                    and not window.snapshot["required_effects"]
                    and not window.snapshot["effects"]
                    and learning.empty_material_scope(window.packet)
                ):
                    # A different model cannot supply a missing selection.
                    return chat_turn.missing_evidence(window.packet)
                return Outcome(reason="waiting_model")
            tools = self._tools(state, window) if supported else ()
            limits = (state.limits, state.model_calls, state.reserved_tokens)
            verify = window.verify or any(self.catalog.get(t.name).produces_evidence for t in tools)
            cap = stage_cap(*limits, "decide", verify=verify) if tools else 0
            if tools and not cap and not any(r.bound.channel == "external" for r in self.results):
                receipts = [
                    ("subgoal" if r.fact.kind == "effect" else "evidence", ref)
                    for r in reversed(self.results)
                    if r.fact.status in {"applied", "ok", "found", "text"}
                    and json.loads(r.node)[0] == self.ex.tid
                    and r.node in window.parents
                    for ref in r.fact.refs
                ]
                if receipts and (next_turn := self.ex.next_segment(receipts, verify=verify)):
                    return Outcome(continuation=next_turn)
            if not cap:
                verify = window.verify
                tools = ()
                cap = stage_cap(*limits, "answer", verify=verify)
                if not cap:
                    return _limited()
            step = ("plan." if tools else "answer.") + str(self.number)
            self.number += 1
            self.offered = frozenset(t.name for t in tools)
            window = self._fit_corrections(state, window)
            plan = self.host.decide(
                step,
                window,
                tools,
                self.seen,
                self.exchange,
                self.pairs,
                partial(self._normalize, window=window),
                cap,
                verify,
                tool_budget=(tool_rounds(*limits, verify=verify), state.remaining_actions)
                if tools
                else None,
                correction_keys=tuple(sorted(self.pending_corrections)),
            )
            self.ex.require_settled()
            self.sent_feedback = len(self.feedback)
            if self.pending_corrections:
                self.corrections.update(self.ex.spent_corrections())
                self.pending_corrections.difference_update(self.corrections)
            outcome = self._accept(plan, step, window)
            if outcome:
                return outcome


def run(execution: Execution, request: StepInput, frozen: dict) -> Outcome:
    with model_connections():
        return _Run(execution, request, frozen).drive()
