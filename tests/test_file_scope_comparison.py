"""Compare a cited workspace file to a library document through public chat."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client
from test_activity_runs import observed, submit
from test_agent_loop import output
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_materials import pdf_bytes
from test_workspace_files import base, item, seed

from study_route.db import connect
from study_route.materials import editions


@pytest.mark.parametrize(
    "case",
    [
        "full",
        "contiguous",
        "truncated",
        "gap",
        "wrong_file",
        "reversed",
        "affirmative",
        "double_negative",
        "extra",
        "case_mismatch",
        "other_symbol",
        "wrong_version",
        "unsupported",
        "not_in_reference",
        "present",
        "counterexample",
        "reworded",
        "alternate",
        "partial",
    ],
)
def test_file_omission_compared_to_a_cited_document(tmp_path, case):
    pid, lid, _ = setup_library(tmp_path)
    equation = "路程 = speed * t。"
    definition = "speed 是速度。"
    reference = equation + ("质量用 m 表示。" if case == "not_in_reference" else definition)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "讲义.txt", reference.encode())
    notes = equation + "\nt 是时间。"
    if case in {"present", "counterexample"}:
        notes += "\n" + definition
    if case == "reworded":
        notes += "\nspeed：速度。"
    path = "旧速记.md" if case == "wrong_file" else "速记.md"
    fid = seed(tmp_path, pid, path, notes)
    limit = len(equation) if case in {"contiguous", "truncated", "gap"} else 1600
    reads = [
        request_tool("read_material_page", material_id=doc.material_id, page=1),
        request_tool("read_file", file_id=fid, version=1, limit=limit),
    ]
    if case in {"contiguous", "gap"}:
        offset = limit + (case == "gap")
        reads.append(request_tool("read_file", file_id=fid, version=1, offset=offset))
    steps = iter([*reads, None])
    fact = "两份文档的公式一致。" if case == "counterexample" else "讲义写了路程 = speed * t。"
    omission = {
        "reversed": "《讲义.txt》未注明 speed 的含义。",
        "affirmative": "《速记.md》已经注明 speed 的含义。",
        "double_negative": "《速记.md》并非未注明 speed 的含义。",
        "extra": "《速记.md》未注明 speed 和 t 的含义。",
        "case_mismatch": "《速记.md》未注明 SPEED 的含义。",
        "other_symbol": "《速记.md》未注明 speed_2 的含义。",
        "alternate": "《速记.md》缺少对 speed 的解释。",
    }.get(case, "《速记.md》未注明 speed 的含义。")

    def draft(packet):
        return dict(
            text=fact + omission,
            citations=[
                dict(passage_id=packet["passages"][0]["id"], quote=reference),
                dict(
                    file_id=fid,
                    version=2 if case == "wrong_version" else 1,
                    offset=0,
                    quote=equation,
                ),
            ],
        )

    def verify(packet):
        # Even a positive judgment needs both whole sources and no counterexample.
        return dict(
            answers_question=True,
            partial=case == "partial",
            answer_basis=[0] if case == "counterexample" else [],
            checks=[
                dict(
                    claim=0,
                    verdict="supported",
                    sources=[0, 1] if case == "counterexample" else [0],
                ),
                dict(
                    claim=1,
                    verdict="unknown" if case == "unsupported" else "supported",
                    sources=[0, 1],
                    requires_full_scope=True,
                ),
            ],
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    prompt = "对照《讲义.txt》核对《速记.md》，公式和符号的解释有遗漏吗？"
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("definitions", prompt))
        result = observed(client, run, "completed")
        reply = output(client, run)
        assert client.get(item(pid, fid)).raise_for_status().text == notes
        if case == "wrong_version":
            assert result.get("reason") == "unverified_evidence"
            assert not reply.get("file_sources") and omission not in reply["text"]
            return
        assert fact in reply["text"]
        assert [s["quote"] for s in reply["sources"]] == [reference]
        if case in {"full", "contiguous", "alternate", "partial"}:
            assert omission in reply["text"]
            (source,) = reply["file_sources"]
            assert (source["file_id"], source["version"], source["quote"]) == (fid, 1, equation)
        else:
            assert omission not in reply["text"]
            if case == "counterexample":
                assert reply["file_sources"][0]["quote"] == equation
            else:
                assert not reply.get("file_sources")
        complete = case in {"full", "contiguous", "alternate"}
        assert result.get("reason") == (None if complete else "partial")


@pytest.mark.parametrize(
    "mode",
    [
        "file",
        "pasted",
        "contradiction",
        "partial",
        "wrong",
        "excerpt",
        "unknown",
        "truncated",
        "multiple",
        "asked",
        "different_source",
        "inline",
    ],
)
def test_glossary_evidence(tmp_path, mode):
    pid, lid, _ = setup_library(tmp_path)
    expr = "U = I * R" + ("，其中 I 指单位时间通过的电量。" if mode == "inline" else "")
    known = "U 是电压，R 是电阻。"
    meaning = "I 是电流"
    intro = "计算式为 " + expr + "。"
    ref = intro + "U 是电压，I 是电流，R 是电阻。"
    with closing(connect(tmp_path)) as db, db:
        editions.put(db, tmp_path, lid, "物理讲义.pdf", pdf_bytes("其他信息。", ref))
    path = "电路笔记.md"
    notes = "# 电路笔记\n" + expr + "\n" + known
    if mode == "contradiction":
        notes += "\nI 指电流。"
    fid = seed(tmp_path, pid, path, notes)
    pasted = mode in ("pasted", "excerpt")
    reads = [request_tool("search_materials", query="电阻")]
    if not pasted:
        reads.append(
            request_tool(
                "read_file",
                file_id=fid,
                version=1,
                limit=len(notes) - 1 if mode == "truncated" else 1600,
            )
        )
    steps = iter([*reads, None])

    def draft(packet):
        hit = next(p for p in packet["passages"] if meaning in p["text"])
        reference = dict(passage_id=hit["id"], quote=ref)
        if pasted:
            return dict(
                text="两份公式一致。I：笔记中出现了 I，但缺少说明；讲义原文是「I 是电流」。",
                citations=[reference],
            )
        file = dict(file_id=fid, version=1, offset=notes.index(expr), quote=expr)
        gloss = file | dict(offset=notes.index(known), quote=known[:-1])
        omission = "符号说明漏了 I，其含义是电流；文件只说明了 U 和 R。"
        if mode == "wrong":
            omission = omission.replace("电流", "热量")
        if mode == "multiple":
            omission = omission.replace("漏了 I", "漏了 I 和 U")
        return dict(
            text="公式与讲义一致。" + omission + "讲义没有说明单位。",
            citations=[file, reference | dict(quote=intro), gloss, reference | dict(quote=meaning)],
        )

    def verify(packet):
        cited = [[0], [0]] if pasted else [[0, 1], [2, 3], [1]]
        return dict(
            answers_question=True,
            partial=mode == "partial",
            answer_basis=[0, 1],
            checks=[
                dict(
                    claim=i,
                    verdict="unknown" if i == 1 and mode == "unknown" else "supported",
                    sources=ids,
                    requires_full_scope=i > 0,
                )
                for i, ids in enumerate(cited)
            ],
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    prompt = "请把电路笔记.md 的公式和符号解释跟物理讲义逐项比对。有哪些缺漏？给出处。"
    if mode == "asked":
        prompt += "还要核实讲义是否说明单位？"
    if mode == "different_source":
        prompt = prompt.replace("物理讲义", "几何讲义")
    if pasted:
        prompt += "\n以下是工作区原件" + ("全文" if mode == "pasted" else "片段") + "。\n" + notes
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("compare", prompt))
        status = observed(client, run, "completed")
        result = output(client, run)
        assert "讲义没有说明单位" not in result["text"]
        if mode in ("file", "pasted", "partial", "asked"):
            assert "电流" in result["text"] and "I" in result["text"], result
            assert any(meaning in s["quote"] for s in result["sources"])
            assert (status.get("reason") is None) == (mode not in {"partial", "asked"})
        else:
            assert "电流" not in result["text"] and "热量" not in result["text"]
            assert status.get("reason"), result


def test_paired_locators_are_rechecked_before_the_reader_sees_them(tmp_path):
    pid, lid, _ = setup_library(tmp_path)
    expr = "V = A * h"
    reference = "圆柱体积为 " + expr + "。"
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "几何讲义.pdf", pdf_bytes("引言。", reference))
    notes = "## 公式\n" + expr + "\n其他注释。"
    fid = seed(tmp_path, pid, "笔记.md", notes)
    steps = iter(
        [
            request_tool("read_material_page", material_id=doc.material_id, page=2),
            request_tool("read_file", file_id=fid, version=1, limit=1600),
            None,
        ]
    )

    def draft(packet):
        return dict(
            text="笔记中的“" + expr + "”与讲义第1页的公式一致。",
            citations=[
                dict(file_id=fid, version=1, offset=notes.index(expr) + 1, quote=expr),
                dict(passage_id=packet["passages"][-1]["id"], quote=reference),
            ],
        )

    def verify(packet):
        return dict(
            answers_question=True,
            partial=False,
            checks=[dict(claim=0, verdict="supported", sources=[0, 1])],
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("align", "比较笔记.md 与几何讲义的公式，给出处。"))
        status = observed(client, run, "completed")
        result = output(client, run)
        assert not status.get("reason"), result
        assert "第2页" in result["text"] and "第1页" not in result["text"]
        assert result["file_sources"][0]["offset"] == notes.index(expr)
        assert result["sources"][0]["page"] == 2
        assert "第2页" in script.packets[-1]["claims"][0]


@pytest.mark.parametrize(
    "mode",
    [
        "operand",
        "indirect",
        "split",
        "existing",
        "other",
        "extra",
        "excerpt",
        "outside",
        "partial",
        "only_goal",
        "changed",
    ],
)
def test_only_claims_within_a_quoted_expression_can_be_replaced_by_direct_facts(tmp_path, mode):
    pid, lid, _ = setup_library(tmp_path)
    expr = "P = F * v * n"
    defs = "P 是功率，F 是力，v 是速度。"
    quote = "关系式为 " + expr + "。" + defs
    if mode == "outside":
        quote += "另有 n 的解释。"
    with closing(connect(tmp_path)) as db, db:
        editions.put(db, tmp_path, lid, "基础手册.pdf", pdf_bytes("前言。", quote))
    prompt = "请把动力笔记.md 的公式和符号解释跟基础手册逐项比对。少了什么？给出原话。"
    if mode == "extra":
        prompt += "另外手册有没有说明 n 的单位？"
    if mode == "only_goal":
        prompt = "请核实基础手册有没有提到 n 的单位。"
    prompt += (
        "\n以下是工作区原件"
        + ("节选" if mode == "excerpt" else "全文")
        + "。\n# 动力笔记\n"
        + expr
        + "\nP 是功率，v 是速度。"
    )
    if mode == "changed":
        prompt = prompt.replace("v 是速度", "v 是体积")
    steps = iter([request_tool("search_materials", query="功率"), None])
    assertion = mode in {"existing", "changed", "other"}

    def draft(packet):
        if mode == "split":
            hit = next(p["id"] for p in packet["passages"] if "功率" in p["text"])
            return dict(
                text="公式一致。漏了 F 的释义，F 是力。手册没有单独解释 n 的含义。",
                citations=[
                    dict(passage_id=hit, quote="关系式为 " + expr + "。"),
                    dict(passage_id=hit, quote=defs),
                ],
            )
        other = (
            "手册也没有说明 n 的含义。"
            if mode != "indirect"
            else "这段引文没有用文字给出 n 的含义。"
        )
        if assertion:
            other = "笔记已说明 P 和 v。" if mode != "other" else "有人反驳了 P 和 v。"
        return dict(
            text="公式一致，漏了 F 的释义，F 是力。" + other,
            citations=[
                dict(
                    passage_id=next(p["id"] for p in packet["passages"] if "功率" in p["text"]),
                    quote=quote,
                )
            ],
        )

    def verify(packet):
        if mode == "split":
            return dict(
                answers_question=True,
                partial=False,
                answer_basis=[0, 1],
                checks=[
                    dict(
                        claim=i,
                        verdict="unknown" if i == 2 else "supported",
                        sources=[] if i == 2 else [i],
                    )
                    for i in range(3)
                ],
            )
        return dict(
            answers_question=True,
            partial=mode == "partial",
            answer_basis=[0] if assertion else [0, 1],
            checks=[
                dict(claim=0, verdict="supported", sources=[0]),
                dict(
                    claim=1,
                    verdict="unknown" if assertion else "supported",
                    sources=[] if assertion else [0],
                    requires_full_scope=not assertion,
                ),
            ],
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("locate", prompt))
        status = observed(client, run, "completed")
        answer = output(client, run)
        assert not answer["text"].endswith("手册也没有说明 n 的含义。")
        assert (status.get("reason") is None) == (
            mode in ("operand", "existing", "split", "indirect")
        ), answer
        if mode in ("operand", "split", "indirect"):
            assert "n" in answer["text"] and "引文" in answer["text"]
        if mode == "existing":
            assert "P 是功率" in answer["text"] and "v 是速度" in answer["text"]
