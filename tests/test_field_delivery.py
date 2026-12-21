"""Binding a single missing value must precede any file decision."""

import pytest
from chat_activity_client import answer_wait, chat_client
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, facts, output, review
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_tool_effects import choice
from test_tool_waits import reply
from test_workspace_files import base, endpoint, item, seed

from study_route.runtime import effects


@pytest.mark.parametrize(
    "prompt,path,old,selected,quoted",
    [
        ("把讨论场次保存为《场次.md》，写场次名称就行。", "场次.md", "上午场", "下午场", True),
        ("请将参赛队伍写入《名单.txt》，只写队伍名称即可。", "名单.txt", "白队", "蓝队", False),
        ("把参赛队伍保存为《队伍.md》，只写队伍名称。", "队伍.md", "蓝队", "蓝队", False),
    ],
)
@pytest.mark.parametrize("decision", ["approve", "save_as"])
def test_old_target_is_not_a_selection(tmp_path, prompt, path, old, selected, quoted, decision):
    pid, _, _ = setup(tmp_path, None)
    fid = seed(tmp_path, pid, path, old)
    source = dict(file_id=fid, version=1, offset=0, quote=old)
    script = NativeScript(
        [
            call("read", "read_file", file_id=fid, version=1),
            call(
                "guess",
                "write_file",
                operation="overwrite",
                path=path,
                content=old,
                citations=[source] if quoted else [],
            ),
            call(
                "save",
                "write_file",
                operation="create",
                path=path,
                content=selected + ("\n" if quoted else ""),
            ),
            review(prompt),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("field", prompt))
        waiting = observed(c, run, "waiting")["chat_runtime"]
        card = waiting["pending"]
        assert card["kind"] == "answer" and not waiting.get("effects")
        assert not card.get("preview")
        assert path in card["questions"][0]["text"]
        assert old not in card["questions"][0]["text"]
        assert c.get(item(pid, fid)).content == old.encode()
        answer_wait(c, run, selected, card=card).raise_for_status()
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["kind"] == "decision" and card["preview"]["operation"] == "overwrite"
        assert "参考出处" not in card["preview"]["diff"]
        assert c.get(item(pid, fid)).content == old.encode()
        c.post(run + "/tool-response", json=choice(card, decision)).raise_for_status()
        (saved,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        reported = output(c, run)["text"]
        if decision == "save_as":
            assert saved["target"] == path.replace(".", "-2.")
            assert "另存" in reported
            assert c.get(item(pid, saved["file_id"])).content == selected.encode()
            assert c.get(item(pid, fid)).content == old.encode()
            assert len(c.get(endpoint(pid)).json()["files"]) == 2
        else:
            assert saved["target"] == path and saved["file_id"] == fid
            assert c.get(item(pid, fid, 2)).content == selected.encode()
            assert len(c.get(endpoint(pid)).json()["files"]) == 1
        assert saved["target"] in reported and "已核对" in reported
        assert "尚未核实" not in reported and not output(c, run).get("file_sources")
        assert "未保存" not in reported and "失败" not in reported
        assert len(script.requests) == 3
        assert not any(m.get("tool_calls") for m in script.requests[2]["messages"])


def test_answer_to_destination_question_needs_only_one_clarification(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    prompt = "把讨论场次保存为《场次.md》，写场次名称就行。"
    text = "要把哪一次讨论场次写入《场次.md》？请填写场次名称（正文只写这个名称）。"
    ask = dict(question_id="session_name", text=text, allow_text=True)
    fid = seed(tmp_path, pid, "场次.md", "上午场")
    script = NativeScript(
        [
            call("which", "ask_user", questions=[ask]),
            call("save", "write_file", operation="create", path="场次.md", content="下午场"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("session", prompt))
        question = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert question["questions"][0]["text"] == text
        answer_wait(c, run, "下午场", card=question).raise_for_status()
        preview = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert preview["kind"] == "decision" and preview["preview"]["operation"] == "overwrite"
        assert c.get(item(pid, fid)).content == "上午场".encode()
        c.post(run + "/tool-response", json=choice(preview, "save_as")).raise_for_status()
        (copy,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert copy["target"] == "场次-2.md" and len(script.requests) == 2
        assert c.get(item(pid, fid)).content == "上午场".encode()
        assert c.get(item(pid, copy["file_id"])).content == "下午场".encode()
        assert copy["target"] in output(c, run)["text"]


def test_only_a_value_prompt_for_the_requested_field_and_path_counts():
    from study_route.runtime.file_requests import field_request

    field = field_request("请将参赛队伍写入《名单.txt》，只写队伍名称即可。")
    text = "请问要将哪一支参赛队伍写入《名单.txt》？请填写队伍名称。"

    def parse(question):
        return field.answer(
            dict(
                questions=[dict(question_id="field", text=question, allow_text=True)],
                answers=[dict(question_id="field", text="蓝队")],
            )
        )

    assert parse(text) == "蓝队"
    assert parse(text.replace("参赛", "候补")) is None
    assert parse(text.replace("名单.txt", "名单2txt")) is None
    assert parse(text.replace("队伍名称", "队伍编号")) is None
    assert parse(text + "同意覆盖吗？") is None
    assert parse(text.replace("请填写队伍名称。", "请确认保存。")) is None


def test_selection_is_bound_to_option_id_and_must_match_draft(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    path = "记录.txt"
    prompt = "把参赛队伍保存为《记录.txt》，写队伍名称就行。"
    pick = dict(
        question_id="team",
        text="请选择参赛队伍。",
        allow_text=False,
        options=[dict(option_id="first", label="红队"), dict(option_id="second", label="蓝队")],
    )
    script = NativeScript(
        [
            call("pick", "ask_user", questions=[pick]),
            call("wrong", "write_file", operation="create", path=path, content="红队"),
            call("right", "write_file", operation="create", path=path, content="蓝队"),
            review(prompt),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("team", prompt))
        question = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(
            run + "/tool-response", json=reply(question, "team", ("second",), "")
        ).raise_for_status()
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["kind"] == "decision" and len(script.requests) == 3
        assert not c.get(endpoint(pid)).json()["files"]
        assert "invalid_arguments" in str(facts(script.requests[2]))
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        (saved,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert c.get(item(pid, saved["file_id"])).content == "蓝队".encode()


def test_field_proof_is_private_and_cannot_outlive_a_changed_answer_or_revision():
    from dataclasses import replace

    from study_route.activities.chat_turn import NativeWindow
    from study_route.agent.completion import matches_field_write
    from study_route.agent.loop import Observation
    from study_route.runtime.file_requests import field_request
    from study_route.tools.catalog import BoundTool, ToolFact

    prompt = "把参赛队伍保存为《名单.txt》，只写队伍名称。"
    field = field_request(prompt)
    question = field.question()
    data = dict(
        questions=[question],
        answers=[dict(question_id=question["question_id"], text="蓝队")],
    )
    ask = BoundTool("ask_user", "1", "interaction", "ask.1", {}, {})
    fact = ToolFact("information", "ok", (), data, True)
    entry = Observation(ask, fact, "asked", 1)
    args = dict(operation="create", path="名单.txt", content="蓝队")
    write = BoundTool("write_file", "1", "write", "write.1", args, args)
    window = NativeWindow(
        None, dict(revision=1), dict(tool_results=[entry.observation]), (fact,), ("asked",), False
    )
    assert window.field_value([entry], field) == "蓝队"
    assert replace(window, packet=dict(tool_results=[])).field_value([entry], field) is None
    assert replace(window, parents=()).field_value([entry], field) is None
    assert replace(entry, matched_field=True).observation == entry.observation
    assert matches_field_write(prompt, [entry], 1, write)
    assert not matches_field_write(prompt, [entry], 2, write)
    truncated = replace(entry, fact=replace(fact, complete=False))
    assert not matches_field_write(prompt, [entry, truncated], 1, write)
    for change in (dict(path="别处.txt"), dict(content="红队"), dict(citations=[{}])):
        assert not matches_field_write(prompt, [entry], 1, replace(write, arguments=args | change))


def test_claim_without_field_write_cannot_complete(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    prompt = "把参赛队伍保存为《队伍.md》，写队伍名称就行。"
    claim = answer(
        dict(
            text="队伍.md 已保存。",
            citations=[],
            review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
        )
    )
    script = NativeScript([claim] * 4)
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("skip", prompt))
        final = observed(c, run, "completed")
        assert final.get("reason") == "partial"
        assert not final["chat_runtime"].get("effects")
        assert "已保存" not in output(c, run)["text"]
        assert not c.get(endpoint(pid)).json()["files"]


def test_missing_field_remains_a_required_delivery():
    prompt = "把参赛队伍保存为《队伍.md》，写队伍名称就行。"
    (delivery,) = effects._requirements(prompt)
    assert (delivery["area"], delivery["operation"], delivery["target"]) == (
        "file",
        "create",
        "队伍.md",
    )


def test_explicit_field_copy_and_edits_do_not_require_another_answer():
    from study_route.runtime.file_requests import field_request

    for text in (
        "把下午场的讨论场次保存为《场次.md》，写场次名称就行。",
        "把上次的参赛队伍保存为《队伍.md》，只写队伍名称。",
        "把“蓝队”保存为《队伍.md》，只写队伍名称。",
        "把参赛队伍追加到《队伍.md》，只写队伍名称。",
        "把这段内容保存为《队伍.md》，再把名单保存为《名单.md》。",
    ):
        assert field_request(text) is None


def test_topic_and_field_can_be_joined_by_a_possessive():
    from study_route.runtime.file_requests import field_request

    field = field_request("把讨论场次保存为《记录.md》，写场次名称就行。")
    assert field_request("把讨论的场次保存为《记录.md》，写场次名称就行。") == field


def test_only_the_requested_field_answer_can_bind_the_value():
    from study_route.runtime.file_requests import field_request

    field = field_request("把讨论场次保存为《场次.md》，写场次名称就行。")

    def value(text, answer, selected=(), options=()):
        return field.answer(
            dict(
                questions=[dict(question_id="field", text=text, options=options)],
                answers=[dict(question_id="field", text=answer, option_ids=selected)],
            )
        )

    assert value("你指的是哪一场讨论？", "下午场") == "下午场"
    assert value("要写入《其他.md》的讨论场次名称是什么？", "下午场") is None
    assert value("场次名称要用什么字体？", "宋体") is None
    assert value("允许覆盖场次文件吗？", "是") is None
    assert value("你指的是哪一场比赛？", "决赛") is None
    assert value("请选择比赛场次。", "决赛") is None
    assert value("比赛主场还是客场？", "客场") is None
    assert value("第一场还是第二场？", "第三场") is None
    assert value("第一场还是第二场？", "第二场") == "第二场"
    assert value("请选择场次。", "晚场") == "晚场"
    assert (
        value("请选择讨论场次。", "", ["x"], [dict(option_id="x", label="「下午场」")]) == "下午场"
    )


def test_no_append_preview_after_refused_field_write(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    prompt = "把参赛队伍保存为《队伍.md》，只写队伍名称。"
    path = "队伍.md"
    fid = seed(tmp_path, pid, path, "白队")
    script = NativeScript(
        [
            call("pick", "ask_user", questions=[dict(question_id="team", text="请选择参赛队伍。")]),
            call("save", "write_file", operation="create", path=path, content="红队"),
            call("retry", "write_file", operation="append", path=path, content="无关文本"),
            review(prompt),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("decline", prompt))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        answer_wait(c, run, "红队", card=card).raise_for_status()
        preview = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(preview, "reject")).raise_for_status()
        result = observed(c, run, "completed")["chat_runtime"]
        assert not result.get("effects")
        assert c.get(item(pid, fid)).content == "白队".encode()


def test_field_guidance_reaches_native_request_only_when_a_value_is_missing():
    from test_native_gateway import ANSWER, ask, route

    from study_route.tools import ToolCatalog, file_tools

    writer = ToolCatalog(file_tools.definitions(None)).get("write_file").spec()

    def guide(prompt):
        script = NativeScript([ANSWER])
        ask(route(script), dict(facts=dict(current=prompt), tools=(writer,)))
        return script.requests[0]["messages"][0]["content"]

    assert "同名旧文件" in guide("把参赛队伍保存为《队伍.md》，只写队伍名称。")
    assert "同名旧文件" not in guide("把“蓝队”保存为《队伍.md》。")


def test_team_selection_does_not_answer_a_number_request(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    path = "队伍.txt"
    prompt = "把参赛队伍保存为《队伍.txt》，只写队伍编号。"
    question = dict(
        question_id="team",
        text="请选择参赛队伍。",
        allow_text=False,
        options=[dict(option_id="Blue", label="蓝队"), dict(option_id="Red", label="红队")],
    )
    script = NativeScript(
        [
            call("pick", "ask_user", questions=[question]),
            call("guess", "write_file", operation="create", path=path, content="蓝队"),
            call("number", "write_file", operation="create", path=path, content="B-12"),
        ]
    )
    with chat_client(tmp_path, base(pid), script=script) as c:
        run = submit(c, base(pid), spec("number", prompt))
        team = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=reply(team, "team", ("Blue",), "")).raise_for_status()
        number = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert number["kind"] == "answer" and "队伍编号" in number["questions"][0]["text"]
        assert not c.get(endpoint(pid)).json()["files"]
        answer_wait(c, run, "B-12", card=number).raise_for_status()
        preview = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert preview["kind"] == "decision"
        c.post(run + "/tool-response", json=choice(preview)).raise_for_status()
        (saved,) = observed(c, run, "completed")["chat_runtime"]["effects"]
        assert c.get(item(pid, saved["file_id"])).content == b"B-12"
        assert "已核对" in output(c, run)["text"]


def test_name_request_with_no_repeated_label_needs_the_value(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    prompt = "把参赛队伍保存为《名单.md》，只写名称。"
    guess = call("guess", "write_file", operation="create", path="名单.md", content="蓝队")
    with chat_client(tmp_path, base(pid), script=NativeScript([guess])) as c:
        run = submit(c, base(pid), spec("name", prompt))
        wait = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert wait["kind"] == "answer" and "参赛队伍名称" in wait["questions"][0]["text"]
        assert not c.get(endpoint(pid)).json()["files"]


def test_named_value_in_request_is_not_an_empty_field():
    from study_route.runtime.file_requests import field_request

    assert field_request("把蓝队作为参赛队伍保存为《记录.txt》，只写队伍名称。") is None


@pytest.mark.parametrize("attribute", ["编号", "号码", "时间", "日期", "地址", "地点", "姓名"])
def test_attribute_is_required_for_a_non_name_value(attribute):
    from study_route.runtime.file_requests import field_request

    req = field_request(f"把项目联系人保存为《联系人.md》，只写联系人{attribute}。")

    def parse(text):
        return req.answer(
            dict(
                questions=[dict(question_id="p", text=text, allow_text=True)],
                answers=[dict(question_id="p", text="用户填写的内容")],
            )
        )

    assert parse("请选择项目联系人。") is None
    assert parse("联系人是什么？") is None
    assert parse(f"请填写项目联系人{attribute}。") == "用户填写的内容"
    assert parse(f"请输入联系人{attribute}。") == "用户填写的内容"


def test_free_text_prompt_already_identifies_the_full_field():
    from study_route.runtime.file_requests import field_request

    req = field_request("把参赛队伍保存为《队伍.txt》，只写队伍名称。")
    data = dict(
        questions=[dict(question_id="name", text="请填写参赛队伍名称。", allow_text=True)],
        answers=[dict(question_id="name", text="蓝队")],
    )
    assert req.answer(data) == "蓝队"
