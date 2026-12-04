"""The Quiz and Practice API use the same six cards, snapshots, and settlement transaction."""

import json

import pytest
from test_app import api

TYPES = ["choice", "concept", "fill_in_blank", "short_answer", "written", "coding"]
TEXT = "An index maps a label to an address."
OPTIONS = ["By label", "By age", "By weight", "By length"]


class FixedAuthor:
    def __init__(self, broken=None):
        self.broken = broken
        self.calls = []

    def compose(self, *, name, instructions, context, schema):
        self.calls.append((name, context))
        kind = context["question_type"]
        options = OPTIONS if kind == "choice" else []
        answers = {"choice": ["A"], "concept": ["true"], "fill_in_blank": ["label", "address"]}.get(
            kind, []
        )
        if kind == self.broken:
            answers = ["unknown"]
        return {
            "prompt": "An index maps a ____ to an ____."
            if kind == "fill_in_blank"
            else f"{kind} task about the index",
            "options": options,
            "answers": answers,
            "rubric": "PRIVATE-RULE",
            "source_id": context["passages"][0]["id"],
            "quote": TEXT,
        }


def setup_quiz(client):
    pid = client.post("/api/projects", json={"title": "合成课", "goal": "index"}).json()["id"]
    url = "/api/projects/" + pid
    obj = client.get(url).json()["question"]["objective_id"]
    mid = client.post(url + "/materials", files={"file": ("index.txt", TEXT.encode())}).json()["id"]
    return url, {
        "request_id": "generate",
        "objective_id": obj,
        "count": 6,
        "difficulty": "medium",
        "question_types": TYPES,
        "material_ids": [mid],
    }


def test_generate_six_save_reopen_retake_with_explicit_mistakes(tmp_path):
    author = FixedAuthor()
    with api(tmp_path, author) as client:
        url, request = setup_quiz(client)
        paper = client.post(url + "/quizzes", json=request)
        assert paper.status_code == 201, paper.text
        quiz = paper.json()
        assert [card["question_type"] for card in quiz["questions"]] == TYPES
        assert "PRIVATE-RULE" not in paper.text and TEXT not in paper.text
        assert client.post(url + "/quizzes", json=request).json() == quiz
        assert (
            client.post(url + "/quizzes", json=request | {"difficulty": "hard"}).status_code == 409
        )
        assert len(author.calls) == 6
        template = client.post(
            url + "/materials",
            files={"file": ("paper.txt", b"Which index suits this lookup? Explain.")},
        ).json()["id"]
        similar = client.post(
            url + "/quizzes",
            json=request
            | {
                "request_id": "imitate",
                "template_material_id": template,
                "count": 1,
                "question_types": ["written"],
            },
        )
        assert similar.status_code == 201, similar.text
        assert "Which index" in json.dumps(author.calls[-1][1]["template"])
        assert [c["question_type"] for c in similar.json()["questions"]] == ["written"]
    with api(tmp_path, author) as client:
        assert client.get(url + "/quizzes/" + quiz["id"]).json() == quiz
        assert len(client.get(url + "/quizzes").json()) == 2
        for card, answer, score in zip(
            quiz["questions"],
            ["D", "true", '["label","address"]', "我懂了", "合成解释", "return x"],
            ["incorrect", "correct", "correct", "unconfirmed", "unconfirmed", "unconfirmed"],
            strict=True,
        ):
            req = {
                "submission_id": card["question_id"],
                "answer": answer,
                "question_id": card["question_id"],
                "objective_id": request["objective_id"],
                "material_ids": request["material_ids"],
            }
            turn = client.post(url + "/turns", json=req).raise_for_status().json()
            assert (turn["score"], turn["answer"], turn["next_action"]) == (score, answer, None)
        [wrong] = client.get(url + "/practice/mistakes").json()
        assert wrong["question_id"] == quiz["questions"][0]["question_id"]
        assert wrong["answer"] == "D" and wrong["attempt_id"]


@pytest.mark.parametrize("broken", ["choice", "concept", "fill_in_blank"])
def test_invalid_generated_type_never_publishes_partial_set(tmp_path, broken):
    author = FixedAuthor(broken)
    with api(tmp_path, author) as client:
        url, request = setup_quiz(client)
        response = client.post(url + "/quizzes", json=request)
        assert response.status_code == 422, response.text
        assert client.get(url + "/quizzes").json() == []
        assert sum(c["question_type"] == broken for _, c in author.calls) == 2


def test_no_eligible_basis_does_not_call_author_or_issue(tmp_path):
    author = FixedAuthor()
    with api(tmp_path, author) as client:
        url, request = setup_quiz(client)
        assert client.post(url + "/quizzes", json=request | {"material_ids": []}).status_code == 422
        assert author.calls == []


def test_practice_replay_still_requires_the_question_identity(tmp_path):
    with api(tmp_path, FixedAuthor()) as c:
        url, req = setup_quiz(c)
        q = c.post(url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]}).json()[
            "questions"
        ][0]
        args = {
            "submission_id": "one",
            "objective_id": q["objective_id"],
            "answer": "A",
            "material_ids": req["material_ids"],
        }
        c.post(url + "/turns", json=args | {"question_id": q["question_id"]}).raise_for_status()
        assert c.post(url + "/turns", json=args).status_code == 409


def test_self_report_in_fill_answer_cannot_enter_mistake_list(tmp_path):
    with api(tmp_path, FixedAuthor()) as c:
        url, req = setup_quiz(c)
        card = c.post(
            url + "/quizzes", json=req | {"count": 1, "question_types": ["fill_in_blank"]}
        ).json()["questions"][0]
        for raw in ("我懂了", '["我懂了","我会了"]', '["label","我懂了"]', '["label","  "]'):
            answer = (
                c.post(
                    url + "/turns",
                    json={
                        "submission_id": raw,
                        "objective_id": card["objective_id"],
                        "question_id": card["question_id"],
                        "answer": raw,
                        "material_ids": req["material_ids"],
                    },
                )
                .raise_for_status()
                .json()
            )
            assert answer["score"] == "unconfirmed"
        assert c.get(url + "/practice/mistakes").json() == []
