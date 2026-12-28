"""Public chat requests with an isolated worker, scripted native model and real stores."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, output
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript, setup
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_tool_effects import choice
from test_workspace_files import base, endpoint, item, seed

from study_route.agent.completion import verify_edit
from study_route.db import connect
from study_route.materials import editions
from study_route.runtime.file_requests import literal_edit


@pytest.mark.parametrize(
    "mode",
    [
        "append",
        "save_as",
        "wrong",
        "duplicate",
        "extra",
        "extra_lf",
        "overwrite_lf",
        "two_lf",
        "space_lf",
        "wrong_lf",
        "plain",
        "at_end",
        "wrong_end",
        "separate",
        "joined",
        "no_lf",
    ],
)
def test_saved_change_survives_uncertain_model_review(tmp_path, mode):
    copy = mode in ("save_as", "extra_lf", "overwrite_lf", "two_lf", "space_lf", "wrong_lf")
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    name = "笔记.md"
    original = "第二条\n" if mode in ("duplicate", "plain") else "第一条\n"
    if mode in ("separate", "joined"):
        original = original.rstrip("\n")
    fid = seed(tmp_path, pid, name, original)
    prompt = (
        "新建《笔记.md》，内容就写“第二条”。"
        if copy
        else "请在笔记.md 末尾只加一行“第二条”，别重复前面的内容，最后保留换行。"
    )
    if mode == "extra":
        prompt += "再解释一下原因。"
    if mode == "plain":
        prompt = '向笔记.md追加一行"第二条"。'
    if mode in ("at_end", "wrong_end"):
        prompt = "向《笔记.md》末尾追加一行“第二条”。"
    content = {
        "wrong_end": "第三条\n",
        "wrong": "第三条\n",
        "save_as": "第二条",
        "two_lf": "第二条\n\n",
        "space_lf": "第二条 \n",
        "wrong_lf": "第三条\n",
        "plain": "第二条",
        "no_lf": "第二条",
        "separate": "\n第二条\n",
    }.get(mode, "第二条\n")
    change = call(
        "save",
        "write_file",
        operation="overwrite" if mode == "overwrite_lf" else "create" if copy else "append",
        path=name,
        content=content,
    )
    partial = answer(
        dict(
            text="未核实。",
            partial=True,
            citations=[],
            review=dict(items=[dict(quote=prompt, status="partial")], missing=[]),
        )
    )
    first = [] if copy else [call("read", "read_file", file_id=fid, version=1)]
    script = NativeScript([*first, change, partial, partial])
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("confirm", prompt))
        pending = observed(client, run, "waiting")["chat_runtime"]["pending"]
        expected = "第二条" if mode in ("extra_lf", "overwrite_lf") else content
        if copy:
            assert pending["preview"]["content"] == expected
        client.post(
            run + "/tool-response", json=choice(pending, "save_as" if copy else "approve")
        ).raise_for_status()
        page = observed(client, run, "completed")
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["can_open"]
        if copy:
            assert receipt["file_id"] != fid
            assert client.get(item(pid, fid, 1)).text == original
        saved = client.get(item(pid, receipt["file_id"], receipt["version"])).raise_for_status()
        assert saved.text == ("" if copy else original) + expected
        text = output(client, run)["text"]
        if mode in ("save_as", "extra_lf", "overwrite_lf", "append", "plain", "at_end", "separate"):
            assert ("另存" if copy else "追加") in text, text
            if copy:
                assert "笔记-2.md" in text
            assert "未核实" not in text and not page.get("reason")
            assert len(script.requests) == len(first) + 1
        else:
            assert page.get("reason") == "partial", text
            assert "已保存" in text, text
            assert ("尚未核实" if mode == "extra" else "未满足") in text, text
            if mode == "extra":
                assert original.strip() not in str(script.requests[len(first) + 1 :])


def test_already_approved_literal_with_extra_lf_still_fails_verification():
    edit = literal_edit("新建《笔记.md》，内容就写“第二条”。")
    result = verify_edit(edit, "笔记-2.md", "第二条\n", "第二条\n")
    assert result.reason == "partial"
    assert "已保存" in result.text and "未满足" in result.text


@pytest.mark.parametrize(
    "trailer,verdict,expected",
    [
        ("两版分别如下：", "unrelated", None),
        ("两版分别如下：", "unknown", "partial"),
        ("补充说明如下：必须保存 90 天。", "unrelated", "partial"),
        ("必须保存 90 天，详见如下：", "unrelated", "partial"),
        ("必须逐级审批。", "unrelated", "partial"),
        ("相关说明并未提到所需原因。", "unrelated", "partial"),
        ("不得对外发布。", "unrelated", "partial"),
        ("Keep for 90 days.", "unrelated", "partial"),
        ("遗漏编号为 R51。", "unrelated", "partial"),
        ("网页原文另有解释。", "unrelated", "partial"),
    ],
)
def test_omitted_comment_does_not_hide_an_unverified_claim(tmp_path, trailer, verdict, expected):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "policy.txt", b"Keep for 30 days.")
    steps = iter([request_tool("read_material_page", material_id=doc.material_id, page=1), None])

    def draft(packet):
        return dict(
            text="Keep for 30 days. " + trailer,
            citations=[dict(passage_id=packet["passages"][0]["id"], quote="Keep for 30 days.")],
        )

    def verify(packet):
        return dict(
            answers_question=True,
            checks=[
                dict(claim=i, verdict=verdict if i else "supported", sources=[] if i else [0])
                for i, _ in enumerate(packet["claims"])
            ],
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("trailer", "按 policy.txt 说明保留期限。"))
        page = observed(client, run, "completed")
        assert page.get("reason") == expected
        delivered = output(client, run)
        assert "Keep for 30 days." in delivered["text"] and trailer not in delivered["text"]
        assert len(delivered["sources"]) == 1


@pytest.mark.parametrize(
    "case",
    [
        "recorded",
        "counted",
        "spaced_count",
        "spaced_wrong",
        "extra_action",
        "wrong_count",
        "extra_quantity",
        "unverified_action",
        "preface",
        "draft_gap",
        "review_gap",
        "missing_reason",
        "unused_source",
        "source_bound",
        "scope",
        "contradicted",
    ],
)
def test_comparison_preserves_coverage_after_pruning(tmp_path, case):
    pid, lid, _ = setup_library(tmp_path)
    quotes = ("初稿建议备份保留 7 天。", "修订稿建议备份保留 30 天。")
    with closing(connect(tmp_path)) as db, db:
        docs = [
            editions.put(db, tmp_path, lid, name, quote.encode())
            for name, quote in zip(("旧版.txt", "新版.txt"), quotes, strict=True)
        ]
    steps = iter(
        [request_tool("read_material_page", material_id=doc.material_id, page=1) for doc in docs]
        + [None]
    )
    prompt = "两个版本的备份说明是不是给了不同的保留期限？两份都帮我标清出处，别替我决定用哪份。"
    core = "是的，两个版本的备份说明给出的保留期限不同：初稿建议备份保留 7 天，修订稿建议备份保留 30 天。"
    note = "两处出处已分别标注；具体采用哪一版，由你决定。"
    if case in ("review_gap", "draft_gap", "missing_reason"):
        prompt = "两个版本的备份保留期限分别是多少？还要说明为何改动。"
    if case == "counted":
        note = "两份都列出，以备核对，我不替你选定采用哪一份。"
    if case == "spaced_count":
        note = "这 2 份资料均已标明来源，具体采用哪一份由你决定。"
    if case == "spaced_wrong":
        note = "这 三 份资料均已标明来源。"
    if case == "extra_action":
        note = "两份都列出，已提交给审核人。"
    if case == "wrong_count":
        note = "三份都列出，以备核对。"
    if case == "extra_quantity":
        note = "两份都列出，请再保留一份。"
    if case == "unverified_action":
        note = "两份都提交给审核人了。"
    if case == "unused_source":
        core = quotes[0]
    if case == "preface":
        note = "为了阅读方便，先列出差异。"
    claims = [note, core] if case == "preface" else [core, note]
    if case == "missing_reason":
        claims = [core]

    def draft(packet):
        by_text = {p["text"]: p["id"] for p in packet["passages"]}
        return dict(
            text="".join(claims),
            citations=[dict(passage_id=by_text[q], quote=q) for q in quotes],
            partial=case == "draft_gap",
        )

    def verify(packet):
        assert packet["claims"] == claims
        checks = []
        for index, claim in enumerate(claims):
            if claim == core:
                sources = [0] if case == "unused_source" else [0, 1]
                checks.append(dict(claim=index, verdict="supported", sources=sources))
            else:
                checks.append(
                    dict(
                        claim=index,
                        verdict="contradicted" if case == "contradicted" else "unrelated",
                        sources=[1] if case == "source_bound" else [],
                        requires_full_scope=case == "scope",
                    )
                )
        review = dict(answers_question=True, checks=checks)
        if case != "recorded":  # The recorded reply predated the coverage flag.
            review["partial"] = case in ("review_gap", "missing_reason")
        return review

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("editions", prompt))
        page = observed(client, run, "completed")
        out = output(client, run)
        assert core in out["text"] and note not in out["text"]
        assert [src["quote"] for src in out["sources"]] == list(
            quotes[:1] if case == "unused_source" else quotes
        )
        assert page.get("reason") == (
            None if case in ("recorded", "counted", "spaced_count", "preface") else "partial"
        )
        assert script.stages == ["decide"] * 3 + ["verify"]
        assert "partial" in script.systems[-1]


@pytest.mark.parametrize(
    "variant", ["complete", "explicit", "mixed", "ambiguous", "incomplete", "other"]
)
def test_cross_document_omission_requires_each_full_named_source(tmp_path, variant):
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        first = editions.put(db, tmp_path, lid, "审查单.txt", b"R14 R15")
        second = editions.put(
            db,
            tmp_path,
            lid,
            "工单表.pdf",
            pdf_bytes("R14 R51", "R15") if variant == "incomplete" else pdf_bytes("R14 R51"),
        )
        if variant == "ambiguous":
            editions.put(db, tmp_path, lid, "工单表.md", b"R14 R15")
    steps = iter(
        [
            request_tool("read_material_page", material_id=doc.material_id, page=1)
            for doc in (first, second)
        ]
        + [None]
    )

    def draft(packet):
        return dict(
            text="两份都有 R14。工单表没有列出 R15。"
            + ("需要加签。" if variant == "mixed" else ""),
            citations=[dict(passage_id=p["id"], quote=p["text"]) for p in packet["passages"]],
        )

    def verify(packet):
        return dict(
            answers_question=True,
            checks=[
                dict(claim=i, verdict="supported", sources=[0, 1], requires_full_scope=bool(i))
                for i in (0, 1)
            ]
            + ([dict(claim=2, verdict="unknown", sources=[])] if variant == "mixed" else []),
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    with chat_client(tmp_path, base(pid), script=script) as client:
        names = {"explicit": "审查单.txt和工单表.pdf", "other": "审查单.txt和旧工单表.pdf"}.get(
            variant, "审查单和工单表"
        )
        run = submit(client, base(pid), spec("compare", f"请核对{names}，指出工单表缺少的编号。"))
        page = observed(client, run, "completed")
        out = output(client, run)
        assert "两份都有 R14" in out["text"]
        assert len(out["sources"]) == 2
        assert ("没有列出 R15" in out["text"]) == (variant in ("complete", "explicit", "mixed"))
        assert "需要加签" not in out["text"]
        assert page.get("reason") == (None if variant in ("complete", "explicit") else "partial")


@pytest.mark.parametrize(
    "joiner,copy,second,target",
    [
        ("，并新建", False, False, "其他.md"),
        ("。并新建", True, False, "其他.md"),
        ("，再新建", True, False, "其他.md"),
        ("，并新建", True, True, "其他.md"),
        ("，并新建", True, False, "晨读-2.md"),
    ],
)
def test_every_requested_file_needs_its_own_receipt(tmp_path, joiner, copy, second, target):
    pid, _, _ = setup(tmp_path, None)
    original = seed(tmp_path, pid, "晨读.md", "原文") if copy else None
    prompt = f"新建《晨读.md》，内容就写“背诵第二段”{joiner}《{target}》，也写“背诵第二段”。"
    # The model claims both files even when only the first write was submitted.
    review = dict(revision=1, items=[dict(quote=prompt, status="done")], missing=[])
    claim = "两份文件都已保存。"
    paths = ["晨读.md", target] if second else ["晨读.md"]
    script = NativeScript(
        [
            *[
                call(f"save-{i}", "write_file", operation="create", path=path, content="背诵第二段")
                for i, path in enumerate(paths)
            ],
            answer(dict(text=claim, citations=[], partial=False, review=review)),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("save-both", prompt))
        for i, path in enumerate(paths):
            card = observed(client, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["target"] == path
            action = "save_as" if copy and i == 0 else "approve"
            client.post(
                run + "/tool-response", json=choice(card, action) | {"command_id": f"file-{i}"}
            ).raise_for_status()
        result = observed(client, run, "completed")
        receipts = result["chat_runtime"]["effects"]
        expected = ["晨读-2.md" if copy else "晨读.md", *paths[1:]]
        assert [r["target"] for r in receipts] == expected
        assert len({r["file_id"] for r in receipts}) == len(expected)
        for receipt in receipts:
            assert receipt["version"] == 1
            assert (
                client.get(item(pid, receipt["file_id"], 1)).raise_for_status().text == "背诵第二段"
            )
        if original:
            assert client.get(item(pid, original)).raise_for_status().text == "原文"
        assert result.get("reason") == (None if second else "partial")
        text = output(client, run)["text"]
        assert (claim in text) is second
        if not second and target != "晨读-2.md":
            assert "已核实保存 1 份文件" in text and "另有 1 份尚未确认保存" in text
        assert len(script.requests) == len(paths) + 1


@pytest.mark.parametrize(
    "last_command,count,collision",
    [
        ("然后再新建", 0, False),
        ("然后再新建", 2, False),
        ("接着再请帮我新建", 2, False),
        ("然后再新建", 3, False),
        ("然后再将结果保存为", 2, False),
        ("然后再将结果保存为", 3, False),
        ("然后再将结果另存为", 2, False),
        ("然后再把结果也另存为", 2, False),
        ("然后再把结果也另存为", 3, False),
        ("然后再将 结果另存为", 2, False),
        ("然后再将 结果另存为", 3, False),
        ("然后再将结果另存为", 3, False),
        ("然后再将结果 保存为", 2, False),
        ("然后再将结果 保存为", 3, False),
        ("然后再新建", 3, True),
        ("然后再新建", 3, "reject"),
    ],
)
def test_chained_file_requests_need_all_three_receipts(tmp_path, last_command, count, collision):
    claim = "三份文件都已保存。"
    text = _three_files(tmp_path, last_command, count, collision, claim)
    assert (claim in text) is (count == 3 and collision != "reject")


@pytest.mark.parametrize(
    "last_command,count,collision,claim",
    [
        ("还要新建", 2, False, "三份文件都已保存。"),
        ("并且还要新建", 2, False, "三份文件都已保存。"),
        ("还需要新建", 3, False, "三份文件均未保存。"),
        ("然后再新建", 3, False, "三份文件均未保存。"),
        ("然后再新建", 3, "reject", "三份文件都已生成。"),
        ("然后再新建", 3, "reject", "已生成三份文件。"),
        ("另外也要新建", 2, False, "三个文件都已保存。"),
        ("然后再新建", 3, False, "四份文件都已保存。"),
    ],
    ids=[
        "additional",
        "compound",
        "need",
        "false-denial",
        "false-generation",
        "prefix",
        "also",
        "wrong-number",
    ],
)
def test_multiple_file_report_follows_receipts(tmp_path, last_command, count, collision, claim):
    text = _three_files(tmp_path, last_command, count, collision, claim)
    assert claim not in text
    if count == 3 and not collision:
        assert "已核实保存 3 份文件" in text


@pytest.mark.parametrize("collision", [False, "reject"])
def test_multi_file_report_keeps_independent_content(tmp_path, collision):
    content = "建议先读前两篇。"
    report = "文件已生成。" if collision else "没能保存文件。"
    text = _three_files(tmp_path, "还要新建", 3, collision, report + content)
    assert content in text and report not in text
    if not collision:
        assert "已核实保存 3 份文件" in text


@pytest.mark.parametrize(
    "claim,keep",
    [
        ("文件已保存。复习范围尚未覆盖第三章。", "复习范围尚未覆盖第三章。"),
        ("甲乙已保存，丙失败了。", ""),
    ],
    ids=["chapter", "separate-status"],
)
def test_receipt_summary_distinguishes_content_from_file_status(tmp_path, claim, keep):
    text = _three_files(tmp_path, "还要新建", 3, False, claim)
    assert text == "已核实保存 3 份文件。" + ("\n" + keep if keep else "")


def _three_files(tmp_path, last_command, count, collision, claim):
    pid, _, _ = setup(tmp_path, None)
    if collision:
        seed(tmp_path, pid, "丙.md", "旧正文")
    prompt = f"新建《甲.md》和《乙.md》，{last_command}《丙.md》。"
    review = dict(revision=1, items=[dict(quote=prompt, status="done")], missing=[])
    paths = ["甲.md", "乙.md", "丙.md"][:count]
    script = NativeScript(
        [
            *[
                call(f"file-{i}", "write_file", operation="create", path=path, content=path)
                for i, path in enumerate(paths)
            ],
            answer(dict(text=claim, citations=[], partial=False, review=review)),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("save-three", prompt))
        for i, path in enumerate(paths):
            card = observed(client, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["target"] == path
            decision = "reject" if collision == "reject" and i == 2 else "approve"
            client.post(
                run + "/tool-response", json=choice(card, decision) | {"command_id": f"ok-{i}"}
            ).raise_for_status()
        result = observed(client, run, "completed")
        receipts = result["chat_runtime"].get("effects", [])
        rejected = collision == "reject"
        assert [r["target"] for r in receipts] == (paths[:2] if rejected else paths)
        files = client.get(endpoint(pid)).raise_for_status().json()["files"]
        assert sorted(f["path"] for f in files) == sorted(paths)
        for receipt in receipts:
            version = 2 if collision and receipt["target"] == "丙.md" else 1
            assert receipt["version"] == version
            assert client.get(item(pid, receipt["file_id"], version)).text == receipt["target"]
        complete = count == 3 and not rejected
        assert result.get("reason") == (None if complete else "partial")
        text = output(client, run)["text"]
        if rejected:
            last = next(f for f in files if f["path"] == "丙.md")
            assert client.get(item(pid, last["file_id"], 1)).raise_for_status().text == "旧正文"
            assert "已核实保存 2 份文件" in text and "取消" in text
        if count == 0:
            assert "没有保存" in text or "未保存" in text, text
        if count == 2:
            assert "已核实保存 2 份文件" in text and "另有 1 份尚未确认保存" in text
        return text


@pytest.mark.parametrize(
    "prompt,targets",
    [
        ("新建《摘录.md》。", ["摘录.md"]),
        ("保存为《摘录.md》，并不要保存为《乙.md》。", ["摘录.md"]),
        ("新建《摘录.md》并不要新建《乙.md》。", ["摘录.md"]),
        ("新建《甲.md》和《摘录.md》。", ["甲.md", "摘录.md"]),
        ("新建《摘录.md》和《乙.md》，然后再新建《丙.md》。", ["摘录.md", "乙.md", "丙.md"]),
        ("新建《甲.md》、《引用原文.txt》以及《例子.md》。", ["甲.md", "引用原文.txt", "例子.md"]),
    ],
)
@pytest.mark.parametrize("complete", [False, True])
def test_delivery_names_containing_indirect_words_need_individual_receipts(
    tmp_path, prompt, targets, complete
):
    pid, _, _ = setup(tmp_path, None)
    paths = targets if complete else targets[2:]
    claim = "所有文件都已保存。"
    review = dict(revision=1, items=[dict(quote=prompt, status="done")], missing=[])
    script = NativeScript(
        [
            *[
                call(f"save-{i}", "write_file", operation="create", path=path, content=path)
                for i, path in enumerate(paths)
            ],
            answer(dict(text=claim, citations=[], partial=False, review=review)),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("named-outputs", prompt))
        for i, path in enumerate(paths):
            card = observed(client, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["target"] == path
            client.post(
                run + "/tool-response", json=choice(card, "approve") | {"command_id": f"ok-{i}"}
            ).raise_for_status()
        result = observed(client, run, "completed")
        receipts = result["chat_runtime"].get("effects", [])
        assert [r["target"] for r in receipts] == paths
        for receipt in receipts:
            saved = client.get(item(pid, receipt["file_id"], 1)).raise_for_status()
            assert saved.text == receipt["target"]
        assert result.get("reason") == (None if complete else "partial")
        text = output(client, run)["text"]
        assert (claim in text) is complete
        if not complete:
            if paths:
                assert "已核实保存 1 份文件" in text and "另有 2 份尚未确认保存" in text
            else:
                assert "没有保存" in text or "未保存" in text


@pytest.mark.parametrize(
    "prompt",
    [
        "新建《摘录.md》并非要求。",
        "新建《摘录.md》和《乙.md》并非要求。",
        "新建《甲.md》 并非要求。",
    ],
)
def test_disclaimed_file_names_do_not_create_a_save_obligation(tmp_path, prompt):
    pid, _, _ = setup(tmp_path, None)
    reply = "好的，无需创建文件。"
    review = dict(revision=1, items=[dict(quote=prompt, status="done")], missing=[])
    script = NativeScript([answer(dict(text=reply, citations=[], review=review))])
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("disclaimed-outputs", prompt))
        result = observed(client, run, "completed")
        assert not result.get("reason")
        assert not result["chat_runtime"].get("effects")
        assert output(client, run)["text"] == reply


@pytest.mark.parametrize(
    "case", ["scoped", "different", "no_quote", "rejected", "contradiction", "clean"]
)
def test_saved_source_survives_only_as_attributed_evidence(tmp_path, case):
    """A file's exact, independently verified source can outlive an overbroad summary."""
    from native_chat import NativeResponder
    from test_group_execution import batch

    pid, lid, _ = setup_library(tmp_path)
    title = "学习策略.pdf"
    quote = "间隔复习时逐步拉长复习间隔。"
    path = "复习卡.md"
    prompt = "按本区的复习卡格式整理资料里的间隔复习原则，带上出处，保存为《复习卡.md》。"
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, title, pdf_bytes(quote))
    original = "资料中的间隔复习原则只有一条：" + quote
    explanation = "卡片按本区约定，先写自测，再写答案，并在答案处标出出处，即该资料第1页。"
    if case == "no_quote":
        original = "资料中只有一个做法：逐渐拉开复习时间。"

    def respond(packet):
        if not packet["tool_results"]:
            return batch(
                call("search", "search_materials", query="间隔复习"), call("list", "list_files")
            )
        hit = next(p for p in packet["passages"] if quote in p["text"])
        ref = dict(passage_id=hit["id"], quote=quote)
        if len(script.requests) == 2:
            return call(
                "save",
                "write_file",
                path=path,
                operation="create",
                content="# 间隔复习卡\n\n## 自测\n间隔复习时，应如何调整复习间隔？\n\n## 答案\n复习间隔应逐步拉长。[1]\n",
                citations=[ref],
            )
        if case == "different":
            ref["quote"] = "逐步拉长复习间隔。"
        return dict(text=quote if case == "clean" else original + explanation, citations=[ref])

    def verify(packet):
        if case == "clean":
            assert packet["claims"] == [quote]
            return dict(
                answers_question=True,
                partial=False,
                answer_basis=[0],
                checks=[dict(claim=0, sources=[0], verdict="supported")],
            )
        assert packet["claims"] == [original, explanation]
        return dict(
            answers_question=True,
            partial=True,
            answer_basis=[],
            checks=[
                dict(
                    claim=0,
                    sources=[0],
                    verdict="unknown" if case == "rejected" else "supported",
                    requires_full_scope=True,
                ),
                dict(
                    claim=1,
                    sources=[0] if case == "contradiction" else [],
                    verdict="contradicted" if case == "contradiction" else "unknown",
                ),
            ],
        )

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("card-source", prompt))
        pending = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert pending["preview"]["target"] == path
        client.post(run + "/tool-response", json=choice(pending)).raise_for_status()
        status = observed(client, run, "completed")
        (receipt,) = status["chat_runtime"]["effects"]
        content = client.get(item(pid, receipt["file_id"], 1)).raise_for_status().text
        assert content == pending["preview"]["content"] and quote in content
        assert script.stages == ["decide"] * 3 + ["verify"]
        # A real receipt, never the plan or draft, may inform the final answer.
        assert [
            any(f["kind"] == "effect" and f["status"] == "applied" for f in p["verified"])
            for p in script.packets
        ] == [False, False, True, True]
        reply = output(client, run)
        assert "文件已保存" in reply["text"] and "只有一条" not in reply["text"]
        assert "卡片按本区约定" not in reply["text"]
        if case in {"scoped", "clean"}:
            (source,) = reply["sources"]
            assert source["quote"] == quote and source["page"] == 1
            assert (source["material_id"], source["version"]) == (doc.material_id, doc.version)
            assert quote in reply["text"]
            if case == "scoped":
                assert status["reason"] == "partial" and "未核实" in reply["text"]
            else:
                assert not status.get("reason")
        else:
            assert status.get("reason") and not reply.get("sources")


@pytest.mark.parametrize("verdict", ["supported", "unknown", "contradicted"])
def test_unverified_file_claim_does_not_imply_a_gap_in_the_file(tmp_path, verdict):
    from native_chat import NativeResponder

    pid, _, _ = setup(tmp_path, None)
    path = "日程.md"
    first, second = "上午：讨论", "下午：讨论与汇报"
    body = f"{first}\n{second}\n"
    fid = seed(tmp_path, pid, path, body)
    refs = [dict(file_id=fid, version=1, offset=body.index(q), quote=q) for q in (first, second)]
    left = "上午安排了讨论。"
    right = "下午没有讨论。" if verdict == "contradicted" else "下午也安排了讨论。"

    def respond(packet):
        if not packet["tool_results"]:
            return call("read", "read_file", file_id=fid, version=1)
        return dict(text=left + right, citations=refs)

    def verify(packet):
        assert packet["claims"] == [left, right] and packet["citations"] == refs
        assert packet["tool_results"][0]["data"]["text"] == body
        return dict(
            answers_question=True,
            checks=[
                dict(claim=0, verdict="supported", sources=[0]),
                dict(claim=1, verdict=verdict, sources=[] if verdict == "unknown" else [1]),
            ],
        )

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, base(pid), script=script) as client:
        prompt = "请核对日程.md，上午和下午是否都安排了讨论？"
        run = submit(client, base(pid), spec("check-schedule", prompt))
        result = observed(client, run, "completed")
        reply = output(client, run)
        assert client.get(item(pid, fid)).raise_for_status().text == body
    assert script.stages == ["decide", "decide", "verify"]
    guidance = "每项单独成句并引用对应原文"
    systems = [r["messages"][0]["content"] for r in script.requests]
    assert [guidance in text for text in systems] == [False, True, False]
    assert left in reply["text"] and not result["chat_runtime"].get("effects")
    complete = verdict == "supported"
    assert result.get("reason") == (None if complete else "partial")
    assert (right in reply["text"]) == complete
    assert [c["quote"] for c in reply["file_sources"]] == ([first, second] if complete else [first])
    assert ("其余部分尚未核实" in reply["text"]) != complete
    assert "资料中缺少" not in reply["text"]


@pytest.mark.parametrize(
    "resolution", ["aside", "unresolved", "incomplete", "conflict", "last_call"]
)
def test_mixed_file_review_rechecks_coverage_without_repeating_actions(tmp_path, resolution):
    from native_chat import NativeResponder

    pid, _, _ = setup(tmp_path, None)
    name = "练习.md"
    body = "标题：数据练习\n主题：图遍历\n附录：图遍历补充题\n"
    fid = seed(tmp_path, pid, name, body)
    ref = dict(file_id=fid, version=1, offset=0, quote=body.rstrip("\n"))
    prompt = (
        "看看练习.md 的主题和附录是不是都提到了图遍历。我想一起换，先帮我确认现状。"
        "下面贴的是和工作区原件完全一致的全文，末尾还有一个换行。\n" + ref["quote"]
    )
    preface = (
        "已核对工作区《练习.md》原件，全文共三行，末尾带换行：[1]"
        "其中主题为“图遍历”，附录为“图遍历补充题”。[1]"
    )
    conclusion = (
        "因此，主题和附录两处都提到了“图遍历”，两处都是需要一并替换的位置；"
        "本次仅确认现状，未修改文件。"
    )
    reviews = []

    def respond(packet):
        steps = packet["tool_results"]
        if not steps:
            return call("search", "search_files", query="没有匹配的原文")
        if len(steps) == 1:
            return call("list", "list_files")
        if len(steps) == 2:
            return call("read", "read_file", file_id=fid, version=1)
        return dict(text=preface + conclusion, citations=[ref])

    def verify(packet):
        reviews.append(packet)
        assert packet["citations"] == [ref] and packet["claims"] == [preface, conclusion]
        assert packet["tool_results"][-1]["data"]["text"] == body
        incomplete = resolution == "incomplete"
        extra = dict(claim=0, verdict="unknown", sources=[0])
        if len(reviews) == 2 and resolution == "aside":
            extra = dict(claim=0, verdict="unrelated", sources=[])
        if resolution == "conflict":
            extra.update(verdict="contradicted", requires_full_scope=True)
        return dict(
            answers_question=True,
            partial=incomplete,
            answer_basis=[] if incomplete else [1],
            checks=[extra, dict(claim=1, verdict="supported", sources=[0])],
        )

    script = NativeResponder(respond, verify=verify)
    limits = dict(max_model_calls=5) if resolution == "last_call" else {}
    with chat_client(tmp_path, base(pid), script=script, gateway_options=limits) as client:
        run = submit(client, base(pid), spec("check-contents", prompt))
        result = observed(client, run, "completed")
        reply = output(client, run)
        assert client.get(item(pid, fid)).raise_for_status().text == body
    assert not result["chat_runtime"].get("effects")
    assert conclusion in reply["text"] and preface not in reply["text"]
    assert [s["quote"] for s in reply["file_sources"]] == [ref["quote"]]
    systems = [r["messages"][0]["content"] for r in script.requests]
    assert [i for i, text in enumerate(systems) if "每项单独成句并引用对应原文" in text] == [3]
    repeat = resolution in ("aside", "unresolved")
    assert script.stages == ["decide"] * 4 + ["verify"] * (2 if repeat else 1)
    if repeat:
        assert reviews[0] == reviews[1]
    assert result.get("reason") == (None if resolution == "aside" else "partial")
