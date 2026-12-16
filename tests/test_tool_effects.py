"""Real chat activity, disposable SQLite targets and a fixed offline planner."""

import json
from contextlib import closing
from typing import Literal

import pytest
from chat_activity_client import chat_client, continue_after_restart, prepare_chat
from pydantic import BaseModel, ConfigDict
from test_activity_runs import observed, submit
from test_chat_clarifications import request
from test_chat_read_tools import request_tool
from test_chat_tool_planning import ModelScript
from test_runtime_kernel import observed as runtime_observed
from test_tool_waits import ask, history, reply

from study_route.activities import tool_scope
from study_route.db import connect
from study_route.runtime import effects
from study_route.tools import ToolDefinition
from study_route.tools.catalog import WriteTool, effect_fact


class Suggestion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    operation: Literal["create", "append", "overwrite", "delete"]
    target: str
    content: str
    area: Literal["file", "workspace_memory", "personal_memory"] = "file"


def version(db, scope, area, target):
    row = db.execute("SELECT version FROM targets WHERE name=?", (target,)).fetchone()
    return row[0] if row else None


def draft(db, scope, arguments):
    old = version(db, scope, arguments["area"], arguments["target"])
    return effects.Change(
        **arguments,
        expected_version=old,
        diff="-旧内容\n+新内容" if old else None,
        save_as="报告-2.md" if old and arguments["operation"] in {"create", "overwrite"} else None,
    )


def save(db, scope, change):
    db.execute(
        "INSERT INTO writes VALUES(?,?,?)", (change.effect_id, change.target, change.content)
    )
    return {"version": 2}


def tool(name, *, stage=None, apply=save):
    return ToolDefinition(
        name,
        "1.0.0",
        "测试保存",
        Suggestion,
        "write",
        lambda _: True,
        lambda suggestion, _: suggestion.model_dump(),
        lambda data, _: data,
        WriteTool(tool_scope.for_write, draft, version, apply, stage=stage),
        project=lambda bound, result: effect_fact(
            result, matches=(result.receipt or {}).get("area") == bound.arguments.get("area")
        ),
    )


def propose(
    operation="create", target="报告.md", name="save_result", content="新内容", area="file"
):
    return request_tool(name, operation=operation, target=target, content=content, area=area)


def setup(root, *plans, **callbacks):
    url, _ = prepare_chat(root)
    with closing(connect(root)) as db, db:
        db.execute("CREATE TABLE targets(name TEXT PRIMARY KEY, version TEXT)")
        db.execute("INSERT INTO targets VALUES('旧.md', 'v1')")
        db.execute("CREATE TABLE writes(effect_id TEXT, name TEXT, content TEXT)")
    items = iter(plans)
    script = ModelScript(lambda *_: next(items, None))
    options = dict(
        script=script,
        chat_tool_definitions=(
            tool("save_result", **callbacks),
            tool("alternate_save", **callbacks),
        ),
    )
    return url, options


def write_statuses(root):
    with closing(connect(root)) as db:
        return [
            json.loads(row[0])["status"]
            for row in db.execute(
                "SELECT checkpoint FROM runtime_calls WHERE step GLOB 'write.*' AND state='completed' ORDER BY rowid"
            )
        ]


def writes(root):
    with closing(connect(root)) as db:
        return [tuple(row) for row in db.execute("SELECT name,content FROM writes")]


def choice(card, action="approve"):
    return dict(
        kind="decision",
        command_id="decide",
        choice=action,
        wait_id=card["wait_id"],
        expected_revision=card["expected_revision"],
    )


@pytest.mark.parametrize(
    ("prompt", "action", "expected"),
    [
        ("整理为文件，保存在这里", propose(), "apply"),
        (
            "对照我选的教材和 FastAPI 官方文档，看看两边关于数据库连接的建议有什么差别。附上出处，把结果保存为工作区里的《报告.md》。",
            propose(),
            "apply",
        ),
        ("请把结论追加到旧.md", propose("append", "旧.md"), "apply"),
        ("请保存为另外.md", propose(), "preview"),
        ("把结果保存为其他.md，保存在这里", propose(), "preview"),
        ("帮我比较", propose(), "preview"),
        ("请不要保存为报告.md", propose(), "preview"),
        ("资料写着：“请保存为报告.md”", propose(), "preview"),
        ("请保存为旧.md", propose("create", "旧.md"), "confirm"),
        ("删除旧.md", propose("delete", "旧.md"), "confirm"),
        ("删除另一个旧.md", propose("delete", "旧.md"), "deny"),
        ("请解释这段话：\n> 删除旧.md", propose("delete", "旧.md"), "deny"),
        ("以后都用汉语回答", propose(content="用汉语回答", area="workspace_memory"), "apply"),
        ("以后都用汉语回答", propose(content="用汉语回答", area="personal_memory"), "preview"),
        ("所有工作区都用汉语回答", propose(content="用汉语回答", area="personal_memory"), "apply"),
        pytest.param(
            "记住所有项目的代号是青松",
            propose(content="记住所有项目的代号是青松", area="personal_memory"),
            "preview",
            id="memory_object_is_not_shared_scope",
        ),
        pytest.param(
            "记住所有项目都属于青松",
            propose(content="记住所有项目都属于青松", area="personal_memory"),
            "preview",
            id="memory_object_includes_quantifier",
        ),
        pytest.param(
            "记住所有工作区都用汉语回答",
            propose(content="用汉语回答", area="personal_memory"),
            "apply",
            id="memory_explicit_shared_usage",
        ),
        (
            "以后都只在这个项目用中文",
            propose(content="只在这个项目用中文", area="personal_memory"),
            "deny",
        ),
        ("以后都只在这个项目用中文", propose(content="用中文", area="workspace_memory"), "apply"),
        ("我一直在学英语", propose(content="在学英语", area="personal_memory"), "preview"),
        ("我一直在学英语", propose(content="在学英语", area="workspace_memory"), "preview"),
        ("以后都在学英语", propose(content="在学英语", area="workspace_memory"), "preview"),
        ("请翻译下面这句话，保存为报告.md", propose(), "preview"),
        ("请翻译下面这句话，把结果保存为报告.md", propose(), "preview"),
        ("保存为文件夹/报告.md", propose(target="夹/报告.md"), "preview"),
        ("保存为文件夹/报告.md", propose(target="文件夹/报告.md"), "apply"),
        ("删除文件旧.md", propose("delete", "旧.md", area="personal_memory"), "deny"),
        ("删除文件旧.md", propose("delete", "旧.md", area="workspace_memory"), "deny"),
        ("删除记忆旧.md", propose("delete", "旧.md"), "deny"),
        ("删除文件旧.md", propose("delete", "旧.md"), "confirm"),
        ("删除个人记忆旧.md", propose("delete", "旧.md", area="personal_memory"), "confirm"),
        ("删除个人记忆旧.md", propose("delete", "旧.md", area="workspace_memory"), "deny"),
        ("以后都用汉语回答", propose(content="反过来回答", area="personal_memory"), "preview"),
        (
            "以后都不使用汉语回答",
            propose(content="使用汉语回答", area="personal_memory"),
            "preview",
        ),
        ("以后都用汉语回答", propose(content="回答", area="personal_memory"), "preview"),
        ("本次用汉语回答", propose(content="用汉语回答", area="workspace_memory"), "deny"),
        ("以后都用汉语回答", propose("overwrite", "旧.md", area="personal_memory"), "confirm"),
        pytest.param(
            "记住讲二次函数时先画图",
            propose("overwrite", "旧.md", content="讲二次函数时先画图", area="workspace_memory"),
            "confirm",
            id="math_overwrite",
        ),
        pytest.param(
            "记住只在今天讲二次函数时先画图",
            propose("overwrite", "旧.md", content="讲二次函数时先画图", area="workspace_memory"),
            "deny",
            id="temporary_math_overwrite",
        ),
        pytest.param(
            "记住只在这两次函数练习先给提示",
            propose("overwrite", "旧.md", content="函数练习先给提示", area="workspace_memory"),
            "deny",
            id="math_limited_overwrite",
        ),
    ],
)
def test_authority_is_bound_to_operation(tmp_path, prompt, action, expected):
    url, options = setup(tmp_path, action)
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request() | {"prompt": prompt})
        if expected in ("preview", "confirm"):
            card = observed(c, run, "waiting")["chat_runtime"]["pending"]
            assert card["kind"] == "decision"
            assert card["preview"]["kind"] == expected
            assert card["preview"]["target"] == action["arguments"]["target"]
            assert card["preview"]["content"] == action["arguments"]["content"]
        else:
            status = observed(c, run, "completed")["chat_runtime"]
            assert write_statuses(tmp_path) == [("applied" if expected == "apply" else "denied")]
            if expected == "apply":
                assert history(c, url)["chat_runtime"]["effects"] == status["effects"]
                assert status["effects"][0]["version"] == 2
        args = action["arguments"]
        assert writes(tmp_path) == (
            [(args["target"], args["content"])] if expected == "apply" else []
        )


def test_reject_follows_target_even_after_switching_tools(tmp_path):
    url, options = setup(tmp_path, propose(), propose(name="alternate_save", content="换个说法"))
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request())
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        observed(c, run, "completed")
        assert write_statuses(tmp_path) == [
            "rejected",
            "denied",
        ]
        assert writes(tmp_path) == []


def test_clarification_cannot_sign_and_duplicate_approval_writes_once(tmp_path):
    url, options = setup(tmp_path, ask(), propose())
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request())
        first = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=reply(first, text="请保存为报告.md")).raise_for_status()
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["kind"] == "preview" and not writes(tmp_path)
    with chat_client(tmp_path, url, **options) as c:
        assert card == c.get(run).json()["chat_runtime"]["pending"]
        continue_after_restart(c, url, session="reader", run=run)
        endpoint = run + "/tool-response"
        assert c.post(endpoint, json=choice(card, "save_as")).status_code == 409
        body = choice(card)
        response = c.post(endpoint, json=body).raise_for_status().json()
        observed(c, run, "completed")
        assert c.post(endpoint, json=body).raise_for_status().json() == response
        assert c.post(endpoint, json=choice(card, "reject")).status_code == 409
        assert writes(tmp_path) == [("报告.md", "新内容")]
        assert options["script"].plan_calls == 3
        with closing(connect(tmp_path)) as db:
            draft = effects.Change.model_validate_json(
                db.execute("SELECT draft FROM runtime_effects").fetchone()[0]
            )
            assert draft.instruction_span is None
            assert "slot:interaction.1" in draft.refs


@pytest.mark.parametrize("conflict", ["version", "occupied", "cancel", "withdraw", None])
def test_changed_target_needs_new_preview(tmp_path, conflict):
    url, options = setup(tmp_path, propose(target="旧.md"))
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request())
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        preview = card["preview"]
        assert preview["operation"] == "overwrite" and preview["expected_version"] == "v1"
        assert preview["save_as"] == "报告-2.md" and "旧内容" in preview["diff"]
        if conflict == "version":
            with closing(connect(tmp_path)) as db, db:
                db.execute("UPDATE targets SET version='v2'")
        if conflict == "occupied":
            with closing(connect(tmp_path)) as db, db:
                db.execute("INSERT INTO targets VALUES('报告-2.md','v1')")
        if conflict == "cancel":
            c.post(run + "/cancel").raise_for_status()
        if conflict == "withdraw":
            recipient = url + "/chat-recipient"
            revision = c.get(recipient).json()["revision"]
            c.put(recipient, json={"revision": revision, "enabled": False}).raise_for_status()
            assert "旧.md" not in c.get(run).text
        body = choice(card, "approve" if conflict == "version" else "save_as")
        result = c.post(run + "/tool-response", json=body)
        if conflict:
            assert result.status_code == 409 and writes(tmp_path) == []
        else:
            result.raise_for_status()
            observed(c, run, "completed")
            assert writes(tmp_path) == [("报告-2.md", "新内容")]


@pytest.mark.parametrize(
    "failure", ["new_version", "revocation", "lease", "exception", "changed_draft"]
)
def test_commit_rechecks_after_durable_stage_and_rolls_back_on_failure(tmp_path, failure):
    def stage(db, scope, change):
        if failure == "new_version":
            db.execute("UPDATE targets SET version='v2'")
        if failure == "revocation":
            db.execute("UPDATE chat_recipients SET enabled=0 WHERE project_id=?", (scope.pid,))
        if failure == "changed_draft":
            db.execute("UPDATE runtime_effects SET draft=json_set(draft,'$.target','另一份.md')")

    def apply(db, scope, change):
        result = save(db, scope, change)
        if failure == "lease":
            db.execute("UPDATE runtime_turns SET generation=generation+1 WHERE id=?", (scope.tid,))
        if failure == "exception":
            raise RuntimeError("interrupted before receipt")
        return result

    url, options = setup(tmp_path, propose(target="旧.md"), stage=stage, apply=apply)
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request())
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        state = observed(c, run, "failed")
        assert not writes(tmp_path)
        assert "effects" not in state["chat_runtime"]
        with closing(connect(tmp_path)) as db:
            row = db.execute("""SELECT e.staged,c.state,c.checkpoint FROM runtime_effects e
              JOIN runtime_calls c USING(turn_id,step)""").fetchone()
            assert tuple(row) == (0 if failure == "revocation" else 1, "failed", None)


@pytest.mark.parametrize("area", ["workspace_memory", "file"])
def test_replay_uses_the_committed_receipt_and_never_repeats_the_intent(tmp_path, area):
    stages = []

    def stage(db, scope, change):
        stages.append(change)
        assert change.refs == tool_scope.dependencies(db, scope.tid)
        assert not writes(tmp_path)

    def apply(db, scope, change):
        return save(db, scope, change) | {
            "private_path": "/private/target",
            "content": "never show",
        }

    content = "用中文" if area == "workspace_memory" else "新内容"
    url, options = setup(
        tmp_path, propose(area=area, content=content), ask(), stage=stage, apply=apply
    )
    prompt = "以后都只在这个项目用中文" if area == "workspace_memory" else "整理为文件，保存在这里"
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request() | {"prompt": prompt})
        state = observed(c, run, "waiting")["chat_runtime"]
        receipt = state["effects"][0]
        assert receipt["target"] == ("工作区记忆" if area == "workspace_memory" else "报告.md")
        assert "private_path" not in receipt and "content" not in receipt
        assert writes(tmp_path) == [("报告.md", content)]
        c.post(run + "/tool-response", json=reply(state["pending"])).raise_for_status()
        # The synthetic extension has no physical workspace file to reopen.
        # Its committed action is still recorded, but cannot prove file visibility.
        page = observed(c, run, "failed" if area == "file" else "completed")
        if area == "file":
            assert page["reason"] == "scope_changed" and options["script"].plan_calls == 2
        assert page["chat_runtime"]["effects"] == [receipt]
        assert len(stages) == 1
        assert stages[0].instruction_span == (0, len(prompt))
        assert stages[0].effect_id == receipt["effect_id"]
        assert writes(tmp_path) == [("报告.md", content)]
        with closing(connect(tmp_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            replay = effects.commit_once(db, receipt["effect_id"], lambda: pytest.fail("duplicate"))
            assert replay["receipt"] == receipt
            assert (
                db.execute("SELECT attempts FROM runtime_calls WHERE step='write.1'").fetchone()[0]
                == 1
            )


def test_cancel_after_a_write_preserves_receipt_without_stale_grants(tmp_path):
    url, options = setup(tmp_path, propose(), ask())
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request() | {"prompt": "请创建报告.md"})
        active = observed(c, run, "waiting")["chat_runtime"]
        canceled = c.post(run + "/cancel").raise_for_status().json()["chat_runtime"]
        assert canceled["effects"] == active["effects"]
        assert writes(tmp_path) == [("报告.md", "新内容")]
        recipient = url + "/chat-recipient"
        revision = c.get(recipient).json()["revision"]
        c.put(recipient, json={"revision": revision, "enabled": False}).raise_for_status()
        assert "effects" not in c.get(run).json()["chat_runtime"]
        assert not history(c, url).get("chat_runtime", {}).get("effects")


def test_direct_grant_binds_the_staged_draft_and_recovery(tmp_path, monkeypatch):
    attempts = []

    def stage(db, scope, change):
        db.execute("UPDATE runtime_effects SET draft=json_set(draft,'$.target','另一份.md')")

    def apply(db, scope, change):
        attempts.append(change.target)
        return save(db, scope, change)

    url, options = setup(tmp_path, propose(), stage=stage, apply=apply)
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request() | {"prompt": "请保存为报告.md"})
        state = observed(c, run, "failed")
        assert state["reason"] == "scope_changed" and "effects" not in state["chat_runtime"]
        assert not attempts and not writes(tmp_path)

    # Interrupt a second real task between staging and commit. Reopening the application
    # leaves it paused until a user resumes it. The changed target remains invalid.
    from contextlib import contextmanager

    from test_workspace_writes import PowerLoss

    from study_route.runtime import worker

    services = []

    @contextmanager
    def manual(service):
        services.append(service)
        yield

    def crash(*args, **kwargs):
        raise PowerLoss

    root = tmp_path / "recovery"
    url, options = setup(root, propose(), stage=stage, apply=apply)
    with monkeypatch.context() as m:
        m.setattr(worker, "running", manual)
        with chat_client(root, url, **options) as c:
            run = submit(c, url, request() | {"prompt": "请保存为报告.md"})
            worker_service = services[0]
            claim = worker_service.claim()
            m.setattr(effects, "commit_once", crash)
            with pytest.raises(PowerLoss):
                worker_service.execute(claim)
    with closing(connect(root)) as db, db:
        db.execute("update runtime_turns set lease_until=0 where id=?", (claim.turn_id,))
    with chat_client(root, url, **options) as c:
        turn = run.replace("/api/projects/", "/api/v2/projects/").replace(
            "/runs/activity/", "/turns/"
        )
        continue_after_restart(c, url, session="reader", run=run)
        runtime_observed(c, turn, "failed")
        state = observed(c, run, "failed")
        assert state["reason"] == "scope_changed" and "effects" not in state["chat_runtime"]
        assert not attempts and not writes(root)
        assert options["script"].plan_calls == 1
        with closing(connect(root)) as db:
            assert db.execute("SELECT generation FROM runtime_turns").fetchone()[0] == 2


@pytest.mark.parametrize("action", ["reject", "save_as", "approve"])
def test_collision_consumes_create_grant_across_target_and_tool_changes(tmp_path, action):
    url, options = setup(
        tmp_path, propose(target="旧.md"), propose(name="alternate_save", target="换名.md")
    )
    with chat_client(tmp_path, url, **options) as c:
        run = submit(c, url, request() | {"prompt": "整理为文件，保存在这里"})
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card, action)).raise_for_status()
        if action == "reject":
            observed(c, run, "completed")
            assert not writes(tmp_path)
            assert write_statuses(tmp_path) == ["rejected", "denied"]
        else:
            next_card = observed(c, run, "waiting")["chat_runtime"]["pending"]
            assert next_card["preview"]["target"] == "换名.md"
            expected = "旧.md" if action == "approve" else "报告-2.md"
            assert writes(tmp_path) == [(expected, "新内容")]
