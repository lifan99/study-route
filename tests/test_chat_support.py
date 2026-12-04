"""核对真实引句能否支持整份回答，失败时从实际活动结果读取缺口。"""

import pytest
from test_app import api
from test_chat_retrieval import run_chat
from test_quiz_workflow import TEXT, setup_quiz


@pytest.mark.parametrize(
    ("draft", "verdicts", "accepted"),
    [
        ("Wooden chairs orbit Mars.", ["unrelated"], False),
        ("The index cannot connect labels to locations.", ["contradicted"], False),
        ("Labels lead to locations. An index grows on trees.", ["supported", "unknown"], False),
        ("Labels lead to locations.", ["supported"], True),
        ("Labels lead to locations.", [], False),
        ("Labels lead to locations.", ["bad_source"], False),
    ],
)
def test_verified_quote_must_support_each_claim(tmp_path, draft, verdicts, accepted):
    class Author:
        def compose(self, *, name, context, **kwargs):
            assert name == "activity_chat"
            if context["phase"] == "verify_support":
                assert set(context) == {
                    "phase",
                    "prompt",
                    "history",
                    "clarifications",
                    "claims",
                    "sources",
                }
                assert context["sources"][0]["quote"] == TEXT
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
            ref = {"passage_id": context["passages"][0]["id"], "quote": TEXT}
            return {"text": draft, "sources": [ref]}

    with api(tmp_path, Author()) as c:
        url, quiz = setup_quiz(c)
        job = run_chat(
            c,
            url,
            {"prompt": "index", "material_ids": quiz["material_ids"], "request_id": "answer"},
        )
        if accepted:
            assert job["output"]["kind"] == "answer" and job["output"]["text"] == draft
        else:
            assert job["output"]["kind"] == "insufficient_evidence"
            assert draft not in job["output"]["text"]
            assert (
                c.post(
                    url + "/activities/" + job["id"] + "/display", json={"delivery": "delivered"}
                ).status_code
                == 422
            )
        assert c.get(url).json()["turns"] == []


def test_wire_schema_is_closed_and_all_used_calls_are_counted(tmp_path):
    import json

    import httpx
    from test_activity_runs import OpenAICompatibleModel, observed, submit

    formats = []

    def respond(request):
        data = json.loads(request.content)
        format = data["response_format"]["json_schema"]
        formats.append(format)
        ctx = json.loads(data["messages"][1]["content"])
        if ctx["phase"] == "reformulate":
            reply = {"kind": "search", "query": "index", "text": None, "sources": None}
        elif ctx["phase"] == "verify_support":
            reply = {
                "answers_question": True,
                "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
            }
        else:
            reply = {
                "kind": "answer",
                "query": None,
                "text": "An index helps locate a label's address.",
                "sources": [{"passage_id": ctx["passages"][0]["id"], "quote": TEXT}],
            }
        return httpx.Response(
            200,
            json={
                "usage": {"total_tokens": 5},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply)}}],
            },
        )

    model = OpenAICompatibleModel(
        base_url="http://localhost/v1", model="fixed", transport=httpx.MockTransport(respond)
    )
    with api(tmp_path, model) as c:
        url, quiz = setup_quiz(c)
        run = submit(
            c,
            url,
            {
                "activity": "chat",
                "request_id": "wire",
                "prompt": "怎么翻牌子呀",
                "material_ids": quiz["material_ids"],
            },
        )
        done = observed(c, run, "completed")
        assert done["usage"] == {"total_tokens": 15}
    assert len(formats) == 3
    for format in formats:
        assert format["strict"] is True
        schema = format["schema"]
        for obj in [schema, *schema.get("$defs", {}).values()]:
            assert obj.get("additionalProperties") is False
            assert set(obj["required"]) == set(obj["properties"])
            assert all("default" not in value for value in obj["properties"].values())


def test_unrelated_rewrite_cannot_use_a_verbatim_passage_as_the_answer(tmp_path):
    class IrrelevantSearch:
        def compose(self, *, context, **kwargs):
            if context["phase"] == "reformulate":
                return {"kind": "search", "query": "index"}
            if context["phase"] == "verify_support":
                assert context["prompt"] == "Tin melts at what temperature?"
                assert context["claims"] == [TEXT]
                return {
                    "answers_question": False,
                    "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
                }
            return {
                "text": TEXT,
                "sources": [{"passage_id": context["passages"][0]["id"], "quote": TEXT}],
            }

    with api(tmp_path, IrrelevantSearch()) as c:
        url, quiz = setup_quiz(c)
        job = run_chat(
            c,
            url,
            {
                "prompt": "Tin melts at what temperature?",
                "request_id": "tin",
                "material_ids": quiz["material_ids"],
            },
        )
        assert job["output"]["kind"] == "insufficient_evidence"
        assert job["output"]["sources"] == []


def test_only_citations_used_by_supported_claims_reach_the_learner(tmp_path):
    class TwoReferences:
        def compose(self, *, context, **kwargs):
            if context["phase"] == "verify_support":
                return {
                    "answers_question": True,
                    "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
                }
            passages = sorted(context["passages"], key=lambda p: p["text"] != TEXT)
            assert len(passages) == 2
            return {
                "text": "An index helps find addresses.",
                "sources": [{"passage_id": p["id"], "quote": p["text"]} for p in passages],
            }

    with api(tmp_path, TwoReferences()) as client:
        url, quiz = setup_quiz(client)
        extra = client.post(
            url + "/materials", files={"file": ("whale.txt", b"Index of whales.")}
        ).json()
        job = run_chat(
            client,
            url,
            {
                "prompt": "index",
                "request_id": "citations",
                "material_ids": [*quiz["material_ids"], extra["id"]],
            },
        )
        assert [ref["quote"] for ref in job["output"]["sources"]] == [TEXT]
