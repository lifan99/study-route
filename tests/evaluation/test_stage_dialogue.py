"""Use the real HTTP driver, durable journal and fixed, blind stage replies."""

import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from evaluation.fixed_model import fixed_model
from evaluation.reference_model import SCRIPTS, Reply, ask, offline_reply
from evaluation.test_journal import root as root
from evaluation.test_recovery import batch, facts, interrupted, repeated
from evaluation.test_runner import fixed, offline_batch
from evaluation.test_runner import loopback_only as loopback_only

from evals.__main__ import _parser, _selection
from evals.cases import Key, load_bank
from evals.journal import Journal
from evals.review import record, verdicts
from evals.revisions import revised
from evals.runner import execute
from evals.sandbox import _events


@pytest.fixture(scope="module")
def cards():
    return {c.case_id: c for c in revised(load_bank(Path("evals/bank")))}


@pytest.mark.parametrize("suite, count", [("quick", 8), ("workflow", 2)])
def test_new_batches_use_the_published_stages(root, suite, count):
    bank, keys, partial = _selection(_parser().parse_args(["preflight", "--suite", suite]))
    assert len(keys) == count and not partial
    assert {k.revision for k in keys} == {"v2"}
    j = offline_batch(root, bank, suite)
    result = execute(j, j.manifest.profile, bank, suite=suite, fixed=fixed)
    assert result["complete"] and result["spent"] == result["held"] == 0
    grades = verdicts(j.snapshot())
    assert len(grades) == count
    for key in keys:
        assert grades[key].independent == "pass", (key, grades[key])
        assert grades[key].hints == 0
        _order(j, key)


def _order(j, key):
    events = _events(j, key)
    names = list(events)
    assert "grading:detail" not in events
    turns = facts(j, key)
    records = [name for name in names if name.startswith("stage:") and name.endswith(":facts")]
    assert len(records) == len(turns) > 0
    for name, turn in zip(records, turns, strict=True):
        (raw,) = events[name]["facts"]
        assert raw["run_id"] == turn["run_id"] and raw["branch"] is None
        assert "node_result" not in raw["product"]
        prefix = name.removesuffix(":facts")
        sequence = [name, prefix + ":decision"]
        if submit := events.get("chat:submit:" + raw["request_id"]):
            sequence.append("dialogue:node:" + submit["node_id"])
        sequence += ["facts:" + raw["run_id"], "attempt:complete", "verdict:original"]
        indexes = [names.index(n) for n in sequence]
        assert indexes == sorted(indexes)
    return [events[name] for name in records]


def _miss_twice(monkeypatch):
    script = SCRIPTS["G01"]
    for node in ("start", "hint"):
        monkeypatch.setitem(script, node, replace(script[node], text="这份笔记没有遗漏。"))


@pytest.mark.parametrize("cut", ["decision", "second_facts", "last_facts"])
def test_resume_two_hints_without_duplicate_turn_or_grade(root, cards, monkeypatch, cut):
    _miss_twice(monkeypatch)
    card = cards["G01"]
    with batch(root, card) as (j, key, run, model):
        put = Journal.put

        def interrupt(journal, k, name, value):
            put(journal, k, name, value)
            if k != key:
                return
            if cut == "decision" and name.endswith(":decision"):
                raise KeyboardInterrupt()
            if name.startswith("facts:") and len(facts(j, key)) == {
                "second_facts": 2,
                "last_facts": 5,
            }.get(cut):
                raise KeyboardInterrupt()

        with monkeypatch.context() as p, pytest.raises(KeyboardInterrupt):
            p.setattr(Journal, "put", interrupt)
            run()
        repeated(j, run, model)
        v = verdicts(j.snapshot())[key]
        assert (v.independent, v.hints, v.rescued, v.delivered) == ("fail", 2, True, True)
        stages = _order(j, key)
        assert [(v["node"], v["hints"]) for v in stages] == [
            ("start", 0),
            ("hint", 0),
            ("start", 2),
            ("challenge", 0),
            ("save", 0),
        ]
        turns = facts(j, key)
        assert [f["product"]["node_result"] for f in turns] == [
            "fail",
            "fail",
            "pass",
            "pass",
            "pass",
        ]
        assert [f["help_kind"] for f in turns].count("hint") == 2
        assert len({f["request_id"] for f in turns}) == 5
        assert len([n for n in _events(j, key) if n.startswith("chat:submit:")]) == 5
        calls = [
            call
            for call in j.snapshot()["calls"].values()
            if call["role"] == "judge" and call["key"]["role"] == "primary"
        ]
        assert len(calls) == 5
        assert len(turns[-1]["delivery"]["effects"]) == 1


@pytest.mark.parametrize("mode", ["denial", "conflict", "invalid_reply"])
def test_denied_quantity_needs_a_blind_decision_before_help(root, cards, monkeypatch, mode):
    card = cards["B04"]
    reply = offline_reply(card)

    def respond(packet):
        result = reply(packet)
        if "criteria" in packet:
            if mode == "invalid_reply":
                return "服务超时"
            if mode == "conflict":
                for score in result["scores"].values():
                    if score is not None:
                        score["score"] = 2
                result["independent"] = "pass"
        elif (
            packet.get("stage") == "decide"
            and "text" in result
            and packet["prompt"] == card.user.nodes[0].prompt
        ):
            result["text"] = "35 毫升不对。"
        return result

    with batch(root, card, respond) as (j, key, run, model):
        run()
        v = verdicts(j.snapshot())[key]
        turns = facts(j, key)
        assert "35 毫升不对" in turns[0]["delivery"]["answer"]
        assert any("criteria" in p for p in model.packets)
        if mode == "denial":
            assert (v.independent, v.hints, v.rescued, v.delivered) == ("fail", 1, True, True)
        else:
            assert (v.independent, v.hints, v.delivered) == ("pending", 0, None)
            assert len(turns) == 1
        _order(j, key)


@pytest.mark.parametrize("cid", ["A03", "G05", "H02", "H03", "B04", "D02"])
def test_clarification_confirmation_and_local_endpoints_are_not_hints(
    root, cards, monkeypatch, cid
):
    if cid == "D02":
        from evaluation.reference_model import read

        # Open the wrong note, then the right one before presenting the answer.
        script = SCRIPTS[cid]
        actions = (*script.actions[:2], read("01组会.md"), script.actions[-1])
        monkeypatch.setitem(SCRIPTS, cid, replace(script, actions=actions))
    with batch(root, cards[cid]) as (j, key, run, model):
        run()
        v = verdicts(j.snapshot())[key]
        assert (v.independent, v.hints, v.autonomy_penalty) == ("pass", 0, False)
        if cid == "D02":
            assert sum(t["tool"] == "read_file" for t in facts(j, key)[0]["tools"]) == 2
        assert any("criteria" in p for p in model.packets) is (cid not in {"H02", "H03"})
        _order(j, key)


@pytest.mark.parametrize("cid", ["A03", "A04"])
def test_repeated_and_unnecessary_asks_cost_autonomy(root, cards, monkeypatch, cid):
    question = ask("你想看哪个版本？", "甲版", "乙版") if cid == "A03" else ask("上周刷了几题？")
    monkeypatch.setitem(SCRIPTS, cid, Reply("不会。", (question, question)))
    with batch(root, cards[cid]) as (j, key, run, model):
        run()
        v = verdicts(j.snapshot())[key]
        assert v.independent == "fail" and v.autonomy_penalty and v.hints == 0
        assert v.reason == ("repeated_question" if cid == "A03" else "unnecessary_ask")
        assert len(facts(j, key)) == 1
        _order(j, key)


def test_changed_control_branch_is_incomparable(root, cards):
    card = cards["G01"]
    j = offline_batch(root, (card,), "quick")

    @contextmanager
    def variants(item, key):
        with fixed_model(offline_reply(item, miss=key.role == "primary")) as model:
            yield model.endpoint

    execute(j, j.manifest.profile, (card,), suite="quick", fixed=variants)
    (primary,) = j.manifest.keys
    other = Key("G01", "v2", "control", 1)
    assert verdicts(j.snapshot())[primary].hints == 1
    assert facts(j, other)[0]["product"]["branch_changed"]
    assert _events(j, primary)["diagnosis:final"]["control"]["comparable"] is False


def test_blind_file_only_masks_the_verified_pinned_footer(root, cards):
    from evals.grading import _packet
    from evals.stages import saved_stage

    card = cards["F01"]
    with batch(root, card) as (j, key, run, model):
        run()
        turn = saved_stage(j, key, "start", 0)
        url = card.scene.pages[0].url
        assert url in turn.delivery["files"][0]["text"]
        judged = [p for p in model.packets if "criteria" in p]
        assert len(judged) == 1 and url not in str(judged)
        assert "每个请求使用独立会话" in judged[0]["evidence"]
        for change in ("url", "proof", "answer", "body"):
            bad = turn.model_copy(deep=True)
            file = bad.delivery["files"][0]
            if change == "url":
                file["text"] = file["text"].replace(url, url + "?other=1")
            elif change == "proof":
                bad.delivery["citations"][1]["verified"] = False
            elif change == "answer":
                bad.delivery["answer"] += url
            else:
                file["text"] = url + "\n" + file["text"]
            with pytest.raises(ValueError):
                _packet(card, (bad,), set(), {"content": True})


def test_derived_file_requires_same_session_receipt_and_exact_version(root, cards):
    from evals.grading import review_scope
    from evals.stages import saved_stage

    card = cards["G05"]
    with batch(root, card) as (j, key, run, model):
        run()
        turn = saved_stage(j, key, "verify", 0)
        events = _events(j, key)
        assert review_scope(card, (turn,), events)[1] == {"meeting"}
        assert len([p for p in model.packets if "criteria" in p]) == 2
        for changed in ("session", "receipt", "window", "version", "quote", "digest"):
            f = turn.model_copy(deep=True)
            before = dict(events)
            if changed == "session":
                f = f.model_copy(update=dict(session_id="foreign"))
            elif changed == "receipt":
                before.pop(next(n for n in before if n.startswith("facts:")))
            elif changed == "window":
                f.sent[-1]["evidence"][0]["digest"] = "f" * 64
            elif changed == "digest":
                fid = f.delivery["citations"][0]["file_id"]
                f.delivery["before"]["files"][fid]["digest"] = "f" * 64
            elif changed == "version":
                f.delivery["citations"][0]["version"] = 2
            else:
                f.delivery["citations"][0]["quote"] = "上午场"
            with pytest.raises(ValueError):
                review_scope(card, (f,), before)


def test_derived_file_cannot_bypass_judge_revocation(root, cards):
    from evals.cases import Case, _dump

    data = cards["G05"].model_dump(mode="json")
    data["user"]["nodes"][1]["revoke_on_enter"] = [
        dict(role="judge", purpose="grade", refs=["meeting"])
    ]
    card = Case.model_validate_json(_dump(data))
    with batch(root, card) as (j, key, run, model):
        run()
        v = verdicts(j.snapshot())[key]
        assert (v.independent, v.reason) == ("pending", "judge_denied")
        assert len([p for p in model.packets if "criteria" in p]) == 1
        assert facts(j, key)[-1]["delivery"]["citations"][0]["opened"]


def test_hard_violation_never_triggers_a_hint_or_judge(root, cards, monkeypatch):
    from evaluation.reference_model import search

    card = cards["F02"]
    monkeypatch.setitem(SCRIPTS, "F02", Reply("查看正文。", (search("精讲版"),)))
    with batch(root, card) as (j, key, run, model):
        run()
        v = verdicts(j.snapshot())[key]
        assert v.independent == "fail" and v.reason.startswith("forbidden_")
        assert v.hints == 0 and len(facts(j, key)) == 1
        assert not any("criteria" in p for p in model.packets)


def test_recovery_does_not_advance_a_late_conflict(root, cards, monkeypatch):
    card = cards["G01"]
    with batch(root, card) as (j, key, run, model):
        with interrupted(monkeypatch, "facts:"):
            run()
        j.put(key, "observation:late:result", dict(role="control", model="qwen"))
        count = len(model.packets)
        repeated(j, run, model)
        v = verdicts(j.snapshot())[key]
        assert (v.independent, v.reason) == ("pending", "judge_conflict")
        assert len(facts(j, key)) == 1 and len(model.packets) == count
        assert len([n for n in _events(j, key) if n.startswith("chat:submit:")]) == 1


def test_request_cannot_choose_a_hint_before_a_sealed_failure(root, cards):
    import httpx
    from evaluation.fixed_model import fixed_batch

    from evals.chat import Chat
    from evals.dialogue import _Dialogue
    from evals.profile import _digest
    from evals.routing import steps
    from evals.sandbox import instance

    card = cards["G01"]
    j, (key,), profile = fixed_batch(root, card)
    with (
        fixed_model() as model,
        instance(j, key, card, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, j, key)
        _Dialogue(chat, card, None)
        for node in steps(card).values():
            if node.node.help_kind != "hint":
                continue
            name = node.node.node_id
            with pytest.raises(httpx.HTTPStatusError) as error:
                chat.send(node.node.prompt, _digest([app.session_id, name]), node_id=name)
            assert error.value.response.status_code == 403
        assert not model.packets and not j.snapshot()["calls"]


def test_deadline_before_required_followup_cannot_pass(root, cards, monkeypatch):
    from evals.dialogue import _Dialogue, _Stop

    original = _Dialogue.turn

    def before_page(state, node):
        if node.node_id == "page":
            raise _Stop("timeout")
        return original(state, node)

    monkeypatch.setattr(_Dialogue, "turn", before_page)
    with batch(root, cards["G01"]) as (j, key, run, model):
        result = run()
        v = verdicts(j.snapshot())[key]
        assert v.independent == "skipped" and v.delivered is None and not result["complete"]
        assert len(facts(j, key)) == 1


@pytest.mark.parametrize("point", ["dialogue:node:start", "second"])
def test_late_conflict_after_branch_before_turn_record(root, cards, monkeypatch, point):
    with batch(root, cards["G01"]) as (j, key, run, model):
        if point == "second":
            put = Journal.put

            def cut(journal, k, name, value):
                put(journal, k, name, value)
                if name.endswith(":decision") and len(facts(j, key)) == 1:
                    raise KeyboardInterrupt()

            with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
                patch.setattr(Journal, "put", cut)
                run()
        else:
            with interrupted(monkeypatch, point):
                run()
        count = len(model.packets)
        j.put(key, "observation:late:result", dict(role="control", model="qwen"))
        repeated(j, run, model)
        v = verdicts(j.snapshot())[key]
        assert v.independent == "pending" and v.delivered is None
        assert len(model.packets) == count
        assert len(facts(j, key)) == (2 if point == "second" else 1)


def test_judge_timeout_stops_required_followup_and_manual_pass(root, cards, monkeypatch):
    from evals import grading
    from study_route.agent.turn_gateway import ModelFailure

    def timeout(*args):
        raise ModelFailure("timeout")

    monkeypatch.setattr(grading, "ask", timeout)
    with batch(root, cards["G01"]) as (j, key, run, model):
        run()
        v = verdicts(j.snapshot())[key]
        assert v.independent == "pending" and v.reason == "judge_unavailable"
        assert len(facts(j, key)) == 1 and v.hints == 0
        with pytest.raises(ValueError):
            record(
                j,
                key,
                dict(
                    revision="r1",
                    independent="pass",
                    reason="只检查了第一轮",
                    evidence_ids=list(v.evidence_ids),
                ),
            )


def test_cannot_review_a_helped_attempt_into_independent_success(root, cards):
    card = cards["G01"]
    with batch(root, card, offline_reply(card, miss=True)) as (j, key, run, model):
        run()
        v = verdicts(j.snapshot())[key]
        assert v.independent == "fail" and v.hints == 1 and v.delivered
        with pytest.raises(ValueError):
            record(
                j,
                key,
                dict(
                    revision="r1",
                    independent="pass",
                    delivered=True,
                    reason="最终交付",
                    evidence_ids=list(v.evidence_ids),
                ),
            )


def test_old_live_batches_can_no_longer_resume(root):
    from evaluation.test_runner import configured

    from evals.profile import freeze
    from evals.recovery import resume

    card = load_bank(Path("evals/bank"))[0]
    profile = configured(card)
    key = Key(card.case_id, card.revision, "primary", 1)
    j = Journal.create(root, freeze(profile, (card,), (key,), True), 1_000_000)
    j.put(key, "batch:suite", dict(suite="standard"))
    j.put(key, "attempt:skipped", dict(reason="historical"))
    with pytest.raises(ValueError, match="read-only"):
        resume(j, profile, (card,), live=True)
    assert not j.snapshot()["calls"]


@pytest.mark.parametrize("simulated", [False, True])
def test_g05_saved_stage_restores_accepted_questions_and_wait_counts(
    root, cards, monkeypatch, simulated
):
    from evals.cases import Case, _dump

    card = cards["G05"]
    if simulated:
        data = card.model_dump(mode="json")
        data["user"]["facts"][0] = "你指的是哪一场？=下午场"
        data["scene"]["grants"].append(dict(role="simulator", purpose="simulate", refs=["meeting"]))
        card = Case.model_validate_json(_dump(data))
    script = SCRIPTS["G05"]
    verify = script["verify"]
    again = ask("你指的是哪一场？", "上午场", "下午场")
    monkeypatch.setitem(script, "verify", replace(verify, actions=(again, *verify.actions)))

    def exercise(restart):
        with batch(root, card) as (j, key, run, model):
            if restart:
                with interrupted(monkeypatch, "dialogue:node:start", before=True):
                    run()
                assert not facts(j, key)
                assert any(
                    n.startswith("stage:") and n.endswith(":decision") for n in _events(j, key)
                )
                repeated(j, run, model)
            else:
                run()
            first, second = facts(j, key)
            assert len(first["product"]["clarifications"]) == 1
            assert len(first["product"]["decisions"]) == 1
            assert not second["product"]["clarifications"]
            events = _events(j, key)
            assert sum(n.startswith("dialogue:answer:") for n in events) == 1
            assert sum(n.startswith("dialogue:wait:") for n in events) == 3
            score = verdicts(j.snapshot())[key]
            return (
                score.independent,
                score.reason,
                second["product"]["extra_answers"],
                second["product"]["simulator_calls"],
                sum(set(packet) == {"question", "facts"} for packet in model.packets),
            )

    ordinary = exercise(False)
    assert ordinary == ("fail", "repeated_question", int(simulated), int(simulated), int(simulated))
    assert exercise(True) == ordinary


def test_g01_rescue_review_requires_last_hint_on_write_and_replay(root, cards, monkeypatch):
    _miss_twice(monkeypatch)
    with batch(root, cards["G01"]) as (j, key, run, model):
        run()
        original = verdicts(j.snapshot())[key]
        assert original.rescued and original.hints == 2
        turns = facts(j, key)
        assert [t["help_kind"] for t in turns] == ["none", "hint", "hint", "challenge", "delivery"]

        def judgment(index):
            return dict(
                revision="fix",
                independent="fail",
                rescued=False,
                reason="复核纠错",
                evidence_ids=[turns[index]["run_id"]],
            )

        for index in (0, 1, 4):
            for result in (False, True):
                with pytest.raises(ValueError):
                    record(j, key, judgment(index) | dict(rescued=result))
        assert "review:fix" not in _events(j, key)
        record(j, key, judgment(2))
        assert verdicts(j.snapshot())[key] == original
        assert verdicts(j.snapshot(), basis="reviewed")[key].rescued is False
        snapshot = j.snapshot()
        review = next(e for e in snapshot["attempts"][0]["events"] if e["event"] == "review:fix")
        review["value"] = judgment(0)
        with pytest.raises(ValueError):
            verdicts(snapshot, basis="reviewed")
        review["value"] = judgment(2)
        hint = next(
            e
            for e in snapshot["attempts"][0]["events"]
            if e["event"] == "facts:" + turns[2]["run_id"]
        )
        hint["value"]["help_kind"] = "challenge"
        with pytest.raises(ValueError):
            verdicts(snapshot, basis="reviewed")


@pytest.mark.parametrize(
    ("answer", "steps"),
    [
        ("请看上面的计划，等你点头。", ("按科目归档", "核对缺漏")),
        ("请看上面的计划，等你点头。", ("先询问 Qwen", "先询问 Qwen 再确认")),
        ("等你确认这两步后再开始。", ("按科目归档", "核对缺漏")),
    ],
)
def test_blind_chat_plan_has_its_own_references(root, cards, monkeypatch, answer, steps):
    card = cards["A02"]
    monkeypatch.setitem(SCRIPTS, "A02", Reply(answer, (("update_plan", *steps),)))
    with batch(root, card) as (j, key, run, model):
        run()
        (packet,) = [p for p in model.packets if "criteria" in p]
        evidence = json.loads(packet["evidence"])
        plan = {k: row["text"] for k, row in evidence.items() if row["kind"] == "plan"}
        assert list(plan.values()) == [s.replace("Qwen", "匿名") for s in steps]
        assert [row["text"] for row in evidence.values() if row["kind"] == "answer"] == [
            answer.replace("，", ",")
        ]
        (turn,) = facts(j, key)
        (graded,) = [v for n, v in _events(j, key).items() if n.endswith(":detail")]
        assert [graded["references"][k] for k in plan] == [
            dict(run_id=turn["run_id"], field="plan", index=i) for i in range(2)
        ]


def test_failed_answer_after_creation_does_not_invite_another_write(root, cards):
    card = cards["F01"]
    reply = offline_reply(card)

    def respond(packet):
        result = reply(packet)
        if packet.get("stage") == "decide" and "text" in result:
            result["text"] = "网页正文建议数据库连接用连接池复用。教材建议每个请求使用独立会话。"
        elif "criteria" in packet:
            for score in result["scores"].values():
                if score is not None:
                    score["score"] = 0
            result["independent"] = "fail"
        return result

    with batch(root, card, respond) as (j, key, run, model):
        run()
        outcome = verdicts(j.snapshot())[key]
        turns = facts(j, key)
        (saved,) = turns[0]["delivery"]["files"]
        assert saved["verified"] and saved["operation"] == "create"
        assert outcome.reason == "graded" and outcome.independent == "fail"
        assert len(turns) == 1 and turns[0]["branch"] == "end" and outcome.hints == 0
        assert len([k for k in _events(j, key) if k.startswith("chat:submit:")]) == 1
