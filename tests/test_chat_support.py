"""Exercise the writer and reviewer via the public activity submission and receipt."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from chat_activity_client import chat_client, prepare_chat, search_index
from library_fixture import put_selection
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
        page = observed(c, run, "completed")
        detail = c.get(run.replace("/runs/activity/", "/activities/")).json()
        reviews = 2 if expected == "invalid" else 1
        assert script.stages == ["decide", "decide"] + ["verify"] * reviews
        assert page["usage"]["total_tokens"] == (2 + reviews) * 18
        assert c.get(url).json()["turns"] == []
        if expected in {"invalid", "gap"}:
            assert page["reason"] == "unverified_evidence"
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
        page = observed(c, run, "completed")
        assert page["reason"] == "unverified_evidence"
        assert script.stages == ["decide"] * 3 and page["usage"]["total_tokens"] == 54
        detail = c.get(run.replace("/runs/activity/", "/activities/")).json()
        assert "回答格式未通过检查" in detail["output"]["text"]
        assert not detail["output"]["sources"] and "PRIVATE" not in str(
            (detail, page, script.requests)
        )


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
            assert fault == "revoked" and page["reason"] == "egress_denied"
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
        ("extra", "completed", [*decisions, "decide"]),
        ("unseen", "completed", decisions),
        ("malformed", "completed", [*reviewed, "verify"]),
        ("omitted", "completed", [*reviewed, "verify"]),
        ("negative", "completed", reviewed),
        ("revoked", "failed", reviewed),
    ]:
        if fault == "revoked":
            _revoke_at_publish(monkeypatch)
        records.extend(_delivery_case(tmp_path / fault, fault, state, requests))
    assert [(step, issue["stage"], issue["used"]) for step, issue in records] == [
        ("plan.1", "answer_shape", 0),
        ("answer.2", "answer_shape", 1),
        ("plan.1", "source", 0),
        ("verify.plan.1", "verify_shape", 0),
        ("verify.plan.1.repair", "verify_shape", 1),
        ("verify.plan.1", "verify_coverage", 0),
        ("verify.plan.1.repair", "verify_coverage", 1),
        ("verify.plan.1", "verdict", 0),
        ("plan.1", "publish", 0),
    ]


def test_delivery_issue_private(tmp_path):
    url, quiz = prepare_chat(tmp_path)
    script = ModelScript(
        search_index, answer=lambda _: {"text": "PRIVATE", "citations": [], "extra": "PRIVATE"}
    )
    with chat_client(tmp_path, url, quiz["material_ids"], script=script) as c:
        run = submit(c, url, spec("private", "index", material_ids=quiz["material_ids"]))
        observed(c, run, "completed")
        detail = c.get(run.replace("/runs/activity/", "/activities/")).raise_for_status().json()
    records = _delivery_issues(tmp_path, run)
    assert [step for step, _ in records] == ["plan.1", "answer.2"]
    for count, (_, issue) in enumerate(records):
        assert set(issue) == {"stage", "reason", "used"} and issue["used"] == count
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


def _capture_services(monkeypatch):
    from study_route import app

    make_service = app.TurnService
    services = []

    def capture(*args, **kwargs):
        service = make_service(*args, **kwargs)
        services.append(service)
        return service

    monkeypatch.setattr(app, "TurnService", capture)
    return services


def test_delivery_takeover_annotates_original_candidate_at_publish(tmp_path, monkeypatch):
    url, quiz = prepare_chat(tmp_path)
    services = _capture_services(monkeypatch)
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


def test_repair_each_stage_once(tmp_path):
    from native_chat import NativeResponder, from_passage
    from test_agent_loop import call, output

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]

    def decide(packet):
        if not packet["searches"]:
            return call("lookup", "search_materials", query="index")
        if len(script.requests) == 2:
            return dict(text="PRIVATE", citations=[], unexpected=True)
        return from_passage(packet)

    def verify(packet):
        checks = [dict(claim=0, verdict="supported", sources=[0])]
        return dict(answers_question=True, checks=[] if len(script.requests) == 4 else checks)

    script = NativeResponder(decide, verify=verify)
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("repair", "index", material_ids=mids))
        page = observed(c, run, "completed")
        result = output(c, run)
        assert result["text"] == TEXT and result["sources"][0]["quote"] == TEXT
        assert page["usage"]["total_tokens"] == 90
    assert script.stages == ["decide", "decide", "decide", "verify", "verify"]
    assert len(script.requests[2]["messages"]) == 2
    assert "PRIVATE" not in str((script.requests, result, page))
    assert script.packets[1]["tool_results"] == script.packets[2]["tool_results"]
    assert script.packets[1]["passages"] == script.packets[2]["passages"]
    first, second = script.packets[-2:]
    assert first["claims"] == second["claims"] and first["citations"] == second["citations"]
    assert (
        first["passages"] == second["passages"] and first["tool_results"] == second["tool_results"]
    )
    assert script.requests[1]["messages"][0] != script.requests[2]["messages"][0]
    assert script.requests[3]["messages"][0] != script.requests[4]["messages"][0]
    with closing(connect(tmp_path)) as db:
        tid = run.rsplit("/", 1)[1]
        reads = db.execute(
            "SELECT sum(attempts) FROM runtime_calls WHERE turn_id=? AND step GLOB 'search.*'",
            (tid,),
        ).fetchone()[0]
        assert "tools" not in script.requests[2] and reads == 1
        charges = {
            step: json.loads(keys)
            for step, keys in db.execute(
                """SELECT step,correction_keys FROM runtime_call_attempts
                   WHERE turn_id=? AND state='settled' AND max_tokens>0 ORDER BY rowid""",
                (tid,),
            )
        }
        assert list(charges) == [
            "plan.0",
            "plan.1",
            "answer.2",
            "verify.answer.2",
            "verify.answer.2.repair",
        ]
        assert [len(keys) for keys in charges.values()] == [0, 0, 1, 0, 1]
        assert charges["answer.2"] != charges["verify.answer.2.repair"]
        assert not db.execute(
            "SELECT 1 FROM runtime_calls WHERE turn_id=? AND checkpoint LIKE '%PRIVATE%'", (tid,)
        ).fetchone()


def test_review_changes_error_once(tmp_path):
    from test_agent_loop import output

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]

    def verify(packet):
        checks = [dict(claim=0, verdict="supported", sources=[1])]
        return dict(
            answers_question=True, checks=[] if script.stages.count("verify") == 1 else checks
        )

    script = ModelScript(
        search_index,
        answer=lambda p: dict(
            text="PRIVATE.", citations=[dict(passage_id=p["passages"][0]["id"], quote=TEXT)]
        ),
        verify=verify,
    )
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("twice", "index", material_ids=mids))
        page = observed(c, run, "completed")
        exhausted = output(c, run) | {"reason": page["reason"]}
        assert exhausted["reason"] == "unverified_evidence" and not exhausted["sources"]
        assert exhausted["text"] == "回答未能通过核验，暂不展示结论。"
        assert script.stages == ["decide", "decide", "verify", "verify"]
        assert page["usage"]["total_tokens"] == 72
        reopened = c.get(url + "/chats/private-chat").raise_for_status().json()
        assert "PRIVATE" not in str((exhausted, reopened, page))
        script._plan = lambda *_: None
        script._answer = lambda _: dict(text="你好", citations=[])
        followup = submit(c, url, spec("next", "你好"))
        observed(c, followup, "completed")
        assert "PRIVATE" not in str(script.requests[4:])
    assert [(step, issue["used"]) for step, issue in _delivery_issues(tmp_path, run)] == [
        ("verify.plan.1", 0),
        ("verify.plan.1.repair", 1),
    ]


def test_negative_is_not_malformed(tmp_path):
    from test_agent_loop import output

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]

    def run_review(key, checks):
        script = ModelScript(
            search_index,
            answer=lambda p: dict(
                text="Labels lead to locations. PRIVATE.",
                citations=[dict(passage_id=p["passages"][0]["id"], quote=TEXT)],
            ),
            verify=lambda _: dict(
                answers_question=True,
                checks=[dict(claim=i, verdict=v, sources=[0]) for i, v in enumerate(checks)],
            ),
        )
        with chat_client(tmp_path, url, mids, script=script) as c:
            run = submit(c, url, spec(key, "index", material_ids=mids, session_id=key))
            page = observed(c, run, "completed")
            result = output(c, run)
            assert "PRIVATE" not in str((page, result))
            return result | {"reason": page["reason"]}, script.stages.count("verify")

    negative, negative_verify_count = run_review("negative", ["unknown", "contradicted"])
    partial, partial_verify_count = run_review("partial", ["supported", "unknown"])
    assert negative_verify_count == 1 and partial["reason"] == "partial"
    assert not negative["sources"] and negative["reason"] == "unverified_evidence"
    assert partial_verify_count == 1 and "Labels lead to locations." in partial["text"]
    assert [ref["quote"] for ref in partial["sources"]] == [TEXT]


@pytest.mark.parametrize("failed_stage", ["answer", "verify"])
def test_repair_preserves_final_stage_budget(tmp_path, failed_stage):
    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    script = ModelScript(
        search_index,
        answer=(lambda _: dict(text="PRIVATE", citations=[], extra=1))
        if failed_stage == "answer"
        else None,
        verify=lambda _: dict(answers_question=True, checks=[]),
    )
    with chat_client(
        tmp_path, url, mids, script=script, gateway_options=dict(max_model_calls=3)
    ) as c:
        run = submit(c, url, spec("budget", "index", material_ids=mids))
        page = observed(c, run, "failed")
        assert page["reason"] == "budget_exhausted"
        expected = 2 if failed_stage == "answer" else 3
        assert len(script.requests) == expected and page["usage"]["total_tokens"] == expected * 18
        assert "PRIVATE" not in str((page, script.requests))


@pytest.mark.parametrize("stage", ["answer", "verify"])
def test_repair_takeover_never_repeats_spent_correction(tmp_path, monkeypatch, stage):
    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    script = ModelScript(
        search_index,
        answer=(lambda _: dict(text="PRIVATE", citations=[], extra=1))
        if stage == "answer"
        else None,
        verify=lambda _: "PRIVATE invalid JSON",
    )
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, url, mids, script=script, start_worker=False) as c:
        run = submit(c, url, spec("spent", "index", material_ids=mids))
        (service,) = services
        old = service.claim()
        candidate = service.execute(old)
        assert candidate.completion_reason == "unverified_evidence"
        current = _take_over(service, old)
        restored = service.execute(current)
        assert restored == candidate and service.finish(current, restored)
        assert len(script.requests) == (3 if stage == "answer" else 4)
        page = observed(c, run, "completed")
        assert "PRIVATE" not in str((page, script.requests, restored))
        with closing(connect(tmp_path)) as db:
            assert not db.execute(
                "SELECT 1 FROM runtime_calls WHERE turn_id=? AND checkpoint LIKE '%PRIVATE%'",
                (old.turn_id,),
            ).fetchone()


def test_repair_changed_verification_window_stops_before_send(tmp_path, monkeypatch):
    from study_route.activities import tool_steps

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    script = ModelScript(search_index, verify=lambda _: dict(answers_question=True, checks=[]))
    fit = tool_steps.fit_packet

    def changed(packet, stage, *, frozen=None):
        packet = fit(packet, stage, frozen=frozen)
        if stage == "verify" and "verify" in script.stages:
            # Even with the exact original quote still in scope, the surrounding
            # evidence is no longer what the reviewer was asked to evaluate.
            packet["passages"][0]["text"] += " PRIVATE."
        return packet

    monkeypatch.setattr(tool_steps, "fit_packet", changed)
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("changed", "index", material_ids=mids))
        page = observed(c, run, "failed")
        assert page["reason"] == "scope_changed" and "PRIVATE" not in str(script.requests)
        assert script.stages == ["decide", "decide", "verify"]


def test_repair_cannot_authorize_actions(tmp_path, monkeypatch):
    from native_chat import NativeScript
    from test_agent_loop import answer, call

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    script = NativeScript(
        [
            answer(dict(text="PRIVATE", citations=[], extra=True)),
            call("forged", "search_materials", query="index"),
            answer("must not be requested"),
        ]
    )
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, url, mids, script=script, start_worker=False) as c:
        run = submit(c, url, spec("forged", "index", material_ids=mids))
        (service,) = services
        old = service.claim()
        assert service.execute(old).reason == "model_output_invalid"
        current = _take_over(service, old)
        assert service.finish(current, service.execute(current))
        assert observed(c, run, "failed")["reason"] == "model_output_invalid"
        assert len(script.requests) == 2 and "tools" not in script.requests[1]
        assert "PRIVATE" not in str(script.requests)
    with closing(connect(tmp_path)) as db:
        assert not db.execute(
            "SELECT 1 FROM runtime_calls WHERE turn_id=? AND step GLOB 'search.*'",
            (run.rsplit("/", 1)[1],),
        ).fetchone()


def test_repair_marker_rejects_mixed_or_malformed_checkpoints():
    from study_route.runtime import decision_items
    from study_route.runtime.gateway import Failure

    receipt = dict(
        tool_protocol=4,
        goal_revision=1,
        source_required=False,
        answer_error="format",
        window_digest="a" * 64,
    )
    assert decision_items.items(receipt) == ()
    for invalid in (
        dict(draft={}),
        dict(items=[]),
        dict(native_id="a"),
        dict(window_digest="bad"),
        dict(answer_error=True),
    ):
        with pytest.raises(Failure, match="model_output_invalid"):
            decision_items.items(receipt | invalid)


def test_repair_incomplete_answer_object_never_published_as_prose(tmp_path):
    from native_chat import NativeScript
    from test_agent_loop import answer, output

    url, _ = prepare_chat(tmp_path)
    script = NativeScript(
        [
            answer(dict(kind="answer", citations=[], extra="PRIVATE")),
            answer(dict(text="OK", citations=[])),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("missing-text", "你好"))
        page = observed(c, run, "completed")
        assert output(c, run)["text"] == "OK"
        assert len(script.requests) == 2 and "PRIVATE" not in str((page, script.requests))


@pytest.mark.parametrize("step", ["answer.2", "verify.plan.1.repair"])
@pytest.mark.parametrize(
    "mode", ["prepared", "changed", "unknown", "unsent", "unsent_refs", "unsent_parents"]
)
def test_repair_takeover_before_dispatch(tmp_path, monkeypatch, step, mode):
    from native_chat import from_passage

    from study_route.activities import task_inputs
    from study_route.runtime import task_budget
    from study_route.runtime.gateway import Execution, Failure

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    services = _capture_services(monkeypatch)
    script = ModelScript(
        search_index,
        answer=lambda p: (
            dict(text="PRIVATE", citations=[], bad=True)
            if step == "answer.2" and len(script.requests) == 2
            else from_passage(p)
        ),
        verify=lambda _: dict(
            answers_question=True,
            checks=[]
            if step.startswith("verify") and len(script.requests) == 3
            else [dict(claim=0, verdict="supported", sources=[0])],
        ),
    )
    send = Execution._send

    def interrupt(self, name, *args, **kwargs):
        if name == step:
            if mode.startswith("unsent") or mode == "unknown":
                send(self, name, *args, **kwargs)
            raise Failure("external_result_unknown")
        return send(self, name, *args, **kwargs)

    record = task_inputs.record

    def different_window(db, tid, name, inputs, parents):
        if name == step:
            if mode == "unsent_refs":
                inputs = (*inputs, "extra")
            if mode == "unsent_parents":
                parents = ()
        return record(db, tid, name, inputs, parents)

    with chat_client(tmp_path, url, mids, script=script, start_worker=False) as c:
        submit(c, url, spec("interrupt", "index", material_ids=mids))
        (service,) = services
        old = service.claim()
        with monkeypatch.context() as patch:
            patch.setattr(Execution, "_send", interrupt)
            assert service.execute(old).reason == "external_result_unknown"
        assert len(script.requests) == (2 if step == "answer.2" else 3)
        if mode == "unknown":
            assert service.execute(old).reason == "external_result_unknown"
            assert len(script.requests) == (2 if step == "answer.2" else 3)
            return
        if mode.startswith("unsent"):
            with service._write() as db:
                task_budget.settle(db, old.turn_id, step, 1, {"sent": False})
            monkeypatch.setattr(task_inputs, "record", different_window)
        elif mode == "changed":
            with service._write() as db:
                field = "$.window_digest" if step == "answer.2" else "$.draft.text"
                db.execute(
                    "UPDATE runtime_calls SET checkpoint=json_set(checkpoint,?,?) WHERE turn_id=? AND step='plan.1'",
                    (field, "0" * 64, old.turn_id),
                )
        current = _take_over(service, old)
        result = service.execute(current)
        if mode not in ("prepared", "unsent"):
            assert result.reason == "scope_changed"
            assert len(script.requests) == (2 if step == "answer.2" else 3)
        else:
            assert result.reply["text"] == TEXT and service.finish(current, result)
            assert len(script.requests) == 4 and "tools" not in script.requests[-2]
            with closing(connect(tmp_path)) as db:
                attempts, keys = db.execute(
                    "SELECT attempts,json_extract(checkpoint,'$.correction_keys') FROM runtime_calls WHERE turn_id=? AND step=?",
                    (old.turn_id, step),
                ).fetchone()
                assert attempts == (2 if mode == "unsent" else 1) and len(json.loads(keys)) == 1
                rows = db.execute(
                    "SELECT state FROM runtime_call_attempts WHERE turn_id=? AND step=? ORDER BY attempt",
                    (old.turn_id, step),
                )
                assert [r[0] for r in rows] == (
                    ["unsent", "settled"] if mode == "unsent" else ["settled"]
                )
        assert "PRIVATE" not in str(script.requests)


def test_unsettled_answer_cannot_authorize_a_repair_or_record_a_settled_issue(
    tmp_path, monkeypatch
):
    from native_chat import NativeScript
    from test_agent_loop import answer

    url, _ = prepare_chat(tmp_path)
    services = _capture_services(monkeypatch)
    script = NativeScript(
        [
            {
                "choices": [answer(dict(text="PRIVATE", citations=[], extra=True))],
                "usage": {"prompt_tokens": 11},
            }
        ]
    )
    with chat_client(tmp_path, url, script=script, start_worker=False) as c:
        run = submit(c, url, spec("unknown", "你好"))
        (service,) = services
        result = service.execute(service.claim())
        assert result.reason == "external_result_unknown" and len(script.requests) == 1
        assert _delivery_issues(tmp_path, run) == []


@pytest.mark.parametrize(
    "finish,reason", [("length", "model_output_truncated"), ("content_filter", "model_refused")]
)
def test_repair_does_not_retry_refused_or_truncated_review(tmp_path, finish, reason):
    import httpx

    class Refused(ModelScript):
        def __call__(self, request):
            response = super().__call__(request)
            if self.stages[-1] != "verify":
                return response
            envelope = response.json()
            envelope["choices"][0]["finish_reason"] = finish
            return httpx.Response(200, json=envelope)

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    script = Refused(search_index)
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("no-retry", "index", material_ids=mids))
        assert observed(c, run, "failed")["reason"] == reason
        assert script.stages == ["decide", "decide", "verify"]
        assert _delivery_issues(tmp_path, run) == []


@pytest.mark.parametrize("step", ["answer.2", "verify.plan.1.repair"])
def test_repair_rechecks_egress_before_send(tmp_path, monkeypatch, step):
    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    guard = ChatGateway.guard

    def revoke(self, db, pid, tid, **kwargs):
        if (
            kwargs.get("action") == "send"
            and db.execute(
                "SELECT 1 FROM runtime_calls WHERE turn_id=? AND step=? AND state='prepared'",
                (tid, step),
            ).fetchone()
        ):
            self = replace(self, model_materials={})
        return guard(self, db, pid, tid, **kwargs)

    monkeypatch.setattr(ChatGateway, "guard", revoke)
    script = ModelScript(
        search_index,
        answer=(lambda _: dict(text="PRIVATE", citations=[], extra=1))
        if step == "answer.2"
        else None,
        verify=lambda _: dict(answers_question=True, checks=[]),
    )
    with chat_client(tmp_path, url, mids, script=script) as c:
        run = submit(c, url, spec("revoke", "index", material_ids=mids))
        page = observed(c, run, "failed")
        assert page["reason"] == "egress_denied" and "PRIVATE" not in str(page)
        assert len(script.requests) == (2 if step == "answer.2" else 3)
        with closing(connect(tmp_path)) as db:
            assert not db.execute(
                "SELECT 1 FROM runtime_call_attempts WHERE turn_id=? AND step=?",
                (run.rsplit("/", 1)[1], step),
            ).fetchone()


@pytest.mark.parametrize("whitespace", [" ", "\n\t"])
def test_spaced_answer_with_invalid_json_never_reaches_chat(tmp_path, whitespace):
    from native_chat import NativeScript
    from test_agent_loop import answer, output

    url, _ = prepare_chat(tmp_path)
    malformed = "{" + whitespace + '"text":"PRIVATE", "citations":[], }'
    example = "{" + whitespace + '"action":"use_tool", "tool":"write_file"}'
    script = NativeScript([answer(malformed), answer(malformed), answer(example)])
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("invalid-format", "你好"))
        page = observed(c, run, "completed")
        result = output(c, run)
        reopened = c.get(url + "/chats/private-chat").raise_for_status().json()
        assert "PRIVATE" not in str((result, page, reopened))
        assert page["reason"] == "unverified_evidence"
        assert result["text"] == "回答格式未通过检查，暂不展示结论。" and not result["sources"]
        assert len(script.requests) == 2 and "tools" not in script.requests[1]
        followup = submit(c, url, spec("example", "举例"))
        observed(c, followup, "completed")
        assert output(c, followup)["text"] == example
        assert len(script.requests) == 3 and "PRIVATE" not in str(script.requests)
    with closing(connect(tmp_path)) as db:
        assert not db.execute(
            "SELECT 1 FROM runtime_calls WHERE checkpoint LIKE '%PRIVATE%' OR max_tokens=0"
        ).fetchone()


@pytest.mark.parametrize(
    "finish,reason", [("length", "model_output_truncated"), ("content_filter", "model_refused")]
)
def test_takeover_review_refusal_preserves_the_settled_failure(
    tmp_path, monkeypatch, finish, reason
):
    import httpx

    class RefusedRepair(ModelScript):
        def __call__(self, request):
            response = super().__call__(request)
            if self.stages.count("verify") != 2:
                return response
            envelope = response.json()
            envelope["choices"][0]["finish_reason"] = finish
            envelope["choices"][0]["message"]["content"] = "PRIVATE"
            return httpx.Response(200, json=envelope)

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    services = _capture_services(monkeypatch)
    script = RefusedRepair(search_index, verify=lambda _: dict(answers_question=True, checks=[]))
    with chat_client(tmp_path, url, mids, script=script, start_worker=False) as c:
        run = submit(c, url, spec("review-stop", "index", material_ids=mids))
        (service,) = services
        old = service.claim()
        assert service.execute(old).reason == reason
        current = _take_over(service, old)
        restored = service.execute(current)
        assert restored.reason == reason and service.finish(current, restored)
        page = observed(c, run, "failed")
        assert page["reason"] == reason and page["usage"]["total_tokens"] == 72
        assert script.stages == ["decide", "decide", "verify", "verify"]
        assert "PRIVATE" not in str((page, script.requests))
        assert _delivery_issues(tmp_path, run)[-1] == (
            "verify.plan.1.repair",
            dict(stage="verify_shape", reason=reason, used=1),
        )


@pytest.mark.parametrize("change", ["revoke", "replace"])
def test_direct_page_survives_review_budget_until_scope_changes(tmp_path, change):
    from native_chat import NativeResponder, from_passage
    from test_agent_loop import call
    from test_library_revocation import setup_library
    from test_materials import pdf_bytes
    from test_workspace_files import base

    from study_route.materials.editions import put

    pid, lid, _ = setup_library(tmp_path)
    url = base(pid)
    with closing(connect(tmp_path)) as db, db:
        doc = put(db, tmp_path, lid, "original.pdf", pdf_bytes("Other", "PRIVATE page two"))

    def respond(packet):
        if not packet["tool_results"]:
            return call("read", "read_material_page", material_id=doc.material_id, page=2)
        return from_passage(packet) | {"text": "DRAFT 不得发布。"}

    script = NativeResponder(respond, verify=lambda _: dict(answers_question=True, checks=[]))
    options = dict(script=script, gateway_options=dict(max_model_calls=3))
    with chat_client(tmp_path, url, [doc.material_id], **options) as client:
        run = submit(client, url, spec("budget-page", "请读第 2 页"))
        page = observed(client, run, "failed")
        assert page["reason"] == "budget_exhausted" and page["usage"]["total_tokens"] == 54
        assert script.stages == ["decide", "decide", "verify"]
        assert _delivery_issues(tmp_path, run)[-1][1]["stage"] == "verify_coverage"

    tid = run.rsplit("/", 1)[1]
    with chat_client(tmp_path, url, [doc.material_id], **options) as client:

        def reopen():
            (saved,) = client.get(url + "/chats/private-chat").raise_for_status().json()["messages"]
            detail = client.get(url + "/activities/" + tid).raise_for_status().json()
            assert saved["reason"] == "budget_exhausted" and not saved["sources"]
            assert "DRAFT" not in str((detail, saved))
            return saved, detail

        saved, detail = reopen()
        (step,) = saved["retrieval"]["steps"]
        (ref,) = step["sources"]
        assert (step["kind"], ref["page"], ref["version"]) == ("read", 2, doc.version)
        assert detail["retrieval"] == saved["retrieval"] and detail["reason"] == "budget_exhausted"
        link = url + f"/materials/{doc.material_id}/versions/{doc.version}/units/2/view"
        params = dict(turn_id=tid, passage_id=ref["passage_id"])
        assert "PRIVATE" in client.get(link, params=params).raise_for_status().text
        # A budget stop without a settled verification failure is insufficient.
        with closing(connect(tmp_path)) as db, db:
            checkpoint = db.execute(
                "SELECT checkpoint FROM runtime_calls WHERE turn_id=? AND step GLOB 'verify.*'",
                (tid,),
            ).fetchone()[0]
            db.execute(
                """UPDATE runtime_calls SET checkpoint=json_remove(checkpoint,'$.issue')
                   WHERE turn_id=? AND step GLOB 'verify.*'""",
                (tid,),
            )
        hidden, no_proof = reopen()
        assert not hidden["retrieval"]["steps"] and no_proof["retrieval"] == hidden["retrieval"]
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE runtime_calls SET checkpoint=? WHERE turn_id=? AND step GLOB 'verify.*'",
                (checkpoint, tid),
            )
        assert reopen()[0]["retrieval"] == saved["retrieval"]
        if change == "revoke":
            put_selection(
                client,
                url + "/chat-library-selection/private-chat",
                json=dict(mode="none", library_ids=[]),
            ).raise_for_status()
        else:
            with closing(connect(tmp_path)) as db, db:
                put(db, tmp_path, lid, "original.pdf", pdf_bytes("Other", "Replacement"))
        saved, detail = reopen()
        assert not saved["retrieval"]["steps"] and detail["retrieval"] == saved["retrieval"]
        assert all(
            x not in str((saved, detail)) for x in ("PRIVATE", "original.pdf", "Replacement")
        )
        assert client.get(link, params=params).status_code == 404
        assert len(script.requests) == 3


@pytest.mark.parametrize(
    "mode",
    ["prepared", "billed", "settled", "cancel", "revoke", "replace", "replace_output", "unknown"],
)
def test_completion_repair_takeover(tmp_path, monkeypatch, mode):
    from test_agent_loop import facts, output
    from test_group_execution import charges, reads
    from test_native_acceptance import _completion_case
    from test_tool_effects import choice
    from test_workspace_files import base, seed, set_access

    from study_route.runtime.contracts import Conflict
    from study_route.runtime.gateway import Execution, Failure

    pid, prompt, script, _ = _completion_case(tmp_path)
    services = _capture_services(monkeypatch)
    send, usage = Execution._send, Execution._usage

    def interrupt(self, step, *args, **kwargs):
        if step == "answer.3" and mode not in {"billed", "settled", "unknown"}:
            raise Failure("external_result_unknown")
        if step == "verify.answer.3" and mode == "settled":
            raise Failure("external_result_unknown")
        return send(self, step, *args, **kwargs)

    def expire(self, step, counts, **kwargs):
        if step == "answer.3" and mode == "unknown":
            counts = {"prompt_tokens": 11}
        usage(self, step, counts, **kwargs)
        if step == "answer.3" and mode == "billed":
            with self.write() as db:
                db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (self.tid,))

    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as client:
        run = submit(client, base(pid), spec("completion-takeover", prompt))
        (service,) = services
        owner = service.claim()
        assert service.finish(owner, service.execute(owner))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        old = service.claim()
        with monkeypatch.context() as patch:
            patch.setattr(Execution, "_send", interrupt)
            patch.setattr(Execution, "_usage", expire)
            if mode == "billed":
                with pytest.raises(Conflict):
                    service.execute(old)
            else:
                assert service.execute(old).reason == "external_result_unknown"
        with closing(connect(tmp_path)) as db:
            (fid,) = db.execute(
                "SELECT file_id FROM workspace_file_intents WHERE state='applied'"
            ).fetchone()
            checkpoint = db.execute(
                "SELECT checkpoint FROM runtime_calls WHERE step='plan.2'"
            ).fetchone()[0]
            assert json.loads(checkpoint)["answer_error"] == "completion"
            assert "旧自评标记" not in checkpoint
        before = len(script.requests)
        assert before == (4 if mode in {"billed", "settled", "unknown"} else 3)
        if mode == "cancel":
            client.post(run + "/cancel").raise_for_status()
            assert service.claim() is None
        elif mode == "unknown":
            with service._write() as db:
                db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (old.turn_id,))
            service.reap_expired()
            assert service.claim() is None
            with closing(connect(tmp_path)) as db:
                record = db.execute(
                    """SELECT t.phase, t.reason, a.state FROM runtime_turns t
                       JOIN runtime_call_attempts a ON a.turn_id=t.id
                       WHERE t.id=? AND a.step='answer.3'""",
                    (old.turn_id,),
                ).fetchone()
                assert tuple(record) == ("interrupted", "worker_lost", "held")
        elif mode == "revoke":
            current = _take_over(service, old)
            set_access(client, pid, False)
            with pytest.raises(Conflict):
                service.execute(current)
        else:
            current = _take_over(service, old)
            if mode in {"replace", "replace_output"}:
                target = fid if mode == "replace_output" else reads(tmp_path)[0][1]
                name = "复习.md" if mode == "replace_output" else "A.md"
                seed(tmp_path, pid, name, "新版", version=2, file_id=target)
            result = service.execute(current)
            if mode in {"prepared", "settled"}:
                assert result.reply["text"] == "文件已保存。\n图、树、堆都是复习主题。"
                assert service.finish(current, result)
                assert not observed(client, run, "completed").get("reason")
                assert output(client, run)["text"] == result.reply["text"]
                assert facts(script.requests[-1])["stage"] == "verify"
            else:
                assert result.reason in {"scope_changed", "egress_denied"}
        sent = [
            r for r in script.requests if not r.get("tools") and facts(r).get("stage") != "verify"
        ]
        assert len(sent) == int(mode in {"prepared", "billed", "settled", "unknown"})
        assert "旧自评标记" not in str(script.requests)
        if mode not in {"prepared", "settled"}:
            assert len(script.requests) == before
        assert len(charges(tmp_path)) == int(mode in {"prepared", "billed", "settled"})
        assert len(reads(tmp_path)) == 3
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM runtime_waits").fetchone()[0] == 1
        saved = tmp_path / "workspace-files" / pid / f"{fid}.1"
        assert saved.read_bytes() == card["preview"]["content"].encode()


def test_absence_after_packet_fit_requires_every_character():
    from study_route.activities.chat_support import covers_scope

    full = {"one": "A", "two": "x" * 1600 + "G820"}
    assert covers_scope(full, full)
    assert not covers_scope({}, {})
    assert not covers_scope(full, {"one": "A"})
    assert not covers_scope(full, {"one": "A", "two": "x" * 1600})
    assert not covers_scope(full, {"one": "A", "other": full["two"]})


@pytest.mark.parametrize("marked", [False, True])
def test_absence_after_packet_fit_keeps_supported_claim_only(tmp_path, monkeypatch, marked):
    from test_agent_loop import output

    from study_route.activities import tool_steps

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    fit = tool_steps.fit_packet

    def crop(packet, stage, *, frozen=None):
        packet = fit(packet, stage, frozen=frozen)
        if stage == "verify":
            packet["passages"][0]["text"] = "An index maps a label"
        return packet

    monkeypatch.setattr(tool_steps, "fit_packet", crop)
    absent = "The document is silent on addresses." if marked else "全文没有提到地址。"

    def answer(packet):
        return dict(
            text="An index maps a label. " + absent,
            citations=[dict(passage_id=packet["passages"][0]["id"], quote="An index maps a label")],
        )

    def verify(packet):
        checks = [dict(claim=i, verdict="supported", sources=[0]) for i in range(2)]
        if marked:
            checks[1]["requires_full_scope"] = True
        return dict(answers_question=True, checks=checks)

    script = ModelScript(search_index, answer=answer, verify=verify)
    with chat_client(tmp_path, url, mids, script=script) as client:
        run = submit(client, url, spec("cropped", "检查 index 和地址的说明", material_ids=mids))
        result = observed(client, run, "completed")
        out = output(client, run)
        assert script.stages == ["decide", "decide", "verify"]
        assert script.packets[-1]["passages"][0]["text"] == "An index maps a label"
        assert result["reason"] == "partial"
        assert out["text"].startswith("An index maps a label.") and absent not in out["text"]
        assert [r["quote"] for r in out["sources"]] == ["An index maps a label"]


@pytest.mark.parametrize("change", ["same", "window", "digest", "issue"])
def test_absence_after_packet_fit_takeover(tmp_path, monkeypatch, change):
    from test_agent_loop import output

    from study_route.activities import tool_steps

    url, quiz = prepare_chat(tmp_path)
    mids = quiz["material_ids"]
    services = _capture_services(monkeypatch)
    script = ModelScript(
        search_index,
        answer=lambda p: dict(
            text="没有提及排序。",
            citations=[dict(passage_id=p["passages"][0]["id"], quote="An index")],
        ),
    )
    with chat_client(tmp_path, url, mids, script=script, start_worker=False) as client:
        run = submit(client, url, spec("resume", "资料是否提及排序？", material_ids=mids))
        (service,) = services
        old = service.claim()
        candidate = service.execute(old)
        assert candidate.reply["text"] == "没有提及排序。"
        current = _take_over(service, old)
        if change == "window":
            fit = tool_steps.fit_packet

            def crop(packet, stage, *, frozen=None):
                packet = fit(packet, stage, frozen=frozen)
                if stage == "verify":
                    packet["passages"][0]["text"] = "An index"
                return packet

            monkeypatch.setattr(tool_steps, "fit_packet", crop)
        elif change == "digest":
            with closing(connect(tmp_path)) as db, db:
                db.execute("""UPDATE runtime_calls SET checkpoint=json_remove(checkpoint,'$.review_digest')
                              WHERE step GLOB 'verify.*'""")
        elif change == "issue":
            with closing(connect(tmp_path)) as db, db:
                db.execute(
                    "UPDATE material_layouts SET issues=?", ('[{"page":1,"kind":"legacy"}]',)
                )
        restored = service.execute(current)
        assert script.stages == ["decide", "decide", "verify"]
        if change == "window":
            assert restored.reason == "scope_changed"
        else:
            assert service.finish(current, restored)
            status = observed(client, run, "completed")
            if change == "same":
                assert not status.get("reason") and output(client, run)["text"] == "没有提及排序。"
            else:
                assert status["reason"] == "unverified_evidence"
                assert "没有提及" not in output(client, run)["text"]


def test_absence_after_packet_fit_summary_is_not_a_document(tmp_path):
    from test_agent_loop import output
    from test_chat_tool_planning import set_web
    from test_chat_web_sources import QUOTE, ROW, plan_web

    url, _ = prepare_chat(tmp_path)
    script = ModelScript(
        plan_web,
        answer=lambda p: dict(
            text="The notice does not mention tickets.",
            citations=[dict(web_id=p["tool_results"][0]["data"]["hits"][0]["id"], quote=QUOTE)],
        ),
    )
    with chat_client(tmp_path, url, script=script, web=lambda q: [ROW]) as client:
        set_web(client, True)
        run = submit(
            client,
            url,
            spec("summary", "Check the public North Quay notice for tickets.", tools=["web"]),
        )
        result = observed(client, run, "completed")
        assert script.stages == ["decide", "decide", "verify"]
        assert result["reason"] == "unverified_evidence"
        assert not output(client, run).get("external_sources")


@pytest.mark.parametrize(
    "quote,claim,needs_source_scope",
    [
        ("P75 即照明灯。A10 为电池。", "物料表未注明 P75 的含义。", False),
        ("A10 为电池。P75 即照明灯。", "物料表中的 P75 没有给出用途。", False),
        ("A10 为电池。已列入 P75。", "物料表未注明 P75 的含义。", True),
        ("P75、Q7。", "物料表未注明 P75 的含义。", True),
        ("P75 Q7。", "物料表未注明 P75 的含义。", True),
        ("P75 即照明灯。", "物料表中的 P75 在原文中未注明售价。", True),
        ("P75 即照明灯。", "手册里物料表没写 P75 的售价。", True),
        ("P75 即照明灯。", "物料表只列了 P75，手册里没有写售价。", True),
        ("P75 即照明灯。", "物料表里列了 P75，但没有注明含义且手册未说明售价。", True),
    ],
)
def test_absence_in_supplied_text_needs_positive_correspondence(quote, claim, needs_source_scope):
    from study_route.activities.chat_support import claims_absence

    current = "请用手册对照物料表，以下为物料表全文。\nA10 是供电装置。\n备件\nP75"
    assert claims_absence(claim, [(quote, quote)], current=current) is needs_source_scope


@pytest.mark.parametrize(
    "request_text",
    [
        "用物料表核对手册，以下为物料表全文。",
        "请仔细核对手册。下方是我的物料表全文。",
        "用物料表核对手册。以下为手册片段。",
        "用物料表核对手册。以下为手册全文的节选。",
        "用物料表核对手册。以下只摘取手册全文的一部分。",
        "用物料表核对手册。这不是手册全文。",
    ],
)
def test_absence_in_supplied_text_does_not_transfer_from_other_target(request_text):
    from study_route.activities.chat_support import claims_absence

    quote = "P75 即照明灯。A10 为电池。"
    current = request_text + "\nA10 是供电装置。\n备件\nP75"
    assert claims_absence("手册未写 P75 的售价。", [(quote, quote)], current=current)


@pytest.mark.parametrize(
    "comparison,claim,needs_source_scope",
    [
        ("B100 和 C100，下面是 C100 全文。\nP75", "B100 未注明 P75 的售价。", True),
        ("B100、C100，下面是 B100 全文。\nP75", "C100 未注明 P75 的售价。", True),
        ("B100，C100，下面是 B100 全文。\nB100\nP75", "C100 未注明 P75 的售价。", True),
        ("B100，下面是 B100 全文。\nP75", "B100 未注明 P75 的用途。", False),
        ("B100，下面是 B100 全文。\nP75", "B100 列了 P75，C100 中的 P75 未注明售价。", True),
        ("B100，下面是 B100 全文。\nP75", "B100 列了 P75，C100 也列了 P75，但未注明售价。", True),
        (
            "库存册，检查清单。这里是库存册全文。\n库存册\n清单 P75",
            "清单中未注明 P75 的用途。",
            False,
        ),
    ],
)
def test_absence_in_supplied_text_binds_subject_to_declaration(
    comparison, claim, needs_source_scope
):
    from study_route.activities.chat_support import claims_absence

    quote = "P75 即照明灯。"
    assert (
        claims_absence(claim, [(quote, quote)], current="用手册核对" + comparison)
        is needs_source_scope
    )
