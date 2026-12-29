"""Recovery of fitted input windows in isolated, admitted chat tasks."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from test_library_revocation import setup_library
from test_task_budget import successor
from test_task_queue import submit, worker
from test_workspace_files import seed

from study_route.activities import (
    chat_context,
    chat_web,
    memory,
    organizer,
    task_inputs,
    tool_scope,
)
from study_route.db import connect
from study_route.materials.editions import put
from study_route.runtime import effects
from study_route.runtime.contracts import Conflict, Submission
from study_route.runtime.gateway import Failure
from study_route.tools import ToolCatalog, web_tools
from study_route.workspace_files import store as file_store
from study_route.workspace_files import writes


def admitted(root, *, files=False, preferences=False, web=False):
    pid, lid, _ = setup_library(root)
    if files:
        seed(root, pid, file_id="a" * 32)
    service = worker(root, pid)
    ports = service.capabilities["chat"].ports
    if web:
        # This task mixes a selected library with a public snapshot. A
        # summary-only host cannot admit that grant. Never use the network.
        def offline(_):
            pytest.fail("snapshot recovery must not contact the web")

        ports = replace(
            ports,
            web_accepting=True,
            web_provider=offline,
            tool_catalog=ToolCatalog(web_tools.definitions(reader=offline)),
        )
    service.projection.chat_gateway = ports
    service.capabilities["chat"] = replace(
        service.capabilities["chat"],
        ports=ports,
        guard=lambda db, pid, tid: chat_context.checked_library_scope(db, pid, tid, "send"),
    )
    with service._write() as db:
        tool_scope.observe(db, ports)
        tool_scope.confirm(db, pid, ports, True, tool_scope.status(db, pid, ports)["revision"])
        if web:
            db.execute("UPDATE chat_web_settings SET enabled=1,public=1")
            service.projection.web_route = ports.web_route
        if preferences:
            memory.create(db, pid, organizer.Memory(text="先用表格", source="本人", enabled=True))
        docs = {k: put(db, root, lid, k + ".txt", (k + " original").encode()) for k in "ABC"}
    tid = service.admit(
        pid,
        Submission(
            capability="chat",
            prompt="保存为 M.md",
            session_id="one",
            submission_id="test",
            materials_requested=True,
        ),
    ).turn_id
    with closing(connect(root)) as db:
        task_id = db.execute(
            "SELECT task_id FROM agent_task_turns WHERE turn_id=?", (tid,)
        ).fetchone()[0]
    return service, lid, docs, tid, task_id


def test_only_changed_descendants(tmp_path):
    service, lid, docs, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        for step, doc in docs.items():
            passage = db.execute(
                "SELECT id,text FROM material_passages WHERE material_id=?", (doc.material_id,)
            ).fetchone()
            packet = {"passages": [dict(passage)], "selected_materials": 4}
            tool_scope.remember_inputs(db, tid, step, tool_scope.packet_refs(db, tid, packet))
        tool_scope.remember_inputs(db, tid, "M", (), parents=("A", "B", "C"))
        assert not task_inputs.recover(db, task_id).redo
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "C.txt", b"C replaced")
        plan = task_inputs.recover(db, task_id)
        assert plan.redo == {task_inputs.key(tid, step) for step in ("C", "M")}
        assert plan.reused == {task_inputs.key(tid, step) for step in ("A", "B")}


def test_gap_or_revocation(tmp_path):
    from study_route.source_library import selection

    service, lid, docs, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        for step in "ABC":
            task_inputs.record(db, tid, step, ("material:" + docs[step].material_id,), ())
        task_inputs.record(db, tid, "M", (), ("A", "B", "C"))
        db.execute("DELETE FROM agent_task_inputs WHERE turn_id=? AND step='C'", (tid,))
    with closing(connect(tmp_path)) as db, db:
        plan = task_inputs.recover(db, task_id)
        assert plan.restart_at == task_inputs.key(tid, "B")
        assert plan.redo == {task_inputs.key(tid, s) for s in ("C", "M")}
        scope = tool_scope.stored_scope(db, tid)
        selection.set_selection(db, scope.pid, "one", "none", [])
        assert not task_inputs.recover(db, task_id).reused
        with pytest.raises(Failure, match="scope_changed"):
            tool_scope.dependencies(db, tid)
        selection.set_selection(db, scope.pid, "one", "selected", [lid])
        assert not task_inputs.recover(db, task_id).reused


def test_same_step_names_do_not_cross_task_or_turn(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path)
    second = submit(service, tool_pid(service, tid), "other", "two")
    with service._write() as db:
        task_inputs.record(db, tid, "A", ("source:1",), ())
        task_inputs.record(db, second, "A", ("source:1",), ())
        with pytest.raises(Conflict):
            task_inputs.record(db, tid, "B", (), (task_inputs.key(second, "A"),))
        successor(db, tid, task_id, "next")
        task_inputs.record(db, "next", "A", ("source:2",), ())
        task_inputs.record(db, "next", "M", (), (task_inputs.key(tid, "A"),))
        assert task_inputs.invalidated(db, task_id, {"source:1"}) == {
            task_inputs.key(tid, "A"),
            task_inputs.key("next", "M"),
        }
        db.execute(
            "UPDATE agent_task_inputs SET parents=? WHERE step='M'",
            (json.dumps([task_inputs.key("next", "M")]),),
        )
        assert task_inputs.invalidated(db, task_id, set()) == {task_inputs.key("next", "M")}


def tool_pid(service, tid):
    with closing(service.open_db()) as db:
        return tool_scope.stored_scope(db, tid).pid


def test_fit_directory_binds_only_displayed_entries(tmp_path):
    from study_route.tools.library_tools import fit_directory

    service, lid, docs, tid, task_id = admitted(tmp_path)
    entries = [
        {"name": step * 100, "id": doc.material_id, "version": doc.version}
        for step, doc in docs.items()
    ]
    item = {
        "tool": "kb_files",
        "slot": "read.1",
        "status": "ok",
        "refs": [],
        "data": {"files": entries, "offset": 0, "name": "", "total": 3},
    }
    fitted = fit_directory(item, 500)
    assert fitted["data"]["files"] == entries[:1]
    with service._write() as db:
        packet = {"passages": [], "tool_results": [fitted]}
        refs = tool_scope.packet_refs(db, tid, packet)
        tool_scope.remember_inputs(db, tid, "catalog", refs)
        assert not any("A" * 100 in ref or docs["B"].material_id in ref for ref in refs)
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "B.txt", b"invisible change")
        assert not task_inputs.recover(db, task_id).redo
        put(db, tmp_path, lid, "A.txt", b"displayed change")
        assert task_inputs.recover(db, task_id).redo == {task_inputs.key(tid, "catalog")}


def test_applied_and_pending_writes_are_never_recomputation_steps(tmp_path):
    service, lid, docs, tid, task_id = admitted(tmp_path)
    claim = service.claim()
    with service._write() as db:
        scope = tool_scope.stored_scope(db, tid)
        ref = "material:" + docs["C"].material_id
        tool_scope.remember_inputs(db, tid, "summary", (ref,))
        change = writes.draft(
            db, scope, {"operation": "create", "path": "M.md", "content": "draft", "citations": []}
        ).model_copy(update={"refs": tool_scope.dependencies(db, tid)})
        decision = effects.propose(db, scope, change)
        assert decision.kind == "apply"
        draft = decision.change
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation)
        VALUES(?,'write.1','prepared',?)""",
            (tid, claim.generation),
        )
        db.execute(
            """INSERT INTO runtime_effects(turn_id,step,effect_id,tool,version,binding,kind,draft,grant_digest)
        VALUES(?,'write.1',?,'write_file','1','{}','apply',?,?)""",
            (tid, draft.effect_id, draft.model_dump_json(), draft.approval_digest()),
        )
        assert task_inputs.recover(db, task_id).pending == {draft.effect_id}
        writes.prepare(db, scope, draft)
        effects.commit_once(db, draft.effect_id, lambda: writes.apply(db, scope, draft))
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "C.txt", b"revision")
        plan = task_inputs.recover(db, task_id)
        assert plan.applied == {draft.effect_id}
        assert plan.needs_revision == {draft.effect_id}
        assert plan.redo == {task_inputs.key(tid, "summary")}
        assert not plan.pending
        updated = change.model_copy(
            update={
                "operation": "overwrite",
                "expected_version": draft.effect_id + ":1",
                "content": "new",
                "diff": "-draft\n+new",
            }
        )
        revision = effects.propose(db, scope, updated)
        assert revision.kind == "confirm"
        assert revision.change.effect_id != draft.effect_id
        assert effects.propose(db, scope, updated.model_copy(update={"diff": None})).kind == "deny"
        successor(db, tid, task_id, "next")
        assert effects.propose(db, replace(scope, tid="next"), change).kind != "apply"
        assert len(effects.receipts(db, tid)) == 1


def test_unresolved_action_halts_before_recovery(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation)
           VALUES(?,'write.1','unknown',0)""",
            (tid,),
        )
        with pytest.raises(Failure, match="external_result_unknown"):
            task_inputs.recover(db, task_id)


def test_revoked_step_cannot_be_replayed_into_dispatch(tmp_path):
    service, lid, docs, tid, task_id = admitted(tmp_path)
    claim = service.claim()
    execution = service._gateway(claim)
    outgoing = []
    attempted = []

    def stage(_, *, before_send, on_usage, **kw):
        def record(db):
            attempted.append(True)
            tool_scope.remember_inputs(db, tid, "next", (), parents=("old",))

        before_send(record=record)
        outgoing.append("private33.txt")
        on_usage({"prompt_tokens": 5, "completion_tokens": 1})
        return {"text": "original"}

    with service._write() as db:
        task_inputs.record(db, tid, "old", ("material:" + docs["C"].material_id,), ())
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "C.txt", b"newest")
    with pytest.raises(Failure, match="scope_changed"):
        execution.model("next", stage)
    assert attempted and outgoing == []
    with closing(connect(tmp_path)) as db:
        assert task_inputs.recover(db, task_id).redo == {task_inputs.key(tid, "old")}


def test_changed_file_in_other_session_and_disabled_memory(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path, files=True, preferences=True)
    fid = "a" * 32
    with service._write() as db:
        scope = tool_scope.stored_scope(db, tid)
        file = {
            "tool": "read_file",
            "slot": "read.1",
            "status": "ok",
            "refs": [],
            "data": {"kind": "file", "file_id": fid, "version": 1, "offset": 0, "text": "第一段"},
        }
        (pref,) = memory.effective(db, scope, "format")
        for name, packet in (
            ("file", {"tool_results": [file]}),
            ("pref", {"memories": [pref.model_dump()]}),
        ):
            refs = tool_scope.packet_refs(db, tid, {"passages": [], **packet})
            tool_scope.remember_inputs(db, tid, name, refs)
        tool_scope.remember_inputs(db, tid, "both", (), parents=("file", "pref"))
        assert not task_inputs.recover(db, task_id).redo
        memory.edit(db, scope.pid, pref.memory_id, memory.Edit(version=pref.version, enabled=False))
        assert task_inputs.recover(db, task_id).reused == {task_inputs.key(tid, "file")}
    seed(tmp_path, scope.pid, file_id=fid, version=2, text="external")
    with closing(connect(tmp_path)) as db:
        assert not task_inputs.recover(db, task_id).reused


def test_web_snapshot_replacement_does_not_rebind_an_id(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path, web=True)
    hit = {"title": "Result", "text": "secret text", "url": "https://example.org/"}
    found = chat_web.lookup(lambda _: [hit], "q")
    with service._write() as db:
        grant = db.execute(
            "SELECT json_extract(context,'$.web.mode') FROM runtime_chat_context WHERE turn_id=?",
            (tid,),
        ).fetchone()[0]
        assert grant == "public"
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,checkpoint)
        VALUES(?,?,'completed',1,?)""",
            (tid, chat_web.STEP, json.dumps(found)),
        )
        packet = {"passages": [], "web_evidence": [chat_web.model_hit(found["hits"][0])]}
        refs = tool_scope.packet_refs(db, tid, packet)
        assert "secret" not in str(refs)
        tool_scope.remember_inputs(db, tid, "web", refs)
        assert not task_inputs.recover(db, task_id).redo
        db.execute(
            """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.hits[0].text','changed')
          WHERE turn_id=?""",
            (tid,),
        )
        assert not task_inputs.recover(db, task_id).reused
        with pytest.raises(Failure, match="scope_changed"):
            tool_scope.packet_refs(db, tid, packet)


def test_missing_both_records_is_not_a_clean_restart(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path)
    claim = service.claim()

    def invoke(_, *, before_send, on_usage, **kw):
        before_send(record=lambda db: tool_scope.remember_inputs(db, tid, "decide.1", ()))
        on_usage({"prompt_tokens": 1, "completion_tokens": 1})
        return {"text": "done"}

    assert service._gateway(claim).model("decide.1", invoke) == {"text": "done"}
    with service._write() as db:
        db.execute("DELETE FROM agent_task_inputs WHERE turn_id=?", (tid,))
        db.execute("DELETE FROM chat_model_inputs WHERE turn_id=?", (tid,))
        result = task_inputs.recover(db, task_id)
        assert result.redo == {task_inputs.key(tid, "decide.1")}
        assert result.restart_at is None


def test_missing_memory_version_cannot_disappear_from_evidence(tmp_path):
    service, _, _, tid, _ = admitted(tmp_path, preferences=True)
    with service._write() as db, pytest.raises(Failure, match="scope_changed"):
        tool_scope.packet_refs(db, tid, {"passages": [], "memories": [{"text": "private"}]})


def test_revoked_directory_or_snapshot_denies_old_packet(tmp_path):
    service, lid, docs, tid, _ = admitted(tmp_path)
    name = docs["A"].material_id
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "A.txt", b"changed")
    with service._write() as db, pytest.raises(Failure, match="scope_changed"):
        tool_scope.packet_refs(
            db,
            tid,
            {
                "passages": [],
                "tool_results": [
                    {
                        "slot": "read.1",
                        "tool": "kb_files",
                        "refs": [],
                        "data": {"files": [{"id": name}]},
                    }
                ],
            },
        )


def test_live_directory_membership_and_page_version(tmp_path):
    service, lid, docs, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        packet = {
            "passages": [],
            "tool_results": [
                {
                    "slot": "read.1",
                    "tool": "kb_files",
                    "refs": [],
                    "data": {"files": [], "name": "added.txt", "offset": 0, "total": 0},
                }
            ],
        }
        tool_scope.remember_inputs(db, tid, "catalog", tool_scope.packet_refs(db, tid, packet))
        stale = {
            "passages": [],
            "tool_results": [
                {
                    "slot": "read.2",
                    "tool": "read_material_page",
                    "refs": [],
                    "data": {
                        "page_ref": {
                            "material_id": docs["A"].material_id,
                            "version": "old",
                            "page": 1,
                        }
                    },
                }
            ],
        }
        with pytest.raises(Failure, match="scope_changed"):
            tool_scope.packet_refs(db, tid, stale)
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "added.txt", b"a new text")
        assert task_inputs.recover(db, task_id).redo == {task_inputs.key(tid, "catalog")}


def test_gap_requires_fresh_turn_and_no_failed_output_is_reused(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        for step in ("lost", "later"):
            task_inputs.record(db, tid, step, (), ())
        db.execute("DELETE FROM agent_task_inputs WHERE turn_id=? AND step='lost'", (tid,))
        successor(db, tid, task_id, "fresh")
        for step in ("independent", "failed"):
            task_inputs.record(db, "fresh", step, (), ())
        db.execute("""INSERT INTO runtime_calls(turn_id,step,state,generation,max_tokens)
          VALUES('fresh','failed','failed',1,100)""")
        assert task_inputs.invalidated(db, task_id, set()) == {
            task_inputs.key(tid, "lost"),
            task_inputs.key(tid, "later"),
            task_inputs.key("fresh", "failed"),
        }


def test_effect_receipt_without_committed_intent_requires_reconciliation(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,checkpoint)
        VALUES(?,'write.1','completed',1,?)""",
            (
                tid,
                json.dumps(
                    {
                        "status": "applied",
                        "receipt": {
                            "effect_id": "phantom",
                            "file_id": "ghost",
                            "version": 1,
                            "target": "M.md",
                            "operation": "create",
                        },
                    }
                ),
            ),
        )
        db.execute(
            """INSERT INTO runtime_effects(turn_id,step,effect_id,tool,version,binding,kind,draft)
        VALUES(?,'write.1','phantom','write_file','1','{}','apply','{}')""",
            (tid,),
        )
        with pytest.raises(Failure, match="external_result_unknown"):
            task_inputs.recover(db, task_id)


def test_lost_window_cannot_block_independent_successor_record(tmp_path):
    service, _, _, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        task_inputs.record(db, tid, "lost", (), ())
        db.execute("DELETE FROM chat_model_inputs WHERE turn_id=?", (tid,))
        successor(db, tid, task_id, "fresh")
        task_inputs.record(db, "fresh", "independent", (), ())
        assert task_inputs.invalidated(db, task_id, set()) == {task_inputs.key(tid, "lost")}


def test_stale_version_in_parent_cannot_be_reassigned_to_current_library(tmp_path):
    service, _, docs, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        task_inputs.record(db, tid, "stale", (f"edition:{docs['A'].material_id}:obsolete",), ())
        assert not task_inputs.recover(db, task_id).reused


def bind_public_reader(service):
    from functools import partial
    from types import SimpleNamespace

    from study_route.activities import chat_visibility

    def check(db, pid, tid, **kwargs):
        scope = tool_scope.stored_scope(db, tid)
        _, verified = tool_scope.checked(db, scope, "history", ())
        return verified, scope

    service.public_readers = {
        "chat": partial(
            chat_visibility.runtime_visibility,
            chat_gateway=SimpleNamespace(checked_sources=check),
            gateway_version=2,
        )
    }


def test_public_snapshot_hides_summary_when_its_inputs_are_lost(tmp_path):
    from study_route.runtime import store

    service, _, docs, tid, _ = admitted(tmp_path)
    bind_public_reader(service)
    with service._write() as db:
        scope = tool_scope.stored_scope(db, tid)
        tool_scope.remember_inputs(db, tid, "summary", ("material:" + docs["A"].material_id,))
        db.execute("UPDATE runtime_turns SET result='private summary' WHERE id=?", (tid,))
        row = store.load(db, scope.pid, tid)
        assert service.public_snapshot(db, row).text == "private summary"
        db.execute("DELETE FROM agent_task_inputs WHERE turn_id=?", (tid,))
        assert service.public_snapshot(db, row).text is None


def test_file_keeps_earlier_turn_inputs_but_not_unrelated_siblings(tmp_path):
    service, lid, docs, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        for step in ("A", "B"):
            tool_scope.remember_inputs(db, tid, step, ("material:" + docs[step].material_id,))
        successor(db, tid, task_id, "next")
        # The T05 fixture gives this turn a ledger pin but no activity authority.
        db.execute(
            """UPDATE runtime_chat_context SET context=json_set(
            (SELECT context FROM runtime_chat_context WHERE turn_id=?),'$.tool_scope.tid','next')
            WHERE turn_id='next'""",
            (tid,),
        )
        db.execute(
            """UPDATE activity_runs SET editions=(SELECT editions FROM activity_runs WHERE id=?)
            WHERE id='next'""",
            (tid,),
        )
        tool_scope.remember_inputs(db, "next", "merge", (), parents=(task_inputs.key(tid, "A"),))
        owner = tool_scope.stored_scope(db, "next")
        origins = tool_scope.dependencies(db, "next")
        assert not any("original" in ref for ref in origins)
    fid = seed(tmp_path, owner.pid, text="based on A", origins=("next",))
    with closing(connect(tmp_path)) as db, db:
        put(db, tmp_path, lid, "B.txt", b"new B")
        tool_scope.check_origin(db, owner, "next", origins, None)
    third = submit(service, owner.pid, "read result", "third")
    with closing(connect(tmp_path)) as db, db:
        reader = tool_scope.stored_scope(db, third)
        assert file_store.read_file(db, reader, fid, 1).text == "based on A"
        with pytest.raises(Failure, match="scope_changed"):
            tool_scope.check_origin(db, reader, "next", (), None)
        put(db, tmp_path, lid, "A.txt", b"new A")
        with pytest.raises(Failure, match="scope_changed"):
            tool_scope.check_origin(db, owner, "next", origins, None)
        with pytest.raises(FileNotFoundError):
            file_store.read_file(db, reader, fid, 1)


def test_cross_turn_replay_requires_authority_on_the_destination(tmp_path):
    service, _, docs, tid, task_id = admitted(tmp_path)
    with service._write() as db:
        tool_scope.remember_inputs(db, tid, "A", ("material:" + docs["A"].material_id,))
        successor(db, tid, task_id, "no-authority")
    with pytest.raises(Failure, match="scope_changed"), service._write() as db:
        tool_scope.remember_inputs(
            db, "no-authority", "merge", (), parents=(task_inputs.key(tid, "A"),)
        )


@pytest.mark.parametrize("change", ["replace", "lost", "lost_both"])
def test_history_only_reply_loses_reuse_display_and_file_access(tmp_path, change):
    from study_route.runtime import store

    service, lid, docs, first, _ = admitted(tmp_path)
    bind_public_reader(service)
    pid = tool_pid(service, first)
    second = submit(service, pid, "summarize again")
    pair = {"prompt": "request", "reply": "A private summary"}
    with service._write() as db:
        tool_scope.remember_inputs(db, first, "summary", ("material:" + docs["A"].material_id,))
        db.execute(
            """UPDATE runtime_chat_context SET context=json_set(context,
         '$.history_ids',json_array(?),'$.history',json_array(json(?))) WHERE turn_id=?""",
            (first, json.dumps(pair), second),
        )
        for step, history in (("prompt", [{"prompt": "request"}]), ("reply", [pair])):
            refs = tool_scope.packet_refs(db, second, {"passages": [], "history": history})
            assert "private summary" not in str(refs)
            tool_scope.remember_inputs(db, second, step, refs)
        task_id = db.execute(
            "SELECT task_id FROM agent_task_turns WHERE turn_id=?", (second,)
        ).fetchone()[0]
        db.execute("UPDATE runtime_turns SET result='derived summary' WHERE id=?", (second,))
        row = store.load(db, pid, second)
        assert service.public_snapshot(db, row).text == "derived summary"
        assert not task_inputs.recover(db, task_id).redo
    fid = seed(tmp_path, pid, text="derived text", origins=(second,))
    third = submit(service, pid, "read", "another")
    with closing(connect(tmp_path)) as db, db:
        reader = tool_scope.stored_scope(db, third)
        assert file_store.read_file(db, reader, fid, 1).text == "derived text"
        if change == "replace":
            put(db, tmp_path, lid, "A.txt", b"new A")
        else:
            db.execute("DELETE FROM agent_task_inputs WHERE turn_id=?", (first,))
            if change == "lost_both":
                db.execute("DELETE FROM chat_model_inputs WHERE turn_id=?", (first,))
        result = task_inputs.recover(db, task_id)
        assert result.redo == {task_inputs.key(second, "reply")}
        assert result.reused == {task_inputs.key(second, "prompt")}
        assert service.public_snapshot(db, row).text is None
        with pytest.raises(FileNotFoundError):
            file_store.read_file(db, reader, fid, 1)
