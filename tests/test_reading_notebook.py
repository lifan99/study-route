from test_app import api
from test_quiz_workflow import TEXT, FixedAuthor, setup_quiz


class BookAuthor(FixedAuthor):
    def compose(self, *, name, instructions, context, schema):
        if name == "book_outline":
            return {"title": "Index", "chapters": ["Lookup"]}
        if name == "book_chapter":
            return {
                "text": "Find a label.",
                "sources": [{"passage_id": context["passages"][0]["id"], "quote": TEXT}],
            }
        if name == "note_rewrite":
            return {"text": "Revised study notes"}
        return super().compose(name=name, instructions=instructions, context=context, schema=schema)


def test_resume_edition_annotate_and_rewrite_block_without_a_student_turn(tmp_path):
    with api(tmp_path, BookAuthor()) as c:
        url, req = setup_quiz(c)
        [m] = c.get(url + "/materials").json()
        anchor = {"material_id": m["id"], "version": m["version"], "unit": 1}
        response = c.put(url + "/reading", json=anchor)
        assert response.status_code == 200, response.text
        block = c.get(
            url + "/materials/" + m["id"] + "/versions/" + m["version"] + "/units/1"
        ).json()["blocks"][0]
        anchor |= {"passage_id": block["id"]}
        note = (
            c.post(
                url + "/notes",
                json={"title": "reading", "blocks": [{"text": "My notes", "source": anchor}]},
            )
            .raise_for_status()
            .json()
        )
        annotation = (
            c.post(url + "/annotations", json={"source": anchor, "text": "Margin comment"})
            .raise_for_status()
            .json()
        )
        assert annotation["id"] and c.get(url + "/annotations").json()[0]["source"] == anchor
        rewrite = (
            c.post(
                url + "/notes/" + note["id"] + "/rewrite",
                json={"revision": 1, "block": 0, "instruction": "简写"},
            )
            .raise_for_status()
            .json()
        )
        assert rewrite["revision"] == 2 and rewrite["blocks"][0]["text"] == "Revised study notes"
        assert (
            c.put(
                url + "/notes/" + note["id"],
                json={"revision": 1, "title": "outdated", "blocks": []},
            ).status_code
            == 409
        )
        assert (
            c.get(url + "/notes/" + note["id"] + "?revision=1").json()["blocks"][0]["text"]
            == "My notes"
        )
        other, unused = setup_quiz(c)
        assert (
            c.post(other + "/annotations", json={"source": anchor, "text": "no"}).status_code == 404
        )
        assert c.get(other + "/notes/" + note["id"]).status_code == 404
        c.post(
            url + "/materials", files={"file": ("index.txt", b"New index edition.")}
        ).raise_for_status()
        assert c.get(url + "/reading").json()["version"] == m["version"]
        assert c.get(url).json()["turns"] == []


def test_book_checks_are_scoped_shared_quizzes_and_invalid_path_is_unlinked(tmp_path):
    with api(tmp_path, BookAuthor()) as c:
        url, req = setup_quiz(c)
        run = c.post(
            url + "/activities",
            json={
                "request_id": "book",
                "activity": "book",
                "prompt": "index",
                "material_ids": req["material_ids"],
            },
        ).json()
        book = url + "/activities/" + run["id"]
        c.post(book + "/advance").raise_for_status()
        c.post(book + "/confirm-proposal").raise_for_status()
        c.post(book + "/advance").raise_for_status()
        c.post(book + "/confirm").raise_for_status()
        assert c.post(book + "/advance").raise_for_status().json()["state"] == "completed"
        body = req | {"count": 1, "question_types": ["choice"]}
        paper = c.post(book + "/chapters/0/quizzes", json=body)
        assert paper.status_code == 201, paper.text
        q = paper.json()["questions"][0]["question_id"]
        ans = {
            "question_id": q,
            "objective_id": req["objective_id"],
            "submission_id": "book",
            "answer": "A",
            "path_id": "obsolete",
            "material_ids": req["material_ids"],
        }
        turn = c.post(url + "/turns", json=ans).raise_for_status().json()
        assert turn["score"] == "correct" and turn["learning_path_id"] is None
        assert c.post(url + "/turns", json=ans).json() == turn
        assert len(c.get(url).json()["turns"]) == 1


def test_seen_passage_links_once_to_matching_quiz_in_session(tmp_path):
    with api(tmp_path, BookAuthor()) as client:
        url, req = setup_quiz(client)
        m = client.get(url + "/materials").json()[0]
        edition = url + "/materials/" + m["id"] + "/versions/" + m["version"]
        block = client.get(edition + "/units/1").json()["blocks"][0]
        source = {
            "material_id": m["id"],
            "version": m["version"],
            "unit": 1,
            "passage_id": block["id"],
        }
        display = {"source": source, "session_id": "read", "objective_id": req["objective_id"]}
        opened = client.post(url + "/reading/display", json=display)
        assert opened.status_code == 200, opened.text
        event = opened.json()["id"]
        assert client.post(url + "/reading/display", json=display).json()["id"] == event
        client.post(
            url + "/lessons/" + event + "/display", json={"delivery": "delivered"}
        ).raise_for_status()
        paper = (
            client.post(
                url + "/reading/quizzes",
                json={"source": source, "body": req | {"count": 1, "question_types": ["choice"]}},
            )
            .raise_for_status()
            .json()
        )
        q = paper["questions"][0]
        body = {
            "session_id": "read",
            "objective_id": q["objective_id"],
            "question_id": q["question_id"],
            "submission_id": "read-answer",
            "answer": "A",
            "material_ids": req["material_ids"],
        }
        result = client.post(url + "/turns", json=body).raise_for_status().json()
        assert result["status"] == "assisted" and event in result["key_hint_ids"]
        assert client.post(url + "/turns", json=body).json() == result
        assert len(client.get(url).json()["turns"]) == 1


def test_reopen_last_read_book_chapter_without_creating_an_attempt(tmp_path):
    class TwoChapters(BookAuthor):
        def compose(self, **kw):
            if kw["name"] == "book_outline":
                return {"title": "Book", "chapters": ["Labels", "Addresses"]}
            return super().compose(**kw)

    with api(tmp_path, TwoChapters()) as c:
        url, req = setup_quiz(c)
        run = c.post(
            url + "/activities",
            json={
                "request_id": "edition",
                "activity": "book",
                "prompt": "index",
                "material_ids": req["material_ids"],
            },
        ).json()
        book = url + "/activities/" + run["id"]
        for action in ("advance", "confirm-proposal", "advance", "confirm", "advance", "advance"):
            c.post(book + "/" + action).raise_for_status()
        pos = c.put(book + "/place", json={"chapter": 1})
        assert pos.status_code == 200, pos.text
        assert c.put(book + "/place", json={"chapter": 2}).status_code == 422
    with api(tmp_path, TwoChapters()) as c:
        assert c.get(book + "/place").json() == {"chapter": 1}
        assert c.get(book).json()["output"]["chapters"][1]["sources"][0]["version"]
        assert c.get(url).json()["turns"] == []
