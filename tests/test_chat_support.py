"""Exercise the writer and reviewer via the public activity submission and receipt."""

import pytest
from chat_activity_client import chat_client, prepare_chat, search_index
from test_activity_runs import observed, submit
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_quiz_workflow import TEXT


@pytest.mark.parametrize(
    "draft,verdicts,expected",
    [
        ("Wooden chairs orbit Mars.", ["unrelated"], "gap"),
        ("The index cannot connect labels to locations.", ["contradicted"], "gap"),
        ("Labels lead to locations. An index grows on trees.", ["supported", "unknown"], "partial"),
        ("Labels lead to locations.", ["supported"], "answer"),
        ("Labels lead to locations.", [], "invalid"),
        ("Labels lead to locations.", ["bad_source"], "invalid"),
    ],
)
def test_verified_quote_must_support_each_claim(tmp_path, draft, verdicts, expected):
    url, quiz = prepare_chat(tmp_path)

    def verify(packet):
        assert packet["citations"][0]["quote"] == TEXT
        return {
            "answers_question": True,
            "checks": [
                {
                    "claim": i,
                    "verdict": "supported" if v == "bad_source" else v,
                    "sources": [42] if v == "bad_source" else [0],
                }
                for i, v in enumerate(verdicts)
            ],
        }

    script = ModelScript(
        search_index,
        answer=lambda p: {
            "text": draft,
            "citations": [{"passage_id": p["passages"][0]["id"], "quote": TEXT}],
        },
        verify=verify,
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(c, url, spec("claims", "index", material_ids=quiz["material_ids"]))
        page = observed(c, run, "failed" if expected == "invalid" else "completed")
        detail = c.get(run.replace("/runs/activity/", "/activities/")).json()
        assert script.stages == ["plan", "plan", "answer", "verify"]
        assert c.get(url).json()["turns"] == []
        if expected == "invalid":
            assert page["reason"] == "model_output_invalid" and not detail["output"]
        elif expected == "gap":
            assert detail["output"]["kind"] == "insufficient_evidence"
            assert not detail["output"]["sources"] and draft not in detail["output"]["text"]
        else:
            assert [ref["quote"] for ref in detail["output"]["sources"]] == [TEXT]
            if expected == "partial":
                assert (
                    "Labels lead to locations." in detail["output"]["text"]
                    and "trees" not in detail["output"]["text"]
                )
            else:
                assert detail["output"]["text"] == draft


def test_unrelated_rewrite_cannot_use_a_verbatim_passage_as_the_answer(tmp_path):
    url, quiz = prepare_chat(tmp_path)

    def review(packet):
        assert packet["prompt"] == "Tin melts at what temperature?"
        assert packet["citations"][0]["quote"] == TEXT
        return {
            "answers_question": False,
            "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
        }

    script = ModelScript(search_index, verify=review)
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(
            c, url, spec("tin", "Tin melts at what temperature?", material_ids=quiz["material_ids"])
        )
        observed(c, run, "completed")
        out = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert (
            out["kind"] == "insufficient_evidence"
            and not out["sources"]
            and TEXT not in out["text"]
        )


def test_only_citations_used_by_supported_claims_reach_the_learner(tmp_path):
    from test_app import api

    url, quiz = prepare_chat(tmp_path)
    with api(tmp_path) as c:
        extra = (
            c.post(url + "/materials", files={"file": ("whale.txt", b"Index of whales.")})
            .raise_for_status()
            .json()
        )
    mids = [*quiz["material_ids"], extra["id"]]

    def answer(packet):
        passages = sorted(packet["passages"], key=lambda p: p["text"] != TEXT)
        assert len(passages) == 2
        return {
            "text": "An index helps find addresses.",
            "citations": [{"passage_id": p["id"], "quote": p["text"]} for p in passages],
        }

    script = ModelScript(search_index, answer=answer)
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("refs", "index", material_ids=mids))
        observed(c, run, "completed")
        out = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert [ref["quote"] for ref in out["sources"]] == [TEXT]


def test_extra_answer_field_is_rejected_and_all_physical_calls_are_counted(tmp_path):
    url, quiz = prepare_chat(tmp_path)
    script = ModelScript(
        search_index, answer=lambda _: {"text": "PRIVATE", "citations": [], "unexpected": True}
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(c, url, spec("wire", "index", material_ids=quiz["material_ids"]))
        page = observed(c, run, "failed")
        assert page["reason"] == "model_output_invalid"
        assert script.stages == ["plan", "plan", "answer"] and page["usage"]["total_tokens"] == 54
        detail = c.get(run.replace("/runs/activity/", "/activities/")).json()
        assert not detail["output"] and "PRIVATE" not in str(page)
