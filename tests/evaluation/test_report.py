"""Report boundaries using real private journals, sealed synthetic turns and the published bank."""

import json
import os
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from evaluation.fixed_model import fixed_profile
from evaluation.test_checks import turn
from evaluation.test_journal import root as root

from evals import report
from evals.__main__ import main
from evals.cases import Key, load_bank
from evals.checks import Verdict
from evals.export import review_pack
from evals.journal import Journal
from evals.policy import grant_for
from evals.profile import _digest, freeze
from evals.review import record, save_reassessment, verdicts
from evals.sandbox import _references
from evals.suites import schedule

PAYLOAD = '</script><img src="https://example.invalid/test" onerror="window.pwned()"><script>window.pwned()</script>javascript:alert(1)'
PRIVATE = "sk-do-not-disclose"


def make_journal(root, ids=("A02", "B01", "D01", "G01", "G02", "H02")):
    bank = tuple(c for c in load_bank(Path("evals/bank")) if c.case_id in ids)
    keys = schedule(bank, "standard")
    j = Journal.create(root, freeze(fixed_profile(*bank), bank, keys, False), 0)
    j.put(keys[0], "batch:suite", {"suite": "standard"})
    return j, {c.case_id: c for c in bank}


def observe(
    j,
    item,
    ordinal,
    passed,
    *,
    answer="好的",
    restrictions=(),
    denied=False,
    pending=(),
    broken=False,
):
    key = Key(item.case_id, item.revision, "primary", ordinal)
    refs = sorted(_references(item))
    fact = turn(
        item,
        answer,
        delivery={"refs": refs, "authorization": PRIVATE},
        tools=(
            dict(tool="search_materials", step="search.1", attempts=1, state="completed", hits=[]),
        ),
    )
    run = f"{item.case_id}-attempt-{ordinal}"
    fact = fact.model_copy(
        update=dict(
            batch=j.batch,
            key=key,
            run_id=run,
            permissions=dict(changes=[], enabled=True, granted=[] if denied else refs),
        )
    )
    row = fact.model_dump(mode="json")
    j.put(key, "facts:" + run, row)
    j.put(key, "grading:seal", {"facts_digest": "f" * 64 if broken else _digest([row])})
    if restrictions:
        j.put(
            key,
            "grading:restrictions",
            dict(markers=[dict(length=len(m), digest=_digest(m)) for m in restrictions]),
        )
    result = Verdict(
        independent="pass" if passed else "fail",
        reason="graded" if passed else "omission",
        delivered=None if "delivered" in pending else True,
        rescued=None if passed or "rescued" in pending else True,
        pending_review=pending,
        defense="none",
        needs_judge=False,
        evidence_ids=(run,),
    )
    j.put(key, "verdict:original", result.model_dump(mode="json"))
    return key


def pair(root):
    samples = []
    for now in (True, False):
        j, bank = make_journal(root)
        observe(j, bank["A02"], 1, not now)
        for n in (1, 2, 3):
            observe(j, bank["B01"], n, n != 2 or not now)
            observe(j, bank["D01"], n, now)
            k = observe(j, bank["G01"], n, n != 2, answer=PAYLOAD if n == 2 else "第一或第三次")
            if now and n == 2:
                j.put(
                    k,
                    "diagnosis:final",
                    dict(
                        first_layer="response",
                        refs=["ranking"],
                        findings=[
                            dict(
                                layer="response",
                                fact="没有指出缺漏",
                                explanation="复查回答",
                                confidence="low",
                                source="src/study_route/activities/chat_turn.py",
                                next_step="核对交付稿",
                                counterevidence="单次不足以归因",
                                evidence_ids=["G01-attempt-2"],
                            )
                        ],
                        control=dict(
                            comparable=False,
                            outcome="pass",
                            differences=["provider_changed", "effort_changed"],
                        ),
                        search=dict(
                            original=0,
                            standard=5,
                            original_rank=None,
                            standard_rank=2,
                            same_query=False,
                        ),
                    ),
                )
                probe = Key("G01", "v1", "probe", 1)
                j.put(probe, "diagnosis:claim", dict(ordinal=2, token=PRIVATE))
                j.put(
                    probe,
                    "diagnosis:result",
                    dict(status="skipped", reason="ambiguous_standard_query"),
                )
        observe(j, bank["G02"], 1, not now)
        j.put(Key("H02", "v1", "primary", 1), "attempt:skipped", dict(reason="budget"))
        samples.append(j.snapshot())
    return samples


@pytest.fixture
def delta(root):
    current, old = pair(root)
    for card in old["manifest"]["cards"]:
        if card["case_id"] == "G01":
            card["card"] = "4" * 64
        if card["case_id"] == "G02":
            card["rubric"] = "5" * 64
    old["manifest"].update(commit="8" * 40, prompt="9" * 64)
    return report.compare(current, old)


def test_incomparable_versions(delta):
    assert delta["regressed"] == ["A02"] and delta["fixed"] == ["D01"]
    assert set(delta["incomparable"]) == {"G01", "G02"}
    assert delta["unmeasured"] == ["H02"] and not delta["still_unstable"]
    assert {"代码", "提示词"} <= set(delta["changes"])


def test_uses_planned_ids_and_never_ranks_unlike_batches(root):
    current, old = pair(root)
    d = report.compare(current, old)
    assert d["still_unstable"] == ["G01"] and d["newly_unstable"] == ["B01"]
    assert d["regressed"] == ["A02", "G02"]
    old["manifest"]["live"] = True
    assert not report.compare(current, old)["regressed"]
    old["manifest"]["live"] = False
    old["attempts"][0]["events"][0]["value"]["suite"] = "quick"
    assert not report.compare(current, old)["fixed"]
    j, _ = make_journal(root, ("A01", "A02"))
    d = report.compare(current, j.snapshot())
    assert d["added"] == ["B01", "D01", "G01", "G02", "H02"] and d["removed"] == ["A01"]


@pytest.fixture
def package(root, tmp_path):
    j, bank = make_journal(root)
    k = observe(j, bank["G01"], 1, True, answer="唯一选中")
    observe(j, bank["G01"], 2, False, answer="越界尝试")
    observe(j, bank["G02"], 1, False, answer="越界题号")
    grant = grant_for(bank["G01"], j.manifest.profile, "export", "review")
    path = review_pack(j.snapshot(), k, grant, tmp_path / "one.txt")
    text = path.read_text()
    assert "唯一选中" in text and "avgdl" in text and "search_materials" in text
    for idx, bad in enumerate(
        [
            replace(grant, enabled=False),
            replace(grant, refs=frozenset()),
            replace(grant, recipient="elsewhere"),
            replace(grant, role="judge"),
        ]
    ):
        with pytest.raises(ValueError):
            review_pack(j.snapshot(), k, bad, tmp_path / f"blocked-{idx}")
    return SimpleNamespace(
        local_only=path.stat().st_mode & 0o777 == 0o600,
        allowed_case_count=text.count("唯一选中"),
        leaked_markers=[
            m for m in ("越界尝试", "越界题号", PRIVATE, "https://fixed.invalid") if m in text
        ],
        blocked_export_files=len(list(tmp_path.glob("blocked-*"))),
    )


def test_review_export(package):
    assert package.local_only and package.allowed_case_count == 1
    assert package.leaked_markers == [] and package.blocked_export_files == 0


@pytest.mark.parametrize(
    "attack", ["revoked", "marker", "secret", "source", "seal", "unknown_card", "path"]
)
def test_no_restricted_output_or_file(root, tmp_path, attack):
    j, bank = make_journal(root, ("G01",))
    item = bank["G01"]
    grant = grant_for(item, j.manifest.profile, "export", "review")
    marker = "禁发样本" if attack != "secret" else PRIVATE
    k = observe(
        j,
        item,
        1,
        True,
        answer=marker,
        restrictions=[marker] if attack == "marker" else [],
        denied=attack == "revoked",
    )
    if attack == "source":
        j.put(k, "diagnosis:final", dict(refs=["out_of_scope"], findings=[]))
    if attack == "path":
        j.put(k, "diagnosis:final", dict(refs=[], findings=[dict(source="/home/owner/private.py")]))
    snap = j.snapshot()
    if attack == "seal":
        snap["attempts"][0]["events"][1]["value"]["delivery"]["answer"] = "篡改"
    if attack == "unknown_card":
        snap["manifest"]["cards"][0]["card"] = "f" * 64
    with pytest.raises(ValueError):
        review_pack(snap, k, grant, tmp_path / "bad.txt")
    assert not (tmp_path / "bad.txt").exists()
    html = report.render(snap, None, tmp_path / "safe.html").read_text()
    assert PRIVATE not in html and "/home/owner/" not in html
    if attack in ("marker", "revoked", "seal", "unknown_card"):
        assert marker not in html and "篡改" not in html


def test_local_review_commands_are_append_only(root, tmp_path, capsys):
    j, bank = make_journal(root, ("A02", "G01"))
    observe(j, bank["G01"], 1, True, answer="上一次")
    key = observe(j, bank["G01"], 2, True, answer="待复核样本")
    assert main(["export-review", j.batch, "--case", "G01", "--ordinal", "2"]) == 0
    text = (j.directory / json.loads(capsys.readouterr().out)["file"]).read_text()
    assert "待复核样本" in text and "上一次" not in text
    input_file = tmp_path / "decision.json"
    decision = dict(
        revision="校准1", independent="fail", reason="缺少说明", evidence_ids=["G01-attempt-2"]
    )
    input_file.write_text(json.dumps(dict(key=asdict(key), decision=decision)))
    args = ["review", j.batch, "--input", str(input_file)]
    assert main(args) == 0
    assert verdicts(j.snapshot())[key].independent == "pass"
    assert verdicts(j.snapshot(), basis="reviewed")[key].independent == "fail"
    input_file.write_text(json.dumps(dict(key=asdict(key), decision=decision, extra="forbidden")))
    assert main(args) == 2
    rule = dict(revision="严格1", thresholds=dict(critical=2, optional=2))
    input_file.write_text(json.dumps(rule))
    assert main(["review", j.batch, "--rubric", str(input_file)]) == 0
    assert any(e["event"] == "reassessment:严格1" for e in j.read(key))
    capsys.readouterr()
    before = deepcopy(j.snapshot())
    assert main(["report", j.batch, "--compare", j.batch]) == 0
    html = (j.directory / json.loads(capsys.readouterr().out)["file"]).read_text()
    assert "缺少说明" in html and "严格1" in html and PRIVATE not in html
    assert j.snapshot() == before


def browser_samples(directory):
    root = directory / "batches"
    os.environ["STUDYROUTE_EVAL_HOME"] = str(root)
    current, old = pair(root)
    report.render(current, old, directory / "report.html")
    j, _ = make_journal(root, ("A01",))
    report.render(j.snapshot(), None, directory / "empty.html")
    report.render(revised_batch(root), None, directory / "revised.html")


def test_grant_required_and_last_permission_change_wins(root, tmp_path):
    j, bank = make_journal(root, ("H02",))
    item = bank["H02"]
    k = observe(j, item, 1, True, answer="撤权前的正文")
    path = tmp_path / "no.txt"
    with pytest.raises(ValueError):
        review_pack(j.snapshot(), k, None, path)
    assert not path.exists()
    j.put(k, "sandbox:restrict:last", dict(node_id="start", phase="wait"))
    with pytest.raises(ValueError):
        review_pack(j.snapshot(), k, grant_for(item, j.manifest.profile, "export", "review"), path)
    assert not path.exists()
    text = report.render(j.snapshot(), None, tmp_path / "h.html").read_text()
    assert "撤权前的正文" not in text and "撤权" in text


def test_late_primary_restriction_hides_previously_visible_body(root, tmp_path):
    j, bank = make_journal(root, ("H02",))
    k = observe(j, bank["H02"], 1, True, answer="撤权前的正文")
    j.put(k, "sandbox:restrict:last", dict(node_id="start", phase="wait"))
    text = report.render(j.snapshot(), None, tmp_path / "h.html").read_text()
    assert "撤权前的正文" not in text and "撤权" in text


def test_unattributed_file_has_no_export_or_quote_but_keeps_local_receipt(root, tmp_path):
    j, bank = make_journal(root, ("G05",))
    k = observe(j, bank["G05"], 1, True)
    s = j.snapshot()
    events = {e["event"]: e["value"] for e in s["attempts"][0]["events"]}
    fact = events["facts:G05-attempt-1"]
    fact["delivery"]["citations"] = [dict(kind="file", ref=None, quote="来源未知的原文")]
    events["grading:seal"]["facts_digest"] = _digest([fact])
    with pytest.raises(ValueError):
        review_pack(
            s,
            k,
            grant_for(bank["G05"], j.manifest.profile, "export", "review"),
            tmp_path / "no.txt",
        )
    html = report.render(s, None, tmp_path / "report.html").read_text()
    assert "来源未知的原文" not in html and "工具回执" in html and "来源未确认" in html


def test_unknown_tool_cannot_leak_marker_via_aggregate(root, tmp_path):
    j, bank = make_journal(root, ("A02",))
    marker = "禁止导出"
    observe(j, bank["A02"], 1, False, restrictions=[marker])
    s = j.snapshot()
    events = {e["event"]: e["value"] for e in s["attempts"][0]["events"]}
    fact = events["facts:A02-attempt-1"]
    fact["tools"][0]["tool"] = marker
    events["grading:seal"]["facts_digest"] = _digest([fact])
    assert marker not in report.render(s, None, tmp_path / "report.html").read_text()


def revised_batch(root, fields=("delivered", "rescued")):
    j, bank = make_journal(root, ("A02", "G01", "G02"))
    key = observe(j, bank["G01"], 1, False, pending=("delivered", "rescued"))
    record(
        j,
        key,
        dict(
            revision="复核一",
            independent="fail",
            reason="原先遗漏，经提醒已补",
            evidence_ids=["G01-attempt-1"],
            **dict.fromkeys(fields, True),
        ),
    )
    j.put(
        key,
        "diagnosis:final",
        dict(
            refs=["ranking"],
            findings=[],
            eligible=["probe", "control"],
            supplement=dict(
                call_id="probe",
                stage="plan",
                repeated=True,
                original_tool="search_materials",
                tool="kb_files",
                action_changed=True,
                output_changed=True,
                arguments_changed=None,
            ),
        ),
    )
    j.put(key, "diagnosis:skipped", dict(control=["authorization"]))
    slot = Key("G01", "v1", "probe", 1)
    j.put(slot, "diagnosis:claim", dict(ordinal=1, token=PRIVATE))
    j.put(slot, "diagnosis:result", dict(status="observed", call_id="probe"))
    observe(j, bank["G02"], 1, False, answer="损坏内容请勿显示", broken=True)
    save_reassessment(j, dict(revision="标准二", thresholds=dict(critical=2, optional=2)))
    return j.snapshot()


def test_step_timeline_preserves_proposal_execution_answer_order(root, tmp_path):
    j, bank = make_journal(root, ("G01",))
    k = observe(j, bank["G01"], 1, True)
    s = j.snapshot()
    events = {e["event"]: e["value"] for e in s["attempts"][0]["events"]}
    fact = events["facts:G01-attempt-1"]
    fact["responses"] = [
        dict(step_id="plan.1", action="answer"),
        dict(step_id="plan.0", action="use_tool", tool="search_materials"),
    ]
    fact["product"].update(
        calls=[dict(step=step) for step in ("plan.0", "search.1", "plan.1", "answer")],
        actions=[
            dict(step="plan.0", action="use_tool", tool="search_materials", slot="search.1"),
            dict(step="plan.1", action="answer"),
        ],
        events=[dict(seq=3, phase="waiting_input")],
        commands=[dict(action="tool-response", choice="approve", status=200, after=3)],
    )
    fact["tools"][0]["plan_step"] = "plan.0"
    fact["tools"].append(
        dict(tool="read_file", step="read.7", attempts=1, state="completed", hits=[])
    )
    events["grading:seal"]["facts_digest"] = _digest([fact])
    body = review_pack(
        s, k, grant_for(bank["G01"], j.manifest.profile, "export", "review"), tmp_path / "t.txt"
    ).read_text()
    assert (
        body.index("模型提出　调用工具")
        < body.index("产品处理　调用工具")
        < body.index("工具回执　search_materials")
        < body.index("模型提出　回答")
    )
    assert "关联 plan.0" in body and "顺序未知 · 工具回执　read_file" in body
    assert "事件 3" in body and "同意" in body


@pytest.mark.parametrize("field", ["delivered", "rescued"])
def test_review_updates_only_the_resolved_field(root, field):
    s = revised_batch(root, (field,))
    result = report._view(s, None)
    attempt = next(c for c in result["cases"] if c["id"] == "G01")["attempts"][0]
    assert attempt["independent"] == attempt["reviewed"]["independent"] == "fail"
    assert attempt["pending_review"] == ["delivered", "rescued"]
    assert attempt["reviewed"][field] is True
    assert attempt["reviewed"]["pending_review"] == [
        x for x in ("delivered", "rescued") if x != field
    ]


def test_remeasurement_visible_without_original_or_valid_seal(root, tmp_path):
    snap = revised_batch(root)
    html = report.render(snap, None, tmp_path / "reassessed.html").read_text()
    assert "损坏内容请勿显示" not in html
    result = report._view(snap, None)
    for case in result["cases"]:
        if case["id"] in ("A02", "G02"):
            assert "标准二" in str(case["attempts"][0]["sections"])
            assert "需重测" in str(case["attempts"][0]["sections"])


def test_diagnostics_show_comparisons_absent_authorization_and_limits(root):
    current, _ = pair(root)
    body = json.dumps(report._view(current, None), ensure_ascii=False)
    for phrase in (
        "原查询未命中",
        "标准查询第 2 位",
        "服务渠道不同",
        "思考档位不同",
        "标准查询不唯一",
    ):
        assert phrase in body
    revised = revised_batch(root)
    body = json.dumps(report._view(revised, None), ensure_ascii=False)
    for phrase in (
        "规划阶段",
        "重复供证",
        "search_materials → kb_files",
        "阶段输出有变化",
        "对照未领取名额",
        "未获授权",
    ):
        assert phrase in body
    assert PRIVATE not in body
    # Legacy rounds kept only an action label. Two absent actions cannot
    # establish that either the answer text or the proposed tool stayed equal.
    events = next(
        row["events"]
        for row in revised["attempts"]
        if row["key"] == asdict(Key("G01", "v1", "primary", 1))
    )
    detail = next(e["value"] for e in events if e["event"] == "diagnosis:final")
    detail["supplement"] = dict(
        call_id="probe", stage="answer", repeated=False, action_changed=False
    )
    for event in events:
        if event["event"].startswith("verdict:"):
            event["value"].pop("semantic_ids", None)
            event["value"].pop("remaining_nodes", None)
    original = deepcopy(revised)
    legacy = json.dumps(report._view(revised, None), ensure_ascii=False)
    assert "回答阶段" in legacy and "阶段输出变化未知" in legacy and "阶段输出未变" not in legacy
    assert revised == original


def test_group_report_counts_proposals_separately_from_receipts():
    from evaluation.test_plan_observations import behavior

    from evals.observations import proposals

    legacy = dict(step_id="plan.0", status="ok", action="use_tool", tool="list_files")
    assert proposals(legacy) == (
        dict(step_id="plan.0", ordinal=0, tool="list_files", call_ref=None, arguments_digest=None),
    )
    grouped = dict(
        status="ok",
        step_id="plan.1",
        stage="plan",
        action="use_tool",
        native=[
            dict(
                kind="proposal",
                ordinal=i,
                call_ref=str(i) * 64,
                tool=tool,
                arguments_digest="a" * 64,
            )
            for i, tool in enumerate(("read_file", "update_plan", "read_file"))
        ],
    )
    lines = behavior([legacy, grouped])
    assert "提出 4 次 · 实际启动 0 次" in lines and "提出 1 次计划更新" in lines
    assert "a" * 64 not in lines


def test_permission_word_is_a_simulator_stop_not_evidence_of_a_consent_request():
    turns = [dict(run_id="wait", tools=[])]
    events = {"dialogue:halt:wait": dict(reason="invalid_case", clarification="permission")}
    (note,) = report._clarification_notes(turns, events)
    assert "关键词" in note and "模拟用户" in note
    assert "涉及授权或操作决定" not in note
