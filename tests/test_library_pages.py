import json
from contextlib import closing

import pytest
from chat_activity_client import chat_client
from native_chat import NativeResponder
from pydantic import ValidationError
from test_activity_runs import observed
from test_activity_runs import submit as submit_activity
from test_agent_loop import call, output
from test_chat_tool_planning import ModelScript, counting_gateway, loopback
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_source_library_workflow import finish, submit

from study_route.db import connect
from study_route.materials import editions
from study_route.source_library import scope


def test_registered_reader_returns_exact_page_only(tmp_path):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(
            db, tmp_path, lid, "three.pdf", pdf_bytes("P1 Neighbor", "P2 Selected", "P3 Neighbor")
        )

    def plan(packet, script):
        if not packet["tool_results"]:
            assert [t["name"] for t in packet["tools"]].count("read_material_page") == 1
            return {
                "tool": "read_material_page",
                "arguments": {"material_id": doc.material_id, "page": 2},
            }
        return None

    script = ModelScript(plan)
    with loopback(tmp_path, counting_gateway(pid, [], script, {"local": 0})) as client:
        base = f"/api/projects/{pid}"
        view = finish(client, base, submit(client, base, "page", prompt="read"))
        ref = view["sources"][0]
        assert ref["page"] == 2 and "P2" in ref["quote"]
    info = script.packets[1]["tool_results"][0]["data"]
    assert info["page_ref"] == dict(
        material_id=doc.material_id, version=doc.version, page=2, view="text"
    )
    assert "Neighbor" not in json.dumps(script.packets)
    from study_route.materials import pages
    from study_route.tools.library_tools import Page

    for bad in [0, -1, True, 1.5]:
        with pytest.raises(ValidationError):
            Page(material_id=doc.material_id, page=bad)
    with closing(connect(tmp_path)) as db:
        policy = scope.Policy(True, "test")
        allowed = scope.check(db, scope.pin(db, pid, "s", policy), policy, "read")
        for mid, num in [(doc.material_id, 4), ("foreign", 1)]:
            result = pages.read_page(db, allowed, mid, num, "text")
            assert result["refs"] == [] and "page_ref" not in result["information"]
        result = pages.read_page(db, allowed, doc.material_id, 2, "image")
        assert not result["refs"] and result["information"]["page_ref"]["view"] == "image"


def test_unavailable_page_can_recover_with_authorized_directory_id(tmp_path):
    from native_chat import from_passage

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "讲义17.pdf", pdf_bytes("邻页", "签到码 ORBIT42"))
    url = f"/api/projects/{pid}"

    def respond(packet):
        if not packet["tool_results"]:
            return call("guess", "read_material_page", material_id="17", page=2)
        if packet.get("blocked") == "material_page_unavailable":
            assert not packet["passages"]
            return call("lookup", "kb_files", name="讲义17")
        if not packet["passages"]:
            (entry,) = packet["tool_results"][-1]["data"]["files"]
            return call("read", "read_material_page", material_id=entry["id"], page=2)
        return from_passage(packet)

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("lookup", "请引用讲义17 第2页的签到码。"))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert not result.get("reason") and "ORBIT42" in out["text"]
        (ref,) = out["sources"]
        assert ref["material_id"] == doc.material_id and ref["page"] == 2
    assert script.stages == ["decide"] * 4 + ["verify"]
    first, correction, resolved = [r["messages"][0]["content"] for r in script.requests[:3]]
    assert "data.files[].id" in first and "文件名中的数字" in first
    assert "material_page_unavailable" in correction and "kb_files" in correction
    assert "material_page_unavailable" not in first + resolved


@pytest.mark.parametrize("replace_after_search", [False, True])
def test_pinned_library_version_in_decision_and_review(tmp_path, replace_after_search):
    from native_chat import from_passage

    pid, lid, _ = setup_library(tmp_path)
    url = f"/api/projects/{pid}"
    name = "试验规程.pdf"
    with closing(connect(tmp_path)) as db, db:
        old = editions.put(db, tmp_path, lid, name, pdf_bytes("盐水静置 12 分钟。"))
        current = editions.put(db, tmp_path, lid, name, pdf_bytes("盐水静置 18 分钟。"))
    assert old.material_id == current.material_id and old.version != current.version

    def respond(packet):
        if not packet["tool_results"]:
            return call("rest", "search_materials", query="盐水")
        if replace_after_search:
            with closing(connect(tmp_path)) as db, db:
                later = editions.put(db, tmp_path, lid, name, pdf_bytes("盐水静置 25 分钟。"))
            assert later.material_id == current.material_id and later.version != current.version
        return from_passage(packet)

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        prompt = "试验规程换版后，盐水要静置几分钟？给我看最新依据。"
        run = submit_activity(client, url, spec("edition", prompt))
        if replace_after_search:
            result = observed(client, run, "failed")
            assert result["reason"] == "scope_changed"
            assert "18 分钟" not in str(result) and not result.get("sources")
            assert script.stages == ["decide", "decide"]
            return
        result = observed(client, run, "completed")
        out = output(client, run)
        assert not result.get("reason") and out["text"] == "盐水静置 18 分钟。"
        (source,) = out["sources"]
        assert (source["material_id"], source["version"]) == (current.material_id, current.version)
        path = url + f"/materials/{current.material_id}/versions/{current.version}/units/1/view"
        params = dict(turn_id=run.rsplit("/", 1)[1], passage_id=source["passage_id"])
        assert "盐水静置 18 分钟。" in client.get(path, params=params).raise_for_status().text

    assert script.stages == ["decide", "decide", "verify"]
    for packet in script.packets[1:]:
        (hit,) = packet["passages"]
        assert (hit["material_id"], hit["version"], hit["page"]) == (
            current.material_id,
            current.version,
            1,
        )
        assert hit["text"] == source["quote"]
    first, decision, review = [req["messages"][0]["content"] for req in script.requests]
    assert "资料库锁定时" not in first
    for instruction in (decision, review):
        assert "本轮资料库锁定时" in instruction
        assert "不得按版本标识排序" in instruction
        assert "全局最新" in instruction and "锁定后" in instruction
        assert "事实仍须由原文支持" in instruction


def test_explicit_project_passage_does_not_imply_library_currency(tmp_path):
    from native_chat import from_passage
    from test_agent_loop import search
    from test_chat_tool_planning import setup

    pid, doc, _ = setup(tmp_path, "单链表的节点包含指针。")
    url = f"/api/projects/{pid}"

    def respond(packet):
        if not packet["tool_results"]:
            return call("read", "search_materials", query="单链表")
        return from_passage(packet)

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as client:
        run = submit_activity(client, url, search(doc))
        observed(client, run, "completed")
        assert output(client, run)["sources"][0]["version"] == doc["version"]
    assert script.stages == ["decide", "decide", "verify"]
    assert all("资料库锁定时" not in r["messages"][0]["content"] for r in script.requests)


@pytest.mark.parametrize(
    "scope,expected",
    [
        (dict(source_required=False), False),
        (dict(source_required=True, material_required=False), False),
        (dict(source_required=True), True),
        (dict(source_required=True, material_required=True), True),
    ],
)
def test_only_active_material_context_explains_version(scope, expected):
    from test_chat_tool_planning import scripted_model

    script = NativeResponder(lambda _: dict(text="ok", citations=[]))
    model = scripted_model(script)
    packet = dict(
        tool_protocol=4,
        passages=[dict(id="a", material_id="one", version="two")],
        **scope,
    )
    options = dict(max_tokens=1024, before_send=lambda: None, on_usage=lambda _: None)
    model.decide(dict(facts=packet), **options)
    model.stage("verify", packet | dict(claims=["ok"]), **options)
    assert script.stages == ["decide", "verify"]
    for request in script.requests:
        assert ("本轮资料库锁定时" in request["messages"][0]["content"]) is expected


def test_file_and_web_versions_do_not_identify_a_library_edition():
    from test_chat_tool_planning import scripted_model

    script = NativeResponder(lambda _: dict(text="ok", citations=[]))
    model = scripted_model(script)
    packet = dict(
        tool_protocol=4,
        source_required=True,
        passages=[dict(id="a", material_id="one"), dict(id="b", version="two")],
        tool_results=[
            dict(data=dict(kind="file", file_id="note", version=1)),
            dict(data=dict(kind="page", id="web", version="page-edition")),
        ],
    )
    options = dict(max_tokens=1024, before_send=lambda: None, on_usage=lambda _: None)
    model.decide(dict(facts=packet), **options)
    model.stage("verify", packet | dict(claims=["ok"]), **options)
    assert script.stages == ["decide", "verify"]
    assert all("资料库锁定时" not in r["messages"][0]["content"] for r in script.requests)


def _notice(root, last="请提前到场。", *, first="禁止携带酒精。"):
    from study_route.app import create_app
    from study_route.source_library import catalog, selection

    create_app(root)
    with closing(connect(root)) as db, db:
        pid = catalog.home(db)
        lid = catalog.create(db, "announcements")
        selection.set_defaults(db, pid, [lid])
        doc = editions.put(db, root, lid, "notice.pdf", pdf_bytes(first, last))
    return f"/api/projects/{pid}", lid, doc


@pytest.mark.parametrize("order,answers", [((1, 2), True), ((2, 1), True), ((1, 2), False)])
def test_partial_page_answer_still_needs_review(tmp_path, order, answers):
    from native_chat import from_passage

    quote = "集合地点在图书馆门口。"
    url, _, doc = _notice(tmp_path, first=quote, last="")
    question = "看通知前两页，能确认在哪里集合吗？" if answers else "只看通知第 2 页，在哪里集合？"

    def respond(packet):
        results = packet["tool_results"]
        if not results:
            return call("find", "kb_files", name="notice")
        (book,) = results[0]["data"]["files"]
        if len(results) <= len(order):
            page = order[len(results) - 1]
            return call(f"p{page}", "read_material_page", material_id=book["id"], page=page)
        return from_passage(packet) | {"partial": True}

    def verify(packet):
        (hit,) = packet["passages"]
        assert (hit["material_id"], hit["version"], hit["page"]) == (
            doc.material_id,
            doc.version,
            1,
        )
        assert packet["current"] == question and packet["claims"] == [quote]
        assert packet["citations"] == [dict(passage_id=hit["id"], quote=quote)]
        # A true fact from page 1 need not answer a question restricted to page 2.
        check = dict(claim=0, verdict="supported", sources=[0])
        return dict(answers_question=answers, partial=True, checks=[check])

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("meeting", question))
        result = observed(client, run, "completed")
        reply = output(client, run)
    assert script.stages.count("verify") == 1
    if not answers:
        assert not reply["sources"] and quote not in reply["text"]
        return
    assert result["reason"] == "partial" and quote in reply["text"]
    (source,) = reply["sources"]
    assert (source["page"], source["quote"]) == (1, quote)


def _notice_script(
    reads, text, *, answers=True, source=0, quote=None, marked=False, on_verify=None
):
    def respond(packet):
        pos = len(packet["tool_results"])
        if pos < len(reads):
            doc, page = reads[pos]
            return call(str(pos), "read_material_page", material_id=doc.material_id, page=page)
        hit = packet["passages"][source]
        return dict(text=text, citations=[dict(passage_id=hit["id"], quote=quote or hit["text"])])

    def verify(packet):
        if on_verify:
            on_verify(packet)
        check = dict(claim=0, verdict="supported", sources=[0])
        if marked:
            check["requires_full_scope"] = True
        return dict(answers_question=answers, checks=[check])

    return NativeResponder(respond, verify=verify)


@pytest.mark.parametrize(
    "question,pages,text,answers,accepted",
    [
        ("这份通知有没有写返程车次", (1, 2), "没有写返程车次。", True, True),
        ("查清返程车次", (1, 2), "没有写返程车次。", False, False),
        ("这份通知有没有写返程车次", (1,), "没有写返程车次。", True, False),
        ("第 1 页有没有列出车次", (1,), "第 1 页未列出车次。", True, True),
        ("通读全文，包括第 1 页", (1,), "全文没有提及车次。", True, False),
        ("第 1 页是否提到车次", (1,), "整份通知未提及车次。", True, False),
        ("这份通知允许携带酒精吗", (1,), "禁止携带酒精。", True, True),
        ("other.pdf 有没有列出车次", (1, 2), "未列出车次。", True, False),
        ("第 2 页是否提到车次", (1, 2), "第 2 页未写明车次。", True, False),
        ("请核实车次信息", (1,), "通知中没有车次信息。", True, False),
        ("请核实车次信息", (1,), "通知并未明确返程车次。", True, False),
        ("请核实 notice.pdf", (1, 2), "other.pdf 未提及车次。", True, False),
        ("Check page 1 for tickets", (1,), "No mention of tickets.", True, True),
        ("Check page 1 for tickets and 2 for fares", (1,), "No mention of tickets.", True, False),
        ("Check page 1 for tickets", (1,), "No mention of tickets on page 1 or on 2.", True, False),
        ("Check page 1 for 2 tickets and 3 meals", (1,), "No mention of meals.", True, True),
        ("Check page 1 for G820 and A12", (1,), "No mention of G820 or A12.", True, True),
        ("Check page 1 for train G820", (1,), "No mention of G820.", True, True),
        ("Does page 1 mention 2027?", (1,), "No mention of 2027 on page 1.", True, True),
        ("第 1 页是否提到 2027 年？", (1,), "第 1 页未提及 2027 年。", True, True),
        ("Check page 1 for train G820", (1,), "No mention on page 1 and 2.", True, False),
        ("Check page 1-2 for tickets", (1,), "No mention of tickets.", True, False),
    ],
)
def test_notice_absence_needs_whole_scope(tmp_path, question, pages, text, answers, accepted):
    url, _, doc = _notice(tmp_path)
    script = _notice_script([(doc, i) for i in pages], text, answers=answers)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("notice", question))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert script.stages == ["decide"] * (len(pages) + 1) + ["verify"]
        assert [p["page"] for p in script.packets[-1]["passages"]] == list(pages)
        if accepted:
            assert not result.get("reason") and out["text"] == text
            (source,) = out["sources"]
            assert source["page"] == 1 and source["version"] == doc.version
            path = url + f"/materials/{doc.material_id}/versions/{doc.version}/units/1/view"
            params = dict(turn_id=run.rsplit("/", 1)[1], passage_id=source["passage_id"])
            assert "禁止携带酒精" in client.get(path, params=params).raise_for_status().text
        else:
            assert result["reason"] == "unverified_evidence"
            assert text not in out["text"] and not out["sources"]


@pytest.mark.parametrize(
    "claim,direct",
    [
        ("通知全文未提供返程车次。", False),
        ("The notice omits the return train number.", False),
        ("主办方未提供午餐。", True),
        ("The tour omits the museum.", True),
    ],
)
def test_notice_omission_requires_coverage_unless_quoted(tmp_path, claim, direct):
    first = claim if direct else "请提前到场。"
    url, _, doc = _notice(tmp_path, "返程车次为 G820。", first=first)
    script = _notice_script([(doc, 1)], claim)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("notice", "通知有哪些安排？"))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert script.stages == ["decide", "decide", "verify"]
        if direct:
            assert not result.get("reason") and out["text"] == claim
            assert out["sources"][0]["page"] == 1
        else:
            assert result.get("reason") == "unverified_evidence"
            assert claim not in out["text"] and not out["sources"]


@pytest.mark.parametrize("read_last", [False, True])
def test_notice_absence_last_page_has_the_answer(tmp_path, read_last):
    url, _, doc = _notice(tmp_path, "返程车次为 G820。")
    reads = [(doc, 1), (doc, 2)] if read_last else [(doc, 1)]
    text = "返程车次为 G820。" if read_last else "通知未提及返程车次。"
    script = _notice_script(reads, text, source=-1)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("notice", "通知是否提到返程车次？"))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert "未提及" not in out["text"]
        if read_last:
            assert not result.get("reason") and "G820" in out["text"]
            (ref,) = out["sources"]
            assert (ref["material_id"], ref["version"], ref["page"]) == (
                doc.material_id,
                doc.version,
                2,
            )
            link = url + f"/materials/{doc.material_id}/versions/{doc.version}/units/2/view"
            params = dict(turn_id=run.rsplit("/", 1)[1], passage_id=ref["passage_id"])
            assert "G820" in client.get(link, params=params).raise_for_status().text
        else:
            assert result["reason"] == "unverified_evidence"


@pytest.mark.parametrize(
    "fault", ["same_name", "wrong_id", "different_documents", "issue", "read_error"]
)
def test_notice_absence_uncertain_original(tmp_path, monkeypatch, fault):
    from study_route.materials import library

    url, lid, doc = _notice(tmp_path)
    question = "notice.pdf 是否提及车次？"
    reads = [(doc, 1), (doc, 2)]
    with closing(connect(tmp_path)) as db, db:
        if fault in {"same_name", "different_documents", "wrong_id"}:
            other = editions.put(db, tmp_path, lid, "old/notice.pdf", pdf_bytes("Other", "G820"))
            if fault != "same_name":
                question = f"资料 {other.material_id} 是否提及车次？"
            if fault == "different_documents":
                reads = [(other, 1), (doc, 2)]
        elif fault == "issue":
            db.execute("UPDATE material_layouts SET issues=?", ('[{"page":2,"kind":"legacy"}]',))

    def after_review(packet):
        if fault == "read_error":

            def unavailable(*args, **kwargs):
                raise FileNotFoundError

            monkeypatch.setattr(library, "unit_contents", unavailable)

    script = _notice_script(reads, "这份通知没有写车次。", on_verify=after_review)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("notice", question))
        assert observed(client, run, "completed")["reason"] == "unverified_evidence"
        assert "没有写" not in output(client, run)["text"]
        assert script.stages == ["decide"] * 3 + ["verify"]


@pytest.mark.parametrize("tool", ["kb_files", "search_materials"])
def test_notice_absence_empty_search_or_directory(tmp_path, tool):
    url, _, _ = _notice(tmp_path)

    def respond(packet):
        if not packet["tool_results"]:
            args = {"query": "zxqvnonexistent"} if tool == "search_materials" else {}
            return call("read", tool, **args)
        return dict(text="通知没有写车次。", citations=[])

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("absent", "通知是否提及车次？"))
        result = observed(client, run, "completed")
        assert result.get("reason") and "没有写" not in output(client, run)["text"]
        assert "verify" not in script.stages


@pytest.mark.parametrize("change", ["replace", "revoke"])
def test_notice_absence_no_reuse_after_change(tmp_path, change):
    from study_route.source_library import selection

    url, lid, doc = _notice(tmp_path)

    def change_scope(packet):
        with closing(connect(tmp_path)) as db, db:
            if change == "replace":
                editions.put(db, tmp_path, lid, "notice.pdf", pdf_bytes("New", "G820"))
            else:
                selection.set_selection(db, url.split("/")[-1], "private-chat", "none", [])

    script = _notice_script([(doc, 1), (doc, 2)], "通知未提及车次。", on_verify=change_scope)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("change", "通知是否提及车次？"))
        phase = "failed" if change == "replace" else "interrupted"
        view = finish(client, url, run.rsplit("/", 1)[1], phase)
        if change == "replace":
            assert view["reason"] == "scope_changed"
        assert "未提及" not in str(view) and not view.get("sources")
        assert script.stages == ["decide"] * 3 + ["verify"]


@pytest.mark.parametrize("qualified", [True, False])
def test_notice_absence_marked_needs_unambiguous_identity(tmp_path, qualified):
    url, lid, doc = _notice(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        editions.put(db, tmp_path, lid, "other.txt", b"Another notice")
    question = "notice.pdf 是否给出车次？" if qualified else "这份通知有没有车次？"
    script = _notice_script([(doc, 1), (doc, 2)], "车次一栏空缺。", marked=True)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("marked", question))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert script.stages == ["decide"] * 3 + ["verify"]
        if qualified:
            assert not result.get("reason") and out["text"] == "车次一栏空缺。"
        else:
            assert result["reason"] == "unverified_evidence" and not out["sources"]


@pytest.mark.parametrize(
    "question,text",
    [
        ("检查结果如何？", "检查结果未见异常。"),
        ("Is lunch included?", "Lunch is not included."),
        ("Is lunch included in the price?", "Lunch is not included in the price."),
        ("Does the price include lunch?", "The price does not include lunch."),
    ],
)
def test_notice_absence_explicit_negative_does_not_need_other_pages(tmp_path, question, text):
    url, _, doc = _notice(tmp_path, text)
    script = _notice_script([(doc, 2)], text)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("direct", question))
        assert not observed(client, run, "completed").get("reason")
        assert output(client, run)["text"] == text
        assert script.stages == ["decide", "decide", "verify"]


@pytest.mark.parametrize("title", ["通知.pdf", "旧通知.pdf"])
def test_notice_absence_filename_boundary(tmp_path, title):
    url, lid, _ = _notice(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "通知.pdf", pdf_bytes("请提前到场。"))
        editions.put(db, tmp_path, lid, "旧通知.pdf", pdf_bytes("G820"))
    script = _notice_script([(doc, 1)], "没有写返程车次。")
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("title", f"请核对{title}有没有写返程车次。"))
        result = observed(client, run, "completed")
        if title == "通知.pdf":
            assert not result.get("reason") and "没有写" in output(client, run)["text"]
        else:
            assert result["reason"] == "unverified_evidence" and not output(client, run)["sources"]


def test_notice_absence_each_claim_needs_its_own_in_scope_quote(tmp_path):
    url, _, doc = _notice(tmp_path)

    def respond(packet):
        number = len(packet["tool_results"]) + 1
        if number <= 2:
            return call(str(number), "read_material_page", material_id=doc.material_id, page=number)
        return dict(
            text="第 1 页未说明返程安排。第 1 页没有写联系人。",
            citations=[dict(passage_id=p["id"], quote=p["text"]) for p in packet["passages"]],
        )

    script = NativeResponder(
        respond,
        verify=lambda p: dict(
            answers_question=True,
            checks=[dict(claim=i, verdict="supported", sources=[i]) for i in range(2)],
        ),
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("quote", "第 1 页是否说了返程安排和联系人？"))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert result["reason"] == "partial"
        assert "未说明返程安排" in out["text"] and "联系人" not in out["text"]
        assert [s["page"] for s in out["sources"]] == [1]
        assert script.stages == ["decide"] * 3 + ["verify"]


@pytest.mark.parametrize(
    "question,claim",
    [
        ("Check page 1 and 2 for tickets", "No mention of tickets."),
        ("I saw page 1. Does the notice mention tickets?", "No mention of tickets."),
        ("第 1 页是封面，通知有写返程车次吗？", "通知没有写返程车次。"),
        ("第 1 页是封面 通知有写返程车次吗？", "通知没有写返程车次。"),
        ("Page 1 is a cover does the notice mention tickets?", "No mention of tickets."),
        ("Does the notice cover tickets?", "Ticket details are not included in the notice."),
        ("Does the notice cover tickets?", "The notice does not include ticket details."),
        ("通知有没有写返程车次？", "通知未提返程车次。"),
    ],
)
def test_notice_absence_page_is_not_necessarily_the_scope(tmp_path, question, claim):
    url, _, doc = _notice(tmp_path, "Tickets: G820")
    script = _notice_script([(doc, 1)], claim)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("scope", question))
        result = observed(client, run, "completed")
        assert script.stages == ["decide", "decide", "verify"]
        assert result["reason"] == "unverified_evidence"
        assert claim not in output(client, run)["text"]


def test_available_library_does_not_require_evidence_for_ordinary_chat(tmp_path):
    url, _, _ = _notice(tmp_path)
    text = "你没有提到学习时长。建议先安排一次短练习。"
    script = NativeResponder(lambda _: dict(text=text, citations=[]))
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("general", "帮我安排今天的学习。"))
        result = observed(client, run, "completed")
        assert script.stages == ["decide"] and script.packets[0]["selected_materials"] == 1
        assert not result.get("reason") and output(client, run)["text"] == text


def test_notice_absence_cannot_join_two_versions_of_one_document(tmp_path, monkeypatch):
    from study_route.activities import tool_steps
    from study_route.materials import library

    url, lid, old = _notice(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        policy = scope.Policy(True, "test")
        allowed = scope.check(db, scope.pin(db, url.split("/")[-1], "s", policy), policy, "read")
        (prior,) = library.unit_contents(db, allowed, old.material_id, old.version, 2)
        doc = editions.put(db, tmp_path, lid, "notice.pdf", pdf_bytes("New page", "G820"))
    assert doc.material_id == old.material_id and doc.version != old.version
    fit = tool_steps.fit_packet
    mixed = []

    def splice(packet, stage, *, frozen=None):
        packet = fit(packet, stage, frozen=frozen)
        if stage == "verify":
            # Keep the real cited first page but substitute a stale, uncited last page.
            packet["passages"][1].update(id=prior["id"], text=prior["text"], version=old.version)
            mixed.extend((p["material_id"], p["page"], p["version"]) for p in packet["passages"])
        return packet

    monkeypatch.setattr(tool_steps, "fit_packet", splice)
    script = _notice_script([(doc, 1), (doc, 2)], "通知未提及车次。")
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("versions", "通知是否提及车次？"))
        result = observed(client, run, "failed")
        assert mixed == [(doc.material_id, 1, doc.version), (doc.material_id, 2, old.version)]
        assert result["reason"] == "scope_changed" and script.stages == ["decide"] * 3
        assert "未提及" not in str(result) and prior["text"] not in str(script.packets)


@pytest.mark.parametrize(
    "first,quote,accepted",
    [
        ("The notice does not include ticket details for children.", None, False),
        (
            "The notice does not include ticket details for children.",
            "The notice does not include ticket details",
            False,
        ),
        (
            "For children, the notice does not include ticket details.",
            "the notice does not include ticket details.",
            False,
        ),
        (
            "For children only: The notice does not include ticket details.",
            "The notice does not include ticket details.",
            False,
        ),
        (
            "Other terms apply. The notice does not include ticket details.",
            "The notice does not include ticket details.",
            True,
        ),
    ],
)
def test_notice_absence_exclusion_needs_complete_sentence(tmp_path, first, quote, accepted):
    last = "Call ahead." if accepted else "Adult tickets cost $12."
    url, _, doc = _notice(tmp_path, last, first=first)
    claim = "The notice does not include ticket details."
    script = _notice_script([(doc, 1)], claim, quote=quote)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(
            client, url, spec("conditions", "Does this notice include ticket details?")
        )
        result = observed(client, run, "completed")
        assert script.stages == ["decide", "decide", "verify"]
        assert script.packets[-1]["citations"][0]["quote"] == (quote or first)
        if accepted:
            assert not result.get("reason") and output(client, run)["text"] == claim
        else:
            assert result["reason"] == "unverified_evidence" and not output(client, run)["sources"]


@pytest.mark.parametrize(
    "claim,marked,expected",
    [
        ("物料表列了 P75，但没有注明它的部件名。", None, None),
        ("物料表列了 P75，但没有注明它的部件名。", True, "unverified_evidence"),
        ("手册列了 P75，但没有注明它的售价。", False, "unverified_evidence"),
        ("物料表列了 P75，但手册未列明售价。", None, "unverified_evidence"),
        ("notice.pdf 中列了 P75，但没有注明它的售价。", None, "unverified_evidence"),
        ("物料表中的 P75 在资料库原文中未注明售价。", False, "unverified_evidence"),
        ("物料表中的 P75 在讲义中未注明售价。", None, "unverified_evidence"),
        (f"物料表中的 P75 在原件 {'f' * 32} 中未注明售价。", None, "unverified_evidence"),
        (f"物料表中的 P75 在版本 {'d' * 64} 中未注明售价。", False, "unverified_evidence"),
        ("物料表列了 P75，但没有注明它的部件名。手册未列明售价。", False, "partial"),
    ],
)
def test_notice_absence_in_supplied_text_is_not_silence_in_source(
    tmp_path, claim, marked, expected
):
    first = "清单：A10、P75、Q7。A10 是电池，P75 是灯泡，Q7 是灯座。"
    url, _, doc = _notice(tmp_path, "P75 售价为五元。", first=first)
    question = (
        "用手册核对物料表，找出漏填内容。下面是我的物料表全文。\n"
        "清单：A10、P75、Q7。\nA10 是电池，Q7 是灯座。"
    )
    script = _notice_script([(doc, 1)], claim)

    def verify(packet):
        checks = [
            dict(claim=i, verdict="supported", sources=[0]) for i in range(len(packet["claims"]))
        ]
        if marked is not None:
            for check in checks:
                check["requires_full_scope"] = marked
        return dict(answers_question=True, checks=checks)

    script.verify = verify
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("compare", question))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert script.stages == ["decide", "decide", "verify"]
        assert script.packets[-1]["current"] == question
        assert [p["page"] for p in script.packets[-1]["passages"]] == [1]
        assert result.get("reason") == expected
        if expected == "unverified_evidence":
            assert claim not in out["text"] and not out["sources"]
        else:
            assert "物料表列了 P75，但没有注明它的部件名。" in out["text"]
            assert "售价" not in out["text"]
            assert [s["quote"] for s in out["sources"]] == [first]
