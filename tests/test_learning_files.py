"""Study handouts and a user-owned outline through the HTTP worker and its restart path."""

import pytest
from chat_activity_client import chat_client, continue_after_restart
from native_chat import NativeResponder, from_passage
from test_activity_runs import observed, submit
from test_agent_loop import call, output
from test_chat_tool_planning import setup
from test_chat_turn_policy import scripted, search
from test_chat_web_sources import spec
from test_group_execution import rows
from test_learning_delivery import CONCEPT, EXAMPLE, FACT, ILLUSTRATION
from test_tool_effects import choice
from test_workspace_files import base, endpoint, item, seed

from study_route.runtime import effects

FILE = "复习提纲.md"
REQUEST = "只根据讲义解释蒸发，另外举个例子，再把提纲保存为《复习提纲.md》。"
BODY = "# 蒸发\n- 蒸发会吸收热量[1]。"
OLD = "我原来写的内容。"


def request(doc, *, prompt=REQUEST):
    return spec(
        "outline",
        prompt,
        tools=["materials"],
        material_ids=[doc["id"]],
        editions={doc["id"]: doc["version"]},
    )


def write(packet, *, cid="outline", content=BODY, cited=True):
    citations = from_passage(packet)["citations"] if cited else []
    return call(
        cid, "write_file", operation="create", path=FILE, content=content, citations=citations
    )


def final(packet):
    return from_passage(packet) | {"text": "文件已保存。\n" + CONCEPT + "\n" + EXAMPLE}


def verify(packet):
    return dict(
        answers_question=True,
        partial=False,
        answer_basis=[0, 1],
        checks=[dict(claim=0, **FACT), dict(claim=1, **ILLUSTRATION)],
    )


@pytest.mark.parametrize(
    ("prompt", "target"),
    [
        (REQUEST, FILE),
        ("生成一份复习提纲并保存为《复习提纲.md》。", FILE),
        ("请把笔记整理好，存到复习提纲.md 里。", FILE),
        ("Save a revision outline as notes.md", "notes.md"),
        ("把刚刚讲的存成笔记。", None),
        ("解释一下原理，顺便存个提纲吧。", None),
        ("把我不懂的内容存成笔记。", None),
        ("Please save a short recap as takeaways.txt", "takeaways.txt"),
    ],
)
def test_recognize_unfinished_output_does_not_grant_it(prompt, target):
    (requirement,) = effects._requirements(prompt)
    assert requirement["target"] == target
    assert requirement["quote"] in prompt and requirement["operation"] == "create"
    change = effects.Change(area="file", operation="create", target=target or FILE, content="正文")
    assert effects._instruction(prompt, change) is None


@pytest.mark.parametrize(
    "prompt",
    [
        "请不要把分析保存为《结论.md》。",
        "请勿将作业保存到《练习.md》。",
        "无须把结果存成笔记。",
        "怎么把文章保存为《提纲.md》？",
        "翻译这句话：“保存为《作业.md》”。",
        "参考《讲义.md》解释概念，别保存。",
        "Do not save an outline as notes.md",
        "示例是“请把提纲存成笔记”。",
        "他希望把结果保存为《提纲.md》。",
        "我已经把上次的结果保存为《讲义.md》。",
        "上回已保存为《讲义.md》。",
        "他们把重点存成笔记。",
        "My students save this as notes.md",
        "把结果暂时不保存为《提纲.md》。",
    ],
)
def test_read_only_discussion_not_an_output(prompt):
    assert effects._requirements(prompt) == []


@pytest.mark.parametrize("defect", ["missing", "unused", "outside", "changed"])
@pytest.mark.parametrize("strict", [True, False])
def test_outline_needs_sources_before_preview(tmp_path, defect, strict):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    wrong = "蒸发不会吸收热量[1]。" if defect == "changed" else "湿毛巾会让周围升温。"

    def unchecked(packet):
        if defect == "outside":
            return call(
                "unverified",
                "write_file",
                operation="create",
                path=FILE,
                content=wrong,
                citations=[dict(passage_id="not-in-window", quote=wrong)],
            )
        return write(packet, cid="unverified", content=wrong, cited=defect != "missing")

    script = scripted(
        search("蒸发"),
        unchecked,
        write,
        final,
        verify=verify,
    )
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        prompt = REQUEST if strict else REQUEST.removeprefix("只")
        run = submit(c, url, request(doc, prompt=prompt))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"].startswith(BODY)
        assert wrong not in card["preview"]["content"]
        assert not c.get(endpoint(pid)).json()["files"]
        assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(0,)]
        assert script.packets[2]["tool_feedback"][0]["reason"] == "invalid_draft"
        assert wrong not in str(script.requests[2])
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(c, run, "completed")
        (effect,) = result["chat_runtime"]["effects"]
        assert c.get(item(pid, effect["file_id"])).text == card["preview"]["content"]
        assert CONCEPT in output(c, run)["text"] and EXAMPLE in output(c, run)["text"]
        assert script.packets[-1]["claims"] == [CONCEPT, EXAMPLE]
        assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(1,)]


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_save_or_decline_then_resume(tmp_path, action):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    fid = seed(tmp_path, pid, FILE, OLD)
    script = scripted(search("蒸发"), write, final, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        run = submit(c, url, request(doc))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "overwrite"
        assert card["preview"]["content"].startswith(BODY)
        assert c.get(item(pid, fid)).text == OLD
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        continue_after_restart(c, url, run=run)
        response = choice(card, action)
        c.post(run + "/tool-response", json=response).raise_for_status()
        result = observed(c, run, "completed")
        text = output(c, run)["text"]
        assert CONCEPT in text and EXAMPLE in text and "自拟例子" in text
        assert script.packets[-1]["claims"] == [CONCEPT, EXAMPLE]
        assert len(c.get(endpoint(pid)).json()["files"]) == 1
        if action == "approve":
            (effect,) = result["chat_runtime"]["effects"]
            assert effect["file_id"] == fid and effect["version"] == 2
            assert c.get(item(pid, fid, 2)).text == card["preview"]["content"]
            assert CONCEPT in card["preview"]["content"]
            assert text.count("文件已保存") == 1
        else:
            assert not result["chat_runtime"].get("effects")
            assert "取消" in text and "文件已保存" not in text
            assert c.get(item(pid, fid)).text == OLD
        assert all(tool["name"] != "write_file" for tool in script.packets[2]["tools"])
        assert script.packets[2]["delivery"]["operations"][0]["status"] == (
            "applied" if action == "approve" else "declined"
        )
        # Duplicate HTTP delivery after success or rejection is idempotent.
        c.post(run + "/tool-response", json=response).raise_for_status()
    assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [
        (int(action == "approve"),)
    ]
    assert script.stages == ["decide", "decide", "decide", "verify"]


@pytest.mark.parametrize(
    "claim",
    [
        "我已经把提纲保存好了。",
        "好的，文件已保存。",
        "顺便说一下，已保存为《笔记.md》。",
        "另存成功。",
        "Done, the file has been saved.",
    ],
)
def test_an_answer_cannot_claim_an_unrequested_save(tmp_path, claim):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    response = "水从液态变为气态。"
    script = NativeResponder(lambda p: {"text": response + claim, "citations": []})
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("not-asked", "讲讲汽化的意思"))
        observed(c, run, "completed")
        assert output(c, run)["text"] == response
        assert not c.get(endpoint(pid)).json()["files"]


@pytest.mark.parametrize("recover", [True, False])
def test_missing_both_evidence_and_outline_recovers_read_before_write(tmp_path, recover):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    skip = dict(text="已保存。", citations=[])
    script = scripted(skip, *([search("蒸发"), write, final] if recover else [skip]), verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        run = submit(c, url, request(doc))
        page = observed(c, run, "waiting" if recover else "completed")
        assert len(script.packets) >= 2
        assert script.packets[1]["blocked"] == "incomplete"
        assert script.packets[1]["delivery"]["operations"][0]["status"] == "pending"
        assert not c.get(endpoint(pid)).json()["files"]
        if recover:
            card = page["chat_runtime"]["pending"]
            assert card["preview"]["content"].startswith(BODY)
            c.post(run + "/tool-response", json=choice(card)).raise_for_status()
            page = observed(c, run, "completed")
            text = output(c, run)["text"]
            assert CONCEPT in text and EXAMPLE in text and text.count("文件已保存") == 1
            assert len(page["chat_runtime"]["effects"]) == 1
            assert script.stages == ["decide"] * 4 + ["verify"]
        else:
            assert page["reason"] and "已保存" not in output(c, run)["text"]
            assert script.stages == ["decide"] * 2


@pytest.mark.parametrize("restart", [False, True])
def test_reject_new_outline_preserves_explanation_and_does_not_retry(tmp_path, restart):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    script = scripted(search("蒸发"), write, final, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        run = submit(c, url, request(doc))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["operation"] == "create"
        if not restart:
            c.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
            observed(c, run, "completed")
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        if restart:
            continue_after_restart(c, url, run=run)
            c.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(c, run, "completed")
        text = output(c, run)["text"]
        assert "取消" in text and "已保存" not in text and "原件" not in text
        assert CONCEPT in text and EXAMPLE in text
        assert not page["chat_runtime"].get("effects") and not c.get(endpoint(pid)).json()["files"]
        assert script.packets[-1]["delivery"]["operations"][0]["status"] == "declined"
        assert all(t["name"] != "write_file" for t in script.packets[2]["tools"])
        assert rows(tmp_path, "SELECT count(*) FROM workspace_file_commits") == [(0,)]


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_cited_answer_keeps_real_user_decision_even_without_a_parsed_verb(tmp_path, action):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    fid = seed(tmp_path, pid, FILE, OLD)
    prompt = "根据课件讲一下蒸发，举个例子。重点放进《复习提纲.md》里吧。"
    script = scripted(search("蒸发"), write, final, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        run = submit(c, url, request(doc, prompt=prompt))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert not script.packets[0]["delivery"]["operations"]
        assert c.get(item(pid, fid)).text == OLD
        c.post(run + "/tool-response", json=choice(card, action)).raise_for_status()
        page = observed(c, run, "completed")
        text = output(c, run)["text"]
        assert CONCEPT in text and EXAMPLE in text and "自拟例子" in text
        assert script.packets[-1]["claims"] == [CONCEPT, EXAMPLE]
        if action == "approve":
            assert c.get(item(pid, fid, 2)).text == card["preview"]["content"]
            assert text.count("文件已保存") == 1
        else:
            assert c.get(item(pid, fid)).text == OLD and not page["chat_runtime"].get("effects")
            assert "取消" in text and "已保存" not in text
            assert all(t["name"] != "write_file" for t in script.packets[2]["tools"])


def test_approved_receipt_outlives_a_free_form_request(tmp_path):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    prompt = "把今天的复习重点放在《复习提纲.md》里。"
    report = dict(
        text="已保存为《无关.md》。",
        citations=[],
        review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
    )
    script = scripted(write({}, cited=False, content="先整理错题"), report)
    with chat_client(tmp_path, url, script=script) as c:
        run = submit(c, url, spec("approved", prompt))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(c, run, "completed")
        (receipt,) = result["chat_runtime"]["effects"]
        assert c.get(item(pid, receipt["file_id"])).text == "先整理错题"
        assert output(c, run)["text"] == "文件已保存。"
        assert not result.get("reason")


@pytest.mark.parametrize("corrected", [True, False])
def test_model_omits_save_after_search(tmp_path, corrected):
    """A first proposal can be requested once. A second omission still leaves the lesson."""
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    script = scripted(
        search("蒸发"), final, *([write, final] if corrected else [final]), verify=verify
    )
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        run = submit(c, url, request(doc))
        if corrected:
            card = observed(c, run, "waiting")["chat_runtime"]["pending"]
            assert card["preview"]["content"].startswith(BODY)
            c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(c, run, "completed")
        view = output(c, run)
        assert CONCEPT in view["text"] and EXAMPLE in view["text"]
        assert script.packets[2]["missing"] == ["再把提纲保存为《复习提纲.md》"]
        assert script.packets[-1]["claims"] == [CONCEPT, EXAMPLE]
        if corrected:
            assert "文件已保存" in view["text"]
        else:
            assert result["reason"] == "partial"
            assert "没有保存文件" in view["text"] and "文件已保存" not in view["text"]
        assert len(c.get(endpoint(pid)).json()["files"]) == int(corrected)
    assert script.stages.count("decide") == 3 + int(corrected)


def test_no_suggestion_to_retry_a_write_without_proof_of_no_attempt():
    from study_route.agent.completion import unattempted_save

    (req,) = effects._requirements(REQUEST)
    goal = dict(
        original=REQUEST,
        current=REQUEST,
        declined={},
        effects=[],
        required_effects=[req | dict(candidates=[])],
    )
    assert unattempted_save(goal, ()) is None
    assert unattempted_save(goal | dict(write_attempted=True), ()) is None
    untouched = goal | dict(write_attempted=False)
    assert unattempted_save(untouched, ()) == req["quote"]
    for blocked in (dict(declined=None), dict(needs_input=True), dict(original_allowed=False)):
        assert unattempted_save(untouched | blocked, ()) is None


@pytest.mark.parametrize(
    "text",
    [
        "如果你已经保存了文件，可以用编辑器打开。",
        "“我已经保存好了”是一个完成时的例句。",
        "已经保存的文件可以继续编辑。",
        "A file can be saved by pressing Ctrl+S.",
        "例如，“好的，文件已保存”表示动作已经结束。",
        "如果已经保存，下一步就可以关闭窗口。",
        "When I say ‘Yes, I saved the file’, the action is in the past.",
    ],
)
def test_teaching_about_saving_is_not_a_receipt(text):
    from study_route.activities.chat_turn import _content_only

    answer = dict(kind="answer", text=text)
    assert _content_only(answer, None) == answer


@pytest.mark.parametrize(
    "text",
    [
        "燃烧是化学反应，记录已保存。",
        "文件已保存，燃烧是化学反应。",
        "燃烧是化学反应；**已生成文件《化学.md》**。",
    ],
)
def test_status_is_separate_from_a_neighbouring_teaching_clause(text):
    from study_route.activities.chat_turn import _content_only

    reply = _content_only(dict(kind="answer", text=text), None)
    assert reply["text"] == "燃烧是化学反应。"


def test_source_bound_outline_needs_more_than_a_footer():
    from study_route.activities.chat_support import file_claim_issues

    def issues(body):
        return file_claim_issues(body, {0: "material"}, [CONCEPT], require_material=True)

    assert not issues(BODY) and not issues(CONCEPT)
    for invalid in ("# 无正文", "- [1]", "不确定。", "蒸发不会吸收热量[1]。", "蒸发需 210 秒[1]。"):
        assert issues(invalid)
    # A concise reformulation with a marker stays eligible.
    assert not issues("蒸发是吸热过程[1]。")


def test_mixed_outline_must_use_a_requested_material_in_the_body():
    from study_route.activities.chat_support import file_claim_issues

    other = "湿毛巾会逐渐变干。"

    def check(body):
        return file_claim_issues(
            body, {0: "material", 1: "page"}, [CONCEPT, other], require_material=True
        )

    assert check("湿毛巾会逐渐变干[2]。")
    assert not check(BODY + "\n- 湿毛巾会逐渐变干[2]。")
    # An explicit, unambiguous attribution is meaningful without a number.
    assert not check("课堂笔记\n教材指出液体汽化时会吸热。网页正文指出毛巾会变干。")
    assert check("课堂笔记\n湿毛巾使周围变热。网页正文指出毛巾会变干。")
    assert check("课堂笔记\n网页正文指出毛巾会变干。")


@pytest.mark.parametrize(
    "heading",
    ["## 1. 热量变化", "重点\n====", "- **热量变化**", "### 1.2. 热量变化"],
)
def test_outline_structure_needs_no_citations_of_its_own(heading):
    from study_route.activities.chat_support import file_claim_issues

    body = f"# 复习提纲\n{heading}\n  - 蒸发是吸热过程[1]。"
    assert not file_claim_issues(body, {0: "material"}, [CONCEPT], require_material=True)


@pytest.mark.parametrize(
    "body",
    [
        "# 整理结果[1]",
        "重点[1]\n====",
        "## 1. 重点[1]\n- [1]",
        "## 1. 温度达到 81 度[1]\n- 蒸发吸热[1]。",
        "## 1. 蒸发不会吸热[1]\n- 蒸发吸热[1]。",
        "- **必须加热到 81 度**\n  - 蒸发吸热[1]。",
        "## 1. 重点\n- **蒸发不会吸热**",
        "## 1. 重点\n- **蒸发需要 210 秒[1]。**",
    ],
)
def test_outline_structure_cannot_prove_a_body_or_hide_a_claim(body):
    from study_route.activities.chat_support import file_claim_issues

    assert file_claim_issues(body, {0: "material"}, [CONCEPT], require_material=True)


def test_numbered_outline_can_be_previewed_and_approved_without_changing_its_bytes(tmp_path):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    body = "# 复习提纲\n\n## 1. 重点\n\n- **热量**\n  - 蒸发是吸热过程[1]。\n"

    def outline(packet):
        return write(packet, content=body)

    script = scripted(search("蒸发"), outline, final, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        run = submit(c, url, request(doc))
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"].startswith(body)
        assert not c.get(endpoint(pid)).json()["files"]
        c.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(c, run, "completed")
        (effect,) = result["chat_runtime"]["effects"]
        assert c.get(item(pid, effect["file_id"])).text == card["preview"]["content"]
        assert script.stages == ["decide", "decide", "decide", "verify"]


@pytest.mark.parametrize("bad_ref", ["identity", "quote"])
def test_omitted_write_is_not_prompted_from_invalid_evidence(tmp_path, bad_ref):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)

    def wrong(packet):
        reply = final(packet)
        ref = reply["citations"][0]
        if bad_ref == "identity":
            ref["passage_id"] = "not-in-window"
        else:
            ref["quote"] = "蒸发会释放热量。"
        return reply

    script = scripted(search("蒸发"), wrong, wrong, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        run = submit(c, url, request(doc))
        result = observed(c, run, "completed")
        assert result.get("reason") and "文件已保存" not in output(c, run)["text"]
        assert not c.get(endpoint(pid)).json()["files"]
        assert script.stages == ["decide", "decide"]


def test_complete_sections_before_requesting_permission(tmp_path):
    """The response cannot fill a missing section of the approved file."""
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    prompt = "根据讲义给我讲解并举例。把这两项按小标题保存为《复习提纲.md》。"
    first = "# 复习\n\n## 现象\n\n蒸发是吸热过程[1]。\n"
    both = first + "\n## 吸热\n\n蒸发会吸收热量[1]。\n"

    def short(packet):
        return write(packet, cid="short", content=first)

    def corrected(packet):
        return write(packet, cid="whole", content=both)

    script = scripted(search("蒸发"), short, corrected, final, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as api:
        run = submit(api, url, request(doc, prompt=prompt))
        card = observed(api, run, "waiting")["chat_runtime"]["pending"]
        assert card["preview"]["content"].startswith(both)
        assert not api.get(endpoint(pid)).json()["files"]
        operations = script.packets[0]["delivery"]["operations"]
        assert [o["min_sections"] for o in operations] == [2]
        assert script.packets[2]["tool_feedback"][0]["issues"] == [
            {"reason": "incomplete_outline", "claim": 2}
        ]
        api.post(run + "/tool-response", json=choice(card)).raise_for_status()
        result = observed(api, run, "completed")
        (effect,) = result["chat_runtime"]["effects"]
        assert api.get(item(pid, effect["file_id"])).text == card["preview"]["content"]
        assert script.stages == ["decide"] * 4 + ["verify"]


@pytest.mark.parametrize(
    ("instruction", "want"),
    [
        ("请把两节课的内容分为四个小节保存为《速记.md》。", 4),
        ("把这五点分别按小标题存到《速记.md》。", 5),
        ("把路线用 6 个小标题存成《速记.md》。", 6),
        ("Save a guide in three sections as lessons.md", 3),
        ("第3节课用什么标题？请把结果保存为《随记.md》。", None),
        ("把这四点合并成一段存入《随记.md》。", None),
        ("下午两点再说。请把笔记保存为《4个小标题.md》。", None),
        ("请把这3项按小标题分别存为《一.md》和《二.md》。", None),
        ("把教材分成3到5小节保存为《随记.md》。", None),
        ("把教材按4个小节以内保存为《随记.md》。", None),
        ("把周计划最多分成 4 个小节保存为《周计划.md》。", None),
        ("把讲解尽量分成两小节存成《复习.md》。", None),
        ("把课堂总结不用分成五节保存为《总结.md》。", None),
        ("把课堂总结不按五个小标题存为《总结.md》。", None),
        ("把这三点用列表写成纯文本存成《总结.md》。", None),
        ("把现在的笔记最多用三个小标题保存为《资料.md》。", None),
        ("把上课讲的按小标题存成《笔记.md》。", None),
        ("Please save a selection from three sections as notes.md", None),
    ],
)
def test_minimum_is_bound_to_one_output(instruction, want):
    from study_route.agent.learning import section_minimum

    assert section_minimum(instruction) == want


@pytest.mark.parametrize(
    ("body", "count"),
    [
        ("# 标题\n\n## 甲\n\n结论[1]。\n\n## 乙\n\n- 练习[2]。\n- 跟进[2]。\n", 2),
        ("# 标题\n\n下面是我整理的内容。\n\n## 实验\n\n结果[1]。\n\n## 反思\n\n不足[2]。", 2),
        ("## 甲\n\n### 现象\n\n温度上升[1]。\n\n### 解释\n\n吸热[2]。\n\n## 乙\n\n结论[3]。", 2),
        ("## 有正文\n\n资料[1]。\n\n## 只有标题\n\n## 标记\n\n[1]\n", 1),
        ("# 甲\n\n一个要点[1]。\n\n# 乙\n\n另一个要点[1]。", 2),
        ("~~~md\n## 第一个\n内容\n## 第二个\n内容\n~~~\n", 0),
        ("- **机制**\n  - 事实[1]。\n- **后果**\n  - 结果[2]。", 2),
        ("- **甲**\n  - [1]\n- **乙**\n  - 结果[2]。", 1),
        ("- **只是加粗**\n- **另一个标签**", 0),
        ("##\n\n正文[1]。\n\n## [1]\n\n正文[2]。", 0),
        ("# 速记\n\n## 甲\n\n> ## 填充的标题\n>\n> 原句[1]。\n\n## 乙\n\n最后一句[2]。", 2),
    ],
)
def test_sections_count_visible_siblings_not_heading_lines(body, count):
    from study_route.activities.chat_support import section_count

    assert section_count(body) == count


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Save my notes in two sections as point.md.", "point.md"),
        ("请把这四项分别按小节保存为《实验.md》。", "实验.md"),
    ],
)
def test_format_does_not_grant_writes(text, name):
    from study_route.agent.learning import section_minimum

    assert section_minimum(text, name) in (2, 4)
    assert section_minimum(text, "另一个.md") is None
    change = effects.Change(area="file", operation="create", target=name, content="没有授权的内容")
    assert effects._instruction(text, change) is None
    for prefix in ("别", "不要", "他让我", "Don't ", "张三说"):
        assert section_minimum(prefix + text, name) is None


def test_unsupported_file_shape_does_not_hide_content_or_claim_success(tmp_path):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    prompt = "根据讲义讲解并自拟例子。把笔记分成 2 小节存成《复习提纲.md》。"
    first = "# 复习\n\n## 吸热\n\n蒸发会吸收热量[1]。"

    def short(packet):
        return write(packet, cid="short", content=first)

    script = scripted(search("蒸发"), short, final, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as api:
        run = submit(api, url, request(doc, prompt=prompt))
        result = observed(api, run, "completed")
        assert result.get("reason")
        reply = output(api, run)["text"]
        assert "文件已保存" not in reply and CONCEPT in reply
        assert "草稿" in reply and "未保存" in reply
        assert not api.get(endpoint(pid)).json()["files"]
        assert not rows(tmp_path, "SELECT 1 FROM runtime_effects")


@pytest.mark.parametrize(
    "report_text", ["已另存为《猜测的副本.md》。", "好的，已另存为《猜测的副本.md》。", None]
)
@pytest.mark.parametrize("grounded", [False, True])
def test_save_as_names_only_the_approved_copy_after_restart(tmp_path, grounded, report_text):
    pid, doc, _ = setup(tmp_path, CONCEPT if grounded else None)
    url = base(pid)
    fid = seed(tmp_path, pid, FILE, OLD)
    prompt = "把今天的复习重点放在《复习提纲.md》里。保存后告诉我实际文件名。"
    advice = "复习时先回忆思路。"
    if grounded:

        def teach(packet):
            prose = CONCEPT + "\n" + EXAMPLE
            if report_text:
                prose = report_text + "\n" + prose
            return from_passage(packet) | {"text": prose}

        script = scripted(search("蒸发"), write, teach, verify=verify)
        message = request(doc)
    else:
        report = dict(
            text=report_text or advice,
            citations=[],
            review=dict(items=[dict(quote=prompt, status="done")], missing=[]),
        )
        script = scripted(write({}, cited=False, content="先整理错题"), report)
        message = spec("copy", prompt)
    selection = [doc["id"]] if grounded else []
    with chat_client(tmp_path, url, selection, script=script) as c:
        run = submit(c, url, message)
        card = observed(c, run, "waiting")["chat_runtime"]["pending"]
        target = card["preview"]["save_as"]
        assert target and target != FILE
    with chat_client(tmp_path, url, selection, script=script) as c:
        continue_after_restart(c, url, run=run)
        c.post(run + "/tool-response", json=choice(card, "save_as")).raise_for_status()
        result = observed(c, run, "completed")
        (effect,) = result["chat_runtime"]["effects"]
        assert effect["target"] == target and effect["file_id"] != fid
        assert c.get(item(pid, fid)).text == OLD
        assert c.get(item(pid, effect["file_id"], 1)).text == card["preview"]["content"]
        assert len(c.get(endpoint(pid)).json()["files"]) == 2
        text = output(c, run)["text"]
        assert text.count(target) == 1 and "另存" in text and "猜测" not in text
        if not report_text and not grounded:
            assert advice in text
        if grounded:
            assert CONCEPT in text and EXAMPLE in text and "自拟例子" in text
            assert script.packets[-1]["claims"] == [CONCEPT, EXAMPLE]


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("teach", [False, True])
def test_refusal_settles_only_the_write_with_or_without_declared_steps(tmp_path, registered, teach):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    choices = []
    if registered:
        items = [
            dict(quote="只根据讲义解释蒸发，另外举个例子", kind="answer", check="讲解和举例"),
            dict(quote="再把提纲保存为《复习提纲.md》", kind="effect", check="create"),
        ]
        choices.append(call("declare", "declare_goal", items=items))
    reply = final if teach else lambda packet: from_passage(packet) | {"text": "文件已保存。"}
    script = scripted(*choices, search("蒸发"), write, reply, verify=verify)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as client:
        run = submit(client, url, request(doc))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        response = output(client, run)
        text = response["text"]
        assert "取消" in text and "已保存" not in text, text
        assert (
            not page["chat_runtime"].get("effects")
            and not client.get(endpoint(pid)).json()["files"]
        )
        after = script.packets[len(choices) + 2]
        assert after["delivery"]["operations"][0]["status"] == "declined"
        assert all(t["name"] != "write_file" for t in after["tools"])
        if teach:
            assert CONCEPT in text and EXAMPLE in text and response["sources"]
            # Registering the same request must not downgrade a fully reviewed answer.
            assert page.get("reason") is None
            assert script.packets[-1]["claims"] == [CONCEPT, EXAMPLE]
        else:
            assert page["reason"] == "partial" and not response["sources"]
            assert "讲解" in text or "答复" in text, text
            assert "verify" not in script.stages


@pytest.mark.parametrize("also_teach", [False, True])
def test_plain_refusal_only_settles_a_standalone_file_request(tmp_path, also_teach):
    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    prompt = ("用自己的话解释力矩，" if also_teach else "") + "把提纲保存为《复习提纲.md》。"
    script = scripted(
        write({}, cited=False, content="# 力矩"), dict(text="已经保存。", citations=[])
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("notes", prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        assert "取消" in text and "已保存" not in text
        assert not client.get(endpoint(pid)).json()["files"]
        assert all(t["name"] != "write_file" for t in script.packets[1]["tools"])
        if also_teach:
            assert page["reason"] == "partial" and "答复" in text
        else:
            assert page.get("reason") is None and "答复" not in text


def test_rejected_save_still_reports_cancellation_when_answer_fails_review(tmp_path):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    script = scripted(search("蒸发"), write, dict(text="三分钟后水消失了。", citations=[]))
    with chat_client(tmp_path, url, [doc["id"]], script=script) as client:
        run = submit(client, url, request(doc))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        assert "取消" in text and "三分钟" not in text and "已保存" not in text, text
        assert page["reason"] and not client.get(endpoint(pid)).json()["files"]


@pytest.mark.parametrize("operation", ["create", "append"])
@pytest.mark.parametrize("basis", ["plain", "cited", "implicit"])
def test_stale_write_after_refusal_never_becomes_an_action(tmp_path, operation, basis):
    from test_group_execution import plan

    grounded = basis != "plain"
    pid, doc, _ = setup(tmp_path, CONCEPT if grounded else None)
    url = base(pid)
    original = seed(tmp_path, pid, FILE, OLD)
    retry = call(
        "stale",
        "write_file",
        operation=operation,
        path="副本.md" if operation == "create" else FILE,
        content="早已拒绝的内容",
    )
    if grounded:
        script = scripted(search("蒸发"), write, retry)
        target = request(
            doc,
            prompt="按讲义解释蒸发。重点放进《复习提纲.md》里吧。"
            if basis == "implicit"
            else REQUEST,
        )
    else:
        script = scripted(write({}, cited=False, content="讨论提纲"), retry)
        target = spec("stale", "解释一下递归，把提纲保存为《复习提纲.md》。")
    with chat_client(tmp_path, url, [doc["id"]] if grounded else [], script=script) as client:
        run = submit(client, url, target)
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        assert page["reason"] == "partial" and "取消" in text and "答复" in text
        assert "已保存" not in text and not page["chat_runtime"].get("effects")
        assert script.stages == ["decide"] * (3 if grounded else 2)
        if basis == "implicit":
            assert not script.packets[0]["delivery"]["operations"]
        assert all(t["name"] != "write_file" for t in script.packets[-1]["tools"])
        (item_record,) = plan(tmp_path, len(script.stages) - 1)["items"]
        assert item_record["state"] == "blocked" and item_record["tool"] == "write_file"
        assert "arguments" not in item_record and "slot" not in item_record
        assert rows(tmp_path, "SELECT count(*) FROM runtime_calls WHERE step LIKE 'write.%'") == [
            (1,)
        ]
        assert len(client.get(endpoint(pid)).json()["files"]) == 1
        assert client.get(item(pid, original)).text == OLD


@pytest.mark.parametrize("case", ["repeat", "takeover", "unrelated", "original_changed"])
def test_a_canceled_file_cannot_close_other_hidden_tools(tmp_path, monkeypatch, case):
    from test_chat_support import _take_over
    from test_group_execution import batch, plan
    from test_workspace_writes import PowerLoss, manual_worker

    from study_route.runtime import gateway

    pid, _, _ = setup(tmp_path, None)
    original = seed(tmp_path, pid, FILE, OLD)
    prompt = "用自己的话讲讲惯性，再把提纲保存为《复习提纲.md》。"
    stale = call("late", "write_file", operation="append", path=FILE, content="附加的字句")
    second = (
        call("outside", "search_web_summaries", query="没有允许的外部检索")
        if case == "unrelated"
        else call("late2", "write_file", operation="create", path="副本.md", content="另一份")
    )
    script = scripted(write({}, cited=False, content="惯性"), batch(stale, second))
    with manual_worker(tmp_path, pid, script, monkeypatch) as (client, service):
        run = submit(client, base(pid), spec("late", prompt))
        owner = service.claim()
        assert service.finish(owner, service.execute(owner))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        owner = service.claim()
        if case == "takeover":
            bind = gateway.Execution.bind_item

            def interrupt(self, step, ordinal, child, **kw):
                bind(self, step, ordinal, child, **kw)
                if step == "plan.1" and ordinal == 1:
                    raise PowerLoss

            with monkeypatch.context() as patch:
                patch.setattr(gateway.Execution, "bind_item", interrupt)
                with pytest.raises(PowerLoss):
                    service.execute(owner)
            owner = _take_over(service, owner)
        result = service.execute(owner)
        if case == "original_changed":
            seed(tmp_path, pid, FILE, "用户新内容", file_id=original, version=2)
        assert service.finish(owner, result)
        if case == "original_changed":
            assert observed(client, run, "failed")["reason"] == "scope_changed"
        elif case == "unrelated":
            assert observed(client, run, "failed")["reason"] == "model_output_invalid"
        else:
            assert observed(client, run, "completed")["reason"] == "partial"
            text = output(client, run)["text"]
            assert "取消" in text and "答复" in text
        assert script.stages == ["decide", "decide"]
        entries = plan(tmp_path, 1)["items"]
        assert len(entries) == 2
        assert all(
            e["state"] == "blocked" and "arguments" not in e and "slot" not in e for e in entries
        )
        assert rows(tmp_path, "SELECT count(*) FROM runtime_calls WHERE step LIKE 'write.%'") == [
            (1,)
        ]
        assert not rows(tmp_path, "SELECT step FROM runtime_calls WHERE step LIKE 'external.%'")
        assert len(client.get(endpoint(pid)).json()["files"]) == 1
        version, expected = (2, "用户新内容") if case == "original_changed" else (1, OLD)
        assert client.get(item(pid, original, version)).raise_for_status().text == expected


def test_unclear_save_clause_cannot_hide_missing_lecture_on_refusal(tmp_path):
    pid, doc, _ = setup(tmp_path, CONCEPT)
    script = scripted(
        search("蒸发"), write, lambda packet: from_passage(packet) | {"text": "文件已保存。"}
    )
    with chat_client(tmp_path, base(pid), [doc["id"]], script=script) as client:
        prompt = "按资料解释蒸发。重点放进《复习提纲.md》里吧。"
        run = submit(client, base(pid), request(doc, prompt=prompt))
        card = observed(client, run, "waiting")["chat_runtime"]["pending"]
        assert not script.packets[0]["delivery"]["operations"]
        client.post(run + "/tool-response", json=choice(card, "reject")).raise_for_status()
        page = observed(client, run, "completed")
        text = output(client, run)["text"]
        assert "取消" in text and "已保存" not in text
        assert page["reason"] == "partial" and "答复" in text
        assert not page["chat_runtime"].get("effects")
        assert not client.get(endpoint(pid)).json()["files"]
