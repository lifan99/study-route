"""Exercise the normal chat route with a controlled writer and synthetic evidence."""

import pytest
from test_app import project
from test_chat_web_sources import client_for, finish, spec

CARD = "The north gallery opens at noon."
PAGE = {"title": "Gallery visitor guide", "text": CARD, "url": "https://example.org/gallery"}


class Recorder:
    def __init__(self, write):
        self.write = write
        self.drafts = []
        self.reviews = []

    def compose(self, *, context, instructions, **kwargs):
        if context["phase"] == "verify_support":
            self.reviews.append(context)
            return {
                "answers_question": True,
                "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
            }
        self.drafts.append((context, instructions))
        return self.write(context)


@pytest.mark.parametrize(
    "prompt, answer",
    [
        ("What is a prime number?", "A prime number has exactly two positive divisors."),
        ("什么是隐喻？", "隐喻借一种事物来理解另一种事物。"),
    ],
)
def test_ordinary_questions_reach_the_writer_in_general_mode_without_lookups(
    tmp_path, prompt, answer
):
    queries = []
    author = Recorder(lambda ctx: {"text": answer, "sources": []})
    with client_for(tmp_path, author, {"web": lambda q: queries.append(q) or [PAGE]}) as c:
        url = "/api/projects/" + project(c)
        _, run = finish(c, url, spec("general", prompt))
        output = run["output"]
        assert output["text"] == answer and output["sources"] == []
        assert not queries and not output.get("external_sources") and not author.reviews
        [(context, instructions)] = author.drafts
        assert context.get("evidence_mode") == "general"
        assert not context["may_search"] and not context["passages"] and not context.get("external")
        assert "通识" in instructions and "未提供" in instructions


def test_explicit_dependency_on_absent_text_can_still_end_in_a_truthful_gap(tmp_path):
    author = Recorder(lambda ctx: {"kind": "insufficient_evidence"})
    with client_for(tmp_path, author, {}) as c:
        url = "/api/projects/" + project(c)
        _, run = finish(
            c, url, spec("missing", "According to my missing field notebook, who signed?")
        )
        output = run["output"]
        assert output["kind"] == "insufficient_evidence" and output["sources"] == []
        assert "所选资料" not in output["text"] and "依据" in output["text"]
        [(context, _)] = author.drafts
        assert context.get("evidence_mode") == "general" and not author.reviews


@pytest.mark.parametrize(
    "material, attachment, web, mode",
    [
        (True, False, False, "materials"),
        (False, True, False, "attachment"),
        (False, False, True, "web"),
        (True, False, True, "materials_and_web"),
        (False, True, True, "attachment_and_web"),
        (True, True, False, "materials_and_attachment"),
        (True, True, True, "materials_and_attachment_and_web"),
    ],
)
def test_scoped_writer_sees_only_the_authorized_kinds_of_evidence(
    tmp_path, material, attachment, web, mode
):
    def write(context):
        if web:
            return {
                "text": CARD,
                "sources": [{"passage_id": context["external"][0]["id"], "quote": CARD}],
            }
        if material:
            passage = context["passages"][0]
            return {"text": CARD, "sources": [{"passage_id": passage["id"], "quote": CARD}]}
        return {"text": "Locker seven.", "sources": []}

    queries = []
    author = Recorder(write)
    with client_for(tmp_path, author, {"web": lambda q: queries.append(q) or [PAGE]}) as c:
        url = "/api/projects/" + project(c)
        prompt = "gallery guide" if (material or web) else "What locker is in the note?"
        request = spec("scoped", prompt, tools=["materials", "web"] if web else ["materials"])
        if material:
            item = c.post(url + "/materials", files={"file": ("gallery.txt", CARD.encode())})
            request["material_ids"] = [item.raise_for_status().json()["id"]]
        if attachment:
            note = c.post(
                url + "/attachments?session_id=private-chat",
                files={"file": ("locker.txt", b"Locker seven.")},
            )
            request["attachment_ids"] = [note.raise_for_status().json()["id"]]
        _, run = finish(c, url, request)
        out = run["output"]
        assert out["kind"] == "answer" and len(author.reviews) == int(material or web)
        assert queries == ([prompt] if web else [])
        assert bool(out["sources"]) == (material and not web)
        assert bool(out.get("external_sources")) == web
        if web:
            assert out["external_sources"][0]["quote"] == CARD
        [(context, instructions)] = author.drafts
        assert context.get("evidence_mode") == mode
        assert bool(context["passages"]) == material and bool(context.get("external")) == web
        assert bool(context["attachments"]) == attachment
        if attachment:
            assert "临时" in instructions and "永久" in instructions
        if web:
            assert "逐字" in instructions and "导航" in instructions


def test_invalid_source_in_an_unscoped_reply_is_a_gap_without_a_durable_reference(tmp_path):
    author = Recorder(
        lambda ctx: {"text": "Invented.", "sources": [{"passage_id": "missing", "quote": "X"}]}
    )
    with client_for(tmp_path, author, {}) as c:
        url = "/api/projects/" + project(c)
        _, run = finish(c, url, spec("bogus-ref", "What does the missing letter say?"))
        out = run["output"]
        assert out["kind"] == "insufficient_evidence" and not out["sources"]
        assert "Invented" not in out["text"] and not author.reviews
