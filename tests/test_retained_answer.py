"""Submit real chat turns with independent, deliberately fallible claim reviews."""

import pytest
from chat_activity_client import chat_client, prepare_chat, search_index
from test_activity_runs import observed, submit
from test_agent_loop import output
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_quiz_workflow import TEXT


@pytest.mark.parametrize(
    "basis,partial,extra,expected",
    [
        ([0], False, "contradicted", None),
        ([0], False, "unrelated", None),
        ([0], True, "contradicted", "partial"),
        ([0, 1], False, "supported", "partial"),
        ([0], False, "supported", "partial"),
        ([0], False, "unknown", "partial"),
        ([0], True, "unknown", "partial"),
        ([], False, "contradicted", "partial"),
        (None, False, "contradicted", "partial"),
    ],
)
def test_only_retained_evidence_can_settle_the_request(tmp_path, basis, partial, extra, expected):
    url, quiz = prepare_chat(tmp_path)
    first = "An index helps locate entries."
    added = {
        "contradicted": "Page 1 was unreadable.",
        "unknown": "It was written by Li.",
        "unrelated": "The document does not explain the history of navigation.",
        "supported": "According to the website, it appeared in 1820.",
    }[extra]
    prompt = (
        "How does an index help?"
        if extra != "unknown"
        else "What does an index do and who wrote it?"
    )

    def review(packet):
        assert packet["claims"] == [first, added]
        result = dict(
            answers_question=True,
            partial=partial,
            checks=[
                dict(claim=0, verdict="supported", sources=[0]),
                dict(claim=1, verdict=extra, sources=[] if extra == "unrelated" else [0]),
            ],
        )
        if basis is not None:
            result["answer_basis"] = basis
        return result

    script = ModelScript(
        search_index,
        answer=lambda p: dict(
            text=f"{first} {added}",
            citations=[dict(passage_id=p["passages"][0]["id"], quote=TEXT)],
        ),
        verify=review,
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as client:
        run = submit(client, url, spec("coverage", prompt, material_ids=quiz["material_ids"]))
        page = observed(client, run, "completed")
        reply = output(client, run)
        assert page.get("reason") == expected, reply
        assert first in reply["text"] and added not in reply["text"]
        assert [ref["quote"] for ref in reply["sources"]] == [TEXT]
        if not expected:
            assert reply["text"] == first
        assert script.stages.count("verify") == 1
