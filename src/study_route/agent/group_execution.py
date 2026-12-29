"""Advance one provider decision. Only the host binds slots or supplies feedback."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from study_route.activities import chat_evidence, chat_web, task_inputs
from study_route.runtime import corrections, decision_items, effects
from study_route.runtime.file_requests import field_request, literal_create_arguments
from study_route.runtime.gateway import Failure, Outcome
from study_route.tools import ToolInputInvalid, ToolRejected, interaction_tools
from study_route.tools.draft import InvalidDraft

from . import learning
from .native import NativeCall

if TYPE_CHECKING:
    from study_route.activities.chat_turn import NativeWindow

    from .loop import _Run


# Only these reads have host-verified resource identities for independent repairs.
TARGET_READS = {"read_file": "file_slice", "read_material_page": "material_page"}


def prepare(run: _Run, proposal, plan):
    """Only IDs and positions can survive an interruption before binding."""
    run.calls = tuple(NativeCall(**item) for item in proposal["calls"])
    run.denied = frozenset(proposal["denied"])
    plan["items"] = [
        dict(ordinal=i, native_id=call.call_id, state="pending") for i, call in enumerate(run.calls)
    ]
    decision_items.items(plan)
    if any(call.call_id in run.seen or not run.catalog.get(call.name) for call in run.calls):
        raise Failure("model_output_invalid")
    return plan


def _key(run, tool, target):
    return corrections.key(run.task, run.revision, "bind", tool + ":" + target, "arguments")


def _draft_key(run, bound):
    target = effects.draft_target(run.prompt, bound.arguments["path"])
    return corrections.key(run.task, run.revision, "draft", bound.tool + ":" + target, "content")


def _anonymous(run, tool):
    return _key(run, tool, json.dumps(sorted(set(run.missing)), separators=(",", ":")))


class ArgumentRepairs:
    """Rebuild unresolved bindings in order from refusals and verified tool facts."""

    def __init__(self):
        self.unresolved: dict[str, set[str]] = {}
        self.anonymous: dict[str, str] = {}
        self.identified: set[str] = set()
        self.exhausted: set[str] = set()
        self.ambiguous: set[str] = set()
        self._group_reads: dict[tuple[str, str], set[str]] = {}
        self._page_gaps: dict[str, dict[tuple[str, int], str]] = {}

    @property
    def unread(self):
        # A successful directory listing (or another file) cannot stand in
        # for a requested read, even without a formal goal declaration.
        return any(self.unresolved.get(tool) for tool in TARGET_READS)

    def stalled(self, run, tool, targets, window):
        """One exhausted identity cannot close an unidentified sibling."""
        exhausted = self.unresolved.get(tool, set()) & self.exhausted
        if not exhausted or not targets:
            return set()
        if tool == "read_file":
            known = {path: "file:" + fid for path, fid in window.file_targets.items()}
        else:
            # A material ID can match the original scoped rejection directly.
            # A passage reference needs a live page fact linking it to that ID.
            known = {ref: ref for ref in targets.values() if ref.startswith("material:")}
            for fact in window.facts:
                if fact.kind == "material_page" and (page := fact.data.get("page_ref")):
                    for ref in fact.refs:
                        known[ref] = "material:" + page["material_id"]
        return {
            q
            for q, target in targets.items()
            if target in known and _key(run, tool, known[target]) in exhausted
        }

    def key(self, run, call, state):
        tool = call.name
        if target := run.host.resource(call, state):
            return _key(run, tool, target)
        active = self.unresolved.get(tool, set()) & run.corrections
        if len(active) == 1:
            return next(iter(active))
        return self.anonymous.get(tool) or _anonymous(run, tool)

    def repair_materials(self, run, editions, feedback_keys):
        # Reconstruct only in-scope targets, including after a takeover.
        # The checkpoint holds opaque keys, not the rejected model arguments.
        keys = self._page_gaps.keys() & feedback_keys
        if not keys:
            return frozenset()
        mids = frozenset(
            mid for mid in editions if _key(run, "read_material_page", "material:" + mid) in keys
        )
        if len(mids) != len(keys):
            raise Failure("scope_changed")
        return mids

    def _resolve(self, tool, key):
        self.unresolved[tool].remove(key)
        self.ambiguous.discard(key)

    def _identify(self, tool, exact):
        self._resolve(tool, self.anonymous.pop(tool))
        if exact:
            # This target spent its chance under the original omission key.
            self.identified.add(exact)

    def refused(self, run, node, item):
        tool, key = item["tool"], item["correction_key"]
        unresolved = self.unresolved.setdefault(tool, set())
        active = unresolved & run.corrections
        if target := item.get("page_target"):
            self._page_gaps.setdefault(key, {})[node, item["ordinal"]] = target
            unresolved.add(key)
        anonymous = key == self.anonymous.get(tool) or key == _anonymous(run, tool)
        if anonymous and len(active) > 1:
            # An already charged anonymous key is still only one candidate.
            # Wait for this decision's receipts before closing unresolved gaps.
            self.ambiguous.update(active)
            return True
        if key in run.corrections or key in self.identified:
            self.exhausted.add(key)
            return True
        if anonymous:
            self.anonymous[tool] = key
        elif self.anonymous.get(tool) in active - self.exhausted:
            self._identify(tool, key)
            unresolved.add(key)
            self.exhausted.add(key)
            return True
        unresolved.add(key)
        return False

    def completed(self, run, tool, fact):
        active = self.unresolved.get(tool, set()) - self.exhausted
        if fact.status not in {"ok", "empty", "text", "found", "applied"}:
            return
        # Only the catalog's validated fact can resolve a target, never a
        # guessed proposal ID or a successful receipt for a different file.
        exact = None
        if fact.kind == "file_slice":
            exact = _key(run, tool, "file:" + fact.data["file_id"])
        elif fact.kind == "material_page" and "page_ref" in fact.data:
            exact = _key(run, tool, "material:" + fact.data["page_ref"]["material_id"])
        # A terminal file or page window can omit the entire prefix.
        complete = fact.complete and not fact.data.get("offset")
        if exact and (complete or exact in run.corrections):
            covered = self._group_reads.setdefault((tool, exact), set())
            if fact.kind == "material_page":
                ref = fact.data["page_ref"]
                mid, version = ref["material_id"], ref["version"]
                offset = fact.data.get("offset", 0)
                covered.add(run.host.page_target(mid, version, ref["page"], offset))
                if exact in run.corrections:
                    covered.add(run.host.page_target(mid, version, None, offset))
        if exact in active and exact in run.corrections and exact not in self._page_gaps:
            self._resolve(tool, exact)
        elif self.anonymous.get(tool) in active & run.corrections and exact not in run.corrections:
            self._identify(tool, exact)

    def finish(self, run):
        # An exact read can precede or follow a sibling's missing arguments.
        # Reconcile at the same decision boundary on first execution and replay.
        matched = set()
        for (tool, key), covered in self._group_reads.items():
            if key not in self.unresolved.get(tool, ()) or key in self.exhausted:
                continue
            # A single material repair can include multiple independent pages.
            gaps = self._page_gaps.get(key, {})
            for position, target in list(gaps.items()):
                if target in covered:
                    matched.add(position)
                    del gaps[position]
            if not gaps:
                self._resolve(tool, key)
        if matched:
            run.feedback[run.sent_feedback :] = [
                entry
                for entry in run.feedback[run.sent_feedback :]
                if (entry[0], entry[1]["ordinal"]) not in matched
            ]
            run.pairs = None
        self._group_reads.clear()
        self.exhausted.update(self.ambiguous)
        self.ambiguous.clear()


def has_budget(definition, state):
    if definition.channel == "external":
        return bool(state.remaining_external)
    if definition.channel == "local":
        return bool(state.remaining_searches)
    return True


def _listed_passages(run, window, previous):
    """A directory can confirm the edition of an excerpt, never supply its text."""
    listed = {
        (file["id"], file["version"])
        for entry in run.results
        if entry.node == previous
        and entry.revision == run.revision
        and entry.bound.tool == "kb_files"
        and entry.fact.status == "ok"
        and entry.fact in window.facts
        for file in entry.fact.data["files"]
    }
    if not listed:
        return set()
    return {
        "passage:" + p["id"]
        for p in run.ex.passages()
        if (p["material_id"], p["version"]) in listed
    }


def _last_local_search(run, host, window, *, grouped):
    """Only a recent, live hit can support an answer after local search disappears."""
    if (
        "search_materials" in run.disabled
        or run.repairs.unread
        or not window.packet["source_required"]
        or window.snapshot["required_effects"]
        or window.snapshot["effects"]
        or window.snapshot.get("declined", {}) != {}
        or any(
            view.has_fixed_source or not view.material_count or view.remaining_searches
            for view in (window.host.view, host.view)
        )
    ):
        return False
    previous = task_inputs.key(run.ex.tid, f"plan.{run.number - 2}")
    visible = {"passage:" + p["id"] for p in window.packet["passages"] if p["text"]}
    if grouped:
        # Repeated hidden proposals alone cannot prove progress. Require the
        # last lookup to corroborate a hit from the preceding search decision.
        goal = window.snapshot
        if (
            previous not in window.parents
            or goal["needs_input"]
            or any(item["kind"] == "effect" for item in goal["items"])
            or effects.may_request_change(goal["current"])
        ):
            return False
        visible &= _listed_passages(run, window, previous)
        previous = task_inputs.key(run.ex.tid, f"plan.{run.number - 3}")
    return previous in window.parents and any(
        entry.node == previous
        and entry.revision == run.revision
        and entry.bound.tool == "search_materials"
        and entry.bound.channel == "local"
        and entry.fact.status == "found"
        and visible.intersection(entry.fact.refs)
        for entry in run.results
    )


def _restore_search_group(run, node):
    """Restore a whole rejected search group only from this turn's live receipts."""
    step = f"plan.{run.number - 1}"
    if node != task_inputs.key(run.ex.tid, step):
        return False
    items = (run.ex.checkpoint(step) or {}).get("items", ())
    if len(items) < 2 or not all(
        i.get("blocked") == "budget_exhausted" and i.get("tool") == "search_materials"
        for i in items
    ):
        return False
    window = run._window(run.ex.plan_state())
    return _last_local_search(run, window.host, window, grouped=True)


def _binding(run, call, item, state, host, after_read, window, node):
    def refused(reason, *, replayable=False, **extra):
        return item | dict(state="blocked", blocked=reason, **extra), None, replayable

    definition = run.catalog.get(call.name)
    if item["ordinal"] in run.denied or call.name not in run.offered:
        # Some providers can still propose a tool removed after a refusal.
        # Only a whole batch of such writes can settle against that refusal.
        # Keep a blocked decision, never bind arguments or reserve an action.
        if (
            call.name == "write_file"
            and call.name not in run.offered
            and run.denied == set(range(len(run.calls)))
            and all(c.name == call.name for c in run.calls)
            and run.declined_write(window)
        ):
            return refused("write_declined", tool=call.name)
        # Exhaustion hides the schema and the decoder scrubs the arguments.
        # Report only the limit, never infer a match or replay this proposal.
        if (
            call.name == "search_materials"
            and call.name not in run.offered
            and run.denied == set(range(len(run.calls)))
            and all(c.name == call.name for c in run.calls)
            and (
                run.answer_only
                or (
                    call.name not in run.reported_limits
                    and _last_local_search(run, host, window, grouped=len(run.calls) > 1)
                )
            )
        ):
            run.answer_only = True
            return refused("budget_exhausted", tool=call.name)
        if (
            definition.channel == "external"
            and not has_budget(definition, state)
            and window.host.web_authorized
            and host.web_authorized
            and call.name not in run.disabled
            and definition.visible(window.host.view)
            and definition.visible(host.view)
            and any(
                entry.bound.tool == call.name
                and entry.revision == run.revision
                and entry.node in window.parents
                and entry.fact.status in {"found", "ok", "text"}
                for entry in run.results
            )
        ):
            return refused("budget_exhausted", tool=call.name)
        return refused("tool_not_visible")
    if not state.remaining_actions or not has_budget(definition, state):
        return refused("budget_exhausted", tool=call.name)
    if (
        not definition.visible(host.view)
        or call.name in run.disabled
        or call.name in run.paused_plans
    ):
        return refused("tool_not_visible")
    if after_read and definition.channel == "write":
        # A draft proposed before any of these results was observed cannot
        # attest to the contents of this decision's reads.
        return refused("needs_results")
    key = None
    if run.repairs.exhausted and call.name in run.repairs.unresolved:
        key = run.repairs.key(run, call, state)
        if key in run.repairs.exhausted:
            return refused("correction_exhausted")
    context = host.bind_context()
    arguments = call.arguments
    # Only fresh proposals can change. Restored bindings retain the approved bytes.
    field = field_request(context.prompt) if call.name == "write_file" else None
    value = window.field_value(run.results, field) if field else None
    if call.name == "write_file":
        if field and value is not None and arguments.get("content") == value + "\n":
            arguments = arguments | {"content": value}
        if window.packet["source_required"]:
            arguments = chat_evidence.align_insertion(window.packet, context.prompt, arguments)
        else:
            arguments = literal_create_arguments(context.prompt, arguments)
    try:
        bound = run.catalog.bind(definition, arguments, context)
        if field:
            # No draft, call reservation or approval exists until the content is known.
            args = bound.arguments
            if args["operation"] not in {"create", "overwrite"}:
                raise ToolInputInvalid("仅提交新文件", missing=("operation",))
            if value is None:
                question = interaction_tools.clarification(run.catalog, context, field.question())
                if question is None or question.tool not in run.offered:
                    return refused("tool_not_visible")
                bound = question
                item = item | {"rejected": "missing_field_value"}
            elif not window.snapshot.get("declined"):
                if args["path"] != field.path:
                    raise ToolInputInvalid("请按指定路径保存", missing=("path",))
                if args.get("citations") or args["content"] != value:
                    raise ToolInputInvalid("只写用户选定的内容", missing=("content",))
        if bound.tool == "declare_goal" and any(
            i not in bound.arguments["items"] for i in run.items
        ):
            raise interaction_tools.InvalidGoal("retain")
    except ToolInputInvalid as exc:
        page_target = run.host.rejected_page(call, state)
        detail = {"page_target": page_target} if page_target else {}
        if call.name == "declare_goal" and not exc.missing_only:
            detail["goal_issue"] = (
                exc.issue if isinstance(exc, interaction_tools.InvalidGoal) else "items"
            )
        return refused(
            "invalid_arguments",
            tool=call.name,
            correction_key=key or run.repairs.key(run, call, state),
            missing=list(exc.missing),
            replayable=exc.missing_only,
            **detail,
        )
    except ToolRejected as exc:
        bound = interaction_tools.clarification(run.catalog, context, exc.question)
        can_ask = bound is not None and bound.tool in run.offered
        if (
            call.name == "search_web_summaries"
            and exc.reason == "web_search_not_allowed"
            and exc.question
        ):
            # An earlier sibling may already have retrieved usable public hits.
            # Let the next decision see those receipts before asking for more input.
            hits = [
                entry.observation
                for entry in run.results
                if entry.node == node
                and entry.revision == run.revision
                and entry.bound.channel == "external"
                and entry.fact.status == "found"
            ]
            packet = window.packet
            if hits:
                packet = packet | {"tool_results": [*packet["tool_results"], *hits]}
            if (hits or not can_ask) and chat_web.can_correct_search(
                packet, context.public_sources, fetch="web_fetch" in run.offered
            ):
                # Persist only the tool name. The next decision must bind afresh.
                return refused(exc.reason, tool=call.name)
        if not can_ask:
            return refused(exc.reason)
        item = item | {"rejected": exc.reason}
    if (
        bound.tool in run.plans
        and interaction_tools.plan_content(bound.arguments) in run.plans[bound.tool]
    ):
        return refused("duplicate_plan", tool=bound.tool, replayable=True)
    if bound.tool == "write_file":
        draft_key = _draft_key(run, bound)
        if draft_key in run.repairs.exhausted:
            return refused("correction_exhausted")
        if draft_key in run.pending_corrections:
            # A second proposal in this same batch has not seen the rejection yet.
            return refused("needs_results")
    if bound in run.prior:
        return refused("duplicate_read", replayable=True, tool=bound.tool)
    if run._applied(bound):
        return refused("already_applied", tool=bound.tool)
    return (
        item | bound.plan_fields() | dict(state="bound", binding_digest=bound.digest()),
        bound,
        True,
    )


def blocked(run: _Run, node, item, *, step=None, single=False):
    """The same recorded rejection must make the same decision after a takeover."""
    reason = item["blocked"]
    if reason == "write_declined":
        if item.get("tool") != "write_file":
            raise Failure("model_output_invalid")
        if step is not None:
            run.ex.record_issue(step, "bind", "rejected")
        return run.declined_retry(), None
    feedback = dict(ordinal=item["ordinal"], status="not_executed", reason=reason)
    retry = False
    key = None
    if reason == "invalid_arguments":
        used = False
        if "correction_key" in item:
            definition = run.catalog.get(item["tool"])
            if (
                not definition
                or not set(item["missing"]) <= definition.parameters.model_fields.keys()
            ):
                raise Failure("model_output_invalid")
            feedback["missing"] = item["missing"]
            if issue := item.get("goal_issue"):
                feedback.update(
                    tool=item["tool"], goal_issue=issue, hint=interaction_tools.GOAL_HINTS[issue]
                )
            used = run.repairs.refused(run, node, item)
            if step is not None:
                run.ex.record_issue(step, "bind", reason, int(used))
            if used:
                feedback["reason"] = "correction_exhausted"
                if item["tool"] == "declare_goal":
                    # Registration is optional. Keep the original request, validated
                    # obligations and receipts, but never grant another registration.
                    run.disabled.add(item["tool"])
                    if "goal_issue" in feedback:
                        feedback["hint"] = (
                            "本轮不再登记，保留已登记项，依据 current 和已有结果继续完成原任务。"
                        )
                    retry = True
                elif run.compound and item["tool"] not in TARGET_READS:
                    # Reads with identified targets stay available to siblings.
                    # Their exhausted targets are fenced individually in _binding.
                    run.disabled.add(item["tool"])
        if not used:
            key = item.get("correction_key")
            retry = run._progress(reason, key=key, tool=item.get("tool"))
    elif reason == "invalid_draft":
        key = item["correction_key"]
        used = key in run.corrections
        if step is not None:
            run.ex.record_issue(step, "bind", reason, int(used))
        if used:
            run.repairs.exhausted.add(key)
            feedback["reason"] = "correction_exhausted"
        else:
            feedback.update(tool=item["tool"], issues=item["issues"])
            if "operation" in item:
                feedback.update(operation=item["operation"], revision=run.revision)
            retry = run._progress(reason, key=key, tool=item["tool"])
    elif reason == "web_search_not_allowed" and item.get("tool") == "search_web_summaries":
        # One chance per goal revision, independent of proposed text and sibling calls.
        key = corrections.key(run.task, run.revision, "bind", item["tool"], "public_terms")
        retry = run._progress(reason, key=key, tool=item["tool"])
    elif reason == "duplicate_plan":
        run.paused_plans.add(item["tool"])
        retry = True
    elif reason == "duplicate_read" and run.problem and not run.compound:
        run.feedback.append((node, feedback, key))
        return run.limited(missing=True), feedback
    elif reason in {"duplicate_read", "already_applied"}:
        key = run._correction_key(reason, ())
        retry = run._progress(reason, key=key, tool=item.get("tool"))
        if run.compound and key in run.corrections and key not in run.reported_limits:
            # One limit notice may accompany the next independent decision.
            # A further duplicate cannot keep that decision open indefinitely.
            run.reported_limits.add(key)
            feedback["reason"] = "correction_exhausted"
    elif reason == "budget_exhausted" and "tool" in item:
        # Give each tool one limit notice, independent of sibling refusals.
        # Replaying the blocked item rebuilds this guard without a correction debit.
        retry = item["tool"] not in run.reported_limits
        run.reported_limits.add(item["tool"])
        # Live calls are fenced in _binding. A visible budget refusal, even
        # at ordinal zero, is not proof that every proposed tool was hidden.
        if (
            step is None
            and retry
            and item["ordinal"] == 0
            and item["tool"] == "search_materials"
            and (single or _restore_search_group(run, node))
        ):
            run.answer_only = True
    elif reason in {"needs_results", "budget_exhausted"}:
        retry = True
    elif reason not in {
        "tool_not_visible",
        "web_search_not_allowed",
        "local_search_not_allowed",
        "correction_exhausted",
    }:
        raise Failure("model_output_invalid")
    run.problem = feedback["reason"]
    run.feedback.append((node, feedback, key))
    safe_pair = reason in {
        "invalid_arguments",
        "duplicate_plan",
        "duplicate_read",
        "budget_exhausted",
    }
    if reason == "invalid_draft" and not retry:
        return Outcome(
            reply=dict(
                kind="general", text="草稿的引用或内容仍未通过核对，本次修改未保存。", citations=[]
            ),
            completion_reason="partial",
        ), None
    return (None if retry else run.limited()), (feedback if safe_pair else None)


def _register(run, step, item, window, binding):
    """Attach a valid call or a safe, unexecuted refusal, never both."""
    child, bound, replayable = binding
    if bound is not None and bound.tool == "write_file":
        try:
            # A source repair cannot become an unchecked free-form write by
            # dropping every marker and citation. Leave ordinary notes alone.
            citations = bound.arguments.get("citations", [])
            if _draft_key(run, bound) in run.corrections and not citations:
                raise InvalidDraft([{"claim": 1, "reason": "missing_source"}])
            strict = learning.exclusive(window.packet)
            material = window.packet.get("delivery", {}).get("basis") == "materials"
            # A repair may reselect an authorized passage. Keep the existing
            # hard failure for a false external quotation or file offset.
            other = [ref for ref in citations if "passage_id" not in ref]
            if material and other and not chat_evidence.in_window(window.packet, other):
                raise Failure("model_output_invalid")
            if strict or material:
                invalid = [
                    index
                    for index, ref in enumerate(citations, 1)
                    if (strict and "passage_id" not in ref)
                    or not chat_evidence.in_window(window.packet, [ref])
                ]
                if invalid:
                    raise InvalidDraft([{"claim": 1, "reason": "wrong_source", "markers": invalid}])
            run.ex.bind_item(step, item["ordinal"], child, write=bound)
            return binding
        except InvalidDraft as exc:
            # Drafting failed before staging. Rollback removed the slot, arguments
            # and debit. Do not retain a raw call pair or synthesize a receipt.
            if window.snapshot.get("declined", {}) != {}:
                raise Failure("model_output_invalid") from None
            child = item | dict(
                state="blocked",
                tool=bound.tool,
                blocked="invalid_draft",
                operation=bound.arguments["operation"],
                correction_key=_draft_key(run, bound),
                issues=exc.issues,
            )
            bound, replayable = None, False
    run.ex.bind_item(step, item["ordinal"], child)
    return child, bound, replayable


def advance(run: _Run, plan: dict, step: str, window: NativeWindow) -> Outcome | None:
    """Bind, authorize and account for each position before inspecting the next one."""
    group = decision_items.items(plan)
    node = task_inputs.key(run.ex.tid, step)
    run.seen.update(item["native_id"] for item in group)
    pairs = []
    stop = None
    continued = False
    after_read = False
    hidden = 0
    for call, item in zip(run.calls, group, strict=True):
        state = run.ex.plan_state()
        host = run.host.tools(state, run.prior, run.results, run.required, run.prompt)
        if window.host.web_authorized and not host.web_authorized:
            raise Failure("scope_changed")
        binding = _binding(run, call, item, state, host, after_read, window, node)
        child, bound, replayable = _register(run, step, item, window, binding)
        # A failed or disabled read is not evidence either. The model must
        # see what happened before asking to publish a dependent draft.
        if run.catalog.get(call.name).channel in {"read", "local", "external"}:
            after_read = True
        if bound is None:
            reason = child["blocked"]
            if reason == "tool_not_visible":
                if item["ordinal"] in run.denied:
                    hidden += 1
                run.ex.record_issue(step, "bind", "rejected")
            outcome, feedback = blocked(run, node, child, step=step, single=len(group) == 1)
            # A safe feedback object does not attest to the original arguments.
            # Without proof for every child, discard the entire native exchange.
            if feedback is not None and replayable:
                pairs.append((call, feedback))
        else:
            if "rejected" in child:
                run.ex.record_issue(step, "bind", "rejected")
            run.prior += (bound,)
            outcome = run._act(bound, node)
            if outcome and outcome.wait is not None:
                # The waiting operation keeps its binding. The raw tail and
                # any provider history disappear with this execution.
                run.ex.bind_item(step, item["ordinal"], child | {"state": "waiting"})
                return outcome
            entry = run.results[-1]
            if entry.node != node or entry.bound.slot != child["slot"]:
                raise Failure("external_result_unknown")
            if entry.fact.kind == "goal" and entry.fact.complete:
                # A declaration may add requirements but cannot replace the user's revision.
                snapshot = run._window(run.ex.plan_state()).snapshot
                if snapshot["revision"] != run.revision:
                    raise Failure("scope_changed")
                run.prompt = snapshot["current"]
                run.compound = len(snapshot["items"]) > 1
            if entry.fact.status == "revoked":
                raise Failure("scope_changed")
            if (
                bound.channel != "write"
                and "rejected" not in child
                and entry.fact.status not in {"invalid", "denied", "rejected"}
                and not (bound.tool == "ask_user" and host.view.neutral_question)
            ):
                pairs.append((call, entry.observation))
        if outcome:
            stop = outcome
        else:
            continued = True
    if len(pairs) == len(group):
        run.pairs = tuple(pairs)
    else:
        run.exchange.take(None, None)
    run.repairs.finish(run)
    if not continued:
        if hidden == len(group):
            raise Failure("model_output_invalid", stage="native")
        if not run.independent(node):
            return stop
    return None
