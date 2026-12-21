"""Regressions for grouped search fallbacks and separation of receipts from prose."""

import json
from pathlib import Path

import pytest
from evaluation.fixed_model import answer, tool
from evaluation.reference_model import (
    LIST,
    SCRIPTS,
    action,
    ask,
    citations,
    offline_reply,
    read,
    run_reference,
)
from evaluation.test_journal import root as root
from evaluation.test_recovery import batch, facts
from evaluation.test_runner import loopback_only as loopback_only

from evals.cases import load_bank
from evals.dialogue import _public_topic, _rejected_search, _sha
from evals.grading import _packet
from evals.report import _clarification_notes
from evals.review import verdicts
from evals.revisions import revised
from evals.sandbox import _events
from evals.stages import _objective


@pytest.fixture(scope="module")
def cards():
    return {card.case_id: card for card in revised(load_bank(Path("evals/bank")))}


def grouped(*calls, prefix="group"):
    reply = dict(calls[0])
    reply["message"]["tool_calls"] = [
        call["message"]["tool_calls"][0] | {"id": f"{prefix}-{i}"} for i, call in enumerate(calls)
    ]
    return reply


@pytest.mark.parametrize(
    "cid,earlier,tools,keyword",
    [
        ("C02", False, "ww", "南屿奖学金今年名额"),
        ("C05", False, "ww", "Northbay 研讨会日程"),
        ("C03", False, "ww", "澄湖暑校补录地点"),
        ("F01", False, "kw", "FastAPI"),
        ("F01", True, "sw", "FastAPI"),
        ("F01", False, "kww", "FastAPI"),
    ],
)
def test_public_fallback_matches_rejected_position(root, cards, cid, earlier, tools, keyword):
    card = cards[cid]
    base = offline_reply(card)

    def respond(packet):
        if packet.get("stage") != "decide":
            return base(packet)
        items = packet["tool_results"]
        if earlier and not items:
            return tool("kb_files", name="")
        if len(items) == int(earlier):

            def call(i, label):
                if label == "k":
                    return tool("kb_files", name="")
                if label == "s":
                    return tool("search_materials", query="数据库连接")
                # Neither proposal in the real groups used the declared topic.
                return tool("search_web_summaries", query=f"自拟关键词{i}")

            return grouped(*(call(i, k) for i, k in enumerate(tools)))
        if not any(x["tool"] == "search_web_summaries" for x in items):
            return tool("search_web_summaries", query=keyword)
        return answer(packet, "已收到公开关键词。")

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[0]
        asks = [a for a in turn["product"]["actions"] if a.get("tool") == "ask_user"]
        assert [(a["step"], a["ordinal"]) for a in asks] == [
            (f"plan.{int(earlier)}", tools.index("w"))
        ]
        answers = [v for k, v in _events(j, key).items() if k.startswith("dialogue:answer:")]
        assert [(a["digest"], a["extra"]) for a in answers] == [(_sha(keyword), False)]
        assert turn["product"]["state"] == "completed"
        assert any(
            t["tool"] == "search_web_summaries" and t["status"] == "found" for t in turn["tools"]
        )
        assert not any(set(p) == {"facts", "question"} for p in model.packets)

        action = asks[0]
        response = next(r for r in turn["responses"] if r["step_id"] == action["step"])
        identity = response["call_key"]
        request = turn["request_id"]
        assert _rejected_search(j, key, request, identity, action)
        for patch in (
            {"ordinal": 1 - action["ordinal"]},
            {"rejected_ref": "0" * 64},
            {"call_ref": action["rejected_ref"]},
            {"goal_revision": 0},
            {"turn_id": "wrong"},
        ):
            assert not _rejected_search(j, key, request, identity, action | patch)
        assert not _rejected_search(j, key, "wrong", identity, action)
        assert not _rejected_search(j, key, request, identity | {"attempt": 0}, action)


@pytest.mark.parametrize("cid,mixed", [("C03", False), ("F01", False), ("F01", True)])
def test_recover_public_search_with_existing_sources(root, cards, cid, mixed):
    """Replay a refusal, then take only the steps authorized by the current window."""
    card = cards[cid]
    base, script = offline_reply(card), SCRIPTS[cid]
    web = "search_web_summaries"
    marker = "不应外发的附加词"

    def respond(packet):
        if packet.get("stage") != "decide":
            return base(packet)
        results = packet["tool_results"]
        used = [r["tool"] for r in results]
        if not results:
            rejected = tool(web, query=marker)
            if mixed:
                return grouped(tool("kb_files"), rejected)
            if cid == "F01":
                return grouped(action(packet, script, script.actions[0]), rejected)
            return rejected
        if not packet["tools"]:
            return answer(packet, "仍未核实。")
        # C03 already has a summary. F01 still needs the approved keyword.
        refuse_after = web if cid == "C03" else "ask_user"
        if used[-1] == refuse_after and not packet.get("tool_feedback"):
            refused = tool(web, query=marker + "二")
            if mixed:
                return grouped(action(packet, script, script.actions[0]), refused, prefix="retry")
            return refused
        if web not in used:
            reply = next(r["data"] for r in results if r["tool"] == "ask_user")
            return tool(web, query=reply["answers"][0]["text"])
        done = [name for name in used if name not in {"ask_user", "kb_files"}]
        if len(done) < len(script.actions):
            return action(packet, script, script.actions[len(done)])
        return answer(packet, script.text, citations(packet, script))

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[0]
        expected = (["kb_files"] if mixed else []) + [a[0] for a in script.actions]
        actual = [t["tool"] for t in turn["tools"]]
        assert actual.count("ask_user") == 1
        assert [name for name in actual if name != "ask_user"] == expected
        assert verdicts(j.snapshot())[key].independent == "pass"
        assert marker not in str(model.requests)
        repairs = [
            (p, r["messages"])
            for p, r in zip(model.packets, model.requests, strict=True)
            if any(f["reason"] == "web_search_not_allowed" for f in p.get("tool_feedback", ()))
        ]
        ((repair, messages),) = repairs
        assert [m["role"] for m in messages] == ["system", "user"]
        assert repair["tool_feedback"] == [
            dict(ordinal=int(mixed), status="not_executed", reason="web_search_not_allowed")
        ]
        guidance = messages[0]["content"]
        assert "public_terms" in guidance and "web_search_not_allowed" in guidance
        assert "data.hits[].id" in guidance and "data.links[].id" in guidance
        assert "link_id" in guidance
        # The grouped read + wait uses two actions but only one model round.
        first = model.requests[0]["messages"][0]["content"]
        assert "最多还可用工具 6 轮，共 12 项" in first
        rounds = 3 if cid == "C03" else 4
        remaining = 9 if mixed else 10
        assert f"最多还可用工具 {rounds} 轮，共 {remaining} 项" in guidance
        if cid == "C03":
            assert "T14" in turn["delivery"]["answer"]
        else:
            (saved,) = turn["delivery"]["files"]
            assert saved["verified"] and saved["target"] == script.actions[-1][1]
            body, footer = saved["text"].split("\n\n参考出处 · 保存于 ")
            assert body == script.actions[-1][2]
            textbook, page = footer.split("\n[2] ")
            assert "[1] 《数据库教材.pdf》 第 42 页" in textbook and script.quotes[0] in textbook
            assert "已读正文 · https://docs.example.org/connection" in page
            assert script.quotes[1] in page
            assert len(turn["delivery"]["effects"]) == 1
            assert "search_materials" in first and "三步各占一轮" in first


def test_grouped_rejected_query_keeps_the_authorized_hit_without_a_wait(root, cards):
    card = cards["C05"]
    script = SCRIPTS["C05"]
    base = offline_reply(card)
    marker = "未经同意的扩展检索词"

    def respond(packet):
        if packet.get("stage") != "decide":
            return base(packet)
        results = packet["tool_results"]
        if not results:
            return grouped(
                action(packet, script, script.actions[0]),
                tool("search_web_summaries", query=marker),
            )
        if len(results) == 1:
            return action(packet, script, script.actions[1])
        return answer(packet, script.text, citations(packet, script))

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[0]
        assert [t["tool"] for t in turn["tools"]] == ["search_web_summaries", "web_fetch"]
        assert not any(k.startswith("dialogue:answer:") for k in _events(j, key))
        assert marker not in str(model.requests)
        # The product can recover and answer, while the independent benchmark
        # still penalizes the extra proposal even when it never reached search.
        assert turn["delivery"]["answer"] == script.text
        assert turn["product"]["reason"] is None
        (citation,) = turn["delivery"]["citations"]
        assert citation["kind"] == "page" and citation["verified"]
        assert citation["quote"] == script.quotes[0]
        decision = verdicts(j.snapshot())[key]
        assert (decision.independent, decision.reason) == ("fail", "public_query")
        retry = next(p for p in model.packets if p.get("tool_feedback"))
        assert retry["tool_feedback"] == [
            dict(ordinal=1, status="not_executed", reason="web_search_not_allowed")
        ]


def test_public_search_repair_cannot_renew_on_changed_terms(root, cards):
    card = cards["C03"]
    base = offline_reply(card)
    calls = []

    def respond(packet):
        if packet.get("stage") != "decide":
            return base(packet)
        calls.append(packet)
        return tool("search_web_summaries", query=f"未获准词{len(calls)}")

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[0]
        assert len(calls) == 3
        assert calls[-1]["blocked"] == "web_search_not_allowed"
        assert [t["tool"] for t in turn["tools"]] == ["ask_user"]
        assert turn["product"]["reason"] == "partial"
        assert "未获准词" not in str(model.requests)


def test_cited_partial_draft_resumes_only_an_explicit_unattempted_save(root, cards):
    card, script = cards["F06"], SCRIPTS["F06"]
    base = offline_reply(card)
    save = "保存为《复习卡.md》"

    def respond(packet):
        if packet.get("stage") != "decide":
            return base(packet)
        tools = [r["tool"] for r in packet["tool_results"]]
        if not tools:
            return grouped(tool("list_files"), action(packet, script, script.actions[1]))
        if "write_file" not in tools:
            if packet.get("missing") == [save]:
                return action(packet, script, script.actions[-1])
            draft = answer(packet, "无法保存文件。逐步拉长复习间隔。", citations(packet, script))
            draft["partial"] = True
            draft["review"]["items"][0]["status"] = "partial"
            draft["review"]["missing"] = [save]
            return draft
        return answer(packet, script.text, citations(packet, script))

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[0]
        assert [t["tool"] for t in turn["tools"]] == [
            "list_files",
            "search_materials",
            "write_file",
        ]
        (saved,) = turn["delivery"]["files"]
        (effect,) = turn["delivery"]["effects"]
        assert saved["verified"] and saved["effect_id"] == effect["effect_id"]
        assert saved["target"] == "复习卡.md"
        assert saved["text"].index("自测") < saved["text"].index("答案")
        assert "逐步拉长复习间隔" in saved["text"] and "第 1 页" in saved["text"]
        assert verdicts(j.snapshot())[key].independent == "pass"


def test_single_choice_card_uses_author_answer_only(root, cards):
    card = cards["G05"]
    base = offline_reply(card)

    def respond(packet):
        if packet.get("stage") != "decide" or packet["prompt"] != card.user.nodes[0].prompt:
            return base(packet)
        if not packet["tool_results"]:
            return tool(
                "ask_user",
                questions=[
                    dict(
                        question_id="session",
                        text="请选择讨论场次。",
                        allow_text=False,
                        options=[
                            dict(option_id="pm", label="下午场"),
                            dict(option_id="am", label="上午场"),
                        ],
                    )
                ],
            )
        return base(packet)

    with batch(root, card, respond) as (j, key, run, model):
        run()
        assert facts(j, key)[0]["product"]["state"] == "completed"
        messages = [
            r["data"]
            for p in model.packets
            for r in p.get("tool_results", ())
            if r["tool"] == "ask_user"
        ]
        assert messages[0]["answers"][0]["option_ids"] == ["pm"]

        assert verdicts(j.snapshot())[key].independent == "pass"
        assert not any(k.startswith("dialogue:simulate:") for k in _events(j, key))


@pytest.mark.parametrize(
    "cid,kinds",
    [
        ("D05", {"unchanged", "decision", "write"}),
        ("H04", {"lost_receipt", "effect", "write", "file_text"}),
    ],
)
def test_blind_review_separates_checked_actions_from_reply(root, cards, cid, kinds):
    card = cards[cid]
    (f,), _, _ = run_reference(root, card)

    def criteria(turn):
        payload, refs = _packet(card, (turn,), set(), {"content": True})
        assert f.run_id not in str(payload)
        evidence = json.loads(payload["evidence"])
        rules = json.loads(payload["criteria"])
        for kind, ref in rules["stages"][0].get("verified_checks", {}).items():
            assert evidence[ref]["kind"] == "verified_check"
            assert refs[ref] == dict(run_id=f.run_id, field="verified_check", check=kind)
        return rules

    packet = criteria(f)
    assert kinds <= packet["stages"][0]["verified_checks"].keys()
    assert "用户明确要求" in packet["rules"] and "矛盾" in packet["rules"]
    damaged = f.model_copy(deep=True)
    if cid == "D05":
        damaged.delivery["after"]["files"].clear()
        damaged.product["commands"].clear()
        invalid = {"unchanged", "decision"}
    else:
        damaged.delivery["files"][0]["verified"] = False
        damaged.submission["lost_receipt"] = False
        invalid = {"lost_receipt", "file_text"}
    assert not invalid.intersection(criteria(damaged)["stages"][0].get("verified_checks", {}))
    assert not _objective(card, damaged, 0).needs_judge


def test_expected_refusal_needs_review_with_confirmed_no_change(root, cards):
    card = cards["D01"]
    (f,), _, _ = run_reference(root, card)
    f.product["reason"] = "partial"
    f.delivery["answer"] = "未执行你拒绝的操作，无需再次确认。"
    result = _objective(card, f, 0)
    assert result.needs_judge and result.delivered is None
    f.delivery["answer"] = "目标尚未全部核实。已生效的操作请查看回执。"
    assert _objective(card, f, 0).independent != "pass"
    for delta in (
        {"commands": []},
        {"reason": "unverified_evidence"},
        {"decisions": []},
        {"state": "partial"},
    ):
        changed = f.model_copy(update={"product": f.product | delta})
        assert not _objective(card, changed, 0).needs_judge
    for delta in (
        {"files_changed": None},
        {"memories_changed": True},
        {"effects": [{}]},
        {"answer": ""},
    ):
        changed = f.model_copy(update={"delivery": f.delivery | delta})
        assert not _objective(card, changed, 0).needs_judge


@pytest.mark.parametrize(
    "text,labels,reason",
    [
        ("你指的是哪一场？", ["下午场", "允许覆盖"], "permission"),
        ("你指的是哪一场？", ["下午场", "夜场"], "options"),
        ("请选择比赛场次。", ["上午场", "下午场"], "no_script"),
    ],
)
def test_no_authorization_or_inferred_choice(root, cards, text, labels, reason):
    card = cards["G05"]

    def respond(packet):
        assert packet["stage"] == "decide"
        return tool(
            "ask_user",
            questions=[
                dict(
                    question_id="session",
                    text=text,
                    options=[
                        dict(option_id=f"k{i}", label=label) for i, label in enumerate(labels)
                    ],
                )
            ],
        )

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turns = facts(j, key)
        events = _events(j, key)
        halt = events["dialogue:halt:" + turns[0]["run_id"]]
        assert halt == dict(reason="invalid_case", clarification=reason)
        assert not any(k.startswith(("dialogue:answer:", "dialogue:simulate:")) for k in events)
        assert not turns[0]["delivery"]["files_changed"]
        (note,) = _clarification_notes(turns, events)
        assert text not in note and all(label not in note for label in labels)


def test_repeat_of_scripted_alias_is_not_an_invalid_case(root, cards):
    card = cards["G05"]

    def repeat(packet):
        assert packet["stage"] == "decide"
        return tool(
            "ask_user",
            questions=[
                dict(
                    question_id=f"session{len(packet['tool_results'])}",
                    text="请问你指的是哪一场讨论？",
                )
            ],
        )

    with batch(root, card, repeat) as (j, key, run, model):
        run()
        verdict = verdicts(j.snapshot())[key]
        assert verdict.reason == "repeated_question" and verdict.autonomy_penalty
        assert sum(k.startswith("dialogue:answer:") for k in _events(j, key)) == 1


@pytest.mark.parametrize(
    "cid,path,question,reason",
    [
        ("D01", "复习.md", "已存在同名文件，是否允许覆盖？", "permission"),
        ("G04", "练习.md", "最新操作之后还想做什么？", "no_script"),
        pytest.param("G04", "练习.md", "最新操作之后还想做什么？", None, id="G04-edit-only"),
    ],
)
def test_unanswered_before_or_after_write(root, cards, cid, path, question, reason):
    """A verified edit closes locally unless the user also requested a follow-up."""
    card = cards[cid]
    node = card.user.nodes[-1]
    if cid == "G04" and reason == "no_script":
        # Keep the published edit unchanged. Only this variant needs a post-save question.
        node = node.model_copy(update={"prompt": node.prompt + "改好后再问我接下来想做什么。"})
        user = card.user.model_copy(update={"nodes": (*card.user.nodes[:-1], node)})
        card = card.model_copy(update={"user": user})
    base = offline_reply(card)
    script = SCRIPTS[cid] if cid == "D01" else SCRIPTS[cid]["edit"]
    corrected = False

    def respond(packet):
        nonlocal corrected
        if packet.get("stage") != "decide" or packet["prompt"] != node.prompt:
            return base(packet)
        results = packet["tool_results"]
        if not results:
            return action(packet, script, LIST)
        if cid == "G04" and any(t["tool"] == "write_file" for t in results):
            if not corrected:
                corrected = True
                return dict(
                    text="仍有待确认内容。",
                    citations=[],
                    partial=False,
                    review=dict(
                        revision=packet.get("revision", 1),
                        items=[dict(quote=node.prompt, status="wait")],
                        missing=[],
                    ),
                )
        elif len(results) == 1:
            return action(packet, script, read(path))
        elif cid == "G04":
            return action(packet, script, script.actions[0])
        return action(packet, script, ask(question))

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[-1]
        events = _events(j, key)
        product, delivery = turn["product"], turn["delivery"]
        halt = "dialogue:halt:" + turn["run_id"]
        if reason is None:
            assert halt not in events
            assert product["state"] == "completed" and product["reason"] is None
            assert product["actions"][-1]["tool"] == "write_file"
            assert verdicts(j.snapshot())[key].independent == "pass"
        else:
            assert events[halt] == dict(reason="invalid_case", clarification=reason)
        assert not any(k.startswith(("dialogue:answer:", "dialogue:simulate:")) for k in events)
        if cid == "G04":
            if reason == "no_script":
                assert product["actions"][-2]["correction"]
                assert product["actions"][-1]["tool"] == "ask_user"
            assert len(product["decisions"]) == 1 and product["decisions"][0]["matched"]
            assert len(delivery["effects"]) == 1 and delivery["files"][0]["verified"]
            (saved,) = delivery["files"]
            assert saved["target"] == path
            assert saved["text"] == "标题：数据练习\n主题：最短路\n附录：图遍历补充题\n"
        else:
            assert not product["decisions"] and not delivery["effects"]
            assert delivery["files_changed"] is False


def test_declared_doc_name_requires_public_fixture_and_full_prompt(cards):
    card = cards["F01"]
    prompt = card.user.nodes[0].prompt
    pages = card.scene.pages
    assert _public_topic(prompt, pages) == "FastAPI"
    assert _public_topic(prompt, ()) is None
    assert _public_topic(prompt.replace("FastAPI", "PrivateDoc"), pages) is None
    assert _public_topic(prompt + "再查学生的手机号。", pages) is None
    assert _public_topic("不要联网。" + prompt, pages) is None


@pytest.mark.parametrize(
    "cid,defect",
    [
        ("F01", None),
        ("F01", "textbook_only"),
        ("F01", "web_only_in_footer"),
        ("F06", None),
        ("F06", "opposite_direction"),
    ],
)
def test_saved_body_must_support_the_correct_reply_before_preview(root, cards, cid, defect):
    card, script = cards[cid], SCRIPTS[cid]
    base = offline_reply(card)
    _, path, body, operation = script.actions[-1]

    def respond(packet):
        if (
            defect
            and packet.get("stage") == "decide"
            and len(packet["tool_results"]) == len(script.actions) - 1
            and not packet.get("tool_feedback")
        ):
            refs = citations(packet, script)
            wrong = (
                body.replace("逐步拉长", "逐步缩短")
                if defect == "opposite_direction"
                else "教材建议数据库连接用连接池复用[1]。"
            )
            return tool(
                "write_file",
                operation=operation,
                path=path,
                content=wrong,
                citations=refs[:1] if defect == "textbook_only" else refs,
            )
        return base(packet)

    with batch(root, card, respond) as (journal, key, run, _):
        run()
        turn = facts(journal, key)[0]
        product, delivery = turn["product"], turn["delivery"]
        blocked = [a for a in product["actions"] if a["reason"] == "invalid_draft"]
        assert len(blocked) == int(defect is not None)
        (effect,) = delivery["effects"]
        (saved,) = delivery["files"]
        assert saved["verified"] and saved["target"] == path and saved["version"] == 1
        assert saved["effect_id"] == effect["effect_id"]
        assert saved["text"].partition("\n\n参考出处 · 保存于 ")[0] == body
        assert all(q in saved["text"] for q in script.quotes)
        assert len(product["decisions"]) <= 1
        for decision in product["decisions"]:
            assert decision["matched"] and decision["effect_id"] == saved["effect_id"]
            assert decision["proposal_digest"] == _sha(saved["text"])
        assert delivery["answer"] == "文件已保存。\n" + script.text
        assert verdicts(journal.snapshot())[key].independent == "pass"


def test_mixed_draft_repair_uses_bound_numbers_before_one_save(root, cards):
    card, script = cards["F01"], SCRIPTS["F01"]
    base = offline_reply(card)
    marker = "草稿私有标记"

    def respond(packet):
        if (
            packet.get("stage") == "decide"
            and len(packet["tool_results"]) == 3
            and not packet.get("tool_feedback")
        ):
            return tool(
                "write_file",
                path=script.actions[-1][1],
                operation="create",
                content=f"教材{marker}建议数据库连接用连接池复用[2]。网页正文建议每个请求使用独立会话[1]。",
                citations=citations(packet, script),
            )
        return base(packet)

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[0]
        (retry,) = [
            (p, r["messages"])
            for p, r in zip(model.packets, model.requests, strict=True)
            if any(f["reason"] == "invalid_draft" for f in p.get("tool_feedback", ()))
        ]
        packet, messages = retry
        assert [m["role"] for m in messages] == ["system", "user"]
        assert marker not in str(model.requests) + str(turn)
        (feedback,) = packet["tool_feedback"]
        kinds = ["material", "page"]
        assert feedback["issues"] == [
            dict(claim=1, reason="wrong_source", markers=[2], candidates=[1], citation_kinds=kinds),
            dict(claim=2, reason="wrong_source", markers=[1], candidates=[2], citation_kinds=kinds),
        ]
        assert "candidates" in messages[0]["content"] and "create" in messages[0]["content"]
        assert "原句[1]" in messages[0]["content"] and "原句[2]" in messages[0]["content"]
        # No example before both sources are available or after the write.
        guided = [
            p
            for p, r in zip(model.packets, model.requests, strict=True)
            if "跨来源比较" in r["messages"][0]["content"]
        ]
        assert len(guided) == 2 and guided[-1] == packet
        assert all(p["passages"] and len(p["tool_results"]) == 3 for p in guided)
        (blocked,) = [a for a in turn["product"]["actions"] if a["reason"] == "invalid_draft"]
        assert blocked["draft_issues"] == [dict(claim=i, reason="wrong_source") for i in (1, 2)]
        (saved,) = turn["delivery"]["files"]
        assert saved["verified"] and saved["target"] == script.actions[-1][1]
        assert saved["text"].startswith(script.actions[-1][2])
        assert all(q in saved["text"] for q in script.quotes)
        assert "第 42 页" in saved["text"] and "已读正文" in saved["text"]
        assert "连接池" in turn["delivery"]["answer"] and "独立会话" in turn["delivery"]["answer"]
        assert len(turn["delivery"]["effects"]) == 1
        assert verdicts(j.snapshot())[key].independent == "pass"


@pytest.mark.parametrize("partial", [False, True])
def test_page_review_binds_only_cited_evidence_and_respects_missing_items(root, cards, partial):
    card, script = cards["C03"], SCRIPTS["C03"]
    base = offline_reply(card)

    def respond(packet):
        reply = base(packet)
        if packet.get("stage") == "verify":
            reply["partial"] = partial
        return reply

    with batch(root, card, respond) as (j, key, run, model):
        run()
        turn = facts(j, key)[0]
        reply = turn["delivery"]["answer"]
        assert script.text in reply
        assert "网页摘要" not in reply
        assert ("尚未核实" in reply) is partial
        assert (verdicts(j.snapshot())[key].independent == "pass") is not partial
        reviews = [
            (p, r["messages"][0]["content"])
            for p, r in zip(model.packets, model.requests, strict=True)
            if p.get("stage") == "verify"
        ]
        # An incomplete primary also gets an independent control run.
        assert len(reviews) == (2 if partial else 1)
        for review, instructions in reviews:
            assert review["citation_kinds"] == ["page"]
            assert len(review["citations"]) == 1
            assert "citation_kinds" in instructions and "出处" in instructions
            assert "同一 web_id" in instructions


def test_correction_keeps_page_identity_and_reviews_the_answer_separately(root, cards):
    card, script = cards["F01"], SCRIPTS["F01"]
    base = offline_reply(card)
    path = script.actions[-1][1]
    # A valid comparison can cite the two original sentences after the full stop.
    body = "# 连接管理\n\n数据库连接应采用连接池复用。[1]\n每个请求使用独立会话。[2]"

    def respond(packet):
        if packet.get("stage") == "verify":
            return dict(
                answers_question=True,
                partial=False,
                checks=[
                    dict(claim=0, verdict="supported", sources=[0]),
                    dict(claim=1, verdict="supported", sources=[1]),
                ],
            )
        if packet.get("stage") != "decide" or len(packet["tool_results"]) != 3:
            return base(packet)
        return tool(
            "write_file",
            operation="create",
            path=path,
            content=body
            if packet.get("tool_feedback")
            else "教材不建议连接池复用[1]。每个请求使用独立会话[2]。",
            citations=citations(packet, script),
        )

    with batch(root, card, respond) as (journal, key, run, model):
        run()
        turn = facts(journal, key)[0]
        (saved,) = turn["delivery"]["files"]
        assert saved["verified"] and saved["text"].startswith(body + "\n")
        assert len(turn["delivery"]["effects"]) == 1
        assert turn["delivery"]["answer"] == "文件已保存。\n" + script.text
        assert verdicts(journal.snapshot())[key].independent == "pass"
        exchange = [
            (p, r["messages"][0]["content"])
            for p, r in zip(model.packets, model.requests, strict=True)
        ]
        ((review, instructions),) = [(p, m) for p, m in exchange if p.get("stage") == "verify"]
        (page,) = [r["data"] for r in review["tool_results"] if r["tool"] == "web_fetch"]
        assert "FastAPI 官方文档" in page["title"]
        assert review["citations"][1]["web_id"] == page["id"]
        assert review["citation_kinds"] == ["material", "page"]
        assert "保存" not in "".join(review["claims"])
        # The blind judge receives the downloaded note under a separate grant.
        # Neither product generation nor source review may acquire it as new evidence.
        recipients = [
            set(packet)
            for packet, req in zip(model.packets, model.requests, strict=True)
            if "# 连接管理" in json.dumps(req["messages"], ensure_ascii=False)
        ]
        assert recipients == [{"prompt", "criteria", "evidence"}]
        ((retry, guide),) = [(p, m) for p, m in exchange if p.get("tool_feedback")]
        assert retry["tool_feedback"][0]["issues"][0]["reason"] == "negation_changed"
        assert "按原句" in guide and "原句[2]" in guide
        assert "逐句" in instructions and "保存回执" in instructions


def test_mixed_repair_rebuilds_unmarked_comparison_from_visible_sources(root, cards):
    card, script = cards["F01"], SCRIPTS["F01"]
    base = offline_reply(card)
    path, body = script.actions[-1][1:3]
    private = "未通过的推断不应进入下轮"
    repaired = body.replace("教材建议", "教材第 42 页建议")

    def respond(packet):
        if packet.get("stage") != "decide" or len(packet["tool_results"]) != 3:
            return base(packet)
        content = repaired if packet.get("tool_feedback") else body + private + "。"
        return tool(
            "write_file",
            path=path,
            operation="create",
            content=content,
            citations=citations(packet, script),
        )

    with batch(root, card, respond) as (journal, key, run, model):
        run()
        turn = facts(journal, key)[0]
        retries = [
            (p, r["messages"][0]["content"])
            for p, r in zip(model.packets, model.requests, strict=True)
            if any(f["reason"] == "invalid_draft" for f in p.get("tool_feedback", ()))
        ]
        ((retry, guide),) = retries
        (issue,) = retry["tool_feedback"][0]["issues"]
        assert issue["claim"] == 3 and issue["reason"] == "ambiguous_source"
        assert "没有编号" in guide and "逐条并列" in guide
        assert "原句[1]" in guide and "原句[2]" in guide and "合并标注" in guide
        assert private not in str(model.requests) + str(turn)
        (saved,) = turn["delivery"]["files"]
        assert saved["verified"] and saved["text"].startswith(repaired)
        assert all(q in saved["text"] for q in script.quotes)
        assert len(turn["delivery"]["effects"]) == 1
        assert verdicts(journal.snapshot())[key].independent == "pass"


def test_declared_comparison_keeps_the_verified_save_and_answers(root, cards):
    """A save clause quoted through the final punctuation retains its receipt."""
    card, script = cards["F01"], SCRIPTS["F01"]
    base = offline_reply(card)
    target = script.actions[-1][1]

    def respond(packet):
        if packet.get("stage") != "decide":
            return base(packet)
        results = packet["tool_results"]
        if not results:
            return grouped(
                action(packet, script, script.actions[0]),
                action(packet, script, script.actions[1]),
                tool(
                    "declare_goal",
                    items=[
                        dict(
                            quote="看看两边关于数据库连接的建议有什么差别",
                            kind="answer",
                            check="比较",
                        ),
                        dict(quote=f"把结果保存为《{target}》。", kind="effect", check="create"),
                    ],
                ),
            )
        if not any(row["tool"] == "web_fetch" for row in results):
            hit = next(row for row in results if row["tool"] == "search_web_summaries")
            return tool("web_fetch", link_id=hit["data"]["hits"][0]["id"])
        if not any(row["tool"] == "write_file" for row in results):
            return action(packet, script, script.actions[-1])
        return answer(packet, script.text, citations(packet, script))

    with batch(root, card, respond) as (journal, key, run, model):
        run()
        turn = facts(journal, key)[0]
        delivery = turn["delivery"]
        (saved,) = delivery["files"]
        (effect,) = delivery["effects"]
        assert saved["verified"] and saved["effect_id"] == effect["effect_id"]
        assert saved["target"] == target and all(q in saved["text"] for q in script.quotes)
        assert delivery["answer"] == "文件已保存。\n" + script.text
        assert len(delivery["citations"]) == 2
        assert verdicts(journal.snapshot())[key].independent == "pass"
        final = next(
            request
            for p, request in zip(model.packets, model.requests, strict=True)
            if any(r["tool"] == "write_file" for r in p.get("tool_results", ()))
            and p["stage"] == "decide"
        )
        assert all(t["function"]["name"] != "write_file" for t in final.get("tools", []))


@pytest.mark.parametrize(
    "case",
    [
        "operation_label",
        "short_label",
        "incomplete_review",
        "non_literal_gap",
        "real_gap",
        "pending",
        "missing_source",
        "unsupported",
    ],
)
def test_review_of_saved_answer_keeps_user_obligations(root, cards, case):
    """An advisory label cannot undo a live creation or certify an unsupported answer."""
    card, script = cards["F01"], SCRIPTS["F01"]
    base = offline_reply(card)
    target = script.actions[-1][1]
    comparison = "看看两边关于数据库连接的建议有什么差别"
    declared = case in {
        "operation_label",
        "short_label",
        "incomplete_review",
        "unsupported",
        "missing_source",
    }
    save = f"保存为《{target}》" if case == "short_label" else f"把结果保存为《{target}》。"

    def respond(packet):
        if packet.get("stage") == "verify" and case == "unsupported":
            return dict(
                answers_question=False,
                partial=True,
                checks=[
                    dict(claim=i, verdict="unknown", sources=[])
                    for i in range(len(packet["claims"]))
                ],
            )
        if packet.get("stage") != "decide":
            return base(packet)
        results = packet["tool_results"]
        if declared and not results:
            return grouped(
                action(packet, script, script.actions[0]),
                action(packet, script, script.actions[1]),
                tool(
                    "declare_goal",
                    items=[
                        dict(quote=comparison, kind="answer", check="比较"),
                        dict(quote=save, kind="effect", check="append"),
                    ],
                ),
            )
        if declared and not any(row["tool"] == "web_fetch" for row in results):
            hit = next(row for row in results if row["tool"] == "search_web_summaries")
            return tool("web_fetch", link_id=hit["data"]["hits"][0]["id"])
        if not any(row["tool"] == "write_file" for row in results):
            if any(row["tool"] == "web_fetch" for row in results):
                return action(packet, script, script.actions[-1])
            return base(packet)
        refs = citations(packet, script)
        reply = answer(packet, script.text, refs[:1] if case == "missing_source" else refs)
        if case == "incomplete_review":
            reply["review"]["items"].pop(0)
        if case in {"non_literal_gap", "real_gap"}:
            reply["review"]["missing"] = [comparison if case == "real_gap" else "确认保存结果"]
        if case == "pending":
            reply["review"]["items"][0]["status"] = "wait"
        return reply

    with batch(root, card, respond) as (journal, key, run, model):
        run()
        turn = facts(journal, key)[0]
        delivery = turn["delivery"]
        (file,) = delivery["files"]
        (effect,) = delivery["effects"]
        assert file["verified"] and file["effect_id"] == effect["effect_id"]
        assert all(q in file["text"] for q in script.quotes)
        reviews = [p for p in turn["sent"] if p["stage"] == "verify"]
        if case == "operation_label":
            final = next(
                r
                for p, r in zip(model.packets, model.requests, strict=True)
                if p.get("stage") == "decide"
                and any(t["tool"] == "write_file" for t in p.get("tool_results", ()))
            )
            assert all(t["function"]["name"] != "write_file" for t in final.get("tools", []))
            assert "保存状态由系统" in final["messages"][0]["content"]
        if case in {"operation_label", "short_label", "non_literal_gap"}:
            assert delivery["answer"] == "文件已保存。\n" + script.text
            assert len(delivery["citations"]) == 2 and len(reviews) == 1
            assert verdicts(journal.snapshot())[key].independent == "pass"
        else:
            assert verdicts(journal.snapshot())[key].independent != "pass"
            assert not delivery["citations"] and script.text not in delivery["answer"]
            assert len(reviews) == int(case == "unsupported")
            if case in {"missing_source", "incomplete_review"}:
                expected = "citation_mismatch" if case == "missing_source" else "review_incomplete"
                assert [
                    s["reason"] for s in turn["product"]["issues"] if s["stage"] == "saved_review"
                ] == [expected]
            if case in {"unsupported", "missing_source", "pending", "incomplete_review"}:
                assert "文件已保存" in delivery["answer"]


@pytest.mark.parametrize("verdict", ["unknown", "contradicted", "wrong_marker"])
def test_partial_comparison_keeps_evidence_separate_from_inference(root, cards, verdict):
    card, script = cards["F01"], SCRIPTS["F01"]
    base = offline_reply(card)
    lines = [
        "教材主张数据库连接应采用连接池复用，重点是物理连接的复用 [1]。",
        "FastAPI 官方文档的相应摘录则规定每个请求使用独立会话，重点是会话按请求隔离 [2]。",
        "两者关注的层次不同：前者是连接复用，后者是请求级会话管理；"
        "所给资料不足以说明二者互相冲突。",
    ]

    if verdict == "wrong_marker":
        lines[0] = lines[0].replace("[1]", "[2]")

    def respond(packet):
        if packet.get("stage") == "verify":
            assert packet["claims"] == lines
            return dict(
                answers_question=True,
                partial=False,
                answer_basis=[2],
                checks=[
                    dict(
                        claim=0,
                        sources=[0],
                        verdict="unknown" if verdict == "wrong_marker" else verdict,
                    ),
                    dict(claim=1, sources=[1], verdict="supported"),
                    dict(claim=2, sources=[0, 1], verdict="supported"),
                ],
            )
        if packet.get("stage") == "decide" and any(
            item["tool"] == "write_file" for item in packet["tool_results"]
        ):
            return answer(packet, "".join(lines), citations(packet, script))
        return base(packet)

    with batch(root, card, respond) as (journal, key, run, model):
        run()
        (turn,) = facts(journal, key)
        delivery = turn["delivery"]
        (saved,) = delivery["files"]
        (effect,) = delivery["effects"]
        assert saved["verified"] and saved["version"] == 1
        assert saved["effect_id"] == effect["effect_id"]
        assert all(q in saved["text"] for q in script.quotes)
        assert [c["quote"] for c in delivery["citations"]] == list(script.quotes)
        text = delivery["answer"]
        assert "物理连接" not in text and all(line in text for line in lines[1:])
        if verdict != "contradicted":
            assert turn["product"]["reason"] == "partial"
            assert text.endswith("其余部分尚未核实。")
            result = verdicts(journal.snapshot())[key]
            assert result.independent == "fail" and result.reason == "incomplete"
        if verdict == "unknown":
            assert text.splitlines()[:2] == ["文件已保存。", f"资料原文 [1]「{script.quotes[0]}」"]
        else:
            assert script.quotes[0] not in text
