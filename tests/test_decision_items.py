"""Native recovery over real, disposable task ledgers and synthetic tool receipts."""

import json
from dataclasses import replace

import pytest
from test_task_inputs import admitted
from test_tool_sequence import fixture_tool

from study_route.activities import task_inputs
from study_route.agent.loop import _Run
from study_route.runtime import effects, interactions, ledger, store, task_commands
from study_route.runtime.contracts import Conflict
from study_route.runtime.gateway import Failure
from study_route.tools import BoundTool, ToolCatalog

HEADER = dict(tool_protocol=4, goal_revision=1, source_required=False)
ANSWER = HEADER | {"draft": {"text": "done", "citations": []}}


def child(n, channel="read", *, slot=None, tool=None, state="completed", **args):
    args = args or {"key": str(n)}
    bound = BoundTool(
        tool or "fixture_" + channel, "1.0.0", channel, slot or f"{channel}.{n + 1}", args, args
    )
    return dict(
        ordinal=n,
        native_id=f"call-{n}",
        state=state,
        binding_digest=bound.digest(),
        **bound.plan_fields(),
    )


def pending(n):
    return dict(ordinal=n, native_id=f"call-{n}", state="pending")


def record(db, tid, step, value, state="completed"):
    db.execute(
        """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts,checkpoint)
           VALUES(?,?,?,1,1,?)""",
        (tid, step, state, json.dumps(value) if value is not None else None),
    )


@pytest.fixture
def task(tmp_path):
    service, _, docs, tid, task_id = admitted(tmp_path)
    ex = service._gateway(service.claim())
    return ex, tid, task_id, docs


def test_group_history(task):
    ex, tid, task_id, _ = task
    plan = HEADER | {"items": [child(i) for i in range(3)]}
    with ex.write() as db:
        record(db, tid, "plan.0", plan)
        for i in range(1, 4):
            record(db, tid, f"read.{i}", {"information": {"page": i}, "refs": []})
        record(db, tid, "answer.1", ANSWER)
        record(db, tid, "search.seed", [])
        history = ex.native_history(db, task_id)
        assert [row["step"] for row in history] == ["plan.0", "answer.1"]
        assert [json.loads(c["result"])["information"]["page"] for c in history[0]["children"]] == [
            1,
            2,
            3,
        ]
        assert not history[1]["children"]
        from study_route.runtime.decision_items import by_slot, items

        assert [i["slot"] for i in items(plan)] == ["read.1", "read.2", "read.3"]
        assert by_slot(db, tid, "read.2")[:2] == ("plan.0", 1)
        assert by_slot(db, tid, "search.seed") is None
        old = HEADER | {k: v for k, v in child(0).items() if k not in ("ordinal", "state")}
        assert items(old) == (old,) and items(ANSWER) == ()


@pytest.mark.parametrize(
    "damage", ["order", "digest", "orphan", "duplicate", "id", "later", "waiting", "lost"]
)
def test_bad_group_link(task, damage):
    ex, tid, task_id, _ = task
    children = [child(n) for n in range(2)]
    with ex.write() as db:
        record(db, tid, "read.1", {"refs": []})
        if damage != "lost":
            record(db, tid, "read.2", {"refs": []})
        if damage == "order":
            children.reverse()
        elif damage == "digest":
            children[1]["arguments"]["key"] = "changed"
        elif damage == "orphan":
            record(db, tid, "read.3", {"refs": []})
        elif damage == "duplicate":
            children[1] = child(1, slot="read.1")
        elif damage == "id":
            children[1]["native_id"] = children[0]["native_id"]
        elif damage == "waiting":
            children.extend(
                [
                    child(2, "write", slot="write.1", state="waiting"),
                    child(3, "write", slot="write.2", state="waiting"),
                ]
            )
            for step in ("write.1", "write.2"):
                record(db, tid, step, None, "prepared")
        record(db, tid, "plan.0", HEADER | {"items": children})
        if damage == "later":
            record(db, tid, "plan.1", HEADER | {"native_id": "call-0", "blocked": "duplicate_read"})
        with pytest.raises(Failure, match="model_output_invalid|external_result_unknown"):
            ex.native_history(db, task_id)


def test_bind_in_order_inside_current_lease(task):
    ex, tid, _, _ = task
    issue = {"stage": "bind", "reason": "invalid_arguments", "used": 0}
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": [pending(0), pending(1)], "issue": issue})
    first, second = child(0, state="bound"), child(1, state="bound")
    with pytest.raises(Failure):
        ex.bind_item("plan.0", 1, second)
    ex.bind_item("plan.0", 0, first)
    ex.bind_item("plan.0", 0, first)
    with pytest.raises(Failure):
        ex.bind_item("plan.0", 0, child(0, state="bound", key="changed"))
    with pytest.raises(Failure):
        ex.bind_item("plan.0", 1, second)
    with ex.write() as db:
        record(db, tid, "read.1", {"refs": []})
    ex.bind_item("plan.0", 1, second)
    saved = ex.checkpoint("plan.0")
    assert saved["issue"] == issue
    assert [i["binding_digest"] for i in saved["items"]] == [
        first["binding_digest"],
        second["binding_digest"],
    ]
    with ex.write() as db:
        db.execute("UPDATE agent_tasks SET goal_revision=2 WHERE current_turn_id=?", (tid,))
    with pytest.raises((Failure, Conflict)):
        ex.bind_item("plan.0", 1, second)
    ex.generation += 1
    with pytest.raises(Conflict):
        ex.bind_item("plan.0", 1, second)


def test_discard_second_write_only(task):
    ex, tid, task_id, _ = task
    first = child(0, "write", content="applied")
    second = child(1, "write", content="private", state="waiting")
    original_receipt = {"status": "applied", "receipt": {"effect_id": "e0"}}
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": [first, second, pending(2)]})
        record(db, tid, "write.1", original_receipt)
        record(db, tid, "write.2", None, "prepared")
        for i, item in enumerate([first, second]):
            db.execute(
                """INSERT INTO runtime_effects(turn_id,step,effect_id,tool,version,binding,kind,draft)
                   VALUES(?,?,?,?,?,?,'preview',?)""",
                (
                    tid,
                    item["slot"],
                    f"e{i}",
                    item["tool"],
                    item["tool_version"],
                    item["binding_digest"],
                    json.dumps({"target": f"{i}.md", **item["arguments"]}),
                ),
            )
        db.execute(
            "INSERT INTO runtime_waits VALUES(?, 'write.2','w',?,NULL)",
            (tid, json.dumps({"preview": "private"})),
        )
        (row,) = ex.native_history(db, task_id)
        assert [(c["action_state"], c["effect_id"]) for c in row["children"]] == [
            ("completed", "e0"),
            ("prepared", "e1"),
            (None, None),
        ]
        db.execute(
            "UPDATE runtime_calls SET state='completed',checkpoint=? WHERE step='write.2'",
            (json.dumps({"status": "rejected", "receipt": {}}),),
        )
        effects.discard(db, tid, "write.2")
        effects.discard(db, tid, "write.2")
        first_receipt = json.loads(ledger.call(db, tid, "write.1")["checkpoint"])
        saved = json.loads(ledger.call(db, tid, "plan.0")["checkpoint"])
        assert saved["items"][0] == first and saved["items"][2] == pending(2)
        second = saved["items"][1]
        assert first_receipt == original_receipt and second["arguments"] == {
            "$discarded": second["binding_digest"]
        }
        assert (
            "private"
            not in db.execute("SELECT draft FROM runtime_effects WHERE effect_id='e1'").fetchone()[
                0
            ]
        )
        assert (
            "preview"
            not in db.execute("SELECT card FROM runtime_waits WHERE wait_id='w'").fetchone()[0]
        )
        assert (
            ex.native_history(db, task_id)[0]["children"][1]["binding"] == second["binding_digest"]
        )


def test_two_plan_updates_only_use_following_receipts(task):
    ex, tid, _, _ = task
    steps = ["列出文件", "回答"]
    entries = [
        child(0, "interaction", tool="update_plan", steps=["列出文件"]),
        child(1, slot="read.1"),
        child(2, "interaction", slot="interaction.2", tool="update_plan", steps=steps),
    ]
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": entries})
        record(db, tid, "read.1", {"refs": [], "information": {"kind": "file_list"}})
        for index, item in enumerate(entries[::2], start=1):
            revision = interactions.plan_revision(db, tid, item["slot"])
            for _ in range(2):
                assert (
                    interactions.set_plan(db, tid, revision=revision, **item["arguments"]) == index
                )
        snapshot = store.snapshot(store.load(db, ex.pid, tid))
        progress = interactions.progress(db, snapshot)
        assert progress.revision == 2
        assert [step.status for step in progress.steps] == ["pending", "pending"]
        record(
            db,
            tid,
            "plan.1",
            HEADER | {"items": [child(0, slot="read.2") | {"native_id": "later"}]},
        )
        record(db, tid, "read.2", {"refs": [], "information": {"kind": "file_list"}})
        assert interactions.progress(db, snapshot).steps[0].status == "completed"


def test_each_passage_needs_its_own_version_and_live_window(task):
    ex, tid, _, docs = task
    editions = {d.material_id: d.version for d in docs.values()}
    with ex.write() as db:
        task_inputs.record(db, tid, "plan.0", (), ())
        record(db, tid, "plan.0", HEADER | {"items": [child(i) for i in range(3)]})
        for i, (label, doc) in enumerate(docs.items(), start=1):
            ref = {"passage_id": label, "material_id": doc.material_id, "version": doc.version}
            record(db, tid, f"read.{i}", {"refs": [ref]})
        task_row = task_commands.current(db, tid)
        editions[docs["B"].material_id] = "replaced"
        assert task_inputs.reusable_passages(db, task_row, editions) == {"A", "C"}
        db.execute("DELETE FROM agent_task_inputs WHERE turn_id=?", (tid,))
        assert not task_inputs.reusable_passages(db, task_row, editions)


@pytest.mark.parametrize("missing", [False, True])
def test_restore_counts_decisions_not_actions(task, missing):
    from study_route.runtime.contracts import StepInput

    ex, tid, task_id, _ = task
    starts = []
    ex.ports = replace(ex.ports, tool_catalog=ToolCatalog((fixture_tool("read", starts),)))
    run = _Run(ex, StepInput("test", None), {"source": None, "source_required": False})
    run.revision, run.compound = 1, False
    with ex.write() as db:
        task_inputs.record(db, tid, "plan.0", (), ())
        record(db, tid, "plan.0", HEADER | {"items": [child(i, state="bound") for i in range(3)]})
        for i in range(1, 3 if missing else 4):
            record(db, tid, f"read.{i}", {"information": {"page": i}, "refs": []})
        history = ex.native_history(db, task_id)
        recovery = task_inputs.recover(db, task_id)
    if missing:
        with pytest.raises(Failure, match="external_result_unknown"):
            run._restore(history, recovery)
    else:
        assert run._restore(history, recovery) is None
        assert run.number == 1
        assert run.seen == {"call-0", "call-1", "call-2"}
        assert [r.fact.data["page"] for r in run.results] == [1, 2, 3]
        assert {r.node for r in run.results} == {task_inputs.key(tid, "plan.0")}
    assert starts == []


@pytest.mark.parametrize(
    "invalid",
    [
        [],
        [None],
        [pending(0) | {"state": "unknown"}],
        [pending(1)],
        [pending(0) | {"native_id": " "}],
        [pending(0) | {"slot": "write.1"}],
        [pending(0) | {"state": "completed"}],
        [child(0) | {"state": "blocked"}],
    ],
)
def test_no_corrupt_group_may_be_accepted_as_answer(task, invalid):
    ex, tid, task_id, _ = task
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": invalid})
        with pytest.raises(Failure, match="model_output_invalid"):
            ex.native_history(db, task_id)


def test_restore_closes_unbound_tail_before_a_new_decision(task):
    from study_route.runtime.contracts import StepInput

    ex, tid, task_id, _ = task
    run = _Run(ex, StepInput("test", None), {"source": None, "source_required": False})
    run.revision, run.compound = 1, False
    with ex.write() as db:
        task_inputs.record(db, tid, "plan.0", (), ())
        record(db, tid, "plan.0", HEADER | {"items": [pending(0), pending(1)]})
        history = ex.native_history(db, task_id)
        recovery = task_inputs.recover(db, task_id)
    assert run._restore(history, recovery) is None
    assert run.seen == {"call-0", "call-1"}
    with ex.write() as db:
        record(db, tid, "answer.1", ANSWER)
        decision, _ = ex.native_history(db, task_id)
        assert [c["state"] for c in decision["children"]] == ["skipped", "skipped"]
        assert ledger.action_slots(db, tid) == []


def test_inactive_window_cannot_share_a_slot_with_live_window(task):
    ex, tid, _, docs = task
    doc = docs["A"]
    with ex.write() as db:
        entries = [{"items": [child(0)]}, {"items": [child(0) | {"native_id": "second"}]}]
        for n, entry in enumerate(entries):
            record(db, tid, f"plan.{n}", HEADER | entry)
        task_inputs.record(db, tid, "plan.1", (), ())
        ref = {"passage_id": "forged", "material_id": doc.material_id, "version": doc.version}
        record(db, tid, "read.1", {"refs": [ref]})
        task_row = task_commands.current(db, tid)
        with pytest.raises(Failure, match="model_output_invalid"):
            task_inputs.reusable_passages(db, task_row, {doc.material_id: doc.version})


def test_lost_last_attempt_never_becomes_a_new_binding(task):
    ex, tid, _, _ = task
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": [pending(0)]})
        db.execute(
            """INSERT INTO runtime_call_attempts(turn_id,step,attempt,state,max_tokens)
                      VALUES(?, 'read.1', 1, 'settled', 0)""",
            (tid,),
        )
    with pytest.raises(Failure, match="external_result_unknown"):
        ex.bind_item("plan.0", 0, child(0, state="bound"))
    assert ex.checkpoint("plan.0")["items"] == [pending(0)]


def test_binding_cannot_adopt_an_existing_orphan(task):
    ex, tid, _, _ = task
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": [pending(0)]})
        record(db, tid, "read.1", {"refs": []})
    with pytest.raises(Failure, match="model_output_invalid"):
        ex.bind_item("plan.0", 0, child(0, state="bound"))
    assert ex.checkpoint("plan.0")["items"] == [pending(0)]


def test_completed_blocked_and_skipped_share_one_decision(task):
    ex, tid, task_id, _ = task
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": [pending(i) for i in range(3)]})
    first = child(0, state="bound")
    ex.bind_item("plan.0", 0, first)
    with pytest.raises(Failure):
        ex.bind_item("plan.0", 0, first | {"state": "completed"})
    with ex.write() as db:
        record(db, tid, "read.1", {"refs": []})
    ex.bind_item("plan.0", 0, first | {"state": "completed"})
    ex.bind_item("plan.0", 0, first)
    ex.bind_item("plan.0", 1, pending(1) | {"state": "blocked", "blocked": "invalid_arguments"})
    ex.bind_item("plan.0", 2, pending(2) | {"state": "skipped"})
    with ex.write() as db:
        children = ex.native_history(db, task_id)[0]["children"]
        assert [c["state"] for c in children] == ["completed", "blocked", "skipped"]
        assert [c["action_state"] for c in children] == ["completed", None, None]
        assert [c["step"] for c in ledger.action_slots(db, tid)] == ["read.1"]


@pytest.mark.parametrize("state", ["impossible", "failed", "canceled"])
def test_unsettled_first_item_rolls_back_second_binding(task, state):
    ex, tid, _, _ = task
    before = HEADER | {"items": [child(0, state="bound"), pending(1)]}
    with ex.write() as db:
        record(db, tid, "plan.0", before)
        record(db, tid, "read.1", None, state)
    with pytest.raises(Failure, match="model_output_invalid|external_result_unknown"):
        ex.bind_item("plan.0", 1, child(1, state="bound"))
    assert ex.checkpoint("plan.0") == before
    assert ex.call_state("read.2") is None


@pytest.mark.parametrize("step", ["plan.0", "answer.0"])
def test_lost_completed_decision_is_not_deliberate_invalidation(task, step):
    ex, tid, task_id, _ = task
    with ex.write() as db:
        record(db, tid, step, None)
        with pytest.raises(Failure, match="model_output_invalid"):
            ex.native_history(db, task_id)


def test_authorization_loss_does_not_make_a_corrupt_decision(task):
    ex, tid, task_id, _ = task
    allowed = True

    def reply(_, before_send, on_usage, **kwargs):
        nonlocal allowed
        before_send()
        on_usage({"total_tokens": 14})
        allowed = False
        return ANSWER

    with pytest.raises(Failure, match="stage_scope_changed"):
        ex.model("plan.0", reply, authorized=lambda db: allowed)
    with ex.write() as db:
        (row,) = ex.native_history(db, task_id)
        assert row["state"] == "completed" and row["checkpoint"] is None
        assert row["children"] == [] and row["invalidated"]
        assert json.loads(ledger.call(db, tid, "plan.0")["usage"]) == {"total_tokens": 14}


@pytest.mark.parametrize(
    "malformed",
    [
        dict(state="blocked", blocked="duplicate_plan"),
        dict(state="blocked", blocked="duplicate_plan", tool=" "),
        dict(state="blocked", blocked="duplicate_plan", tool=["update_plan"]),
        dict(state="blocked", blocked=[]),
        dict(state="skipped", blocked="duplicate_plan"),
        dict(
            state="blocked",
            blocked="invalid_arguments",
            tool="read_material_page",
            page_target="a" * 64,
        ),
        dict(
            state="blocked",
            blocked="invalid_arguments",
            tool="read_material_page",
            correction_key="a" * 64,
            missing=[],
            page_target="not a digest",
        ),
        dict(
            state="blocked",
            blocked="invalid_arguments",
            tool="read_file",
            correction_key="a" * 64,
            missing=[],
            page_target="b" * 64,
        ),
    ],
)
def test_bad_blocked_shape_rolls_back_binding(task, malformed):
    ex, tid, _, _ = task
    with ex.write() as db:
        record(db, tid, "plan.0", HEADER | {"items": [pending(0)]})
    with pytest.raises(Failure, match="model_output_invalid"):
        ex.bind_item("plan.0", 0, pending(0) | malformed)
    assert ex.checkpoint("plan.0")["items"] == [pending(0)]


@pytest.mark.parametrize("state", ["pending", "skipped", "blocked", "legacy"])
def test_corrupt_blocked_feedback_never_reaches_restore(task, state):
    from study_route.runtime.contracts import StepInput

    ex, tid, task_id, _ = task
    run = _Run(ex, StepInput("test", None), {"source": None, "source_required": False})
    run.revision, run.compound = 1, False
    data = {"native_id": "call-0", "blocked": "duplicate_plan"}
    plan = data if state == "legacy" else {"items": [data | {"ordinal": 0, "state": state}]}
    with ex.write() as db:
        task_inputs.record(db, tid, "plan.0", (), ())
        record(db, tid, "plan.0", HEADER | plan)
        recovery = task_inputs.recover(db, task_id)
    with pytest.raises(Failure, match="model_output_invalid"):
        with ex.write() as db:
            history = ex.native_history(db, task_id)
        run._restore(history, recovery)
    assert run.corrections == set() and run.paused_plans == set()


def test_repeated_migration_does_not_bless_an_old_null_checkpoint():
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("""CREATE TABLE runtime_calls(
            turn_id TEXT NOT NULL, step TEXT NOT NULL, state TEXT NOT NULL,
            generation INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            max_tokens INTEGER NOT NULL DEFAULT 0, usage TEXT NOT NULL DEFAULT '{}',
            checkpoint TEXT, PRIMARY KEY(turn_id,step))""")
        insert = (
            "INSERT INTO runtime_calls(turn_id,step,state,generation) VALUES('t',?,'completed',1)"
        )
        db.execute(insert, ("plan.0",))
        ledger.migrate(db)
        ledger.migrate(db)
        db.execute(insert, ("answer.1",))
        assert "invalidated" in {r[1] for r in db.execute("PRAGMA table_info(runtime_calls)")}
        assert db.execute(
            "SELECT step, checkpoint, invalidated FROM runtime_calls ORDER BY rowid"
        ).fetchall() == [("plan.0", None, 0), ("answer.1", None, 0)]


@pytest.mark.parametrize("external", [False, True])
def test_interrupted_dispatch_marks_invalidation_without_replay(task, external):
    ex, tid, task_id, _ = task
    starts = []

    def interrupted(*args, **kwargs):
        if not external:
            kwargs["before_send"]()
            kwargs["on_usage"]({"total_tokens": 14})
        starts.append(True)
        with ex.write() as db:
            db.execute("UPDATE agent_tasks SET pause_reason='user' WHERE id=?", (task_id,))
        return {"text": "obsolete"}

    if external:
        with ex.write() as db:
            first = child(0, "external", state="bound")
            record(db, tid, "plan.0", HEADER | {"items": [first, pending(1)]})
        with pytest.raises(Conflict):
            ex.external("external.1", authorized=lambda db: True, invoke=interrupted)
    else:
        with pytest.raises(Conflict):
            ex.model("plan.0", interrupted)
    with ex.write() as db:
        db.execute("UPDATE agent_tasks SET pause_reason=NULL WHERE id=?", (task_id,))
        (row,) = ex.native_history(db, task_id)
        if external:
            assert row["children"][0]["action_invalidated"]
            assert row["children"][0]["result"] is None
        else:
            assert row["invalidated"] and row["checkpoint"] is None
    if external:
        with pytest.raises(Failure):
            ex.bind_item("plan.0", 1, child(1, slot="read.1", state="bound"))
    assert starts == [True]


def test_completion_repair_marker():
    from study_route.runtime import decision_items

    marker = HEADER | dict(answer_error="completion", window_digest="a" * 64)
    assert decision_items.items(marker) == ()
    for damage in (
        dict(draft={}),
        dict(native_id="again"),
        dict(items=[pending(0)]),
        dict(proposal_error="completion"),
        dict(answer_error="unknown"),
        dict(window_digest="G" * 64),
        dict(window_digest="bad"),
    ):
        with pytest.raises(Failure, match="model_output_invalid"):
            decision_items.items(marker | damage)
    with pytest.raises(Failure, match="model_output_invalid"):
        decision_items.items(HEADER | dict(proposal_error="completion"))


def test_goal_binding_feedback_only_accepts_closed_codes():
    from study_route.runtime import decision_items

    blocked = pending(0) | dict(
        state="blocked",
        tool="declare_goal",
        blocked="invalid_arguments",
        correction_key="0" * 64,
        missing=[],
        goal_issue="quote",
    )
    assert decision_items.items(HEADER | {"items": [blocked]}) == (blocked,)
    for patch in (
        {"goal_issue": "不可信文本"},
        {"goal_issue": ["quote"]},
        {"tool": "read_file"},
        {"blocked": "duplicate_read"},
    ):
        with pytest.raises(Failure):
            decision_items.items(HEADER | {"items": [blocked | patch]})
