"""Real activity worker and original learning routes, with isolated fixed transports."""

from contextlib import closing, contextmanager

from fastapi.testclient import TestClient
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, facts
from test_app import pdf
from test_chat_tool_planning import counting_gateway, setup
from test_chat_web_sources import spec
from test_learning_handoff import ChatProject, counts
from test_learning_paths import LessonAuthor
from test_quiz_workflow import TEXT
from test_runtime_kernel import BASE
from test_short_answer_flow import Tutor

from study_route.app import create_app
from study_route.db import connect
from study_route.runtime import task_budget
from study_route.runtime.tool_budget import CHAT_LIMITS, NATIVE_TOOL_PROTOCOL


@contextmanager
def workspace(root, *steps):
    pid, _, _ = setup(root, None)
    tutor = Tutor()
    tutor.compose = LessonAuthor().compose
    script = NativeScript(list(steps))
    app = create_app(
        root,
        model=tutor,
        runtime_v2=True,
        enabled_activities={"chat"},
        research_sources={},
        chat_gateway=counting_gateway(pid, [], script, {"local": 0}),
        chat_tool_protocol=NATIVE_TOOL_PROTOCOL,
    )
    with TestClient(app, base_url=BASE) as c:
        yield ChatProject(c, pid), script


def handoff(app, run, target):
    return app.client.get(
        app.api + "/learning-handoffs/" + run.split("/")[-1],
        params={"session_id": "private-chat", "path_id": target["path_id"]},
    )


def manual(app, target):
    return app.client.get(app.api + "/learning-home", params={"path_id": target["path_id"]})


def issue_transfer(app):
    first = app.seed("代数", "first")
    mid = app.upload("synthetic.pdf", pdf())
    body = dict(answer="Turning changes velocity because direction changes.", material_ids=[mid])
    done = app.post("/turns", first | body | {"submission_id": "first-answer"})
    target = first | dict(
        question_id=done["next_question_id"], session_id="original", in_reply_to=done["id"]
    )
    app.post("/questions", target | {"request_id": "private-issue"})
    return target, body


def test_one_pending_question(tmp_path):
    with workspace(
        tmp_path, call("resume", "resume_learning", session="original"), answer("可继续原题。")
    ) as (app, script):
        target, body = issue_transfer(app)
        other = app.seed("代数")
        app.post(
            "/questions",
            target
            | {"request_id": "second-path", "path_id": other["path_id"], "session_id": "other"},
        )
        before = counts(tmp_path)
        c = app.client
        run = submit(c, app.api, spec("resume", "继续 original 待答题"))
        observed(c, run, "completed")
        original_issue = "private-issue"
        manual_item = manual(app, target).raise_for_status().json()["next"]
        chat_item = handoff(app, run, target).raise_for_status().json()["next"]
        assert chat_item == manual_item
        assert chat_item["issue_id"] == manual_item["issue_id"] == original_issue
        assert chat_item["parent_id"] == target["in_reply_to"]
        assert chat_item["card"]["question_id"] == target["question_id"]
        assert chat_item["session_id"] == "original"
        assert chat_item["editions"].keys() == set(body["material_ids"])
        assert counts(tmp_path) == before
        assert "private-issue" not in str(script.requests)
        assert facts(script.requests[-1])["tool_results"][-1]["data"]["state"] == "ready"
        with closing(connect(tmp_path)) as db:
            task_id = db.execute(
                "select id from agent_tasks where current_turn_id=?", (run.split("/")[-1],)
            ).fetchone()[0]
            remaining = task_budget.remaining(db, task_id)
            assert CHAT_LIMITS.max_actions - remaining.max_actions == 1
            assert (
                CHAT_LIMITS.max_model_calls - remaining.max_model_calls == len(script.requests) == 2
            )
        explicit = body | target | {"submission_id": "explicit"}
        settled = app.post("/turns", explicit)
        assert app.post("/turns", explicit) == settled
        assert counts(tmp_path)["study_turns"] == before["study_turns"] + 1
        assert handoff(app, run, target).status_code == 409


def message(app, run):
    messages = app.client.get(app.api + "/chats/private-chat").raise_for_status().json()["messages"]
    return next(m for m in messages if m["id"] == run.split("/")[-1])


def test_stale_or_ambiguous_handoff(tmp_path):
    from test_tool_waits import reply

    with workspace(
        tmp_path,
        call("which", "resume_learning", topic="代数"),
        answer("可继续原题。"),
        call("again", "resume_learning"),
    ) as (app, script):
        c = app.client
        target = app.seed("代数", "private-session-5937")
        other = app.seed("代数", "second")
        run = submit(c, app.api, spec("pick", "继续代数"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert not message(app, run).get("learning_handoff")
        assert handoff(app, run, target).status_code == 409
        clarify = reply(card, "learning_target", options=(), text="private-session-5937")
        receipt = c.post(run + "/tool-response", json=clarify).raise_for_status().json()
        assert c.post(run + "/tool-response", json=clarify).raise_for_status().json() == receipt
        observed(c, run, "completed")
        assert message(app, run)["learning_handoff"]["issue_id"] == "private-session-5937"
        assert message(app, run)["clarifications"] == []
        assert handoff(app, run, other).status_code == 409
        assert counts(tmp_path)["study_turns"] == 0
        with closing(connect(tmp_path)) as db:
            task_id = db.execute("select id from agent_tasks where request_id='pick'").fetchone()[0]
            assert task_budget.remaining(db, task_id).max_actions == CHAT_LIMITS.max_actions - 1
        run = submit(c, app.api, spec("stop", "继续练习"))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert "private-session-5937" not in str(script.requests)
        before = len(script.requests)
        c.post(run + "/cancel").raise_for_status()
        assert (
            c.post(
                run + "/tool-response",
                json=reply(card, "learning_target", options=(), text="private-session-5937"),
            ).status_code
            == 409
        )
        assert len(script.requests) == before
        assert handoff(app, run, target).status_code == 409


def test_manual_hint_and_edition_change(tmp_path):
    with workspace(
        tmp_path, call("exam", "resume_learning"), answer("可继续原题。"), answer("提示。")
    ) as (app, script):
        target = app.seed("index")
        mid = app.upload("index.txt", TEXT.encode())
        common = dict(objective_id=target["objective_id"], material_ids=[mid])
        paper = app.post(
            "/quizzes",
            common
            | dict(request_id="quiz", count=1, difficulty="medium", question_types=["choice"]),
        )
        target.update(question_id=paper["questions"][0]["question_id"], session_id="session")
        app.post("/questions", target | dict(request_id="quiz-item"))
        c = app.client
        run = submit(c, app.api, spec("exam", "继续练习"))
        observed(c, run, "completed")
        item = handoff(app, run, target).raise_for_status().json()["next"]
        assert item["issue_id"] == "quiz-item" and item["paper_id"] == paper["id"]
        lesson = common | dict(
            path_id=target["path_id"], question_id=target["question_id"], session_id="session"
        )
        app.post("/lessons", lesson)
        app.post("/question-hints", lesson | dict(editions=item["editions"]))
        observed(c, submit(c, app.api, spec("hint", "能给点提示吗")), "completed")
        assert counts(tmp_path)["study_turns"] == 0
        assert (
            handoff(app, run, target).json()["next"] == manual(app, target).json()["next"] == item
        )
        assert TEXT not in str(script.requests) and "PRIVATE-RULE" not in str(script.requests)
        app.upload("index.txt", b"An alternative index maps to other data.")
        assert handoff(app, run, target).status_code == manual(app, target).status_code == 409
        assert not message(app, run).get("learning_handoff")


def test_link_lives_only_while_parent_and_scope_allow_it(tmp_path):
    from test_tool_waits import ask

    with workspace(
        tmp_path, call("open", "resume_learning"), call("ask", "ask_user", **ask()["arguments"])
    ) as (app, script):
        target = app.seed("secret-goal", "original")
        run = submit(app.client, app.api, spec("wait", "继续练习"))
        observed(app.client, run, "waiting")
        assert handoff(app, run, target).json()["next"]["issue_id"] == "original"
        assert message(app, run)["learning_handoff"]["issue_id"] == "original"
        assert "secret-goal" not in str(script.requests)
        app.client.post(run + "/cancel").raise_for_status()
        assert handoff(app, run, target).status_code == 409
        assert not message(app, run).get("learning_handoff")
        assert len(script.requests) == 2


def test_task_authority_not_revived_by_regrant(tmp_path):
    from study_route.source_library import selection

    with workspace(tmp_path, call("resume", "resume_learning"), answer("可继续原题。")) as (app, _):
        target = app.seed("代数", "original")
        run = submit(app.client, app.api, spec("auth", "继续练习"))
        observed(app.client, run, "completed")
        original = handoff(app, run, target).raise_for_status()
        link = str(original.url) + "&receipt=" + message(app, run)["learning_handoff"]["receipt"]
        assert app.client.get(link).is_success
        with closing(connect(tmp_path)) as db, db:
            for mode in ("none", "inherit"):
                selection.set_selection(db, app.pid, "private-chat", mode, [])
        assert handoff(app, run, target).status_code == 409
        assert not message(app, run).get("learning_handoff")
        assert app.client.get(link).status_code == 409
        assert manual(app, target).is_success


def test_only_one_handoff_obligation(tmp_path):
    from test_agent_loop import review

    first = dict(quote="继续原题", kind="learning", check="resume_learning")
    plan = dict(quote="整理计划", kind="answer", check="安排")
    steps = (
        call("goals", "declare_goal", items=[first, plan]),
        call("open", "resume_learning"),
        review(first["quote"], plan["quote"]),
    )
    with workspace(tmp_path / "single", *steps) as (app, _):
        target = app.seed("代数", "original")
        run = submit(app.client, app.api, spec("compound", "继续原题，再整理计划"))
        assert not observed(app.client, run, "completed").get("reason")
        assert handoff(app, run, target).is_success
    second = dict(first, quote="继续第二题")
    steps = (
        call("goals", "declare_goal", items=[first, second]),
        call("open", "resume_learning"),
        review(first["quote"], second["quote"]),
    )
    with workspace(tmp_path / "double", *steps) as (app, _):
        app.seed("代数", "original")
        run = submit(app.client, app.api, spec("two", "继续原题，再继续第二题"))
        assert observed(app.client, run, "completed")["reason"] == "partial"


def test_selectors_must_be_strings_from_the_goal():
    import pytest

    from study_route.tools import BindContext, ToolInputInvalid, TurnView
    from study_route.tools.searches import chat_tool_catalog

    catalog = chat_tool_catalog(None, None, protocol=NATIVE_TOOL_PROTOCOL)
    definition = catalog.get("resume_learning")
    assert not chat_tool_catalog(None, None, protocol=3).get("resume_learning")
    assert not definition.visible(TurnView())
    context = BindContext(view=TurnView(may_resume_learning=True), prompt="继续代数")
    assert catalog.bind(definition, {"topic": "代数"}, context).plan_arguments == {"topic": "代数"}
    for extra in [
        {"path": None},
        {"topic": 0},
        {"session": "自造会话"},
        {"issue_id": "伪造"},
        {"mode": "new"},
        {"answer": "A"},
    ]:
        with pytest.raises(ToolInputInvalid):
            catalog.bind(definition, extra, context)


def test_no_stale_followup_after_settlement(tmp_path):
    from test_tool_waits import ask, reply

    with workspace(
        tmp_path, call("open", "resume_learning"), call("ask", "ask_user", **ask()["arguments"])
    ) as (app, script):
        target, body = issue_transfer(app)
        run = submit(app.client, app.api, spec("wait", "继续练习"))
        pending = observed(app.client, run, "waiting")["chat_runtime"]["pending"]
        assert handoff(app, run, target).is_success
        app.post("/turns", body | target | {"submission_id": "explicit"})
        assert handoff(app, run, target).status_code == 409
        assert app.client.post(run + "/tool-response", json=reply(pending)).status_code == 409
        assert len(script.requests) == 2


def test_progress_only_confirms_handoff_not_submission(tmp_path):
    with workspace(
        tmp_path,
        call("plan", "update_plan", steps=["继续待答题", "提交答案"]),
        call("open", "resume_learning"),
        answer("入口可用。"),
    ) as (app, _):
        app.seed("代数", "original")
        run = submit(app.client, app.api, spec("progress", "继续练习"))
        page = observed(app.client, run, "completed")
        assert [s["status"] for s in page["chat_runtime"]["plan"]["steps"]] == [
            "completed",
            "pending",
        ]
        assert counts(tmp_path)["study_turns"] == 0


def test_second_call_cannot_retarget_the_first_link(tmp_path):
    with workspace(
        tmp_path,
        call("first", "resume_learning", session="alpha"),
        call("second", "resume_learning", session="beta"),
        answer("可继续第一题。"),
    ) as (app, _):
        target = app.seed("代数", "alpha")
        other = app.seed("代数", "beta")
        run = submit(app.client, app.api, spec("first", "继续 alpha，先不做 beta"))
        observed(app.client, run, "completed")
        assert handoff(app, run, target).is_success
        assert handoff(app, run, other).status_code == 409


def practice(app, target, session):
    mid = app.upload(session + ".txt", TEXT.encode())
    paper = app.post(
        "/quizzes",
        dict(
            request_id="quiz-" + session,
            objective_id=target["objective_id"],
            material_ids=[mid],
            count=1,
            difficulty="medium",
            question_types=["choice"],
        ),
    )
    exam = target | dict(question_id=paper["questions"][0]["question_id"], session_id=session)
    app.post("/questions", exam | dict(request_id="issue-" + session))
    return exam, mid


def test_old_link_after_amend_on_the_same_path(tmp_path):
    from test_runtime_kernel import observed as observed_turn
    from test_tool_waits import ask

    from study_route.runtime import task_commands
    from study_route.runtime.contracts import TaskCommand

    with workspace(
        tmp_path,
        call("a", "resume_learning", session="alpha"),
        call("wait", "ask_user", **ask()["arguments"]),
        call("b", "resume_learning", session="beta"),
        answer("可继续新原题。"),
    ) as (app, _):
        target = app.seed("index")
        first, _ = practice(app, target, "alpha")
        second, beta_mid = practice(app, target, "beta")
        assert first["question_id"] != second["question_id"]
        c = app.client
        run = submit(c, app.api, spec("change", "继续 alpha"))
        observed(c, run, "waiting")
        old = handoff(app, run, first).raise_for_status()
        assert old.json()["next"]["issue_id"] == "issue-alpha"
        old_card = message(app, run)["learning_handoff"]
        with closing(connect(tmp_path)) as db, db:
            task = task_commands.current(db, run.split("/")[-1])
            task_commands.apply(
                db,
                app.pid,
                TaskCommand(
                    task_id=task["id"],
                    expected_revision=task["revision"],
                    command_id="amend",
                    kind="amend",
                    text="继续 beta",
                ),
            )
        observed_turn(c, f"/api/v2/projects/{app.pid}/turns/" + run.split("/")[-1], "completed")
        assert c.get(str(old.url)).status_code == 409
        new_card = message(app, run)["learning_handoff"]
        assert new_card["receipt"] != old_card["receipt"]
        for token in (old_card["receipt"], "forged"):
            assert c.get(str(old.url) + "&receipt=" + token).status_code == 409
        fresh = c.get(str(old.url) + "&receipt=" + new_card["receipt"]).raise_for_status()
        assert fresh.json()["next"]["issue_id"] == "issue-beta"
        app.post(
            "/turns",
            second | dict(submission_id="answer-beta", answer="A", material_ids=[beta_mid]),
        )
        assert c.get(str(fresh.url)).status_code == 409


def test_anonymous_and_named_sessions_do_not_settle_each_other(tmp_path):
    for has_session in [True, False]:
        with workspace(tmp_path / str(has_session)) as (app, _):
            target = app.seed("index")
            named, mid = practice(app, target, "named")
            anonymous = named.copy()
            anonymous.pop("session_id")
            app.post("/questions", anonymous | dict(request_id="anonymous"))
            app.post(
                "/turns",
                (named if has_session else anonymous)
                | dict(submission_id="explicit", answer="A", material_ids=[mid]),
            )
            item = manual(app, target).raise_for_status().json()["next"]
            assert item.get("issue_id") == ("anonymous" if has_session else "issue-named")


def test_invalid_head_does_not_hide_another_pending_question(tmp_path):
    with workspace(
        tmp_path,
        call("a", "resume_learning", session="alpha"),
        answer("继续甲。"),
        call("b", "resume_learning"),
        answer("继续乙。"),
    ) as (app, _):
        target = app.seed("index")
        first, _ = practice(app, target, "alpha")
        second, _ = practice(app, target, "beta")
        c = app.client
        old = submit(c, app.api, spec("old", "继续 alpha"))
        observed(c, old, "completed")
        assert handoff(app, old, first).is_success
        app.upload("alpha.txt", b"An alternative index maps to other data.")
        assert handoff(app, old, first).status_code == 409
        new = submit(c, app.api, spec("new", "继续待答题"))
        observed(c, new, "completed")
        item = handoff(app, new, second).raise_for_status().json()["next"]
        assert item["issue_id"] == "issue-beta"
        assert manual(app, target).raise_for_status().json()["next"] == item
        queue = c.get(app.api + "/paths/" + target["path_id"] + "/queue").raise_for_status().json()
        assert queue["next"]["issue_id"] == item["issue_id"]
