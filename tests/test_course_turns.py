"""Course answers should see the chosen passage even without a keyword match."""

import json
from contextlib import closing
from io import BytesIO

import httpx
import pytest
from reportlab.pdfgen.canvas import Canvas
from test_agent import envelope, model, output
from test_app import pdf, project
from test_materials import pdf_bytes
from test_study_engine import client as study_client
from test_study_runs import observed

from study_route.db import connect

TEXT = "Velocity changes when direction changes."
ANSWER = "即使汽车的时速不变，转弯也会使速度发生变化，因为运动方向变了。"


def unexpected_send(request):
    pytest.fail("A course reference cannot authorize a model request")


def queued_passages(root, client, url, body):
    run = client.post(url + "/runs/study", json=body).raise_for_status().json()
    assert run["state"] == "queued"
    with closing(connect(root)) as db:
        row = db.execute(
            "SELECT frozen FROM study_execution WHERE turn_id=?", (run["run_id"],)
        ).fetchone()
        return json.loads(row["frozen"])["context"]["passages"]


def upload(client, url, data, name="chapter.pdf"):
    return client.post(url + "/materials", files={"file": (name, data)}).raise_for_status().json()


def course_submission(client, *, issue=True, second=False):
    url = "/api/projects/" + project(client)
    source = pdf_bytes("Speed is a scalar.", TEXT) if second else pdf()
    material = upload(client, url, source)
    course = (
        client.post(
            url + "/courses",
            json={"name": "速度", "strategy": "probe_first", "material_ids": [material["id"]]},
        )
        .raise_for_status()
        .json()
    )
    oid = course["modules"][0]["objectives"][-1]["objective_id"]
    link = {"path_id": course["id"], "objective_id": oid, "in_reply_to": None}
    if issue:
        question = (
            client.post(url + "/questions", json=link | {"request_id": "initial"})
            .raise_for_status()
            .json()
        )
        link["question_id"] = question["question_id"]
    body = link | {"submission_id": "first", "material_ids": [material["id"]], "answer": ANSWER}
    return url, course, body


def test_course_answer_in_another_language_uses_its_original_passage(tmp_path):
    with closing(study_client(tmp_path, model(unexpected_send), study_v2=True)) as client:
        url, course, body = course_submission(client)
        (first,) = queued_passages(tmp_path, client, url, body)
        ref = course["basis"][body["objective_id"]]
        assert first["id"] == ref["passage_id"] and first["text"] == TEXT


def test_course_source_keeps_a_matching_example_and_its_neighboring_definition(tmp_path):
    example = "Rotation alters the vector."
    definition = "A vector has a magnitude and a direction."
    stream = BytesIO()
    pdf = Canvas(stream, invariant=True)
    pdf.drawString(40, 750, example)
    pdf.drawString(40, 722, definition)
    pdf.save()
    with closing(study_client(tmp_path, model(unexpected_send), study_v2=True)) as client:
        url, course, body = course_submission(client)
        lesson = upload(client, url, stream.getvalue(), "lesson.pdf")
        index = "\n\n".join(f"vector appendix {s}" for s in "abcde")
        extra = upload(client, url, index.encode(), "index.txt")
        body["material_ids"].extend([lesson["id"], extra["id"]])
        body["answer"] = example
        hits = queued_passages(tmp_path, client, url, body)
        assert hits[0]["id"] == course["basis"][body["objective_id"]]["passage_id"]
        assert len({p["id"] for p in hits}) == len(hits) == 5
        assert {p["text"] for p in hits if p["material_id"] == lesson["id"]} == {
            example,
            definition,
        }


@pytest.mark.parametrize("overlap", [False, True])
def test_exact_goal_leads_up_to_five_distinct_passages(tmp_path, overlap):
    with closing(study_client(tmp_path, model(unexpected_send), study_v2=True)) as client:
        url, course, body = course_submission(client, second=True)
        more = "\n\n".join(f"汽车转弯时的运动记录，样本 {n}。" for n in range(7))
        other = upload(client, url, more.encode(), "记录.txt")
        body["material_ids"].append(other["id"])
        if overlap:
            body["answer"] += " Velocity changes when direction changes."
        first, *remaining = queued_passages(tmp_path, client, url, body)
        assert first["id"] == course["basis"][body["objective_id"]]["passage_id"]
        assert first["page"] == 2 and first["text"] == TEXT
        assert len({p["id"] for p in remaining}) == len(remaining) == 4
        assert all(p["material_id"] == other["id"] for p in remaining)


@pytest.mark.parametrize(
    "change", ["manual", "no_path", "deselected", "replaced", "preview", "parser", "unit", "quote"]
)
def test_unavailable_course_source_keeps_normal_selected_search(tmp_path, change):
    with closing(study_client(tmp_path, model(unexpected_send), study_v2=True)) as client:
        url, course, body = course_submission(client)
        if change == "manual":
            spec = {k: course[k] for k in ("name", "strategy", "modules")}
            body["path_id"] = client.post(url + "/paths", json=spec).raise_for_status().json()["id"]
        elif change == "no_path":
            del body["path_id"]
        elif change == "deselected":
            body["material_ids"] = []
        elif change == "replaced":
            upload(client, url, pdf_bytes("New edition."))
        else:
            with closing(connect(tmp_path)) as db, db:
                if change == "preview":
                    db.execute("UPDATE material_passages SET evidence_use='preview_only'")
                else:
                    db.execute(
                        "UPDATE course_basis SET refs=json_set(refs,?,?)",
                        (f'$."{body["objective_id"]}".{change}', 2 if change == "unit" else "old"),
                    )
        other = upload(client, url, "汽车转弯时的运动记录。".encode(), "记录.txt")
        body["material_ids"].append(other["id"])
        (hit,) = queued_passages(tmp_path, client, url, body)
        assert hit["material_id"] == other["id"]


@pytest.mark.parametrize("remove_at", [None, "material_coverage", "teaching_suggestion"])
def test_course_still_belongs_to_goal_at_each_send_and_publication(tmp_path, remove_at):
    calls = []

    def respond(request):
        data = json.loads(request.content)
        stage = data["response_format"]["json_schema"]["name"]
        calls.append((stage, data["messages"][-1]["content"]))
        if stage == remove_at:
            client.post(path + "/apply", json=preview).raise_for_status()
        if stage == "material_coverage":
            return httpx.Response(200, json=envelope({"status": "full", "missing_basis": ""}))
        return httpx.Response(
            200, json=envelope(output(support=[{"passage_id": "p1", "quote": TEXT}]))
        )

    with study_client(tmp_path, model(respond, coverage=respond), study_v2=True) as client:
        # A direct answer without a separate issuance receipt permits a concurrent path edit.
        url, course, body = course_submission(client, issue=False, second=True)
        path = url + "/paths/" + course["id"]
        spec = {k: course[k] for k in ("name", "strategy", "modules")}
        spec["modules"][0]["objectives"].pop()
        preview = client.post(path + "/preview", json=spec).raise_for_status().json()
        turn = client.post(url + "/turns", json=body).raise_for_status().json()
        page = observed(
            client, url + "/runs/study/" + turn["id"], "failed" if remove_at else "completed"
        )
        count = 1 if remove_at == "material_coverage" else 2
        assert [name for name, _ in calls] == ["material_coverage", "teaching_suggestion"][:count]
        assert all(TEXT in message for _, message in calls)
        if remove_at:
            assert page["reason"] == "material_changed"
            snapshot = client.get(url, params={"objective_id": body["objective_id"]}).json()
            (saved,) = snapshot["turns"]
            assert saved["error_code"] == page["reason"] and saved["answer"] == body["answer"]
            assert not saved["text"] and saved["next_question_id"] is None
        else:
            assert (
                client.post(url + "/turns", json=body).json()["next_action"]
                == "verify_in_new_situation"
            )
            assert len(calls) == 2


def test_legacy_study_does_not_gain_a_new_model_send(tmp_path):
    tutor = model(unexpected_send, coverage=unexpected_send)
    with study_client(tmp_path, tutor, study_permits=lambda *_: False) as client:
        url, _, body = course_submission(client)
        turn = client.post(url + "/turns", json=body).raise_for_status().json()
        assert turn["state"] == "completed" and turn["answer"] == ANSWER
        assert not turn["retrieved"] and not turn["usage"]


def test_selected_course_does_not_grant_model_permission(tmp_path):
    tutor = model(unexpected_send, coverage=unexpected_send)
    with study_client(tmp_path, tutor, study_v2=True, study_permits=lambda *_: False) as client:
        url, _, body = course_submission(client)
        run = client.post(url + "/runs/study", json=body).raise_for_status().json()
        failed = observed(client, url + "/runs/study/" + run["run_id"], "failed")
        assert failed["reason"] == "egress_denied" and not failed["usage"]


def test_transfer_keeps_only_the_passage_used_to_issue_it(tmp_path):
    example = "汽车转弯时的运动方向会改变。"
    contexts = []

    def respond(request):
        data = json.loads(request.content)
        context = json.loads(data["messages"][-1]["content"])
        contexts.append([p["text"] for p in context["passages"]])
        ref = {"passage_id": "p2" if context["stage"] == "initial" else "p1", "quote": example}
        return httpx.Response(200, json=envelope(output(support=[ref])))

    def answer(body):
        run = client.post(url + "/runs/study", json=body).raise_for_status().json()
        observed(client, url + "/runs/study/" + run["run_id"], "completed")
        return client.post(url + "/turns", json=body).raise_for_status().json()

    with study_client(tmp_path, model(respond), study_v2=True) as client:
        url, _, body = course_submission(client)
        extra = upload(client, url, example.encode(), "实例.txt")
        body["material_ids"].append(extra["id"])
        initial = answer(body)
        assert initial["next_action"] == "verify_in_new_situation"
        followup = body | {
            "in_reply_to": initial["id"],
            "question_id": initial["next_question_id"],
            "submission_id": "next",
        }
        transfer = answer(followup)
        assert transfer["stage"] == "transfer"
        assert contexts == [[TEXT, example], [example]]


def test_old_queued_run_keeps_its_original_search_results(tmp_path):
    seen = []

    def respond(request):
        seen.append(json.loads(request.content)["messages"][-1]["content"])
        return httpx.Response(200, json=envelope({"status": "missing", "missing_basis": ""}))

    tutor = model(respond, coverage=respond)
    # Admit without a worker, then reproduce the pre-upgrade lexical-only checkpoint.
    with closing(study_client(tmp_path, tutor, study_v2=True)) as client:
        url, _, body = course_submission(client)
        other_text = "汽车转弯时的运动记录。"
        extra = upload(client, url, other_text.encode(), "记录.txt")
        body["material_ids"].append(extra["id"])
        run = client.post(url + "/runs/study", json=body).raise_for_status().json()
        assert run["state"] == "queued"
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                """UPDATE study_execution SET frozen=json_remove(frozen,
                   '$.course_passage_id','$.context.passages[0]','$.provenance.retrieved[0]')
                   WHERE turn_id=?""",
                (run["run_id"],),
            )
    with study_client(tmp_path, tutor, study_v2=True) as client:
        observed(client, url + "/runs/study/" + run["run_id"], "completed")
        assert len(seen) == 1 and TEXT not in seen[0] and other_text in seen[0]
