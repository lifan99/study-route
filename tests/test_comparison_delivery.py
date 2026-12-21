"""Exercise real chat publication with a fallible verifier and two independent sources."""

import pytest
from chat_activity_client import chat_client
from native_chat import NativeResponder
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_chat_web_sources import spec
from test_library_pages import _notice
from test_workspace_writes import upload

from study_route.activities.chat_evidence import align_comparison
from study_route.activities.chat_turn import _same_comparison

ENTRY = "m 是质量。"
NOTES = "力学\nF 是力，m 是质量。\n"
LECTURE = "牛顿第二定律。F 是力，a 是加速度，m 是质量。"


@pytest.mark.parametrize("case", ["followup", "second_request", "missing_file_ref"])
def test_answer_evidence_after_comparison(tmp_path, case):
    url, _, doc = _notice(tmp_path, LECTURE)
    pid = url.split("/")[-1]
    with chat_client(tmp_path, url) as client:
        fid = upload(client, pid, "力学.md", NOTES.encode()).raise_for_status().json()["file_id"]
    first = "请核对力学.md 和讲义里的符号解释。"
    follow = "我记得 m 的解释也漏了，你确定吗？"
    if case == "second_request":
        follow += "再核对笔记里是否只少了一个定义。"
    if case == "missing_file_ref":
        first = "我记得力学.md 里漏了 m 的定义。请对照讲义核实，并分别给出文件和讲义的依据。"

    def respond(packet):
        turn = "first" if packet["prompt"] == first else "next"
        if not packet["tool_results"]:
            return call(turn + "-file", "read_file", file_id=fid, version=1)
        if len(packet["tool_results"]) == 1:
            return call(turn + "-page", "read_material_page", material_id=doc.material_id, page=2)
        source = dict(passage_id=packet["passages"][-1]["id"], quote=LECTURE)
        file = dict(file_id=fid, version=1, offset=NOTES.index(ENTRY), quote=ENTRY)
        if case == "missing_file_ref":
            return dict(text="笔记写有“m 是质量。”讲义同样写了“m 是质量。”", citations=[source])
        if turn == "first":
            return dict(text="两处都写明了质量的符号。", citations=[file, source])
        return dict(
            text="m 的解释没有遗漏。这行只列了两个符号。讲义也写明了 m 是质量。只少了 a 的解释。",
            citations=[file, source | {"quote": LECTURE.split("。", 1)[1]}],
        )

    def verify(packet):
        if case == "missing_file_ref":
            assert len(packet["citations"]) == 2
            assert packet["citations"][1] == dict(
                file_id=fid, version=1, offset=NOTES.index(ENTRY), quote=ENTRY
            )
        checks = [
            dict(claim=i, verdict="supported", sources=[0, 1]) for i in range(len(packet["claims"]))
        ]
        if packet["prompt"] != first:
            assert len(checks) == 4
            for i in [1, 3]:
                checks[i].update(verdict="unknown", sources=[])
            checks[2].update(sources=[1])
        return dict(answers_question=True, partial=False, answer_basis=[0], checks=checks)

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("initial", first))
        state = observed(client, run, "completed")
        if case != "missing_file_ref":
            assert not state.get("reason")
            run = submit(client, url, spec("again", follow))
            state = observed(client, run, "completed")
        result = output(client, run)
        assert state.get("reason") == ("partial" if case == "second_request" else None), result
        assert "m 是质量" in result["text"] and "只少了" not in result["text"]
        assert result["file_sources"][0]["quote"] == ENTRY
        assert result["sources"][0]["page"] == 2


@pytest.mark.parametrize(
    "case",
    ["ok", "ambiguous", "truncated", "partial", "other", "invented", "suffix", "refused", "two"],
)
def test_only_an_unambiguous_visible_file_quote_can_be_added(case):
    body = NOTES * (2 if case == "ambiguous" else 1)
    data = dict(
        kind="file",
        file_id="id",
        version=1,
        path="力学.md",
        text=body,
        offset=int(case == "partial"),
        next_offset=None,
    )
    source = dict(passage_id="p", quote=LECTURE)
    packet = dict(
        current="请核对" + ("别的" if case == "other" else "力学") + ".md 和讲义。",
        tool_results=[
            dict(
                slot="read.1",
                status="found",
                data=data,
                complete=True,
                truncated=case == "truncated",
            )
        ],
        passages=[dict(id="p", text=LECTURE)],
    )
    packet["current"] = {
        "suffix": "请核对《旧力学.md》和讲义。",
        "refused": "请对照原文，别引用力学.md。",
        "two": "请对照力学.md 和热学.md 与讲义。",
    }.get(case, packet["current"])
    draft = "笔记写明“m 是长度。”" if case == "invented" else "笔记写明“m 是质量。”"
    result = align_comparison(packet, [source], draft)
    expected = [source]
    if case == "ok":
        expected.append(dict(file_id="id", version=1, offset=body.index(ENTRY), quote=ENTRY))
    assert result == expected


@pytest.mark.parametrize("case", ["clarify", "different", "dropped", "sources", "another_topic"])
def test_followup_cannot_select_a_convenient_older_file(case):
    packet = dict(
        history=[dict(prompt="请比较力学.md 和讲义。", reply="已核对。")],
        previous_quotes=[dict(passage_id="prior", quote=LECTURE)],
    )
    if case == "different":
        packet["history"].append(dict(prompt="请比较光学.md 和讲义。", reply="已核对。"))
    if case == "dropped":
        packet["history"][0].pop("reply")
    if case == "sources":
        packet["previous_quotes"].append(dict(passage_id="other", quote=LECTURE))
    if case == "another_topic":
        packet["history"].append(dict(prompt="聊聊历史。", reply="好的。"))
    packet["history"].append(dict(prompt="能再核实下是哪一页吗？请带上原句。", reply="第 2 页。"))
    assert _same_comparison(packet, "力学.md") == (case == "clarify")
