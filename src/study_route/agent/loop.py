"""One decision at a time. The activity supplies windows, the runtime owns all effects."""

import json
from dataclasses import dataclass, replace
from functools import partial

from study_route.activities import chat_turn, task_inputs, tool_steps
from study_route.runtime import corrections, decision_items
from study_route.runtime.contracts import StepInput
from study_route.runtime.gateway import Execution, Failure, Outcome
from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL, stage_cap
from study_route.tools import BoundTool, ToolInputInvalid, ToolRejected, interaction_tools
from study_route.tools.catalog import ToolFact

from . import completion, group_execution
from .chat_model import supports_native
from .native import NativeExchange


@dataclass(frozen=True)
class Observation:
    bound: BoundTool
    fact: ToolFact
    node: str
    revision: int

    @property
    def observation(self):
        return tool_steps.fact_observation(self.bound, self.fact)


def _limited():
    return Outcome(
        reply=dict(kind="general", text="目标尚未全部核实。已生效的操作请查看回执。", citations=[]),
        completion_reason="partial",
    )


def _review_gap(window):
    saved = any(
        fact.kind == "effect"
        and fact.status == "applied"
        and fact.complete
        and fact.data.get("area") == "file"
        and fact.data.get("operation") == "create"
        for fact in window.facts
    )
    text = (
        "文件已保存。文件内容和答复是否满足全部要求尚未核实。"
        if saved
        else "回答是否满足全部要求尚未核实。"
    )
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
        self.repairs = group_execution.ArgumentRepairs()
        self.disabled = set()
        self.reported_limits = set()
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

    def _progress(self, reason, missing=(), *, key=None, tool=None):
        key = key or self._correction_key(reason, missing)
        if key in self.corrections or key in self.pending_corrections:
            return False
        self.pending_corrections.add(key)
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

    @staticmethod
    def _assess(window, draft):
        goal = window.snapshot | dict(
            answer=draft.get("text", ""),
            partial=draft.get("partial", False),
            insufficient=draft.get("kind") == "insufficient",
        )
        return completion.assess(goal, window.facts, draft.get("review"))

    def _completion_used(self, decision):
        return int(
            decision.reason == "work_missing"
            and self._correction_key("incomplete", decision.missing)
            in self.corrections | self.pending_corrections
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
            if decision.reason in {"review_missing", "review_invalid"}:
                review = draft.get("review") or {}
                if (
                    not self.repairs.unread
                    and not draft.get("partial")
                    and review.get("revision", self.revision) == self.revision
                    and not review.get("missing")
                    and all(item["status"] == "done" for item in review.get("items", ()))
                    and self.host.completion_window(window, self.results) is not None
                ):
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
                completion_repair
                and decision.state == "complete"
                and window.snapshot["effects"]
                and not any(i["quote"] == window.snapshot["current"] for i in review["items"])
            ):
                # A declared save clause cannot narrow the user's request.
                decision = completion.Decision("partial", reason="review_missing")
            # A correction can deliver a checked answer, never reopen
            # planning or turn missing work into a tool proposal.
            repaired = step.startswith("answer.") and window.answer_key in self.corrections
            if decision.reason and "issue" not in plan:
                used = 1 if repaired else self._completion_used(decision)
                self.ex.record_issue(step, "completion", decision.reason, used)
            if decision.reason == "effect_unproven":
                return self.limited()
            # Keep independently verifiable partial claims, never a stale
            # revision or an unproven effect. The ordinary source check still runs.
            cited_partial = (
                draft.get("partial")
                and draft.get("citations")
                and (not review or review["revision"] == window.snapshot["revision"])
            )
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
                self.missing = decision.missing or self.missing
                return None
            if decision.state == "wait":
                # Waits require a validated interaction, never permission inferred
                # from a textual review or a free-form follow-up.
                return None if not repaired and self._progress("needs_input") else _limited()
            if self.repairs.unread and not draft.get("citations"):
                return self.limited()
            if decision.state != "complete" and not cited_partial:
                return chat_turn._gap() if draft.get("kind") == "insufficient" else self.limited()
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
        if fact.kind == "effect" and fact.status == "applied":
            receipt = result.receipt
            if receipt.get("area") == "file" and receipt["operation"] in {
                "append",
                "overwrite",
                "delete",
            }:
                self.results = self.host.retire(self.results, receipt)
                self.exchange.take(None, None)
        entry = Observation(bound, fact, node, revision or self.revision)
        self.results.append(entry)
        if entry.revision == self.revision:
            self.repairs.completed(self, bound.tool, fact)
        if fact.kind == "plan" and fact.complete:
            # One initial plan and one correction per interval of real progress.
            # Changing titles or expected outcomes cannot start another interval.
            plans = self.plans.setdefault(bound.tool, set())
            plans.add(interaction_tools.plan_content(bound.arguments))
            if len(plans) >= 2:
                self.paused_plans.add(bound.tool)
                self.problem = self.problem or "plan_needs_progress"
        elif fact.status in {"found", "ok", "applied", "text"} and (
            set(fact.refs) - self.confirmed or (fact.kind == "question" and fact.complete)
        ):
            self.confirmed.update(fact.refs)
            self.plans.clear()
            self.paused_plans.clear()
        if fact.kind == "goal":
            self.compound = fact.data.get("count", 0) > 1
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
            if latest and stop and not continued:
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
                outcome, _ = group_execution.blocked(self, node, item)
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
        )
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

    def drive(self):
        goal, history, recovery = self.host.resume()
        self.task = goal["task_id"]
        self.revision = goal["revision"]
        self.prompt = goal["current"]
        self.compound = len(goal["items"]) > 1
        model = self.host.model
        supported = supports_native(model.route_id, model.model, model.config_revision)
        if history:
            outcome = self._restore(history, recovery)
            if outcome:
                return outcome
        while True:
            state = self.ex.plan_state()
            window = self._window(state)
            if not supported and (
                self.required or window.snapshot["required_effects"] or self.results
            ):
                return Outcome(reason="waiting_model")
            tools = (
                tuple(
                    t
                    for t in self.catalog.describe(window.host.view)
                    if t.name not in self.disabled
                    and t.name not in self.paused_plans
                    and group_execution.has_budget(self.catalog.get(t.name), state)
                )
                if supported and state.remaining_actions
                else ()
            )
            limits = (state.limits, state.model_calls, state.reserved_tokens)
            # A successful read can make a separate evidence review mandatory.
            # When it cannot fit, keep affordable independent work available.
            evidence = {t.name for t in tools if self.catalog.get(t.name).produces_evidence}
            if evidence and not stage_cap(*limits, "decide", verify=True):
                tools = tuple(t for t in tools if t.name not in evidence)
                evidence.clear()
            verify = window.verify or bool(evidence)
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
    return _Run(execution, request, frozen).drive()
