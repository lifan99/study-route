"""Compare actual obligations and delivery, independently of presentation steps."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from native_chat import NativeScript
from test_chat_tool_planning import setup
from test_native_gateway import ask, route
from test_native_protocol import choice
from test_task_commands import issue
from test_task_queue import submit, worker
from test_tool_effects import choice as approve
from test_workspace_files import seed

from study_route.activities import chat_turn, progress, tool_scope
from study_route.runtime import gateway, interactions, store, tasks
from study_route.runtime.contracts import Conflict, ToolResponse
from study_route.tools import BindContext, ToolInputInvalid, ToolResult, TurnView
from study_route.tools.searches import chat_tool_catalog

ORIGINAL = "追加一行，再整理计划"
APPEND = {"quote": "追加一行", "kind": "effect", "check": "append"}
PLAN = {"quote": "整理计划", "kind": "answer", "check": "按天安排"}
DONE = {"items": [{"quote": "追加一行", "status": "done"}], "missing": []}


def admitted(root, prompt=ORIGINAL):
    pid, _, _ = setup(root, None)
    seed(root, pid, "笔记.md", "开始")
    service = worker(root, pid)
    cap = service.capabilities["chat"]
    catalog = chat_tool_catalog(cap.ports, None)
    ports = replace(cap.ports, tool_catalog=catalog)
    service.capabilities["chat"] = replace(cap, ports=ports, guard=ports.guard)
    service.projection.chat_gateway = ports
    with service._write() as db:
        tool_scope.observe(db, ports)
        tool_scope.confirm(db, pid, ports, True, tool_scope.status(db, pid, ports)["revision"])
    submit(service, pid, prompt)
    owner = service.claim()
    return service, owner, service._gateway(owner)


def call(execution, name, **arguments):
    catalog = execution.ports.tool_catalog
    with closing(execution.open_db()) as db:
        prompt = tasks.goal(db, execution.tid)["current"]
    context = BindContext(TurnView(compound=True, may_use_files=True), prompt)
    bound = catalog.bind(catalog.get(name), arguments, context)
    return catalog.fact(bound, catalog.execute(bound, execution))


def append(service, owner, execution):
    def propose(host):
        return call(host, "write_file", operation="append", path="笔记.md", content="增加")

    assert propose(execution).kind == "wait"
    assert service.finish(owner, gateway.Outcome(wait={"kind": "decision"}, wait_step="write.1"))
    pid, tid = execution.pid, execution.tid
    with closing(service.open_db()) as db:
        card = interactions.pending(db, store.snapshot(store.load(db, pid, tid)))
    service.tool_response(pid, tid, ToolResponse(**approve(card.model_dump())))
    owner = service.claim()
    host = service._gateway(owner)
    result = propose(host)
    assert result.status == "applied" and propose(host) == result
    return owner, host, result


def test_omitted_second_goal(tmp_path):
    from study_route.agent import completion

    service, owner, host = admitted(tmp_path)
    assert call(host, "declare_goal", items=[APPEND]).complete
    owner, host, fact = append(service, owner, host)
    with closing(service.open_db()) as db:
        goal = host.review_goal(db)
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1
    raw = {"text": "已追加", "citations": [], "review": DONE | {"missing": ["整理计划"]}}
    script = NativeScript([choice(content=json.dumps(raw), finish="stop")])
    packet = completion.review_input(goal, (fact,))
    text = ask(route(script), {"facts": packet})["text"]
    final_input = script.requests[0]["messages"][1]["content"]
    assert ORIGINAL in final_input and "笔记.md" in final_input
    assert fact.refs[0] not in final_input
    draft = chat_turn._validated("answer", json.loads(text), {"tool_protocol": 4})
    decision = completion.assess(goal, (fact,), draft["review"])
    assert decision.state == "continue" and decision.missing == ("整理计划",)


def test_completion_gap_reason(tmp_path):
    from study_route.agent.completion import assess

    service, owner, host = admitted(tmp_path)
    assert call(host, "declare_goal", items=[APPEND]).complete
    owner, host, fact = append(service, owner, host)
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "已追加"}
    assert assess(goal, (fact,), None).reason == "review_missing"
    assert assess(goal, (fact,), done("整理计划")).reason == "review_missing"
    assert assess(goal, (fact,), DONE).reason is None
    # A misleading declaration cannot reopen a host-confirmed operation.
    disguised = goal | {"items": [APPEND | {"kind": "answer"}, PLAN]}
    decision = assess(disguised, (fact,), done("整理计划"))
    assert decision.reason == "review_missing" and not decision.missing
    for invalid in ({"items": []}, DONE | {"revision": 2}, DONE | {"items": DONE["items"] * 2}):
        assert assess(goal, (fact,), invalid).reason == "review_invalid"
    for wrong in (
        replace(fact, refs=("effect:other",)),
        replace(fact, data=fact.data | {"target": "别的.md"}),
        replace(fact, data=fact.data | {"operation": "delete"}),
        replace(fact, data=fact.data | {"version": 1}),
    ):
        for review in (DONE, None):
            decision = assess(goal, (wrong,), review)
            assert decision.state == "partial" and not decision.missing
            assert decision.reason == "effect_unproven"
    assert assess(goal, (), DONE).reason == "effect_unproven"
    restricted = assess(goal | {"original_allowed": False}, (), None)
    assert restricted.state == "partial" and restricted.reason is None
    pending = assess(goal | {"needs_input": True}, (), None)
    assert pending.state == "wait" and pending.reason is None

    for review in (
        DONE | {"missing": ["整理计划"]},
        DONE | {"missing": ["追加一行", "整理计划"]},
        DONE | {"missing": ["追加", "整理计划"]},
        {"items": [], "missing": ["整理计划"]},
    ):
        decision = assess(goal, (fact,), review)
        assert decision.state == "continue" and decision.missing == ("整理计划",)
        assert decision.reason == "work_missing"
    omitted = assess(goal | {"items": [APPEND, PLAN]}, (fact,), DONE)
    assert omitted.reason == "work_missing" and omitted.missing == ("整理计划",)


@pytest.mark.parametrize(
    ("prompt", "direct", "gaps", "expected"),
    [
        ("追加一行，再整理计划", False, ["追加"], ()),
        (
            "追加一行，再解释追加的含义",
            False,
            ["追加", "解释追加的含义"],
            ("追加", "解释追加的含义"),
        ),
        ("追加一行，再整理计划", False, ["整理计划"], ("整理计划",)),
        ("比较甲乙，说明变化，把结果追加到笔记.md", True, ["说明变化", "追加"], ("说明变化",)),
    ],
)
def test_completion_closed_quote(tmp_path, prompt, direct, gaps, expected):
    from study_route.agent.completion import assess

    service, owner, host = admitted(tmp_path, prompt)
    # A declaration can cover more than the action proven by the receipt.
    assert call(host, "declare_goal", items=[APPEND | {"quote": prompt}]).complete
    if direct:
        fact = call(host, "write_file", operation="append", path="笔记.md", content="增加")
        assert fact.status == "applied"
    else:
        _, host, fact = append(service, owner, host)
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "已追加"}
    decision = assess(goal, (fact,), done(prompt) | {"missing": gaps})
    assert decision.missing == expected
    assert decision.reason == ("work_missing" if expected else "review_missing")


def test_completion_gap_reason_for_read_coverage():
    from study_route.agent.completion import assess

    goal = dict(
        original="读完甲.md，整理计划",
        items=[dict(quote="甲.md", kind="file_slice", check="甲.md"), PLAN],
        answer="周一练习",
    )
    omitted = done("整理计划")
    assert assess(goal, (), done("甲.md", "整理计划")).reason == "evidence_gap"
    assert assess(goal, (file_fact("甲.md", "a"),), omitted).reason == "review_missing"
    missing = assess(goal, (), omitted)
    assert missing.reason == "work_missing" and missing.missing == ("甲.md",)


def test_no_review_or_fake_success(tmp_path):
    from study_route.agent.completion import assess, review_input

    service, owner, host = admitted(tmp_path)
    call(host, "declare_goal", items=[APPEND])
    owner, host, fact = append(service, owner, host)
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "已追加"}
    assert assess(goal, (fact,), None).state == "partial"
    assert assess(goal, (), DONE).state != "complete"
    assert assess(goal, (fact,), DONE).state == "complete"
    for change in ({"target": "别的.md"}, {"operation": "delete"}, {"version": 9}):
        assert assess(goal, (replace(fact, data=fact.data | change),), DONE).state != "complete"
    assert assess(goal, (replace(fact, refs=("effect:other",)),), DONE).state != "complete"
    assert (
        assess(goal | {"exhausted": True}, (fact,), DONE | {"missing": ["整理计划"]}).state
        == "partial"
    )
    restricted = goal | {"original_allowed": False}
    assert review_input(restricted, (fact,)) is None
    assert assess(restricted, (fact,), DONE).state == "partial"
    assert service.finish(owner, gateway.Outcome(reason="model_output_invalid"))
    with closing(service.open_db()) as db:
        turn = store.load(db, host.pid, host.tid)
        assert turn["phase"] == "failed"
        status = progress.chat_status(db, turn, visible=True)
        assert status.effects[0]["version"] == 2 and status.effects[0]["can_open"]
        assert "笔记.md" in status.effects[0]["summary"]
        private = progress.chat_status(db, turn, visible=False)
        assert "笔记.md" not in str(private.effects) and not private.effects[0]["can_open"]


def test_simple_answer_and_exhausted_correction():
    from study_route.agent.completion import assess

    goal = {"original": "你好", "answer": "你好，有什么想问的吗？"}
    assert assess(goal, (), None).state == "complete"
    insufficient = {"original": "你好", "insufficient": True}
    assert assess(insufficient, (), None).state == "continue"
    assert assess(insufficient | {"corrected": True}, (), None).state == "partial"
    assert assess(goal | {"needs_input": True}, (), None).state == "wait"
    assert assess(goal | {"compound": True}, (), None).state == "partial"


def test_directory_needs_a_whole_consistent_window():
    from study_route.agent.completion import assess

    catalog = chat_tool_catalog(None, None)
    context = BindContext(TurnView(has_library=True), "哪些缺讲")

    def page(offset, number, name="精讲", total=2, next_offset=None):
        bound = catalog.bind(catalog.get("kb_files"), dict(offset=offset, name=name), context)
        file = {"id": number, "name": f"精讲{number}讲", "version": "1"}
        info = dict(files=[file], total=total, next_offset=next_offset)
        return catalog.fact(bound, ToolResult("read", information=info))

    first, last = page(0, "01", next_offset=1), page(1, "03")
    goal = {"original": "精讲缺哪讲", "directory": "精讲", "answer": "02"}
    assert assess(goal, (first, last), None).state == "complete"
    assert {f"{n:02}" for n in range(1, 4)} - {
        page.data["files"][0]["name"][2:4] for page in (first, last)
    } == {"02"}
    for pages in (
        (last,),
        (first,),
        (first, page(1, "03", name="别的")),
        (page(0, "01", total=3, next_offset=1), last),
        (page(0, "01", next_offset=2), last),
        (first, page(1, "01")),
    ):
        assert assess(goal, pages, None).state != "complete"


def test_user_amendment_supersedes_items_but_keeps_original(tmp_path):
    from study_route.agent.completion import review_input

    service, owner, host = admitted(tmp_path)
    call(host, "declare_goal", items=[APPEND, PLAN])
    with service._write() as db:
        before = tasks.goal(db, host.tid)
        with pytest.raises(Conflict):
            tasks.revise(db, before["task_id"], 1, {"items": [APPEND]})
    issue(service, host.pid, host.tid, "amend", text="只需追加一行，取消其余工作")
    assert not service.finish(owner, None)
    host = service._gateway(service.claim())
    with service._write() as db:
        after = host.review_goal(db)
        assert after["revision"] == 2 and after["items"] == []
        with pytest.raises(Conflict):
            tasks.revise(db, before["task_id"], 1, {"items": [APPEND]})
        packet = review_input(after, ())
        assert packet["original"] == ORIGINAL and packet["current"] == "只需追加一行，取消其余工作"


def test_plan_revision_and_native_declaration_are_distinct(tmp_path):
    service, _, host = admitted(tmp_path)
    catalog = host.ports.tool_catalog
    with pytest.raises(TypeError):
        chat_tool_catalog(None, None, protocol=3)
    assert "declare_goal" not in {d.name for d in catalog.describe(TurnView())}
    with pytest.raises(ToolInputInvalid):
        call(host, "declare_goal", items=[APPEND | {"quote": "删除全部"}])
    with pytest.raises(ToolInputInvalid):
        call(host, "declare_goal", items=[APPEND | {"check": "保存指定内容"}])
    with pytest.raises(ToolInputInvalid):
        call(host, "update_plan", steps=["保存 private.md"])
    call(host, "declare_goal", items=[APPEND, PLAN])
    details = [
        {"id": "a", "expected": "追加一行"},
        {"id": "b", "parent": "a", "expected": "整理计划"},
    ]
    update = dict(steps=["保存文件", "回答"], details=details)
    assert host.update_plan(1, update) == host.update_plan(1, update) == 1
    assert host.update_plan(2, dict(steps=["回答"], reason="缩短步骤")) == 2
    with closing(service.open_db()) as db:
        assert interactions.plan_details(db, host.tid, 1) == details
        assert tasks.goal(db, host.tid)["items"] == [APPEND, PLAN]
        assert db.execute("SELECT count(*) FROM runtime_effects").fetchone()[0] == 0


def test_review_cannot_forge_a_result_or_omit_a_known_item():
    from study_route.agent.completion import assess

    goal = {"original": ORIGINAL, "answer": "已做完", "items": [APPEND, PLAN]}
    assert assess(goal, (), DONE).state != "complete"
    review = DONE | {"items": [*DONE["items"], {"quote": "整理计划", "status": "wait"}]}
    assert assess(goal, (), review).state == "wait"
    raw = {"text": "已完成", "citations": [], "review": DONE}
    with pytest.raises(gateway.Failure):
        chat_turn._validated("answer", raw, {"tool_protocol": 3})
    with pytest.raises(gateway.Failure):
        chat_turn._validated("answer", raw | {"review": {"action": "save"}}, {"tool_protocol": 4})


def test_review_must_belong_to_latest_revision_even_when_quote_survives(tmp_path):
    from study_route.agent.completion import assess

    service, owner, host = admitted(tmp_path)
    issue(service, host.pid, host.tid, "amend", text="只需追加一行，取消其余工作")
    assert not service.finish(owner, None)
    with closing(service.open_db()) as db:
        goal = tasks.goal(db, host.tid) | {"original_allowed": True, "answer": "答复"}
    assert assess(goal, (), DONE).state == "partial"
    assert assess(goal, (), DONE | {"revision": 1}).state == "partial"
    assert assess(goal, (), DONE | {"revision": 2, "missing": ["没有要求的操作"]}).state == "wait"


def test_changed_declaration_cannot_reuse_interaction_receipt(tmp_path):
    service, _, host = admitted(tmp_path)
    assert call(host, "declare_goal", items=[APPEND]).complete
    assert call(host, "declare_goal", items=[APPEND]).complete
    with pytest.raises(gateway.Failure):
        call(host, "declare_goal", items=[PLAN])
    with closing(service.open_db()) as db:
        assert tasks.goal(db, host.tid)["items"] == [APPEND]


def test_original_requires_live_recipient_and_write_guard(tmp_path):
    from study_route.agent.completion import review_input

    service, _, host = admitted(tmp_path)
    with closing(service.open_db()) as db:
        assert review_input(tasks.goal(db, host.tid), ()) is None
        assert review_input(host.review_goal(db), ())["original"] == ORIGINAL
    host.capability = replace(host.capability, guard=None)
    with pytest.raises(gateway.Failure):
        call(host, "write_file", operation="append", path="笔记.md", content="不应写")
    with closing(service.open_db()) as db:
        assert review_input(host.review_goal(db), ()) is None
        assert db.execute("SELECT count(*) FROM runtime_effects").fetchone()[0] == 0
    host.capability = service.capabilities["chat"]
    with service._write() as db:
        tool_scope.confirm(
            db, host.pid, host.ports, False, tool_scope.status(db, host.pid, host.ports)["revision"]
        )
        with pytest.raises((Conflict, gateway.Failure)):
            host.review_goal(db)


def test_native_plan_replay_cannot_replace_receipt(tmp_path):
    service, _, host = admitted(tmp_path)
    plan = {"steps": ["回答"], "details": [{"id": "s", "expected": "整理计划"}]}
    assert call(host, "update_plan", **plan).complete
    assert call(host, "update_plan", **plan).complete
    with pytest.raises(gateway.Failure):
        call(host, "update_plan", steps=["删除文件"])
    with closing(service.open_db()) as db:
        assert interactions.plan_details(db, host.tid, 1) == plan["details"]


@pytest.mark.parametrize(
    "prompt", ["请把结论追加到笔记.md", "删除笔记.md", "保存为报告.md", "记住我偏好分点回答"]
)
def test_host_requires_explicit_effect_even_if_model_skips_every_step(tmp_path, prompt):
    from study_route.agent.completion import assess, review_input

    service, _, host = admitted(tmp_path, prompt)
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "已完成"}
    assert assess(goal, (), None).state == "partial"
    assert review_input(goal, ())["review_required"]
    review = {"items": [{"quote": prompt, "status": "done"}], "missing": []}
    assert assess(goal, (), review).state != "complete"


def test_pending_confirmation_cannot_disappear_with_a_missing_fact(tmp_path):
    from study_route.agent.completion import assess

    service, _, host = admitted(tmp_path)
    assert (
        call(host, "write_file", operation="append", path="笔记.md", content="待定").kind == "wait"
    )
    with closing(service.open_db()) as db:
        pending = host.review_goal(db)
    assert assess(pending | {"answer": "已完成"}, (), DONE).state == "wait"


def test_host_accepts_one_verified_explicit_effect_and_requires_review(tmp_path):
    from study_route.agent.completion import assess

    prompt = "请把结论追加到笔记.md"
    service, _, host = admitted(tmp_path, prompt)
    fact = call(host, "write_file", operation="append", path="笔记.md", content="增加")
    assert fact.status == "applied"
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "已追加"}
    review = {"items": [{"quote": prompt, "status": "done"}], "missing": []}
    assert assess(goal, (fact,), review).state == "complete"
    assert assess(goal, (fact,), None).state == "partial"


def named_effect(prompt, operation):
    from study_route.tools.catalog import ToolFact

    data = dict(area="file", target="笔记.md", version=2, operation=operation)
    fact = ToolFact("effect", "applied", ("effect:id",), data, True)
    goal = dict(
        original=prompt,
        current=prompt,
        revision=1,
        original_allowed=True,
        effects=[dict(effect_id="id", revision=1, **data)],
        required_effects=[dict(quote=prompt, operation=operation, candidates=["id"])],
    )
    return goal, fact


def test_partial_answer_only_continues_for_the_exact_unattempted_save():
    from study_route.agent.completion import assess

    save = "保存为《笔记.md》"
    prompt = f"整理要点，{save}。"
    required = dict(quote=save, operation="create", area="file", candidates=[])
    goal = dict(original=prompt, current=prompt, required_effects=[required], partial=True)
    review = done(prompt) | {"missing": [save]}
    review["items"][0]["status"] = "partial"
    retry = assess(goal, (), review)
    assert (retry.state, retry.missing) == ("continue", (save,))
    for missing in ([], ["笔记.md"], [save, "整理要点"]):
        assert assess(goal, (), review | {"missing": missing}).state == "partial"
    for change in (dict(operation="append"), dict(area="workspace_memory"), dict(candidates=["x"])):
        assert (
            assess(goal | {"required_effects": [required | change]}, (), review).state == "partial"
        )
    for flag in ("corrected", "exhausted"):
        assert assess(goal | {flag: True}, (), review).state == "partial"
    saved, fact = named_effect(save, "create")
    saved.update(original=prompt, current=prompt, partial=True)
    assert assess(saved, (fact,), review).state == "partial"
    assert assess(saved, (), review).reason == "effect_unproven"
    denied = replace(fact, status="rejected", refs=("declined:x",), data={}, complete=False)
    assert assess(goal | {"declined": {"x": [0]}}, (denied,), review).state == "partial"


def test_only_an_unattempted_write_can_be_missing():
    from study_route.agent.completion import assess

    a, b = "追加到笔记.md", "追加到记录.md"
    goal, fact = named_effect(a, "append")
    goal.update(current=a + "，" + b, answer="还差一项。")
    goal["required_effects"].append(dict(quote=b, operation="append", candidates=[]))
    review = done(a) | {"missing": [a, b]}
    assert assess(goal, (fact,), review).missing == (b,)
    assert assess(goal, (fact,), done(a, b)).state == "partial"
    assert assess(goal | {"insufficient": True}, (fact,), None).reason == "effect_unproven"
    assert assess(goal, (fact,), None).state == "partial"
    assert assess(goal | {"needs_input": True}, (fact,), review).state == "wait"
    assert assess(goal | {"declined": None}, (fact,), review).reason == "effect_unproven"
    # Even an explicit omission cannot reopen an ambiguous or unproven operation.
    for candidates in (["id"], ["lost"]):
        goal["required_effects"][1]["candidates"] = candidates
        assert assess(goal, (fact,), review).reason == "effect_unproven"
    goal["required_effects"][1]["candidates"] = []
    wrong = goal["effects"][0] | dict(effect_id="other", target="别处.md")
    unlinked = replace(fact, refs=("effect:other",), data=fact.data | {"target": "别处.md"})
    for proof in ((), (fact,), (fact, unlinked)):
        assert (
            assess(goal | {"effects": [*goal["effects"], wrong]}, proof, review).reason
            == "effect_unproven"
        )


def test_receipt_never_proves_content():
    from study_route.agent.completion import assess, receipt_text

    prompt = "删除笔记.md"
    goal, deleted = named_effect(prompt, "delete")
    proof = (deleted,)
    assert receipt_text(goal, proof) == "已按要求完成操作。"
    assert assess(goal, proof, None).state == "partial"
    rejected = replace(deleted, status="rejected", refs=("declined:x",), data={}, complete=False)
    declined = goal | dict(
        declined={"x": [0]},
        required_effects=[dict(quote=prompt, operation="delete", candidates=[])],
        effects=[],
    )
    assert assess(declined | {"answer": "已取消。"}, (rejected,), done(prompt)).state == "complete"
    for unproven in (
        goal | {"current": prompt + "，并解释原因"},
        goal | {"current": "先逐页核对，再" + prompt},
        goal | {"items": [dict(quote=prompt, kind="answer", check="说明原因")]},
        goal | {"directory": ""},
        goal | {"original_allowed": False},
        goal | {"needs_input": True},
        goal | {"required_effects": []},
        goal | {"effects": []},
    ):
        assert receipt_text(unproven, proof) is None
    assert receipt_text(declined, (rejected,)) is None
    for wrong in (
        replace(deleted, status="unknown"),
        replace(deleted, status="revoked"),
        replace(deleted, complete=False),
        replace(deleted, data=deleted.data | {"version": 1}),
        replace(deleted, refs=("effect:old",)),
    ):
        assert receipt_text(goal, (wrong,)) is None
    for request, operation in (
        ("合并三份讲义，保存为笔记.md", "create"),
        ("追加到笔记.md", "append"),
    ):
        writing, saved = named_effect(request, operation)
        assert receipt_text(writing, (saved,)) is None


def test_receipt_only_current_goal_quote():
    # Host obligations omit sentence punctuation. A full review can still quote it.
    clause = "删除笔记.md"
    goal, deleted = named_effect(clause, "delete")
    for current in (clause + "。", clause + "，并解释原因。"):
        snapshot = goal | dict(current=current, original=current)
        window = chat_turn.NativeWindow(
            None, snapshot, dict(source_required=False), (deleted,), (), False
        )
        raw = dict(kind="answer", citations=[], review=done(current))
        plan = chat_turn._draft(window, json.dumps(raw))
        if current == clause + "。":
            assert plan.get("draft", {}).get("text") == "已按要求完成操作。"
        else:
            assert plan["answer_error"] == "format"


def test_receipt_never_relaxes_answer_shape():
    prompt = "删除笔记.md"
    goal, deleted = named_effect(prompt, "delete")
    packet = dict(source_required=False)
    window = chat_turn.NativeWindow(None, goal, packet, (deleted,), (), False)
    raw = dict(kind="answer", citations=[], review=done(prompt))
    for invalid in (
        raw | {"text": ""},
        raw | {"partial": True},
        raw | {"done": True},
        raw | {"action": "write_file"},
        raw | {"review": None},
        raw | {"review": done("伪造")},
        raw | {"review": done("删除")},
        raw | {"review": done(prompt, prompt)},
        raw | {"review": done(prompt, revision=2)},
        raw | {"review": done(prompt) | {"missing": [prompt]}},
        raw | {"review": dict(items=[dict(quote=prompt, status="wait")], missing=[])},
        {k: v for k, v in raw.items() if k != "kind"},
        {k: v for k, v in raw.items() if k != "citations"},
    ):
        assert chat_turn._draft(window, json.dumps(invalid))["answer_error"] == "format"
    assert chat_turn._draft(window, "  ")["answer_error"] == "format"
    sourced = replace(window, packet=dict(source_required=True))
    assert chat_turn._draft(sourced, json.dumps(raw))["answer_error"] == "format"
    duplicate = json.dumps(raw).replace('"status":', '"status":"wait", "status":')
    with pytest.raises(gateway.Failure):
        chat_turn._draft(window, duplicate)


def test_an_unregistered_compound_answer_cannot_certify_itself():
    from study_route.agent.completion import assess

    goal = {"original": ORIGINAL, "compound": True, "answer": "都完成了"}
    assert assess(goal, (), DONE).state == "partial"
    missing = DONE | {"missing": ["整理计划"]}
    assert assess(goal, (), missing).state == "continue"
    assert assess(goal | {"corrected": True}, (), missing).state == "partial"


def done(*quotes, revision=1):
    return {
        "revision": revision,
        "items": [{"quote": q, "status": "done"} for q in quotes],
        "missing": [],
    }


def test_wrong_kind_cannot_hide_named_effect_or_authorize_it(tmp_path):
    from study_route.agent.completion import assess

    target = "删除笔记.md"
    service, _, host = admitted(tmp_path, target + "，再整理计划")
    call(host, "declare_goal", items=[{"quote": target, "kind": "answer", "check": "答复"}, PLAN])
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "已完成"}
    assert assess(goal, (), done(target, PLAN["quote"])).state == "partial"
    # A recognized delivery obligation is not permission to delete.
    rejected = call(host, "write_file", operation="delete", path="笔记.md")
    assert rejected.status == "denied"


def test_same_operation_on_other_target_does_not_count(tmp_path):
    from study_route.agent.completion import assess

    target = "追加到甲.md"
    service, owner, host = admitted(tmp_path, target + "，再整理计划")
    call(host, "declare_goal", items=[APPEND | {"quote": target}, PLAN])
    _, host, fact = append(service, owner, host)
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "已追加并整理"}
    assert fact.data["target"] == "笔记.md"
    assert assess(goal, (fact,), done(target, PLAN["quote"])).state == "partial"


@pytest.mark.parametrize(
    "amendment,expected",
    [
        ("保留追加到笔记.md，取消整理计划", "complete"),
        ("保留追加一行，取消整理计划", "complete"),
        ("保留追加，取消整理", "complete"),
        ("保留追加、取消整理", "complete"),
        ("保留追加到其他.md，取消整理计划", "partial"),
        ("再追加到笔记.md，取消整理计划", "partial"),
        ("追加到笔记.md", "partial"),
    ],
)
def test_amended_task_rechecks_preserved_work_without_repeating(tmp_path, amendment, expected):
    from study_route.agent.completion import assess

    service, owner, host = admitted(tmp_path)
    call(host, "declare_goal", items=[APPEND, PLAN])
    owner, host, fact = append(service, owner, host)
    issue(service, host.pid, host.tid, "amend", text=amendment)
    assert not service.finish(owner, None)
    host = service._gateway(service.claim())
    with closing(service.open_db()) as db:
        goal = host.review_goal(db) | {"answer": "追加记录可核对"}
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1
    review = done(amendment, revision=2)
    assert assess(goal, (fact,), review).state == expected
    assert assess(goal, (), review).state == "partial"
    assert assess(goal, (replace(fact, refs=("effect:other",)),), review).state == "partial"


def file_fact(name, char, offset=0, next_offset=None, version=1):
    catalog = chat_tool_catalog(None, None)
    context = BindContext(TurnView(may_use_files=True), "")
    args = {"file_id": char * 32, "version": version, "offset": offset}
    bound = catalog.bind(catalog.get("read_file"), args, context)
    info = args | dict(kind="file", path=name, text="正文", next_offset=next_offset)
    return catalog.fact(bound, ToolResult("read", information=info))


def test_file_check_requires_every_named_version_from_start_to_finish():
    from study_route.agent.completion import assess

    names = ["甲.md", "乙.md"]
    items = [{"quote": n, "kind": "file_slice", "check": n} for n in names]
    goal = {"original": "读完甲.md、乙.md", "items": items, "answer": "甲乙已读"}
    review = done(*names)
    first = file_fact("甲.md", "a", next_offset=2)
    last = file_fact("甲.md", "a", offset=2)
    other = file_fact("乙.md", "b")
    for facts in (
        (first,),
        (first, last),
        (last, other),
        (first, other),
        (first, file_fact("甲.md", "a", offset=2, version=2), other),
        (first, file_fact("甲.md", "c", offset=2), other),
        (first, replace(last, refs=other.refs), other),
    ):
        assert assess(goal, facts, review).state != "complete"
    assert assess(goal, (first, other, last), review).state == "complete"
    for check in ("甲.md", "无法验证的条件"):
        altered = goal | {"items": [items[0], items[1] | {"check": check}]}
        assert assess(altered, (first, other, last), review).state == "partial"


def test_passage_requires_exact_checked_reference():
    from study_route.agent.completion import assess
    from study_route.tools.catalog import ToolFact

    prompt = "取两段的依据"
    goal = {
        "original": prompt,
        "items": [{"quote": prompt, "kind": "passages", "check": "passage:b"}],
        "answer": "依据",
    }
    fact = ToolFact("passages", "found", ("passage:a",), {"passage_count": 1}, True)
    assert assess(goal, (fact,), done(prompt)).state == "partial"
    found = replace(fact, refs=("passage:b",))
    assert assess(goal, (replace(found, complete=False),), done(prompt)).state != "complete"
    assert assess(goal, (found,), done(prompt)).state == "complete"


def test_nested_filename_cannot_reuse_root_file_coverage():
    from study_route.agent.completion import assess

    names = ("甲.md", "备份/甲.md")
    root, backup = file_fact(names[0], "a"), file_fact(names[1], "b")
    items = [{"quote": n, "kind": "file_slice", "check": n} for n in names]
    goal = {"original": "读完甲.md和备份/甲.md", "items": items, "answer": "两份已读"}
    wrong = goal | {"items": [items[0], items[1] | {"check": names[0]}]}
    assert assess(wrong, (root,), done(*names)).state == "partial"
    assert assess(wrong, (root, backup), done(*names)).state == "partial"
    assert assess(goal, (root,), done(*names)).state == "partial"
    assert assess(goal, (root, backup), done(*names)).state == "complete"


def test_rereading_same_file_from_zero_can_supersede_an_incomplete_preview():
    from study_route.agent.completion import assess

    goal = {
        "original": "读完甲.md",
        "items": [dict(quote="甲.md", kind="file_slice", check="甲.md")],
        "answer": "已读",
    }
    first = file_fact("甲.md", "a", next_offset=2)
    full = file_fact("甲.md", "a")
    assert assess(goal, (first, full), done("甲.md")).state == "complete"
    for other in (file_fact("甲.md", "a", version=2), file_fact("甲.md", "b"), first):
        assert assess(goal, (first, other), done("甲.md")).state != "complete"


@pytest.mark.parametrize(
    "case",
    [
        "unchanged",
        "false_save",
        "changed",
        "other_obligation",
        "other_target",
        "stale_after_review",
        "conflict_after_review",
    ],
)
def test_rejected_card_closes_only_its_unchanged_operation(tmp_path, case, monkeypatch):
    from chat_activity_client import chat_client
    from test_activity_runs import observed, submit
    from test_agent_loop import answer, call, facts, output
    from test_chat_web_sources import spec
    from test_workspace_files import base, item

    from study_route.db import connect

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "原件")
    prompt = {
        "other_obligation": "保存为笔记.md，再保存为计划.md",
        "other_target": "保存为计划.md",
    }.get(case, "保存为笔记.md")
    if case in ("stale_after_review", "conflict_after_review"):
        from study_route.runtime import effects

        publish = gateway.Execution.publish

        def invalidate(self, db, projection, row, result):
            if result.reply:
                assert effects.declined_files(db, self.pid, self.tid, 2, self.ports) is None
                if case == "conflict_after_review":
                    updated = db.execute(
                        """UPDATE runtime_calls SET checkpoint=json_set(
                               checkpoint,'$.receipt',json_object('effect_id','conflict'))
                           WHERE turn_id=? AND json_extract(checkpoint,'$.status')='rejected'""",
                        (self.tid,),
                    )
                    assert updated.rowcount == 1
                else:
                    db.execute(
                        """UPDATE runtime_answers SET answer=json_set(answer,'$.approval_digest','stale')
                           WHERE turn_id=?""",
                        (self.tid,),
                    )
            return publish(self, db, projection, row, result)

        monkeypatch.setattr(gateway.Execution, "publish", invalidate)
    message = "文件已保存。" if case == "false_save" else "已取消保存，原件未变。"
    script = NativeScript(
        [
            call("proposal", "write_file", path="笔记.md", operation="create", content="不应写入"),
            answer(dict(text=message, citations=[], review=done(prompt))),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("decline", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "overwrite"
        if case == "changed":
            seed(tmp_path, pid, "笔记.md", "新版本", version=2, file_id=fid)
        client.post(run + "/tool-response", json=approve(card, "reject")).raise_for_status()
        if case in ("stale_after_review", "conflict_after_review"):
            page = observed(client, run, "failed")
            assert not page["chat_runtime"].get("effects")
            with closing(connect(tmp_path)) as db:
                row = db.execute(
                    "SELECT reason FROM runtime_turns WHERE id=?", (run.rsplit("/", 1)[1],)
                ).fetchone()
                assert row[0] == "scope_changed"
            return
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        assert not page["chat_runtime"].get("effects")
        assert client.get(
            item(pid, fid, 2 if case == "changed" else 1)
        ).raise_for_status().text == ("新版本" if case == "changed" else "原件")
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 0
        reason = db.execute(
            "SELECT reason FROM runtime_turns WHERE id=?", (run.rsplit("/", 1)[1],)
        ).fetchone()[0]
    if case in ("unchanged", "false_save"):
        assert reason is None
        assert text == "按你的选择取消了保存，原件未变。"
    else:
        assert (text == message, reason) == (False, "partial")
    packet = facts(script.requests[-1])
    (decision,) = packet["verified"]
    assert decision == {"kind": "effect", "status": "rejected", "data": {}, "complete": False}
    assert "不应写入" not in str(packet) and fid not in str(packet)


def test_rejected_card_never_substitutes_for_a_write_or_missing_decision():
    from study_route.agent.completion import assess
    from study_route.tools.catalog import ToolFact

    goal = {"original": ORIGINAL, "revision": 1, "answer": "已取消。"}
    rejected = ToolFact("effect", "rejected", ("declined:id",), {}, False)
    for fact in (rejected, replace(rejected, status="denied"), replace(rejected, status="invalid")):
        assert assess(goal, (fact,), done(ORIGINAL)).state == "partial"
    linked = goal | dict(
        declined={"id": [0]},
        required_effects=[dict(operation="append", quote="追加一行", candidates=[])],
    )
    assert assess(linked, (rejected,), done(ORIGINAL)).state == "complete"
    assert assess(linked, (), done(ORIGINAL)).state == "partial"
    assert assess(linked, (rejected, rejected), done(ORIGINAL)).state == "partial"
    for fact in (
        replace(rejected, refs=()),
        replace(rejected, status="denied"),
        replace(rejected, status="applied", complete=True),
        replace(rejected, refs=("declined:other",)),
    ):
        assert assess(linked, (fact,), done(ORIGINAL)).state == "partial"
    assert assess(linked | dict(items=[APPEND]), (rejected,), done("追加一行")).state != "complete"


@pytest.mark.parametrize(
    "quote,proven",
    [
        ("把结果保存为《笔记.md》。", True),
        ("保存为《笔记.md》", True),
        ("笔记.md", True),
        ("附上出处", False),
        ("。", False),
        ("对照甲乙", False),
    ],
)
def test_declared_save_matches_only_the_requested_action(quote, proven):
    from study_route.agent.completion import assess, created_file
    from study_route.runtime.effects import _requirements

    prompt = "对照甲乙，看看有什么差别。附上出处，把结果保存为《笔记.md》。"
    (request,) = _requirements(prompt)
    assert request["quote"] == "把结果保存为《笔记.md》"
    goal, fact = named_effect(prompt, "create")
    goal["required_effects"][0]["quote"] = request["quote"]
    item = dict(quote=quote, kind="effect", check="create")
    goal.update(items=[item], answer="甲乙用法不同。")
    result = assess(goal, (fact,), done(quote))
    if not proven:
        assert result.reason == "effect_unproven"
        assert created_file(goal, (fact,)) is None
        return
    assert result.state == "complete"
    assert created_file(goal, (fact,)) == "笔记.md"
    assert assess(goal, (fact,), None).reason == "review_missing"
    assert assess(goal, (fact,), done(quote) | {"missing": ["附上出处"]}).missing == ("附上出处",)
    for wrong in ({"target": "别的.md"}, {"version": 1}, {"operation": "overwrite"}):
        mismatch = replace(fact, data=fact.data | wrong)
        assert assess(goal, (mismatch,), done(quote)).reason == "effect_unproven"
    wrong_action = goal | {"items": [item | dict(check="append")]}
    assert assess(wrong_action, (fact,), done(quote)).reason == "effect_unproven"


@pytest.mark.parametrize(
    "prompt,fragment",
    [
        ("整理为文件，保存在这里", "整理为文件"),
        ("对照甲乙，把结果保存为《甲,乙.md》。", "把结果保存为"),
    ],
)
def test_declared_save_does_not_split_the_action_on_internal_punctuation(prompt, fragment):
    from study_route.agent.completion import pending_effects
    from study_route.runtime.effects import _requirements

    (request,) = _requirements(prompt)
    request["candidates"] = []
    goal = dict(
        required_effects=[request],
        items=[dict(quote=fragment, kind="effect", check="create")],
    )
    # Recognize the declaration, while keeping the action pending until proven.
    assert pending_effects(goal, ()) == (request,)


def test_independent_answer_review_requires_exact_live_creation():
    from study_route.agent.completion import saved_answer_blocker

    action = "把比较结果保存为《笔记.md》"
    prompt = "比较两种流程。" + action
    goal, fact = named_effect(prompt, "create")
    (request,) = goal["required_effects"]
    request["quote"] = action
    (receipt,) = goal["effects"]
    item = dict(kind="effect", quote=action, check="append")
    goal["items"] = [item]
    draft = dict(
        kind="answer", text="流程顺序不同。", citations=[{"quote": "先登记。"}], review=done(action)
    )
    assert saved_answer_blocker(goal, (fact,), draft) is None
    fragment = "保存为《笔记.md》"
    shorter = goal | {"items": [item | {"quote": fragment}]}
    assert saved_answer_blocker(shorter, (fact,), draft | {"review": done(fragment)}) is None
    for bad in ("保存为", "比较两种流程", "把比较结果保存"):
        other = goal | {"items": [item | {"quote": bad}]}
        assert saved_answer_blocker(other, (fact,), draft | {"review": done(bad)}) == (
            "declaration_mismatch"
        )
    assert saved_answer_blocker(goal, (), draft)
    for mismatch in ({"version": 1}, {"target": "旁注.md"}, {"operation": "overwrite"}):
        wrong = replace(fact, data=fact.data | mismatch)
        assert saved_answer_blocker(goal, (wrong,), draft) == "effect_unproven"
        assert saved_answer_blocker(goal, (wrong,), {}) == "effect_unproven"

    for change in (
        dict(effects=[receipt | {"revision": 2}]),
        dict(effects=[receipt, receipt | {"effect_id": "second"}]),
        dict(items=[item | {"quote": "比较两种流程"}]),
        dict(items=[item, dict(kind="file_slice", quote="笔记.md", check="笔记.md")]),
        dict(required_effects=[request | {"candidates": []}]),
        dict(original_allowed=False),
        dict(current=prompt + "，并发给小李"),
        dict(needs_input=True),
    ):
        assert saved_answer_blocker(goal | change, (fact,), draft), change

    for change in (
        dict(review=done(action) | {"missing": ["比较两种流程"]}),
        dict(review=done(action, revision=2)),
        dict(review=None),
        dict(partial=True),
        dict(citations=[]),
    ):
        assert saved_answer_blocker(goal, (fact,), draft | change), change


@pytest.mark.parametrize(
    "prompt,targets",
    [
        ("请在笔记.md 末尾只加一行“复习”，别重复前面的内容，最后保留换行。", ["笔记.md"]),
        ("向《笔记.md》追加一行“并新建《乙.md》”。", ["笔记.md"]),
        ("新建《甲.md》并新建《乙.md》", ["甲.md", "乙.md"]),
        ("新建《甲.md》和《乙.md》，然后帮我再新建《丙.md》。", ["甲.md", "乙.md", "丙.md"]),
        ("新建《甲.md》和《乙.md》然后再把结果保存为《丙.md》。", ["甲.md", "乙.md", "丙.md"]),
        ("新建《甲.md》和《乙.md》然后再将结果保存为《丙.md》。", ["甲.md", "乙.md", "丙.md"]),
        ("新建《甲.md》和《乙.md》，请勿将结果保存为《丙.md》。", ["甲.md", "乙.md"]),
        ("新建《甲.md》，正文写“将结果保存为《乙.md》”。", ["甲.md"]),
        ("新建《甲.md》和《乙.md》，内容是『例子，然后再新建《丙.md》，谢谢』", ["甲.md", "乙.md"]),
        ("新建《甲.md》和《乙.md》，写入'例子，然后再新建《丙.md》，谢谢'", ["甲.md", "乙.md"]),
        ("新建《甲.md》和《乙.md》，包含`例子，然后再新建《丙.md》，谢谢`", ["甲.md", "乙.md"]),
        ("新建《甲.md》 并且创建《乙.md》", ["甲.md", "乙.md"]),
        ("新建甲.md, 创建乙.md", ["甲.md", "乙.md"]),
        ("新建甲.md、再新建乙.md，内容写“示例”。", ["甲.md", "乙.md"]),
        ("新建《甲、乙.md》，内容写“示例”。", ["甲、乙.md"]),
        ("新建《甲.md》，保存为《乙.md》，并保存为《丙.md》", ["甲.md", "乙.md", "丙.md"]),
        ("新建《甲.md》，内容就写“记录，并新建《乙.md》，谢谢”。", ["甲.md"]),
        ("请新建《甲.md》和《乙.md》，内容都写“总结”。", ["甲.md", "乙.md"]),
        ("新建《甲.md》、《乙.md》以及《丙.md》。", ["甲.md", "乙.md", "丙.md"]),
        ("新建《甲,乙.md》，并创建《答复.md》。", ["甲,乙.md", "答复.md"]),
        ("新建《甲.md》，请勿新建《乙.md》。", ["甲.md"]),
        ("新建《甲和乙.md》，并说明《来源.md》的内容。", ["甲和乙.md"]),
    ],
)
def test_file_obligations_use_only_named_outputs(prompt, targets):
    from study_route.runtime.effects import _requirements

    requests = _requirements(prompt)
    assert [r["target"] for r in requests] == targets
    assert all(r["quote"] in prompt and r["target"] in r["quote"] for r in requests)


def test_delivery_preamble_does_not_bypass_preview():
    from study_route.runtime.effects import Change, _instruction, _requirements

    change = Change(area="file", operation="create", target="记录.md", content="记录")
    request = "将结果保存为《记录.md》。"
    assert [item["target"] for item in _requirements(request)] == [change.target]
    assert _instruction(request, change) is None
    assert _instruction(request.replace("将", "把"), change) is not None


def test_quoted_output_name_is_not_an_indirect_instruction_or_an_approval():
    from study_route.runtime.effects import Change, _instruction, _requirements

    prompt = "保存为《摘录.md》"
    change = Change(area="file", operation="create", target="摘录.md", content="正文")
    assert [item["target"] for item in _requirements(prompt)] == ["摘录.md"]
    assert _instruction(prompt, change) is None
    for indirect in (
        "不要" + prompt,
        "示例“" + prompt + "”",
        "他说过" + prompt,
        "保存为《引用原文》",
    ):
        assert _requirements(indirect) == []
