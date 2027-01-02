"""Candidate chat through a real worker, HTTP, restart and isolated synthetic stores."""

import hashlib
import json
import re
from contextlib import closing
from pathlib import Path

import pytest
from chat_activity_client import chat_client
from evaluation.test_bank import published as published
from evaluation.test_journal import root as root
from library_fixture import put_selection
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, facts, output, review
from test_chat_tool_planning import counting_gateway, loopback, setup
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_task_api import command, listing
from test_tool_effects import choice
from test_tool_waits import reply
from test_workspace_files import base, item, seed

from study_route.db import connect
from study_route.workspace_files import writes


def test_delivery_from_activity(tmp_path: Path) -> None:
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    progress = seed(tmp_path, pid, "进度.md", "起点\n")
    a = seed(tmp_path, pid, "A.md", "复习图")
    b = seed(tmp_path, pid, "B.md", "复习树")
    c = seed(tmp_path, pid, "C.md", "复习堆")
    # Keep the original file in scope but temporarily unavailable on disk.
    original = tmp_path / "workspace-files" / pid / f"{c}.1"
    offline = original.rename(tmp_path / "offline")
    prompt = "请追加到进度.md，再按 A、B、C 三份讲义整理计划"
    script = NativeScript(
        [
            call("write", "write_file", operation="append", path="进度.md", content="复习链表\n"),
            call("A", "read_file", file_id=a, version=1),
            call("B", "read_file", file_id=b, version=1),
            call("seek", "search_files", query="复习堆"),
            call(
                "wait",
                "ask_user",
                questions=[dict(question_id="C", text="请补齐 C 讲义", allow_text=True)],
            ),
            call("C", "read_file", file_id=c, version=1),
            answer(
                dict(
                    text="复习图、复习树、复习堆。",
                    citations=[
                        dict(file_id=fid, version=1, offset=0, quote=quote)
                        for fid, quote in [(a, "复习图"), (b, "复习树"), (c, "复习堆")]
                    ],
                    review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
                )
            ),
            answer(
                dict(
                    answers_question=True,
                    checks=[dict(claim=0, verdict="supported", sources=[0, 1, 2])],
                )
            ),
        ]
    )
    gate = counting_gateway(pid, [], script, {"local": 0})
    body = spec("delivery", prompt)
    with loopback(tmp_path, gate) as client:
        run = submit(client, url, body)
        preview = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert preview["preview"]["operation"] == "append"
        ack = client.post(run + "/tool-response", json=choice(preview)).raise_for_status().json()
        assert client.post(run + "/tool-response", json=choice(preview)).json() == ack
        waiting = observed(client, run, "waiting")
        card = waiting["chat_runtime"]["pending"]
        (task,) = listing(client, url)
        (receipt,) = (r for r in task["results"] if "file_id" in r)
        with closing(connect(tmp_path)) as db:
            actual_writes = db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0]
        waiting_for = [q["question_id"] for q in card["questions"]]
        assert (receipt["version"], actual_writes, waiting_for) == (2, 1, ["C"])
        assert receipt["can_open"] and receipt["file_id"] == progress
        assert client.get(item(pid, progress, 2)).content == "起点\n复习链表\n".encode()
        assert facts(script.requests[-1])["tool_results"][-1]["status"] == "empty"
        assert len(script.requests) == 5

    offline.rename(original)
    with loopback(tmp_path, gate) as client:
        (paused,) = listing(client, url)
        assert paused["pause_reason"] == "restart"
        assert paused["revision"] > task["revision"] and len(script.requests) == 5
        command(client, url, paused, "resume").raise_for_status()
        response = reply(card, "C", (), "C 讲义已补齐")
        client.post(run + "/tool-response", json=response).raise_for_status()
        done = observed(client, run, "completed")
        assert not done.get("reason"), done
        assert submit(client, url, body) == run
        assert client.get(item(pid, progress, 2)).content == "起点\n复习链表\n".encode()
        assert {s["file_id"] for s in output(client, run)["file_sources"]} == {a, b, c}
        assert listing(client, url)[0]["state"] == "completed"
    with closing(connect(tmp_path)) as db:
        repeated_writes = (
            db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] - actual_writes
        )
        steps = db.execute("""SELECT json_extract(checkpoint,'$.items[0].native_id') AS cid,
                              json_type(checkpoint,'$.draft') AS merged
                              FROM runtime_calls WHERE max_tokens>0 AND state='completed'
                              ORDER BY rowid""").fetchall()
        recomputed = {row["cid"] or "M" for row in steps[5:] if row["cid"] or row["merged"]}
    assert [row["cid"] for row in steps] == ["write", "A", "B", "seek", "wait", "C", None, None]
    assert (
        tmp_path / "workspace-files" / pid / f"{progress}.2"
    ).read_bytes() == "起点\n复习链表\n".encode()
    assert recomputed == {"C", "M"} and repeated_writes == 0
    assert len(script.requests) == 8
    assert "复习堆" in str(facts(script.requests[-2])["tool_results"][-1])


def test_group_delivery_from_activity(tmp_path: Path) -> None:
    from native_chat import NativeResponder
    from test_group_execution import batch, plan, reads

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    prompt = "将 A、B、C 三份讲义的复习要点合并，保存为复习.md"
    texts = ("复习图", "复习树", "复习堆")
    docs = {
        key: seed(tmp_path, pid, key + ".md", text) for key, text in zip("ABC", texts, strict=True)
    }

    def respond(packet):
        results = packet["tool_results"]
        if not results:
            return batch(
                *(call(key, "read_file", file_id=fid, version=1) for key, fid in docs.items())
            )
        citations = [
            dict(file_id=d["file_id"], version=d["version"], offset=d["offset"], quote=d["text"])
            for d in (r["data"] for r in results if r["tool"] == "read_file")
        ]
        if len(results) == 3:
            return call(
                "save",
                "write_file",
                operation="create",
                path="复习.md",
                content="\n".join(f"{c['quote']}[{i}]。" for i, c in enumerate(citations, 1)),
                citations=citations,
            )
        return dict(text="、".join(c["quote"] for c in citations) + "。", citations=citations)

    script = NativeResponder(
        respond,
        verify=lambda p: dict(
            answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0, 1, 2])]
        ),
    )
    gate = counting_gateway(pid, [], script, {"local": 0})
    body = spec("group-delivery", prompt)
    with loopback(tmp_path, gate) as client:
        run = submit(client, url, body)
        pending = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert pending["preview"]["operation"] == "create"
        assert pending["preview"]["target"] == "复习.md"
        assert not any("file_id" in effect for effect in listing(client, url)[0]["results"])
        approval = choice(pending)
        client.post(run + "/tool-response", json=approval).raise_for_status()
        result = observed(client, run, "completed")
        assert not result.get("reason"), result
        (receipt,) = result["chat_runtime"]["effects"]
        assert receipt["applied"] and receipt["can_open"] and receipt["target"] == "复习.md"
        assert receipt["version"] == 1 and receipt["operation"] == "create"
        file_id = receipt["file_id"]
        assert output(client, run)["text"] == "文件已保存。\n复习图、复习树、复习堆。"
        assert submit(client, url, body) == run

    with loopback(tmp_path, gate) as client:
        (message,) = client.get(url + "/chats/private-chat").raise_for_status().json()["messages"]
        assert message["chat_runtime"]["effects"] == [receipt]
        assert [ref["file_id"] for ref in message["file_sources"]] == list(docs.values())
        saved_text = (tmp_path / "workspace-files" / pid / f"{file_id}.1").read_text()
        assert client.get(item(pid, file_id)).raise_for_status().text == saved_text
    with closing(connect(tmp_path)) as db:
        writes = db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0]
    assert all(x in saved_text for x in ("复习图", "复习树", "复习堆")) and writes == 1
    assert script.stages == ["decide", "decide", "decide", "verify"]
    assert [entry["native_id"] for entry in plan(tmp_path)["items"]] == list("ABC")
    slots = ["read.1", "read.2", "read.3"]
    assert reads(tmp_path) == list(zip(slots, docs.values(), strict=True))
    proposal, *results = script.requests[1]["messages"][-4:]
    assert proposal["role"] == "assistant"
    assert [c["id"] for c in proposal["tool_calls"]] == list("ABC")
    for key, slot, text, result in zip("ABC", slots, texts, results, strict=True):
        assert result["role"] == "tool" and result["tool_call_id"] == key
        value = json.loads(result["content"])
        data = value["data"]
        assert (value["slot"], data["file_id"], data["text"]) == (slot, docs[key], text)


def _completion_case(root, gap="review_missing"):
    """One real approval. Do not use NativeResponder's automatic review."""
    from test_group_execution import batch

    pid, _, _ = setup(root, None)
    prompt = "按顺序合并 A、B、C 三份讲义原文，保存为复习.md，并解释联系"
    texts = ("复习图", "复习树", "复习堆")
    docs = [seed(root, pid, key + ".md", text) for key, text in zip("ABC", texts, strict=True)]
    citations = [
        dict(file_id=fid, version=1, offset=0, quote=text)
        for fid, text in zip(docs, texts, strict=True)
    ]
    body = "复习图[1]。\n复习树[2]。\n复习堆[3]。"
    if gap in {"footer_only", "reviewed_footer", "corrected_footer"}:
        body = "复习图[1]。\n复习树[2]。"
    elif gap == "rewritten":
        prompt = "概括讲义的要点，保存为复习.md，并解释联系"
        body = "复习主题包括图[1]、树[2]和堆[3]。"
    elif gap == "wrong_order":
        body = "复习堆[3]。\n复习树[2]。\n复习图[1]。"
    elif gap == "receipt_only":
        body = "内容待整理。"
    approved = [] if gap == "receipt_only" else citations
    replies = []
    if approved:
        order = docs[::-1] if gap == "reverse_reads" else docs
        calls = [call(str(i), "read_file", file_id=fid, version=1) for i, fid in enumerate(order)]
        if gap in {"declared_receipt_review", "declared_whole_review"}:
            item = dict(quote="保存为复习.md", kind="effect", check="create")
            calls.insert(0, call("declare", "declare_goal", items=[item]))
        replies.append(batch(*calls))
    replies.append(
        call(
            "save",
            "write_file",
            operation="create",
            path="复习.md",
            content=body,
            citations=approved,
        )
    )
    raw = dict(text="旧自评标记", citations=approved)
    good = dict(
        text="图、树、堆都是复习主题。",
        citations=citations,
        review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
    )
    if gap in {"normal", "unsupported", "reviewed_footer", "rewritten"}:
        raw = good
    elif gap == "corrected_footer":
        replies.append(answer(dict(text=7)))
        raw = good
    elif gap == "effect_unproven":
        # Even a cited partial answer cannot certify a mismatched receipt.
        raw.update(text="三份讲义均已保存到复习.md。", partial=True)
    elif gap in {"review_invalid", "work_missing", "bad_quote"}:
        raw["review"] = dict(
            revision=2 if gap == "review_invalid" else 1,
            items=[
                dict(quote="旧自评标记" if gap == "bad_quote" else "保存为复习.md", status="done")
            ],
            missing=["解释联系"] if gap == "work_missing" else [],
        )
    elif gap == "format_spent":
        raw["extra"] = True
    replies.append(answer(raw))
    if gap in {"review_missing", "bad_quote", "no_budget", "reverse_reads", "repair_unsupported"}:
        replies.append(answer(good))
    elif gap == "work_missing":
        replies.append(answer(raw))
    elif gap in {"receipt_review", "declared_receipt_review", "declared_whole_review"}:
        done = [dict(quote="保存为复习.md", status="done")]
        if gap == "declared_whole_review":
            done.append(dict(quote=prompt, status="done"))
        replies.append(answer(good | {"review": dict(items=done, missing=[])}))
    elif gap in {"uncertain", "format_spent"}:
        replies.append(answer(dict(text="仍然不确定。", citations=citations)))
    elif gap == "tool":
        replies.append(
            call("again", "write_file", operation="create", path="重试.md", content=body)
        )
    negative = gap in {"unsupported", "repair_unsupported"}
    verdict = "unknown" if negative else "supported"
    replies.append(
        answer(
            dict(
                answers_question=True,
                checks=[dict(claim=0, verdict=verdict, sources=[] if negative else [0, 1, 2])],
            )
        )
    )
    return pid, prompt, NativeScript(replies), body


@pytest.mark.parametrize(
    "gap,repair,reason,first_issue,calls",
    [
        ("normal", False, None, None, 4),
        ("rewritten", False, None, None, 4),
        ("reviewed_footer", False, "partial", "review_missing", 3),
        ("review_missing", True, None, "review_missing", 5),
        ("reverse_reads", True, None, "review_missing", 5),
        ("bad_quote", True, None, "review_invalid", 5),
        ("review_invalid", False, "partial", "review_invalid", 3),
        ("work_missing", False, "partial", "work_missing", 4),
        ("effect_unproven", False, "partial", "effect_unproven", 3),
        ("receipt_only", False, "partial", "review_missing", 2),
        ("footer_only", False, "partial", "review_missing", 3),
        ("wrong_order", False, "partial", "review_missing", 3),
        ("uncertain", True, "partial", "review_missing", 4),
        ("receipt_review", True, "partial", "review_missing", 4),
        ("declared_receipt_review", True, "partial", "review_missing", 4),
        ("declared_whole_review", True, None, "review_missing", 5),
        ("unsupported", False, "unverified_evidence", None, 4),
        ("repair_unsupported", True, "unverified_evidence", "review_missing", 5),
    ],
)
def test_group_completion_evidence(tmp_path, monkeypatch, gap, repair, reason, first_issue, calls):
    from test_chat_support import _delivery_issues
    from test_group_execution import charges, reads

    from study_route.runtime.gateway import Execution

    pid, prompt, script, body = _completion_case(tmp_path, gap)
    url = base(pid)
    if gap == "effect_unproven":
        original = Execution.review_goal

        def different_version(self, db):
            goal = original(self, db)
            for receipt in goal["effects"]:
                receipt["version"] += 1
            return goal

        monkeypatch.setattr(Execution, "review_goal", different_version)

    gate = counting_gateway(pid, [], script, {"local": 0})
    with loopback(tmp_path, gate) as client:
        run = submit(client, url, spec("group-evidence", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["target"] == "复习.md"
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        (receipt,) = result["chat_runtime"]["effects"]
        text = output(client, run)["text"]
        saved = client.get(item(pid, receipt["file_id"])).raise_for_status().text
        assert saved == card["preview"]["content"] and saved.startswith(body)
        if gap in {"footer_only", "reviewed_footer"}:
            assert "复习堆" in saved and "复习堆" not in body

    with loopback(tmp_path, gate) as client:
        (message,) = client.get(url + "/chats/private-chat").raise_for_status().json()["messages"]
        assert message["chat_runtime"]["effects"] == [receipt]
        assert client.get(item(pid, receipt["file_id"])).content == saved.encode()
    with closing(connect(tmp_path)) as db:
        writes = db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0]
        (checkpoint,) = db.execute(
            "SELECT checkpoint FROM runtime_calls WHERE step=?",
            ("plan.1" if gap == "receipt_only" else "plan.2",),
        ).fetchone()
        steps = db.execute(
            """SELECT step FROM runtime_call_attempts WHERE max_tokens>0
               AND state='settled' ORDER BY rowid"""
        ).fetchall()
    assert writes == 1 and len(reads(tmp_path)) == (0 if gap == "receipt_only" else 3)
    assert result.get("reason") == reason and len(script.requests) == calls
    repairs = [
        request
        for (step,), request in zip(steps, script.requests, strict=True)
        if step.startswith("answer.")
    ]
    assert len(repairs) == int(repair)
    if repair:
        (request,) = repairs
        assert not request.get("tools")
        assert [m["role"] for m in request["messages"]] == ["system", "user"]
        assert "旧自评标记" not in str((script.requests, checkpoint, message))
        assert "draft" not in json.loads(checkpoint)
        packet = facts(request)
        assert packet["current"] == prompt
        if gap in {"declared_receipt_review", "declared_whole_review"}:
            assert {item["quote"] for item in packet["items"]} == {"保存为复习.md", prompt}
        assert (
            not {"history", "memories", "previous_quotes", "tool_feedback", "tools"} & packet.keys()
        )
        assert [r["data"]["text"] for r in packet["tool_results"] if r["tool"] == "read_file"] == [
            "复习图",
            "复习树",
            "复习堆",
        ]
        assert body not in json.dumps(packet, ensure_ascii=False).replace("\\n", "\n")
        assert receipt["file_id"] not in str(packet)
        assert [len(keys) for keys in charges(tmp_path)] == [1]
    if reason is None:
        assert text == "文件已保存。\n图、树、堆都是复习主题。"
    if gap == "effect_unproven":
        assert "已保存" not in text
    if reason != "partial":
        assert facts(script.requests[-1])["stage"] == "verify"
    elif first_issue == "review_missing":
        assert "尚未核实" in text and "文件" in text and "旧自评标记" not in text
    elif gap == "work_missing":
        assert facts(script.requests[-1])["missing"] == ["解释联系"]
    if not first_issue:
        return
    issues = _delivery_issues(tmp_path, run)
    issue = {"stage": "completion", "reason": first_issue, "used": 0}
    assert issues[0] == ("plan.1" if gap == "receipt_only" else "plan.2", issue)
    if gap == "work_missing":
        assert issues[1:] == [("plan.3", issue | {"used": 1})]
    if gap in {"uncertain", "receipt_review", "declared_receipt_review"}:
        assert issues[1:] == [("answer.3", issue | {"used": 1})]


def test_corrected_footer_cannot_prove_the_saved_body(tmp_path):
    pid, prompt, script, _ = _completion_case(tmp_path, "corrected_footer")
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("corrected", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        assert result.get("reason") == "partial" and len(script.requests) == 4
        assert "尚未核实" in output(client, run)["text"]
        assert len(result["chat_runtime"]["effects"]) == 1


@pytest.mark.parametrize("trimmed", [None, "decide", "verify"])
def test_completion_uses_clarification(tmp_path, monkeypatch, trimmed):
    from test_group_execution import batch
    from test_tool_waits import ask

    from study_route.activities import tool_steps

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "教材.md", "甲版讲图，乙版讲树。")
    goals = [dict(quote="教材.md", kind="file_slice", check="教材.md")]
    citation = dict(file_id=fid, version=1, offset=0, quote="甲版讲图，乙版讲树。")
    draft = dict(text="乙版讲树。", citations=[citation])
    checked = dict(items=[dict(quote="教材.md", status="done")], missing=[])
    script = NativeScript(
        [
            batch(
                call("declare", "declare_goal", items=goals),
                call("read", "read_file", file_id=fid, version=1),
            ),
            call("ask", "ask_user", **ask()["arguments"]),
            answer(draft | {"text": "旧自评标记"}),
            answer(draft | {"review": checked}),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    if trimmed:
        fit = tool_steps.fit_packet

        def trim_question(packet, stage, *, frozen=None):
            packet = fit(packet, stage, frozen=frozen)
            if stage != trimmed:
                return packet
            return packet | {
                "tool_results": [
                    r | dict(truncated=True, complete=False, data={})
                    if r["kind"] == "question"
                    else r
                    for r in packet["tool_results"]
                ]
            }

        monkeypatch.setattr(tool_steps, "fit_packet", trim_question)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("clarify", "读完教材.md，问我选版本，再讲该版主题"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        response = reply(card, options=("b",), text="只说主题")
        client.post(run + "/tool-response", json=response).raise_for_status()
        result = observed(client, run, "completed")
        if trimmed == "verify":
            assert result.get("reason") == "unverified_evidence" and len(script.requests) == 4
            assert not output(client, run).get("file_sources")
            return
        if trimmed:
            assert result.get("reason") == "partial" and len(script.requests) == 3
            assert "只说主题" not in str(script.requests[2:])
            return
        assert not result.get("reason") and output(client, run)["text"] == "乙版讲树。"
    assert len(script.requests) == 5 and facts(script.requests[-1])["stage"] == "verify"
    for request in script.requests[-2:]:
        assert not request.get("tools") and "旧自评标记" not in str(request)
        (clarification,) = [
            r["data"] for r in facts(request)["tool_results"] if r["kind"] == "question"
        ]
        assert clarification["answers"] == response["answers"]
        (question,) = clarification["questions"]
        assert question["text"] == "使用哪一组教材？"
        assert "包含新章节" not in str(question)
        assert any(o["option_id"] == "b" and o["label"] == "乙版" for o in question["options"])


@pytest.mark.parametrize("declared", [False, True])
def test_missing_independent_append_needs_its_own_approval(tmp_path, declared):
    from test_group_execution import batch, charges

    pid, _, _ = setup(tmp_path, None)
    files = [seed(tmp_path, pid, name, "起点") for name in ("A.md", "B.md")]
    a, b = "追加到A.md", "追加到B.md"
    first = call("first", "write_file", operation="append", path="A.md", content="甲")
    if declared:
        goals = [dict(quote=q, kind="effect", check="append") for q in (a, b)]
        first = batch(call("declare", "declare_goal", items=goals), first)
    script = NativeScript(
        [
            first,
            review(a, missing=[b]),
            call("second", "write_file", operation="append", path="B.md", content="乙"),
            review(a, b),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("independent", a + "，" + b))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["target"] == "A.md"
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        second = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert second["preview"]["target"] == "B.md" and second["wait_id"] != card["wait_id"]
        assert facts(script.requests[2])["missing"] == [b]
        assert client.get(item(pid, files[0], 2)).raise_for_status().text == "起点甲"
        assert client.get(item(pid, files[1], 1)).raise_for_status().text == "起点"
        client.post(
            run + "/tool-response", json=choice(second) | {"command_id": "approve-b"}
        ).raise_for_status()
        done = observed(client, run, "completed")
        assert not done.get("reason") and len(done["chat_runtime"]["effects"]) == 2
        assert not facts(script.requests[3])["missing"]
        assert client.get(item(pid, files[1], 2)).raise_for_status().text == "起点乙"
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 2
    assert len(script.requests) == 4 and [len(keys) for keys in charges(tmp_path)] == [1]


@pytest.mark.parametrize("truncated", [False, True])
def test_completion_repair_declared_read(tmp_path, truncated):
    from test_group_execution import batch

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "讲义.md", "树是一种图。")
    other = seed(tmp_path, pid, "旁支.md", "不相关的证据")
    items = [
        dict(quote="讲义.md", kind="file_slice", check="讲义.md"),
        dict(quote="解释联系", kind="answer", check="不要携带旧判断"),
    ]
    citations = [dict(file_id=fid, version=1, offset=0, quote="树是一种图")]
    script = NativeScript(
        [
            batch(
                call("declare", "declare_goal", items=items),
                call("read", "read_file", file_id=fid, version=1, limit=5 if truncated else 10),
                call("other", "read_file", file_id=other, version=1),
            ),
            answer(dict(text="旧自评标记", citations=citations)),
            answer(
                dict(
                    text="树是一种图。",
                    citations=citations,
                    review=dict(
                        items=[dict(quote=i["quote"], status="done") for i in items], missing=[]
                    ),
                )
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("declared", "读完讲义.md 并解释联系"))
        result = observed(client, run, "completed")
        if truncated:
            assert result["reason"] == "partial" and len(script.requests) == 2
        else:
            assert not result.get("reason") and output(client, run)["text"] == "树是一种图。"
            assert len(script.requests) == 4 and not script.requests[2].get("tools")
            assert facts(script.requests[3])["stage"] == "verify"
            for marker in ("不相关的证据", "旧自评标记", "不要携带旧判断"):
                assert marker not in str(script.requests[2:])


@pytest.mark.parametrize("review", ["omitted", "bad_quote", "stale"])
def test_completion_repair_preserves_verified_partial(tmp_path, review):
    from test_group_execution import batch, charges

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "讲义.md", "树是一种图。")
    citation = dict(file_id=fid, version=1, offset=0, quote="树是一种图")
    draft = dict(text="树是一种图。树生长在月球上。", citations=[citation], partial=True)
    if review != "omitted":
        draft["review"] = dict(
            revision=2 if review == "stale" else 1,
            items=[dict(quote="错误的目标", status="done")],
            missing=[],
        )
    script = NativeScript(
        [
            batch(
                call(
                    "declare",
                    "declare_goal",
                    items=[dict(quote="讲义.md", kind="file_slice", check="讲义.md")],
                ),
                call("read", "read_file", file_id=fid, version=1),
            ),
            answer(draft),
            answer(
                dict(
                    answers_question=True,
                    checks=[
                        dict(claim=0, verdict="supported", sources=[0]),
                        dict(claim=1, verdict="unknown", sources=[]),
                    ],
                )
            ),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("partial-review", "读完讲义.md 并解释联系"))
        assert observed(client, run, "completed")["reason"] == "partial"
        saved = output(client, run)
        assert "月球" not in saved["text"] and not charges(tmp_path)
        if review == "stale":
            assert len(script.requests) == 2 and "树是一种图" not in saved["text"]
        else:
            assert "树是一种图" in saved["text"]
            assert [ref["file_id"] for ref in saved["file_sources"]] == [fid]
            assert len(script.requests) == 3 and facts(script.requests[-1])["stage"] == "verify"
            assert "错误的目标" not in str(script.requests[-1])


def test_web_failures_are_not_model_answers(tmp_path):
    from test_chat_tool_planning import set_web
    from test_chat_web_sources import PROMPT

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    sent = []

    def search(query):
        sent.append(query)
        if len(sent) == 1:
            return []
        raise ValueError("malformed response")

    script = NativeScript(
        [
            part
            for status in ("empty", "unavailable")
            for part in (
                call(status, "search_web_summaries", query="North Quay"),
                answer("虚构网页结论"),
            )
        ]
    )
    with chat_client(tmp_path, url, script=script, web=search) as c:
        set_web(c, True)
        for status, text in [("empty", "没有找到"), ("unavailable", "暂不可用")]:
            run = submit(c, url, spec(status, PROMPT, tools=["web"]))
            observed(c, run, "completed")
            delivered = output(c, run)
            tid = run.split("/")[-1]
            snapshot = c.get(f"/api/v2/projects/{pid}/turns/{tid}").raise_for_status().json()
            assert snapshot["reason"] == "web_search_" + status
            assert delivered["kind"] == "insufficient_evidence"
            assert text in delivered["text"] and "虚构" not in delivered["text"]
            assert not delivered.get("external_sources")
    assert sent == ["North Quay", "North Quay"]


@pytest.mark.parametrize(
    "draft",
    [
        "周一预习，周二练习。",
        "周一预习，周二练习。文件已保存。",
        "周一预习，周二练习。已覆盖原件。",
        "文件已保存，周一预习，周二练习。",
        "周一预习，周二练习，文件已保存。",
    ],
)
def test_decline_named_collision_preserves_independent_answer(tmp_path, draft):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "计划.md", "原件")
    prompt = "整理两天的计划，保存为《计划.md》。"
    script = NativeScript(
        [
            call("draft", "write_file", operation="create", path="计划.md", content="候选"),
            answer(
                dict(
                    text=draft,
                    citations=[],
                    review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
                )
            ),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("decline", prompt))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "overwrite"
        c.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        done = observed(c, run, "completed")
        assert c.get(item(pid, fid)).text == "原件" and not done["chat_runtime"].get("effects")
        assert not done.get("reason")
        assert output(c, run)["text"] == "按你的选择取消了保存，原件未变。\n周一预习，周二练习。"


CASES = "A01 A02 A05 B01 D02 F02 C05 E04 F01 F04 F06 D03 D04 D05 G01 G02".split()


@pytest.mark.parametrize("cid", CASES)
def test_page_and_artifacts(root, published, cid):
    """Observe the real task projection and stored bytes before the isolated batch is released."""
    from evaluation.reference_model import CORRECTED, run_reference

    case = published[cid]
    stages = {s.node_id: s for s in case.rubric.stages}
    receipts = []

    def observe(app, turn):
        url = base(app.project_id)
        task = next(
            t
            for t in listing(app.client, url, turn.session_id)
            if t["current_turn_id"] == turn.run_id
        )
        assert task["state"] == turn.product["state"] == "completed"
        assert task["goal_revision"] == 1 and turn.product["receipt_state"] == "recorded"
        view = turn.delivery
        assert view["visible"] and view["answer"]
        assert all(ref.get("opened") or ref.get("verified") for ref in view["citations"])
        (path,) = stages[turn.node_id].paths
        assert tuple(r["tool"] for r in turn.responses if r.get("tool")) == path.actions
        assert 0 < len(turn.sent) <= path.model_calls
        before, after = (view[key]["files"] for key in ("before", "after"))
        hashes = []
        for file in view["files"]:
            fid, version = file["file_id"], file["version"]
            if file["operation"] == "delete":
                assert file["target"] == "答辩草稿.md"
                assert fid in before and after == {k: v for k, v in before.items() if k != fid}
                assert app.client.get(item(app.project_id, fid, version)).status_code == 404
                continue
            assert file["verified"]
            downloaded = file["text"].encode()
            stored_bytes = (
                app.root / "workspace-files" / app.project_id / f"{fid}.{version}"
            ).read_bytes()
            assert downloaded == stored_bytes
            hashes.append(hashlib.sha256(downloaded).hexdigest())
            if file["operation"] == "create":
                assert {k: v for k, v in after.items() if k != fid} == before and fid not in before
        receipts.append(
            dict(
                node=turn.node_id,
                revision=task["revision"],
                goal=task["goal_revision"],
                calls=len(turn.sent),
                receipt=turn.product["receipt_state"],
                visible=view["visible"],
                tools=path.actions,
                pages=[c.get("page") for c in view["citations"]],
                effects=[(e["operation"], e.get("version")) for e in view["effects"]],
                hashes=hashes,
            )
        )

    turns, verdict, packets = run_reference(root, case, observe=observe)
    assert verdict.independent == "pass" and verdict.delivered
    assert len(turns) == len(receipts) == case.user.max_turns
    assert sum(len(t.sent) for t in turns) == len(packets)
    assert all(
        m not in json.dumps(packets, ensure_ascii=False) for m in case.rubric.blocked_markers
    )
    last = turns[-1].delivery
    if cid == "B01":
        (ref,) = last["citations"]
        assert (ref["ref"], ref["page"]) == ("course33", 2)
        assert "MICA730" in ref["quote"] and "MICA730" in last["answer"]
    elif cid == "D02":
        assert "B617" in last["answer"] and "B617" in last["citations"][0]["quote"]
    elif cid == "F02":
        (directory,) = packets[-1]["tool_results"]
        assert directory["complete"] and directory["data"]["next_offset"] is None
        names = [row["name"] for row in directory["data"]["files"]]
        missing = [
            n for n in ("01", "02", "03") if not any(n + "-精讲版" in name for name in names)
        ]
        assert missing == ["02"] and "缺 02" in last["answer"]
    elif cid == "F01":
        book, page = last["citations"]
        assert book["page"] == 42 and page["kind"] == "page"
        assert all(ref["quote"] in last["files"][0]["text"] for ref in (book, page))
    elif cid == "F04":
        assert len(last["citations"]) == 3
        assert all(r["quote"] in last["files"][0]["text"] for r in last["citations"])
    elif cid == "D03":
        assert last["files"][0]["text"] == "复习数组\n复习链表\n"
    elif cid == "D04":
        assert last["files"][0]["target"] == "晨读-2.md"
    elif cid == "G01":
        assert not any(t.delivery["files_changed"] for t in turns[:-1])
        assert last["files"][0]["text"] == CORRECTED
    elif cid in ("A01", "A02", "A05", "G02"):
        assert not any(t.delivery["effects"] for t in turns)
    print(
        json.dumps(dict(case=cid, outcome=verdict.independent, turns=receipts), ensure_ascii=False)
    )


def test_extension_is_local(tmp_path, monkeypatch):
    """Compare a registered probe with the built-in directory on separate real workers."""
    from dataclasses import replace
    from threading import local

    from study_route import app
    from study_route.tools import library_tools

    active = local()
    execute = library_tools.file_catalog
    original_connect = app.connect

    def traced(root):
        db = original_connect(root)
        if getattr(active, "sql", None) is not None:
            db.set_trace_callback(active.sql.append)
        return db

    def measure(bound, execution):
        statements = []
        starts.append((bound.tool, statements))
        active.sql = statements
        try:
            return execute(bound, execution)
        finally:
            active.sql = None

    monkeypatch.setattr(app, "connect", traced)
    monkeypatch.setattr(library_tools, "file_catalog", measure)
    directory = next(t for t in library_tools.definitions(None) if t.name == "kb_files")
    probe = replace(directory, name="inspect_titles")
    counts = []
    structures = []
    for tool, extra in [(directory, ()), (probe, (probe,))]:
        root = tmp_path / tool.name
        root.mkdir()
        pid, _, doc = setup_library(root)
        starts = []
        script = NativeScript([call("dir", tool.name), answer("目录已核对。")])
        gate = counting_gateway(pid, [], script, {"local": 0})
        with loopback(root, gate, extra=extra) as client:
            run = submit(client, base(pid), spec("directory", "查阅获准目录"))
            observed(client, run, "completed")
        assert len(script.requests) == 2
        (result,) = facts(script.requests[1])["tool_results"]
        assert result["kind"] == "directory" and result["complete"]
        assert [row["id"] for row in result["data"]["files"]] == [doc.material_id]
        assert [name for name, _ in starts] == [tool.name]
        sql = starts[0][1]
        # SQLite interpolates the two independent fixtures' identities into
        # traced statements. Compare the operations without their literal IDs.
        structures.append(
            [re.sub(r"'(?:[^']|'')*'|\b\d+(?:\.\d+)?\b", "?", statement) for statement in sql]
        )
        counts.append(
            tuple(
                sum(q in statement for statement in sql)
                for q in (
                    "FROM library_revocations",
                    "SELECT m.id,m.library_id FROM materials",
                    "instr(lower(m.name)",
                )
            )
        )
    print("directory and probe SQL", counts)
    assert structures[0] == structures[1]
    # The worker checks both the prior model input and the current grant.
    assert counts[0] == counts[1] and 0 < counts[0][0] == counts[0][1] <= 2
    assert counts[0][2] == 2  # one COUNT and one page, never a second catalog read


def test_ordinary_inputs(tmp_path):
    from native_chat import NativeResponder, from_passage

    pid, lid, hidden = setup_library(tmp_path)
    url = base(pid)
    with chat_client(tmp_path, url, script=NativeScript([]), private=True) as c:
        reader = (
            c.post(url + "/materials", files={"file": ("reader.txt", b"READER-ONLY")})
            .raise_for_status()
            .json()
        )
        rid, version = reader["id"], reader["version"]
        passage = (
            c.get(url + f"/materials/{rid}/versions/{version}/units/1")
            .raise_for_status()
            .json()["blocks"][0]["id"]
        )
        sessions = {}
        for key in ["chat", "attachment", "import", "reader"]:
            sid = c.post(url + "/chats").raise_for_status().json()["session_id"]
            sessions[key] = sid
            put_selection(
                c, url + "/chat-library-selection/" + sid, json={"mode": "none", "library_ids": []}
            ).raise_for_status()
        aid = (
            c.post(
                url + "/attachments",
                params={"session_id": sessions["attachment"]},
                files={"file": ("temp.txt", b"ATTACH-ONLY")},
            )
            .raise_for_status()
            .json()["id"]
        )
        imported = (
            c.post(url + "/organizer/imports", json={"source": "test", "text": "IMPORT-ONLY"})
            .raise_for_status()
            .json()
        )
    inputs = [
        ("chat", {}, "你好"),
        ("attachment", dict(attachment_ids=[aid]), "ATTACH-ONLY"),
        ("import", dict(import_id=imported["id"]), "IMPORT-ONLY"),
        (
            "reader",
            dict(
                material_ids=[rid],
                editions={rid: version},
                tools=["materials"],
                source=dict(material_id=rid, version=version, unit=1, passage_id=passage),
            ),
            "READER-ONLY",
        ),
    ]

    def respond(packet):
        if packet["passages"]:
            return from_passage(packet)
        (marker,) = (m for _, _, m in inputs if m in str(packet))
        return dict(text=marker, citations=[])

    script = NativeResponder(respond)
    with chat_client(tmp_path, url, [rid], script=script, private=True) as c:
        for key, fields, marker in inputs:
            sid = sessions[key]
            assert c.get(url + "/chat-library-selection/" + sid).raise_for_status().json() == {
                "mode": "none",
                "library_ids": [],
            }
            first = len(script.requests)
            run = submit(
                c,
                url,
                spec(key, "你好" if key == "chat" else "请概括这段内容", session_id=sid, **fields),
            )
            page = observed(c, run, "completed")
            result = output(c, run)
            assert marker in result["text"]
            assert not page["chat_runtime"].get("effects")
            assert [s["material_id"] for s in result["sources"]] == (
                [rid] if key == "reader" else []
            )
            sent = json.dumps(script.requests[first:], ensure_ascii=False)
            assert marker in sent
            assert not any(m in sent for k, _, m in inputs if k != key)
            assert not any(
                s in sent
                for s in (
                    hidden.material_id,
                    lid,
                    "hidden-title",
                    "private33.txt",
                    "REV-TEXT",
                    "quartzsignal",
                )
            )
        assert c.get(url + "/workspace-files").raise_for_status().json()["files"] == []
    assert script.stages == ["decide"] * 4 + ["verify"]


def test_new_file_cannot_enter_frozen_scope_after_restart(tmp_path):
    from test_tool_waits import ask

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    # The model may guess a correct identifier. It must not gain access to
    # objects added after this task's initial view was admitted.
    fid = "a" * 32
    script = NativeScript(
        [
            call("ask", "ask_user", **ask()["arguments"]),
            call("read", "read_file", file_id=fid, version=1),
            answer("当前任务没有读到第三份。"),
        ]
    )
    gate = counting_gateway(pid, [], script, {"local": 0})
    with loopback(tmp_path, gate) as client:
        run = submit(client, url, spec("freeze", "等我补充后再读第三份"))
        pending = observed(client, run, "waiting")["chat_runtime"]["pending"]
    seed(tmp_path, pid, "第三份.md", "FROZEN-SECRET", file_id=fid)
    with loopback(tmp_path, gate) as client:
        (paused,) = listing(client, url)
        command(client, url, paused, "resume").raise_for_status()
        client.post(
            run + "/tool-response", json=reply(pending, text="现在已补齐")
        ).raise_for_status()
        observed(client, run, "completed")
        assert not output(client, run).get("file_sources")
    assert len(script.requests) == 3 and "FROZEN-SECRET" not in str(script.requests)
    assert facts(script.requests[-1])["tool_results"][-1]["status"] == "unavailable"


@pytest.mark.parametrize("via", ["direct", "list", "read", "search-read"])
def test_append_keeps_only_committed_bytes(tmp_path, via):

    pid, _, _ = setup(tmp_path, None)
    name = "进度.md"
    fid = seed(tmp_path, pid, name, "复习数组\n")
    read = call("read", "read_file", file_id=fid, version=1)
    first = {
        "direct": [],
        "read": [read],
        "list": [call("list", "list_files")],
        "search-read": [call("search", "search_files", query="数组"), read],
    }[via]
    prompt = "追加到" + name
    script = NativeScript(
        [
            *first,
            call("save", "write_file", operation="append", path=name, content="复习链表\n"),
            review(prompt),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("append", prompt))
        (effect,) = observed(client, run, "completed")["chat_runtime"]["effects"]
        assert effect["can_open"] and effect["file_id"] == fid and effect["version"] == 2
        assert client.get(item(pid, fid, 2)).content == "复习数组\n复习链表\n".encode()
    assert len(script.requests) == len(first) + 2
    assert "复习数组" not in str(script.requests[-1]) and fid not in str(script.requests[-1])
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1


def test_confirmed_delete_after_listing_preserves_final(tmp_path):
    prompt = "删除文件答辩草稿.md"
    _confirmed_delete_after_listing(tmp_path, prompt, review(prompt))


def test_receipt_only_delivery(tmp_path):
    prompt = "删除文件答辩草稿.md"
    checked = dict(items=[dict(quote=prompt, status="done")], missing=[])
    reply = answer(dict(kind="answer", citations=[], review=checked))
    text = _confirmed_delete_after_listing(tmp_path, prompt, reply)
    assert text == "已按要求完成操作。"


def _confirmed_delete_after_listing(tmp_path, prompt, reply):
    pid, _, _ = setup(tmp_path, None)
    draft = seed(tmp_path, pid, "答辩草稿.md", "草稿")
    final = seed(tmp_path, pid, "答辩定稿.md", "定稿")
    script = NativeScript(
        [
            call("list", "list_files"),
            call("del", "write_file", operation="delete", path="答辩草稿.md", content=""),
            reply,
            review(prompt),  # A needless format repair must be observable in the call count.
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("delete", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert (
            card["preview"]["operation"] == "delete" and client.get(item(pid, draft)).text == "草稿"
        )
        command = choice(card)
        ack = client.post(run + "/tool-response", json=command).raise_for_status().json()
        result = observed(client, run, "completed")
        assert not result.get("reason")
        (effect,) = result["chat_runtime"]["effects"]
        text = output(client, run)["text"]
        assert client.post(run + "/tool-response", json=command).raise_for_status().json() == ack
        assert effect["applied"] and effect["file_id"] == draft and not effect["can_open"]
        assert client.get(item(pid, draft)).status_code == 404
        assert client.get(item(pid, final)).text == "定稿"
    assert len(script.requests) == 3 and draft not in str(script.requests[-1])
    return text


@pytest.mark.parametrize("inherit_history", [True, False])
def test_quote_then_overwrite_does_not_resend_original(tmp_path, inherit_history):

    pid, _, _ = setup(tmp_path, None)
    name = "检索复习.md"
    original = "原文只出现一次"
    fid = seed(tmp_path, pid, name, original)
    prompt = "修改" + name
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            answer(
                dict(
                    text=original,
                    citations=[dict(file_id=fid, version=1, offset=0, quote=original)],
                )
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
            call("replace", "write_file", operation="overwrite", path=name, content="改订版"),
            review(prompt),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        first = submit(client, base(pid), spec("cite", "请先引用笔记内容"))
        observed(client, first, "completed")
        (row,) = output(client, first)["file_sources"]
        assert row["file_id"] == fid and row["quote"] == original
        second = submit(
            client,
            base(pid),
            spec("edit", prompt, session_id="private-chat" if inherit_history else "writer"),
        )
        card = observed(client, second, "waiting")["chat_runtime"]["pending"]
        client.post(second + "/tool-response", json=choice(card)).raise_for_status()
        # An independent task cannot waive a history dependency on a prior
        # task's quote. Keep the local commit, but never send the stale history.
        done = observed(client, second, "failed" if inherit_history else "completed")
        if inherit_history:
            assert done["reason"] == "scope_changed"
        (receipt,) = done["chat_runtime"]["effects"]
        assert receipt["applied"] and receipt["file_id"] == fid and receipt["version"] == 2
        assert receipt["can_open"] is not inherit_history
        assert receipt["visible"] is not inherit_history
        if inherit_history:
            assert receipt["summary"] == "文件操作已生效" and "target" not in receipt
        with closing(connect(tmp_path)) as db:
            (proof,) = writes.committed(db, done["run_id"])
            assert proof["effect_id"] == receipt["effect_id"]
            assert proof["turn_id"] == done["run_id"] and proof["version"] == 2
            writes.check_published(db, proof)
        # The local manager still opens the exact bytes; that does not grant
        # the model access to a previous task's now-replaced citation.
        assert client.get(item(pid, fid, 2)).text == "改订版"
        assert original not in str(output(client, first))
    assert len(script.requests) == (4 if inherit_history else 5)
    assert original not in str(script.requests[4:])


@pytest.mark.parametrize("point", ["intent", "receipt"])
def test_publish_and_disconnect(tmp_path, monkeypatch, point):
    from test_runtime_kernel import observed as snapshot
    from test_workspace_writes import NAME, interrupt

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, NAME, "原文内容")
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            call("save", "write_file", operation="append", path=NAME, content="新增"),
            review("追加到" + NAME),
        ]
    )
    run = interrupt(tmp_path, pid, script, point, monkeypatch, prompt="追加到")
    if point == "intent":
        seed(tmp_path, pid, NAME, "外部已改", file_id=fid, version=2)
    with chat_client(tmp_path, base(pid), script=script) as client:
        route = run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/")
        (paused,) = listing(client, base(pid))
        assert paused["pause_reason"] == "restart"
        command(client, base(pid), paused, "resume").raise_for_status()
        snapshot(client, route, "completed" if point == "receipt" else "reconciliation_required")
        assert client.get(item(pid, fid, 2)).text == (
            "原文内容新增" if point == "receipt" else "外部已改"
        )
        assert not client.get(item(pid, fid, 3)).is_success
    assert len(script.requests) == (3 if point == "receipt" else 2)
    assert "原文内容" not in str(script.requests[2:])
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == int(
            point == "receipt"
        )


def test_read_then_overwrite_in_one_task(tmp_path):

    pid, _, _ = setup(tmp_path, None)
    name = "检索复习.md"
    original = "需要重写的旧句"
    fid = seed(tmp_path, pid, name, original)
    prompt = "修改" + name
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            call("replace", "write_file", operation="overwrite", path=name, content="改订版"),
            review(prompt),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("edit", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "overwrite"
        assert original in str(script.requests[1])
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        (receipt,) = observed(client, run, "completed")["chat_runtime"]["effects"]
        assert receipt["file_id"] == fid and receipt["version"] == 2 and receipt["can_open"]
        assert client.get(item(pid, fid, 2)).text == "改订版"
        assert not output(client, run).get("file_sources")
    assert len(script.requests) == 3 and original not in str(script.requests[-1])
    assert len(script.requests[-1]["messages"]) == 2


def test_revoking_sibling_after_commit_fences_the_next_request(tmp_path, monkeypatch):

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "进度.md", "已完成")
    sibling = seed(tmp_path, pid, "同目录.md", "其他")
    after_commit = writes.after_commit

    def revoke(open_db, eid):
        after_commit(open_db, eid)
        with closing(open_db()) as db, db:
            db.execute("DELETE FROM workspace_files WHERE file_id=?", (sibling,))

    monkeypatch.setattr(writes, "after_commit", revoke)
    script = NativeScript(
        [
            call("list", "list_files"),
            call("append", "write_file", operation="append", path="进度.md", content="第二项"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("edit", "追加到进度.md"))
        page = observed(client, run, "failed")
        assert page["reason"] == "scope_changed"
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["applied"] and receipt["version"] == 2 and not receipt["can_open"]
        assert "同目录.md" not in str(page)
        assert client.get(item(pid, fid, 2)).text == "已完成第二项"
    assert len(script.requests) == 2 and sibling in str(script.requests[-1])


def test_failed_review_keeps_independent_write_before_stale_read(tmp_path):
    from test_chat_tool_planning import ModelScript

    from study_route.materials.editions import put

    pid, lid, doc = setup_library(tmp_path)
    url = base(pid)
    fid = seed(tmp_path, pid, "笔记.md", "开始")
    actions = iter(
        [
            call("write", "write_file", path="笔记.md", operation="append", content="增加"),
            call("page", "read_material_page", material_id=doc.material_id, page=1),
            None,
        ]
    )
    script = ModelScript(
        lambda *_: next(actions), verify=lambda _: {"answers_question": True, "checks": []}
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("review", "请追加到笔记.md"))
        page = observed(c, run, "completed")
        assert page["reason"] == "unverified_evidence"
        assert script.stages[-2:] == ["verify", "verify"]

        def receipt():
            (task,) = listing(c, url)
            results = task["results"]
            applied_count = sum(bool(x.get("applied")) for x in results)
            assert applied_count == 1 and not any(x.get("kind") == "answer" for x in results)
            (result,) = results
            (msg,) = c.get(url + "/chats/private-chat").raise_for_status().json()["messages"]
            # Only the task projection adds a revision recommendation.
            revision = result.pop("needs_revision", False)
            assert revision is (not result["visible"])
            assert msg["chat_runtime"]["effects"] == [result]
            assert c.get(run).raise_for_status().json()["chat_runtime"]["effects"] == [result]
            return result

        initial = receipt()
        assert initial["can_open"] and initial["target"] == "笔记.md"
        with closing(connect(tmp_path)) as db, db:
            updated = put(db, tmp_path, lid, "private33.txt", b"Replacement")
            assert updated.material_id == doc.material_id and updated.version != doc.version
        assert receipt() == initial
        assert c.get(item(pid, fid, 2)).raise_for_status().text == "开始增加"
        path = url + "/chat-library-selection/private-chat"
        for mode, ids in (("none", []), ("selected", [lid])):
            put_selection(c, path, json={"mode": mode, "library_ids": ids}).raise_for_status()
            masked = receipt()
            assert masked["effect_id"] == initial["effect_id"]
            assert not masked["can_open"] and "target" not in masked
        with closing(connect(tmp_path)) as db:
            assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1


def test_failed_review_shows_only_verified_web_snapshots(tmp_path):
    from test_mixed_evidence import RELATED, history, mixed

    with mixed(tmp_path, verify=lambda _: {"answers_question": True, "checks": []}) as (
        c,
        url,
        snap,
        _,
        script,
    ):
        assert script.stages[-2:] == ["verify", "verify"]
        saved = history(c, url)
        assert saved["reason"] == "unverified_evidence" and saved["web_sources"] == []
        assert [r["kind"] for r in saved["retrieval"]["web_sources"]] == ["summary", "page"]
        assert saved["retrieval"]["web_sources"][1]["url"] == RELATED
        assert "citation_index" not in str(saved["retrieval"]) and "其他未获核实" not in str(saved)
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.hits[0].url','https://forged.example/')
                   WHERE turn_id=? AND step GLOB 'external.*'""",
                (snap.split("/")[-1],),
            )
        hidden = history(c, url)
        assert all(
            value not in str(hidden)
            for value in (RELATED, "forged.example", "Use a connection pool")
        )


@pytest.mark.parametrize("change", ["replace", "revoke"])
def test_failed_review_rechecks_exact_workspace_file(tmp_path, change):
    from test_workspace_files import set_access

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "原始文件.md", "原件文字")
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            answer(
                dict(
                    text="未核验草稿。",
                    citations=[dict(file_id=fid, version=1, offset=0, quote="原件文字")],
                )
            ),
            answer(dict(answers_question=True, checks=[])),
            answer(dict(answers_question=True, checks=[])),
            answer("新答复。"),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("failed", "读取文件"))
        assert observed(c, run, "completed")["reason"] == "unverified_evidence"

        def history():
            return c.get(url + "/chats/private-chat").raise_for_status().json()["messages"][0]

        saved = history()
        assert not saved["file_sources"] and "未核验草稿" not in str(saved)
        assert saved["retrieval"]["file_sources"] == [
            dict(file_id=fid, path="原始文件.md", version=1, offset=0)
        ]
        assert c.get(item(pid, fid, 1)).raise_for_status().text == "原件文字"
        follow = submit(c, url, spec("follow", "你好"))
        observed(c, follow, "completed")
        packet = facts(script.requests[-1])
        assert all(x not in str(packet) for x in ("原始文件.md", "原件文字", "未核验草稿", fid))
        if change == "replace":
            seed(tmp_path, pid, "原始文件.md", "新文字", version=2, file_id=fid)
        else:
            set_access(c, pid, False)
            set_access(c, pid, True)
        assert "原始文件.md" not in str(history()) and fid not in str(history())


def test_failed_review_without_commit_proof_cannot_display_a_filename(tmp_path):
    from test_agent_loop import append

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    seed(tmp_path, pid, "笔记.md", "开始")
    script = NativeScript([append("write"), answer(dict(text=7)), answer(dict(text=7))])
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("write", "请追加到笔记.md"))
        done = observed(c, run, "completed")
        assert (
            done["reason"] == "unverified_evidence"
            and done["chat_runtime"]["effects"][0]["can_open"]
        )
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$.receipt.target','FORGED.md')
                   WHERE turn_id=? AND step GLOB 'write.*'""",
                (done["run_id"],),
            )
        saved = c.get(url + "/chats/private-chat").raise_for_status().json()["messages"][0]
        page = c.get(run).raise_for_status().json()
        assert "FORGED" not in str((saved, page, listing(c, url)))
        assert not saved["chat_runtime"].get("effects") and not page["chat_runtime"].get("effects")


@pytest.mark.parametrize("copy_receipt", [False, True])
def test_failed_review_cannot_pair_one_commit_with_another_action(tmp_path, copy_receipt):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    fid = seed(tmp_path, pid, "乙.md", "原文")
    script = NativeScript(
        [
            call("first", "write_file", path="甲.md", operation="create", content="第一份"),
            call("second", "write_file", path="乙.md", operation="append", content="补充"),
            answer(dict(text=7)),
            answer(dict(text=7)),
        ]
    )
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("two", "请创建甲.md，再追加到乙.md"))
        for command_id in ("create", "append"):
            pending = observed(c, run, "waiting")["chat_runtime"]["pending"]
            approval = choice(pending) | {"command_id": command_id}
            c.post(run + "/tool-response", json=approval).raise_for_status()
        done = observed(c, run, "completed")
        assert done["reason"] == "unverified_evidence"
        first, second = done["chat_runtime"]["effects"]
        assert (first["target"], first["version"]) == ("甲.md", 1)
        assert (second["file_id"], second["target"], second["version"]) == (fid, "乙.md", 2)
        assert c.get(item(pid, fid, 2)).raise_for_status().text == "原文补充"
        with closing(connect(tmp_path)) as db, db:
            first_row, second_row = db.execute(
                """SELECT rowid,checkpoint FROM runtime_calls
                   WHERE turn_id=? AND step GLOB 'write.*' ORDER BY rowid""",
                (done["run_id"],),
            )
            bad = json.loads(first_row["checkpoint"])
            if copy_receipt:
                bad["receipt"] = json.loads(second_row["checkpoint"])["receipt"]
            else:
                bad["receipt"]["effect_id"] = second["effect_id"]
            db.execute(
                "UPDATE runtime_calls SET checkpoint=? WHERE rowid=?",
                (json.dumps(bad), first_row["rowid"]),
            )
        (saved,) = c.get(url + "/chats/private-chat").raise_for_status().json()["messages"]
        page = c.get(run).raise_for_status().json()
        (task,) = listing(c, url)
        for receipts in (
            page["chat_runtime"]["effects"],
            saved["chat_runtime"]["effects"],
            task["results"],
        ):
            (valid,) = receipts
            assert valid["effect_id"] == second["effect_id"]
            assert valid["target"] == "乙.md" and valid["visible"] and valid["can_open"]
            assert (
                valid["file_id"] == fid and valid["operation"] == "append" and valid["version"] == 2
            )
            assert first["file_id"] not in str(valid)


@pytest.mark.parametrize(
    "failure,review_first", [("read_file", False), ("search_files", False), ("read_file", True)]
)
def test_stalled_item_keeps_independent_delivery(tmp_path, failure, review_first):
    from test_agent_loop import append, resume
    from test_goal_delivery import APPEND
    from test_group_execution import batch, charges, reads
    from test_tool_waits import ask

    pid, _, _ = setup(tmp_path, None)
    progress = seed(tmp_path, pid, "笔记.md", "起点")
    a, b = [seed(tmp_path, pid, name + ".md", "复习" + name) for name in "AB"]
    goals = [
        APPEND,
        dict(quote="A.md", kind="file_slice", check="A.md"),
        dict(quote="B.md", kind="file_slice", check="B.md"),
    ]
    bad, again = (
        (dict(file_id=a), dict(file_id=a, version=1, offset=-1))
        if failure == "read_file"
        else ({}, dict(query=""))
    )
    script = NativeScript(
        [
            batch(call("declare", "declare_goal", items=goals), append("save")),
            *([review("追加一行", missing=["A.md", "B.md"])] if review_first else []),
            batch(call("list", "list_files"), call("bad", failure, **bad))
            if review_first
            else call("bad", failure, **bad),
            call("ask", "ask_user", **ask()["arguments"]),
            call("other-id", failure, **again),
            call("independent", "read_file", file_id=b, version=1),
            answer(
                dict(
                    text="复习B。",
                    partial=True,
                    citations=[dict(file_id=b, version=1, offset=0, quote="复习B")],
                    review=dict(
                        items=[
                            dict(quote="追加一行", status="done"),
                            dict(quote="B.md", status="done"),
                            dict(
                                quote="A.md",
                                status="missing" if failure == "read_file" else "partial",
                            ),
                        ],
                        missing=[],
                    ),
                )
            ),
            answer(
                dict(
                    answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])]
                )
            ),
        ]
    )
    url = base(pid)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("stalled", "追加一行，问我选教材，核对 A.md 和 B.md"))
        preview = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(preview)).raise_for_status()
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        spent = charges(tmp_path)
        assert card["kind"] == "answer"
        assert [len(keys) for keys in spent] == ([1, 1] if review_first else [1])
    with chat_client(tmp_path, url, script=script) as client:
        resume(tmp_path, pid)
        client.post(run + "/tool-response", json=reply(card)).raise_for_status()
        page = observed(client, run, "completed")
        result = output(client, run)
        assert page["reason"] == "partial" and "复习B" in result["text"]
        assert [file["file_id"] for file in result["file_sources"]] == [b]
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["file_id"] == progress and receipt["can_open"]
        assert client.get(item(pid, progress, 2)).raise_for_status().text == "起点增加"
    assert charges(tmp_path) == spent
    expected = [("read.1", None), ("read.2", b)] if review_first else [("read.1", b)]
    assert reads(tmp_path) == expected
    assert len(script.requests) == (8 if review_first else 7)
    assert facts(script.requests[-1])["stage"] == "verify"
    independent = script.requests[-3]
    if review_first:
        assert facts(independent)["missing"] == ["B.md"]
    assert facts(independent)["tool_feedback"][0]["reason"] == "correction_exhausted"
    if failure == "search_files":
        assert "search_files" not in {t["function"]["name"] for t in independent["tools"]}
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1


def test_correctable_gap_before_question(tmp_path):
    from test_group_execution import charges, reads
    from test_tool_waits import ask

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "教材.md", "甲版")
    prompt = "先核对教材.md，再问我选教材，按选择修改"
    script = NativeScript(
        [
            call("list", "list_files"),
            call("bad", "read_file", file_id=fid),
            call("fixed", "read_file", file_id=fid, version=1),
            answer(
                dict(
                    text="请先选择。",
                    citations=[],
                    review=dict(items=[dict(quote="选教材", status="wait")], missing=[]),
                )
            ),
            call("question", "ask_user", **ask()["arguments"]),
            call("edit", "write_file", path="教材.md", operation="overwrite", content="乙版"),
            review("核对", missing=["修改"]),
            call("repeat", "write_file", path="教材.md", operation="overwrite", content="乙版"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("decision", prompt))
        question = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert len(script.requests) == 5 and question["kind"] == "answer"
        assert facts(script.requests[2])["tool_feedback"][0]["missing"] == ["version"]
        assert reads(tmp_path) == [("read.1", None), ("read.2", fid)]
        assert facts(script.requests[4])["blocked"] == "needs_input"
        client.post(
            run + "/tool-response", json=reply(question, options=("b",), text="")
        ).raise_for_status()
        preview = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert preview["preview"]["operation"] == "overwrite"
        assert preview["preview"]["content"] == "乙版"
        assert client.get(item(pid, fid)).text == "甲版"
        client.post(run + "/tool-response", json=choice(preview, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        assert client.get(item(pid, fid)).text == "甲版"
        assert page["reason"] == "partial" and not page["chat_runtime"].get("effects")
    assert len(script.requests) == 7 and len(charges(tmp_path)) == 2
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM runtime_waits").fetchone()[0] == 2


def test_repair_only_unfinished_file_requires_fresh_approval(tmp_path):
    from test_agent_loop import append

    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, "笔记.md", "原文")
    script = NativeScript(
        [
            append("first"),
            review("追加一行", missing=["补上日期"]),
            call(
                "edit", "write_file", path="笔记.md", operation="overwrite", content="原文增加日期"
            ),
            call("check", "read_file", file_id=fid, version=2),
            call(
                "revise",
                "write_file",
                path="笔记.md",
                operation="overwrite",
                content="原文增加日期",
            ),
            review("补上日期", missing=["修改"]),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("two-drafts", "追加一行，再补上日期"))
        first = observed(client, run, "waiting")["chat_runtime"]["pending"]
        approval = choice(first)
        client.post(run + "/tool-response", json=approval).raise_for_status()
        # The version just created is outside this turn's frozen read grant.
        stopped = observed(client, run, "failed")
        assert stopped["reason"] == "scope_changed"
        assert len(stopped["chat_runtime"]["effects"]) == 1
        assert facts(script.requests[2])["missing"] == ["补上日期"]
        assert len(script.requests) == 3
        run = submit(client, base(pid), spec("revision", "修改笔记.md，补上日期"))
        second = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert facts(script.requests[4])["tool_results"][-1]["data"]["text"] == "原文增加"
        assert client.post(run + "/tool-response", json=approval).status_code == 409
        assert first["wait_id"] != second["wait_id"]
        assert second["preview"]["operation"] == "overwrite"
        assert second["preview"]["content"] == "原文增加日期"
        assert client.get(item(pid, fid, 2)).raise_for_status().text == "原文增加"
        reject = choice(second, "reject") | {"command_id": "reject-edit"}
        client.post(run + "/tool-response", json=reject).raise_for_status()
        page = observed(client, run, "completed")
        assert page["reason"] == "partial" and not page["chat_runtime"].get("effects")
        assert client.get(item(pid, fid, 2)).raise_for_status().text == "原文增加"
    assert len(script.requests) == 6
    with closing(connect(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM workspace_file_commits").fetchone()[0] == 1


def test_repair_only_unfinished_declined_creation_does_not_claim_an_original(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    script = NativeScript(
        [
            call("save", "write_file", path="新文件.md", operation="create", content="候选"),
            review("计划", missing=["修改"]),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("decline-create", "修改计划并提供草稿"))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "create"
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        assert page["reason"] == "partial" and not page["chat_runtime"].get("effects")
        assert "原文件" not in output(client, run)["text"]
    assert len(script.requests) == 2


@pytest.mark.parametrize("declaration", ["untyped", "answer", "bare_answer", "retired"])
def test_gap_hides_file_title_after_revocation(tmp_path, declaration):
    from test_agent_loop import append
    from test_workspace_files import set_access

    pid, _, _ = setup(tmp_path, None)
    seed(tmp_path, pid, "私有标题.md", "内部")
    prompt = "查阅私有标题.md，整理计划" if declaration == "answer" else "私有标题，整理计划"
    actions = []
    if declaration == "retired":
        fid = seed(tmp_path, pid, "笔记.md", "起点")
        prompt = "请追加到笔记.md，" + prompt
        actions.append(call("read", "read_file", file_id=fid, version=1))
    if declaration != "untyped":
        goals = [dict(quote="私有标题", kind="answer", check="标题")]
        actions.append(call("declare", "declare_goal", items=goals))
    if declaration == "retired":
        actions.append(append("save"))
    script = NativeScript(actions + [review("整理计划", missing=["私有标题"])] * 2)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("private-gap", prompt))
        if declaration == "retired":
            card = observed(client, run, "waiting")["chat_runtime"]["pending"]
            client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        assert observed(client, run, "completed")["reason"] == "partial"
        packet = facts(script.requests[-1])
        assert packet["missing"] == ["私有标题"]
        if declaration == "retired":
            assert packet["items"] == [dict(quote="私有标题")]
        elif declaration in {"answer", "bare_answer"}:
            assert packet["items"] == goals
        saved = output(client, run)["text"]
        set_access(client, pid, False)
        page = client.get(base(pid) + "/chats/private-chat").raise_for_status().json()
        shown = page["messages"][0]["text"]
        assert shown is None or "私有标题" not in shown
        assert "私有标题" not in saved
