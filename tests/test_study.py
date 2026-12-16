import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
from test_materials import pdf_bytes

DEFINITION = "速度既有大小也有方向。"
EXPLANATION = "速度的方向改变，因此速度发生改变。"
TRANSFER = "自编情境：跑步者沿圆形跑道匀速跑动，怎样解释他的速度？"


@pytest.fixture
def study(tmp_path):
    from study_route.materials import library
    from study_route.turns import service

    def connect():
        conn = sqlite3.connect(tmp_path / "study.sqlite", timeout=1)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    with closing(connect()) as conn, conn:
        library.init_db(conn)
        service.init_db(conn)
        project = service.create_project(conn, "汽车转弯", "解释速度变化")
        material = library.ingest(conn, tmp_path, project["id"], "讲义.pdf", pdf_bytes(DEFINITION))
    return service, connect, project["id"], material["id"]


class FixedModel:
    def __init__(self, respond):
        self.respond = respond

    def reply(self, *, goal, stage, answer, history, passages):
        return self.respond(answer, passages)


def reply(
    answer, passages, *, sufficient=False, kind="clarification", citations=None, basis=DEFINITION
):
    from study_route.agent.runtime import TutorReply

    support = [{"passage_id": p["id"], "quote": basis} for p in passages if basis in p["text"]]
    return TutorReply(
        sufficiency="sufficient" if sufficient else "insufficient",
        evidence_quote=answer if sufficient else "",
        text="说说你的依据。" if kind == "clarification" else "请查看下面的引句。",
        help_kind=kind,
        citations=citations or [],
        transfer_prompt=TRANSFER if sufficient else None,
        usage={"total_tokens": 14},
        support=support,
        coverage="full" if support else "missing",
    )


@pytest.mark.parametrize(
    ("kind", "ack", "expected"),
    [
        ("clarification", True, "independent"),
        ("key_hint", True, "assisted"),
        ("key_hint", False, "unconfirmed"),
        ("uncertain", True, "unconfirmed"),
    ],
)
def test_only_help_available_before_answer_counts_and_transfer_retains_each_attempt(
    study, kind, ack, expected
):
    service, connect, project, material = study

    def first_response(answer, passages):
        citations = []
        if kind == "key_hint":
            citations = [{"passage_id": passages[0]["id"], "quote": DEFINITION}]
        return reply(answer, passages, kind=kind, citations=citations)

    first = service.submit(
        connect, FixedModel(first_response), project, "a", "速度是什么？", [material]
    )
    assert first["state"] == "completed"
    assert first["retrieved"][0]["page"] == 1
    assert first["status"] == "unconfirmed"
    if kind == "key_hint":
        assert first["citations"][0]["page"] == 1
        assert first["citations"][0]["quote"] == DEFINITION
    with closing(connect()) as conn, conn:
        if ack:
            service.acknowledge(conn, project, first["id"])
    good = FixedModel(lambda answer, passages: reply(answer, passages, sufficient=True))
    second = service.submit(connect, good, project, "b", EXPLANATION, [material])
    assert (second["status"], second["next_action"]) == (expected, "verify_in_new_situation")
    assert second["key_hint_ids"] == ([] if kind == "clarification" else [first["id"]])
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, first["id"])
        service.acknowledge(conn, project, second["id"])
        assert service.snapshot(conn, project)["prompt"] == TRANSFER

    third = service.submit(connect, good, project, "c", EXPLANATION, [material])
    assert (third["stage"], third["prompt"], third["status"]) == (
        "transfer",
        TRANSFER,
        "independent",
    )
    assert third["next_action"] == "complete_goal"
    with closing(connect()) as conn:
        turns = service.snapshot(conn, project)["turns"]
    assert [turn["status"] for turn in turns] == ["unconfirmed", expected, "independent"]
    assert turns[1]["answer"] == turns[2]["answer"] == EXPLANATION
    assert turns[2]["key_hint_ids"] == []


def test_replay_conflict_and_foreign_project_cannot_reuse_material_or_ack(study):
    service, connect, project, material = study
    good = FixedModel(reply)
    first = service.submit(connect, good, project, "a", "我的原话", [material])
    never = FixedModel(lambda *_: pytest.fail("相同提交不得再次生成"))
    replay = service.submit(connect, never, project, "a", "我的原话", [material])
    assert first["id"] == replay["id"]
    with pytest.raises(service.SubmissionConflict):
        service.submit(connect, never, project, "a", "改过的原话", [material])
    with closing(connect()) as conn, conn:
        other = service.create_project(conn, "另一份材料", "另一个目标")["id"]
        assert {p["id"] for p in service.list_projects(conn)} == {project, other}
        with pytest.raises(KeyError):
            service.acknowledge(conn, other, first["id"])
    with pytest.raises(KeyError):
        service.submit(connect, never, other, "a", "我的原话", [material])
    with closing(connect()) as conn:
        assert service.snapshot(conn, other)["turns"] == []


def test_concurrent_submit_does_not_hold_writer_or_start_second_model_call(study):
    service, connect, project, material = study
    entered, release = Event(), Event()

    def blocked(answer, passages):
        entered.set()
        assert release.wait(5)
        return reply(answer, passages)

    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(
            service.submit, connect, FixedModel(blocked), project, "a", "原话", [material]
        )
        try:
            assert entered.wait(3)
            with closing(connect()) as conn, conn:
                service.create_project(conn, "另一个正在学习的人", "可以同时写入")
                seen = service.snapshot(conn, project)["turns"]
                assert [turn["state"] for turn in seen] == ["running"]
            for request in ("a", "b"):
                with pytest.raises(service.TurnBusy):
                    service.submit(connect, None, project, request, "原话", [material])
        finally:
            release.set()
        assert pending.result()["state"] == "completed"


def test_model_failure_retains_original_and_retry_replaces_only_failed_execution(study):
    from study_route.agent.runtime import ModelUnavailable

    service, connect, project, material = study

    def unavailable(*_):
        raise ModelUnavailable("模型尚未配置")

    failed = service.submit(
        connect, FixedModel(unavailable), project, "a", "保留我这句话", [material]
    )
    assert (failed["state"], failed["status"], failed["answer"]) == ("failed", None, "保留我这句话")
    assert failed["error"]
    with closing(connect()) as conn:
        assert service.snapshot(conn, project)["turns"][0] == failed
    done = service.submit(connect, FixedModel(reply), project, "a", "保留我这句话", [material])
    assert (done["state"], done["id"], done["usage"]) == (
        "completed",
        failed["id"],
        {"total_tokens": 14},
    )
    with closing(connect()) as conn:
        assert len(service.snapshot(conn, project)["turns"]) == 1


def test_unverified_quote_is_never_displayed(study):
    service, connect, project, material = study
    bad = FixedModel(
        lambda answer, p: reply(
            answer,
            p,
            kind="key_hint",
            citations=[{"passage_id": p[0]["id"], "quote": "材料里没有这句话"}],
        )
    )
    result = service.submit(connect, bad, project, "a", "速度是什么？", [material])
    assert result["state"] == "failed"
    assert not result["text"] and not result["citations"] and not result["status"]


def test_stale_tab_cannot_attach_old_answer_to_new_question(study):
    service, connect, project, material = study
    good = FixedModel(lambda answer, passages: reply(answer, passages, sufficient=True))
    first = service.submit(connect, good, project, "a", EXPLANATION, [material], in_reply_to=None)
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, first["id"])
        assert service.snapshot(conn, project)["in_reply_to"] == first["id"]
    with pytest.raises(service.SubmissionConflict):
        service.submit(connect, good, project, "b", EXPLANATION, [material], in_reply_to=None)
    assert (
        service.submit(connect, good, project, "a", EXPLANATION, [material], in_reply_to=None)["id"]
        == first["id"]
    )
    second = service.submit(
        connect, good, project, "b", EXPLANATION, [material], in_reply_to=first["id"]
    )
    assert second["status"] == "independent" and second["in_reply_to"] == first["id"]


def test_transfer_receipt_arriving_late_does_not_upgrade_an_earlier_answer(study):
    service, connect, project, material = study
    good = FixedModel(lambda answer, passages: reply(answer, passages, sufficient=True))
    first = service.submit(connect, good, project, "a", EXPLANATION, [material])
    uncertain = service.submit(connect, good, project, "b", EXPLANATION, [material])
    assert (uncertain["status"], uncertain["reason"], uncertain["next_action"]) == (
        "unconfirmed",
        "situation_delivery_uncertain",
        "ask_for_explanation",
    )
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, first["id"])
        assert service.snapshot(conn, project)["turns"][1]["status"] == "unconfirmed"
    confirmed = service.submit(connect, good, project, "c", EXPLANATION, [material])
    assert confirmed["status"] == "independent"


def test_unknown_judgment_and_backstage_support_remain_distinct_from_help(study):
    service, connect, project, material = study

    def response(answer, pages):
        return replace(reply(answer, pages), sufficiency="unknown")

    turn = service.submit(connect, FixedModel(response), project, "a", "速度是什么", [material])
    assert turn["support"][0]["page"] == 1 and turn["support"][0]["quote"] == DEFINITION
    assert turn["citations"] == [] and turn["reason"] == "assessment_uncertain"
    assert turn["next_action"] == "ask_for_explanation"


def test_expired_execution_replays_original_and_cannot_overwrite_completed_retry(
    study, monkeypatch
):
    from study_route.turns import store

    service, connect, project, material = study
    clock = [100.0]
    for module in (service, store):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock[0]))
    entered, release = Event(), Event()

    def stalled(answer, passages):
        entered.set()
        assert release.wait(4)
        return reply(answer, passages, sufficient=True)

    with ThreadPoolExecutor(1) as pool:
        stale = pool.submit(
            service.submit, connect, FixedModel(stalled), project, "a", "原话", [material]
        )
        try:
            assert entered.wait(2)
            clock[0] += service.LEASE_SECONDS + 1
            with closing(connect()) as conn:
                interrupted = service.snapshot(conn, project)["turns"][0]
                assert (
                    interrupted["state"] == "failed" and interrupted["error_code"] == "interrupted"
                )
            recovered = service.submit(connect, FixedModel(reply), project, "a", "原话", [material])
        finally:
            release.set()
        with pytest.raises(service.TurnBusy):
            stale.result()
    with closing(connect()) as conn:
        assert service.snapshot(conn, project)["turns"] == [recovered]
        assert conn.execute("SELECT count(*) FROM study_questions").fetchone()[0] == 1
        assert recovered["submitted_at"] == interrupted["submitted_at"] == 100.0
        assert recovered["attempt_id"] == interrupted["attempt_id"]
    assert recovered["id"] == interrupted["id"] and recovered["status"] == "unconfirmed"


@pytest.mark.parametrize(
    ("kind", "receipts", "expected"),
    [
        ("key_hint", ["uncertain"], "unconfirmed"),
        ("key_hint", ["uncertain", "delivered", "delivered", "uncertain"], "assisted"),
        ("uncertain", ["uncertain", "delivered"], "unconfirmed"),
    ],
)
def test_reopened_hint_applies_only_to_this_situation(study, kind, receipts, expected):
    service, connect, project, material = study
    hint_model = FixedModel(lambda a, passages: reply(a, passages, kind=kind))
    good = FixedModel(lambda a, passages: reply(a, passages, sufficient=True))
    hint = service.submit(connect, hint_model, project, "a", "我说不清", [material])
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, hint["id"])
    transfer = service.submit(connect, good, project, "b", EXPLANATION, [material])
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, transfer["id"])
        for delivery in receipts:
            service.record_review(conn, project, hint["id"], transfer["id"], delivery)
    after_review = service.submit(connect, good, project, "c", EXPLANATION, [material])
    assert (after_review["status"], after_review["key_hint_ids"]) == (expected, [hint["id"]])
    assert after_review["next_action"] == "verify_in_new_situation"
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, after_review["id"])
        with pytest.raises(service.SubmissionConflict):
            service.record_review(conn, project, hint["id"], transfer["id"], "delivered")
    clean = service.submit(connect, good, project, "d", EXPLANATION, [material])
    assert (clean["status"], clean["key_hint_ids"]) == ("independent", [])
    with closing(connect()) as conn:
        assert service.snapshot(conn, project)["turns"][2]["status"] == expected


def test_review_checks_the_public_source_active_question_and_prior_display_request(study):
    service, connect, project, material = study
    weak = FixedModel(lambda a, passages: reply(a, passages, kind="key_hint"))
    good = FixedModel(lambda a, passages: reply(a, passages, sufficient=True))
    hint = service.submit(connect, weak, project, "a", "我说不清", [material])
    transfer = service.submit(connect, good, project, "b", EXPLANATION, [material])
    with closing(connect()) as conn, conn:
        other = service.create_project(conn, "另一项目", "另一个目标")["id"]
        with pytest.raises(KeyError):
            service.record_review(conn, other, hint["id"], None, "uncertain")
        with pytest.raises(ValueError):
            service.record_review(conn, project, transfer["id"], transfer["id"], "uncertain")
        with pytest.raises(ValueError):
            service.record_review(conn, project, hint["id"], transfer["id"], "invented")
        with pytest.raises(service.SubmissionConflict):
            service.record_review(conn, project, hint["id"], hint["id"], "uncertain")
        with pytest.raises(service.SubmissionConflict):
            service.record_review(conn, project, hint["id"], transfer["id"], "delivered")
        service.acknowledge(conn, project, transfer["id"])
    clean = service.submit(connect, good, project, "c", EXPLANATION, [material])
    assert clean["status"] == "independent"
    with closing(connect()) as conn, conn:
        with pytest.raises(service.SubmissionConflict):
            service.record_review(conn, project, hint["id"], clean["id"], "uncertain")


def test_withdrawn_source_in_transfer_question_stays_local(study, tmp_path):
    from study_route.materials import library

    service, connect, project, a = study
    second_basis = "比较速度时，即使快慢相同，方向不同也说明速度不同。"
    with closing(connect()) as conn, conn:
        b = library.ingest(conn, tmp_path, project, "第二份.pdf", pdf_bytes(second_basis))["id"]
    question = "旧材料独有的情境青隼：请解释。"
    model = FixedModel(
        lambda ans, passages: replace(
            reply(ans, passages, sufficient=True), transfer_prompt=question
        )
    )
    first = service.submit(connect, model, project, "first", EXPLANATION, [a])
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, first["id"])

    histories = []

    class ApprovingModel:
        def reply(self, *, answer, history, passages, **kwargs):
            histories.append(history)
            return reply(answer, passages, sufficient=True, basis=second_basis)

    current = service.submit(connect, ApprovingModel(), project, "b1", "它变了", [b])
    assert current["prompt"] == question
    assert current["answer"] == "它变了"
    assert current["status"] == "unconfirmed"
    assert current["next_action"] == "verify_in_new_situation"
    assert current["transfer_prompt"] and current["transfer_prompt"] != question
    assert not histories
    with closing(connect()) as conn, conn:
        service.acknowledge(conn, project, current["id"])
    followup = service.submit(
        connect,
        ApprovingModel(),
        project,
        "b2",
        "自行车匀速转弯时，快慢相同，但方向不同，因此速度不同。",
        [b],
    )
    assert followup["prompt"] == current["transfer_prompt"]
    assert followup["status"] == "independent" and followup["next_action"] == "complete_goal"
    assert len(histories) == 1 and question not in str(histories[0])
    assert "它变了" not in str(histories[0])
    assert histories[0][-1]["prompt"] == current["transfer_prompt"]


def test_pre_upgrade_turn_remains_local_after_upgrading(study):
    import json

    service, connect, project, material = study
    old_answer = "旧版作答青禾码。"
    first = service.submit(connect, FixedModel(reply), project, "first", old_answer, [material])
    with closing(connect()) as conn, conn:
        # Existing Beta rows held only the public reply fields, without model-context provenance.
        stored = json.loads(
            conn.execute("SELECT result FROM study_turns WHERE id=?", (first["id"],)).fetchone()[0]
        )
        legacy = {k: stored[k] for k in first if k in stored}
        conn.execute(
            "UPDATE study_turns SET result=? WHERE id=?", (json.dumps(legacy), first["id"])
        )

    histories = []

    class CaptureHistory:
        def reply(self, *, answer, history, passages, **kwargs):
            histories.append(history)
            return reply(answer, passages)

    second = service.submit(connect, CaptureHistory(), project, "second", "这是新作答", [material])
    assert second["state"] == "completed" and old_answer not in str(histories)
    with closing(connect()) as conn:
        assert service.snapshot(conn, project)["turns"][0]["answer"] == old_answer
