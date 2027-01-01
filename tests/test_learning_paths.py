import json

import httpx
import pytest
from chat_activity_client import chat_client
from test_activity_runs import observed
from test_app import api
from test_quiz_workflow import TEXT, FixedAuthor, setup_quiz


class LessonAuthor(FixedAuthor):
    def compose(self, *, name, instructions, context, schema):
        if name == "learning_lesson":
            passage = context["passages"][0]
            return {
                "text": "Use the label to find its address.",
                "coverage": "partial",
                "gap": "没有说明何时更新索引。",
                "sources": [{"passage_id": passage["id"], "quote": TEXT}],
            }
        return super().compose(name=name, instructions=instructions, context=context, schema=schema)


def test_path_changes_reject_cycles_and_self_report_keeps_its_source(tmp_path):
    with api(tmp_path, LessonAuthor()) as client:
        url, req = setup_quiz(client)
        a = req["objective_id"]
        b = client.post(url + "/objectives", json={"goal": "解释目标乙"}).json()["id"]
        items = [
            {"objective_id": a, "kind": "memory"},
            {"objective_id": b, "kind": "design", "prerequisites": [a]},
        ]
        body = {
            "name": "两项目标",
            "strategy": "teach_first",
            "modules": [{"name": "起步", "objectives": items}],
        }
        response = client.post(url + "/paths", json=body)
        assert response.status_code == 201, response.text
        path = url + "/paths/" + response.json()["id"]
        for prereq in ([a], [b], ["missing"]):
            broken = body | {
                "modules": [
                    {"name": "起步", "objectives": [items[0] | {"prerequisites": prereq}, items[1]]}
                ]
            }
            assert client.post(path + "/preview", json=broken).status_code == 422
        assert client.get(path).json()["modules"][0]["objectives"][0]["prerequisites"] == []
        assert (
            client.post(
                path + "/objectives/" + a + "/preference", json={"state": "self_reported"}
            ).status_code
            == 200
        )
        progress = client.get(path).json()["progress"][a]
        assert progress["self_reported"] and not progress["assessed_mastered"]
        another = client.post(
            url + "/paths", json=body | {"name": "先测", "strategy": "probe_first"}
        ).json()
        assert client.post(path + "/activate").status_code == 200
        assert (
            client.get(url + "/paths").json()["active_path_id"]
            == response.json()["id"]
            != another["id"]
        )


def test_lesson_sends_teaching_style_without_saved_memory(tmp_path):
    from study_route.agent.runtime import OpenAICompatibleModel

    requests = []

    def receive(request):
        body = json.loads(request.content)
        requests.append(body)
        passage = json.loads(body["messages"][-1]["content"])["passages"][0]
        lesson = {
            "text": TEXT,
            "coverage": "full",
            "gap": "",
            "sources": [{"passage_id": passage["id"], "quote": TEXT}],
        }
        choice = {"finish_reason": "stop", "message": {"content": json.dumps(lesson)}}
        return httpx.Response(200, json={"choices": [choice]})

    model = OpenAICompatibleModel(
        base_url="http://127.0.0.1/v1", model="teacher", transport=httpx.MockTransport(receive)
    )
    with api(tmp_path, model) as c:
        url, req = setup_quiz(c)
        memory = {"text": "prefer diagrams", "source": "reading journal", "enabled": True}
        c.post(url + "/organizer/memories", json=memory).raise_for_status()
        settings = {"style": "questions", "week_start": 7}
        c.put(url + "/organizer/settings", json=settings).raise_for_status()
        lesson = {k: req[k] for k in ("objective_id", "material_ids")}
        result = c.post(url + "/lessons", json=lesson).raise_for_status().json()

    (sent,) = requests
    assert json.loads(sent["messages"][-1]["content"])["preferences"] == {"style": "questions"}
    assert memory["text"] not in str(sent) and memory["source"] not in str(sent)
    assert result["sources"][0]["quote"] == TEXT


def test_lesson_before_issuance_freezes_related_sources_and_late_receipts(tmp_path):
    with api(tmp_path, LessonAuthor()) as client:
        url, req = setup_quiz(client)
        lesson = client.post(
            url + "/lessons",
            json={"objective_id": req["objective_id"], "material_ids": req["material_ids"]},
        )
        assert lesson.status_code == 201, lesson.text
        lesson = lesson.json()
        assert (
            lesson["coverage"] == "partial"
            and lesson["gap"]
            and lesson["sources"][0]["quote"] == TEXT
        )
        assert client.get(url).json()["turns"] == []
        q = client.post(
            url + "/quizzes", json=req | {"count": 2, "question_types": ["choice"]}
        ).json()["questions"]
        issue = {
            "objective_id": req["objective_id"],
            "request_id": "pose",
            "question_id": q[0]["question_id"],
            "in_reply_to": None,
            "session_id": lesson["session_id"],
        }
        client.post(
            url + "/lessons/" + lesson["id"] + "/display", json={"delivery": "uncertain"}
        ).raise_for_status()
        client.post(url + "/questions", json=issue).raise_for_status()
        body = {
            "objective_id": req["objective_id"],
            "session_id": lesson["session_id"],
            "question_id": q[0]["question_id"],
            "submission_id": "first",
            "answer": "A",
            "material_ids": req["material_ids"],
        }
        first = client.post(url + "/turns", json=body).raise_for_status().json()
        assert first["score"] == "correct" and first["status"] == "unconfirmed"
        client.post(
            url + "/lessons/" + lesson["id"] + "/display", json={"delivery": "delivered"}
        ).raise_for_status()
        assert client.post(url + "/turns", json=body).json() == first
        after = (
            client.post(url + "/turns", json=body | {"submission_id": "again"})
            .raise_for_status()
            .json()
        )
        assert after["status"] == "assisted" and lesson["id"] in after["key_hint_ids"]
        independent = (
            client.post(
                url + "/turns",
                json=body | {"submission_id": "other", "question_id": q[1]["question_id"]},
            )
            .raise_for_status()
            .json()
        )
        assert independent["status"] == "independent"
        separate = (
            client.post(
                url + "/turns",
                json=body
                | {
                    "session_id": "a different study session",
                    "submission_id": "same-card-new-session",
                },
            )
            .raise_for_status()
            .json()
        )
        assert separate["status"] == "independent" and lesson["id"] not in separate["key_hint_ids"]


def test_learning_accepts_a_self_report_without_scoring_it_as_evidence(tmp_path):
    from test_app import pdf
    from test_short_answer_flow import Tutor

    with api(tmp_path, Tutor()) as client:
        pid = client.post("/api/projects", json={"title": "合成目标", "goal": "Velocity"}).json()[
            "id"
        ]
        url = "/api/projects/" + pid
        mat = client.post(url + "/materials", files={"file": ("reference.pdf", pdf())}).json()["id"]
        answer = (
            client.post(
                url + "/turns",
                json={"submission_id": "own", "answer": "我懂了", "material_ids": [mat]},
            )
            .raise_for_status()
            .json()
        )
        assert answer["status"] == "unconfirmed" and answer["next_action"] == "ask_for_explanation"


def test_leave_a_lesson_then_resume_its_original_text_and_next_action(tmp_path):
    with api(tmp_path, LessonAuthor()) as c:
        url, req = setup_quiz(c)
        oid = req["objective_id"]
        path = c.post(
            url + "/paths",
            json={
                "name": "read",
                "strategy": "teach_first",
                "modules": [
                    {"name": "one", "objectives": [{"objective_id": oid, "kind": "concept"}]}
                ],
            },
        ).json()["id"]
        lesson = c.post(
            url + "/lessons",
            json={"path_id": path, "objective_id": oid, "material_ids": req["material_ids"]},
        )
        assert lesson.status_code == 201, lesson.text
        lesson = lesson.json()
        c.post(
            url + "/lessons/" + lesson["id"] + "/display", json={"delivery": "uncertain"}
        ).raise_for_status()
        c.post(
            url + "/lessons/" + lesson["id"] + "/display", json={"delivery": "delivered"}
        ).raise_for_status()
    with api(tmp_path, LessonAuthor()) as c:
        view = c.get(url + "/paths/" + path).json()
        assert view["progress"][oid]["last_lesson_id"] == lesson["id"]
        assert not view["progress"][oid]["assessed_mastered"]
        assert c.get(url + "/lessons/" + lesson["id"]).json() == lesson
        reopened = c.post(url + "/lessons/" + lesson["id"] + "/reopen").raise_for_status().json()
        assert reopened["text"] == lesson["text"] and reopened["session_id"] != lesson["session_id"]
        assert c.get(url + "/paths/" + path + "/queue").json()["next"]["reason"] == "probe"
        assert c.get(url).json()["turns"] == []


def test_invalid_model_lesson_does_not_echo_private_generated_fields(tmp_path):
    class Malformed(LessonAuthor):
        def compose(self, **kw):
            return {"text": {"private": "SYNTHETIC-PRIVATE-INPUT"}}

    with api(tmp_path, Malformed()) as c:
        url, req = setup_quiz(c)
        response = c.post(
            url + "/lessons",
            json={"objective_id": req["objective_id"], "material_ids": req["material_ids"]},
        )
        assert response.status_code == 422
        assert "SYNTHETIC-PRIVATE-INPUT" not in response.text


def test_related_material_selection_does_not_link_another_passage_to_this_card(tmp_path):
    with api(tmp_path, LessonAuthor()) as c:
        url, req = setup_quiz(c)
        q = c.post(url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]}).json()[
            "questions"
        ][0]
        other = c.post(
            url + "/materials",
            files={"file": ("other.txt", (TEXT + " This is a separate discussion.").encode())},
        ).json()["id"]
        session = "second-source"
        lesson = (
            c.post(
                url + "/lessons",
                json={
                    "objective_id": q["objective_id"],
                    "question_id": q["question_id"],
                    "session_id": session,
                    "material_ids": [other],
                },
            )
            .raise_for_status()
            .json()
        )
        for delivery in ("uncertain", "delivered"):
            c.post(
                url + "/lessons/" + lesson["id"] + "/display", json={"delivery": delivery}
            ).raise_for_status()
        turn = (
            c.post(
                url + "/turns",
                json={
                    "objective_id": q["objective_id"],
                    "question_id": q["question_id"],
                    "session_id": session,
                    "submission_id": "grade",
                    "answer": "A",
                    "material_ids": [*req["material_ids"], other],
                },
            )
            .raise_for_status()
            .json()
        )
        assert turn["status"] == "independent" and not turn["key_hint_ids"]


class MasteryQuizAuthor(FixedAuthor):
    # Distinct questions from the same passage: input, output, and the mapping direction.
    questions = (
        ("What does this index take as input?", ["A label", "An address", "A date", "A weight"]),
        (
            "What does the index return for a label?",
            ["An address", "A label", "A date", "A weight"],
        ),
        (
            "In which direction does the index map?",
            ["Label to address", "Address to label", "Date to weight", "Weight to date"],
        ),
    )

    def compose(self, *, name, instructions, context, schema):
        card = super().compose(name=name, instructions=instructions, context=context, schema=schema)
        prompt, options = self.questions[context["position"] - 1]
        return card | {"prompt": prompt, "options": options}


def _start_quantitative_path(client, url, objective_id, kind):
    return (
        client.post(
            url + "/paths",
            json={
                "name": "跨题掌握",
                "strategy": "probe_first",
                "modules": [
                    {"name": "练习", "objectives": [{"objective_id": objective_id, "kind": kind}]}
                ],
            },
        )
        .raise_for_status()
        .json()["id"]
    )


def _submit_practice_card(client, url, req, path, question_id, key, answer="A"):
    client.post(
        url + "/questions",
        json={
            "objective_id": req["objective_id"],
            "question_id": question_id,
            "request_id": "issue-" + key,
            "path_id": path,
            "in_reply_to": None,
        },
    ).raise_for_status()
    return (
        client.post(
            url + "/turns",
            json={
                "question_id": question_id,
                "objective_id": req["objective_id"],
                "path_id": path,
                "submission_id": key,
                "material_ids": req["material_ids"],
                "answer": answer,
            },
        )
        .raise_for_status()
        .json()
    )


@pytest.mark.parametrize("kind", ["memory", "procedure"])
def test_quantitative_mastery_counts_distinct_cards_and_keeps_each_retake(tmp_path, kind):
    """Reopen and correctly retake one card three times, then solve two unseen cards."""
    with api(tmp_path, MasteryQuizAuthor()) as client:
        url, req = setup_quiz(client)
        oid = req["objective_id"]
        path = _start_quantitative_path(client, url, oid, kind)
        path_url = url + "/paths/" + path
        paper = (
            client.post(url + "/quizzes", json=req | {"count": 3, "question_types": ["choice"]})
            .raise_for_status()
            .json()
        )
        cards = [q["question_id"] for q in paper["questions"]]

        def submit(index, key, answer="A"):
            return _submit_practice_card(client, url, req, path, cards[index], key, answer)

        repeats = [submit(0, str(i)) for i in range(3)]
        assert len({t["attempt_id"] for t in repeats}) == 3
        progress = client.get(path_url).json()["progress"][oid]
        assert not progress["assessed_mastered"], progress
        b = submit(1, "second")
        assert not client.get(path_url).json()["progress"][oid]["assessed_mastered"]
        c = submit(2, "third")
        progress = client.get(path_url).json()["progress"][oid]
        assert progress["assessed_mastered"]
        assert set(progress["evidence_ids"]) == {repeats[-1]["id"], b["id"], c["id"]}

        def revise_path(path_url, json):
            preview = client.post(path_url + "/preview", json=json).raise_for_status().json()
            return client.put(path_url, json=preview)

        # Three correctly answered cards cannot verify an unobserved visual task.
        changed = (
            revise_path(
                path_url,
                json={
                    "name": "跨题掌握",
                    "strategy": "probe_first",
                    "modules": [
                        {
                            "name": "练习",
                            "objectives": [
                                {
                                    "objective_id": oid,
                                    "kind": kind,
                                    "required_visual_tasks": ["interpret_diagram"],
                                }
                            ],
                        }
                    ],
                },
            )
            .raise_for_status()
            .json()["progress"][oid]
        )
        assert changed["score"] == progress["score"] and changed["visual_achievements"] == []
        assert not changed["assessed_mastered"]
        revise_path(
            path_url,
            json={
                "name": "跨题掌握",
                "strategy": "probe_first",
                "modules": [{"name": "练习", "objectives": [{"objective_id": oid, "kind": kind}]}],
            },
        ).raise_for_status()
        submit(0, "new-error", "D")
        assert not client.get(path_url).json()["progress"][oid]["assessed_mastered"]
        assert len(client.get(url).json()["turns"]) == 6


def test_quantitative_mastery_counts_reissued_identical_questions_once(tmp_path):
    with api(tmp_path, MasteryQuizAuthor()) as client:
        url, req = setup_quiz(client)
        oid = req["objective_id"]
        path = _start_quantitative_path(client, url, oid, "memory")
        cards = [
            client.post(
                url + "/quizzes",
                json=req | {"request_id": f"quiz-{i}", "count": 1, "question_types": ["choice"]},
            )
            .raise_for_status()
            .json()["questions"][0]
            for i in range(3)
        ]
        assert len({card["question_id"] for card in cards}) == 3
        assert [card["prompt"] for card in cards] == [cards[0]["prompt"]] * 3

        attempts = [
            _submit_practice_card(client, url, req, path, card["question_id"], f"answer-{i}")
            for i, card in enumerate(cards)
        ]
        assert all(attempt["status"] == "independent" for attempt in attempts)
        history = client.get(url).raise_for_status().json()["turns"]
        assert {turn["id"] for turn in history} == {attempt["id"] for attempt in attempts}
        assert len(history) == 3

        progress = client.get(f"{url}/paths/{path}").raise_for_status().json()["progress"][oid]
        assert progress["evidence_ids"] == [attempts[-1]["id"]]
        assert progress["score"] == 0.5
        assert not progress["assessed_mastered"]


def test_reopened_workspace_keeps_chat_path_and_reader_on_the_same_edition(tmp_path):
    with api(tmp_path, LessonAuthor()) as c:
        url, req = setup_quiz(c)
        other, foreign = setup_quiz(c)
        goal = req["objective_id"]
        material = c.get(url + "/materials").json()[0]
        path = (
            c.post(
                url + "/paths",
                json={
                    "name": "合成路径",
                    "strategy": "teach_first",
                    "modules": [
                        {"name": "索引", "objectives": [{"objective_id": goal, "kind": "concept"}]}
                    ],
                },
            )
            .raise_for_status()
            .json()["id"]
        )
        lesson = (
            c.post(
                url + "/lessons",
                json={"objective_id": goal, "path_id": path, "material_ids": [material["id"]]},
            )
            .raise_for_status()
            .json()
        )
        c.post(
            url + "/lessons/" + lesson["id"] + "/display", json={"delivery": "uncertain"}
        ).raise_for_status()
        ref = lesson["sources"][0]
        pointer = {
            "material_id": material["id"],
            "version": material["version"],
            "unit": ref["page"],
            "passage_id": ref["passage_id"],
        }
        c.put(url + "/reading", json=pointer).raise_for_status()
        request = {
            "activity": "chat",
            "request_id": "same",
            "prompt": "index",
            "objective_id": goal,
            "material_ids": [material["id"]],
        }
        # A lesson model alone has no consent to use these sources in chat.
        assert c.post(url + "/activities", json=request).status_code == 403
    with chat_client(tmp_path, url, [material["id"]]) as c:
        job = c.post(url + "/activities", json=request).raise_for_status().json()
        observed(c, url + "/runs/activity/" + job["id"], "completed")
        c.post(
            url + "/materials", files={"file": ("index.txt", b"Replaced edition.")}
        ).raise_for_status()
    with api(tmp_path, LessonAuthor()) as c:
        recovered = c.get(url + "/activities/" + job["id"]).raise_for_status().json()
        assert recovered["editions"] == {material["id"]: material["version"]}
        progress = c.get(url + "/paths/" + path).raise_for_status().json()["progress"][goal]
        assert progress["last_lesson_sources"] == [ref]
        assert c.get(url + "/reading").json() == pointer
        assert c.get(other + "/paths/" + path).status_code == 404
        assert c.get(other + "/activities/" + job["id"]).status_code == 404
        assert c.put(other + "/reading", json=pointer).status_code == 404
        assert c.get(other + "/reading").json() is None
        assert c.get(other + "/activities").json() == []
        assert c.get(other + "/paths").json()["paths"] == []
        assert c.get(other + "/materials").json()[0]["id"] == foreign["material_ids"][0]
