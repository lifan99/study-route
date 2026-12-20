"""Real chat, organizer and file endpoints with isolated preferences and a fixed model."""

import json
from contextlib import closing
from dataclasses import replace

import pytest
from chat_activity_client import continue_after_restart
from fastapi.testclient import TestClient
from test_activity_runs import observed, submit
from test_agent_loop import output
from test_chat_read_tools import request_tool
from test_chat_tool_planning import counting_gateway, setup
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_runtime_kernel import BASE
from test_runtime_kernel import observed as runtime_observed
from test_tool_effects import choice
from test_workspace_files import base, item
from test_workspace_writes import PowerLoss, get_effect, manual_worker, plans, routine, write

from study_route.app import create_app
from study_route.db import connect
from study_route.runtime import gateway


def url(pid):
    return base(pid) + "/organizer/memories"


def create(c, pid, text, scope="workspace", **extras):
    return (
        c.post(
            url(pid),
            json={
                "source": "SOURCE-DO-NOT-SHARE",
                "text": text,
                "enabled": True,
                "scope": scope,
                **extras,
            },
        )
        .raise_for_status()
        .json()
    )


def entries(c, pid):
    return c.get(url(pid)).raise_for_status().json()


def chat(c, pid, key, prompt="概括一下", **options):
    return submit(c, base(pid), spec(key, prompt, **options))


def two(root, a, b, script):
    gate = replace(
        counting_gateway(a, [], script, {"local": 0}), allowed_projects=frozenset({a, b})
    )
    return TestClient(
        create_app(root, runtime_v2=True, chat_gateway=gate, research_sources={}),
        base_url=BASE,
    )


def proposal(text, **kw):
    return request_tool("write_memory", text=text, **kw)


def test_scope_and_precedence(tmp_path):
    a, _, b = setup(tmp_path, None)
    script = plans(request_tool("read_memory", query="回答"))
    with two(tmp_path, a, b, script) as c:
        global_pref = create(c, a, "用中文回答", "personal")
        local_pref = create(c, a, "用英语回答")
        create(c, a, "SECRET-INACTIVE", enabled=False)
        assert {r["id"] for r in entries(c, a)} == {
            r["id"] for r in c.get(base(a) + "/organizer").json()["memories"]
        }
        assert [r["id"] for r in entries(c, b)] == [global_pref["id"]]
        assert "SOURCE-DO-NOT-SHARE" not in str(entries(c, b))
        for pid, expected in ((a, local_pref), (b, global_pref)):
            script.packets.clear()
            observed(c, chat(c, pid, "priority"), "completed")
            prefs = script.packets[0]["memories"]
            assert [p["text"] for p in prefs] == [expected["text"]]
            assert prefs[0]["memory_id"] == expected["id"]
            assert script.packets[1]["tool_results"][0]["data"]["memories"] == prefs
            assert "SECRET-INACTIVE" not in str(script.packets)
            assert "SOURCE-DO-NOT-SHARE" not in str(script.packets)
            assert a not in str(script.packets)
        script.packets.clear()
        observed(c, chat(c, a, "specific", "本次用日语回答", session_id="explicit"), "completed")
        assert not script.packets[0]["memories"]
        assert not script.packets[1]["tool_results"][0]["data"]["memories"]


def test_old_record_versioned_management_and_private_scope(tmp_path):
    a, _, b = setup(tmp_path, None)
    with closing(connect(tmp_path)) as db, db:
        db.execute(
            "INSERT INTO organizer_records VALUES(?,?,'memories',?,?,?)",
            (
                "a" * 32,
                a,
                "legacy",
                json.dumps(
                    dict(source="legacy", text="仅本区", enabled=False, request_id="legacy")
                ),
                "disabled",
            ),
        )
    with routine(tmp_path, a, plans()) as c:
        old = entries(c, a)[0]
        assert old["scope"] == "workspace" and old["version"] == 1 and not old["enabled"]
        path = url(a) + "/" + old["id"]
        assert c.patch(path, json={"enabled": True}).status_code == 422
        assert c.delete(path).status_code == 422
        assert (
            c.patch(url(b) + "/" + old["id"], json={"version": 1, "enabled": True}).status_code
            == 404
        )
        second = (
            c.patch(
                path,
                json={
                    "version": 1,
                    "enabled": True,
                    "text": "所有工作区的偏好",
                    "scope": "personal",
                },
            )
            .raise_for_status()
            .json()
        )
        assert second["version"] == 2 and second["enabled"]
        assert "legacy" not in str(entries(c, b))
        assert c.patch(path, json={"version": 1, "enabled": False}).status_code == 409
        assert c.delete(path, params={"version": 1}).status_code == 409
        third = (
            c.patch(url(b) + "/" + old["id"], json={"version": 2, "scope": "workspace"})
            .raise_for_status()
            .json()
        )
        assert third["version"] == 3 and entries(c, a) == []
        assert c.delete(path, params={"version": 3}).status_code == 404
        c.delete(url(b) + "/" + old["id"], params={"version": 3}).raise_for_status()
        assert not entries(c, b)
        assert (
            c.post(
                url(a),
                json={
                    "source": "legacy",
                    "text": "仅本区",
                    "enabled": False,
                    "request_id": "legacy",
                },
            ).status_code
            == 409
        )


def test_library_and_preference_can_coexist_and_switch_off(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    script = plans()
    with routine(tmp_path, pid, script) as c:
        create(c, pid, "MEMORY-77")
        observed(c, chat(c, pid, "enabled"), "completed")
        first = script.packets[0]
        assert first["selected_materials"] == 1
        assert first["memories"][0]["text"] == "MEMORY-77"
        assert {"read_memory", "write_memory"} <= {t["name"] for t in first["tools"]}
        script.packets.clear()
        observed(c, chat(c, pid, "off", memory=False), "completed")
        assert "MEMORY-77" not in str(script.packets)
        assert not script.packets[0]["memories"]
        assert not {"read_memory", "write_memory"} & {t["name"] for t in script.packets[0]["tools"]}


@pytest.mark.parametrize(
    "prompt,text,command,expected",
    [
        ("以后都用中文回答", "用中文回答", None, "workspace"),
        ("记住讲二次函数时先画图", "讲二次函数时先画图", None, "workspace"),
        ("记住讲一元二次方程时先配方", "讲一元二次方程时先配方", None, "workspace"),
        pytest.param(
            "记住演示一下二次函数时先画图",
            "演示一下二次函数时先画图",
            None,
            "workspace",
            id="math_demo",
        ),
        pytest.param(
            "记住讲一下一次函数时先画图",
            "讲一下一次函数时先画图",
            None,
            "workspace",
            id="math_linear",
        ),
        pytest.param(
            "记住讲二次方时先举例", "讲二次方时先举例", None, "workspace", id="math_power"
        ),
        ("所有工作区都用中文回答", "用中文回答", None, "personal"),
        ("我喜欢先看例子", "先看例子", "approve", "workspace"),
        ("我喜欢先看例子", "先看例子", "reject", None),
        ("本次用中文回答", "用中文回答", None, None),
        ("仅这次用中文回答", "用中文回答", None, None),
    ],
)
def test_direct_preference_or_proposal(tmp_path, prompt, text, command, expected):
    a, _, b = setup(tmp_path, None)
    script = plans(
        proposal(text, **({"scope": "personal"} if expected == "personal" else {})),
        request_tool("read_memory"),
    )
    with routine(tmp_path, a, script) as c:
        run = chat(c, a, "create", prompt)
        if command:
            pending = observed(c, run, "waiting")["chat_runtime"]["pending"]
            assert pending["preview"]["content"] == text and not entries(c, a)
            c.post(run + "/tool-response", json=choice(pending, command)).raise_for_status()
        page = observed(c, run, "completed")
        if expected or command:
            assert not script.packets[-1]["tool_results"][-1]["data"]["memories"]
        else:
            assert script.plan_calls == 1 and not script.packets[0]["memories"]
        result = entries(c, a)
        if not expected:
            assert result == [] and not page["chat_runtime"].get("effects")
            return
        assert [(r["text"], r["scope"]) for r in result] == [(text, expected)]
        assert bool(entries(c, b)) == (expected == "personal")
        receipt = page["chat_runtime"]["effects"][0]
        assert (
            receipt["memory_id"] == result[0]["id"]
            and receipt["version"] == 1
            and not receipt["duplicate"]
        )
        replay = chat(c, a, "create", prompt)
        assert replay == run and get_effect(c, replay) == receipt
        link = url(a) + "/" + receipt["memory_id"]
        assert c.delete(link, params={"version": 1, "effect_id": "b" * 32}).status_code == 409
        c.delete(link, params={"version": 1, "effect_id": receipt["effect_id"]}).raise_for_status()
        assert chat(c, a, "create", prompt) == run and not entries(c, a)


@pytest.mark.parametrize(
    "prompt,span,body",
    [
        ("请记住以后所有工作区都用中文回答。", "以后所有工作区都用中文回答。", "用中文回答"),
        ("请记住以后所有工作区都用中文回答。", "请记住以后所有工作区都用中文回答。", "用中文回答"),
        ("记住今后每个项目都使用英文回复！", "使用英文回复！", "使用英文回复"),
        ("请记住今后各个项目都用英文交流。", "各个项目都用英文交流。", "用英文交流"),
        ("麻烦记住，今后每个项目都用英文回答。", "用英文回答", "用英文回答"),
        ("请帮我记住, 以后所有工作区都用英语交流。", "以后所有工作区都用英语交流。", "用英语交流"),
        ("麻烦帮我记住今后各个项目都使用汉语解释。", "今后各个项目都使用汉语解释", "使用汉语解释"),
    ],
)
def test_preference_with_sentence_ending_binds_the_same_user_words(tmp_path, prompt, span, body):
    pid, _, other = setup(tmp_path, None)

    def done(_):
        return dict(
            text="已保存个人偏好。",
            citations=[],
            review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
        )

    with routine(tmp_path, pid, plans(proposal(span), answer=done)) as client:
        run = chat(client, pid, "preference", prompt)
        page = observed(client, run, "completed")
        assert not page.get("reason")
        (receipt,) = page["chat_runtime"]["effects"]
        (pref,) = entries(client, other)
        assert (pref["id"], pref["scope"], pref["text"]) == (receipt["memory_id"], "personal", body)


@pytest.mark.parametrize(
    "reply,status", [("没有写入记忆。", "missing"), ("偏好已经永久保存。", "done")]
)
def test_rejected_preference_reports_the_decision_even_if_model_disagrees(tmp_path, reply, status):
    pid, _, other = setup(tmp_path, None)
    prompt = "请记住以后所有工作区都用中文回答。"

    def answer(_):
        return dict(
            text=reply,
            citations=[],
            review=dict(
                items=[dict(quote=prompt, status=status)],
                missing=["未写入偏好"] if status == "missing" else [],
            ),
        )

    # A fragment that drops part of the requested preference still needs approval.
    script = plans(proposal("用中文", scope="personal"), answer=answer)
    with routine(tmp_path, pid, script) as client:
        run = chat(client, pid, "incomplete", prompt)
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"] == "用中文"
        assert card["preview"]["area"] == "personal_memory"
        assert not entries(client, pid)
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        assert page["reason"] == "partial" and not page["chat_runtime"].get("effects")
        assert not entries(client, pid) and not entries(client, other)
        text = output(client, run)["text"]
        assert "记忆" in text and "取消" in text and "未保存" in text
        assert "已经永久保存" not in text and "查看回执" not in text


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_personal_preference_conflict_respects_the_second_decision(tmp_path, decision):
    pid, _, other = setup(tmp_path, None)
    prompt = "请记住以后每个工作区都使用英文回复。"

    def done(_):
        return dict(
            text="已保存个人偏好。",
            citations=[],
            review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
        )

    script = plans(proposal("每个工作区都使用英文回复。"), answer=done)
    with routine(tmp_path, pid, script) as client:
        before = create(client, pid, "用中文回答", "personal")
        run = chat(client, pid, "language", prompt)
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "overwrite"
        assert card["preview"]["content"] == "使用英文回复"
        assert entries(client, other) == [before]
        client.post(run + "/tool-response", json=choice(card, decision)).raise_for_status()
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        if decision == "reject":
            assert entries(client, other) == [before]
            assert "取消" in text and "未保存" in text and "已保存" not in text
            assert not page["chat_runtime"].get("effects")
        else:
            (receipt,) = page["chat_runtime"]["effects"]
            (after,) = entries(client, other)
            assert after["id"] == before["id"] == receipt["memory_id"]
            assert after["version"] == receipt["version"] == 2
            assert after["text"] == "使用英文回复"
            assert not page.get("reason") and "已保存" in text and "取消" not in text


@pytest.mark.parametrize(
    "prompt",
    [
        "老师说，今后每个项目都用英文回答。",
        "请解释“麻烦记住，今后每个项目都用英文回答”。",
        "麻烦记住，今后每个项目都用英文回答，再列出文件。",
        "麻烦记住，今后每个项目都用英文回答并列出文件。",
        "麻烦记住，今后每个项目都用英文回答吗？",
        "麻烦记住，老师说今后每个项目都用英文回答。",
    ],
)
def test_a_quoted_or_compound_preference_never_authorizes_direct_writes(tmp_path, prompt):
    pid, _, other = setup(tmp_path, None)
    script = plans(proposal("用英文回答", scope="personal"))
    with routine(tmp_path, pid, script) as client:
        run = chat(client, pid, "ambiguous", prompt)
        pending = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert pending["preview"]["kind"] == "preview"
        assert not entries(client, pid) and not entries(client, other)


@pytest.mark.parametrize(
    "area,body",
    [("", "我喜欢先看例子并列出文件"), ("每个项目都", "请默认使用简体中文并新建《提纲.md》")],
)
def test_polite_request_never_auto_saves_an_open_ended_body(tmp_path, area, body):
    pid, _, other = setup(tmp_path, None)
    prompt = f"麻烦记住，今后{area}{body}。"
    with routine(tmp_path, pid, plans(proposal(body))) as client:
        run = chat(client, pid, "combined", prompt)
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"] == body
        assert not entries(client, pid) and not entries(client, other)


def test_explicit_workspace_scope_beats_a_personal_proposal(tmp_path):
    pid, _, other = setup(tmp_path, None)
    prompt = "请记住今后在这个项目都使用英文回答。"
    script = plans(proposal("在这个项目都使用英文回答。", scope="personal"))
    with routine(tmp_path, pid, script) as client:
        receipt = get_effect(client, chat(client, pid, "local", prompt))
        (record,) = entries(client, pid)
        assert not entries(client, other)
        assert receipt["area"] == "workspace_memory"
        assert (record["id"], record["scope"], record["text"]) == (
            receipt["memory_id"],
            "workspace",
            "使用英文回答",
        )


def test_memory_rejection_requires_a_discarded_user_decision():
    from study_route.tools import BoundTool, memory_tools
    from study_route.tools.catalog import ToolFact

    bound = BoundTool("write_memory", "1.0.0", "write", "write.1", {}, {"$discarded": "binding"})
    rejected = ToolFact("effect", "rejected", (), {}, False)
    assert memory_tools.rejected_change(bound, rejected)
    assert not memory_tools.rejected_change(replace(bound, tool="write_file"), rejected)
    assert not memory_tools.rejected_change(replace(bound, plan_arguments={}), rejected)
    for status in ("waiting", "denied", "invalid", "applied"):
        assert not memory_tools.rejected_change(bound, replace(rejected, status=status))


def test_duplicate_and_changed_preference_require_distinct_receipts(tmp_path):
    a, _, _ = setup(tmp_path, None)
    with routine(tmp_path, a, plans(proposal("用中文回答"))) as c:
        initial = create(c, a, "用中文回答")
        receipt = get_effect(c, chat(c, a, "same", "以后都用中文回答"))
        assert receipt["duplicate"] and receipt["memory_id"] == initial["id"]
        path = url(a) + "/" + initial["id"]
        assert (
            c.delete(path, params={"version": 1, "effect_id": receipt["effect_id"]}).status_code
            == 409
        )
        assert entries(c, a) == [initial]
    with routine(tmp_path, a, plans(proposal("用英语回答"))) as c:
        run = chat(c, a, "conflict", "以后都用英语回答")
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert (
            card["preview"]["operation"] == "overwrite" and "用中文回答" in card["preview"]["diff"]
        )
        old = entries(c, a)[0]
        c.patch(path, json={"version": old["version"], "text": "用日语回答"}).raise_for_status()
        assert c.post(run + "/tool-response", json=choice(card)).status_code == 409
        assert entries(c, a)[0]["text"] == "用日语回答"


def test_personal_revocation_beats_replay(tmp_path, monkeypatch):
    a, _, b = setup(tmp_path, None)
    script = plans(proposal("用汉语回答", scope="personal"))
    mutate = gateway.Execution.mutate

    def interrupt(self, bound):
        mutate(self, bound)
        raise PowerLoss

    with manual_worker(tmp_path, a, script, monkeypatch) as (c, service):
        run = chat(c, a, "interrupted", "所有工作区都用汉语回答")
        claim = service.claim()
        with monkeypatch.context() as m:
            m.setattr(gateway.Execution, "mutate", interrupt)
            with pytest.raises(PowerLoss):
                service.execute(claim)
        pref = entries(c, b)[0]
        assert len(entries(c, a)) == 1
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (claim.turn_id,))
    with routine(tmp_path, a, script) as c:
        assert script.plan_calls == 1
        continue_after_restart(c, base(a), run=run)
        runtime_observed(
            c, run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/"), "completed"
        )
        assert get_effect(c, run)["memory_id"] == pref["id"]
        assert script.plan_calls == 2 and entries(c, b) == [pref]
        assert not script.packets[-1]["memories"]
        path = url(b) + "/" + pref["id"]
        for version, enabled in [(1, False), (2, True), (3, False)]:
            c.patch(path, json={"version": version, "enabled": enabled}).raise_for_status()
        assert chat(c, a, "interrupted", "所有工作区都用汉语回答") == run
        assert not entries(c, a)[0]["enabled"]
    fresh = plans()
    with routine(tmp_path, a, fresh) as c:
        observed(c, chat(c, a, "after"), "completed")
        assert "用汉语回答" not in str(fresh.packets)


def test_revocation_covers_saved_files_and_late_grants(tmp_path):
    a, _, b = setup(tmp_path, None)
    script = plans(write(path="summary.md", content="PRIVATE-TOPIC"))
    with routine(tmp_path, a, script) as c:
        pref = create(c, a, "PRIVATE-TOPIC", "personal")
        receipt = get_effect(c, chat(c, a, "note", "保存为summary.md"))
        assert "PRIVATE-TOPIC" in str(script.packets)
        c.patch(
            url(b) + "/" + pref["id"], json={"version": 1, "scope": "workspace"}
        ).raise_for_status()
        assert c.get(item(a, receipt["file_id"])).text == "PRIVATE-TOPIC"
    script = plans(request_tool("list_files"))
    with routine(tmp_path, a, script) as c:
        observed(c, chat(c, a, "after"), "completed")
        assert not script.packets[1]["tool_results"][0]["data"]["files"]
        assert "PRIVATE-TOPIC" not in str(script.packets)


def test_memory_off_survives_resubmit_and_restart(tmp_path):
    a, _, _ = setup(tmp_path, None)
    script = plans()
    with routine(tmp_path, a, script) as c:
        create(c, a, "OFF-MARKER")
        for flag in (True, False):
            assert (
                c.post(
                    base(a) + "/runs/activity",
                    json=spec("nonchat", "任务", activity="book", memory=flag),
                ).status_code
                == 422
            )
        run = chat(c, a, "opt-out", memory=False)
        observed(c, run, "completed")
    with routine(tmp_path, a, script) as c:
        assert chat(c, a, "opt-out", memory=False) == run
        assert (
            c.post(
                base(a) + "/runs/activity", json=spec("opt-out", "概括一下", memory=True)
            ).status_code
            == 409
        )
        observed(c, chat(c, a, "next", memory=False), "completed")
    assert "OFF-MARKER" not in str(script.packets)
    assert all(not p["memories"] for p in script.packets)


def test_only_current_words_can_become_a_preference(tmp_path):
    a, _, b = setup(tmp_path, None)
    script = plans(proposal("SECRET-OLD-PREFERENCE", scope="personal"))
    with routine(tmp_path, a, script) as c:
        create(c, a, "SECRET-OLD-PREFERENCE")
        run = chat(c, a, "forged", "帮我整理工作区偏好")
        observed(c, run, "completed")
        assert not entries(c, b)
        assert len(entries(c, a)) == 1


def test_uncertain_scope_and_redacted_receipt(tmp_path):
    a, _, b = setup(tmp_path, None)
    script = plans(proposal("先看例子", scope="personal"))
    with routine(tmp_path, a, script) as c:
        run = chat(c, a, "unsure", "我喜欢先看例子")
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["area"] == "workspace_memory"
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        receipt = get_effect(c, run)
        assert "先看例子" not in str(receipt)
        assert "先看例子" not in str(script.packets[-1]["tool_results"])
        assert not entries(c, b)
        with closing(connect(tmp_path)) as db:
            assert (
                "先看例子"
                not in db.execute(
                    "SELECT checkpoint FROM runtime_calls WHERE turn_id=? AND step='write.1'",
                    (run.rsplit("/", 1)[1],),
                ).fetchone()[0]
            )


def test_relevant_personal_result_survives_unrelated_workspace_limit(tmp_path):
    a, _, _ = setup(tmp_path, None)
    script = plans(request_tool("read_memory", query="速记"))
    with routine(tmp_path, a, script) as c:
        create(c, a, "速记偏好" + "x" * 500, "personal")
        for i in range(10):
            create(c, a, f"本区{i}")
        observed(c, chat(c, a, "relevant"), "completed")
        assert len(script.packets[0]["memories"]) == 8
        matches = script.packets[1]["tool_results"][0]["data"]["memories"]
        assert matches[0]["text"].startswith("速记偏好")
        assert all(len(p["text"]) <= 320 for p in matches)


def test_memory_off_retry_uses_original_grant(tmp_path, monkeypatch):
    from chat_activity_client import chat_client, prepare_chat, search_index
    from test_chat_tool_planning import ModelScript

    from study_route.activities.chat_turn import ChatGateway
    from study_route.runtime.gateway import Failure

    url_, doc = prepare_chat(tmp_path)
    a = url_.rsplit("/", 1)[1]
    script = ModelScript(search_index)
    original = ChatGateway.search
    attempts = []

    def once(self, *args):
        attempts.append(1)
        if len(attempts) == 1:
            raise Failure("execution_failed")
        return original(self, *args)

    monkeypatch.setattr(ChatGateway, "search", once)
    with chat_client(tmp_path, url_, doc["material_ids"], script=script) as c:
        create(c, a, "NO-RETRY-MEMORY")
        run = chat(c, a, "retry", "index", memory=False, material_ids=doc["material_ids"])
        page = observed(c, run, "failed")
    with chat_client(tmp_path, url_, doc["material_ids"], script=script) as c:
        c.post(run + "/retry", params={"after": page["last_seq"]}).raise_for_status()
        observed(c, run, "completed")
        assert len(attempts) == 2
        assert "NO-RETRY-MEMORY" not in str(script.packets)
        assert all(not p["memories"] for p in script.packets)


def test_disable_before_resume_preserves_receipt_and_blocks_sends(tmp_path, monkeypatch):
    a, _, b = setup(tmp_path, None)
    script = plans(proposal("用汉语回答", scope="personal"))
    mutate = gateway.Execution.mutate

    def interrupt(self, bound):
        mutate(self, bound)
        raise PowerLoss

    with manual_worker(tmp_path, a, script, monkeypatch) as (c, service):
        run = chat(c, a, "stop", "所有工作区都用汉语回答")
        claim = service.claim()
        with monkeypatch.context() as m:
            m.setattr(gateway.Execution, "mutate", interrupt)
            with pytest.raises(PowerLoss):
                service.execute(claim)
        pref = entries(c, b)[0]
        c.patch(url(b) + "/" + pref["id"], json={"version": 1, "enabled": False}).raise_for_status()
    with closing(connect(tmp_path)) as db, db:
        db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (claim.turn_id,))
    with routine(tmp_path, a, script) as c:
        assert script.plan_calls == 1
        continue_after_restart(c, base(a), run=run)
        runtime_observed(
            c, run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/"), "failed"
        )
        receipt = get_effect(c, run, "failed")
        assert receipt["memory_id"] == pref["id"] and "target" not in receipt
        assert script.plan_calls == 1 and not entries(c, a)[0]["enabled"]


def test_prompt_span_no_preference_text_in_call_ledger(tmp_path):
    a, _, _ = setup(tmp_path, None)
    with routine(tmp_path, a, plans(proposal("Marker-4477"))) as c:
        run = chat(c, a, "private-span", "记住Marker-4477")
        tid = get_effect(c, run)["effect_id"]
        with closing(connect(tmp_path)) as db:
            rows = db.execute(
                "SELECT step,checkpoint FROM runtime_calls WHERE turn_id=(SELECT turn_id FROM runtime_effects WHERE effect_id=?) AND (step LIKE 'plan.%' OR step LIKE 'write.%')",
                (tid,),
            ).fetchall()
            assert rows
            assert "Marker-4477" not in str([tuple(r) for r in rows])


def test_receipt_and_record_roll_back_together(tmp_path, monkeypatch):
    from study_route.runtime import effects

    a, _, _ = setup(tmp_path, None)
    script = plans(proposal("用中文回答"))

    def fail_before_receipt(*args):
        raise PowerLoss

    with manual_worker(tmp_path, a, script, monkeypatch) as (c, service):
        run = chat(c, a, "transaction", "以后都用中文回答")
        claim = service.claim()
        with monkeypatch.context() as m:
            m.setattr(effects, "_finish", fail_before_receipt)
            with pytest.raises(PowerLoss):
                service.execute(claim)
        assert entries(c, a) == []
        with closing(connect(tmp_path)) as db, db:
            assert effects.receipts(db, claim.turn_id) is None
            db.execute("UPDATE runtime_turns SET lease_until=0 WHERE id=?", (claim.turn_id,))
    with routine(tmp_path, a, script) as c:
        assert script.plan_calls == 1
        continue_after_restart(c, base(a), run=run)
        runtime_observed(
            c, run.replace("/api/", "/api/v2/").replace("/runs/activity/", "/turns/"), "completed"
        )
        assert get_effect(c, run)["memory_id"] == entries(c, a)[0]["id"]
        assert len(entries(c, a)) == 1


@pytest.mark.parametrize("text", ["使用小步提示", "讲二次函数时先画图", "今天练习语法"])
def test_delete_memory_requires_explicit_name_and_second_decision(tmp_path, text):
    a, _, _ = setup(tmp_path, None)
    with routine(tmp_path, a, plans()) as c:
        record = create(c, a, text)
    action = proposal("", operation="delete", memory_id=record["id"], version=1)
    with routine(tmp_path, a, plans(action)) as c:
        run = chat(c, a, "not-delete", "看一下记忆")
        assert not observed(c, run, "completed")["chat_runtime"].get("effects")
        run = chat(c, a, "wrong-target", "删除工作区记忆另一条")
        assert not observed(c, run, "completed")["chat_runtime"].get("effects")
        run = chat(c, a, "explicit-delete", "删除工作区记忆" + text)
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "delete"
        assert entries(c, a) == [record]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        assert get_effect(c, run, "failed")["operation"] == "delete"
        assert entries(c, a) == []


def test_unrelated_workspace_preference_does_not_hide_clean_file(tmp_path):
    a, _, _ = setup(tmp_path, None)
    with routine(tmp_path, a, plans(write(path="clean.md", content="plain"))) as c:
        run = chat(c, a, "write", "保存为clean.md")
        fid = get_effect(c, run)["file_id"]
        record = create(c, a, "不相干的偏好")
        c.delete(url(a) + "/" + record["id"], params={"version": 1}).raise_for_status()
    script = plans(request_tool("list_files"))
    with routine(tmp_path, a, script) as c:
        observed(c, chat(c, a, "read"), "completed")
        assert [
            entry["file_id"] for entry in script.packets[1]["tool_results"][0]["data"]["files"]
        ] == [fid]


def test_ownerless_legacy_record_is_not_a_shared_preference(tmp_path):
    a, _, b = setup(tmp_path, None)
    with closing(connect(tmp_path)) as db, db:
        db.execute(
            "INSERT INTO organizer_records VALUES(?,NULL,'memories',NULL,?,'enabled')",
            ("e" * 32, json.dumps(dict(text="UNKNOWN-OWNER", source="legacy"))),
        )
    script = plans()
    with two(tmp_path, a, b, script) as c:
        assert not entries(c, a) and not entries(c, b)
        observed(c, chat(c, b, "unknown-owner"), "completed")
        assert "UNKNOWN-OWNER" not in str(script.packets)


@pytest.mark.parametrize(
    ("prompt", "text"),
    [
        ("麻烦记住，今后每个项目都用英文回答，只限本次。", "用英文回答"),
        ("记住只在今天用中文回答", "只在今天用中文回答"),
        ("记住只在今天用中文回答", "用中文回答"),
        ("记住接下来三天用中文回答", "用中文回答"),
        ("记住仅本周使用英文回复", "使用英文回复"),
        ("记住只在这段对话用中文回答", "用中文回答"),
        ("记住仅 3 天用中文回答", "用中文回答"),
        ("记住两小时之内用中文回答", "用中文回答"),
        ("记住未来两轮用中文回答", "用中文回答"),
        ("记住2026年12月31日前用中文回答", "用中文回答"),
        ("记住用中文回答三天", "用中文回答三天"),
        ("记住用中文回答三天", "用中文回答"),
        ("记住用中文回答三天。", "用中文回答三天"),
        ("记住用中文回答 12 小时！", "用中文回答"),
        ("记住先给提示两个回合。谢谢", "先给提示"),
        ("记住用中文回答半个月吧。", "用中文回答"),
        ("记住讲二次函数时先画图三次", "讲二次函数时先画图三次"),
        ("记住接下来三次讲二次函数时先画图", "讲二次函数时先画图"),
        pytest.param("记住接下来三次函数练习先给提示", "函数练习先给提示", id="math_sessions"),
        pytest.param(
            "记住仅这一次函数练习先给提示", "仅这一次函数练习先给提示", id="math_only_this_once"
        ),
        pytest.param(
            "记住只限这一次函数练习先给提示", "只限这一次函数练习先给提示", id="math_limited_once"
        ),
    ],
)
def test_time_bound_instructions_never_persist(tmp_path, prompt, text):
    pid, _, other = setup(tmp_path, None)
    script = plans(proposal(text))
    with routine(tmp_path, pid, script) as c:
        page = observed(c, chat(c, pid, "limited", prompt), "completed")
        assert not page["chat_runtime"].get("effects")
        assert not entries(c, pid) and not entries(c, other)
        # A denied private preference stops here. No extra request may expose it.
        assert script.plan_calls == 1
        with closing(connect(tmp_path)) as db:
            (status,) = db.execute(
                "SELECT json_extract(checkpoint,'$.status') FROM runtime_calls WHERE step='write.1'"
            ).fetchone()
            assert status == "denied"


@pytest.mark.parametrize("older", ["用中文回答", "用英文回答"])
def test_legacy_conflicts_can_be_disabled_independently(tmp_path, older):
    pid, _, _ = setup(tmp_path, None)
    with closing(connect(tmp_path)) as db, db:
        for rid, text in [("a" * 32, older), ("b" * 32, "用中文回答")]:
            db.execute(
                "INSERT INTO organizer_records VALUES(?,?,'memories',NULL,?,'enabled')",
                (rid, pid, json.dumps({"source": "旧版", "text": text, "enabled": True})),
            )
    script = plans()
    with routine(tmp_path, pid, script) as c:
        observed(c, chat(c, pid, "initial", "示例旧问题"), "completed")
        assert [p["memory_id"] for p in script.packets[0]["memories"]] == ["b" * 32]
        for rid, remaining in [("b" * 32, ["a" * 32]), ("a" * 32, [])]:
            path = url(pid) + "/" + rid
            disabled = (
                c.patch(path, json={"version": 1, "enabled": False}).raise_for_status().json()
            )
            assert disabled["version"] == 2 and not disabled["enabled"]
            assert c.patch(path, json={"version": 1, "enabled": True}).status_code == 409
            if remaining:
                assert c.patch(path, json={"version": 2, "enabled": True}).status_code == 409
            script.packets.clear()
            observed(c, chat(c, pid, "after-" + rid[0], "继续"), "completed")
            assert script.packets[0]["history"] == []
            assert [p["memory_id"] for p in script.packets[0]["memories"]] == remaining
        assert not any(r["enabled"] for r in entries(c, pid))


def test_current_receipt_loses_undo_when_another_project_edits_the_record(tmp_path):
    a, _, b = setup(tmp_path, None)
    with two(tmp_path, a, b, plans(proposal("用中文回答", scope="personal"))) as c:
        run = chat(c, a, "write", "所有工作区都用中文回答")
        original = get_effect(c, run)
        assert original["can_undo"] is True
        link = url(b) + "/" + original["memory_id"]
        c.patch(link, json={"version": 1, "enabled": False}).raise_for_status()
        assert get_effect(c, run)["can_undo"] is False
        assert (
            c.delete(
                url(a) + "/" + original["memory_id"],
                params={"version": 1, "effect_id": original["effect_id"]},
            ).status_code
            == 409
        )


def test_omitted_memory_is_optional_but_non_chat_cannot_supply_it(tmp_path):
    a, _, _ = setup(tmp_path, None)
    with routine(tmp_path, a, plans()) as c:
        endpoint = base(a) + "/runs/activity"
        for value in (False, True, None):
            response = c.post(
                endpoint,
                json={
                    "activity": "diagram",
                    "prompt": "图示",
                    "request_id": "diagram",
                    "memory": value,
                },
            )
            assert response.status_code == 422
        assert c.post(endpoint, json=spec("no-null", "说明", memory=None)).status_code == 422
        observed(c, chat(c, a, "default"), "completed")
