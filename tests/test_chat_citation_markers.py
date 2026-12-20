"""Citation punctuation is presentation, never another requested fact."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client
from test_activity_runs import observed, submit
from test_agent_loop import output
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_workspace_files import base

from study_route.db import connect
from study_route.materials import editions


@pytest.mark.parametrize(
    "tail,partial,expected",
    [
        ("[1]", False, None),
        (" [1]", False, None),
        ("[1]", True, "partial"),
        ("[1]温度为 72 度。", False, "partial"),
        ("[2]", False, "unverified_evidence"),
    ],
)
def test_postfix_reference_is_bound_to_its_assertion(tmp_path, tail, partial, expected):
    quote = "盐水静置 18 分钟。"
    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        doc = editions.put(db, tmp_path, lid, "试验规程.txt", quote.encode())
    sentence = "按照《试验规程》第 1 页的记载，盐水静置 18 分钟。"
    steps = iter([request_tool("read_material_page", material_id=doc.material_id, page=1), None])

    def draft(packet):
        return dict(
            text=sentence + tail,
            citations=[dict(passage_id=packet["passages"][0]["id"], quote=quote)],
        )

    def verify(packet):
        return dict(
            answers_question=True,
            partial=partial,
            checks=[
                dict(
                    claim=i, verdict="supported" if not i else "unrelated", sources=[] if i else [0]
                )
                for i, _ in enumerate(packet["claims"])
            ],
        )

    script = ModelScript(lambda *_: next(steps), answer=draft, verify=verify)
    prompt = "盐水要静置几分钟？请给依据。" if not partial else "盐水静置几分钟，温度多少？"
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("postfix", prompt))
        page = observed(client, run, "completed")
        reply = output(client, run)
        assert page.get("reason") == expected, reply
        assert "72" not in reply["text"] and "[2]" not in reply["text"]
        if expected == "unverified_evidence":
            assert not reply["sources"]
        else:
            assert sentence in reply["text"]
            assert [s["quote"] for s in reply["sources"]] == [quote]
            if not expected:
                assert len(script.packets[-1]["claims"]) == 1
                assert reply["text"] == sentence + tail
