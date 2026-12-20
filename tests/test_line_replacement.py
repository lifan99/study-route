"""An approved overwrite alone cannot prove a localized change."""

import hashlib

import pytest
from chat_activity_client import chat_client
from native_chat import NativeScript
from test_activity_runs import observed, submit
from test_agent_loop import answer, call, facts, output, review
from test_chat_tool_planning import setup
from test_chat_web_sources import spec
from test_group_execution import batch
from test_tool_effects import choice
from test_workspace_files import base, item, set_access
from test_workspace_writes import upload

from study_route.runtime.file_requests import literal_edit

ORIGINAL = "标题：安排\n地点：东楼\n备注：东楼集合\n"
EDITED = "标题：安排\n地点：南楼\n备注：东楼集合\n"
REQUEST = "我改主意了，只把地点那行的东楼改成南楼，备注保持原样。"


def test_partial_field_replacement_preserves_surrounding_bytes():
    request = literal_edit('请仅把“班次”这一行的"海风"换成"晨光"，其他行不动。')
    original = "班次: 海风 07:00\r\n备注: 海风\r\n"
    digest = hashlib.sha256(original.encode()).hexdigest()
    assert request.matches("班次: 晨光 07:00\r\n备注: 海风\r\n", digest)
    assert request.matches("班次: 晨光 08:00\r\n备注: 海风\r\n", digest) is False


@pytest.mark.parametrize("sep", ["\n", "\r\n", "\r", "\x85", "\u2028", "\u2029"])
def test_replacement_stays_on_the_requested_line(sep):
    request = literal_edit("把地点那行的东楼改成南楼。")
    old = f"地点：待定{sep}备注：东楼{sep}"
    assert (
        request.matches(old.replace("东楼", "南楼"), hashlib.sha256(old.encode()).hexdigest())
        is False
    )
    duplicate = f"地点：东楼{sep}地点：待定{sep}"
    assert (
        request.matches(
            duplicate.replace("东楼", "南楼"), hashlib.sha256(duplicate.encode()).hexdigest()
        )
        is None
    )
    digest = hashlib.sha256(ORIGINAL.replace("\n", sep).encode()).hexdigest()
    assert literal_edit(REQUEST).matches(EDITED.replace("\n", sep), digest)


@pytest.mark.parametrize(
    "prompt",
    [
        "我决定只改一处。请将《记录.md》中地点一行的“东楼”替换为“南楼”，其余内容不变。",
        "我换了计划，请只把地点那行的东楼换成南楼，其他行保持一致。",
        "我想把地点这一行的东楼改为南楼，保持其他行不变。",
    ],
)
def test_replacement_with_limited_intent(prompt):
    request = literal_edit(prompt)
    digest = hashlib.sha256(ORIGINAL.encode()).hexdigest()
    assert request.matches(EDITED, digest)
    assert request.matches(EDITED.replace("安排", "会议"), digest) is False


@pytest.mark.parametrize(
    "prompt",
    [
        "我不想改一处。请把地点那行的东楼改成南楼。",
        "我想先改一处。请不要把地点那行的东楼改成南楼。",
        "我想先改《副本.md》。请把地点那行的东楼改成南楼。",
        "先解释原因。请把地点那行的东楼改成南楼。",
        "请把地点那行的东楼改成南楼，再解释为什么备注不变。",
        "把地点那行的“东楼\u2028备注”改成南楼。",
    ],
)
def test_replacement_requires_one_explicit_request(prompt):
    assert literal_edit(prompt) is None


@pytest.mark.parametrize(
    "prompt,body,declare,expected",
    [
        (REQUEST, EDITED, True, None),
        (
            "请将《记录.md》中地点一行的“东楼”替换为“南楼”，其余内容不变。",
            EDITED,
            False,
            None,
        ),
        (REQUEST, "标题：安排\n地点：南楼\n备注：南楼集合\n", False, "partial"),
        (REQUEST, "标题：安排\n地点：东楼\n备注：南楼集合\n", False, "partial"),
        (REQUEST, EDITED.rstrip("\n"), False, "partial"),
        (REQUEST + "再解释一下原因。", EDITED, True, "partial"),
    ],
)
def test_local_edit_checks_the_whole_previous_version(tmp_path, prompt, body, declare, expected):
    pid, _, _ = setup(tmp_path, None)
    name = "记录.md"
    clause = "只把地点那行的东楼改成南楼"

    def proposals():
        read = call("open", "read_file", file_id=fid, version=1)
        if declare:
            goal = dict(quote=clause, kind="effect", check="overwrite")
            yield batch(read, call("goals", "declare_goal", items=[goal]))
        else:
            yield read
        yield call("edit", "write_file", operation="overwrite", path=name, content=body)
        yield review(clause if declare else prompt)

    script = NativeScript(proposals())
    with chat_client(tmp_path, base(pid), script=script) as client:
        fid = upload(client, pid, name, ORIGINAL.encode()).raise_for_status().json()["file_id"]
        run = submit(client, base(pid), spec("line-edit", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"] == body
        assert client.get(item(pid, fid, 1)).content == ORIGINAL.encode()
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(client, run, "completed")
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["file_id"] == fid and receipt["version"] == 2 and receipt["can_open"]
        assert client.get(item(pid, fid, 2)).content == body.encode()
        text = output(client, run)["text"]
        assert page.get("reason") == expected, text
        assert "已保存" in text
        if expected is None:
            assert "未核实" not in text and "已核对" in text
        elif body != EDITED:
            assert "未满足" in text
        assert len(script.requests) == (3 if "解释" in prompt else 2)


def test_approval_does_not_disambiguate_an_unnamed_edit(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    name = "记录.md"
    change = call("edit", "write_file", operation="overwrite", path=name, content=EDITED)
    script = NativeScript([change, review(REQUEST)])
    with chat_client(tmp_path, base(pid), script=script) as client:
        for path in (name, "副本.md"):
            upload(client, pid, path, ORIGINAL.encode()).raise_for_status()
        run = submit(client, base(pid), spec("ambiguous", REQUEST))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(client, run, "completed")
        assert page.get("reason") == "partial", output(client, run)
        assert "尚未核实" in output(client, run)["text"]


@pytest.mark.parametrize(
    "request_text,body,cite_original,expected",
    [
        pytest.param(REQUEST, EDITED, False, None, id="verified"),
        pytest.param(REQUEST, EDITED.rstrip("\n"), False, "partial", id="lost-newline"),
        pytest.param(REQUEST, EDITED, True, None, id="self-citations"),
        pytest.param(
            "我想先改一处。请把地点那行的东楼改成南楼，保持其他行一致。",
            EDITED,
            True,
            None,
            id="one-change-self-citations",
        ),
        pytest.param(
            "请仅将《记录.md》里地点这一行的“东楼”换为“南楼”，其余行不动。",
            EDITED,
            True,
            None,
            id="named-self-citations",
        ),
    ],
)
def test_local_edit_after_citing_the_same_file(
    tmp_path, request_text, body, cite_original, expected
):
    """A retired quote must never be replayed or hide a separately proven edit."""
    pid, _, _ = setup(tmp_path, None)
    name = "记录.md"
    quote = ORIGINAL.rstrip("\n")
    conclusion = "地点和备注都提到了东楼。"

    def proposals():
        yield call("cite", "read_file", file_id=fid, version=1)
        yield answer(
            dict(
                text=conclusion,
                citations=[dict(file_id=fid, version=1, offset=0, quote=quote)],
            )
        )
        yield answer(
            dict(answers_question=True, checks=[dict(claim=0, verdict="supported", sources=[0])])
        )
        yield call("check", "read_file", file_id=fid, version=1)
        refs = []
        if cite_original:
            for line in ("地点：东楼", "备注：东楼集合"):
                refs.append(dict(file_id=fid, version=1, offset=ORIGINAL.index(line), quote=line))
        yield call(
            "edit", "write_file", operation="overwrite", path=name, content=body, citations=refs
        )

    script = NativeScript(proposals())
    with chat_client(tmp_path, base(pid), script=script) as client:
        fid = upload(client, pid, name, ORIGINAL.encode()).raise_for_status().json()["file_id"]
        prompt = "先核对记录.md 的地点和备注是否都提到东楼。"
        first = submit(client, base(pid), spec("cite", prompt))
        observed(client, first, "completed")
        (source,) = output(client, first)["file_sources"]
        assert source["file_id"] == fid and source["version"] == 1 and source["quote"] == quote
        second = submit(client, base(pid), spec("replace", request_text))
        card = observed(client, second, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"] == body
        assert client.get(item(pid, fid, 1)).content == ORIGINAL.encode()
        client.post(second + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(client, second, "completed")
        (receipt,) = page["chat_runtime"]["effects"]
        assert receipt["applied"] and receipt["can_open"] and receipt["visible"]
        assert receipt["file_id"] == fid and receipt["version"] == 2
        assert client.get(item(pid, fid, 2)).content == body.encode()
        assert page.get("reason") == expected
        text = output(client, second)["text"]
        assert "已保存" in text and ("未满足" if expected else "已核对") in text
        assert conclusion not in str(output(client, first))
        assert len(script.requests) == 5
        assert facts(script.requests[3])["history"] == [{"prompt": prompt}]
        assert conclusion not in str(script.requests[3:])


@pytest.mark.parametrize("different", ["other-source", "other-change", "revoked"])
def test_local_edit_does_not_bypass_source_checks(tmp_path, different):
    pid, _, _ = setup(tmp_path, None)
    name = "记录.md"
    prompt = "请将《记录.md》中地点那行的东楼改成南楼，备注保持原样。"
    body = EDITED.replace("标题：安排", "标题：会议") if different == "other-change" else EDITED
    line = "备注：东楼集合"

    def proposals():
        yield call("read", "read_file", file_id=source, version=1)
        ref = dict(file_id=source, version=1, offset=ORIGINAL.index(line), quote=line)
        yield call(
            "edit", "write_file", operation="overwrite", path=name, content=body, citations=[ref]
        )

    script = NativeScript(proposals())
    with chat_client(tmp_path, base(pid), script=script) as client:
        fid = upload(client, pid, name, ORIGINAL.encode()).raise_for_status().json()["file_id"]
        source = fid
        if different == "other-source":
            source = (
                upload(client, pid, "副本.md", ORIGINAL.encode())
                .raise_for_status()
                .json()["file_id"]
            )
        run = submit(client, base(pid), spec("cite-edit", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        preview = card["preview"]["content"]
        if different == "revoked":
            set_access(client, pid, False)
            res = client.post(run + "/tool-response", json=choice(card))
            assert res.status_code == 409
            assert client.get(item(pid, fid, 1)).content == ORIGINAL.encode()
            assert not client.get(item(pid, fid, 2)).is_success
            return
        assert preview.startswith(body + "\n\n参考出处")
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        page = observed(client, run, "completed")
        assert client.get(item(pid, fid, 2)).content == preview.encode()
        assert page.get("reason") == "partial"
        assert "未满足" in output(client, run)["text"]
