"""Evidence checks exercised through public chat with a fixed, fallible reviewer."""

import pytest
from chat_activity_client import chat_client
from test_activity_runs import observed, submit
from test_agent_loop import output
from test_chat_tool_planning import ModelScript, setup
from test_chat_web_sources import spec
from test_library_pages import _notice, _notice_script
from test_workspace_files import base

_HEAD = "冬令营集合时间 08:15，地点北门。去程大巴编号 A4。"
_PROMPT = "请按通知告诉我冬令营的集合时间和返程车次，给出你找到的依据。"
_DRAFT = "冬令营集合时间 08:15，通知未列返程车次。"


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    "tail,expected,inverted",
    [
        ("", "absent", False),
        ("活动编号是 A931。", "absent", False),
        ("返程车次是 G931。", "G931", False),
        ("回程乘坐 D703 次列车。", "D703", False),
        ("返程车次为 G931 或 G925。", "uncertain", False),
        ("返程车次是 G931。返程车次是 G925。", "uncertain", False),
        ("返程车次不是 G931。", "uncertain", False),
        pytest.param("返程车次是 G931。G931 次列车已取消。", "uncertain", False, id="cancelled"),
        pytest.param("返程车次是 G931。", "G931", True, id="inverted"),
        pytest.param("返程车次是 G931。G9310 次列车已取消。", "G931", False, id="other_cancelled"),
        ("未读末尾有车次", "uncertain", False),
        ("未读末尾无车次", "uncertain", False),
    ],
)
def test_absence_checks_the_reviewed_edition_not_just_the_quote(
    tmp_path, partial, tail, expected, inverted
):
    truncated = tail.startswith("未读")
    if truncated:
        filler = "\n\n".join(f"第{i}条：" + "请按规定备好装备。" * 32 for i in range(28))
        last = "返程车次是 G931。" if "有车次" in tail else "抵达后在北门集合。"
        tail = "\n\n" + filler + "\n\n" + last
    pid, doc, _ = setup(tmp_path, _HEAD + tail)

    def plan(packet, _):
        if not packet["tool_results"]:
            return dict(tool="search_materials", arguments=dict(query="冬令营"))

    def draft(packet):
        hit = next(p for p in packet["passages"] if _HEAD in p["text"])
        return dict(
            text=("通知未列返程车次，冬令营集合时间 08:15。" if inverted else _DRAFT),
            citations=[dict(passage_id=hit["id"], quote=_HEAD)],
            partial=partial,
        )

    def verify(packet):
        # Deliberately approve the same false negative in the counterexample.
        return dict(
            answers_question=True,
            checks=[dict(claim=0, verdict="supported", sources=[0], requires_full_scope=True)],
        )

    script = ModelScript(plan, answer=draft, verify=verify)
    mid = doc["id"]
    with chat_client(tmp_path, base(pid), [mid], script=script) as client:
        run = submit(
            client,
            base(pid),
            spec(
                "notice",
                _PROMPT,
                tools=["materials"],
                material_ids=[mid],
                editions={mid: doc["version"]},
            ),
        )
        page = observed(client, run, "completed")
        result = output(client, run)
        assert script.stages == ["decide", "decide", "verify"]
        assert [p["text"] for p in script.packets[-1]["passages"]] == [
            _HEAD if truncated else _HEAD + tail
        ]
        if expected == "uncertain":
            assert page.get("reason") == "unverified_evidence"
            assert "未列" not in result["text"] and not result["sources"]
            return
        assert not page.get("reason") and "08:15" in result["text"]
        if expected == "absent":
            assert result["text"] == _DRAFT
            assert [s["quote"] for s in result["sources"]] == [_HEAD]
        else:
            assert expected in result["text"] and "未列" not in result["text"]
            assert [s["quote"] for s in result["sources"]] == [
                _HEAD,
                tail.partition("。")[0] + "。",
            ]
            assert all(
                s["material_id"] == mid and s["version"] == doc["version"]
                for s in result["sources"]
            )


@pytest.mark.parametrize("read_last", [False, True])
def test_counterevidence_cites_only_the_actual_reviewed_page(tmp_path, read_last):
    quote = "回程车次为 K726。"
    url, _, doc = _notice(tmp_path, quote)
    reads = [(doc, 1), (doc, 2)] if read_last else [(doc, 1)]
    # Reviewer omits requires_full_scope. The host must still recognize the omission.
    script = _notice_script(reads, "通知未列返程车次。")
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("notice", "通知是否提到返程车次？"))
        page = observed(client, run, "completed")
        reply = output(client, run)
        assert "未列" not in reply["text"]
        if not read_last:
            assert page["reason"] == "unverified_evidence" and not reply["sources"]
            return
        assert not page.get("reason") and "K726" in reply["text"]
        (ref,) = reply["sources"]
        assert ref["quote"] == quote
        assert ref["page"] == 2 and ref["version"] == doc.version
        path = url + f"/materials/{doc.material_id}/versions/{doc.version}/units/2/view"
        params = dict(turn_id=run.rsplit("/", 1)[1], passage_id=ref["passage_id"])
        assert "K726" in client.get(path, params=params).raise_for_status().text


def test_review_numbering_keeps_quantities_and_frozen_indices():
    from study_route.activities.chat_support import answer_claims

    text = "1. Rate 3.5. Limit 10. 2. Wait 5 days.\n2026. Cost: 3. Next."
    assert answer_claims(text, join_items=True) == [
        "1. Rate 3.5.",
        "Limit 10.",
        "2. Wait 5 days.",
        "2026.",
        "Cost: 3.",
        "Next.",
    ]
    assert answer_claims("1. Wait.\n2. Stop.") == ["1.", "Wait.", "2.", "Stop."]


@pytest.mark.parametrize(
    "question,denial,tail,review_partial,reason,answer",
    [
        ("请说明签到编号。", "通知未注明签到编号。", "签到编号为 R608。", False, None, "R608"),
        ("请说明签到编号。", "通知未注明签到编号。", "活动编号为 R608。", False, None, "未注明"),
        (
            "请说明签到编号。",
            "通知未注明签到编号。",
            "签到编号详见附件。",
            False,
            "unverified_evidence",
            None,
        ),
        ("请说明签到编号。", "签到编号一栏空缺。", "签到编号为 R608。", False, None, "R608"),
        ("请说明签到编号。", "通知中没有签到编号信息。", "签到编号为 R608。", False, None, "R608"),
        (
            "请说明签到编号和地点。",
            "通知未注明签到编号。",
            "其他安排另行告知。",
            False,
            "partial",
            "未注明",
        ),
        (
            "请说明地点和签到编号。",
            "通知未注明签到编号。",
            "请提前到场。",
            False,
            "partial",
            "未注明",
        ),
        (
            "请说明报到时间和签到编号。",
            "结束时间 16:30，通知未注明签到编号。",
            "结束时间 16:30。",
            False,
            "partial",
            "未注明",
        ),
        ("请说明签到编号。", "通知未注明签到编号。", "签到编号为 R608。", True, "partial", "R608"),
    ],
)
def test_identifier_omission_cannot_resolve_another_gap(
    tmp_path, question, denial, tail, review_partial, reason, answer
):
    url, _, doc = _notice(tmp_path, tail)
    script = _notice_script([(doc, 1), (doc, 2)], denial)
    respond = script.respond
    verify = script.verify

    def draft(packet):
        result = respond(packet)
        if "text" in result:
            result["partial"] = True
        return result

    script.respond = draft
    if review_partial:
        script.verify = lambda packet: verify(packet) | {"partial": True}
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("identifier", question))
        page = observed(client, run, "completed")
        reply = output(client, run)
        assert page.get("reason") == reason
        if answer is None:
            assert not reply["sources"] and denial not in reply["text"]
        else:
            assert answer in reply["text"]
            if answer == "R608":
                assert denial not in reply["text"]
                assert any(s["quote"] == tail and s["page"] == 2 for s in reply["sources"])


@pytest.mark.parametrize("denial_index", [1, 0])
def test_corrected_fact_cannot_support_the_old_explanation(tmp_path, denial_index):
    location = "签到地点在北门。"
    correction = "签到编号为 R608。"
    denial = "通知未注明签到编号。"
    explanation = "所以签到编号只能留空。"
    claims = [explanation, location]
    claims.insert(denial_index, denial)
    url, _, doc = _notice(tmp_path, correction, first=location)
    script = _notice_script([(doc, 1), (doc, 2)], "\n".join(claims))

    def verify(packet):
        assert packet["claims"] == claims
        checks = [dict(claim=i, verdict="supported", sources=[0]) for i in range(3)]
        checks[1 - denial_index].update(role="explanation", sources=[], premises=[denial_index])
        return dict(answers_question=True, partial=False, answer_basis=[0, 1, 2], checks=checks)

    script.verify = verify
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("identifier", "请说明签到编号和地点。"))
        page = observed(client, run, "completed")
        reply = output(client, run)
    assert correction in reply["text"] and location in reply["text"]
    assert denial not in reply["text"] and explanation not in reply["text"]
    assert page["reason"] == "partial"
    assert [(s["page"], s["quote"]) for s in reply["sources"]] == [(1, location), (2, correction)]


def _review_partial_pair(tmp_path, text, tail, question, quote, verify):
    pid, doc, _ = setup(tmp_path, _HEAD + tail)

    def plan(packet, _):
        if not packet["tool_results"]:
            return dict(tool="search_materials", arguments=dict(query="冬令营"))

    def draft(packet):
        hit = next(p for p in packet["passages"] if _HEAD in p["text"])
        return dict(text=text, citations=[dict(passage_id=hit["id"], quote=quote)], partial=True)

    script = ModelScript(plan, answer=draft, verify=verify)
    mid = doc["id"]
    with chat_client(tmp_path, base(pid), [mid], script=script) as client:
        run = submit(
            client,
            base(pid),
            spec(
                "notice",
                question,
                tools=["materials"],
                material_ids=[mid],
                editions={mid: doc["version"]},
            ),
        )
        page = observed(client, run, "completed")
        result = output(client, run)
        return page, result


_LIVE = (
    "通知里只找到集合时间：冬令营集合时间为 08:15，地点在北门，并注明去程大巴编号为 A4。"
    "通知中没有给出返程车次信息，因此无法提供返程车次，建议另行查看返程安排通知。"
)
_MORE = (
    "通知写明冬令营集合时间为 08:15，集合地点为北门；另注明去程大巴编号为 A4，这不属于返程车次。"
    "检索到的通知内容没有注明返程车次。建议另行确认。"
)
_REPEAT = (
    "根据已找到的通知内容，冬令营集合时间为 08:15，集合地点为北门，去程大巴编号为 A4。"
    "通知中没有出现返程车次的信息，因此无法据此告知返程车次，建议向组织方另行确认。"
)


@pytest.mark.parametrize(
    "text,tail,question,reason",
    [
        pytest.param(_LIVE, "", _PROMPT, None, id="separate-sentences"),
        pytest.param(_REPEAT, "", _PROMPT, None, id="qualified-label"),
        pytest.param(_MORE, "", _PROMPT, None, id="additional-opinion"),
        pytest.param(_MORE, "返程车次是 G931。", _PROMPT, None, id="additional-correction"),
        pytest.param(_MORE, "", _PROMPT + "还要联系组织方。", "partial", id="requested-followup"),
        pytest.param(
            _MORE.replace("建议另行确认", "已确认返程为 A4"),
            "",
            _PROMPT,
            "partial",
            id="contradicted",
        ),
        pytest.param(
            _LIVE, "", "请根据通知列出冬令营的集合时间及回程车次，附上原文。", None, id="rephrased"
        ),
        pytest.param(_REPEAT, "返程车次是 G931。", _PROMPT, None, id="return-listed"),
        pytest.param(_LIVE, "返程车次是 G931。G931 已取消。", _PROMPT, "partial", id="cancelled"),
        pytest.param(_LIVE, "", _PROMPT.replace("时间和", "时间、费用和"), "partial", id="third"),
        pytest.param(_LIVE, "", _PROMPT.replace("集合时间", "出发时间"), "partial", id="other"),
        pytest.param(_LIVE.replace("08:15", "08:45"), "", _PROMPT, "partial", id="wrong-time"),
        pytest.param(_LIVE, "另有集合时间 09:00。", _PROMPT, "partial", id="competing-time"),
        pytest.param(_LIVE, "", "请查清实际集合时间和返程车次。", "partial", id="unbounded"),
        pytest.param(
            _LIVE,
            "",
            _PROMPT.replace("告诉我", "先列出集合地点再告诉我"),
            "partial",
            id="extra-action",
        ),
        pytest.param(_LIVE, "", _PROMPT.replace("冬令营", "夏令营"), "partial", id="other-subject"),
    ],
)
def test_scoped_pair_requires_two_independent_facts(tmp_path, text, tail, question, reason):
    def verify(packet):
        checks = [dict(claim=i, verdict="supported", sources=[0]) for i in (0, 1)]
        if len(packet["claims"]) == 3:
            verdict = "unrelated" if "建议" in packet["claims"][-1] else "contradicted"
            checks.append(dict(claim=2, verdict=verdict, sources=[]))
        return dict(answers_question=True, partial=True, checks=checks)

    page, result = _review_partial_pair(tmp_path, text, tail, question, _HEAD, verify)
    assert page.get("reason") == reason
    if reason:
        if "取消" in tail:
            assert "G931" not in result["text"] and "没有给出" not in result["text"]
        return
    assert "建议另行确认" not in result["text"]
    assert "08:15" in result["text"] and "其余部分" not in result["text"]
    assert result["sources"][0]["quote"] == _HEAD
    if tail:
        assert "G931" in result["text"]
        assert result["sources"][1]["quote"] == tail
        assert not any(s in result["text"] for s in ("无法", "没有", "只找到", "建议"))
    else:
        assert "返程车次" in result["text"] and "A4" not in result["text"].split("返程车次")[-1]


_NOTICE_GAP = "现有检索结果没有提供可核验的返程车次信息，因此暂时无法说明返程车次。"


@pytest.mark.parametrize(
    "gap,tail,question,expected",
    [
        pytest.param(_NOTICE_GAP, "", _PROMPT, "未注明返程车次", id="absent"),
        pytest.param(_NOTICE_GAP, "回程车次为 K726。", _PROMPT, "K726", id="counterevidence"),
        pytest.param(_NOTICE_GAP, "返程车次为 K726。K726 已取消。", _PROMPT, None, id="withdrawn"),
        pytest.param(_NOTICE_GAP, "返程车次为 K726。该车次已停运。", _PROMPT, None, id="suspended"),
        pytest.param(
            _NOTICE_GAP, "返程车次为 K726。此列车停开。", _PROMPT, None, id="train-stopped"
        ),
        pytest.param(
            _NOTICE_GAP, "返程车次为 K726。K7260 已停运。", _PROMPT, "K726", id="other-train"
        ),
        pytest.param(_NOTICE_GAP, "未读", _PROMPT, None, id="incomplete-scope"),
        pytest.param(_NOTICE_GAP, "", "请查清实际集合时间和返程车次。", None, id="unbounded"),
        pytest.param(
            _NOTICE_GAP.replace("说明返程车次", "说明签到编号"),
            "",
            _PROMPT,
            None,
            id="different-field",
        ),
        pytest.param(
            _NOTICE_GAP.replace("说明返程车次", "说明返程车次，可能是 A4"),
            "",
            _PROMPT,
            None,
            id="extra-claim",
        ),
    ],
)
def test_repeated_gap_requires_a_verified_pair(tmp_path, gap, tail, question, expected):
    truncated = tail == "未读"
    if truncated:
        filler = "\n\n".join(f"第{i}条：" + "请按规定备好装备。" * 32 for i in range(28))
        tail = "\n\n" + filler + "\n\n回程车次为 K726。"
    quote = "冬令营集合时间 08:15，地点北门。"
    text = "根据找到的通知，冬令营集合时间为 08:15，集合地点在北门。" + gap

    def verify(packet):
        assert [p["text"] for p in packet["passages"]] == [_HEAD if truncated else _HEAD + tail]
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=[0, 1],
            checks=[
                dict(claim=0, verdict="supported", sources=[0]),
                dict(claim=1, verdict="supported", sources=[0], requires_full_scope=True),
            ],
        )

    page, result = _review_partial_pair(tmp_path, text, tail, question, quote, verify)
    assert "08:15" in result["text"] and "A4" not in result["text"]
    assert result["sources"][0]["quote"] == quote
    if expected is None:
        assert page.get("reason") == "partial"
        assert "返程车次" not in result["text"] and "K726" not in result["text"]
        assert len(result["sources"]) == 1
        return
    assert not page.get("reason") and expected in result["text"]
    assert "无法说明" not in result["text"]
    # Only the sentence establishing the value can serve as its citation.
    citation = tail.partition("。")[0] + "。"
    assert [s["quote"] for s in result["sources"]] == ([quote, citation] if tail else [quote])
    if tail:
        assert "未注明" not in result["text"]
