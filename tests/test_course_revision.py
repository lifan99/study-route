from test_app import api
from test_quiz_workflow import TEXT, setup_quiz


def test_generate_course_and_confirm_bound_preview(tmp_path):
    with api(tmp_path) as c:
        u, q = setup_quiz(c)
        route = u + "/courses"
        course = (
            c.post(route, json={"name": "检索", "material_ids": q["material_ids"]})
            .raise_for_status()
            .json()
        )
        assert TEXT in str(course["basis"])
        path = u + "/paths/" + course["id"]
        spec = {k: course[k] for k in ("name", "strategy", "modules")}

        def preview(name):
            return c.post(path + "/preview", json=spec | {"name": name}).raise_for_status().json()

        assert c.put(path, json=spec | {"name": "绕过预览"}).status_code == 422
        a, b = preview("甲"), preview("乙")
        assert c.get(path).json()["name"] == "检索"
        assert c.post(path + "/apply", json=a | {"spec": b["spec"]}).status_code in (409, 422)
        assert c.post(path + "/apply", json=a).raise_for_status().json()["name"] == "甲"
        assert c.post(path + "/apply", json=a).raise_for_status().json()["revision"] == 2
        assert c.post(path + "/apply", json=b).status_code == 409
        clone = c.post(u + "/paths", json=spec).raise_for_status().json()
        other_path = u + "/paths/" + clone["id"]
        assert c.post(other_path + "/apply", json=a).status_code == 422
        assert c.get(other_path).json()["revision"] == 1
        other, _ = setup_quiz(c)
        assert c.post(other + "/paths/" + course["id"] + "/apply", json=a).status_code == 404
        # A previously accepted preview cannot claim a later, different revision as its result.
        newer = preview("丙")
        assert c.post(path + "/apply", json=newer).raise_for_status().json()["revision"] == 3
        assert c.post(path + "/apply", json=a).status_code == 409
        assert c.get(path).json()["name"] == "丙"
        ref = next(iter(course["basis"].values()))
        note = (
            c.post(
                u + "/notes",
                json={
                    "title": "笔记",
                    "blocks": [
                        {
                            "text": "复习索引",
                            "source": {
                                k: ref[k] for k in ("material_id", "version", "unit", "passage_id")
                            },
                        }
                    ],
                },
            )
            .raise_for_status()
            .json()
        )
        from_note = (
            c.post(route, json={"name": "笔记课程", "note_id": note["id"]})
            .raise_for_status()
            .json()
        )
        assert next(iter(from_note["basis"].values()))["version"] == ref["version"]


def test_generated_goal_can_teach_from_frozen_basis_after_replacement(tmp_path):
    from test_learning_paths import LessonAuthor

    with api(tmp_path, LessonAuthor()) as c:
        u, q = setup_quiz(c)
        p = (
            c.post(
                u + "/courses",
                json={
                    "name": "读懂索引",
                    "strategy": "probe_first",
                    "material_ids": q["material_ids"],
                },
            )
            .raise_for_status()
            .json()
        )
        oid = next(iter(p["basis"]))
        goals = c.get(u + "/objectives").json()
        assert TEXT not in next(g["goal"] for g in goals if g["id"] == oid)
        c.post(
            u + "/materials", files={"file": ("index.txt", b"Index has changed.")}
        ).raise_for_status()
        lesson = (
            c.post(
                u + "/lessons",
                json={"objective_id": oid, "path_id": p["id"], "material_ids": q["material_ids"]},
            )
            .raise_for_status()
            .json()
        )
        assert (
            lesson["sources"][0]["version"] == p["basis"][oid]["version"]
            and lesson["sources"][0]["quote"] == TEXT
        )


def test_applying_preview_after_question_is_issued_keeps_it_answerable(tmp_path):
    from test_quiz_workflow import FixedAuthor

    with api(tmp_path, FixedAuthor()) as c:
        url, request = setup_quiz(c)
        first = {"objective_id": request["objective_id"], "kind": "concept"}
        second = {
            "objective_id": c.post(url + "/objectives", json={"goal": "第二目标"}).json()["id"],
            "kind": "concept",
        }

        def outline(goals):
            return {
                "name": "路径",
                "strategy": "probe_first",
                "modules": [{"name": "两项", "objectives": goals}],
            }

        course = c.post(url + "/paths", json=outline([first, second])).raise_for_status().json()
        path = url + "/paths/" + course["id"]
        practice = (
            c.post(url + "/quizzes", json=request | {"count": 1, "question_types": ["choice"]})
            .raise_for_status()
            .json()["questions"][0]
        )
        settled = (
            c.post(
                url + "/turns",
                json={
                    "submission_id": "completed",
                    "path_id": course["id"],
                    "question_id": practice["question_id"],
                    "objective_id": first["objective_id"],
                    "material_ids": request["material_ids"],
                    "answer": "A",
                },
            )
            .raise_for_status()
            .json()
        )
        remove = (
            c.post(path + "/preview?expected_revision=1", json=outline([second]))
            .raise_for_status()
            .json()
        )
        reorder = (
            c.post(path + "/preview?expected_revision=1", json=outline([second, first]))
            .raise_for_status()
            .json()
        )
        # A new question can be issued between preview and confirmation without changing the syllabus revision.
        issued = (
            c.post(
                url + "/questions",
                json={
                    "request_id": "new-card",
                    "path_id": course["id"],
                    "objective_id": first["objective_id"],
                    "in_reply_to": None,
                },
            )
            .raise_for_status()
            .json()
        )
        before = c.get(path).json()
        assert before["progress"][first["objective_id"]]["evidence_ids"] == [settled["id"]]
        assert c.post(path + "/apply", json=remove).status_code == 409
        assert c.get(path).json() == before
        pending = c.get(path + "/queue").json()["next"]
        assert pending["question_id"] == issued["question_id"]
        changed = c.post(path + "/apply", json=reorder).raise_for_status().json()
        assert changed["progress"] == before["progress"]
        assert changed["modules"] == reorder["spec"]["modules"]
        assert c.post(path + "/apply", json=reorder).json() == changed
        assert c.post(path + "/apply", json=remove).status_code == 409
        assert c.get(path + "/queue").json()["next"] == pending


def test_completed_question_in_another_path_cannot_block_revision(tmp_path):
    from test_app import pdf, project
    from test_short_answer_flow import Tutor

    with api(tmp_path, Tutor()) as c:
        url = "/api/projects/" + project(c)
        a = c.get(url).json()["question"]["objective_id"]
        mid = (
            c.post(url + "/materials", files={"file": ("velocity.pdf", pdf())})
            .raise_for_status()
            .json()["id"]
        )
        b = c.post(url + "/objectives", json={"goal": "新的独立目标"}).json()["id"]
        spec = {
            "name": "路径",
            "strategy": "probe_first",
            "modules": [
                {
                    "name": "目标",
                    "objectives": [{"objective_id": oid, "kind": "concept"} for oid in (a, b)],
                }
            ],
        }
        path = c.post(url + "/paths", json=spec).raise_for_status().json()["id"]
        c.post(
            url + "/questions",
            json={
                "path_id": path,
                "objective_id": a,
                "request_id": "question",
                "in_reply_to": None,
            },
        ).raise_for_status()
        # A study card is shared by the project's objective. A separate entry can advance it.
        settled = (
            c.post(
                url + "/turns",
                json={
                    "objective_id": a,
                    "submission_id": "outside",
                    "material_ids": [mid],
                    "answer": "Velocity changes when direction changes.",
                },
            )
            .raise_for_status()
            .json()
        )
        assert settled["next_action"] == "verify_in_new_situation"
        base = url + "/paths/" + path
        assert c.get(base + "/queue").json()["next"]["reason"] != "answer_pending"
        spec["modules"][0]["objectives"].pop(0)
        preview = c.post(base + "/preview", json=spec).raise_for_status().json()
        result = c.post(base + "/apply", json=preview).raise_for_status().json()
        assert a not in result["progress"]
