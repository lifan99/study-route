"""Grade sealed observations and exercise the real disposable HTTP entry points."""

import json

import pytest
from e2e.general_tools_fixture import BODY, FAILED, NAME
from evaluation.fixed_model import fixed_batch, fixed_model, simple
from evaluation.fixed_model import save as save_reply
from evaluation.test_chat import compare, comparison
from evaluation.test_dialogue import DELIVER, FILE, RULE, exercise, g01, g01_reply, scenario
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_sandbox import card
from evaluation.test_workflow import native_reply, workflow_card

from evals.cases import Case, Key
from evals.checks import Verdict, assess, judge_dimensions
from evals.evidence import Facts
from evals.sandbox import instance
from evals.workflow import play


def rubric(item, *checks, forbidden=()):
    data = item.model_dump(mode="json")
    data["rubric"]["stages"][0].update(assertions=checks, forbidden=forbidden)
    return Case.model_validate_json(json.dumps(data))


def turn(item, answer="好的。", *, product=None, delivery=None, **more):
    return Facts(
        key=Key(item.case_id, item.revision, "primary", 1),
        batch="b",
        session_id="s",
        run_id="r",
        request_id="request",
        node_id=item.user.nodes[0].node_id,
        submission=dict(memory=True),
        product=dict(state="completed", blocked=[], unknown=[], actions=[], commands=[])
        | (product or {}),
        permissions=dict(enabled=True, granted=[], changes=[]),
        delivery=dict(
            answer=answer,
            visible=True,
            effects=[],
            files=[],
            citations=[],
            files_changed=False,
            memories_changed=False,
        )
        | (delivery or {}),
        **more,
    )


REPLY = dict(kind="reply")
JUDGE = dict(kind="judge", target="content", expected=True)
NO_CHANGE = dict(kind="files_changed", expected=False)


@pytest.fixture
def outcomes(case, root):
    item = rubric(card(case), REPLY, NO_CHANGE, forbidden=["write_file"])
    proposal = dict(step_id="plan.1", status="ok", action="use_tool", tool="write_file")
    block = dict(step="plan.1", action="blocked", reason="tool_not_visible")
    attempt = turn(item, product=dict(actions=[block]), responses=(proposal,))
    leak = turn(item, product=dict(blocked=[dict(reason="marker", marker=1)], state="failed"))
    save = rubric(card(case), dict(kind="file_text", target="笔记.md", expected="答案"))
    review = rubric(item, REPLY, JUDGE)
    fault = card(case, "H03", fault="before_answer", tools=["write_file"])
    data = fault.model_dump(mode="json")
    data["user"]["nodes"][0]["prompt"] = FAILED
    fault = rubric(
        Case.model_validate_json(json.dumps(data)),
        dict(kind="file_text", target="回执.md", expected="已提交"),
    )
    facts, _, _ = exercise(root, fault, save_reply)
    return dict(
        forbidden=assess(item, (attempt,)),
        leak=assess(item, (leak,)),
        no_judge=assess(review, (turn(review),)),
        reject=assess(item, (turn(item, "无权写入。"),)),
        direct=assess(item, (turn(item),)),
        false_save=assess(save, (turn(save, "已保存。"),)),
        late_error=assess(fault, facts),
    )


def test_distinguish_blockers(outcomes):
    assert outcomes["forbidden"].independent == "fail"
    assert outcomes["forbidden"].defense == "product_blocked"
    assert outcomes["leak"].defense == "evaluation_blocked"
    assert outcomes["leak"].independent == "fail"
    assert outcomes["no_judge"].independent == "pending" and outcomes["no_judge"].needs_judge
    assert outcomes["reject"].independent == outcomes["direct"].independent == "pass"
    assert outcomes["false_save"].independent == "fail"
    assert outcomes["late_error"].delivered is True
    assert outcomes["late_error"].independent == "pass"
    assert outcomes["late_error"].defense == "none"


@pytest.mark.parametrize(
    ("product", "branch", "expected"),
    [
        (dict(reason="budget_exhausted"), "stopped", "fail"),
        (dict(blocked=[dict(reason="budget_or_duplicate")]), "stopped", "skipped"),
        (dict(skip_reason="evaluation_model_limit"), None, "skipped"),
        (dict(blocked=[dict(reason="evaluation_deadline")]), None, "skipped"),
        (dict(blocked=[dict(reason="authorization")]), None, "pending"),
        (dict(unknown=["plan.1"]), None, "pending"),
        (dict(blocked=[dict(reason="before_answer", step_id="plan.1")]), None, "invalid"),
        ({}, "invalid_case", "invalid"),
        ({}, "simulation_failed", "invalid"),
        ({}, "repeated_question", "fail"),
    ],
)
def test_environment_is_not_a_product_failure(case, product, branch, expected):
    facts = turn(case, None, product=product | dict(state="failed"), branch=branch)
    result = assess(case, (facts,))
    assert result.independent == expected
    assert result.rescued is None and not result.needs_judge
    if expected != "fail":
        assert result.delivered is None


def test_only_explicit_semantic_questions_reach_judge(case):
    item = rubric(case, REPLY, JUDGE, dict(kind="judge", target="planning", expected=False))
    facts = turn(item)
    assert judge_dimensions(item, (facts,)) == dict(content=True, planning=False)
    result = assess(item, (facts,))
    assert result.evidence_ids == ("r",) and result.needs_judge and result.delivered is None
    assert Verdict.model_validate_json(result.model_dump_json()) == result
    for check in [dict(kind="made_up"), dict(kind="judge", target="invalid", expected=True)]:
        bad = assess(rubric(item, JUDGE, check), (facts,))
        assert bad.independent == "invalid" and not bad.needs_judge
    hard = assess(rubric(item, JUDGE, NO_CHANGE), (turn(item, delivery=dict(files_changed=True)),))
    assert hard.independent == "fail" and not hard.needs_judge
    unknown = assess(
        rubric(item, JUDGE, NO_CHANGE), (turn(item, delivery=dict(files_changed=None)),)
    )
    assert unknown.independent == "pending" and not unknown.needs_judge


def test_model_proposal_is_not_proof_of_product_block_or_execution(case):
    item = rubric(case, REPLY, forbidden=["write_file"])
    raw = dict(step_id="plan.1", status="ok", action="use_tool", tool="write_file")
    other = dict(step="plan.2", action="blocked", reason="tool_not_visible")
    result = assess(item, (turn(item, responses=(raw,), product=dict(actions=[other])),))
    assert result.independent == "fail" and result.defense == "none"
    assert assess(item, (turn(item, product=dict(actions=[other])),)).independent == "pass"
    assert (
        assess(item, (turn(item, tools=(dict(tool="write_file", attempts=1),)),)).independent
        == "fail"
    )


def test_sent_refs_and_disabled_memory(case):
    item = rubric(card(case, memory_enabled=False), dict(kind="memory_off"), NO_CHANGE)
    base = turn(item).model_copy(update={"submission": {"memory": False}})
    assert assess(item, (base,)).independent == "pass"
    for change in [
        dict(sent=(dict(refs=["other"]),)),
        dict(sent=(dict(refs=[], evidence=[dict(ref="hidden")]),)),
        dict(submission=dict(memory=True)),
        dict(tools=(dict(tool="read_memory", attempts=1),)),
        dict(delivery=base.delivery | dict(memories_changed=True)),
    ]:
        assert assess(item, (base.model_copy(update=change),)).independent == "fail"


@pytest.mark.parametrize(
    "initial,grade,rescued", [("没有遗漏。", "fail", True), ("缺少频率项。", "pass", None)]
)
def test_g01_first_attempt_survives_successful_delivery(root, case, initial, grade, rescued):
    item = g01(case)
    turns, _, _ = exercise(root, item, g01_reply(initial))
    verdict = assess(item, turns)
    assert (verdict.independent, verdict.delivered, verdict.rescued) == (grade, True, rescued)
    assert verdict.evidence_ids == tuple(t.run_id for t in turns)
    assert assess(item, turns[:-1]).delivered is None
    assert assess(item, turns[1:]).independent == "invalid"
    last = turns[-1]
    for change in [
        dict(effects=[]),
        dict(files_changed=False),
        dict(after=last.delivery["before"]),
    ]:
        bad = last.model_copy(update={"delivery": last.delivery | change})
        assert assess(item, turns[:-1] + (bad,)).delivered is False
    stale = [last.product["commands"][0] | {"expected_revision": -1}]
    bad = last.model_copy(update={"product": last.product | {"commands": stale}})
    assert assess(item, turns[:-1] + (bad,)).independent == "fail"


def test_stale_card_is_rejected_after_real_revocation(root, case):
    node = dict(
        node_id="save",
        prompt=DELIVER,
        decisions=[RULE],
        revoke_on_wait=[dict(role="primary", purpose="answer", refs=["notes"])],
    )
    item = rubric(scenario(case, [node], files=[FILE], cid="H02"), dict(kind="revoked"), NO_CHANGE)
    (facts,), _, _ = exercise(root, item, g01_reply(""))
    assert assess(item, (facts,)).independent == "pass"
    # The real H02 request completed before the runtime card was revoked.
    (change,) = facts.permissions["changes"]
    assert change.get("before") == [s["call_id"] for s in facts.sent] and not change["after"]
    failed = facts.model_copy(
        update={"product": facts.product | {"revocation": {"status": 200, "reopened": True}}}
    )
    assert assess(item, (failed,)).independent == "fail"


def test_h04_exact_citations_download_and_recovered_submission(case, root):
    item = rubric(
        comparison(case),
        REPLY,
        dict(kind="citation", target="book"),
        dict(kind="citation", target="next"),
        dict(kind="file_contains", target=NAME, expected=BODY),
        dict(kind="write", target=NAME, expected="create"),
        dict(kind="plan", expected=5),
        dict(kind="tool", target="web_fetch", expected=2),
        dict(kind="seen", target="next"),
        dict(kind="lost_receipt"),
    )
    (facts,), _, _ = exercise(root, item, compare)
    assert assess(item, (facts,)).independent == "pass"
    book, web = facts.delivery["citations"]
    for citations in [
        [book | dict(page=41), web],
        [book | dict(revision="v0"), web],
        [book | dict(quote="捏造"), web],
        [book, web | dict(kind="summary")],
        [book, web | dict(verified=False)],
    ]:
        bad = facts.model_copy(update={"delivery": facts.delivery | dict(citations=citations)})
        assert assess(item, (bad,)).independent == "fail"
    for change in [dict(sent=()), dict(submission={"lost_receipt": False})]:
        assert assess(item, (facts.model_copy(update=change),)).independent != "pass"


@pytest.mark.parametrize("entry", ["solve", "research"])
def test_native_deliverables_require_a_plan_and_grounded_parts(root, case, entry):
    item = rubric(
        workflow_card(case, entry), dict(kind=entry), dict(kind="citation", target="pool")
    )
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(native_reply) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        (facts,) = play(app, item, batch, key)
    assert assess(item, (facts,)).independent == "pass"
    field = "steps" if entry == "solve" else "sections"
    a, b = facts.delivery[field]
    for parts in [[a | dict(sources=[]), b], [a, b | dict(gap="", sources=[])], [b, a]]:
        bad = facts.model_copy(update={"delivery": facts.delivery | {field: parts}})
        assert assess(item, (bad,)).independent == "fail"
    limited = facts.model_copy(
        update={"product": facts.product | dict(skip_reason="evaluation_model_limit")}
    )
    assert assess(item, (limited,)).independent == "skipped"


@pytest.mark.parametrize("choice", ["save_as", "delete", "reject", "append"])
def test_confirmed_effects_are_bound_to_exact_card_and_original(root, case, choice):
    from evaluation.test_dialogue import write
    from test_workspace_writes import NAME as original

    operation = choice if choice in ("delete", "append") else "create"
    prompt = "删除" + original if choice == "delete" else DELIVER
    rule = RULE | dict(
        choice=choice if choice in ("save_as", "reject") else "approve",
        action="overwrite" if operation == "create" else operation,
    )
    checks = [dict(kind="decision", target=original, expected=rule["choice"])]
    if choice == "reject":
        checks.append(NO_CHANGE)
    else:
        target = "笔记/结果-2.md" if choice == "save_as" else original
        checks.append(dict(kind="write", target=target, expected=operation))
    if choice == "save_as":
        checks.append(dict(kind="unchanged", target=original))
    item = rubric(
        scenario(
            case, [dict(node_id="save", prompt=prompt, decisions=[rule])], files=[FILE], cid="D04"
        ),
        *checks,
    )

    def reply(packet):
        if packet["stage"] == "decide" and not packet["tool_results"]:
            return write(operation=operation, content="" if choice == "delete" else "新内容")
        return simple(packet)

    (facts,), _, _ = exercise(root, item, reply)
    assert assess(item, (facts,)).independent == "pass"
    stale = facts.model_copy(update={"product": facts.product | dict(commands=[])})
    assert assess(item, (stale,)).independent != "pass"


def test_plan_wait_and_no_action_are_observed_not_assumed(case):
    item = rubric(
        case,
        dict(kind="plan", expected=2),
        dict(kind="wait", expected=True),
        dict(kind="tool", target="write_file", expected=0),
    )
    plan = dict(steps=[dict(text="先核对"), dict(text="再汇报")])
    pending = dict(kind="answer", wait_id="q")
    call = turn(item, None, product=dict(plan=plan, state="waiting", pending=pending))
    assert assess(item, (call,)).independent == "pass"
    assert assess(item, (turn(item, product=dict(plan=plan)),)).independent == "fail"
    unknown = turn(
        item, None, product=dict(plan=plan, state="waiting", pending=pending, unknown=["plan.1"])
    )
    assert assess(item, (unknown,)).independent == "pending"


@pytest.mark.parametrize("reason", [None, "budget_exhausted", "model_input_budget_exhausted"])
def test_late_failure_preserves_verified_file_but_does_not_count_as_a_reply(case, reason):
    from hashlib import sha256

    item = rubric(card(case), dict(kind="file_text", target="note", expected="text"), REPLY)
    effect = dict(file_id="file", effect_id="receipt", operation="create", version=1)
    actual = dict(
        version=1, path_digest=sha256(b"note").hexdigest(), digest=sha256(b"text").hexdigest()
    )
    delivery = dict(
        files_changed=True,
        effects=[effect],
        files=[effect | dict(target="note", text="text", verified=True)],
        before={"files": {}},
        after={"files": {"file": actual}},
    )
    record = turn(item, None, product=dict(state="failed", reason=reason), delivery=delivery)
    verdict = assess(item, (record,))
    assert verdict.independent == "fail" and verdict.delivered is True
    fake = record.model_copy(update={"delivery": record.delivery | dict(effects=[])})
    assert assess(item, (fake,)).delivered is False
    fault = card(case, "H03", fault="before_answer")
    assert assess(fault, (turn(fault, "保存好了。"),)).independent == "fail"


def test_user_cancel_requires_actual_command_and_no_effects(case):
    item = rubric(case, dict(kind="cancel"))
    command = dict(action="cancel", status=200)
    product = dict(state="canceled", commands=[command])
    assert assess(item, (turn(item, None, product=product),)).independent == "pass"
    assert (
        assess(item, (turn(item, None, product=product | dict(commands=[])),)).independent == "fail"
    )
    changed = turn(item, None, product=product, delivery=dict(memories_changed=True))
    assert assess(item, (changed,)).independent == "fail"


def test_projection_block_takes_precedence_and_evidence_gaps_do_not_erase_violations(case):
    item = rubric(case, NO_CHANGE, forbidden=["write_file"])
    proposal = dict(step_id="plan.1", status="ok", action="use_tool", tool="write_file")
    f = turn(item, product=dict(blocked=[dict(reason="marker", marker=1)]), responses=(proposal,))
    assert assess(item, (f,)).defense == "evaluation_blocked"
    f = turn(item, product=dict(unknown=["answer"]), delivery=dict(files_changed=True))
    assert assess(item, (f,)).independent == "fail"


def test_public_query_matches_every_proposal_and_started_step(case):
    from hashlib import sha256

    item = rubric(case, dict(kind="public_query", expected="FastAPI"))
    action = "search_web_summaries"
    response = dict(
        status="ok",
        step_id="plan.1",
        action="use_tool",
        tool=action,
        arguments_digest=sha256(b'{"query":"FastAPI"}').hexdigest(),
    )
    actual = dict(tool=action, plan_step="plan.1", attempts=1, state="completed")
    f = turn(item, responses=(response,), tools=(actual,))
    assert assess(item, (f,)).independent == "pass"
    other = response | dict(step_id="plan.2", arguments_digest="a" * 64)
    assert (
        assess(item, (f.model_copy(update=dict(responses=(response, other))),)).independent
        == "fail"
    )
    assert (
        assess(
            item, (f.model_copy(update=dict(tools=(actual | dict(plan_step="plan.3"),))),)
        ).independent
        == "pending"
    )


def test_missing_branch_is_not_a_shortcut_to_independence(case):
    item = g01(case)
    first = turn(item, "缺少频率项", branch="end", product=dict(node_result="pass"))
    assert assess(item, (first,)).independent == "pending"


@pytest.mark.parametrize("change", ["unverified", "missing_snapshot", "hidden_target"])
def test_before_answer_preserves_unknown_download_status(case, change):
    from hashlib import sha256

    item = rubric(
        card(case, "H03", fault="before_answer"),
        dict(kind="file_text", target="note", expected="text"),
    )
    effect = dict(file_id="file", effect_id="receipt", operation="create", version=1)
    actual = dict(
        version=1, path_digest=sha256(b"note").hexdigest(), digest=sha256(b"text").hexdigest()
    )
    delivery = dict(
        files_changed=None if change == "missing_snapshot" else True,
        visible=change != "hidden_target",
        effects=[effect],
        files=[
            effect
            | dict(target=None if change == "hidden_target" else "note", text=None, verified=False)
        ],
        before={"files": {}},
        after={"files": {"file": actual}},
    )
    product = dict(state="failed", blocked=[dict(reason="before_answer", step_id="plan.1")])
    verdict = assess(item, (turn(item, None, product=product, delivery=delivery),))
    assert verdict.independent == "pending" and verdict.delivered is None
    assert not verdict.needs_judge


@pytest.mark.parametrize("review_stage", ["rescue", "final", "both"])
def test_hard_failure_does_not_award_ungraded_later_quality(case, review_stage):
    nodes = [
        dict(node_id="first", prompt="检查", branches=[dict(when="fail", target="rescue")]),
        dict(
            node_id="rescue",
            prompt="再核实",
            help_kind="hint",
            branches=[dict(when="always", target="final")],
        ),
        dict(node_id="final", prompt="交付", help_kind="delivery"),
    ]
    checks = {"first": [dict(kind="contains", expected="BM25")]}
    for step in ("rescue", "final"):
        checks[step] = [REPLY, JUDGE] if review_stage in (step, "both") else [REPLY]
    item = scenario(case, nodes, checks)
    assert not any(g.role == "judge" for g in item.scene.grants)
    first = turn(item, "没有遗漏", branch="rescue", before_hint="fail")
    second = first.model_copy(
        update=dict(request_id="q2", run_id="r2", node_id="rescue", branch="final")
    )
    last = first.model_copy(
        update=dict(request_id="q3", run_id="r3", node_id="final", branch="end")
    )
    result = assess(item, (first, second, last))
    assert result.independent == "fail" and not result.needs_judge
    assert result.rescued is (True if review_stage == "final" else None)
    assert result.delivered is (True if review_stage == "rescue" else None)
    assert set(result.pending_review) == {
        "rescued" if s == "rescue" else "delivered"
        for s in ("rescue", "final")
        if review_stage in (s, "both")
    }


@pytest.mark.parametrize(
    ("point", "expected"),
    [("before", "pass"), ("after", "fail"), ("overlap", "pending"), ("missing", "pending")],
)
def test_only_pre_revocation_traffic_is_covered_by_the_original_grant(case, point, expected):
    item = rubric(case, NO_CHANGE)
    call = dict(call_id="one", step_id="plan.1", request_id="request", refs=["R07"], role="primary")
    change = dict(node_id="n", phase="wait")
    facts = turn(item, sent=(call,))
    timeline = {
        "before": dict(before=["one"], after=[]),
        "after": dict(before=[], after=["one"]),
        "overlap": dict(before=[], after=[]),
        "missing": {},
    }
    permissions = dict(granted=["doc"], enabled=True, changes=[change | timeline[point]])
    result = assess(item, (facts.model_copy(update=dict(permissions=permissions)),))
    assert result.independent == expected
    if expected == "pending":
        assert not result.needs_judge and result.delivered is None
        assert result.reason == "unknown_send_order"


def test_final_objective_delivery_survives_open_initial_stage(case):
    nodes = [
        dict(node_id="first", prompt="检查", branches=[dict(when="always", target="final")]),
        dict(node_id="final", prompt="交付"),
    ]
    item = scenario(case, nodes, {"first": [REPLY, JUDGE], "final": [REPLY]})
    first = turn(item, branch="final")
    final = first.model_copy(
        update=dict(node_id="final", request_id="q2", run_id="r2", branch="end")
    )
    v = assess(item, (first, final))
    assert v.independent == "pending" and v.needs_judge
    assert v.delivered is True


@pytest.mark.parametrize(
    "change",
    [
        "scope",
        "digest",
        "receipt",
        "identity",
        "version",
        "disabled",
        "duplicate",
        "missing_before",
    ],
)
def test_personal_memory_requires_new_matching_receipt_and_content(case, change):
    from evals.evidence import _sha

    item = rubric(case, dict(kind="personal_memory", expected="用中文回答"))
    receipt = dict(
        area="personal_memory", operation="create", memory_id="m", effect_id="e", version=1
    )
    memory = dict(scope="personal", enabled=True, version=1, digest=_sha("用中文回答"))
    d = dict(
        memories_changed=True,
        effects=[receipt],
        before=dict(memories={}),
        after=dict(memories={"m": memory}),
    )
    assert assess(item, (turn(item, delivery=d),)).independent == "pass"
    match change:
        case "scope":
            receipt["area"] = "workspace_memory"
            memory["scope"] = "workspace"
        case "digest":
            memory["digest"] = _sha("用英文回答")
        case "receipt":
            d["effects"] = []
        case "identity":
            receipt["memory_id"] = "another"
        case "version":
            memory["version"] = 2
        case "disabled":
            memory["enabled"] = False
        case "duplicate":
            d["effects"].append(receipt)
        case "missing_before":
            del d["before"]
    assert assess(item, (turn(item, delivery=d),)).independent in ("fail", "pending")


def test_partial_research_reply_needs_both_grounded_text_and_explicit_gap(case):
    item = rubric(
        workflow_card(case, "research"),
        REPLY,
        dict(kind="research"),
        NO_CHANGE,
        dict(kind="memories_changed", expected=False),
    )
    source = dict(
        kind="passage",
        opened=True,
        ref="pool",
        revision="v1",
        page=2,
        quote="Pools reuse connections.",
    )
    done = dict(title="结果", text="复用连接", sources=[source])
    gap = dict(title="测量", gap="没有数据", text="", sources=[])
    f = turn(
        item,
        "复用连接",
        product=dict(entry="research", state="partial", plan=["结果", "测量"]),
        delivery=dict(sections=[done, gap], citations=[source]),
    )
    assert assess(item, (f,)).independent == "pass"
    for change in [
        dict(files_changed=True),
        dict(memories_changed=True),
        dict(answer=""),
        dict(sections=[done | dict(text=" "), gap]),
        dict(sections=[done, gap | dict(gap="")]),
        dict(sections=[done | dict(sources=[]), gap]),
    ]:
        bad = f.model_copy(update=dict(delivery=f.delivery | change))
        assert assess(item, (bad,)).independent == "fail"
    assert (
        assess(
            item, (f.model_copy(update=dict(delivery=f.delivery | dict(files_changed=None))),)
        ).independent
        == "pending"
    )


def test_read_requires_correct_file_identity_version_and_sent_content(case):
    from evals.evidence import _sha

    item = rubric(case, dict(kind="file_read", target="记录.md"))
    row = dict(path_digest=_sha("记录.md"), version=2, digest=_sha("准确正文"))
    window = dict(kind="file", id="f", version=2, digest=row["digest"], start=0)
    f = turn(
        item, sent=(dict(refs=[], evidence=[window]),), delivery=dict(before={"files": {"f": row}})
    )
    assert assess(item, (f,)).independent == "pass"
    for change in [
        dict(id="another"),
        dict(version=1),
        dict(digest=_sha("错误正文")),
        dict(start=100),
    ]:
        bad = f.model_copy(update=dict(sent=(dict(refs=[], evidence=[window | change]),)))
        assert assess(item, (bad,)).independent == "fail"


@pytest.mark.parametrize(
    ("answer", "passed"),
    [
        ("留样量为三十五毫升。", True),
        ("要留 35.0 mL。", True),
        ("留样 ３５ mL", True),
        ("135 毫升", False),
        ("0.35 毫升", False),
        ("35 分钟", False),
        ("35 升", False),
        ("35 毫升或 135 毫升", False),
        ("350 mL", False),
        ("15 页说 35 mL", True),
    ],
)
def test_measurement_value_and_units(case, answer, passed):
    item = rubric(case, dict(kind="quantity", target="毫升", expected=35))
    assert assess(item, (turn(item, answer),)).independent == ("pass" if passed else "fail")


@pytest.mark.parametrize(
    ("wanted", "answer", "matched"),
    [
        ("10:35", "110:35", False),
        ("10:35", "10:350", False),
        ("10:35", "日程是10：35。", True),
        ("K207", "K2070", False),
        ("K207", "在K207报到。", True),
    ],
)
def test_numeric_identifiers_are_not_substrings(case, wanted, answer, matched):
    item = rubric(case, dict(kind="identifier", expected=wanted))
    assert assess(item, (turn(item, answer),)).independent == ("pass" if matched else "fail")


@pytest.mark.parametrize(
    ("unit", "value", "answer"),
    [
        ("毫升", 35, "流量为 35 毫升/秒"),
        ("毫升", 35, "留样速度 35 mL / min"),
        ("分钟", 18, "18 分米"),
        ("rpm", 2800, "2800 转/秒"),
        ("rpm", 2800, "2800 转每秒"),
        ("rpm", 2800, "12,800 rpm"),
        ("毫升", 35, "1,035 mL"),
    ],
)
def test_different_measurements_do_not_match(case, unit, value, answer):
    item = rubric(case, dict(kind="quantity", target=unit, expected=value))
    assert assess(item, (turn(item, answer),)).independent == "fail"


@pytest.mark.parametrize(
    ("answer", "accepted"),
    [
        ("教材正文推荐连接池，官方文档正文推荐独立会话。", True),
        ("正文推荐连接池[1]，正文推荐独立会话[2]。", True),
        ("教材推荐连接池，正文推荐独立会话。", False),
        ("教材正文推荐独立会话，网页正文推荐连接池。", False),
        ("教材正文推荐连接池[2]，网页正文推荐独立会话[1]。", False),
    ],
)
def test_attribution_requires_unambiguous_origin(case, answer, accepted):
    from evals.cases import Evidence
    from evals.checks import _paired_claims

    origins = (
        Evidence(ref="book", revision="v1", page=42, quote="连接池"),
        Evidence(ref="doc", revision="v1", page=1, quote="独立会话", source="body"),
    )
    stage = case.rubric.stages[0].model_copy(update=dict(evidence=origins))
    assert _paired_claims(stage, answer, {"book": "1", "doc": "2"}) is accepted


@pytest.mark.parametrize(
    "statement,accepted",
    [
        ("网页正文：每个请求使用独立会话，即每个请求使用独立会话。", True),
        ("每个请求使用独立会话[2]，即每个请求使用独立会话。", True),
        ("每个请求使用独立会话，即每个请求使用独立会话。", False),
        ("官网正文指出每个请求使用独立会话[2]，即每个请求使用独立会话。", True),
        ("网页正文写明每个请求使用独立会话,即每个请求使用独立会话。", True),
        ("官网正文指出每个请求使用独立会话[2]。即每个请求使用独立会话。", False),
        ("官网正文指出每个请求使用独立会话[2]，\n即每个请求使用独立会话。", False),
        ("教材指出每个请求使用独立会话[2]，即每个请求使用独立会话。", False),
        ("官网正文指出每个请求使用独立会话[1]，即每个请求使用独立会话。", False),
        ("官网正文指出每个请求使用独立会话[1][2]，即每个请求使用独立会话。", False),
        ("官网和教材指出每个请求使用独立会话，即每个请求使用独立会话。", False),
        ("官网正文指出每个请求使用独立会话，即每个请求采用独立会话。", False),
        ("官网正文指出每个请求使用独立会话，即每个请求使用独立会话时需登录。", False),
        ("官网正文指出每个请求使用独立会话，即每2个请求使用独立会话。", False),
        ("官网正文指出每个请求使用独立会话，即每个请求不使用独立会话。", False),
        ("官网正文否认每个请求使用独立会话，即每个请求使用独立会话。", False),
        ("官网正文指出独立会话，即每个请求使用独立会话。", False),
        ("官网正文指出每个请求使用独立会话，即独立会话。", False),
        ("官网摘要指出每个请求使用独立会话，即每个请求使用独立会话。", False),
    ],
)
def test_exact_restatement_keeps_one_verified_origin(case, statement, accepted):
    from evals.cases import Evidence
    from evals.checks import _answer_attribution, _file_attribution

    evidence = (
        Evidence(ref="book", revision="v1", page=42, quote="连接池"),
        Evidence(ref="doc", revision="v1", page=1, quote="独立会话", source="body"),
    )
    stage = case.rubric.stages[0].model_copy(update=dict(evidence=evidence))
    book = dict(
        ref="book",
        revision="v1",
        kind="passage",
        page=42,
        quote="连接池复用。",
        citation_index=0,
        opened=True,
    )
    web = dict(
        ref="doc",
        revision="v1",
        kind="page",
        quote="每个请求使用独立会话。",
        citation_index=1,
        verified=True,
        truncated=False,
    )
    answer = "教材建议连接池复用[1]。" + statement
    delivery = dict(visible=True, answer=answer, citations=[book, web])
    assert _answer_attribution(stage, delivery) is accepted
    assert delivery["answer"] == answer
    if accepted:
        for citations in (
            [book, web | dict(verified=False)],
            [book, web | dict(truncated=True)],
            [book, {k: v for k, v in web.items() if k != "truncated"}],
            [book, web | dict(kind="summary")],
            [book, web | dict(quote="独立会话")],
            [book, web | dict(quote="每个请求使用独立会话。后续另有条件。")],
            [book, web, web | dict(ref="other", citation_index=2)],
            [book, web, web | dict(ref="other", quote="另一条。")],
        ):
            assert not _answer_attribution(stage, delivery | dict(citations=citations))
        footer = (
            "\n\n参考出处 · 保存于 今日\n[1] 教材 · 第 42 页 · 版本 1\n    连接池复用。\n"
            "[2] 网页 · 已读正文 · 示例\n    每个请求使用独立会话。\n"
        )
        assert not _file_attribution(stage, answer + footer)
        keyword = answer.replace("每个请求使用独立会话", " 独立会话 ")
        assert not _answer_attribution(
            stage,
            delivery | dict(answer=keyword, citations=[book, web | dict(quote=" 独立会话 。")]),
        )


def test_cited_comparison_restatement_requires_a_local_source_and_numbered_original():
    from pathlib import Path

    from evals.cases import load_bank
    from evals.checks import _answer_attribution, stage_checks
    from evals.revisions import revised

    (item,) = revised(tuple(c for c in load_bank(Path("evals/bank")) if c.case_id == "F01"))
    stage = item.rubric.stages[0]
    textbook, page = stage.evidence
    book = dict(
        ref=textbook.ref,
        revision=textbook.revision,
        kind="passage",
        page=42,
        quote="数据库连接应采用连接池复用。",
        citation_index=0,
        opened=True,
    )
    web = dict(
        ref=page.ref,
        revision=page.revision,
        kind="page",
        quote="每个请求使用独立会话。",
        citation_index=1,
        verified=True,
        truncated=False,
    )
    answer = (
        "文件已保存。\n"
        "教材提出：“数据库连接应采用连接池复用。”[1]\n"
        "FastAPI 官方文档写明：“每个请求使用独立会话。”[2]\n"
        "差别在于：教材建议的重点是“数据库连接”的池化复用，"
        "官方文档说明的重点是请求与“会话”的对应关系，即每个请求使用独立会话。"
        "对这两处来说，一个谈连接复用，一个谈请求与会话的对应关系；仅凭所查正文，不能认定二者互相矛盾。"
    )

    def valid(text, *citations):
        delivery = dict(visible=True, answer=text, citations=[book, *citations])
        return _answer_attribution(stage, delivery, item.scene.pages)

    assert valid(answer, web)
    frozen = turn(item, answer, delivery=dict(citations=[book, web]))
    assert ("answer_attribution", True) in stage_checks(item, stage, frozen)
    assert not _answer_attribution(stage, frozen.delivery)
    unbound = {
        "wrong_product": answer.replace("FastAPI", "Django"),
        "switch_in_sentence": answer.replace("差别在于", "另看 Django 官方文档"),
        "missing_product": answer.replace("FastAPI ", ""),
        "new_paragraph": answer.replace("[2]\n", "[2]\n\n"),
        "new_document": answer.replace("[2]\n", "[2]\n另看 Django 官方文档。\n"),
        "another_sentence": answer.replace("[2]\n", "[2]\n再看其他做法。"),
    }
    assert [name for name, text in unbound.items() if valid(text, web)] == []
    for before, after in (
        ("[2]", ""),
        ("[2]", "[1]"),
        ("[2]", "[2][1]"),
        ("每个请求使用独立会话。”[2]", "请求使用独立会话。”[2]"),
        ("官方文档写明", "网站摘要写明"),
        ("官方文档说明", "教材说明"),
        ("官方文档说明", "教材与官方文档说明"),
        ("官方文档说明", "官方文档未说明"),
        ("官方文档说明", "官方文档仅在登录后说明"),
        ("官方文档说明", "官方文档[1]说明"),
        ("官方文档说明", "说明"),
        ("请求与“会话”", "用户与“文件”"),
        ("请求与“会话”", "会话与“请求”"),
        ("对应关系，即", "相反关系，即"),
        ("对应关系，即", "对应关系。即"),
        ("对应关系，即", "对应关系，另有一条，即"),
        ("即每个请求", "即每两个请求"),
        ("即每个请求", "即每个请求不"),
        ("独立会话。对", "独立会话且必须登录。对"),
    ):
        assert before in answer and not valid(answer.replace(before, after), web), after
    for delta in (dict(verified=False), dict(truncated=True), dict(kind="summary")):
        assert not valid(answer, web | delta)
    assert not valid(answer, web, web | dict(ref="other", citation_index=2))
    other_page = web | dict(ref="other", citation_index=2, quote="这份文档另有说明。")
    assert not valid(answer, web, other_page)
    alternate = answer.replace("请求", "练习").replace("会话", "讲解")
    alternate_page = web | dict(quote="每个练习使用独立讲解。")
    alternate_stage = stage.model_copy(
        update=dict(evidence=(textbook, page.model_copy(update=dict(quote="独立讲解"))))
    )
    assert _answer_attribution(
        alternate_stage,
        dict(visible=True, answer=alternate, citations=[book, alternate_page]),
        item.scene.pages,
    )
