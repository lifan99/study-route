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
