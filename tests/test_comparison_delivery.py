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
        initial = script.requests[0]["messages"][0]["content"]
        assert "list_files" in initial and "read_file" in initial and "kb_files" in initial
        writer, reviewer = script.packets[2:4]
        assert writer["passages"] == reviewer["passages"]
        lecture = writer["passages"][-1]
        assert (lecture["material_id"], lecture["version"], lecture["page"]) == (
            doc.material_id,
            doc.version,
            2,
        )
        assert lecture["text"] == LECTURE
        assert writer["tool_results"][0]["data"]["text"] == NOTES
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


@pytest.mark.parametrize(
    "case",
    [
        "file",
        "pasted",
        "disagree",
        "uncited",
        "ambiguous",
        "extra",
        "correction",
        "newline",
        "division",
        "retired",
    ],
)
def test_definition_lookup_needs_both_originals(tmp_path, case):
    direct = case in {"uncited", "ambiguous", "extra", "correction", "newline"}
    notes = "# 力学\n" + NOTES
    if case == "disagree":
        notes = notes.replace("质量", "长度")
    if case == "division":
        notes += "m 是动量/速度。\n"
    if case == "retired":
        notes += "前述定义有误，应作废。\n"
    other = {"ambiguous": LECTURE, "correction": "勘误。m 是长度。"}.get(case, "序言。")
    url, _, doc = _notice(tmp_path, LECTURE, first=other)
    pid = url.split("/")[-1]
    with chat_client(tmp_path, url) as client:
        fid = upload(client, pid, "力学.md", notes.encode()).raise_for_status().json()["file_id"]
    pasted = "\n以下是工作区原件全文。\n" + notes.rstrip("\n")
    first = "请核对力学.md 和 notice 的符号解释。" + pasted
    follow = "我记得 m 的解释也漏了，你确定吗？"
    if direct:
        first = "我记得力学.md 里漏了 m 的定义。请对照 notice 核实我有没有记错，并分别给出笔记和讲义的依据。"
        if case == "extra":
            first += "还要核对力的单位。"
        if case == "newline":
            pasted = pasted.replace("以下", "还要核查力的单位。以下")
        first += pasted

    def respond(packet):
        start = packet["prompt"] == first
        count = len(packet["tool_results"])
        if direct or not start and case == "file":
            if not count:
                return call("look", "read_file", file_id=fid, version=1)
            if not direct:
                return dict(
                    text="笔记写了质量。",
                    citations=[
                        dict(file_id=fid, version=1, offset=notes.index(ENTRY), quote=ENTRY)
                    ],
                )
        if start:
            if count == int(direct):
                return call("page", "read_material_page", material_id=doc.material_id, page=2)
            if direct:
                if case in {"ambiguous", "correction"} and count == 2:
                    return call(
                        "other-page", "read_material_page", material_id=doc.material_id, page=1
                    )
                return dict(text="read_file()", citations=[])
            return dict(
                text="讲义写了质量。",
                citations=[dict(passage_id=packet["passages"][-1]["id"], quote=LECTURE)],
            )
        if not count:
            return call("confirm", "read_material_page", material_id=doc.material_id, page=2)
        return dict(
            text="确定。两处都写了质量。",
            citations=[dict(passage_id=packet["passages"][-1]["id"], quote=ENTRY[:-1])],
        )

    def verify(packet):
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=[0],
            checks=[
                dict(claim=i, verdict="unknown" if i else "supported", sources=[0])
                for i in range(len(packet["claims"]))
            ],
        )

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("original", first))
        state = observed(client, run, "completed")
        if not direct:
            assert not state.get("reason")
            run = submit(client, url, spec("challenge", follow))
            state = observed(client, run, "completed")
        result = output(client, run)
        if case not in {"file", "pasted", "uncited"}:
            assert state.get("reason") and "m 是质量" not in result["text"], result
            return
        assert not state.get("reason") and "m 是质量" in result["text"], result
        assert result["sources"][0]["page"] == 2
        if case == "pasted":
            assert "你提供" in result["text"] and not result.get("file_sources")
        else:
            assert result["file_sources"][0]["version"] == 1
        if case == "file":
            assert any(
                LECTURE in p["text"]
                for q in script.packets
                if q["prompt"] == follow
                for p in q["passages"]
            )


@pytest.mark.parametrize(
    "case",
    [
        "omitted",
        "complete",
        "other_request",
        "counter",
        "partial",
        "truncated",
        "mismatch",
        "extra_line",
        "extra_tail",
        "extra_check",
    ],
)
def test_verifiable_comparison_with_rejected_extras(tmp_path, case):
    expr = "F = m * a"
    defs = "F 是力，a 是加速度，m 是质量。"
    source = "牛顿第二定律为 " + expr + "。" + defs
    url, _, doc = _notice(tmp_path, source)
    pid = url.split("/")[-1]
    pasted = case in {
        "omitted",
        "counter",
        "other_request",
        "partial",
        "extra_line",
        "extra_tail",
        "extra_check",
    }
    notes = "# 力学\n" + expr + "\n" + (defs.replace("a 是加速度，", "") if pasted else defs)
    if case == "counter":
        notes += "\n另注 a 指加速度。"
    if case == "mismatch":
        notes = notes.replace("质量", "长度")
    with chat_client(tmp_path, url) as client:
        fid = upload(client, pid, "力学.md", notes.encode()).raise_for_status().json()["file_id"]
    prompt = "帮我核查力学.md 的公式和符号说明，跟讲义比有遗漏吗？先只核查，给个出处。"
    if pasted:
        prompt = "拿 notice 核对一下工作区的力学.md，公式和符号说明有漏的吗？有的话告诉我漏掉的符号名，给出处，先别动文件。"
        if case == "other_request":
            prompt += "还要解释单位。"
        prompt += {
            "extra_line": "\n还想知道谁最早提出这个公式。",
            "extra_check": "核对完请写一首诗。",
        }.get(case, "")
        prompt += "下面是和工作区原件完全一致的全文。"
        if case == "extra_tail":
            prompt += "还要查原文作者。"
        prompt += "\n" + notes

    def respond(packet):
        count = len(packet["tool_results"])
        if not pasted and not count:
            return call(
                "read",
                "read_file",
                file_id=fid,
                version=1,
                limit=len(notes) - int(case == "truncated"),
            )
        if count == int(not pasted):
            return call("read-page", "read_material_page", material_id=doc.material_id, page=2)
        refs = [dict(passage_id=packet["passages"][-1]["id"], quote=source)]
        if not pasted:
            refs.insert(
                0,
                dict(
                    file_id=fid,
                    version=1,
                    offset=notes.index(expr),
                    quote=notes[notes.index(expr) :].rstrip("。"),
                ),
            )
        return dict(
            text="公式一致。"
            + ("符号说明漏了 a，讲义写的是“a 是加速度”。" if pasted else "双方的符号说明也一致。")
            + "题外补充说法。未改动任何文件。",
            citations=refs,
        )

    def verify(packet):
        indices = list(range(len(packet["citations"])))
        return dict(
            answers_question=True,
            partial=case == "partial",
            answer_basis=[0, 1],
            checks=[
                dict(claim=0, verdict="supported", sources=indices),
                dict(claim=1, verdict="supported", sources=indices, requires_full_scope=pasted),
                dict(claim=2, verdict="unknown", sources=[] if pasted else [1]),
                dict(claim=3, verdict="unknown", sources=[]),
            ],
        )

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("compare", prompt))
        state = observed(client, run, "completed")
        result = output(client, run)
        assert (not state.get("reason")) == (case in {"complete", "omitted"}), result
        assert "题外" not in result["text"]
        if case in {"complete", "omitted"}:
            assert "公式" in result["text"] and "a 是加速度" in result["text"]
            assert result["sources"][0]["page"] == 2


@pytest.mark.parametrize("case", ["formula_first", "definition_first", "different_file", "split"])
def test_followup_identifies_file_by_version_not_citation_count(tmp_path, case):
    expr = "F = m * a"
    definitions = "F 是力，m 是质量，a 是加速度。"
    notes = "# 运动\n" + expr + "\n" + definitions + "\n"
    lecture = "关系式为 " + expr + "。" + definitions
    url, _, doc = _notice(tmp_path, lecture)
    pid = url.split("/")[-1]
    with chat_client(tmp_path, url) as client:

        def add(name):
            return upload(client, pid, name, notes.encode()).raise_for_status().json()["file_id"]

        fid = add("运动.md")
        other = add("另册.md") if case == "different_file" else None
    first = "帮我核查运动.md 的公式和符号说明，跟讲义比有遗漏吗？"
    follow = "是不是根本没写质量？你再看一下。"

    def respond(packet):
        initial = packet["prompt"] == first
        step = len(packet["tool_results"])
        if step == 0:
            return call("read" if initial else "check", "read_file", file_id=fid, version=1)
        if initial and step == 1:
            return call("page", "read_material_page", material_id=doc.material_id, page=2)
        if other and not initial and step == 1:
            return call("read-other", "read_file", file_id=other, version=1)

        def cite(text, file_id=fid):
            return dict(file_id=file_id, version=1, offset=notes.index(text), quote=text)

        if initial:
            ref = dict(passage_id=packet["passages"][-1]["id"], quote=lecture)
            return dict(text="公式和符号说明一致。", citations=[cite(notes.strip()), ref])
        refs = [cite(expr, other or fid), cite(definitions)]
        if case == "definition_first":
            refs.reverse()
        if case == "split":
            refs = [cite("m 是"), cite("质量")]
        return dict(text="笔记里的公式在第一行 [1]，符号说明写明了质量 [2]。", citations=refs)

    def verify(packet):
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=[0],
            checks=[dict(claim=0, verdict="supported", sources=[0, 1])],
        )

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        start = submit(client, url, spec("compare", first))
        assert not observed(client, start, "completed").get("reason")
        run = submit(client, url, spec("look-again", follow))
        state = observed(client, run, "completed")
        reply = output(client, run)
        if case in {"different_file", "split"}:
            assert state.get("reason") and "m 是质量" not in reply["text"], reply
            return
        assert not state.get("reason") and "m 是质量" in reply["text"], reply
        (file,) = reply["file_sources"]
        (source,) = reply["sources"]
        assert (file["file_id"], file["version"], file["quote"]) == (fid, 1, definitions)
        assert source["page"] == 2 and source["quote"] == lecture


@pytest.mark.parametrize(
    "case",
    [
        "both",
        "legend",
        "misplaced",
        "incomplete",
        "wrong",
        "conflict",
        "broader",
        "partial",
        "extra",
    ],
)
def test_compare_quoted_legend_with_complete_notes(tmp_path, case):
    expr = "P = U * I"
    legend = "P 是功率，U 是电压，I 是电流。"
    source = f"功率公式为 {expr}。{legend}"
    notes = f"# 电学\n{expr}\n{legend}\n"
    if case == "wrong":
        notes = notes.replace("电流", "电阻")
    if case == "conflict":
        notes += "勘误，I 是电阻。"
    url, _, doc = _notice(tmp_path, source)
    pid = url.split("/")[-1]
    with chat_client(tmp_path, url) as client:
        fid = upload(client, pid, "电学.md", notes.encode()).raise_for_status().json()["file_id"]
    question = "核对电学.md 的公式和符号说明，跟讲义比有遗漏吗？给个出处。"
    if case == "broader":
        question += "讲义全文还有没有其他定义？"
    if case == "extra":
        question += "再解释电阻。"

    def respond(packet):
        count = len(packet["tool_results"])
        if count == 0:
            return call("page", "read_material_page", material_id=doc.material_id, page=2)
        if count == 1:
            return call(
                "notes",
                "read_file",
                file_id=fid,
                version=1,
                limit=len(notes) - int(case == "incomplete"),
            )
        return dict(
            text=(
                "笔记的公式及符号说明与讲义一致，没有遗漏。[1][2]\n"
                "笔记省略了公式名称，公式本身相同。[1][2]\n"
                "本次仅核查，未修改或保存文件。"
            ),
            citations=[
                dict(passage_id=packet["passages"][-1]["id"], quote=source),
                dict(
                    file_id=fid,
                    version=1,
                    offset=notes.index(legend) if case == "misplaced" else notes.index(expr),
                    quote=notes[notes.index(expr) :].split("。")[0],
                ),
            ],
        )

    def verify(packet):
        return dict(
            answers_question=True,
            partial=case == "partial",
            answer_basis=[0, 1],
            checks=[
                dict(
                    claim=0,
                    verdict="supported",
                    sources=[0, 1],
                    requires_full_scope=case != "legend",
                ),
                dict(claim=1, verdict="supported", sources=[0, 1], requires_full_scope=True),
                dict(claim=2, verdict="unrelated", sources=[]),
            ],
        )

    script = NativeResponder(respond, verify=verify)
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("compare", question))
        state = observed(client, run, "completed")
        result = output(client, run)
        assert script.stages == ["decide", "decide", "decide", "verify"]
        assert "省略了公式名称" not in result["text"] and "未修改" not in result["text"]
        if case == "misplaced":
            assert script.packets[-1]["citations"][1]["offset"] == notes.index(expr)
            assert result["file_sources"][0]["offset"] == notes.index(expr)
        if case in {"both", "legend", "misplaced"}:
            assert not state.get("reason"), result
            assert expr in result["text"] and legend.rstrip("。") in result["text"]
            assert "引文" in result["text"] and "没有遗漏" in result["text"]
            assert result["sources"][0]["page"] == 2
            assert result["file_sources"][0]["version"] == 1
        else:
            assert state.get("reason"), result
            assert "没有遗漏" not in result["text"]


@pytest.mark.parametrize(
    "mode",
    [
        "aside",
        "reversed",
        "heading",
        "correction",
        "withdrawn",
        "qualification",
        "unmatched",
        "operand",
        "depends",
        "other",
    ],
)
def test_comparison_needs_a_self_contained_pair_of_originals(tmp_path, mode):
    from contextlib import closing

    from test_materials import pdf_bytes

    from study_route.db import connect
    from study_route.materials import editions

    expr = "P = U * I"
    legend = "P 是功率，U 是电压，I 是电流。"
    source = f"功率公式为 {expr}。{legend}"
    extra = {
        "heading": "电学",
        "correction": "勘误，之前的定义已经作废。",
        "withdrawn": "本讲义中的功率公式已废止。",
        "qualification": "本式仅限恒定电流条件下使用。",
        "unmatched": "磁学扩展练习。",
        "operand": "I 是电阻。",
    }.get(mode, "电学扩展练习。")
    notes = f"# 电学\n{expr}\n{legend}\n"
    url, lid, doc = _notice(tmp_path, source, first=extra)
    other = doc
    if mode == "other":
        with closing(connect(tmp_path)) as db, db:
            other = editions.put(db, tmp_path, lid, "补充讲义.pdf", pdf_bytes(extra))
    with chat_client(tmp_path, url) as client:
        fid = (
            upload(client, url.split("/")[-1], "电学.md", notes.encode())
            .raise_for_status()
            .json()["file_id"]
        )

    def respond(packet):
        count = len(packet["tool_results"])
        if count == 0:
            return call("extra", "read_material_page", material_id=other.material_id, page=1)
        if count == 1:
            return call("source", "read_material_page", material_id=doc.material_id, page=2)
        if count == 2:
            return call("file", "read_file", file_id=fid, version=1)
        refs = [dict(passage_id=p["id"], quote=p["text"]) for p in packet["passages"]]
        assert [r["quote"] for r in refs] == [extra, source]
        if mode != "reversed":
            refs.reverse()
        return dict(
            text="公式一致。符号说明没有遗漏。另页还有一道练习。",
            citations=[
                dict(file_id=fid, version=1, offset=notes.index(expr), quote=expr + "\n" + legend),
                *refs,
            ],
        )

    def verify(packet):
        pair = [0, 2 if mode == "reversed" else 1]
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=[0, 1, 2],
            checks=[
                dict(claim=0, verdict="supported", sources=pair),
                dict(
                    claim=1,
                    verdict="supported",
                    sources=[0, 1, 2] if mode == "depends" else pair,
                    requires_full_scope=True,
                ),
                dict(claim=2, verdict="supported", sources=[1, 2], requires_full_scope=True),
            ],
        )

    script = NativeResponder(respond, verify=verify)
    question = "核对电学.md 的公式和符号说明，跟讲义比有遗漏吗？给个出处。"
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("compare", question))
        state = observed(client, run, "completed")
        result = output(client, run)
        assert script.stages[-1] == "verify"
        if mode in {"aside", "reversed", "heading"}:
            assert not state.get("reason"), result
            assert expr in result["text"] and "I 是电流" in result["text"]
            assert "练习" not in result["text"] and "没有遗漏" in result["text"]
            assert [s["page"] for s in result["sources"]] == [2]
            assert [f["file_id"] for f in result["file_sources"]] == [fid]
        else:
            assert state.get("reason") and "没有遗漏" not in result["text"], result


@pytest.mark.parametrize(
    "mode",
    [
        "separate",
        "adjacent_reads",
        "gapped_reads",
        "reversed",
        "partial",
        "counter",
        "incomplete",
        "wrong_entry",
        "separated",
        "extra_request",
    ],
)
def test_compare_fragments_from_the_same_two_originals(tmp_path, mode):
    expr = "P = U * I / n"
    formula = f"功率公式为 {expr}。"
    entry = "U 是电压"
    legend = "P 是功率，U 是电压，I 是电流。"
    line = "P 是功率，I 是电流。"
    notes = "# 电学\n" + expr + ("\n另有说明。\n" if mode == "separated" else "\n") + line + "\n"
    if mode == "counter":
        notes += "补充说明 U 是电压。\n"
    url, _, doc = _notice(tmp_path, formula + legend)
    with chat_client(tmp_path, url) as client:
        fid = (
            upload(client, url.split("/")[-1], "电学.md", notes.encode())
            .raise_for_status()
            .json()["file_id"]
        )
    split = mode in {"adjacent_reads", "gapped_reads"}
    exact_offsets = split or mode == "incomplete"
    reverse = mode == "reversed"
    follow = "上轮引文出自第几页？请给出原句。"

    def respond(packet):
        if packet["prompt"] == follow:
            if not packet["tool_results"]:
                return call("again", "read_material_page", material_id=doc.material_id, page=2)
            original = dict(passage_id=packet["passages"][-1]["id"], quote=entry)
            return dict(text="草稿中的页码不可靠。", citations=[original])
        step = len(packet["tool_results"])
        if not step:
            return call("source", "read_material_page", material_id=doc.material_id, page=2)
        if step == 1:
            return call(
                "notes",
                "read_file",
                file_id=fid,
                version=1,
                limit=notes.index(line) - int(mode == "gapped_reads")
                if split
                else len(notes) - int(mode == "incomplete"),
            )
        if step == 2 and split:
            return call("tail", "read_file", file_id=fid, version=1, offset=notes.index(line))
        page = packet["passages"][0]["id"]
        refs = [
            dict(passage_id=page, quote=formula),
            dict(
                file_id=fid,
                version=1,
                offset=notes.index(expr) if exact_offsets else 0,
                quote=expr,
            ),
            dict(passage_id=page, quote="I 是电流" if mode == "wrong_entry" else entry),
            dict(
                file_id=fid,
                version=1,
                offset=notes.index(line) if exact_offsets else 0,
                quote=line,
            ),
        ]
        return dict(
            text="公式一致。符号说明遗漏了 U 是电压。讲义其他地方也没有解释 n。未改动文件。",
            citations=refs[::-1] if reverse else refs,
        )

    def verify(packet):
        assert len(packet["claims"]) == 4
        first, second, aside = ([3, 2], [1, 0], [3, 1]) if reverse else ([0, 1], [2, 3], [0, 2])
        return dict(
            answers_question=True,
            partial=mode == "partial",
            answer_basis=[0, 1, 2],
            checks=[
                dict(claim=0, verdict="supported", sources=first),
                dict(claim=1, verdict="supported", sources=second, requires_full_scope=True),
                dict(claim=2, verdict="supported", sources=aside, requires_full_scope=True),
                dict(claim=3, verdict="unrelated", sources=[]),
            ],
        )

    script = NativeResponder(respond, verify=verify)
    question = "核对电学.md 的公式和符号说明，跟讲义比有遗漏吗？给个出处。"
    if mode == "extra_request":
        question += "还请解释单位。"
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("compare", question))
        state = observed(client, run, "completed")
        result = output(client, run)
        assert script.stages == ["decide"] * (4 if split else 3) + ["verify"]
        if mode in {"separate", "adjacent_reads", "reversed"}:
            assert not state.get("reason"), result
            assert expr in result["text"] and entry in result["text"]
            assert "其他地方" not in result["text"]
            (page,) = result["sources"]
            assert page["page"] == 2 and page["quote"] == formula + legend
            expected = [expr, line] if split else [expr + "\n" + line]
            assert [
                (f["file_id"], f["version"], f["offset"], f["quote"])
                for f in result["file_sources"]
            ] == [(fid, 1, notes.index(quote), quote) for quote in expected]
            again = submit(client, url, spec("ask-page", follow))
            assert not observed(client, again, "completed").get("reason")
            answer = output(client, again)
            assert "第2页" in answer["text"] and formula + legend in answer["text"]
            assert answer["sources"][0]["passage_id"] == page["passage_id"]
        else:
            assert state.get("reason") == "partial", result
