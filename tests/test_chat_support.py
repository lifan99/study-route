"""Exercise the writer and reviewer via the public activity submission and receipt."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from chat_activity_client import chat_client, prepare_chat, search_index
from test_activity_runs import observed, submit
from test_chat_tool_planning import ModelScript
from test_chat_web_sources import spec
from test_quiz_workflow import TEXT

from study_route.activities.chat_turn import ChatGateway
from study_route.db import connect


@pytest.mark.parametrize(
    "draft,verdicts,expected",
    [
        ("Wooden chairs orbit Mars.", ["unrelated"], "gap"),
        ("The index cannot connect labels to locations.", ["contradicted"], "gap"),
        ("Labels lead to locations. An index grows on trees.", ["supported", "unknown"], "partial"),
        ("Labels lead to locations.", ["supported"], "answer"),
        ("Labels lead to locations.", [], "invalid"),
        ("Labels lead to locations.", ["bad_source"], "invalid"),
    ],
)
def test_verified_quote_must_support_each_claim(tmp_path, draft, verdicts, expected):
    url, quiz = prepare_chat(tmp_path)

    def verify(packet):
        assert packet["citations"][0]["quote"] == TEXT
        return {
            "answers_question": True,
            "checks": [
                {
                    "claim": i,
                    "verdict": "supported" if v == "bad_source" else v,
                    "sources": [42] if v == "bad_source" else [0],
                }
                for i, v in enumerate(verdicts)
            ],
        }

    script = ModelScript(
        search_index,
        answer=lambda p: {
            "text": draft,
            "citations": [{"passage_id": p["passages"][0]["id"], "quote": TEXT}],
        },
        verify=verify,
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(c, url, spec("claims", "index", material_ids=quiz["material_ids"]))
        page = observed(c, run, "failed" if expected == "invalid" else "completed")
        detail = c.get(run.replace("/runs/activity/", "/activities/")).json()
        assert script.stages == ["decide", "decide", "verify"]
        assert c.get(url).json()["turns"] == []
        if expected == "invalid":
            assert page["reason"] == "model_output_invalid" and not detail["output"]
        elif expected == "gap":
            assert detail["output"]["kind"] == "insufficient_evidence"
            assert not detail["output"]["sources"] and draft not in detail["output"]["text"]
        else:
            assert [ref["quote"] for ref in detail["output"]["sources"]] == [TEXT]
            if expected == "partial":
                assert (
                    "Labels lead to locations." in detail["output"]["text"]
                    and "trees" not in detail["output"]["text"]
                )
            else:
                assert detail["output"]["text"] == draft
                assert _delivery_issues(tmp_path, run) == []


def test_unrelated_rewrite_cannot_use_a_verbatim_passage_as_the_answer(tmp_path):
    url, quiz = prepare_chat(tmp_path)

    def review(packet):
        assert packet["prompt"] == "Tin melts at what temperature?"
        assert packet["citations"][0]["quote"] == TEXT
        return {
            "answers_question": False,
            "checks": [{"claim": 0, "verdict": "supported", "sources": [0]}],
        }

    script = ModelScript(search_index, verify=review)
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(
            c, url, spec("tin", "Tin melts at what temperature?", material_ids=quiz["material_ids"])
        )
        observed(c, run, "completed")
        out = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert (
            out["kind"] == "insufficient_evidence"
            and not out["sources"]
            and TEXT not in out["text"]
        )


def test_only_citations_used_by_supported_claims_reach_the_learner(tmp_path):
    from test_app import api

    url, quiz = prepare_chat(tmp_path)
    with api(tmp_path) as c:
        extra = (
            c.post(url + "/materials", files={"file": ("whale.txt", b"Index of whales.")})
            .raise_for_status()
            .json()
        )
    mids = [*quiz["material_ids"], extra["id"]]

    def answer(packet):
        passages = sorted(packet["passages"], key=lambda p: p["text"] != TEXT)
        assert len(passages) == 2
        return {
            "text": "An index helps find addresses.",
            "citations": [{"passage_id": p["id"], "quote": p["text"]} for p in passages],
        }

    script = ModelScript(search_index, answer=answer)
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("refs", "index", material_ids=mids))
        observed(c, run, "completed")
        out = c.get(run.replace("/runs/activity/", "/activities/")).json()["output"]
        assert [ref["quote"] for ref in out["sources"]] == [TEXT]


def test_extra_answer_field_is_rejected_and_all_physical_calls_are_counted(tmp_path):
    url, quiz = prepare_chat(tmp_path)
    script = ModelScript(
        search_index, answer=lambda _: {"text": "PRIVATE", "citations": [], "unexpected": True}
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(c, url, spec("wire", "index", material_ids=quiz["material_ids"]))
        page = observed(c, run, "failed")
        assert page["reason"] == "model_output_invalid"
        assert script.stages == ["decide", "decide"] and page["usage"]["total_tokens"] == 36
        detail = c.get(run.replace("/runs/activity/", "/activities/")).json()
        assert not detail["output"] and "PRIVATE" not in str(page)


def _delivery_issues(root, run):
    with closing(connect(root)) as db:
        rows = db.execute(
            """SELECT step,json_extract(checkpoint,'$.issue') FROM runtime_calls
               WHERE turn_id=? AND json_type(checkpoint,'$.issue') IS NOT NULL ORDER BY rowid""",
            (run.rsplit("/", 1)[-1],),
        )
        return [(step, json.loads(issue)) for step, issue in rows]


def _delivery_case(root, fault, state, requests):
    url, quiz = prepare_chat(root)
    mids = quiz["material_ids"]

    def draft(packet):
        citation = {"passage_id": packet["passages"][0]["id"], "quote": TEXT}
        if fault == "unseen":
            citation["quote"] = "Outside the authorized excerpt."
        result = {"text": "PRIVATE.", "citations": [citation]}
        if fault == "extra":
            result["unexpected"] = True
        return result

    def verify(packet):
        if fault == "malformed":
            return {"answers_question": "yes", "checks": []}
        verdict = "contradicted" if fault == "negative" else "supported"
        check = {"claim": 0, "verdict": verdict, "sources": [0]}
        return {"answers_question": True, "checks": [] if fault == "omitted" else [check]}

    script = ModelScript(search_index, answer=draft, verify=verify)
    with chat_client(root, url, mids, script=script) as c:
        run = submit(c, url, spec(fault, "index", material_ids=mids))
        page = observed(c, run, state)
        detail = c.get(run.replace("/runs/activity/", "/activities/")).raise_for_status().json()
        assert script.stages == requests
        assert page["usage"]["total_tokens"] == 18 * len(requests)
        assert "PRIVATE" not in str(detail) and "PRIVATE" not in str(page)
        if state == "completed":
            assert detail["output"]["kind"] == "insufficient_evidence"
        else:
            assert not detail["output"]
            assert page["reason"] == (
                "egress_denied" if fault == "revoked" else "model_output_invalid"
            )
    return _delivery_issues(root, run)


def _revoke_at_publish(monkeypatch):
    guard = ChatGateway.guard

    def revoke_at_publish(self, db, pid, tid, **kwargs):
        if kwargs.get("action") == "publish":
            self = replace(self, model_materials={})
        return guard(self, db, pid, tid, **kwargs)

    monkeypatch.setattr(ChatGateway, "guard", revoke_at_publish)


def test_delivery_stage(tmp_path, monkeypatch):
    decisions = ["decide", "decide"]
    reviewed = [*decisions, "verify"]
    records = []
    for fault, state, requests in [
        ("extra", "failed", decisions),
        ("unseen", "completed", decisions),
        ("malformed", "failed", reviewed),
        ("omitted", "failed", reviewed),
        ("negative", "completed", reviewed),
        ("revoked", "failed", reviewed),
    ]:
        if fault == "revoked":
            _revoke_at_publish(monkeypatch)
        records.extend(_delivery_case(tmp_path / fault, fault, state, requests))
    stages = [issue["stage"] for _, issue in records]
    assert stages == [
        "answer_shape",
        "source",
        "verify_shape",
        "verify_coverage",
        "verdict",
        "publish",
    ]
    assert [step for step, _ in records] == [
        "plan.1",
        "plan.1",
        "verify.plan.1",
        "verify.plan.1",
        "verify.plan.1",
        "plan.1",
    ]


def test_delivery_issue_private(tmp_path):
    url, quiz = prepare_chat(tmp_path)
    script = ModelScript(
        search_index, answer=lambda _: {"text": "PRIVATE", "citations": [], "extra": "PRIVATE"}
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(c, url, spec("private", "index", material_ids=quiz["material_ids"]))
        observed(c, run, "failed")
        detail = c.get(run.replace("/runs/activity/", "/activities/")).raise_for_status().json()
    [(step, issue)] = _delivery_issues(tmp_path, run)
    assert step == "plan.1"
    assert set(issue) == {"stage", "reason", "used"} and issue["used"] in (0, 1)
    assert "PRIVATE" not in json.dumps(issue) and "PRIVATE" not in str(detail)


def test_delivery_native_and_binding_are_distinct(tmp_path):
    from native_chat import NativeScript
    from test_agent_loop import call

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    script = NativeScript(
        [
            call("ok", "search_materials", unexpected="PRIVATE"),
            call("", "search_materials", query="PRIVATE"),
            # The first ID remains consumed even though its parameters failed.
            call("ok", "search_materials", query="PRIVATE"),
        ]
    )
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("invalid", "index", material_ids=mids))
        page = observed(c, run, "completed")
        detail = c.get(run.replace("/runs/activity/", "/activities/")).raise_for_status().json()
        assert page["reason"] == "partial" and len(script.requests) == 3
        assert page["usage"]["total_tokens"] == 54
        assert len(script.requests[-1]["messages"]) == 2
        assert "PRIVATE" not in str((page, detail, script.requests[-1]))
    with closing(connect(tmp_path)) as db:
        tid = run.rsplit("/", 1)[1]
        assert not db.execute(
            "SELECT 1 FROM runtime_calls WHERE turn_id=? AND step GLOB 'search.*'", (tid,)
        ).fetchone()
        charges = [
            json.loads(keys)
            for (keys,) in db.execute(
                """SELECT correction_keys FROM runtime_call_attempts
                   WHERE turn_id=? AND state='settled' ORDER BY rowid""",
                (tid,),
            )
        ]
        assert [len(keys) for keys in charges] == [0, 1, 1] and charges[1] != charges[2]
    records = _delivery_issues(tmp_path, run)
    assert [(step, issue["stage"]) for step, issue in records] == [
        ("plan.0", "bind"),
        ("plan.1", "native"),
        ("plan.2", "native"),
    ]
    assert [issue["used"] for _, issue in records] == [0, 0, 1]
    assert "PRIVATE" not in str(records)


def test_delivery_review_checkpoint_excludes_diagnostics_on_resume(tmp_path):
    from test_task_budget import running

    service, _, execution = running(tmp_path)
    response = {"answers_question": True, "checks": []}

    def reviewer(_, before_send, on_usage, **kwargs):
        before_send()
        on_usage({"total_tokens": 18})
        return response

    execution.model("verify.plan.0", reviewer)
    with service._write() as db:
        db.execute(
            """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.issue',
               json_object('stage','verify_coverage','reason','incomplete','used',0))
               WHERE turn_id=? AND step='verify.plan.0'""",
            (execution.tid,),
        )
    assert execution.model("verify.plan.0", reviewer) == response


def test_delivery_only_current_owner_can_annotate_a_settled_call(tmp_path):
    from copy import copy

    from test_task_budget import running, success

    _, _, execution = running(tmp_path)
    execution.model("plan.0", success)
    obsolete = copy(execution)
    obsolete.generation -= 1
    obsolete.record_issue("plan.0", "source", "missing")
    execution.record_issue("plan.0", "source", "PRIVATE")
    execution.record_issue("plan.0", "PRIVATE", "missing")
    execution.record_issue("plan.0", "source", "missing", 2)
    assert _delivery_issues(tmp_path, execution.tid) == []

    def pending(_, before_send, on_usage, **kwargs):
        before_send()
        on_usage({"prompt_tokens": 7})
        return {"text": "pending"}

    execution.model("plan.1", pending)
    execution.record_issue("plan.1", "source", "missing")
    execution.record_issue("plan.0", "source", "missing")
    assert _delivery_issues(tmp_path, execution.tid) == []


def _take_over(service, old):
    with service._write() as db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (old.turn_id,))
    service.reap_expired()
    current = service.claim()
    assert current.turn_id == old.turn_id and current.generation == old.generation + 1
    return current


def test_delivery_takeover_annotates_original_candidate_at_publish(tmp_path, monkeypatch):
    from study_route import app

    url, quiz = prepare_chat(tmp_path)
    make_service = app.TurnService
    services = []

    def capture(*args, **kwargs):
        service = make_service(*args, **kwargs)
        services.append(service)
        return service

    monkeypatch.setattr(app, "TurnService", capture)
    _revoke_at_publish(monkeypatch)
    mids = quiz["material_ids"]
    script = ModelScript(search_index)
    with chat_client(tmp_path, url, mids, script=script, start_worker=False) as c:
        run = submit(c, url, spec("takeover", "index", material_ids=mids))
        (service,) = services
        old = service.claim()
        candidate = service.execute(old)
        assert candidate.answer_step == "plan.1" and candidate.reply["text"] == TEXT
        current = _take_over(service, old)
        service._gateway(old).record_issue("plan.1", "source", "missing")
        assert not service.finish(old, candidate)
        assert _delivery_issues(tmp_path, run) == []
        restored = service.execute(current)
        assert restored == candidate
        assert service.finish(current, restored)
        assert observed(c, run, "failed")["reason"] == "egress_denied"
    assert script.stages == ["decide", "decide", "verify"]
    with closing(connect(tmp_path)) as db:
        original = db.execute(
            "SELECT generation,attempts FROM runtime_calls WHERE turn_id=? AND step='plan.1'",
            (old.turn_id,),
        ).fetchone()
        assert tuple(original) == (old.generation, 1)
    assert _delivery_issues(tmp_path, run) == [
        ("plan.1", {"stage": "publish", "reason": "egress_denied", "used": 0})
    ]


def test_delivery_never_restores_revoked_checkpoint(tmp_path):
    from test_task_budget import running

    from study_route.runtime.gateway import Failure

    service, old, execution = running(tmp_path)
    allowed = True

    def revoked(_, before_send, on_usage, **kwargs):
        nonlocal allowed
        before_send()
        on_usage({"total_tokens": 18})
        allowed = False
        return {"text": "PRIVATE"}

    with pytest.raises(Failure, match="stage_scope_changed"):
        execution.model("plan.0", revoked, authorized=lambda db: allowed)
    execution.record_issue("plan.0", "source", "unavailable")
    current = _take_over(service, old)
    service._gateway(current).record_issue("plan.0", "source", "unavailable")
    with service._write() as db:
        state, checkpoint = db.execute(
            "SELECT state,checkpoint FROM runtime_calls WHERE turn_id=? AND step='plan.0'",
            (execution.tid,),
        ).fetchone()
        assert state == "completed" and checkpoint is None
