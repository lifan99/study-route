"""Page continuation through a real imported PDF, chat worker and mock model transport."""

from contextlib import closing
from io import BytesIO

import pytest
from chat_activity_client import chat_client
from native_chat import NativeResponder, NativeScript, from_passage
from reportlab.pdfgen.canvas import Canvas
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_chat_support import _capture_services, _take_over
from test_chat_web_sources import spec
from test_group_execution import batch, charges, plan, reads

from study_route.app import create_app
from study_route.db import connect
from study_route.materials import editions
from study_route.source_library import catalog, selection

PAGE = "read_material_page"
LINES = [f"Check paragraph {i}." for i in range(1, 7)] + ["Return train G820."]


@pytest.fixture
def notice(tmp_path):
    stream = BytesIO()
    pdf = Canvas(stream, invariant=True)
    pdf.drawString(40, 720, "Left Neighbor")
    pdf.showPage()
    for i, line in enumerate(LINES):
        pdf.drawString(40, 780 - 60 * i, line)
    pdf.showPage()
    pdf.drawString(40, 720, "Right Neighbor")
    pdf.showPage()
    pdf.save()
    create_app(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        pid = catalog.home(db)
        lid = catalog.create(db, "announcements")
        selection.set_defaults(db, pid, [lid])
        doc = editions.put(db, tmp_path, lid, "notice.pdf", stream.getvalue())
    return f"/api/projects/{pid}", lid, doc


@pytest.mark.parametrize("declare,overlap", [(False, 0), (True, 0), (True, 1)])
def test_continue_imported_page_and_replay_cited_answer(
    tmp_path, monkeypatch, notice, declare, overlap
):
    url, _, doc = notice

    def respond(packet):
        results = packet["tool_results"]
        if not results:
            return call("find", "kb_files", name="notice")
        mid = results[0]["data"]["files"][0]["id"]
        if len(results) == 1:
            return call("read", PAGE, material_id=mid, page=2)
        if cursor := results[-1]["data"].get("next_offset"):
            return call("tail", PAGE, material_id=mid, page=2, offset=cursor - overlap)
        hit = packet["passages"][-1]
        if declare and len(results) == 3:
            item = dict(quote="返程车次", kind="material_page", check="passage:" + hit["id"])
            return call("require", "declare_goal", items=[item])
        return dict(text=hit["text"], citations=[dict(passage_id=hit["id"], quote=hit["text"])])

    script = NativeResponder(respond)
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, url, script=script, start_worker=False) as client:
        run = submit(client, url, spec("tail", "请引用 notice.pdf 第 2 页末尾的返程车次。"))
        (service,) = services
        first = service.claim()
        candidate = service.execute(first)
        assert candidate.reply["text"] == LINES[-1]
        owner = _take_over(service, first)
        replayed = service.execute(owner)
        assert replayed == candidate and service.finish(owner, replayed)
        assert not observed(client, run, "completed").get("reason")
        (source,) = output(client, run)["sources"]
        assert source["quote"] == LINES[-1] and source["page"] == 2
        assert source["version"] == doc.version and source["material_id"] == doc.material_id
        path = url + f"/materials/{doc.material_id}/versions/{doc.version}/units/2/view"
        params = dict(turn_id=run.rsplit("/", 1)[1], passage_id=source["passage_id"])
        assert LINES[-1] in client.get(path, params=params).raise_for_status().text

    assert script.stages == ["decide"] * (4 + declare) + ["verify"]
    assert [p["text"] for p in script.packets[2]["passages"]] == LINES[:5]
    for packet in script.packets[-2:]:
        assert [p["text"] for p in packet["passages"]] == LINES
        _, head, tail = packet["tool_results"][:3]
        assert not head["complete"] and tail["complete"]
        assert head["data"]["truncated"] and not tail["data"]["truncated"]
        assert head["data"]["offset"] == 0 and head["data"]["next_offset"] == 5
        assert tail["data"]["offset"] == 5 - overlap and tail["data"]["next_offset"] is None
    assert "Neighbor" not in str(script.requests)
    args = dict(material_id=doc.material_id, page=2, view="text")
    assert plan(tmp_path, 1)["items"][0]["arguments"] == args
    assert plan(tmp_path, 2)["items"][0]["arguments"] == args | {"offset": 5 - overlap}
    assert len(reads(tmp_path)) == 3


@pytest.mark.parametrize("offsets", [(5,), (0, 6), (0, 5)])
def test_only_reviewing_every_passage_can_establish_absence(tmp_path, notice, offsets):
    url, _, doc = notice
    claim = "第 2 页未提及午餐。"

    def respond(packet):
        pos = len(packet["tool_results"])
        if pos < len(offsets):
            return call(str(pos), PAGE, material_id=doc.material_id, page=2, offset=offsets[pos])
        hit = packet["passages"][-1]
        return dict(text=claim, citations=[dict(passage_id=hit["id"], quote=hit["text"])])

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("scope", "第 2 页是否提到午餐？"))
        status = observed(client, run, "completed")
        out = output(client, run)
    assert script.stages == ["decide"] * (len(offsets) + 1) + ["verify"]
    if offsets == (0, 5):
        assert not status.get("reason") and out["text"] == claim
    else:
        assert status["reason"] == "unverified_evidence" and not out["sources"]


@pytest.mark.parametrize("change", ["replace", "revoke"])
def test_continuation_rechecks_source_before_reading(tmp_path, notice, change):
    from test_materials import pdf_bytes

    url, lid, doc = notice

    def respond(packet):
        if not packet["tool_results"]:
            return call("start", PAGE, material_id=doc.material_id, page=2)
        cursor = packet["tool_results"][-1]["data"]["next_offset"]
        with closing(connect(tmp_path)) as db, db:
            if change == "replace":
                editions.put(db, tmp_path, lid, "notice.pdf", pdf_bytes("Other", "Replacement"))
            else:
                selection.set_selection(db, url.split("/")[-1], "private-chat", "none", [])
        return call("next", PAGE, material_id=doc.material_id, page=2, offset=cursor)

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("change", "请引用第 2 页最后一段。"))
        if change == "replace":
            assert observed(client, run, "failed")["reason"] == "scope_changed"
        else:
            observed(client, run, "interrupted")
    assert len(reads(tmp_path)) == 1 and script.stages == ["decide", "decide"]
    assert "Replacement" not in str(script.requests) and LINES[-1] not in str(script.requests)


@pytest.mark.parametrize("rejected,corrected", [(0, 5), (5, 0), (5, 5)])
@pytest.mark.parametrize("together", [False, True])
def test_page_repair_matches_the_requested_offset(tmp_path, notice, rejected, corrected, together):
    url, _, doc = notice
    args = dict(material_id=doc.material_id, page=2)
    bad = call("bad", PAGE, **args, offset=rejected, view="bad")
    fix = call("fix", PAGE, **args, offset=corrected)

    def respond(packet):
        if packet["passages"]:
            return from_passage(packet)
        if packet.get("blocked"):
            return fix
        return batch(bad, fix) if together else bad

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("fix", "请按要求读指定页。"))
        status = observed(client, run, "completed")
        saved = output(client, run)
    assert script.stages == ["decide"] * (2 if together else 3) + ["verify"]
    expected = [] if together and rejected == corrected else [1]
    assert [len(keys) for keys in charges(tmp_path)] == expected
    assert status.get("reason") == (None if rejected == corrected else "partial")
    assert ("未能读取" in saved["text"]) == (rejected != corrected)


@pytest.mark.parametrize("corrected_page", [2, 3])
def test_invalid_offset_requires_a_new_valid_read_on_the_requested_page(
    tmp_path, notice, corrected_page
):
    url, _, doc = notice

    def respond(packet):
        args = dict(material_id=doc.material_id, page=2)
        if not packet["tool_results"]:
            return call("start", PAGE, **args)
        if len(script.requests) == 2:
            return call("bad", PAGE, **args, offset="5")
        if len(script.requests) == 3:
            assert packet["blocked"]
            return call(
                "fix",
                PAGE,
                material_id=doc.material_id,
                page=corrected_page,
                offset=5 if corrected_page == 2 else 0,
            )
        return from_passage(packet)

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("repair", "请接着阅读第 2 页。"))
        status = observed(client, run, "completed")
        saved = output(client, run)
    assert len(reads(tmp_path)) == 2
    assert [len(group) for group in charges(tmp_path)] == [1]
    assert status.get("reason") == (None if corrected_page == 2 else "partial")
    assert ("未能读取" in saved["text"]) == (corrected_page != 2)


def test_new_offset_does_not_renew_a_material_correction(tmp_path, notice):
    url, _, doc = notice
    script = NativeScript(
        [
            call(str(n), PAGE, material_id=doc.material_id, page=2, offset=n, view="bad")
            for n in (0, 5)
        ]
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("budget", "请读第 2 页。"))
        assert observed(client, run, "completed")["reason"] == "partial"
    start, tail = [plan(tmp_path, n)["items"][0] for n in (0, 1)]
    assert start["page_target"] != tail["page_target"]
    assert start["correction_key"] == tail["correction_key"]
    assert charges(tmp_path) == [[start["correction_key"]]]
    assert len(script.requests) == 2 and not reads(tmp_path)


def test_pre_offset_answer_reuses_its_original_window_and_verdict(tmp_path, monkeypatch, notice):
    from study_route.materials import pages

    url, _, doc = notice
    read = pages.read_page

    def legacy_read(*args, **kwargs):
        result = read(*args, **kwargs)
        info = result["information"]
        info.pop("offset", None)
        info.pop("next_offset", None)
        return result

    def respond(packet):
        if not packet["passages"]:
            return call("read", PAGE, material_id=doc.material_id, page=2)
        return from_passage(packet)

    script = NativeResponder(respond)
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, url, script=script, start_worker=False) as client:
        run = submit(client, url, spec("legacy", "请引用第 2 页第一段。"))
        (service,) = services
        owner = service.claim()
        with monkeypatch.context() as old:
            old.setattr(pages, "read_page", legacy_read)
            original = service.execute(owner)
        (row,) = script.packets[-1]["tool_results"]
        assert row["data"]["truncated"] and "next_offset" not in row["data"]
        assert "offset" not in plan(tmp_path)["items"][0]["arguments"]
        current = _take_over(service, owner)
        replayed = service.execute(current)
        assert replayed == original and service.finish(current, replayed)
        assert output(client, run)["text"] == LINES[0]
    assert script.stages == ["decide", "decide", "verify"]


def test_offset_binding_reuse_scope_and_receipt_integrity():
    from dataclasses import replace

    from study_route.tools import BindContext, ToolInputInvalid, ToolRejected, ToolResult, TurnView
    from study_route.tools.searches import chat_tool_catalog

    tools = chat_tool_catalog(None, None)
    reader = tools.get(PAGE)
    ctx = BindContext(TurnView(has_library=True, material_count=1), "", reuse_reads=True)
    args = dict(material_id="a", page=2, view="text")
    start = tools.bind(reader, args, ctx)
    assert start.arguments == start.plan_arguments == args
    ctx = replace(ctx, prior=(start,))
    assert tools.bind(reader, args | {"offset": 0}, ctx) is start
    tail = tools.bind(reader, args | {"offset": 5}, ctx)
    assert tail.slot == "read.2" and tools.restore(tail.plan_fields(), ctx) == tail
    both = replace(ctx, prior=(start, tail), max_actions=2)
    assert tools.bind(reader, tail.arguments, both) is tail
    with pytest.raises(ToolRejected, match="budget_exhausted"):
        tools.bind(reader, args | {"offset": 6}, both)
    with pytest.raises(ToolRejected, match="tool_not_visible"):
        tools.bind(
            reader, tail.arguments, replace(ctx, view=replace(ctx.view, has_fixed_source=True))
        )
    for bad in (-1, False, None, "1", 1.5):
        with pytest.raises(ToolInputInvalid):
            tools.bind(reader, args | {"offset": bad}, ctx)
    with pytest.raises(ToolInputInvalid):
        tools.bind(reader, tail.arguments | {"view": "image"}, ctx)

    info = dict(page_ref=args | {"version": "v"}, status="text", passage_count=1, truncated=True)
    result = ToolResult("read", information=info, refs=("p",))
    assert tools.fact(start, result).data == info
    page = info | {"offset": 5, "next_offset": 6}
    assert tools.fact(tail, replace(result, information=page)).data == page
    for bad in (info, page | {"offset": 0}, page | {"next_offset": 7}, page | {"truncated": False}):
        fact = tools.fact(tail, replace(result, information=bad))
        assert fact.status == "invalid" and not fact.complete and not fact.refs and not fact.data


def test_declared_reference_requires_the_complete_same_page():
    from test_goal_delivery import done

    from study_route.agent.completion import assess
    from study_route.tools.catalog import ToolFact

    def window(offset, end, passage, *, page=2, version="v"):
        ref = dict(material_id="m", version=version, page=page, view="text")
        data = dict(page_ref=ref, offset=offset, next_offset=end, passage_count=1)
        return ToolFact("material_page", "text", ("passage:" + passage,), data, end is None)

    prompt = "读完这一页"
    item = dict(quote=prompt, kind="material_page", check="passage:b")
    goal = dict(original=prompt, items=[item], answer="依据")
    first, last = window(0, 1, "a"), window(1, None, "b")
    for facts in (
        (last,),
        (first, window(2, None, "b")),
        (first, window(1, None, "b", page=3)),
        (first, window(1, None, "b", version="x")),
        (first, window(1, None, "c")),
    ):
        assert assess(goal, facts, done(prompt)).reason == "evidence_gap"
    assert assess(goal, (last, first), done(prompt)).state == "complete"
    # A worker can resume a pre-pagination read before the answer has been issued.
    legacy = ToolFact(
        "material_page",
        "text",
        first.refs,
        dict(page_ref=first.data["page_ref"], passage_count=1, truncated=True),
        False,
    )
    assert assess(goal, (legacy, last), done(prompt)).state == "complete"
    assert assess(goal, (legacy, window(2, None, "b")), done(prompt)).reason == "evidence_gap"


def test_only_eligible_passages_fitting_the_receipt_advance_the_cursor(tmp_path, notice):
    from study_route.materials import pages
    from study_route.source_library import scope

    url, _, doc = notice
    with closing(connect(tmp_path)) as db, db:
        policy = scope.Policy(True, "test")
        pin = scope.pin(db, url.split("/")[-1], "s", policy)
        allowed = scope.check(db, pin, policy, "read")
        db.execute(
            "UPDATE material_passages SET evidence_use='preview_only' WHERE text=?", (LINES[1],)
        )
        # Large locator metadata can exhaust the receipt allowance before five hits.
        db.execute(
            "UPDATE material_passage_locations SET locator=json_object('label',?)", ("x" * 5000,)
        )
        cursor = 0
        shown = []
        for _ in LINES:
            item = pages.read_page(db, allowed, doc.material_id, 2, "text", offset=cursor)
            shown.extend(p["summary"] for p in item["refs"])
            assert 0 < len(item["refs"]) < 5
            cursor = item["information"]["next_offset"]
            if cursor is None:
                break
            assert cursor == len(shown)
        assert cursor is None
        assert shown == [LINES[0], *LINES[2:]]
        for mid, view, offset in (
            ("foreign", "text", 1),
            (doc.material_id, "image", 1),
            (doc.material_id, "text", 6),
        ):
            missing = pages.read_page(db, allowed, mid, 2, view, offset=offset)
            assert missing == {"refs": [], "information": {"status": "unavailable"}}


def test_image_fallback_is_still_one_text_preview(tmp_path, notice):
    url, _, doc = notice

    def respond(packet):
        if not packet["tool_results"]:
            return call("image", PAGE, material_id=doc.material_id, page=2, view="image")
        return from_passage(packet)

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("image", "请核对第 2 页图上的文字。"))
        observed(client, run, "completed")
        assert output(client, run)["sources"][0]["quote"] == LINES[0]
    assert script.stages == ["decide", "decide", "verify"]
    (preview,) = script.packets[1]["tool_results"]
    info = preview["data"]
    assert info["status"] == "vision_unavailable" and info["page_ref"]["view"] == "text"
    assert info["truncated"] and info["passage_count"] == 5
    assert not {"offset", "next_offset"} & info.keys()
    assert LINES[-1] not in str(script.requests)
