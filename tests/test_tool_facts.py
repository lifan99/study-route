"""Result facts describe what the tool established, independently of display citations."""

import json
from dataclasses import replace

import pytest

from study_route.tools import BindContext, ToolResult, TurnView
from study_route.tools.searches import chat_tool_catalog

VIEW = TurnView(has_library=True, material_count=5, may_use_files=True)


def bind(catalog, name, **arguments):
    return catalog.bind(catalog.get(name), arguments, BindContext(VIEW, ""))


def test_listing_without_passage():
    catalog = chat_tool_catalog(None, None)
    files = [
        {"id": str(i), "name": name + "甲" * 900, "version": "v1"}
        for i, name in enumerate(("精讲01", "精讲03", "浓缩01", "浓缩02", "浓缩03"))
    ]

    def page(offset):
        info = {"files": files[offset:], "total": 5, "next_offset": None}
        bound = bind(catalog, "kb_files", offset=offset)
        return catalog.fact(bound, ToolResult("read", information=info))

    first = page(0)
    assert 0 < first.data["next_offset"] < 5
    last = page(first.data["next_offset"])
    assert (first.kind, first.complete, last.complete) == ("directory", False, True)
    assert first.data["files"] + last.data["files"] == files
    assert last.status != "empty" and last.data["next_offset"] is None
    assert first.refs + last.refs == tuple("material:" + f["id"] for f in files)
    assert not any(ref.startswith("passage:") for ref in first.refs + last.refs)


def test_directory_status_is_independent_of_passages():
    catalog = chat_tool_catalog(None, None)
    bound = bind(catalog, "kb_files")

    def project(files, total, next_offset=None, **extra):
        info = dict(files=files, total=total, next_offset=next_offset, **extra)
        return catalog.fact(bound, ToolResult("read", information=info))

    entry = {"id": "a", "name": "a", "version": "v", "private": "secret"}
    assert project([], 0).status == "empty"
    assert project([], 0).complete
    assert not project([entry], 2, 1).complete
    assert not project([entry], 2).complete
    assert not project([entry], 1, truncated=True).complete
    assert "secret" not in str(project([entry], 1, private="secret"))


def test_source_kinds_and_probe(tmp_path):
    from test_task_inputs import admitted

    from study_route.activities import tool_scope, tool_steps
    from study_route.tools import ToolCatalog
    from study_route.tools.library_tools import definitions

    service, _, docs, tid, _ = admitted(tmp_path)
    claim = service.claim()
    execution = service._gateway(claim)
    directory = next(d for d in definitions(None) if d.name == "kb_files")
    statements = []
    starts = []
    open_db = service.open_db

    def traced():
        db = open_db()
        db.set_trace_callback(statements.append)
        return db

    service.open_db = traced

    def inspect(bound, host):
        starts.append(bound.slot)
        return directory.execute(bound, host)

    probe = replace(directory, name="inspect_titles", execute=inspect)
    catalog = ToolCatalog((probe,))
    bound = bind(catalog, probe.name)
    result = catalog.execute(bound, execution)
    assert starts == ["read.1"]
    assert sum("FROM library_revocations" in s for s in statements) == 1
    assert sum("SELECT m.id,m.library_id FROM materials" in s for s in statements) == 1
    assert sum("instr(lower(m.name)" in s for s in statements) == 2
    # One count and one page SELECT. Reprojecting a receipt must issue no SQL at all.
    statements.clear()
    fact = catalog.fact(bound, result)
    item = tool_steps.fact_observation(bound, fact)
    assert not statements
    assert fact.kind == "directory" and fact.complete
    assert any(f["name"] == "A.txt" for f in item["data"]["files"])
    packet = {"passages": [], "tool_results": [item]}
    with service._write() as db:
        tool_steps.record_inputs(db, tid, "decide.2", packet, parents=())
        refs = tool_scope.dependencies(db, tid)
        assert any(r.startswith("directory:") for r in refs)
        assert "material:" + docs["A"].material_id in refs
        assert not any(r.startswith("passage:") for r in refs)
    assert any("FROM current_materials" in s for s in statements)


def test_web_page_summary_material_and_file_are_distinct():
    from study_route.activities import chat_web, web_fetch
    from study_route.tools import BoundTool, web_tools

    catalog = chat_tool_catalog(None, None)
    text = "同一句话"
    hit = {"title": "Example", "url": "https://example.org/", "text": text}
    found = chat_web.lookup(lambda _: [hit], "test")
    summary = BoundTool("search_web_summaries", "1.0.0", "external", "external.1", {}, {})
    result = ToolResult(
        "external",
        receipt=found,
        status="found",
        information={"hits": [chat_web.model_hit(found["hits"][0])]},
    )
    brief = catalog.fact(summary, result)
    assert brief.kind == "web_summary" and brief.data["hits"][0]["text"] == text
    page = replace(summary, tool="web_fetch", slot="external.2")
    receipt = web_tools._receipt(web_fetch.Page(status="found", **hit), page.slot)
    body = catalog.fact(page, web_tools._observation(receipt))
    assert body.kind == "web_page" and body.data["text"] == text
    assert body.refs != brief.refs and "https://" not in str(body.data)
    assert not catalog.fact(page, result).complete
    book = bind(catalog, "read_material_page", material_id="m", page=2)
    locator = {"material_id": "m", "page": 2, "version": "v", "view": "text"}
    info = {"page_ref": locator, "status": "text", "passage_count": 1, "truncated": False}
    material = ToolResult("read", information=info, refs=("p2",))
    fact = catalog.fact(book, material)
    assert fact.kind == "material_page" and fact.data["page_ref"]["page"] == 2
    assert "passage:p2" in fact.refs
    bad = replace(material, information=info | {"page_ref": locator | {"page": 3}})
    assert not catalog.fact(book, bad).refs
    args = {"file_id": "a" * 32, "version": 3, "offset": 7}
    file = bind(catalog, "read_file", **args)
    info = args | {"kind": "file", "path": "a.txt", "text": text, "next_offset": None}
    part = catalog.fact(file, ToolResult("read", information=info))
    assert part.kind == "file_slice" and part.data["text"] == text
    assert f"slice:{args['file_id']}:3:7:4" in part.refs
    for key in ("offset", "version"):
        bad = ToolResult("read", information=info | {key: 1})
        assert not catalog.fact(file, bad).refs and not catalog.fact(file, bad).data


@pytest.mark.parametrize("field", ["title", "host"])
def test_changed_visible_metadata_with_unchanged_body_is_rejected(tmp_path, field):
    from test_task_inputs import admitted

    from study_route.activities import chat_web, tool_scope
    from study_route.runtime.gateway import Failure

    service, _, _, tid, _ = admitted(tmp_path, web=True)
    found = chat_web.lookup(
        lambda _: [{"title": "Example", "url": "https://example.org/", "text": "same body"}], "q"
    )
    with service._write() as db:
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,checkpoint)
               VALUES(?,?,'completed',1,?)""",
            (tid, chat_web.STEP, json.dumps(found)),
        )
        item = chat_web.model_hit(found["hits"][0]) | {"text": "same"}
        packet = {"passages": [], "web_evidence": [item]}
        assert any(r.startswith("web:") for r in tool_scope.packet_refs(db, tid, packet))
        item[field] = "wrong"
        with pytest.raises(Failure, match="scope_changed"):
            tool_scope.packet_refs(db, tid, packet)


def test_only_committed_effect_identifies_a_write():
    catalog = chat_tool_catalog(None, None)
    bound = bind(catalog, "write_file", path="a.md", operation="create", content="secret")
    data = dict(area="file", operation="create", target="copy.md", version=1)
    receipt = data | {"effect_id": "e", "file_id": "a" * 32, "private": "secret"}
    result = ToolResult("write", information=data, status="applied", receipt=receipt, effect_id="e")
    applied = catalog.fact(bound, result)
    assert applied.kind == "effect" and applied.complete and applied.refs == ("effect:e",)
    assert applied.data == data and applied.status == "applied"
    for change in ({"receipt": None}, {"effect_id": "other"}, {"status": "rejected"}):
        failed = catalog.fact(bound, replace(result, **change))
        assert not failed.complete and failed.status != "applied" and not failed.refs


def test_unknown_information_and_wait_are_private():
    from test_chat_read_tools import Directory, definition

    from study_route.tools import ToolCatalog

    catalog = ToolCatalog(
        (replace(definition("custom", Directory, lambda *_: None, "probe"), project=None),)
    )
    bound = bind(catalog, "custom")
    info = {"kind": "web_page", "private": "secret"}
    fact = catalog.fact(bound, ToolResult("read", information=info, receipt=info))
    assert fact.kind == "information" and not fact.data
    wait = catalog.fact(bound, ToolResult("read", information=info, wait=info))
    assert not wait.complete and "secret" not in str(wait)


def test_only_fitted_probe_entries_become_dependencies(tmp_path):
    from test_task_inputs import admitted

    from study_route.activities import tool_scope, tool_steps
    from study_route.agent.runtime import MAX_CONTEXT_CHARS

    service, _, docs, tid, _ = admitted(tmp_path)
    catalog = chat_tool_catalog(None, None)
    bound = bind(catalog, "kb_files")
    files = [
        {"id": doc.material_id, "name": key * 500, "version": doc.version}
        for key, doc in docs.items()
    ]
    result = ToolResult("read", information=dict(files=files, total=3, next_offset=None))
    fact = catalog.fact(bound, result)
    assert fact.complete
    packet = {
        "passages": [],
        "prompt": "x" * (MAX_CONTEXT_CHARS - 1200),
        "tool_results": [tool_steps.fact_observation(bound, fact)],
    }
    fitted = tool_steps.fit_packet(packet, "plan")
    (item,) = fitted["tool_results"]
    assert not item["complete"] and item["data"]["next_offset"] == 1
    with service._write() as db:
        tool_steps.record_inputs(db, tid, "window", fitted, parents=())
        refs = tool_scope.dependencies(db, tid)
        assert "material:" + docs["A"].material_id in refs
        assert not any(docs["B"].material_id in ref for ref in refs)


def test_search_result_is_local_to_the_slot(tmp_path):
    from test_task_inputs import admitted

    service, _, _, _, _ = admitted(tmp_path)
    execution = service._gateway(service.claim())
    catalog = chat_tool_catalog(execution.ports, None)
    context = BindContext(replace(VIEW, may_search_local=True), "", max_local_starts=2)
    search = catalog.get("search_materials")
    one = catalog.bind(search, {"query": "original"}, context)
    found = catalog.fact(one, catalog.execute(one, execution))
    assert found.status == "found" and found.refs
    two = catalog.bind(search, {"query": "nosuchword1234"}, replace(context, prior=(one,)))
    empty = catalog.fact(two, catalog.execute(two, execution))
    assert empty.status == "empty" and not empty.refs
    assert execution.passages()


def test_invalid_receipt_cannot_establish_an_effect():
    catalog = chat_tool_catalog(None, None)
    bound = bind(catalog, "write_file", path="a.md", operation="append", content="secret")
    original = dict(
        area="file", operation="append", target="a.md", version=2, effect_id="e", file_id="a" * 32
    )
    for change in ({"operation": "delete"}, {"target": "different.md"}, {"file_id": None}):
        result = ToolResult("write", status="applied", receipt=original | change, effect_id="e")
        assert not catalog.fact(bound, result).complete


def test_unavailable_or_malformed_results_do_not_invent_success():
    catalog = chat_tool_catalog(None, None)
    for name in ("read_memory", "list_files", "kb_files"):
        view = replace(VIEW, may_use_memory=True)
        bound = catalog.bind(catalog.get(name), {}, BindContext(view, ""))
        fact = catalog.fact(bound, ToolResult("read", status="unavailable"))
        assert not fact.complete and not fact.data and fact.status == "unavailable"


def test_non_citable_metadata_projections():
    from test_tool_waits import ask

    catalog = chat_tool_catalog(None, None)
    plan = bind(catalog, "update_plan", steps=["核对目录"])
    question = bind(catalog, "ask_user", **ask()["arguments"])
    for bound, kind, data in (
        (plan, "plan", {"revision": 1, "steps": ["核对目录"]}),
        (
            question,
            "question",
            {**question.arguments, "answers": [{"question_id": "course", "text": "甲"}]},
        ),
    ):
        fact = catalog.fact(
            bound, ToolResult("interaction", information=data | {"private": "hidden"})
        )
        assert fact.complete and fact.kind == kind and not fact.refs and fact.data == data
    pref = {"memory_id": "m", "version": 1, "scope": "personal", "text": "简短"}
    memory = catalog.bind(
        catalog.get("read_memory"), {}, BindContext(replace(VIEW, may_use_memory=True), "")
    )
    fact = catalog.fact(
        memory,
        ToolResult(
            "read", information={"kind": "preferences", "memories": [pref | {"private": "secret"}]}
        ),
    )
    assert fact.refs == ("memory:m:1",) and fact.data["memories"] == [pref]
    file = {"file_id": "a" * 32, "version": 1, "path": "a.md", "offset": None}
    directory = ToolResult(
        "read", information={"kind": "file_list", "files": [file], "next_cursor": "b" * 64}
    )
    fact = catalog.fact(bind(catalog, "list_files"), directory)
    assert (
        not fact.complete and fact.kind == "file_list" and fact.refs == ("file:" + "a" * 32 + ":1",)
    )


@pytest.mark.parametrize("changed", [{"text": "swapped"}, {"id": "web-3-1"}, {"type": "other"}])
def test_wrong_or_stale_web_snapshot_never_becomes_a_fact(changed):
    from study_route.activities import chat_web
    from study_route.tools import BoundTool

    catalog = chat_tool_catalog(None, None)
    hit = {"title": "Example", "url": "https://example.org/", "text": "same"}
    found = chat_web.lookup(lambda _: [hit], "q")
    found["hits"][0].update(changed)
    bound = BoundTool("search_web_summaries", "1.0.0", "external", "external.1", {}, {})
    result = ToolResult("external", receipt=found, status="found")
    fact = catalog.fact(bound, result)
    assert not fact.complete and not fact.data and not fact.refs


def test_file_receipt_and_slice_survive_only_their_own_window(tmp_path):
    from test_task_inputs import admitted

    from study_route.activities import chat_evidence, tool_scope, tool_steps
    from study_route.runtime.gateway import Failure

    service, _, _, tid, _ = admitted(tmp_path, files=True)
    execution = service._gateway(service.claim())
    catalog = chat_tool_catalog(execution.ports, None)
    args = dict(file_id="a" * 32, version=1, offset=0)
    read = bind(catalog, "read_file", **args, limit=3)
    fact = catalog.fact(read, catalog.execute(read, execution))
    assert fact.data["text"] == "第一段" and not fact.complete
    packet = {"passages": [], "tool_results": [tool_steps.fact_observation(read, fact)]}
    with service._write() as db:
        tool_steps.record_inputs(db, tid, "file", packet, parents=())
        scope = tool_scope.stored_scope(db, tid)
        assert chat_evidence.verify_refs(db, scope, [args | {"quote": "第一段"}]).file_sources
        with pytest.raises(Failure, match="model_output_invalid"):
            chat_evidence.verify_refs(db, scope, [args | {"offset": 4, "quote": "第二段"}])


def test_approved_create_collision_recovers_one_overwrite_fact(tmp_path, monkeypatch):
    from test_activity_runs import observed
    from test_chat_tool_planning import setup
    from test_runtime_kernel import observed as runtime_observed
    from test_workspace_files import item, seed
    from test_workspace_writes import NAME, interrupt, plans, routine, write

    from study_route.tools import ToolCatalog

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "原文")
    script = plans(write())
    run = interrupt(tmp_path, pid, script, "receipt", monkeypatch, approval="approve")

    from chat_activity_client import continue_after_restart
    from test_workspace_files import base

    # Observe the restored fact. A completed write must never execute again.
    recovered = []
    project = ToolCatalog.fact

    def capture(catalog, bound, result):
        if bound.channel == "write":
            recovered.append((catalog, bound, result))
        return project(catalog, bound, result)

    monkeypatch.setattr(ToolCatalog, "fact", capture)
    with routine(tmp_path, pid, script) as c:
        snapshot = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        continue_after_restart(c, base(pid), run=run)
        runtime_observed(c, snapshot, "completed")
        (effect,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert (effect["file_id"], effect["version"], effect["operation"]) == (fid, 2, "overwrite")
        assert c.get(item(pid, fid, 2)).text == "新内容"
    ((catalog, bound, result),) = recovered
    assert bound.arguments["operation"] == "create"
    fact = project(catalog, bound, result)
    assert fact.complete and fact.status == "applied"
    assert fact.refs == ("effect:" + effect["effect_id"],)
    assert (fact.data["operation"], fact.data["target"], fact.data["version"]) == (
        "overwrite",
        NAME,
        2,
    )
    for change in ({"target": "other.md"}, {"operation": "delete"}, {"version": 1}):
        wrong = replace(result, receipt=result.receipt | change)
        assert not project(catalog, bound, wrong).refs
    for status in ("denied", "rejected"):
        assert not project(catalog, bound, replace(result, status=status)).refs
