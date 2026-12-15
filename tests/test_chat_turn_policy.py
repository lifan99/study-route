"""Native chat decisions through the production worker and a disposable local library."""

import json
from contextlib import closing

import pytest
from chat_activity_client import answer_wait, chat_client, clarification
from native_chat import NativeResponder, from_passage
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_chat_tool_planning import calls, setup
from test_chat_tool_planning import submit as turn
from test_chat_web_sources import spec
from test_runtime_kernel import observed as observed_turn
from test_workspace_files import base

from study_route.db import connect

TEXT = "试架不得在积水条件下启动。"
OTHER = "第二组试架记录允许在积水条件下试启。"
WAIT = "要核对哪台试架的启动条件？"
REPLY = "东岸试架。"


def review(*verdicts):
    return {
        "answers_question": True,
        "checks": [
            {"claim": i, "verdict": verdict, "sources": [0]} for i, verdict in enumerate(verdicts)
        ],
    }


def search(query="试架", cid="find"):
    return call(cid, "search_materials", query=query)


def ask(question=WAIT):
    return call("ask", "ask_user", questions=[dict(question_id="which", text=question)])


def scripted(*choices, verify=None):
    responses = iter(choices)

    def respond(packet):
        choice = next(responses)
        return choice(packet) if callable(choice) else choice

    return NativeResponder(respond, verify=verify)


def ask_turn(tmp_path, script, *, article=TEXT, phase="completed", **options):
    pid, doc, _ = setup(tmp_path, article)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        _, url = turn(c, pid, doc, prompt="解释所问事项", **options)
        view = observed_turn(c, url, phase)
        journal = calls(c, url)["calls"]
    return view, [r["step"] for r in journal if r["step"].startswith("search.")]


def test_selected_general_question_can_answer_without_searching(tmp_path):
    script = scripted({"text": "可以分两步理解。", "citations": []})
    view, searches = ask_turn(tmp_path, script)
    assert view["text"] == "可以分两步理解。" and not searches
    assert script.stages == ["decide"]


def test_a_source_obligation_cannot_be_relaxed_by_a_later_decision(tmp_path):
    script = scripted(search("absentnonce"), ask(), {"text": "凭空推测。", "citations": []})
    pid, doc, _ = setup(tmp_path, TEXT)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        run = submit(c, base(pid), spec("ask", "解释所问事项", material_ids=[doc["id"]]))
        pending = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert pending["questions"][0]["text"] == WAIT
        answer_wait(c, run, REPLY).raise_for_status()
        assert observed(c, run, "completed")["reason"] == "missing_evidence"
        out = output(c, run)
        assert "凭空" not in out["text"] and not out["sources"]
    assert script.packets[-1]["source_required"] and clarification(script.packets[-1]) == REPLY


def test_supplement_with_no_new_passages_keeps_the_first_quote_and_query(tmp_path):
    script = scripted(search(), search("absentnonce", "again"), from_passage)
    view, searches = ask_turn(tmp_path, script)
    assert len(searches) == 2
    assert script.packets[2]["searches"] == ["试架", "absentnonce"]
    assert script.packets[2]["tool_results"][-1]["status"] == "empty"
    assert view["text"] == view["sources"][0]["quote"] == TEXT
    assert script.packets[-1]["claims"] == [TEXT]


def test_scope_requires_evidence_even_if_the_model_says_general(tmp_path):
    script = scripted(dict(text="凭空推测。", citations=[]))
    view, searches = ask_turn(tmp_path, script, source_required=True)
    assert view["reason"] == "missing_evidence" and not view["sources"]
    assert "凭空" not in view["text"] and not searches


def test_contradicted_claim_does_not_escape_even_with_a_genuine_negative_quote(tmp_path):
    script = scripted(
        search(),
        lambda p: from_passage(p) | {"text": "试架可以在积水中启动。"},
        verify=lambda p: review("contradicted"),
    )
    view, _ = ask_turn(tmp_path, script)
    assert script.stages[-1] == "verify"
    assert not view["sources"] and "试架可以" not in view["text"]


def test_invalid_quote_is_checked_before_verification(tmp_path):
    def forged(packet):
        draft = from_passage(packet)
        draft["citations"][0]["quote"] = "可在积水中启动"
        return draft

    script = scripted(search(), forged)
    view, _ = ask_turn(tmp_path, script)
    assert not view["sources"] and view["reason"] == "unverified_evidence"
    assert script.stages == ["decide", "decide"]


def test_repeated_query_is_blocked_without_losing_the_first_hit(tmp_path):
    script = scripted(search(), search(" 试架 ", "repeat"), from_passage)
    view, searches = ask_turn(tmp_path, script)
    assert view["text"] == TEXT and view["sources"][0]["quote"] == TEXT
    assert len(searches) == 1 and script.packets[2]["blocked"] == "duplicate_read"
    assert script.packets[2]["searches"] == ["试架"]


def test_unknown_decision_schema_cannot_drive_a_tool(tmp_path):
    script = scripted(call("unknown", "web", query="forbidden"))
    view, searches = ask_turn(tmp_path, script, phase="failed")
    assert view["reason"] == "model_output_invalid" and not searches
    assert len(script.requests) == 1


def test_implicit_history_with_a_citation_allows_an_unrelated_general_reply(tmp_path):
    script = scripted(search(), from_passage, dict(text="影子来自光线被遮挡。", citations=[]))
    pid, doc, _ = setup(tmp_path, TEXT)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        _, first = turn(c, pid, doc)
        assert observed_turn(c, first, "completed")["sources"][0]["quote"] == TEXT
        _, second = turn(c, pid, doc, key="next", prompt="为什么会有影子？")
        result = observed_turn(c, second, "completed")
    assert result["text"] == "影子来自光线被遮挡。" and not result["sources"]
    packet = script.packets[-1]
    assert packet["history"] and not packet["searches"] and not packet["passages"]
    assert "previous_quotes" not in packet


@pytest.mark.parametrize("mixed", [False, True])
def test_partial_answer_only_publishes_supported_sentences_and_the_limitation(tmp_path, mixed):
    change = {"text": TEXT + "试架可以在雨后立即启动。"} if mixed else {"partial": True}
    verdicts = ("supported", "contradicted") if mixed else ("supported",)
    script = scripted(
        search(), lambda p: from_passage(p) | change, verify=lambda p: review(*verdicts)
    )
    view, _ = ask_turn(tmp_path, script)
    assert TEXT in view["text"] and "可以在雨后" not in view["text"]
    assert "缺少" in view["text"] and view["sources"][0]["quote"] == TEXT


def test_conflicting_records_keep_both_sources_with_their_own_claims(tmp_path):
    claims = ["第一组记录禁止在积水时启动。", "第二组记录允许在积水时试启。"]

    def draft(packet):
        refs = [
            dict(passage_id=next(p["id"] for p in packet["passages"] if q in p["text"]), quote=q)
            for q in (TEXT, OTHER)
        ]
        return dict(text="".join(claims), citations=refs)

    def verify(packet):
        assert packet["claims"] == claims
        return dict(
            answers_question=True,
            checks=[dict(claim=i, verdict="supported", sources=[i]) for i in range(2)],
        )

    script = scripted(search(), draft, verify=verify)
    view, _ = ask_turn(tmp_path, script, article=TEXT + "\n\n" + OTHER)
    assert view["text"] == "".join(claims)
    refs = view["sources"]
    assert [r["quote"] for r in refs] == [TEXT, OTHER]
    assert len({r["passage_id"] for r in refs}) == 2


@pytest.mark.parametrize(
    "checks",
    [
        [{"claim": 0, "verdict": "supported", "sources": [1]}],
        [{"claim": 0, "verdict": "supported", "sources": [0]}] * 2,
        [],
    ],
)
def test_invalid_review_cannot_publish_a_source_claim(tmp_path, checks):
    # The authorized excerpt can remain in retrieval history. Give the unverified
    # claim different wording so a leaked draft cannot be mistaken for that excerpt.
    claim = "有积水时禁止启动试架。"
    script = scripted(
        search(),
        lambda p: from_passage(p) | {"text": claim},
        verify=lambda p: dict(answers_question=True, checks=checks),
    )
    pid, doc, _ = setup(tmp_path, TEXT)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        tid, url = turn(c, pid, doc, prompt="解释所问事项")
        view = observed_turn(c, url, "completed")
        detail = c.get(f"{base(pid)}/activities/{tid}").raise_for_status().json()
        history = c.get(f"{base(pid)}/chats/synthetic").raise_for_status().json()
        journal = calls(c, url)

    (saved,) = history["messages"]
    assert claim not in str((view, detail, history, journal))
    assert view["reason"] == saved["reason"] == detail["reason"] == "unverified_evidence"
    assert detail["output"]["kind"] == "insufficient_evidence"
    for reply in (view, detail["output"], saved):
        assert reply["text"] == "回答未能通过核验，暂不展示结论。"
        assert reply["sources"] == [] and not reply.get("citations")
    assert not view["external_sources"] and not view["file_sources"]
    assert not saved["web_sources"] and not saved["visual_sources"] and not saved["file_sources"]

    assert len(script.requests) == 4
    assert script.stages == ["decide", "decide", "verify", "verify"]
    _, writer, first, repair = script.packets
    (hit,) = journal["evidence"]
    passage = hit["passage_id"]
    (lookup,) = saved["retrieval"]["steps"]
    (source,) = lookup["sources"]
    assert source["passage_id"] == passage and source["quote"] == TEXT
    assert first == repair and first["claims"] == [claim]
    assert first["citations"] == [dict(passage_id=passage, quote=TEXT)]
    assert first["passages"] == writer["passages"] == [dict(id=passage, text=TEXT)]
    assert first["tool_results"] == writer["tool_results"]
    assert all("tools" not in request for request in script.requests[2:])
    _assert_one_review_repair(tmp_path, tid, journal["calls"])


def _assert_one_review_repair(tmp_path, tid, journal):
    steps = ["plan.0", "search.1", "plan.1", "verify.plan.1", "verify.plan.1.repair"]
    assert [row["step"] for row in journal] == steps
    assert all(row["state"] == "completed" and row["attempts"] == 1 for row in journal)
    assert [row["usage"].get("total_tokens", 0) for row in journal] == [18, 0, 18, 18, 18]
    with closing(connect(tmp_path)) as db:
        attempts = db.execute(
            """SELECT step,attempt,state,usage,correction_keys FROM runtime_call_attempts
               WHERE turn_id=? ORDER BY rowid""",
            (tid,),
        ).fetchall()
    assert [row["step"] for row in attempts] == steps
    assert all(row["attempt"] == 1 and row["state"] == "settled" for row in attempts)
    assert [json.loads(row["usage"] or "{}") for row in attempts] == [r["usage"] for r in journal]
    assert [len(json.loads(r["correction_keys"] or "[]")) for r in attempts] == [0, 0, 0, 0, 1]


def clicked(c, pid, doc):
    mid, version = doc["id"], doc["version"]
    blocks = (
        c.get(f"{base(pid)}/materials/{mid}/versions/{version}/units/1")
        .raise_for_status()
        .json()["blocks"]
    )
    selected = next(row for row in blocks if row["text"] == TEXT)
    other_blocks = (
        c.get(f"{base(pid)}/materials/{mid}/versions/{version}/units/2")
        .raise_for_status()
        .json()["blocks"]
    )
    other = next(row for row in other_blocks if row["text"] == OTHER)
    return dict(material_id=mid, version=version, unit=1, passage_id=selected["id"]), other["id"]


@pytest.mark.parametrize("attempt", ["search", "foreign", "valid"])
def test_clicked_paragraph_excludes_another_in_same_edition(tmp_path, attempt):
    pid, doc, _ = setup(tmp_path, TEXT + "\n\n" + OTHER)

    def decide(packet):
        if attempt == "search":
            return search("第二组")
        if attempt == "foreign":
            return dict(text=OTHER, citations=[dict(passage_id=other, quote=OTHER)])
        return from_passage(packet)

    script = NativeResponder(decide)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        source, other = clicked(c, pid, doc)
        _, url = turn(c, pid, doc, source=source, source_required=True)
        view = observed_turn(c, url, "failed" if attempt == "search" else "completed")
        steps = [r["step"] for r in calls(c, url)["calls"] if r["step"].startswith("search.")]
    assert steps == ["search.seed"]
    assert "search_materials" not in {t["name"] for t in script.packets[0]["tools"]}
    assert all([r["id"] for r in p["passages"]] == [source["passage_id"]] for p in script.packets)
    if attempt == "search":
        assert view["reason"] == "model_output_invalid"
    elif attempt == "foreign":
        assert view["reason"] == "unverified_evidence" and not view["sources"]
    else:
        assert view["text"] == view["sources"][0]["quote"] == TEXT


def test_a_tutoring_question_wait_replays_the_actual_neutral_question(tmp_path):
    from fastapi.testclient import TestClient
    from test_quiz_workflow import FixedAuthor, setup_quiz

    from study_route.activities.jobs import request_clarification
    from study_route.app import create_app

    proposed = "合成答案选乙，想知道解法么？"
    _, neutral = request_clarification()
    with TestClient(
        create_app(tmp_path, FixedAuthor(), research_sources={}), base_url="http://localhost"
    ) as c:
        url, req = setup_quiz(c)
        card = (
            c.post(url + "/quizzes", json=req | {"count": 1, "question_types": ["choice"]})
            .raise_for_status()
            .json()["questions"][0]
        )
    trap = "泄露选项乙"
    suggestion = call(
        "ask",
        "ask_user",
        questions=[
            dict(
                question_id="which",
                text=proposed,
                options=[dict(option_id="a", label="答案甲"), dict(option_id="b", label=trap)],
                allow_text=True,
            )
        ],
    )
    script = scripted(suggestion, dict(text="先澄清概念。", citations=[]))
    with chat_client(tmp_path, url, req["material_ids"], script=script) as c:
        run = submit(
            c,
            url,
            spec(
                "help",
                "解释概念",
                objective_id=req["objective_id"],
                question_id=card["question_id"],
                material_ids=req["material_ids"],
            ),
        )
        pending = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert (
            pending["questions"][0]["text"] == neutral["text"]
            and proposed not in str(pending)
            and trap not in str(pending)
        )
        answer_wait(c, run, "概念的含义。").raise_for_status()
        observed(c, run, "completed")
    answer = script.packets[-1]
    assert clarification(answer) == "概念的含义。"
    assert neutral["text"] in str(answer["tool_results"]) and proposed not in str(answer)
    wire = json.dumps(script.requests[-1], ensure_ascii=False)
    assert proposed not in wire and trap not in wire


def test_prior_quotes_are_filtered_against_the_exact_outgoing_source_window(tmp_path):
    pid, doc, _ = setup(tmp_path, TEXT + "\n\n" + OTHER)

    def both(packet):
        return dict(
            text=TEXT + OTHER,
            citations=[dict(passage_id=r["id"], quote=r["text"]) for r in packet["passages"]],
        )

    def verify(p):
        return dict(
            answers_question=True,
            checks=[
                dict(claim=i, verdict="supported", sources=[i]) for i in range(len(p["claims"]))
            ],
        )

    script = scripted(search(), both, from_passage, from_passage, verify=verify)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        source, _ = clicked(c, pid, doc)
        parent, url = turn(c, pid, doc)
        assert len(observed_turn(c, url, "completed")["sources"]) == 2
        # An explicit parent must retain the original scope. Implicit history is filtered.
        denied = c.post(
            f"/api/v2/projects/{pid}/turns",
            json=dict(
                capability="chat",
                submission_id="changed",
                session_id="synthetic",
                prompt="仅看此段",
                material_ids=[doc["id"]],
                source=source,
                parent_run_id=parent,
            ),
        )
        assert denied.status_code == 409 and len(script.requests) == 3
        pinned, second = turn(c, pid, doc, source=source, key="selected")
        assert observed_turn(c, second, "completed")["sources"][0]["quote"] == TEXT
        _, third = turn(c, pid, doc, source=source, parent_run_id=pinned, key="same")
        assert observed_turn(c, third, "completed")["sources"][0]["quote"] == TEXT
    for packet in script.packets[3:5]:
        assert not packet.get("previous_quotes")
        assert [p["text"] for p in packet["passages"]] == [TEXT]
    for packet in script.packets[5:]:
        assert packet["previous_quotes"] == [dict(passage_id=source["passage_id"], quote=TEXT)]
        assert [p["text"] for p in packet["passages"]] == [TEXT]


def test_clarified_question_survives_search_and_replay_without_a_second_rewrite(tmp_path):
    pid, doc, _ = setup(tmp_path, TEXT)
    prompt = "解释所问事项"
    script = scripted(ask(), search(), from_passage)
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as c:
        body = spec("clarify", prompt, material_ids=[doc["id"]])
        run = submit(c, base(pid), body)
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["questions"][0]["text"] == WAIT and not script.packets[0]["searches"]
        answer_wait(c, run, REPLY, card=card).raise_for_status()
        observed(c, run, "completed")
        assert output(c, run)["text"] == TEXT
        answer_wait(c, run, REPLY, card=card).raise_for_status()
        assert submit(c, base(pid), body) == run and output(c, run)["text"] == TEXT
    assert script.stages == ["decide"] * 3 + ["verify"]
    assert script.packets[2]["searches"] == ["试架"]
    for p in script.packets:
        assert "resolved_question" not in p and p["prompt"] == prompt
    assert all(
        clarification(p) == REPLY and WAIT in str(p["tool_results"]) for p in script.packets[1:]
    )


def test_unanswered_question_cannot_be_rewritten_as_user_confirmed_scope(tmp_path):
    attempt = search()
    attempt["message"]["content"] = json.dumps(
        {"resolved_question": "只看东岸试架"}, ensure_ascii=False
    )
    script = scripted(attempt, from_passage)
    view, _ = ask_turn(tmp_path, script)
    assert view["text"] == TEXT
    assert all(
        "resolved_question" not in packet and "东岸" not in str(packet) for packet in script.packets
    )


def test_complete_review_with_no_supported_claims_is_still_insufficient(tmp_path):
    script = scripted(search(), from_passage, verify=lambda p: review("unknown"))
    view, _ = ask_turn(tmp_path, script)
    assert view["reason"] == "unverified_evidence" and not view["sources"]


def test_closing_quote_stays_with_claim_without_swallowing_the_next_sentence():
    from study_route.activities.chat_support import answer_claims

    assert answer_claims(
        "讲义说：“厚度为 10 mm。”也不得用水。 The manual says “stop.” Do not resume."
    ) == [
        "讲义说：“厚度为 10 mm。”",
        "也不得用水。",
        "The manual says “stop.”",
        "Do not resume.",
    ]


@pytest.mark.parametrize("outcome", ["partial", "insufficient"])
def test_after_empty_followup_the_first_result_stays_in_the_answer_window(tmp_path, outcome):
    def answer(packet):
        return (
            from_passage(packet) | {"partial": True}
            if outcome == "partial"
            else {"kind": "insufficient"}
        )

    script = scripted(search(), search("absentnonce", "again"), answer, answer)
    view, searches = ask_turn(tmp_path, script)
    assert len(searches) == 2 and script.packets[2]["searches"] == ["试架", "absentnonce"]
    assert [r["text"] for r in script.packets[2]["passages"]] == [TEXT]
    assert bool(view["sources"]) == (outcome == "partial")
    if outcome == "partial":
        assert TEXT in view["text"] and "缺少" in view["text"]
    else:
        assert view["reason"] == "missing_evidence"


def test_stop_with_no_passages_does_not_start_a_verifier(tmp_path):
    script = scripted(search("absentnonce"), {"kind": "insufficient"}, {"kind": "insufficient"})
    view, _ = ask_turn(tmp_path, script)
    assert view["reason"] == "missing_evidence" and script.stages == ["decide"] * 3


def test_table_supplies_sheet_as_context_not_as_quotable_text():
    from study_route.activities.chat_turn import _model_passage

    sheet = {
        "id": "fixture:p",
        "text": TEXT,
        "locator": {"kind": "sheet", "sheet": "温度", "label": "第 3 行", "range": "A1:C3"},
        "name": "未发送的文件名",
    }
    assert _model_passage(sheet) == {"id": "fixture:p", "text": TEXT, "sheet": "温度"}


def test_legacy_claim_numbering_is_readable_without_replaying_an_old_turn():
    from study_route.activities.chat_support import answer_claims

    text = f"规程原话是：“{TEXT}”"
    assert answer_claims(text, legacy=True) == [f"规程原话是：“{TEXT}", "”"]
    assert answer_claims(text) == [text]
