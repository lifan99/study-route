"""One learning request, from its grant through the visible answer."""

from contextlib import closing

import pytest
from chat_activity_client import chat_client
from fastapi.testclient import TestClient
from library_fixture import put_selection
from native_chat import NativeScript
from pydantic import ValidationError
from test_activity_runs import observed, submit
from test_agent_loop import answer, call
from test_chat_context import register
from test_chat_web_sources import spec
from test_library_revocation import setup_library
from test_runtime_kernel import BASE, project
from test_task_api import command, listing
from test_tool_waits import ask
from test_turn_gateway_http import isolated_app
from test_workspace_files import base

from study_route.activities import chat_context, jobs, runtime_bridge
from study_route.db import connect
from study_route.runtime import ledger
from study_route.runtime.contracts import Submission


@pytest.mark.parametrize(
    ("prompt", "strict"),
    [
        ("解释一下这个概念", False),
        ("先讲直觉，可以参考讲义。", False),
        ("不要只按课件讲，举个别的例子。", False),
        ("读一读“只根据讲义”这几个字", False),
        ("只根据讲义解释", True),
        ("这一问请只按我选的资料回答。", True),
        ("答案仅以教材为准", True),
        ("Use only the selected course notes, please.", True),
    ],
)
def test_source_choice(prompt, strict):
    from study_route.agent.learning import materials_only

    assert materials_only(prompt) is strict
    assert materials_only(prompt, selected=True)


def test_selection_identity():
    common = dict(capability="chat", prompt="讲讲边际成本", submission_id="one")
    default = Submission(**common)
    assert "materials_only" not in ledger.selection(default)
    assert ledger.selection(Submission(**common, materials_only=False)) == ledger.selection(default)
    chosen = Submission(**common, materials_only=True)
    assert ledger.selection(chosen) != ledger.selection(default)
    request = jobs.Request(**spec("one", "讲讲边际成本", materials_only=True))
    assert runtime_bridge.from_legacy(request).materials_only
    with pytest.raises(ValidationError):
        jobs.Request(**(request.model_dump() | {"activity": "book"}))
    with pytest.raises(ValidationError):
        Submission(**(common | {"capability": "book"}), materials_only=True)
    with pytest.raises(ValidationError):
        Submission(**common, materials_only="false")


def test_only_explicit_followup_inherits_scope(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as client:
        pid = project(client)
    with closing(connect(tmp_path)) as db, db:
        register(db, pid, "parent", session_id="course", materials_only=True)
        db.execute(
            """UPDATE activity_runs SET state='completed',output='{"kind":"insufficient_evidence","sources":[]}' WHERE id='parent'"""
        )
        register(db, pid, "more", session_id="course", parent_run_id="parent", memory=False)
        register(db, pid, "new", session_id="course")
        for tid in ("parent", "more"):
            ctx = chat_context.load(db, pid, tid)
            assert ctx["materials_only"] and ctx["source_required"]
            assert not ctx["memories"] and "web" not in ctx
        new = chat_context.load(db, pid, "new")
        assert not new.get("materials_only") and not new["source_required"]


def test_regrant_changes_access_but_keeps_learning_request(tmp_path):
    pid, _, _ = setup_library(tmp_path)
    url = base(pid)
    script = NativeScript([call("ask", "ask_user", **ask()["arguments"]), answer("无依据的猜测")])
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("scope", "讲解这里的定义", materials_only=True))
        observed(client, run, "waiting")
        (task,) = listing(client, url)
        command(client, url, task, "pause").raise_for_status()
        put_selection(
            client,
            url + "/chat-library-selection/private-chat",
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()
        (paused,) = listing(client, url)
        result = (
            command(
                client,
                url,
                paused,
                "resume",
                selection={"mode": "none", "digest": paused["scope_digest"]},
                recipient_revision=paused["recipient_revision"],
            )
            .raise_for_status()
            .json()
        )
        successor = result["current_turn_id"]
        assert successor != run.split("/")[-1]
        with closing(connect(tmp_path)) as db:
            ctx = chat_context.load(db, pid, successor)
            assert ctx["materials_only"] and ctx["source_required"]
            assert not ctx["editions"] and "web" not in ctx


def teach(root, prompt, script, *, text="电阻不变时，通过导体的电流与电压成正比。", **fields):
    from test_chat_tool_planning import setup
    from test_chat_tool_planning import submit as turn
    from test_runtime_kernel import observed as read_turn

    pid, doc, _ = setup(root, text)
    with chat_client(root, base(pid), [doc["id"]] if doc else [], script=script) as client:
        _, url = turn(client, pid, doc, prompt=prompt, **fields)
        return read_turn(client, url, "completed")


def test_direct_teaching(tmp_path):
    from test_chat_turn_policy import scripted

    reply = "可以把电流理解为单位时间内通过一个截面的电荷量。"
    script = scripted({"text": reply, "citations": []})
    view = teach(tmp_path, "电流到底是什么意思？讲直觉就行。", script)
    assert view["text"] == reply and view["sources"] == []
    assert script.stages == ["decide"]
    assert script.packets[0]["delivery"]["basis"] == "auto"
    # A short teaching turn should have less policy than the old all-purpose brief.
    assert len(script.requests[0]["messages"][0]["content"]) < 1800


@pytest.mark.parametrize(
    "prompt,options,basis",
    [
        ("只按讲义说说这两个量有什么关系", {}, "materials_only"),
        ("这两个量有什么关系？", {"materials_only": True}, "materials_only"),
        ("根据讲义解释电压的作用", {}, "materials"),
    ],
)
def test_materials_only_cannot_invent(tmp_path, prompt, options, basis):
    from native_chat import NativeResponder

    invented = "两者一定成反比。"
    script = NativeResponder(lambda _: {"text": invented, "citations": []})
    view = teach(tmp_path, prompt, script, **options)
    assert invented not in view["text"] and not view["sources"]
    assert script.stages == ["decide", "decide"]
    assert all(packet["delivery"]["basis"] == basis for packet in script.packets)
    assert all(packet["source_required"] for packet in script.packets)
    if basis == "materials_only":
        for packet in script.packets:
            assert not packet["public_web"]
            names = {tool["name"] for tool in packet["tools"]}
            assert not names.intersection({"search_web_summaries", "web_fetch", "read_memory"})
    assert script.packets[1]["blocked"] == "incomplete"
    # An owner change between the decisions must recover the same pending
    # omission. Only a real second send may spend its correction budget.
    with closing(connect(tmp_path)) as db:
        assert [
            tuple(row)
            for row in db.execute(
                """SELECT step,json_extract(checkpoint,'$.correction.reason'),
                          json_extract(checkpoint,'$.correction.missing[0]')
                   FROM runtime_calls WHERE step LIKE 'plan.%' ORDER BY step"""
            )
        ] == [("plan.0", "incomplete", prompt), ("plan.1", None, None)]


@pytest.mark.parametrize("with_materials", [False, True])
def test_no_evidence_reply_does_not_skip_an_available_first_read(tmp_path, with_materials):
    from native_chat import from_passage
    from test_chat_turn_policy import scripted, search

    text = "铁轨之间留有小缝，给受热膨胀留出空间。"
    stop = answer({"kind": "insufficient"})
    script = (
        scripted(stop, search("铁轨"), from_passage)
        if with_materials
        else scripted(stop, stop, stop)
    )
    view = teach(
        tmp_path, "请按课件解释铁轨为什么留缝。", script, text=text if with_materials else None
    )
    if with_materials:
        assert text in view["text"] and view["sources"]
        assert script.stages == ["decide"] * 3 + ["verify"]
        assert script.packets[1]["blocked"] == "incomplete"
    else:
        assert text not in view["text"] and not view["sources"]
        assert script.stages == ["decide"]
        assert "资料库" in view["text"] and view["reason"] == "missing_evidence"


def test_delivery_view_supports_recovery_and_review(tmp_path):
    from native_chat import from_passage
    from test_chat_turn_policy import scripted, search

    prompt = "只依据所选课件，讲讲电流与电压的关系。"
    script = scripted({"text": "随便猜的。", "citations": []}, search("电流"), from_passage)
    view = teach(tmp_path, prompt, script)
    assert "随便猜" not in view["text"]
    assert view["sources"][0]["quote"] in view["text"]
    assert script.stages == ["decide", "decide", "decide", "verify"]
    for packet in script.packets:
        assert packet["current"] == prompt and packet["delivery"]["basis"] == "materials_only"
    assert script.packets[1]["missing"] == [prompt]


def test_delivery_view_separates_operation_from_result():
    from study_route.agent import completion
    from study_route.tools.catalog import ToolFact

    clause = "保存为《我的提纲.md》"
    goal = dict(
        original="保存为《旧提纲.md》",
        current=clause,
        revision=2,
        required_effects=[dict(quote=clause, area="file", operation="create", candidates=[])],
        effects=[],
        items=[],
    )
    pending = completion.operation_states(goal, ())
    assert pending == [
        dict(area="file", operation="create", status="pending", span=[0, len(clause)])
    ]
    goal["declined"] = {"refusal": [0]}
    rejected = ToolFact("effect", "rejected", ("declined:refusal",), {}, False)
    assert completion.operation_states(goal, (rejected,))[0]["status"] == "declined"
    assert completion.operation_states(goal, ())[0]["status"] == "unverified"
    goal["declined"] = {}
    goal["required_effects"][0]["candidates"] = ["id"]
    shape = dict(area="file", operation="create", target="我的提纲.md", version=1)
    goal["effects"] = [dict(shape, effect_id="id", revision=2)]
    applied = ToolFact("effect", "applied", ("effect:id",), shape, True)
    assert completion.operation_states(goal, (applied,))[0]["status"] == "applied"


def test_amend_can_tighten_basis_while_waiting(tmp_path):
    from native_chat import NativeResponder
    from test_agent_loop import output
    from test_chat_tool_planning import setup

    pid, _, _ = setup(tmp_path, None)
    url = base(pid)
    prompt = "讲讲摩擦力"
    new = "改成只按课件中的定义解释。"
    script = NativeResponder(
        lambda p: (
            call("ask", "ask_user", **ask()["arguments"])
            if p["revision"] == 1
            else {"text": "根据课件猜一个数。", "citations": []}
        ),
    )
    with chat_client(tmp_path, url, script=script) as client:
        run = submit(client, url, spec("amend", prompt))
        observed(client, run, "waiting")
        (task,) = listing(client, url)
        command(client, url, task, "amend", text=new).raise_for_status()
        observed(client, run, "completed")
        assert "猜一个数" not in output(client, run)["text"]
        detail = client.get(url + "/activities/" + run.split("/")[-1]).raise_for_status().json()
        assert detail["materials_only"] is True
    assert script.packets[-1]["delivery"]["basis"] == "materials_only"
    assert script.packets[-1]["current"] == new
    assert script.packets[-1]["original"] == prompt
    assert not script.packets[-1]["memories"]


@pytest.mark.parametrize(
    ("claim", "allowed"),
    [
        ("讲义里明确指出，欧姆定律适用于一切导体。", False),
        ("根据讲义，任何物质的电阻都不随温度变化。", False),
        ("我已查阅了这门课的资料，电阻随温度保持恒定。", False),
        ("暂时没有能查阅的资料。", True),
        ("教材没有提到导体的温度。", False),
        ("这份课件中未写明电阻的单位。", False),
        ("我在讲义里没有找到相应的公式。", False),
        ("The notes do not mention copper.", False),
        ("假如教材中没讲清楚，可以用水管打个比方。", True),
        ("如果原文没有给出条件，你可以把问题标起来。", True),
        ("目前没有找到合适的讲义。", True),
        ("我还没有把这道题写进讲义。", True),
        ("请先核对教材里的符号，再代入公式。", True),
        ("你可以查阅这门课的讲义。", True),
        ("可以把电流的定义整理到你的讲义里。", True),
    ],
)
def test_direct_teaching_cannot_certify_unread_material(tmp_path, claim, allowed):
    from test_chat_turn_policy import scripted

    script = scripted({"text": claim, "citations": []})
    view = teach(tmp_path, "如何理解欧姆定律？", script)
    assert (claim in view["text"]) is allowed
    assert not view["sources"] and script.stages == ["decide"]


CONCEPT = "蒸发会吸收热量。"
EXAMPLE = "假设晾在风里的湿毛巾正在变干，它会从周围吸热。"
EXPLAIN = "换句话说，水变成蒸气的过程中需要获得能量。"
REQUEST = "只按课件解释蒸发，另外请你自拟一个例子。"


def explain_with(root, claims, checks, *, prompt=REQUEST, article=CONCEPT, query="蒸发"):
    from native_chat import from_passage
    from test_chat_turn_policy import scripted, search

    def proposal(packet):
        return from_passage(packet) | {"text": "\n".join(claims)}

    def verify(packet):
        assert packet["claims"] == claims
        return dict(
            answers_question=True,
            partial=False,
            answer_basis=[i for i, c in enumerate(checks) if c["verdict"] == "supported"],
            checks=[dict(claim=i, **item) for i, item in enumerate(checks)],
        )

    script = scripted(search(query), proposal, verify=verify)
    view = teach(root, prompt, script, text=article)
    return view, script


FACT = dict(verdict="supported", sources=[0])
ILLUSTRATION = dict(verdict="supported", role="example", premises=[0], sources=[])
EXPLANATION = dict(verdict="supported", role="explanation", premises=[0], sources=[])


def test_example_needs_visible_premise(tmp_path):
    view, script = explain_with(
        tmp_path,
        [CONCEPT, EXPLAIN, EXAMPLE],
        [FACT, EXPLANATION, ILLUSTRATION | dict(premises=[1])],
    )
    assert CONCEPT in view["text"] and EXPLAIN in view["text"] and EXAMPLE in view["text"]
    assert "自拟例子" in view["text"] and view.get("reason") != "partial"
    assert [c["quote"] for c in view["sources"]] == [CONCEPT]
    assert script.stages == ["decide", "decide", "verify"]
    assert all(p["delivery"]["examples"] == "requested" for p in script.packets)
    assert "premises" in script.requests[-1]["messages"][0]["content"]


def test_example_then_explanation_can_rest_on_a_later_fact(tmp_path):
    view, script = explain_with(
        tmp_path,
        [EXAMPLE, EXPLAIN, CONCEPT],
        [ILLUSTRATION | dict(premises=[1]), EXPLANATION | dict(premises=[2]), FACT],
        prompt="先自拟一个例子，再解释蒸发，最后给出依据。事实只按课件回答。",
    )
    assert view["text"].splitlines() == [f"【自拟例子】{EXAMPLE}", f"【讲解】{EXPLAIN}", CONCEPT]
    assert view.get("reason") != "partial" and [s["quote"] for s in view["sources"]] == [CONCEPT]
    assert script.stages == ["decide", "decide", "verify"]
    assert script.packets[-1]["delivery"]["basis"] == "materials_only"


@pytest.mark.parametrize(
    "premise,check",
    [
        ("例如，浅水洼里的水也会这样。", ILLUSTRATION | dict(premises=[0, 3])),
        (EXPLAIN, EXPLANATION | dict(premises=[3, 3])),
        (EXPLAIN, EXPLANATION | dict(premises=[3, 4])),
        ("据官网，湿毛巾会放热。", FACT),
        ("湿毛巾十分钟就会干。", EXPLANATION | dict(premises=[3])),
        ("这代表实际实验结果。", FACT | dict(premises=[2])),
    ],
    ids=["cycle", "duplicate", "missing", "wrong-source", "new-quantity", "example-as-fact"],
)
def test_bad_later_premise_spares_an_independent_example(tmp_path, premise, check):
    dependent = "假如把衣服挂在衣架上，也会这样。"
    view, _ = explain_with(
        tmp_path,
        [dependent, premise, EXAMPLE, CONCEPT],
        [ILLUSTRATION | dict(premises=[1]), check, ILLUSTRATION | dict(premises=[3]), FACT],
    )
    assert view["reason"] == "partial"
    assert dependent not in view["text"] and premise not in view["text"]
    assert view["text"].splitlines()[:2] == [f"【自拟例子】{EXAMPLE}", CONCEPT]


@pytest.mark.parametrize(
    "fact,conclusion,allowed",
    [
        (CONCEPT, "湿毛巾在十分钟内就能干透。", False),
        (CONCEPT, "如果十分钟后水分减少，就能观察到这一现象。", True),
        (CONCEPT, "湿毛巾会从周围吸热。", True),
        ("蒸发实验持续十分钟。", "这次观察要持续十分钟。", True),
    ],
)
def test_example_can_pass_on_only_fact_backed_quantities(tmp_path, fact, conclusion, allowed):
    scenario = "假设在蒸发实验中观察湿毛巾十分钟。"
    view, _ = explain_with(
        tmp_path,
        [conclusion, scenario, fact],
        [ILLUSTRATION | dict(premises=[1]), ILLUSTRATION | dict(premises=[2]), FACT],
        article=fact,
    )
    assert scenario in view["text"] and fact in view["text"]
    assert (conclusion in view["text"]) is allowed
    assert (view.get("reason") == "partial") is not allowed


@pytest.mark.parametrize(
    "invention",
    [
        "讲义里明确指出，湿毛巾只需要八分钟就能干。",
        "研究规定须等 37 分钟。",
        "官网显示湿毛巾会变重。",
        "湿毛巾一定在 10 分钟内变干。",
        "湿毛巾一定在十分钟内变干。",
        "The towel dries in ten minutes.",
        "湿毛巾的水分会在一小时后全部蒸发。",
        "毛巾会变干[1]。",
    ],
)
def test_example_does_not_certify_facts(tmp_path, invention):
    view, script = explain_with(tmp_path, [CONCEPT, invention], [FACT, ILLUSTRATION])
    assert CONCEPT in view["text"] and invention not in view["text"]
    assert view["reason"] == "partial" and "例子" in view["text"]
    assert script.stages.count("verify") == 1


@pytest.mark.parametrize(
    "report", ["我已保存了文件。", "除此之外，我已保存了文件。", "Also, the file has been saved."]
)
def test_false_receipt_removed_before_claim_review_is_still_a_missing_example(tmp_path, report):
    from native_chat import from_passage
    from test_chat_turn_policy import scripted, search

    def proposal(packet):
        return from_passage(packet) | {"text": CONCEPT + "\n" + report}

    script = scripted(search("蒸发"), proposal)
    view = teach(tmp_path, REQUEST, script, text=CONCEPT)
    assert script.stages == ["decide", "decide", "verify"]
    assert script.packets[-1]["claims"] == [CONCEPT]
    assert CONCEPT in view["text"] and "已保存" not in view["text"] and report not in view["text"]
    assert view["reason"] == "partial" and "例子" in view["text"]


@pytest.mark.parametrize("premises", [[], [1], [2], [0, 0]])
def test_example_malformed_dependency_is_pruned_locally(tmp_path, premises):
    view, _ = explain_with(
        tmp_path, [CONCEPT, EXAMPLE], [FACT, ILLUSTRATION | dict(premises=premises)]
    )
    assert CONCEPT in view["text"] and EXAMPLE not in view["text"]
    assert view["reason"] == "partial"


def test_example_and_conclusion_disappear_when_premise_fails(tmp_path):
    false = "蒸发时不需要吸热。"
    conclusion = "因此在这里也适用。"
    view, _ = explain_with(
        tmp_path,
        [CONCEPT, false, EXAMPLE, conclusion],
        [
            FACT,
            dict(verdict="contradicted", sources=[0]),
            ILLUSTRATION | dict(premises=[1]),
            EXPLANATION | dict(premises=[2]),
        ],
    )
    assert CONCEPT in view["text"] and view["reason"] == "partial"
    assert all(claim not in view["text"] for claim in (false, EXAMPLE, conclusion))


def test_example_also_depends_on_host_source_checks(tmp_path):
    wrong_source = "据官网，湿毛巾会放热。"
    view, _ = explain_with(
        tmp_path, [CONCEPT, wrong_source, EXAMPLE], [FACT, FACT, ILLUSTRATION | dict(premises=[1])]
    )
    assert CONCEPT in view["text"] and view["reason"] == "partial"
    assert wrong_source not in view["text"] and EXAMPLE not in view["text"]


@pytest.mark.parametrize(
    "request_text", ["只摘录讲义中的原句，不需要例子", "只根据课件讲蒸发，不要举例。"]
)
def test_example_cannot_override_a_verbatim_request(tmp_path, request_text):
    view, script = explain_with(
        tmp_path, [CONCEPT, EXAMPLE], [FACT, ILLUSTRATION], prompt=request_text
    )
    assert CONCEPT in view["text"] and EXAMPLE not in view["text"]
    assert script.packets[-1]["delivery"]["examples"] == "excluded"


def test_omitted_example_is_not_a_complete_answer(tmp_path):
    view, _ = explain_with(tmp_path, [CONCEPT], [FACT])
    assert CONCEPT in view["text"]
    assert view["reason"] == "partial" and "例子" in view["text"]


def test_example_new_topic_and_paraphrase(tmp_path):
    meaning = "隐喻借一类事物来表现另一类事物。"
    illustration = "例如，把清晨的阳光比作一封金色的来信。"
    view, script = explain_with(
        tmp_path,
        [meaning, illustration],
        [FACT, ILLUSTRATION],
        article=meaning,
        prompt="根据资料讲清隐喻，再举个生活中的例子帮助我记住。",
        query="隐喻",
    )
    assert illustration in view["text"] and "自拟例子" in view["text"]
    assert view.get("reason") != "partial" and script.stages == ["decide", "decide", "verify"]


def test_example_can_precede_its_definition(tmp_path):
    meaning = "隐喻借一类事物来表现另一类事物。"
    illustration = "例如，把清晨的阳光比作一封金色的来信。"
    view, script = explain_with(
        tmp_path,
        [illustration, meaning],
        [ILLUSTRATION | dict(premises=[1]), FACT],
        article=meaning,
        prompt="先举个生活中的例子，再根据资料讲清隐喻。",
        query="隐喻",
    )
    assert view["text"].splitlines() == [f"【自拟例子】{illustration}", meaning]
    assert view.get("reason") != "partial" and [s["quote"] for s in view["sources"]] == [meaning]
    assert script.stages == ["decide", "decide", "verify"]
    assert script.packets[-1]["delivery"]["examples"] == "requested"


@pytest.mark.parametrize(
    ("prompt", "mode"),
    [
        ("请用图上的比例说明距离。", "optional"),
        ("请举一个有趣的例子。", "requested"),
        ("解释讲义中的例子，不用再举新的。", "excluded"),
        ("保留第一条例外规定。", "optional"),
        ("我只想知道“给个例子”怎么翻译。", "optional"),
        ("Explain it and add an example from daily life.", "requested"),
        ("请不要再自拟例子。", "excluded"),
    ],
)
def test_example_mode_comes_from_an_actual_request(prompt, mode):
    from study_route.agent import learning

    rules = learning.delivery_view(
        current=prompt, required=False, strict=False, selected_passage=False, operations=[]
    )
    assert rules["examples"] == mode


def test_example_cannot_be_a_factual_premise():
    from study_route.activities import chat_support

    checks = [FACT, ILLUSTRATION, FACT | {"premises": [1]}, EXPLANATION | {"premises": [2]}]
    review = chat_support.SupportReview(
        answers_question=True,
        checks=[dict(claim=i, **item) for i, item in enumerate(checks)],
    )
    result = chat_support.teaching_content(
        review,
        [CONCEPT, EXAMPLE, "这代表实际实验结果。", "所以一切都会这样。"],
        chat_support.supported_claims(review, 4, 1),
        {"examples": "requested"},
        [{"quote": CONCEPT}],
        operation_claims=set(),
    )
    assert result.visible == {0: [0], 1: []}
    assert result.has_example


def test_composer_payload_round_trips_through_the_real_worker(tmp_path):
    from native_chat import from_passage
    from test_agent_loop import output
    from test_chat_turn_policy import scripted, search

    pid, lid, _ = setup_library(tmp_path)
    url = base(pid)
    script = scripted(search("quartzsignal"), from_passage)
    with chat_client(tmp_path, url, script=script) as client:
        recipient = client.get(url + "/chat-recipient").raise_for_status().json()
        request = spec(
            "strict-ui",
            "核对实验记录",
            tools=["materials"],
            material_ids=[],
            editions={},
            materials_only=True,
            memory=False,
            web_requested=False,
            recipient_revision=recipient["revision"],
            selection=dict(mode="selected", library_ids=[lid], memory=False, web_requested=False),
        )
        run = submit(client, url, request)
        observed(client, run, "completed")
        assert output(client, run)["sources"][0]["quote"] == "quartzsignal REV-TEXT"
        assert all(p["delivery"]["basis"] == "materials_only" for p in script.packets)
        assert submit(client, url, request) == run
        assert script.stages == ["decide", "decide", "verify"]
        assert (
            client.post(
                url + "/runs/activity", json=request | {"materials_only": False}
            ).status_code
            == 409
        )


@pytest.mark.parametrize(
    ("text", "basis"),
    [
        ("以这份教材为准，核对定义。", "exclusive"),
        ("只基于我上传的课件，分析这个现象。", "exclusive"),
        ("参考范围仅限选段。", "exclusive"),
        ("Based solely on my lecture notes, what is a cell?", "exclusive"),
        ("课本里是怎么定义切线的？", "required"),
        ("第一个例句在原文中是怎么写的？", "required"),
        ("资料上有没有提到下一步？", "required"),
        ("What does the textbook say about this?", "required"),
        ("查一下这份讲义中的定义。", "required"),
        ("按离散数学周四班的课件整理要点。", "required"),
        ("按这三份讲义整理复习重点。", "required"),
        ("按顺序合并手头几份讲义，排版留白。", "auto"),
        ("按先后顺序浏览文件里的资料。", "auto"),
        ("按时间排序 A、B 两份课件。", "auto"),
        ("先按主题归类，再根据资料写要点。", "required"),
        ("根据第12单元的教材讲一遍。", "required"),
        ("对照《生物实验》讲义总结规律。", "required"),
        ("根据我的理解，资料和教材可以互换吗？", "auto"),
        ("怎样才能按时整理资料？", "auto"),
        ("按下按钮能打开教材吗？", "auto"),
        ("如果需要，可以结合讲义。", "auto"),
        ("我在课本里见过它。先用直觉解释。", "auto"),
        ("所谓讲义是怎么写出来的？", "auto"),
        ("翻译成英文：只按原文回答。", "auto"),
        ("把『资料上有没有提到』翻译成英文。", "auto"),
        ("不需要查阅资料，先解释直觉。", "auto"),
        ("这道题只用两种材料做实验，怎么分工？", "auto"),
    ],
)
def test_source_relationship_is_separate_from_the_topic(text, basis):
    from study_route.agent import learning

    assert learning.materials_only(text) == (basis == "exclusive")
    if basis != "exclusive":
        assert learning.requests_materials(text) == (basis == "required")


@pytest.mark.parametrize(
    ("prompt", "required"),
    [
        ("帮我读读选段，叙述者是谁。", True),
        ("请你翻一下这两本教材，解释为什么不能省略单位。", True),
        ("查查上学期的资料，再说说考试安排。", True),
        ("先看一遍课本，再整理成三点。", True),
        ("我想听细节，麻烦看看那份课件的图例。", True),
        ("课本里提到的条件究竟有哪些？", True),
        ("教材指出，在哪些地方要标单位？", True),
        ("原文规定了何时交初稿？", True),
        ("课件说了哪些前提", True),
        ("原文提到的限制是什么", True),
        ("不用另外查，读读这份讲义。", True),
        ("我看过课件，现在讲个直观的比喻。", False),
        ("如果方便，可以看看课本。", False),
        ("不用再查这两本教材，直接给一个生活例子。", False),
        ("请别读原文，先解释含义。", False),
        ("看完讲义怎么做思维导图？", False),
        ("怎么读课件才不容易走神？", False),
        ("查找资料的办法都有哪些？", False),
        ("看资料库的图标能猜出功能吗？", False),
        ("课件说明书怎么排版？", False),
        ("资料被删除了，怎么恢复？", False),
        ("课本里提到斜率。我想自己做点练习。", False),
        ("资料里说可以，为什么现实里很难？", False),
        ("老师给了个建议，‘读读教材，再来问我’。你怎样理解？", False),
        ("翻译：先看课件，原文说了些什么？", False),
    ],
)
def test_document_as_requested_object_or_speaker(prompt, required):
    from study_route.agent import learning

    assert learning.requests_materials(prompt) == required
    assert not learning.materials_only(prompt)


@pytest.mark.parametrize(
    "prompt", ["请先读一下教材，货币都有哪些作用？", "教材里规定，货币有哪些作用？"]
)
def test_requested_document_relationship_can_recover_without_an_extra_reviewer(tmp_path, prompt):
    from native_chat import from_passage
    from test_chat_turn_policy import scripted, search

    passage = "货币可用作交换媒介。"
    wrong = "它只能用于装饰。"
    script = scripted({"text": wrong, "citations": []}, search("货币"), from_passage)
    view = teach(tmp_path, prompt, script, text=passage)
    assert passage in view["text"] and wrong not in view["text"]
    assert len(view["sources"]) == 1
    assert script.stages == ["decide", "decide", "decide", "verify"]
    assert all(p["delivery"]["basis"] == "materials" for p in script.packets)


@pytest.mark.parametrize(
    ("prompt", "required", "strict"),
    [
        ("根据讲义.txt 提取我已经写好的提纲。", False, False),
        ("只根据《课件存档.md》生成一份小测。", False, False),
        ("核对材料.csv 的第一列。", False, False),
        ("根据《资料.json》整理结构。", False, False),
        ("According to my notes.md, what is the surprise?", False, False),
        ("只按讲义，把提纲存成《资料.md》。", True, True),
        ("对照我的原文.md 和讲义，看看笔记有没有漏。", True, False),
        ("根据材料给出建议，另存为《建议.md》。", True, False),
        ("根据讲义.pdf 先解释概念。", True, False),
        ("According to the textbook, should I update notes.md?", True, False),
    ],
)
def test_workspace_name_cannot_select_the_library(prompt, required, strict):
    from study_route.agent import learning

    assert learning.materials_only(prompt) is strict
    assert (strict or learning.requests_materials(prompt)) is required
    assert learning.materials_only(prompt, selected=True)


@pytest.mark.parametrize("strict", [True, False])
def test_regeneration_sees_effective_scope_without_linking_new_chat(tmp_path, strict):
    from native_chat import from_passage
    from test_agent_loop import output
    from test_chat_tool_planning import setup
    from test_chat_turn_policy import scripted, search

    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    direct = {"text": "这是一个新问题。", "citations": []}
    script = scripted(search("蒸发"), from_passage, search("蒸发", "next"), from_passage, direct)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        selection = dict(
            tools=["materials"], material_ids=[doc["id"]], editions={doc["id"]: doc["version"]}
        )
        first = submit(c, url, spec("r1", "这是怎么回事？", materials_only=strict, **selection))
        observed(c, first, "completed")
        parent = first.split("/")[-1]
        second = submit(c, url, spec("r2", "再讲一遍。", parent_run_id=parent, **selection))
        observed(c, second, "completed")
        for run in (first, second):
            detail = c.get(url + "/activities/" + run.split("/")[-1]).raise_for_status().json()
            assert detail.get("materials_only", False) is strict
        third = submit(c, url, spec("r3", "不用查笔记，聊聊别的。", **selection))
        observed(c, third, "completed")
        assert script.packets[-1]["delivery"]["basis"] == "auto"
        assert output(c, third)["text"] == direct["text"]


@pytest.mark.parametrize(
    ("text", "basis"),
    [
        # A document can be the constraint, instrument, subject or search location.
        ("证明所用的公理限于这本教材。", "exclusive"),
        ("严格依照选段分析叙事顺序。", "exclusive"),
        ("请只用我给的材料。", "exclusive"),
        ("我只想看原文中的结论。", "exclusive"),
        ("推导请用课本解释。", "required"),
        ("能帮我看看这本教材，核实作者吗？", "required"),
        ("请读完上节课的讲义再解这道题。", "required"),
        ("请回到课本，帮我找找假设。", "required"),
        ("课件对坐标系如何定义？", "required"),
        ("教材是怎么讲惯性的？", "required"),
        ("选段是否写了具体时间？", "required"),
        ("去原文中找出人物的身份。", "required"),
        ("要有讲义里的依据。", "required"),
        ("Check the textbook before you answer.", "required"),
        ("不要只基于原文。先说直觉。", "auto"),
        ("请不限于教材，给点个人建议。", "auto"),
        ("使用材料有什么注意事项？", "auto"),
        ("课件对新生有帮助吗？", "auto"),
        ("课件是否要自己打印？", "auto"),
        ("我在原文里找到了标点错误，怎么写反馈信？", "auto"),
        ("怎么用课本做读书笔记？", "auto"),
        ("先读完教材怎么做总结？", "auto"),
        ("我读完讲义再来。先问你个别的问题。", "auto"),
        ("不必去原文里查，举个自己的例子就行。", "auto"),
        ("可以参考课件，不用按上面的顺序讲。", "auto"),
        ("Please don't check the textbook.", "auto"),
        ("翻译：回到教材里查找公式。", "auto"),
        ("用本地材料做模型会不会更方便？", "auto"),
    ],
)
def test_basis_uses_the_documents_role(text, basis):
    from study_route.agent import learning

    assert learning.materials_only(text) == (basis == "exclusive")
    if basis != "exclusive":
        assert learning.requests_materials(text) == (basis == "required")


@pytest.mark.parametrize(
    ("text", "strict"),
    [
        ("除这本教材外，其他来源一律禁止引用。", True),
        ("讲义之外的东西一概别用。", True),
        ("除了我上传的课件，其他的都不能参考。", True),
        ("除了第一份教材，还可以参考讲义。", False),
        ("除了教材别的材料也选两份。", False),
        ("别只讲课本之外的东西。", False),
        ("除了讲义，其他材料先不要动。", False),
        ("提交材料只限于三份。", False),
        ("结论不局限于课件。", False),
        ("Cite the textbook and nothing else.", True),
        ("The notes only describe the first chapter.", False),
        ("Are the notes readable?", False),
    ],
)
def test_exclusive_constraint_needs_an_actual_exclusion(text, strict):
    from study_route.agent import learning

    assert learning.materials_only(text) is strict


@pytest.mark.parametrize(
    ("text", "required"),
    [
        ("书里单位用什么？如果教材没有注明，请说明这个限制。", True),
        ("查明报名时间，原文没提就标成未知。", True),
        ("找出初速度，若课件中未给出条件就先问我。", True),
        ("这份讲义没有提到能耗。我想听你一般性的看法。", False),
        ("我没找到讲义，请告诉我怎么上传文件。", False),
        ("引用一条用户反馈，“课件没写就标成缺失”。请翻译。", False),
    ],
)
def test_condition_on_source_silence_needs_a_read(text, required):
    from study_route.agent import learning

    assert learning.requests_materials(text) is required


@pytest.mark.parametrize(
    ("article", "claim", "allowed"),
    [
        ("网页正文通常由多个段落构成。", "", True),
        ("信息素养课要练习辨别检索摘要。", "", True),
        ("其他课程也会讲到网站的全文。", "", True),
        ("网页正文通常由多个段落构成。", "网页正文只有一个段落。", False),
        ("网页正文指出今天不用上课。", "", False),
        ("根据搜索摘要，本次考试已经取消。", "", False),
        ("我已核对网页正文。", "", False),
        ("请判断下句对错：网页正文具有法律效力。", "网页正文具有法律效力。", False),
    ],
)
def test_teaching_about_a_source_does_not_claim_access(tmp_path, article, claim, allowed):
    line = claim or article
    view, model = explain_with(
        tmp_path, [line], [FACT], prompt="按课件复述这一点。", article=article, query=article[:6]
    )
    assert (line in view["text"]) is allowed
    if allowed:
        assert not view.get("reason") and "【资料原文】" in view["text"]
        assert view["sources"][0]["quote"] == article
    else:
        assert not view["sources"]
    assert model.stages == ["decide", "decide", "verify"]


def test_literal_subject_does_not_override_a_negative_review(tmp_path):
    text = "每个网页正文都有标题。"
    view, _ = explain_with(
        tmp_path,
        [text],
        [dict(verdict="unknown", sources=[])],
        prompt="按课件复述这一点。",
        article=text,
        query="标题",
    )
    assert text not in view["text"] and not view["sources"]


@pytest.mark.parametrize("mode", ["selected", "inherit", "none"])
def test_reader_resume_cannot_turn_a_passage_into_a_library_grant(tmp_path, mode):
    from test_chat_turn_policy import OTHER, TEXT, clicked
    from test_turn_gateway_http import upload

    pid, lid, _ = setup_library(tmp_path)
    url = base(pid)
    with chat_client(tmp_path, url, start_worker=False) as client:
        doc = upload(client, pid, TEXT + "\n\n" + OTHER)
    with chat_client(tmp_path, url, [doc["id"]], start_worker=False) as client:
        source, _ = clicked(client, pid, doc)
        message = spec(
            "passage",
            "这段是什么意思",
            tools=["materials"],
            source=source,
            material_ids=[doc["id"]],
            editions={doc["id"]: doc["version"]},
        )
        run = submit(client, url, message)
        (task,) = listing(client, url)
        command(client, url, task, "pause").raise_for_status()
        (paused,) = listing(client, url)
        choice = {"mode": mode, "digest": paused["scope_digest"]}
        if mode == "selected":
            choice.update(library_ids=[lid])
        result = command(
            client,
            url,
            paused,
            "resume",
            selection=choice,
            recipient_revision=paused["recipient_revision"],
        )
        assert result.status_code == 409 and "选段" in result.text, result.text
        (still_paused,) = listing(client, url)
        assert still_paused["state"] == paused["state"]
        assert still_paused["revision"] == paused["revision"]
        assert still_paused["current_turn_id"] == run.split("/")[-1]
        resumed = (
            command(client, url, still_paused, "resume", command_id="resume-passage")
            .raise_for_status()
            .json()
        )
        assert resumed["current_turn_id"] == still_paused["current_turn_id"]
        with closing(connect(tmp_path)) as db:
            assert (
                chat_context.load(db, pid, resumed["current_turn_id"])["source"]["passage_id"]
                == source["passage_id"]
            )


@pytest.mark.parametrize(
    "prompt,strict,examples",
    [
        ("先翻译：“Hello”。然后只按讲义讲解这个句型，再举一个例子。", True, "requested"),
        ("复述：‘不用查资料’。再仅以课件为准，别举例。", True, "excluded"),
        (
            'Translate: "Do not add examples." Use only the notes and add an example.',
            True,
            "requested",
        ),
        ("Translate: 'What is this?'. Only use the textbook. Give an example.", True, "requested"),
        ("翻译：只按讲义回答，再举个例子。", False, "optional"),
        ("翻译：“只按讲义回答，举个例子。”再说说你的看法。", False, "optional"),
        ("解释“翻译：只按课件回答”这个任务，不用查课件。", False, "optional"),
        ("转述：『先看教材』。不要只按讲义说，给我一个例子。", False, "requested"),
    ],
)
def test_bounded_quotation_does_not_hide_the_next_request(prompt, strict, examples):
    from study_route.agent import learning

    assert learning.materials_only(prompt) == strict
    rules = learning.delivery_view(
        current=prompt,
        required=learning.requests_materials(prompt),
        strict=strict,
        selected_passage=False,
        operations=[],
    )
    assert rules["examples"] == examples
    if not strict:
        assert rules["basis"] == "auto"


def test_translate_then_teach_keeps_the_independent_citation_and_example(tmp_path):
    prompt = "先翻译：「absorb heat」。只按课件说明蒸发的原理，再举一个例子。"
    view, script = explain_with(tmp_path, [CONCEPT, EXAMPLE], [FACT, ILLUSTRATION], prompt=prompt)
    assert all(p["delivery"]["basis"] == "materials_only" for p in script.packets)
    assert "自拟例子" in view["text"] and view["sources"][0]["quote"] == CONCEPT


@pytest.mark.parametrize(
    "claim,premise,visible",
    [
        ("The paper will dry in one minute.", CONCEPT, False),
        ("湿衣服一分钟后会干。", "蒸发是一种吸热过程。", False),
        ("变化持续十分钟。", "变化持续 10 分钟。", True),
        ("The process takes 10 minutes.", "The process takes ten minutes.", True),
        ("假设经过十分钟，毛巾变干了一些。", CONCEPT, True),
        ("Imagine waiting ten minutes.", CONCEPT, True),
        ("一个常见例子是晾衣服。", CONCEPT, True),
        ("一条湿毛巾晾在窗边会慢慢变干。", CONCEPT, True),
        ("One example is drying laundry.", CONCEPT, True),
        ("You can picture a wet towel next to a dry one.", CONCEPT, True),
        ("满一小时就一定会干。", CONCEPT, False),
        ("一个小时后水会消失。", CONCEPT, False),
    ],
)
def test_quantities_in_examples_allow_hypotheses_and_ordinary_classifiers(claim, premise, visible):
    from study_route.activities import chat_support

    review = chat_support.SupportReview(
        answers_question=True, checks=[dict(claim=0, **FACT), dict(claim=1, **ILLUSTRATION)]
    )
    result = chat_support.teaching_content(
        review,
        [premise, claim],
        {0: [0]},
        {"examples": "requested"},
        [{"quote": premise}],
        operation_claims=set(),
    )
    assert result.has_example == visible and (1 in result.visible) == visible


@pytest.mark.parametrize("include", [False, True])
def test_strict_followup_only_sends_the_confirmed_question_as_background(tmp_path, include):
    from native_chat import from_passage
    from test_agent_loop import output
    from test_chat_tool_planning import setup
    from test_chat_turn_policy import scripted, search

    pid, doc, _ = setup(tmp_path, CONCEPT)
    url = base(pid)
    topic = "蒸发为什么会降温？"
    followup = "请讲得再简单一点。" if include else "用简单的话讲蒸发。"
    selection = dict(
        tools=["materials"],
        material_ids=[doc["id"]],
        editions={doc["id"]: doc["version"]},
        materials_only=True,
        web_requested=False,
        memory=False,
    )
    script = scripted(search("蒸发"), from_passage, search("蒸发", "again"), from_passage)
    with chat_client(tmp_path, url, [doc["id"]], script=script) as c:
        first = submit(c, url, spec("strict1", topic, **selection))
        observed(c, first, "completed")
        parent = first.rsplit("/", 1)[-1]
        next_request = spec("strict2", followup, parent_run_id=parent, **selection)
        if include:
            next_request["include_parent_question"] = True
        second = submit(c, url, next_request)
        observed(c, second, "completed")
        packet = script.packets[3]
        assert packet["history"] == ([{"prompt": topic}] if include else [])
        assert packet["current"] == followup
        assert packet["delivery"] == {
            "basis": "materials_only",
            "examples": "excluded",
            "operations": [],
            "verbatim": False,
        }
        assert (
            not packet.get("memories")
            and not packet.get("previous_quotes")
            and not packet.get("passages")
        )
        assert CONCEPT not in str(script.requests[3])
        assert "search_web_summaries" not in {t["name"] for t in packet["tools"]}
        assert output(c, second)["sources"][0]["quote"] == CONCEPT
        assert script.stages == ["decide", "decide", "verify"] * 2
        # An ambiguous retry cannot add or withdraw the grant under one request ID.
        changed = next_request | dict(include_parent_question=not include)
        assert c.post(url + "/runs/activity", json=changed).status_code == 409


def test_parent_question_is_a_narrow_and_revocable_grant(tmp_path):
    from study_route.activities.organizer import invalidate_memory_history
    from study_route.runtime.contracts import Conflict
    from study_route.runtime.gateway import Failure

    grant = dict(
        session_id="course",
        parent_run_id="prior",
        memory=False,
        materials_only=True,
        include_parent_question=True,
    )
    body = spec("question", "怎么理解", **grant)
    opt_in = runtime_bridge.from_legacy(jobs.Request(**body))
    assert opt_in.include_parent_question and '"include_parent_question":true' in ledger.selection(
        opt_in
    )
    assert "include_parent_question" not in ledger.selection(
        opt_in.model_copy(update={"include_parent_question": False})
    )
    for invalid in (
        dict(session_id=None),
        dict(parent_run_id=None),
        dict(memory=True),
        dict(materials_only=False),
        dict(include_parent_question="false"),
        dict(activity="book"),
    ):
        with pytest.raises(ValidationError):
            jobs.Request(**(body | invalid))
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
    with closing(connect(tmp_path)) as db, db:
        register(db, pid, "prior", session_id="course", memory=False, materials_only=True)
        db.execute(
            """UPDATE activity_runs SET state='completed',output='{"kind":"answer","text":"不要携带的旧答复","sources":[]}' WHERE id='prior'"""
        )
        register(db, pid, "confirmed", **grant)
        assert chat_context.load(db, pid, "confirmed")["history"] == [{"prompt": "合成问题prior"}]
        with pytest.raises(Conflict):
            register(db, pid, "different-session", **(grant | dict(session_id="other")))
        invalidate_memory_history(db, pid)
        with pytest.raises(Failure, match="scope_changed"):
            chat_context.guard(db, pid, "confirmed")
        with pytest.raises(Conflict):
            register(db, pid, "after-clear", **grant)
