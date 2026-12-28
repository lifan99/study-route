"""Uncommitted drafts get actionable feedback, never a write receipt or replay."""

import pytest
from chat_activity_client import chat_client, continue_after_restart
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, facts, output
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_group_execution import batch, charges, plan, reads, rows
from test_tool_effects import choice
from test_workspace_files import base, item, seed

PROMPT = "把三份工作流变更按顺序合成一份说明，保存为《新流程.md》。"
STEPS = ("接收时先校验批号。", "审批改为双人复核。", "交付后归档回执。")
BODY = "# 操作说明\n1. 接收时先校验批号[1]。\n2. 审批改为双人复核[2]。\n3. 交付后归档回执[3]。"
BAD = "# 操作说明\n内部草稿标记，不明来源。\n接收时先校验批号[2]。\n交付后归档回执，限24小时[3]。"


def scenario(root):
    pid, _, _ = setup(root, None)
    ids = [seed(root, pid, f"{n}.md", text) for n, text in enumerate(STEPS, 1)]
    citations = [
        dict(file_id=fid, version=1, offset=0, quote=quote)
        for fid, quote in zip(ids, STEPS, strict=True)
    ]

    def write(cid, body, path="新流程.md"):
        return call(
            cid, "write_file", path=path, operation="create", content=body, citations=citations
        )

    return (
        pid,
        batch(*(call(fid, "read_file", file_id=fid, version=1) for fid in ids)),
        write,
        citations,
    )


def final(citations):
    return [
        answer(
            dict(
                text="已保存，审批改为双人复核。",
                citations=citations,
                review=dict(items=[dict(quote=PROMPT, status="done")], missing=[]),
            )
        ),
        answer(
            dict(
                answers_question=True,
                checks=[dict(claim=0, verdict="supported", sources=[0, 1, 2])],
            )
        ),
    ]


@pytest.mark.parametrize("supported", [True, False])
def test_verified_save_and_content_are_checked_separately(tmp_path, supported):
    pid, read, write, citations = scenario(tmp_path)
    url = base(pid)
    summary = "审批改为双人复核。"
    review = dict(items=[dict(quote=PROMPT, status="done")], missing=[])
    reply = answer(
        dict(text="已保存为《新流程.md》。" + summary, citations=citations, review=review)
    )
    verdict = answer(
        dict(
            answers_question=True,
            checks=[
                dict(
                    claim=0,
                    verdict="supported" if supported else "unknown",
                    sources=[1] if supported else [],
                )
            ],
        )
    )
    script = NativeScript([read, write("save", BODY), reply, verdict])
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("separate", PROMPT))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        text = output(client, run)["text"]
        (receipt,) = result["chat_runtime"]["effects"]
        assert client.get(item(pid, receipt["file_id"], 1)).text == card["preview"]["content"]
    assert facts(script.requests[3])["claims"] == [summary]
    assert len(script.requests) == 4
    assert "保存状态由系统" in script.requests[2]["messages"][0]["content"]
    assert text.count("已保存") == 1
    if supported:
        assert not result.get("reason") and text == "文件已保存。\n" + summary
    else:
        assert result.get("reason") == "unverified_evidence"
        assert summary not in text and "尚未核实" in text
    assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]


def test_only_completed_named_save_is_retired_after_approval(tmp_path):
    pid, read, write, citations = scenario(tmp_path)
    url = base(pid)
    replies = iter([read, write("save", BODY), *final(citations)])
    seen = []

    class SaveAgainIfAvailable(NativeScript):
        def __call__(self, request):
            if len(self.requests) == 2:
                import json

                tools = json.loads(request.content).get("tools", [])
                seen.extend(tool["function"]["name"] for tool in tools)
                if "write_file" in seen:
                    self.replies = iter(
                        [
                            call(
                                "again",
                                "write_file",
                                operation="overwrite",
                                path="新流程.md",
                                content=BODY + "\n",
                                citations=citations,
                            )
                        ]
                    )
            return super().__call__(request)

    script = SaveAgainIfAvailable(replies)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("single-delivery", PROMPT))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        assert not result.get("reason")
        assert "文件已保存" in output(client, run)["text"]
        (receipt,) = result["chat_runtime"]["effects"]
        assert client.get(item(pid, receipt["file_id"], 1)).text == card["preview"]["content"]
    assert "write_file" not in seen and "read_file" in seen
    assert len(script.requests) == 4
    assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]


def test_another_requested_save_remains_available(tmp_path):
    pid, read, write, _ = scenario(tmp_path)
    url = base(pid)
    script = NativeScript([read, write("first", BODY, "甲.md"), write("second", BODY, "乙.md")])
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("two-saves", "整理记录，保存为甲.md，保存为乙.md"))
        first = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert first["preview"]["target"] == "甲.md"
        client.post(run + "/tool-response", json=choice(first)).raise_for_status()
        second = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert second["preview"]["target"] == "乙.md"
    assert "write_file" in {t["function"]["name"] for t in script.requests[2]["tools"]}
    assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]


def test_correct_draft_before_approval_and_resume_once(tmp_path):
    pid, read, write, citations = scenario(tmp_path)
    url = base(pid)
    script = NativeScript([read, write("bad", BAD), write("fixed", BODY), *final(citations)])
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("repair", PROMPT))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"].startswith(BODY)
        assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")
        assert len(script.requests) == 3
        retry = script.requests[2]
        assert len(retry["messages"]) == 2
        repair = "再次调用 write_file"
        assert repair in retry["messages"][0]["content"]
        issues = facts(retry)["tool_feedback"][0]["issues"]
        assert not issues[0].get("markers") and issues[0]["candidates"]
        assert issues[1]["markers"] != issues[1]["candidates"]
        assert all(repair not in r["messages"][0]["content"] for r in script.requests[:2])
        (feedback,) = facts(retry)["tool_feedback"]
        assert feedback["status"] == "not_executed" and feedback["reason"] == "invalid_draft"
        assert [(i["claim"], i["reason"]) for i in feedback["issues"]] == [
            (2, "ambiguous_source"),
            (3, "wrong_source"),
            (4, "unsupported_quantity"),
        ]
        assert "内部草稿标记" not in str(retry) + str(plan(tmp_path, 1))
        assert "slot" not in plan(tmp_path, 1)["items"][0]
        assert rows(tmp_path, "SELECT step FROM runtime_effects") == [("write.1",)]
        assert [len(keys) for keys in charges(tmp_path)] == [1]
    with chat_client(tmp_path, url, script=script) as client:
        continue_after_restart(client, url, run=run)
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        (receipt,) = observed(client, run, "completed")["chat_runtime"]["effects"]
        saved = client.get(item(pid, receipt["file_id"], 1)).raise_for_status().text
        assert saved == card["preview"]["content"]
        assert "已保存" in output(client, run)["text"]
        assert all(repair not in r["messages"][0]["content"] for r in script.requests[3:])
    assert len(reads(tmp_path)) == 3
    assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]
    assert len(charges(tmp_path)) == 1


@pytest.mark.parametrize("second", ["审批改为双人复核[8]。", "交付后24小时[3]。"])
def test_same_draft_new_error_stops_without_writing(tmp_path, second):
    pid, read, write, _ = scenario(tmp_path)
    url = base(pid)
    script = NativeScript([read, write("first", BAD), write("changed", second)])
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("repeat", PROMPT))
        observed(client, run, "completed")
        assert "未保存" in output(client, run)["text"]
    assert len(script.requests) == 3
    assert [len(keys) for keys in charges(tmp_path)] == [1]
    assert not rows(tmp_path, "SELECT step FROM runtime_effects")
    assert not rows(tmp_path, "SELECT step FROM runtime_calls WHERE step GLOB 'write.*'")
    assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")


def test_repair_cannot_hide_a_changed_quantity_by_removing_all_citations(tmp_path):
    pid, read, write, _ = scenario(tmp_path)
    initial = write("first", "审批改为三人复核[2]。")
    retry = call(
        "repair", "write_file", path="新流程.md", operation="create", content="审批改为三人复核。"
    )
    script = NativeScript([read, initial, retry])
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("strip", PROMPT))
        assert observed(client, run, "completed")["reason"] == "partial"
        assert "未保存" in output(client, run)["text"]
    assert len(script.requests) == 3 and [len(keys) for keys in charges(tmp_path)] == [1]
    assert not rows(tmp_path, "SELECT step FROM runtime_effects")
    assert "三人复核" not in str(plan(tmp_path, 2))


def test_no_repeat_after_recovery(tmp_path, monkeypatch):
    from test_chat_support import _capture_services, _take_over

    pid, read, write, _ = scenario(tmp_path)
    script = NativeScript([read, write("first", BAD), write("new", "复核需要9人[2]。")])
    services = _capture_services(monkeypatch)
    with chat_client(tmp_path, base(pid), script=script, start_worker=False) as client:
        submit(client, base(pid), spec("recover", PROMPT))
        (service,) = services
        old = service.claim()
        first = service.execute(old)
        current = _take_over(service, old)
        restored = service.execute(current)
        assert restored == first and restored.completion_reason == "partial"
        assert service.finish(current, restored)
    assert len(script.requests) == 3 and len(charges(tmp_path)) == 1
    assert not rows(tmp_path, "SELECT step FROM runtime_effects")


def test_two_named_drafts_share_one_request_not_one_allowance(tmp_path):
    pid, read, write, _ = scenario(tmp_path)
    script = NativeScript(
        [
            read,
            batch(write("a", BAD, "甲.md"), write("b", BAD, "乙.md")),
            batch(write("b2", BAD, "乙.md"), write("a2", BAD, "甲.md")),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("two", "整理记录，保存为甲.md，保存为乙.md"))
        assert observed(client, run, "completed")["reason"] == "partial"
    assert len(script.requests) == 3 and [len(keys) for keys in charges(tmp_path)] == [2]
    assert [f["ordinal"] for f in facts(script.requests[-1])["tool_feedback"]] == [0, 1]
    assert not rows(tmp_path, "SELECT step FROM runtime_effects")


@pytest.mark.parametrize(
    ("line", "allowed"),
    [
        ("以下按接收、复核和交付三个阶段说明新流程。", True),
        ("以下按接收、复核和交付四个阶段说明新流程。", False),
        ("我的建议：单独保留复核清单。", True),
        ("建议：必须在24小时内完成审批。", False),
        ("建议：审批改为三人复核。", False),
        ("审批改为三人复核[2]。", False),
        ("## 交付后24小时内完成", False),
        ("请注意，额外审批由经理负责。", False),
    ],
)
def test_organization_never_waives_factual_checks(line, allowed):
    from study_route.activities.chat_support import file_claims_match

    assert (
        file_claims_match(line + "\n" + BODY, dict.fromkeys(range(3), "file"), list(STEPS))
        is allowed
    )


def test_revocation_before_correcting_draft_never_sends(tmp_path, monkeypatch):
    from test_workspace_files import set_access

    from study_route.runtime.gateway import Execution

    pid, read, write, _ = scenario(tmp_path)
    script = NativeScript([read, write("bad", BAD)])
    original = Execution.record_issue
    reached = []

    def revoke(self, step, stage, reason, used=0):
        original(self, step, stage, reason, used)
        if reason == "invalid_draft":
            reached.append(step)
            set_access(client, pid, False)

    monkeypatch.setattr(Execution, "record_issue", revoke)
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("revoke", PROMPT))
        observed(client, run, "interrupted")
    assert reached == ["plan.1"]
    assert len(script.requests) == 2 and not charges(tmp_path)
    assert not rows(tmp_path, "SELECT step FROM runtime_effects")


def test_declined_repair_never_retries_or_resends_draft(tmp_path):
    pid, read, write, _ = scenario(tmp_path)
    script = NativeScript([read, write("bad", BAD), write("fix", BODY), answer("停止。")])
    with chat_client(tmp_path, base(pid), script=script) as client:
        run = submit(client, base(pid), spec("decline-fix", PROMPT))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        observed(client, run, "completed")
    assert len(charges(tmp_path)) == 1
    assert "内部草稿标记" not in str(script.requests[2:])
    assert not rows(tmp_path, "SELECT effect_id FROM workspace_file_commits")


@pytest.mark.parametrize(
    "bad",
    [
        [{"claim": True, "reason": "wrong_source"}],
        [{"claim": 1, "reason": "wrong_source", "markers": [True]}],
        [{"claim": 1, "reason": "wrong_source", "markers": [6]}],
        [{"claim": 1, "reason": "wrong_source", "citation_kinds": ["private"]}],
        [{"claim": 1, "reason": "wrong_source", "candidates": [0]}],
        [{"claim": 1, "reason": "wrong_source", "candidates": [1] * 6}],
        [{"claim": 1, "reason": "wrong_source", "candidates": ["untrusted"]}],
        [{"claim": 1, "reason": "untrusted text"}],
        [{"claim": 1, "reason": "wrong_source", "text": "untrusted"}],
        [{"claim": 1, "reason": "ambiguous_source"}] * 13,
    ],
)
def test_untrusted_draft_diagnostics_rejected_on_restore(bad):
    from study_route.runtime import decision_items
    from study_route.runtime.gateway import Failure
    from study_route.runtime.tool_budget import NATIVE_TOOL_PROTOCOL

    child = dict(
        state="blocked",
        ordinal=0,
        native_id="id",
        tool="write_file",
        blocked="invalid_draft",
        correction_key="a" * 64,
        issues=bad,
    )
    with pytest.raises(Failure, match="model_output_invalid"):
        decision_items.items(
            dict(
                tool_protocol=NATIVE_TOOL_PROTOCOL,
                goal_revision=1,
                source_required=False,
                items=[child],
            )
        )


_OUTLINE = (
    "# 新流程\n\n按以下顺序执行：\n\n"
    "1. **接收**：接收时先校验批号。[1]\n"
    "2. **复核**：审批改为双人复核。[2]\n"
    "3. **交付**：交付后归档回执。[3]"
)


@pytest.mark.parametrize(
    "mode", ["partial", "uncited", "missing", "review-gap", "incomplete", "wrong-label"]
)
def test_only_complete_quoted_outlines_can_be_checked_again(tmp_path, mode):
    pid, read, write, citations = scenario(tmp_path)
    url = base(pid)
    body = _OUTLINE
    if mode == "incomplete":
        body = body.rsplit("\n", 1)[0]
    if mode == "wrong-label":
        body = body.replace("**复核**", "**免审**")
    draft = dict(
        text="文件已保存。" if mode == "uncited" else "审批改为双人复核。",
        partial=mode == "uncited",
        citations=[] if mode == "uncited" else citations,
        review=dict(items=[dict(quote=PROMPT, status="partial")], missing=[]),
    )
    if mode == "missing":
        draft.pop("review")
    repaired = answer(
        dict(
            text="\n".join(STEPS),
            citations=citations,
            review=dict(items=[dict(quote=PROMPT, status="done")], missing=[]),
        )
    )
    verdict = answer(
        dict(
            answers_question=True,
            partial=mode == "review-gap",
            checks=[dict(claim=i, verdict="supported", sources=[i]) for i in range(3)],
        )
    )
    script = NativeScript([read, write("save", body), answer(draft), repaired, verdict])
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("outline", PROMPT))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        status = observed(client, run, "completed")
        result = output(client, run)
        (receipt,) = status["chat_runtime"]["effects"]
        saved = client.get(item(pid, receipt["file_id"], 1)).text
        assert saved == card["preview"]["content"] and saved.startswith(body)
        assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]
        if mode in ("incomplete", "wrong-label"):
            assert status.get("reason") == "partial" and len(script.requests) == 3
            assert "尚未核实" in result["text"]
            return
        assert len(script.requests) == 5
        assert not script.requests[3].get("tools")
        assert facts(script.requests[4])["claims"] == list(STEPS)
        assert [s["file_id"] for s in result["file_sources"]] == [s["file_id"] for s in citations]
        assert all(q in result["text"] for q in STEPS)
        assert ("其余部分" in result["text"]) == (mode == "review-gap")
        assert status.get("reason") == ("partial" if mode == "review-gap" else None)
