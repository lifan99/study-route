"""A cited insertion must preserve the original outside the requested gap."""

import hashlib
import json
from contextlib import closing

import pytest
from chat_activity_client import chat_client
from native_chat import NativeResponder
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_chat_web_sources import spec
from test_library_pages import _notice
from test_tool_effects import choice
from test_workspace_files import item, set_access
from test_workspace_writes import upload

from study_route.db import connect
from study_route.runtime.file_requests import literal_edit

NAME = "色卡.md"
LINE = "暖色 是红色，冷色 是蓝色。"
MISSING = "中性色 是灰色"
FIXED = LINE.replace("冷色", MISSING + "，冷色")
OLD = "# 2026 图例\n" + LINE + "\n保留 42 份色样。\n"
NEW = OLD.replace(LINE, FIXED)
REQUEST = "请按资料原文补上缺失的定义，插在暖色与冷色之间，其他内容保持不变。"
PARAPHRASE = "那就用讲义原话只补上缺的那个定义，放在 暖色 和 冷色 中间，标点照原来的格式，其他内容一个字都别改。"


def _script(mid, fid, prompt, *, body=NEW, cited=True):
    def reply(packet):
        actions = [entry["tool"] for entry in packet["tool_results"]]
        if packet["prompt"] == "再核对一下冷色。":
            return dict(text="保留原来的冷色。", citations=[])
        if packet["prompt"] != prompt:
            if not actions:
                return call("read", "read_file", file_id=fid, version=1)
            return dict(
                text="旧稿列了暖色与冷色。",
                citations=[dict(file_id=fid, version=1, offset=OLD.index(LINE), quote=LINE)],
            )
        if not actions:
            return call("lookup", "read_material_page", material_id=mid, page=2)
        if "write_file" in actions:
            return dict(text="还没有保存。", citations=[])
        ref = dict(passage_id=packet["passages"][0]["id"], quote=FIXED)
        return call(
            "retry" if packet.get("tool_feedback") else "save",
            "write_file",
            operation="overwrite",
            path=NAME,
            content=body,
            citations=[ref] if cited else [],
        )

    return NativeResponder(reply)


@pytest.mark.parametrize("prompt,third", [(REQUEST, False), (PARAPHRASE, True)])
def test_cited_insert_after_reading_v1(tmp_path, prompt, third):
    url, _, doc = _notice(tmp_path, FIXED)
    pid = url.split("/")[-1]
    with chat_client(tmp_path, url) as client:
        fid = upload(client, pid, NAME, OLD.encode()).raise_for_status().json()["file_id"]
    body = NEW.replace(MISSING, MISSING + "[1]") if third else NEW
    script = _script(doc.material_id, fid, prompt, body=body)
    with chat_client(tmp_path, url, script=script) as client:
        first = submit(client, url, spec("compare", "核对色卡.md 中的颜色定义。"))
        observed(client, first, "completed")
        assert output(client, first)["file_sources"][0]["version"] == 1
        if third:
            observed(client, submit(client, url, spec("check", "再核对一下冷色。")), "completed")
        run = submit(client, url, spec("insert", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert client.get(item(pid, fid, 1)).content == OLD.encode()
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        (receipt,) = result["chat_runtime"]["effects"]
        assert receipt["file_id"] == fid and receipt["version"] == 2 and receipt["applied"]
        assert card["preview"]["content"] == NEW
        assert client.get(item(pid, fid, 2)).content == NEW.encode()
        assert result.get("reason") is None and "已保存" in output(client, run)["text"]
        after = [packet for packet in script.packets if packet["prompt"] == prompt]
        assert len(after) == 2 and "旧稿列了" not in str(after)
        with closing(connect(tmp_path)) as db:
            sources = db.execute(
                "SELECT sources FROM workspace_file_intents WHERE file_id=? AND version=2",
                (fid,),
            ).fetchone()[0]
            assert json.loads(sources)[0]["quote"] == FIXED


@pytest.mark.parametrize("error", ["missing_source", "wrong_source"])
def test_insertion_proposal_and_retry_keep_citations_out_of_the_original(tmp_path, error):
    url, _, doc = _notice(tmp_path, FIXED)
    pid = url.split("/")[-1]

    def reply(packet):
        tools = [row["tool"] for row in packet["tool_results"]]
        if not tools:
            return call("read", "read_file", file_id=fid, version=1)
        if "read_material_page" not in tools:
            return call("lookup", "read_material_page", material_id=doc.material_id, page=2)
        ref = dict(passage_id=packet["passages"][0]["id"], quote=FIXED)
        retry = bool(packet.get("tool_feedback"))
        return call(
            "retry" if retry else "draft",
            "write_file",
            operation="overwrite",
            path=NAME,
            content=NEW if retry else NEW.replace("保留", "不应回传"),
            citations=[ref] if retry or error == "wrong_source" else [],
        )

    script = NativeResponder(reply)
    with chat_client(tmp_path, url, script=script) as client:
        fid = upload(client, pid, NAME, OLD.encode()).raise_for_status().json()["file_id"]
        run = submit(client, url, spec("insert", PARAPHRASE))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert client.get(item(pid, fid, 1)).content == OLD.encode()
        assert card["preview"]["content"] == NEW
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        (receipt,) = result["chat_runtime"]["effects"]
        assert receipt["applied"] and receipt["file_id"] == fid and receipt["version"] == 2
        assert client.get(item(pid, fid, 2)).content == NEW.encode()
        assert "已保存" in output(client, run)["text"]

    first, _, proposal, retry = script.requests
    (feedback,) = script.packets[-1]["tool_feedback"]
    assert feedback["reason"] == "invalid_draft" and feedback["issues"][0]["reason"] == error
    assert "不应回传" not in str(retry)
    for request in (first, proposal, retry):
        system = request["messages"][0]["content"]
        assert "read_file" in system and "完整原件" in system
        assert "overwrite" in system and "分隔符" in system and "末尾换行" in system
        assert "同一段" in system and "左右邻项" in system and "新定义" in system
        assert "citations 只给一条" in system and "不要改写旧条目" in system
        assert "正文事实逐条标引用" not in system and "每条引用陈述" not in system
        assert "多份原文合成文档" not in system and "每条事实紧跟" not in system
    assert "再次调用 write_file" in retry["messages"][0]["content"]
    assert "再次调用 write_file" not in proposal["messages"][0]["content"]


@pytest.mark.parametrize("enabled", [False, True])
def test_insertion_guidance_requires_both_exact_request_and_write_tool(tmp_path, enabled):
    url, _, _ = _notice(tmp_path, FIXED)
    prompt = REQUEST + "另外再解释新定义。" if enabled else REQUEST
    script = NativeResponder(lambda _: dict(text="需要进一步核对。", citations=[]))
    with chat_client(tmp_path, url, script=script) as client:
        if not enabled:
            set_access(client, url.split("/")[-1], False)
        observed(client, submit(client, url, spec("other", prompt)), "completed")
    first = script.requests[0]
    assert ("write_file" in {t["function"]["name"] for t in first["tools"]}) == enabled
    system = first["messages"][0]["content"]
    assert "左右邻项" not in system
    if enabled:
        # General writing stays available. Extra teaching work rules out an
        # automatic, byte-preserving insertion into an existing document.
        assert "write_file" in system and "overwrite" not in system


@pytest.mark.parametrize("change", ["extra", "wrong", "no_source", "move", "newline"])
def test_unproven_gap_does_not_become_a_write(tmp_path, change):
    url, _, doc = _notice(tmp_path, FIXED)
    pid = url.split("/")[-1]
    body = {
        "extra": NEW.replace("保留", "换掉"),
        "wrong": NEW.replace("灰色", "紫色"),
        "move": OLD + MISSING,
        "newline": NEW.rstrip("\n"),
    }.get(change, NEW)
    script = _script(doc.material_id, None, REQUEST, body=body, cited=change != "no_source")
    with chat_client(tmp_path, url, script=script) as client:
        fid = upload(client, pid, NAME, OLD.encode()).raise_for_status().json()["file_id"]
        run = submit(client, url, spec("insert", REQUEST))
        status = observed(client, run, "completed")
        assert status.get("reason") == "partial" and not status["chat_runtime"].get("effects")
        assert "未保存" in output(client, run)["text"]
        assert client.get(item(pid, fid, 1)).content == OLD.encode()
        assert not client.get(item(pid, fid, 2)).is_success


@pytest.mark.parametrize("change", ["revoke", "replace"])
def test_source_insert_approval_does_not_renew_access(tmp_path, change):
    from test_materials import pdf_bytes

    from study_route.materials import editions

    url, lid, doc = _notice(tmp_path, FIXED)
    pid = url.split("/")[-1]
    script = _script(doc.material_id, None, REQUEST)
    with chat_client(tmp_path, url, script=script) as client:
        fid = upload(client, pid, NAME, OLD.encode()).raise_for_status().json()["file_id"]
        run = submit(client, url, spec("insert", REQUEST))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        if change == "revoke":
            set_access(client, pid, False)
        else:
            with closing(connect(tmp_path)) as db, db:
                editions.put(db, tmp_path, lid, "notice.pdf", pdf_bytes("new", FIXED))
        assert client.post(run + "/tool-response", json=choice(card)).status_code == 409
        assert client.get(item(pid, fid, 1)).content == OLD.encode()
        assert not client.get(item(pid, fid, 2)).is_success


def test_insert_behind_explicit_anchors_is_verbatim_and_unambiguous():
    edit = literal_edit("请在温度和时间之间按教材原文补齐缺少的释义，其余不动。")
    old = "温度：室温；时间：一小时。\r\n"
    entry = "湿度：干燥"
    new = old.replace("时间", entry + "；时间")
    digest = hashlib.sha256(old.encode()).hexdigest()
    assert edit.candidate(new, digest, new.strip()) == (new, entry)
    assert edit.candidate(new, digest, "温度：室温；湿度：潮湿；时间：一小时。") is None
    assert edit.candidate(new.replace("干燥；", "干燥，"), digest, new.strip()) is None
    assert edit.candidate(new.replace("\r\n", "\n"), digest, new.strip()) is None
    duplicate = hashlib.sha256((old * 2).encode()).hexdigest()
    assert edit.candidate(new + old, duplicate, new.strip()) is None
    assert literal_edit(REQUEST + "另外再解释新定义。") is None
    assert literal_edit("不要" + REQUEST) is None


@pytest.mark.parametrize(
    "earlier",
    [
        "散度的含义为离散程度。",
        "将散度定义为离散程度。",
        "离散程度称为散度。",
        "表格：散度 —— 离散程度。",
        "散度：离散程度。",
    ],
)
def test_definition_elsewhere_is_not_missing(earlier):
    edit = literal_edit("请在下界与上界之间按教材原文补齐缺少的释义，其余不动。")
    old = earlier + "\n下界是零，上界是一。\n"
    quote = "下界是零，散度是离散程度，上界是一。"
    new = old.replace("下界是零，上界是一。", quote)
    assert edit.candidate(new, hashlib.sha256(old.encode()).hexdigest(), quote) is None


def test_definition_is_the_one_in_the_gap_not_just_any_quotation():
    edit = literal_edit("请在量程与精度之间按资料原话补上定义，其余不变。")
    old = "量程为满刻度，精度为偏差。\n"
    intended = "量程为满刻度，分度为最小格，精度为偏差。"
    another = "温度为室温"
    digest = hashlib.sha256(old.encode()).hexdigest()
    quote = intended + another + "。"
    assert edit.candidate(old.replace("精度", another + "，精度"), digest, quote) is None
    assert edit.candidate(intended + "\n", digest, quote) == (intended + "\n", "分度为最小格")
    assert edit.candidate(intended + "\n", digest, "分度为最小格") is None
    assert (
        edit.candidate(intended + "\n", digest, intended.replace("精度", another + "，精度"))
        is None
    )


def test_variable_inside_expression_is_not_a_definition():
    edit = literal_edit("请在x和z之间照教材原文补上定义，其余不变。")
    old = "q=x+y*(z-y)/y\nx 为最小值，z 为最大值。\n"
    quote = "x 为最小值，y 为中位数，z 为最大值。"
    new = old.replace("x 为最小值，z 为最大值。", quote)
    assert edit.candidate(new, hashlib.sha256(old.encode()).hexdigest(), quote) == (
        new,
        "y 为中位数",
    )


def test_short_definition_uses_the_adopted_quote_after_a_mixed_file_read(tmp_path):
    url, _, doc = _notice(tmp_path, FIXED)
    pid = url.split("/")[-1]
    prompts = ("引用色卡的定义。", "刚才那句在第几页？带上原话。", "再与旧稿核对。", REQUEST)

    def reply(packet):
        stage = prompts.index(packet["prompt"])
        tools = [row["tool"] for row in packet["tool_results"]]
        if stage < 3 and not tools:
            return call("lookup", "read_material_page", material_id=doc.material_id, page=2)
        if stage >= 2 and "read_file" not in tools:
            return call("read", "read_file", file_id=fid, version=1)
        ref = dict(passage_id=packet["passages"][0]["id"], quote=FIXED)
        if stage == 3:
            return call(
                "save" if not packet.get("tool_feedback") else "retry",
                "write_file",
                operation="overwrite",
                path=NAME,
                content=NEW,
                citations=[ref | {"quote": MISSING}],
            )
        if stage == 2:
            old = dict(file_id=fid, version=1, quote=LINE, offset=OLD.index(LINE))
            return dict(text=f"旧稿写着“{LINE}”[1]教材写着“{FIXED}”[2]", citations=[old, ref])
        return dict(text=FIXED, citations=[ref])

    def verify(packet):
        sources = list(range(len(packet["citations"])))
        return dict(
            answers_question=True,
            checks=[
                dict(claim=i, verdict="supported", sources=sources)
                for i in range(len(packet["claims"]))
            ],
        )

    script = NativeResponder(reply, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        fid = upload(client, pid, NAME, OLD.encode()).raise_for_status().json()["file_id"]
        for i, prompt in enumerate(prompts[:3]):
            run = submit(client, url, spec(f"source-{i}", prompt))
            observed(client, run, "completed")
            answer = output(client, run)
            assert answer["sources"][0]["quote"] == FIXED
        assert answer["file_sources"][0]["version"] == 1
        run = submit(client, url, spec("insert", REQUEST))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"] == NEW
        assert client.get(item(pid, fid, 1)).content == OLD.encode()
        client.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(client, run, "completed")
        assert result.get("reason") is None and "已保存" in output(client, run)["text"]
        assert client.get(item(pid, fid, 2)).content == NEW.encode()
        with closing(connect(tmp_path)) as db:
            (sources,) = db.execute(
                "SELECT sources FROM workspace_file_intents WHERE file_id=? AND version=2", (fid,)
            ).fetchone()
            (proof,) = json.loads(sources)
            assert proof["quote"] == FIXED and proof["version"] == doc.version
            assert proof["passage_id"] == answer["sources"][0]["passage_id"]
        after = [packet for packet in script.packets if packet["prompt"] == REQUEST]
        assert len(after) == 2 and "旧稿写着" not in str(after)


def test_short_definition_alignment_requires_a_unique_complete_witness():
    from study_route.activities.chat_evidence import align_insertion

    short = dict(passage_id="a", quote=MISSING)
    full = short | {"quote": FIXED}
    args = dict(operation="overwrite", path=NAME, content=NEW, citations=[short])
    read = dict(
        tool="read_file",
        slot="read.1",
        status="ok",
        complete=True,
        data=dict(path=NAME, text=OLD, offset=0, next_offset=None),
    )
    packet = dict(tool_results=[read], previous_quotes=[full], passages=[dict(id="a", text=FIXED)])
    assert align_insertion(packet, REQUEST, args) == args | {"citations": [full]}
    for change in (
        dict(previous_quotes=[]),
        dict(previous_quotes=[full | {"passage_id": "b"}]),
        dict(previous_quotes=[full, full]),
        dict(passages=[dict(id="b", text=FIXED)]),
        dict(passages=[dict(id="a", text=MISSING)]),
        dict(passages=[dict(id="a", text=FIXED * 2)]),
        dict(tool_results=[read | {"truncated": True}]),
        dict(tool_results=[read | {"data": read["data"] | {"text": OLD + "extra"}}]),
    ):
        assert align_insertion(packet | change, REQUEST, args) == args
    for citation in (
        short | {"quote": "灰色"},
        short | {"quote": "暖色 是红色"},
        short | {"passage_id": "b"},
        short | {"version": 1},
    ):
        other = args | {"citations": [citation]}
        assert align_insertion(packet, REQUEST, other) == other
