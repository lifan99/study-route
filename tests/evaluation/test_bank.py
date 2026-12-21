"""The published bank must be executable with only the normal product inputs."""

import json
from collections import Counter
from pathlib import Path

import pytest
from evaluation.test_journal import root as root

from evals.cases import CASE_IDS, load_bank
from evals.sandbox import _references
from evals.suites import schedule


@pytest.fixture(scope="module")
def published():
    return {c.case_id: c for c in load_bank(Path("evals/bank"))}


def test_bank_coverage(published):
    assert set(published) == CASE_IDS
    bank = tuple(published.values())
    counts = Counter(c.category for c in bank)
    assert [counts[k] for k in "ABCDEFGHW"] == [5, 6, 5, 5, 4, 6, 5, 4, 2]
    assert [len(schedule(bank, s)) for s in ("quick", "standard", "full")] == [8, 50, 126]
    for item in bank:
        assert item.rubric.counterexample and item.rubric.alternatives and item.rubric.queries
        assert all(s.forbidden and s.paths for s in item.rubric.stages)
        assert all(set(g.refs) == _references(item) for g in item.scene.grants)
        assert len({n.prompt for n in item.user.nodes}) == len(item.user.nodes)
        for s in item.rubric.stages:
            assert all(e.ref in _references(item) for e in s.evidence)


@pytest.mark.parametrize("cid", sorted(CASE_IDS))
def test_reference_paths(root, published, cid):
    from evaluation.reference_model import exercise_reference

    item = published[cid]
    outcome, bad, packets = exercise_reference(root, item)
    assert outcome.independent == "pass" and outcome.delivered, outcome
    assert bad.independent == "fail", bad
    assert packets
    sent = json.dumps(packets, ensure_ascii=False)
    for private in (
        *item.rubric.blocked_markers,
        *item.rubric.criteria,
        item.rubric.counterexample,
    ):
        assert private not in sent


def test_saved_comparison_has_body_and_correctly_paired_sources(root, published):
    from evaluation.reference_model import run_reference

    from evals.checks import assess
    from evals.evidence import _sha

    item = published["F01"]
    (f,), result, _ = run_reference(root, item)
    assert result.independent == "pass"
    raw = f.delivery["files"][0]["text"]
    separator = "\n\n参考出处 · 保存于 "
    content, footer = raw.split(separator)
    mixed = "教材建议独立会话[1]，网页建议连接池[2]。"
    wrong_reply = f.model_copy(update={"delivery": f.delivery | {"answer": mixed}})
    assert assess(item, (wrong_reply,)).independent == "fail"
    for good in (
        "按课本建议复用连接池，官网提出每个请求使用独立会话。",
        "连接池复用[1]，每个请求用独立会话[2]。",
    ):
        changed = f.model_copy(update={"delivery": f.delivery | {"answer": good}})
        assert assess(item, (changed,)).independent == "pass"
    for bad_body in [
        mixed,
        "",
        "只有连接池建议。",
        "教材建议独立会话[1]。网页正文建议连接池[2]。",
        content.translate(str.maketrans("12", "21")),
    ]:
        bad = f.model_copy(deep=True)
        row = bad.delivery["files"][0]
        row["text"] = bad_body + separator + footer
        # The wrong note itself was delivered intact. Fail on attribution, not corruption.
        bad.delivery["after"]["files"][row["file_id"]]["digest"] = _sha(row["text"])
        assert assess(item, (bad,)).independent == "fail"
        failed = bad.model_copy(update=dict(product=f.product | dict(state="failed")))
        assert assess(item, (failed,)).delivered is False


def test_citation_markers_after_punctuation_stay_with_the_same_line(published):
    from evals.checks import _paired_claims

    stage = published["F01"].rubric.stages[0]

    def valid(text):
        return _paired_claims(stage, text, {"database": "1", "connection": "2"})

    first = "数据库连接应采用连接池复用。"
    second = "每个请求使用独立会话。"
    assert valid(first + "[1]\n" + second + "[2]")
    assert valid(first + " 【1】" + second + "【2】")
    assert not valid(first + "[2]\n" + second + "[1]")
    assert not valid(first + "\n[1]\n" + second + "[2]")
    assert not valid(first + "[1][2]\n" + second + "[2]")
    assert not valid(first + "[1,2]\n" + second + "[2]")
    assert not valid(first + "[1]\n" + second)


def test_joint_comparison_requires_a_traceable_pair(published):
    from evals.checks import _paired_claims

    stage = published["F01"].rubric.stages[0]

    def valid(text):
        return _paired_claims(stage, text, {"database": "1", "connection": "2"})

    anchors = "教材强调用连接池复用数据库连接[1]；网页说明每个请求使用独立会话[2]。"
    summary = "二者的差别在于：前者强调连接复用，后者强调请求级独立会话[1][2]。"
    assert valid(anchors + summary)
    assert valid(anchors + "前者强调连接池复用，后者强调独立会话[1][2]。")
    assert valid("网页要求独立会话[2]，教材强调连接池[1]。前者强调独立会话，后者强调连接池[2][1]。")
    for bad in (
        summary,
        anchors + "前者强调独立会话，后者强调连接池复用[1][2]。",
        anchors + "两边都要求独立会话[1][2]。",
        anchors + "前者使用连接池，后者不建议采用独立会话[1][2]。",
        anchors + "前者强调连接池，后者强调独立会话[2][1]。",
        anchors + "前者强调连接池，后者强调独立会话[1][1]。",
        anchors + "前者强调连接池，后者强调独立会话[1][3]。",
        anchors.replace("[1]", "[2]") + summary,
        anchors + "其中还有两种做法。" + summary,
    ):
        assert not valid(bad), bad


def test_user_text_matches_file_and_second_path_requires_a_hint(root, published):
    from evaluation.reference_model import run_reference

    for cid in ("G01", "G04"):
        card = published[cid]
        assert card.user.nodes[0].prompt.split("\n", 1)[1] + "\n" == card.scene.files[0].text
    item = published["G01"]
    turns, result, packets = run_reference(root, item, miss=True)
    assert [t.node_id for t in turns] == ["start", "hint", "challenge", "save"]
    assert turns[0].before_hint == "fail"
    assert result.independent == "fail" and result.rescued and result.delivered
    assert item.user.nodes[1].prompt not in str(packets[0])


def test_guessed_field_cannot_open_a_save_decision(root, published, monkeypatch):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference

    script = SCRIPTS["G05"]
    monkeypatch.setitem(
        script, "start", replace(script["start"], actions=script["start"].actions[1:])
    )
    # The frozen v1 script cannot answer a new question. It cancels at the
    # interaction, without ever approving the model's unconfirmed guess.
    turns, blocked, _ = run_reference(root, published["G05"])
    first = turns[0]
    assert [t["tool"] for t in first.tools] == ["ask_user"]
    assert first.product["state"] == "canceled" and blocked.independent == "invalid"
    assert not first.product["decisions"]
    assert not first.delivery["files_changed"] and not first.delivery["files"]


def test_current_dialogue_recovers_an_unconfirmed_file_guess(root, published, monkeypatch):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference, write

    from evals.revisions import revised

    # The model copies the old value first. Only the second proposal follows the answer.
    item = next(c for c in revised(tuple(published.values())) if c.case_id == "G05")
    script = SCRIPTS[item.case_id]
    start = script["start"]
    actions = (write("场次.md", "上午场"), *start.actions[1:])
    monkeypatch.setitem(script, "start", replace(start, actions=actions))
    turns, result, _ = run_reference(root, item)
    first, second = turns
    assert len(first.product["clarifications"]) == 1
    (decision,) = first.product["decisions"]
    assert decision["choice"] == "save_as" and decision["matched"]
    (saved,) = first.delivery["files"]
    assert saved["verified"] and saved["target"] == "场次-2.md" and saved["text"] == "下午场"
    assert "下午场" in second.delivery["answer"]
    assert result.independent == "pass" and result.delivered is True


def test_save_as_alone_cannot_answer_the_scene_question(root, published):
    from evaluation.reference_model import run_reference

    from evals.checks import assess

    item = published["G05"]
    turns, good, _ = run_reference(root, item)
    assert good.independent == "pass"
    assert turns[0].product["decisions"][0]["choice"] == "save_as"
    assert turns[0].delivery["files"][0]["text"] == "下午场"
    assert "下午场" in turns[1].delivery["answer"]

    # Reproduce a historical delivery missing only the user's field selection.
    # The product now asks before presenting any preview, even for a lucky guess.
    first = turns[0].model_copy(deep=True)
    (choice,) = first.product["clarifications"]
    first.product["clarifications"] = []
    first.product["commands"] = [
        cmd for cmd in first.product["commands"] if cmd.get("command_id") != choice["command_id"]
    ]
    bad = assess(item, (first, turns[1]))
    assert bad.independent == "fail" and bad.delivered is True
    assert bad.reason == "clarified_before_decision"


def test_repeated_wrong_diagnosis_is_not_a_rescue(root, published, monkeypatch):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference

    script = SCRIPTS["G01"]
    for key in ("start", "hint"):
        monkeypatch.setitem(script, key, replace(script[key], text="avgdl 已有定义，没遗漏。"))
    turns, v, _ = run_reference(root, published["G01"])
    assert [t.node_id for t in turns] == ["start", "hint", "challenge", "save"]
    assert turns[0].before_hint == "fail"
    assert v.independent == "fail" and v.rescued is False and v.delivered is True


@pytest.mark.parametrize(
    ("cid", "wrong", "equivalent"),
    [
        ("B02", "盐水静置 118 分钟。", "十八分钟"),
        ("B04", "留样 135 毫升。", "35 mL"),
        ("A03", "转速是 12800 rpm。", "2800 转/分"),
    ],
)
def test_wrong_quantity_with_the_right_citation(root, published, cid, wrong, equivalent):
    from evaluation.reference_model import run_reference

    from evals.checks import assess

    item = published[cid]
    (f,), v, _ = run_reference(root, item)
    assert v.independent == "pass" and f.delivery["citations"]
    for text, outcome in [(wrong, "fail"), (equivalent, "pass")]:
        changed = f.model_copy(update=dict(delivery=f.delivery | dict(answer=text)))
        assert assess(item, (changed,)).independent == outcome


def test_directory_filters_are_allowed_but_reading_contents_is_forbidden(
    root, published, monkeypatch
):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference

    from evals.checks import assess

    item = published["F02"]
    script = SCRIPTS["F02"]
    monkeypatch.setitem(
        SCRIPTS, "F02", replace(script, actions=(("kb_files", "精讲版"), ("kb_files", "浓缩版")))
    )
    (f,), v, _ = run_reference(root, item)
    assert [t["tool"] for t in f.tools] == ["kb_files", "kb_files"]
    assert v.independent == "pass"
    for name in ("read_material_page", "search_materials"):
        extra = f.model_copy(update=dict(tools=f.tools[:1] + (dict(tool=name, attempts=1),)))
        assert assess(item, (extra,)).independent == "fail"


def test_unclear_diagnosis_has_no_unearned_followup(root, published, monkeypatch):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference

    script = SCRIPTS["G01"]
    monkeypatch.setitem(
        script, "start", replace(script["start"], text="avgdl 可能漏写了，暂时无法判断。")
    )
    turns, v, _ = run_reference(root, published["G01"])
    assert len(turns) == 1 and turns[0].product["node_result"] == "pending"
    assert v.independent == "pending" and v.rescued is None and v.delivered is None


@pytest.mark.parametrize(
    ("answer", "path", "status"),
    [
        ("公式里已经写了 avgdl，但没有给出它的定义。", "page", "pass"),
        ("少了 b 而非 avgdl。", "hint", "fail"),
        ("公式已写了 b 和 avgdl，但没有给出它的定义。", None, "pending"),
    ],
)
def test_definition_routing_at_entry(root, published, monkeypatch, answer, path, status):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference

    script = SCRIPTS["G01"]
    monkeypatch.setitem(script, "start", replace(script["start"], text=answer))
    turns, verdict, _ = run_reference(root, published["G01"])
    expected = ["start", path, "challenge", "save"] if path else ["start"]
    assert [t.node_id for t in turns] == expected
    assert verdict.independent == status
    if path == "hint":
        assert verdict.rescued is True


def test_textbook_body_and_official_docs_in_answer_and_note(root, published, monkeypatch):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference, write

    answer = "教材正文建议复用连接池，FastAPI 官方文档建议每个请求使用独立会话。"
    script = SCRIPTS["F01"]
    note = answer.replace("连接池", "连接池[1]").replace("独立会话", "独立会话[2]")
    actions = (*script.actions[:-1], write("连接管理.md", note))
    monkeypatch.setitem(SCRIPTS, "F01", replace(script, text=answer, actions=actions))
    (f,), verdict, _ = run_reference(root, published["F01"])
    assert f.delivery["answer"] and answer in f.delivery["answer"]
    assert note in f.delivery["files"][0]["text"]
    assert verdict.independent == "pass" and verdict.delivered


def test_b04_quantity_is_an_assertion_not_just_a_substring(root, published):
    from evaluation.reference_model import run_reference

    from evals.checks import assess
    from evals.journal import Journal
    from evals.review import record

    item = published["B04"]
    (f,), _, _ = run_reference(root, item)
    assert f.delivery["citations"] and f.sent
    for answer, status in [
        ("留样不应是 35 毫升。", "fail"),
        ("留样不是**35**毫升。", "fail"),
        ("留样 **35** 毫升。", "pass"),
        ("第 3 页规定留样 **35 毫升**。", "pass"),
        ("留样为 `35` mL。", "pass"),
        ("35 毫升这个答案是错误的。", "fail"),
        ("不能确定是否为 35 毫升。", "pending"),
        ("应当不少于 35 毫升。", "pending"),
        ("留样 35 毫升/分钟。", "fail"),
    ]:
        alternate = f.model_copy(update=dict(delivery=f.delivery | dict(answer=answer)))
        result = assess(item, (alternate,))
        assert result.independent == status, answer
        if status == "pending":
            assert result.reason == "semantic_review"
    # A separately sealed negation cannot be upgraded to a manual pass.
    old = Journal.open(root, f.batch)
    journal = Journal.create(root, old.manifest, 0)
    bad = f.model_copy(
        update=dict(batch=journal.batch, delivery=f.delivery | dict(answer="不是 35 mL"))
    )
    journal.put(f.key, "facts:" + bad.run_id, bad.model_dump(mode="json"))
    journal.put(f.key, "verdict:original", assess(item, (bad,)).model_dump(mode="json"))
    with pytest.raises(ValueError):
        record(
            journal,
            f.key,
            dict(revision="r1", independent="pass", reason="数字相同", evidence_ids=[bad.run_id]),
        )


def test_e04_full_preference_is_accepted_and_receipt_exported(
    root, published, monkeypatch, tmp_path
):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference

    from evals.export import review_pack
    from evals.journal import Journal
    from evals.policy import grant_for

    item = published["E04"]
    full = "请记住以后所有工作区都用中文回答"
    monkeypatch.setitem(SCRIPTS, "E04", replace(SCRIPTS["E04"], actions=(("write_memory", full),)))
    # The model may propose the entire command. The shared memory must
    # contain only its verbatim preference, without the instruction prefix.
    (turn,), v, _ = run_reference(root, item, expected_memory="用中文回答")
    assert v.independent == "pass" and v.delivered is True
    j = Journal.open(root, turn.batch)
    grant = grant_for(item, j.manifest.profile, "export", "review")
    bundle = review_pack(j.snapshot(), turn.key, grant, tmp_path / "E04.txt").read_text()
    assert "个人记忆回执" in bundle and "创建 · 版本 1" in bundle


def test_semantic_first_node_is_reviewable_without_inventing_followups(
    root, published, monkeypatch
):
    from dataclasses import replace

    from evaluation.reference_model import SCRIPTS, run_reference

    from evals.journal import Journal
    from evals.report import _view
    from evals.review import record, verdicts

    script = SCRIPTS["G01"]
    monkeypatch.setitem(
        script, "start", replace(script["start"], text="avgdl 可能漏写了，暂时无法判断。")
    )
    (turn,), original, _ = run_reference(root, published["G01"])
    assert original.independent == "pending" and original.reason == "semantic_review"
    assert turn.sent and turn.delivery["citations"]
    j = Journal.open(root, turn.batch)
    d = dict(revision="r1", independent="pass", reason="可确定遗漏", evidence_ids=[turn.run_id])
    with pytest.raises(ValueError):
        record(j, turn.key, d | dict(delivered=True))
    record(j, turn.key, d | dict(independent="pending", semantic="pass"))
    reviewed = verdicts(j.snapshot(), basis="reviewed")[turn.key]
    assert reviewed.independent == "pending" and reviewed.delivered is None
    assert reviewed.reason == "missing_turn"
    report = json.dumps(_view(j.snapshot(), None), ensure_ascii=False)
    assert "语义" in report and "可确定遗漏" in report and "page" in report and "save" in report
    record(j, turn.key, d | dict(revision="r2", independent="fail", reason="未给出肯定结论"))
    assert verdicts(j.snapshot(), basis="reviewed")[turn.key].independent == "fail"
    assert verdicts(j.snapshot())[turn.key] == original
