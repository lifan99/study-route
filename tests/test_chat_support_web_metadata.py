"""The support review must retain the identity of each host-checked web citation."""

import pytest

from study_route.activities.chat import respond

QUOTE = "Open the tutorial to learn the language."
SOURCES = [
    {
        "id": "web-0",
        "provider": "web",
        "title": "Unofficial mirror",
        "url": "https://mirror.example/tutorial",
        "text": QUOTE,
        "version": "mirror-version",
        "private_debug": "fixture-only",
    },
    {
        "id": "web-1",
        "provider": "web",
        "title": "Official Language Tutorial",
        "url": "https://docs.example/tutorial",
        "text": QUOTE,
        "version": "docs-version",
    },
]


class RecordedModel:
    def __init__(self, answer, verdict):
        self.answer = answer
        self.verdict = verdict
        self.phases = []
        self.review_sources = []

    def compose(self, *, context, **kwargs):
        self.phases.append(context["phase"])
        if context["phase"] == "answer":
            return {
                "kind": "answer",
                "text": self.answer,
                "sources": [
                    {"passage_id": "web-1", "quote": QUOTE},
                    {"passage_id": "web-0", "quote": QUOTE},
                ],
                "query": None,
            }
        assert context["phase"] == "verify_support"
        self.review_sources = context["sources"]
        return {
            "answers_question": True,
            "checks": [{"claim": 0, "verdict": self.verdict, "sources": [0]}],
        }


def chat(model):
    return respond(
        model,
        {"prompt": "Official tutorial?", "clarifications": [], "history": []},
        [],
        material_question=False,
        search=None,
        web_sources=SOURCES,
    )


def test_web_identities_reach_the_review_in_citation_order_with_no_extra_fields():
    model = RecordedModel("Open the official tutorial.", "supported")
    result = chat(model)
    assert model.phases == ["answer", "verify_support"]
    assert model.review_sources == [
        {
            "passage_id": "web-1",
            "title": "Official Language Tutorial",
            "url": "https://docs.example/tutorial",
            "quote": QUOTE,
            "passage": QUOTE,
        },
        {
            "passage_id": "web-0",
            "title": "Unofficial mirror",
            "url": "https://mirror.example/tutorial",
            "quote": QUOTE,
            "passage": QUOTE,
        },
    ]
    assert result["kind"] == "answer"
    assert [row["url"] for row in result["external_sources"]] == ["https://docs.example/tutorial"]


@pytest.mark.parametrize("verdict", ["unknown", "contradicted", "unrelated"])
def test_web_identity_does_not_override_an_unsupported_full_claim(verdict):
    model = RecordedModel("The official tutorial guarantees results in two days.", verdict)
    result = chat(model)
    assert model.phases == ["answer", "verify_support"]
    assert result["kind"] == "insufficient_evidence"
    assert result["external_sources"] == []
