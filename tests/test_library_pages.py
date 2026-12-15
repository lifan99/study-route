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


def _notice(root, last="请提前到场。"):
    from study_route.app import create_app
    from study_route.source_library import catalog, selection

    create_app(root)
    with closing(connect(root)) as db, db:
        pid = catalog.home(db)
        lid = catalog.create(db, "announcements")
        selection.set_defaults(db, pid, [lid])
        doc = editions.put(db, root, lid, "notice.pdf", pdf_bytes("禁止携带酒精。", last))
    return f"/api/projects/{pid}", lid, doc


def _notice_script(reads, text, *, answers=True, source=0, marked=False, on_verify=None):
    def respond(packet):
        pos = len(packet["tool_results"])
        if pos < len(reads):
            doc, page = reads[pos]
            return call(str(pos), "read_material_page", material_id=doc.material_id, page=page)
        hit = packet["passages"][source]
        return dict(text=text, citations=[dict(passage_id=hit["id"], quote=hit["text"])])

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


@pytest.mark.parametrize("fault", ["same_name", "wrong_id", "mixed", "issue", "read_error"])
def test_notice_absence_uncertain_original(tmp_path, monkeypatch, fault):
    from study_route.materials import library

    url, lid, doc = _notice(tmp_path)
    question = "notice.pdf 是否提及车次？"
    reads = [(doc, 1), (doc, 2)]
    with closing(connect(tmp_path)) as db, db:
        if fault in {"same_name", "mixed", "wrong_id"}:
            other = editions.put(db, tmp_path, lid, "old/notice.pdf", pdf_bytes("Other", "G820"))
            if fault != "same_name":
                question = f"资料 {other.material_id} 是否提及车次？"
            if fault == "mixed":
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


def test_notice_absence_explicit_negative_does_not_need_other_pages(tmp_path):
    url, _, doc = _notice(tmp_path, "检查结果未见异常。")
    script = _notice_script([(doc, 2)], "检查结果未见异常。")
    with chat_client(tmp_path, url, script=script) as client:
        run = submit_activity(client, url, spec("direct", "检查结果如何？"))
        assert not observed(client, run, "completed").get("reason")
        assert output(client, run)["text"] == "检查结果未见异常。"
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
