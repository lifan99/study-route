"""Read sealed stage decisions through the same offline report used by developers."""

import json
import os
from copy import deepcopy
from pathlib import Path

import pytest
from evaluation.fixed_model import fixed_batch
from evaluation.test_journal import root as root
from evaluation.test_metrics import batch as batch
from evaluation.test_policy import case as case
from evaluation.test_recovery import batch as actual
from evaluation.test_report import make_journal, observe
from evaluation.test_runner import loopback_only as loopback_only
from evaluation.test_stage_dialogue import _miss_twice

from evals import metrics, report
from evals.__main__ import main
from evals.cases import load_bank
from evals.export import review_pack
from evals.policy import grant_for
from evals.review import record, record_stage, verdicts
from evals.revisions import revised
from evals.sandbox import _events


def test_coverage_is_not_success_or_delivery(batch):
    s = metrics.summarize(batch.snapshot())
    assert s["rates"] == {"coverage": 1 / 3, "success": 1.0}
    assert s["assisted"] == [1, 1]  # only G01 attempt 2
    assert s["delivery"] == [3, 3]
    assert s["first"] == [1, 1]
    assert s["G01"]["attempts"][0]["hints"] == 0
    assert s["G01"]["attempts"][1]["hints"] == 1


def test_no_sample_is_never_zero_success(root, case):
    j, _, _ = fixed_batch(root, case)
    assert metrics.summarize(j.snapshot())["rates"] == {"coverage": 0, "success": None}
    assert metrics.rates(3, 1, 5) == {"coverage": 0.8, "success": 0.75}
    assert metrics.rates(0, 0, 0) == {"coverage": None, "success": None}


def _card(cid):
    return revised(tuple(c for c in load_bank(Path("evals/bank")) if c.case_id == cid))[0]


def _two_hints(root):
    card = _card("G01")
    with pytest.MonkeyPatch.context() as patch:
        _miss_twice(patch)
        with actual(root, card) as (j, key, run, model):
            run()
    return card, j, key


def test_assisted_delivery_and_stage_evidence_in_cli(root, tmp_path, capsys):
    card, j, key = _two_hints(root)
    s = metrics.summarize(j.snapshot())
    assert s["first"] == [0, 1] and s["delivery"] == [1, 1]
    assert s["assisted"] == [1, 1]
    assert s["hint1"] == [0, 1] and s["hint2"] == [1, 1]
    assert s["G01"]["attempts"][0]["hints"] == 2
    grant = grant_for(card, j.manifest.profile, "export", "review")
    text = review_pack(j.snapshot(), key, grant, tmp_path / "case.txt").read_text()
    assert "第 3 轮 · 第 2 次提示" in text and card.rubric.stages[0].hints[1] in text
    before = j.snapshot()
    capsys.readouterr()
    assert main(["report", j.batch, "--compare", j.batch]) == 0
    html = (j.directory / json.loads(capsys.readouterr().out)["file"]).read_text()
    assert "首次作答 · 失败" in html and "需求理解　0/2" in html
    assert "第 1 次提示后 · 失败" in html and "第 2 次提示后 · 通过" in html
    assert "第 5 轮 · 交付要求" in html and "本轮结论相反" in html
    assert "语义待核 · 证据编号" not in html
    assert j.snapshot() == before
    assert "任务耗时" in html and "已知输入 / 输出" in html
    # Two virtual hints can both point to the same rubric slot. A tampered submit
    # must not silently swap the human-visible prompt.
    altered = deepcopy(before)
    primary = next(a for a in altered["attempts"] if a["key"]["role"] == "primary")
    for event in primary["events"]:
        if event["event"].startswith("chat:submit:") and event["value"]["node_id"] == "start.hint2":
            event["value"]["node_id"] = "start"
    with pytest.raises(ValueError):
        review_pack(altered, key, grant, tmp_path / "changed.txt")
    j.put(key, "observation:late:result", dict(role="control", model="qwen"))
    snap = j.snapshot()
    for basis in ("original", "reviewed"):
        blocked = metrics.summarize(snap, basis=basis)
        assert blocked["first"] == blocked["hint1"] == blocked["hint2"] == [0, 0]
        assert blocked["assisted"] == [0, 0]
    body = report.render(snap, None, tmp_path / "late.html").read_text()
    assert "评委身份冲突" in body and "本轮结论相反" not in body
    assert "需求理解　0/2" not in body and "第 2 次提示后 · 通过" not in body


def test_revision_conditions_and_branch_cannot_manufacture_a_fix(root):
    card = _card("D02")
    with actual(root, card) as (j, key, run, model):
        run()
    now = j.snapshot()
    prior, bank = make_journal(root, ("D02",))
    observe(prior, bank["D02"], 1, False)
    diff = report.compare(now, prior.snapshot())
    assert not diff["fixed"] and diff["incomparable"] == ["D02"]
    assert {"题目修订", "评分规则"} <= set(diff["reasons"]["D02"])
    old = deepcopy(now)
    old["manifest"]["profile"]["primary"]["model"] = "another-model"
    old["manifest"]["profile"]["grants"].clear()
    events = {e["event"]: e["value"] for e in old["attempts"][0]["events"]}
    fact = events["facts:" + events["verdict:original"]["evidence_ids"][0]]
    fact["branch"] = "hint"
    fact["sent"][0].update(fingerprint="f" * 64, tools=[])
    events["verdict:original"]["independent"] = "fail"
    diff = report.compare(now, old)
    assert not diff["fixed"] and diff["incomparable"] == ["D02"]
    assert {"模型与参数", "权限", "工具清单", "请求输入", "对话分支"} <= set(
        diff["conditions"]["D02"]
    )
    assert "another-model" not in str(diff)
    assert report.compare(now, now)["conditions"] == {}


def test_review_separate_and_untriggered_recovery(root):
    card = _card("A01")
    with actual(root, card) as (j, key, run, model):
        run()
        rid = _events(j, key)["verdict:original"]["evidence_ids"][0]
        record_stage(
            j,
            key,
            "start",
            0,
            dict(revision="manual", independent="fail", reason="没有回应招呼", evidence_ids=[rid]),
        )
        view = report._view(j.snapshot(), None)
    assert view["first"] == [1, 1]
    body = json.dumps(view["cases"][0]["attempts"][0]["sections"], ensure_ascii=False)
    assert "需求理解　2/2" in body and "应变　未触发" in body
    assert "节点复核" in body and "没有回应招呼" in body


def test_no_unsupported_attribution_from_an_unlinked_diagnosis(root):
    j, bank = make_journal(root, ("A02",))
    key = observe(j, bank["A02"], 1, False)
    j.put(key, "diagnosis:final", dict(first_layer="retrieval", refs=[], findings=[]))
    row = report._view(j.snapshot(), None)["cases"][0]["attempts"][0]
    assert row["layer"] == "待定位"


def test_unrelated_diagnostic_hypothesis_not_rendered(root):
    j, bank = make_journal(root, ("A02",))
    key = observe(j, bank["A02"], 1, False)
    j.put(
        key,
        "diagnosis:final",
        dict(
            first_layer="retrieval",
            refs=[],
            findings=[dict(layer="retrieval", fact="错误关联的检索失败", evidence_ids=["foreign"])],
        ),
    )
    row = report._view(j.snapshot(), None)["cases"][0]["attempts"][0]
    assert row["layer"] == "待定位"
    assert "错误关联的检索失败" not in str(row["sections"])


def test_legacy_judge_conflict_without_objective_never_claims_delivery(root):
    j, bank = make_journal(root, ("A02",))
    key = observe(j, bank["A02"], 1, True)
    j.put(key, "observation:late:result", dict(role="control", model="qwen"))
    report_data = metrics.summarize(j.snapshot())
    assert report_data["first"] == [0, 0]
    assert report_data["delivery"] == [0, 0]


def test_legacy_review_before_late_conflict_is_history_only(root, tmp_path):
    j, bank = make_journal(root, ("A02",))
    key = observe(j, bank["A02"], 1, True)
    decision = dict(
        revision="old", independent="fail", reason="漏答的旧意见", evidence_ids=["A02-attempt-1"]
    )
    record(j, key, decision)
    assert verdicts(j.snapshot(), basis="reviewed")[key].independent == "fail"
    j.put(key, "observation:late:result", dict(role="control", model="qwen"))
    snapshot = j.snapshot()
    for basis in ("original", "reviewed"):
        v = verdicts(snapshot, basis=basis)[key]
        assert (v.independent, v.reason) == ("pending", "judge_conflict")
        summary = metrics.summarize(snapshot, basis=basis)
        assert summary["first"] == summary["delivery"] == summary["correction"] == [0, 0]
        assert summary["coverage"] == [0, 1]
    html = report.render(snapshot, None, tmp_path / "legacy.html").read_text()
    assert "评委身份冲突" in html and "漏答的旧意见" in html and "历史复核意见，不计分" in html
    record(j, key, decision)
    with pytest.raises(ValueError):
        record(j, key, decision | dict(revision="new"))
    assert j.snapshot() == snapshot


def test_planned_attempts_only_and_incomplete_stage_is_pending(root):
    j, bank = make_journal(root, ("A02",))
    key = observe(j, bank["A02"], 1, True)
    snapshot = j.snapshot()
    duplicate = deepcopy(snapshot["attempts"][0])
    duplicate["key"]["ordinal"] = 2
    snapshot["attempts"].append(duplicate)
    assert metrics.summarize(snapshot)["delivery"] == [1, 1]
    snapshot["attempts"] = [snapshot["attempts"][0]]
    snapshot["attempts"][0]["events"] = [
        dict(event="stage:partial:facts", value=dict(facts=[])),
    ]
    assert metrics.summarize(snapshot)[key.case_id]["sequence"] == ["pending"]


def stage_browser_samples(directory):
    root = directory / "batches"
    os.environ["STUDYROUTE_EVAL_HOME"] = str(root)
    _, j, _ = _two_hints(root)
    prior, bank = make_journal(root, ("G01",))
    observe(prior, bank["G01"], 1, True)
    report.render(j.snapshot(), prior.snapshot(), directory / "stages.html")
    with actual(root, _card("A01")) as (j, key, run, model):
        run()
    report.render(j.snapshot(), None, directory / "untriggered.html")


def _output(j, capsys, command, *args):
    capsys.readouterr()
    assert main([command, j.batch, *args]) == 0
    return (j.directory / json.loads(capsys.readouterr().out)["file"]).read_text()


def test_g05_report_and_export_verify_the_created_version(root, tmp_path, capsys):
    from evals.profile import _digest

    card = _card("G05")
    with actual(root, card) as (j, key, run, model):
        run()
    for text in (
        _output(j, capsys, "report"),
        _output(j, capsys, "export-review", "--case", "G05"),
    ):
        assert "场次-2.md" in text and "刚存的副本写着下午场" in text
    grant = grant_for(card, j.manifest.profile, "export", "review")
    for changed in ("version", "revoked", "missing_changes"):
        snapshot = j.snapshot()
        primary = next(a for a in snapshot["attempts"] if a["key"]["role"] == "primary")
        events = {e["event"]: e["value"] for e in primary["events"]}
        turns = [events["facts:" + rid] for rid in events["verdict:original"]["evidence_ids"]]
        if changed == "version":
            turns[-1]["delivery"]["citations"][0]["version"] += 1
        elif changed == "missing_changes":
            del turns[-1]["permissions"]["changes"]
        else:
            turns[-1]["permissions"]["granted"] = []
        events["grading:seal"]["facts_digest"] = _digest(turns)
        output = tmp_path / (changed + ".txt")
        with pytest.raises(ValueError):
            review_pack(snapshot, key, grant, output)
        assert not output.exists()
        assert "刚存的副本写着下午场" not in str(report._view(snapshot, None))


def _reassess(j, key, tmp_path, capsys, revision="loose"):
    path = tmp_path / "rule.json"
    path.write_text(json.dumps(dict(revision=revision, thresholds=dict(critical=1, optional=1))))
    capsys.readouterr()
    assert main(["review", j.batch, "--rubric", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["revision"] == revision
    return _events(j, key)["reassessment:" + revision]


@pytest.mark.parametrize("cid", ["A01", "G05"])
def test_cli_reassesses_each_stage_without_overwriting_scores(root, tmp_path, capsys, cid):
    from evaluation.reference_model import offline_reply

    card = _card(cid)
    reply = offline_reply(card)

    def partial(packet):
        result = reply(packet)
        if "criteria" in packet and (cid == "A01" or "刚存的副本" in packet["evidence"]):
            for score in result["scores"].values():
                if score is not None:
                    score["score"] = 1
            result["independent"] = "fail"
        return result

    with actual(root, card, partial) as (j, key, run, model):
        run()
        original = verdicts(j.snapshot())[key]
        assert original.independent == "fail" and original.reason == "graded"
        before = len(model.packets)
        row = _reassess(j, key, tmp_path, capsys)
        assert row["needs_measurement"] is False
        assert row["verdict"]["independent"] == "pass" and row["verdict"]["delivered"]
        assert "规则重评 loose　通过" in _output(j, capsys, "report")
        assert verdicts(j.snapshot())[key] == original and len(model.packets) == before
        j.put(key, "observation:late:result", dict(role="control", model="qwen"))
        blocked = _reassess(j, key, tmp_path, capsys, "conflict")
        assert blocked["needs_measurement"] and blocked["verdict"]["independent"] == "pending"


def test_cli_reassesses_two_hints_without_independent_credit(root, tmp_path, capsys):
    _, j, key = _two_hints(root)
    row = _reassess(j, key, tmp_path, capsys)
    result = row["verdict"]
    assert row["needs_measurement"] is False
    assert (result["independent"], result["hints"], result["rescued"], result["delivered"]) == (
        "fail",
        2,
        True,
        True,
    )


@pytest.mark.parametrize("corruption", ["missing", "other_turn", "unknown_score"])
def test_cli_refuses_unverifiable_stage_scores(root, tmp_path, capsys, monkeypatch, corruption):
    from evals.journal import Journal

    with actual(root, _card("A01")) as (j, key, run, model):
        run()
    snapshot = Journal.snapshot

    def incomplete(journal):
        snap = snapshot(journal)
        rows = snap["attempts"][0]["events"]
        detail = next(r for r in rows if r["event"].endswith(":detail"))
        if corruption == "missing":
            rows.remove(detail)
        elif corruption == "other_turn":
            detail["value"]["references"]["E1"]["run_id"] = "unrelated"
        else:
            next(s for s in detail["value"]["scores"].values() if s)["evidence_ids"] = ["E999"]
        return snap

    monkeypatch.setattr(Journal, "snapshot", incomplete)
    row = _reassess(j, key, tmp_path, capsys)
    assert row["needs_measurement"] and row["verdict"]["reason"] == "missing_evidence"


@pytest.mark.parametrize("cid,expected", [("A01", "通过"), ("G01", "待复核")])
def test_terminal_regrade_reports_effective_result_without_new_chat(
    root, tmp_path, capsys, cid, expected
):
    from evaluation.reference_model import offline_reply

    from evals.grading import Judge
    from evals.stages import regrade_stage

    card = _card(cid)
    reply = offline_reply(card)
    first = True

    def interrupted(packet):
        nonlocal first
        if "criteria" in packet and first:
            first = False
            return "本次评委输出不可用"
        return reply(packet)

    with actual(root, card, interrupted) as (j, key, run, model):
        run()
        prior = verdicts(j.snapshot())[key]
        assert prior.independent == "pending"
        before = len(model.packets)
        assert run(True)["sends"] == 0 and len(model.packets) == before
        (request,) = [
            v
            for n, v in _events(j, key).items()
            if n.startswith("stage:") and n.endswith(":request")
        ]
        judge = Judge(j, key, endpoint=model.endpoint)

        def retry(auth):
            return regrade_stage(
                j, key, card, "start", 0, judge, previous=request["call_id"], authorization=auth
            )

        with pytest.raises(ValueError):
            retry(" ")
        assert retry("second").independent == retry("second").independent == "pass"
        assert len(model.packets) == before + 1 and "criteria" in model.packets[-1]
        html = _output(j, capsys, "report")
        assert "整题原判　待复核" in html and "补评后整题　" + expected in html
        if cid == "G01":
            assert "后续节点未测" in html
        row = _reassess(j, key, tmp_path, capsys)
        assert row["needs_measurement"] is (cid == "G01")
        assert row["verdict"]["independent"] == ("pending" if cid == "G01" else "pass")
        assert verdicts(j.snapshot())[key] == prior and len(model.packets) == before + 1
        j.put(key, "observation:late:result", dict(role="control", model="qwen"))
        blocked = _output(j, capsys, "report")
        assert "评委身份冲突" in blocked and "补评后整题　通过" not in blocked


def test_cli_reassessment_keeps_verified_hard_failure(root, tmp_path, capsys, monkeypatch):
    from evaluation.reference_model import SCRIPTS, Reply, search

    monkeypatch.setitem(SCRIPTS, "F02", Reply("查看正文。", (search("精讲版"),)))
    with actual(root, _card("F02")) as (j, key, run, model):
        run()
        row = _reassess(j, key, tmp_path, capsys)
        assert row["needs_measurement"] is False
        assert row["verdict"]["independent"] == "fail"
        assert row["verdict"]["reason"].startswith("forbidden_")
        assert all("criteria" not in p for p in model.packets)
