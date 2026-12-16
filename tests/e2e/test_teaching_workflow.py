"""WF-03 through public HTTP requests, a fixed tutor and a real temporary SQLite store."""

from time import monotonic, sleep

import pytest
from test_migration_workflows import get, open_app, post, start_chat, upload


@pytest.mark.parametrize(
    ("goal", "answer"),
    [("观测叶片", "观测叶片：清晨记录为深绿。"), ("观测地层", "观测地层：上层记录为砂岩。")],
    ids=["botany", "geology"],
)
def test_reading_delivery_and_late_issue_replay_follow_current_question(tmp_path, goal, answer):
    with open_app(tmp_path) as client:
        pid = post(client, "/api/projects", title=goal, goal=goal)["id"]
        url = "/api/projects/" + pid
        material = upload(client, url, "观测.txt", answer)
        mid = material["id"]
        unit = get(client, f"{url}/materials/{mid}/versions/{material['version']}/units/1")
        card = get(client, url)["question"]
        session = {"objective_id": card["objective_id"], "session_id": "观测会话"}
        anchor = {
            "material_id": mid,
            "version": material["version"],
            "unit": 1,
            "passage_id": unit["blocks"][0]["id"],
        }
        body = {"answer": answer, "material_ids": [mid], **session}
        read = post(client, url + "/reading/display", **session, source=anchor, open_id="first")[
            "id"
        ]
        assert not get(client, url)["turns"]
        # The ordinary study page can submit the initial answer without explicitly issuing a card.
        first = post(client, url + "/turns", **body, submission_id="first")
        assert (first["status"], first["next_action"], first["key_hint_ids"]) == (
            "unconfirmed",
            "verify_in_new_situation",
            [read],
        )
        post(client, url + "/lessons/" + read + "/display", delivery="delivered")
        assert post(client, url + "/turns", **body, submission_id="first") == first
        client.post(url + "/turns/" + first["id"] + "/receipt").raise_for_status()

        issue = {**session, "request_id": "verify", "in_reply_to": first["id"]}
        transfer = post(client, url + "/questions", **issue)
        shown = post(client, url + "/reading/display", **session, source=anchor, open_id="second")[
            "id"
        ]
        post(client, url + "/lessons/" + shown + "/display", delivery="delivered")
        second = post(client, url + "/turns", **body, submission_id="second")
        assert (second["status"], second["next_action"], second["key_hint_ids"]) == (
            "assisted",
            "verify_in_new_situation",
            [shown],
        )
        client.post(url + "/turns/" + second["id"] + "/receipt").raise_for_status()
        seen = post(client, url + "/reading/display", **session, source=anchor, open_id="third")[
            "id"
        ]
        post(client, url + "/lessons/" + seen + "/display", delivery="delivered")
        # A delayed replay must return its original card and leave later reading attached to the new situation.
        assert post(client, url + "/questions", **issue) == transfer
        third = post(client, url + "/turns", **body, submission_id="third")
        assert (third["status"], third["next_action"], third["key_hint_ids"]) == (
            "assisted",
            "verify_in_new_situation",
            [seen],
        )
        client.post(url + "/turns/" + third["id"] + "/receipt").raise_for_status()
        clean_body = dict(body, submission_id="clean")
        entry = url + "/runs/study"
        run = post(client, entry, **clean_body)
        deadline = monotonic() + 5
        while get(client, entry + "/" + run["run_id"])["state"] == "running":
            assert monotonic() < deadline
            sleep(0.01)
        clean = get(client, url)["turns"][-1]
        assert clean["id"] == run["run_id"]
        assert (clean["status"], clean["next_action"], clean["key_hint_ids"]) == (
            "independent",
            "complete_goal",
            [],
        )
    with open_app(tmp_path) as client:
        history = get(client, url)["turns"]
        assert [t["status"] for t in history] == [
            "unconfirmed",
            "assisted",
            "assisted",
            "independent",
        ]
        assert [t["answer"] for t in history] == [answer] * 4

        # Another learner explains the same transfer question without ever opening the passage.
        other = "/api/projects/" + post(client, "/api/projects", title="乙", goal=goal)["id"]
        other_material = upload(client, other, "观测.txt", answer)
        independent_body = {"answer": answer, "material_ids": [other_material["id"]]}
        setup = post(client, other + "/turns", **independent_body, submission_id="initial")
        client.post(other + "/turns/" + setup["id"] + "/receipt").raise_for_status()
        other_turn = post(client, other + "/turns", **independent_body, submission_id="transfer")
        assert other_turn["prompt"] == third["prompt"]
        assert other_turn["answer"] == third["answer"]
        assert (other_turn["status"], other_turn["next_action"], other_turn["key_hint_ids"]) == (
            "independent",
            "complete_goal",
            [],
        )


def test_project_default_chat_display_counts_on_the_first_unissued_study_card(tmp_path):
    with open_app(tmp_path) as client:
        pid = post(client, "/api/projects", title="观察", goal="记录叶片")["id"]
        url = "/api/projects/" + pid
        fact = "记录叶片：比较叶片前先记录光照。"
        material = upload(client, url, "观察.txt", fact)
        card = get(client, url)["question"]
        scope = {"material_ids": [material["id"]], "objective_id": card["objective_id"]}
    with open_app(tmp_path, chat_scope=(pid, scope["material_ids"])) as client:
        # Omitting the session on either current user flow retains the project default.
        route = start_chat(client, url, prompt="记录叶片", request_id="chat", **scope)
        assert get(client, route)["output"]["kind"] == "answer"
        opened = post(client, route + "/display", delivery="uncertain")
        assert post(client, route + "/display", delivery="delivered")["id"] == opened["id"]
        assert get(client, url)["turns"] == []
        turn = post(client, url + "/turns", **scope, submission_id="first", answer=fact)
        assert (turn["status"], turn["next_action"], turn["key_hint_ids"]) == (
            "assisted",
            "verify_in_new_situation",
            [opened["id"]],
        )


@pytest.mark.parametrize(
    ("activity", "linked", "commands"),
    [
        ("chat", False, []),
        ("chat", True, []),
        ("solve", True, ["advance", "advance"]),
        ("diagram", True, ["advance"]),
        ("audio", True, ["advance"]),
        ("book", True, ["advance", "confirm-proposal", "advance", "confirm", "advance"]),
    ],
    ids=[
        "ordinary-chat",
        "linked-chat",
        "solve-step",
        "diagram-node",
        "transcript-line",
        "book-chapter",
    ],
)
def test_each_activity_open_has_its_own_help_delivery(tmp_path, activity, linked, commands):
    with open_app(tmp_path) as client:
        fact = "观测叶片：清晨记录光照。"
        url = (
            "/api/projects/"
            + post(client, "/api/projects", title="观测叶片", goal="观测叶片")["id"]
        )
        material = upload(client, url, "观测.txt", fact)
        initial = get(client, url)["question"]
        scope = {
            "objective_id": initial["objective_id"],
            "material_ids": [material["id"]],
            "session_id": "观察会话",
        }
    chat_scope = (url.rsplit("/", 1)[1], scope["material_ids"]) if activity == "chat" else None
    with open_app(tmp_path, chat_scope=chat_scope) as client:
        request = dict(
            prompt="观测叶片",
            request_id=activity,
            question_id=initial["question_id"] if linked else None,
            **scope,
        )
        if activity == "chat":
            route = start_chat(client, url, **request)
            assert get(client, route)["output"]["kind"] == "answer"
        else:
            job = post(client, url + "/activities", activity=activity, **request)
            route = url + "/activities/" + job["id"]
            for cmd in commands:
                post(client, route + "/" + cmd)

        def display(open_id, delivery):
            return post(
                client,
                route + "/display",
                index=0,
                session_id=scope["session_id"],
                revision=1,
                open_id=open_id,
                delivery=delivery,
            )["id"]

        def submit(key):
            return post(client, url + "/turns", **scope, submission_id=key, answer=fact)

        def receive(turn):
            client.post(url + "/turns/" + turn["id"] + "/receipt").raise_for_status()

        one = display("one", "uncertain")
        assert display("one", "delivered") == one
        first = submit("first")
        assert (first["status"], first["key_hint_ids"]) == ("assisted", [one])
        receive(first)

        two = display("two", "uncertain")
        assert display("two", "delivered") == two
        second = submit("second")
        assert (
            second["stage"],
            second["status"],
            second["next_action"],
            second["key_hint_ids"],
        ) == ("transfer", "assisted", "verify_in_new_situation", [two])
        assert two != one
        receive(second)

        three = display("three", "uncertain")
        assert display("two", "delivered") == two
        unknown = submit("third")
        assert (unknown["status"], unknown["reason"], unknown["key_hint_ids"]) == (
            "unconfirmed",
            "hint_delivery_uncertain",
            [three],
        )
        assert display("three", "delivered") == three
        assert submit("third") == unknown
        receive(unknown)
        clean = submit("fourth")
        assert (clean["status"], clean["next_action"], clean["key_hint_ids"]) == (
            "independent",
            "complete_goal",
            [],
        )
