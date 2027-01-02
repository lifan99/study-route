import json

import httpx
import pytest

from study_route.agent import runtime

PAGE = {
    "id": "p1",
    "material_id": "material-1",
    "version": "sha-1",
    "page": 2,
    "text": "速度兼有大小和方向。方向变化就意味着速度变化。",
    "name": "合成讲义",
}
QUOTE = {"passage_id": "p1", "quote": "速度兼有大小和方向"}
ANSWER = "表针没动，但方向改变，所以速度变了。"
NEUTRAL_QUESTION = "你是怎么作出这个判断的？请用自己的话说说理由。"


def arguments(**changes):
    return {
        "goal": "比较速率和速度：汽车转弯时的速度是否变化",
        "stage": "initial",
        "answer": ANSWER,
        "history": [],
        "passages": [PAGE],
    } | changes


def output(**changes):
    return {
        "sufficiency": "sufficient",
        "answer_excerpt_id": "a1",
        "text": "你是怎样判断的？",
        "help_kind": "clarification",
        "support": [QUOTE],
        "citations": [],
        "transfer_prompt": "如果飞机掉头，方向变化就意味着速度变化，对吗？",
    } | changes


def envelope(result):
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": json.dumps(result, ensure_ascii=False)},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 215, "completion_tokens": 72, "total_tokens": 287},
    }


def model(handler, coverage=None):
    def respond(request):
        name = json.loads(request.content)["response_format"]["json_schema"]["name"]
        if name == "material_coverage":
            if callable(coverage):
                return coverage(request)
            packet = envelope(coverage or {"status": "full", "missing_basis": ""})
            packet["usage"] = {"prompt_tokens": 13, "completion_tokens": 4, "total_tokens": 17}
            return httpx.Response(200, json=packet)
        return handler(request)

    return runtime.OpenAICompatibleModel(
        base_url="http://127.0.0.1:1234/v1",
        model="test-model",
        api_key="private-synthetic-key",
        transport=httpx.MockTransport(respond),
    )


def test_a_grounded_judgment_can_use_a_source_without_showing_the_clue():
    previous = [
        {
            "answer": "我没想法",
            "feedback": "请解释一下",
            "private_marker": "exclude-this-private-field",
            "delivery": "uncertain",
        }
    ]
    seen = []

    def handler(request):
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer private-synthetic-key"
        payload = json.loads(request.content)
        assert payload["max_tokens"] == 8192
        assert "tools" not in payload
        context = payload["messages"][-1]["content"]
        assert "我没想法" in context and PAGE["text"] in context and "uncertain" in context
        assert "exclude-this-private-field" not in context
        seen.append(request)
        return httpx.Response(
            200, json=envelope(output(citations=[QUOTE], text="答案是方向发生变化！"))
        )

    reply = model(handler).reply(**arguments(history=previous))
    assert len(seen) == 1
    assert reply.coverage == "full"
    assert reply.sufficiency == "sufficient"
    assert reply.evidence_quote == ANSWER
    assert reply.support == [QUOTE]
    assert reply.help_kind == "clarification"
    assert reply.citations == [] and reply.text == NEUTRAL_QUESTION
    assert "方向" not in reply.transfer_prompt and reply.transfer_prompt
    assert reply.usage == {"prompt_tokens": 228, "completion_tokens": 76, "total_tokens": 304}


def test_key_hint_shows_only_verified_source_text_and_preserves_student_quote():
    result = output(
        sufficiency="insufficient",
        help_kind="key_hint",
        text="读这句，再想想你用表针判断时漏掉了什么。",
        citations=[QUOTE],
    )
    reply = model(lambda _: httpx.Response(200, json=envelope(result))).reply(**arguments())
    assert reply.help_kind == "key_hint"
    assert reply.text == result["text"] and reply.citations == [QUOTE]
    assert reply.evidence_quote == ANSWER


@pytest.mark.parametrize(
    "field,value",
    [
        ("citations", [{"passage_id": "another-project", "quote": "速度兼有大小和方向"}]),
        ("support", [{"passage_id": "p1", "quote": "教材从来没说过"}]),
        ("answer_excerpt_id", "私人合成错误原话"),
        ("sufficiency", "mastered"),
    ],
)
def test_untrusted_output_cannot_publish_forged_or_out_of_scope_evidence(field, value):
    with pytest.raises(runtime.ModelUnavailable) as error:
        model(lambda _: httpx.Response(200, json=envelope(output(**{field: value})))).reply(
            **arguments()
        )
    assert "私人合成" not in str(error.value) and ANSWER not in str(error.value)


@pytest.mark.parametrize(
    "result,answer",
    [
        (output(sufficiency="sufficient"), "我懂了！"),
        (output(support=[]), ANSWER),
        (output(answer_excerpt_id=""), ANSWER),
    ],
)
def test_acknowledgement_or_missing_support_cannot_confirm_understanding(result, answer):
    reply = model(lambda _: httpx.Response(200, json=envelope(result))).reply(
        **arguments(answer=answer)
    )
    assert reply.sufficiency in {"insufficient", "unknown"}


def test_material_gap_is_explicit_and_cannot_produce_a_hint():
    result = output(
        sufficiency="unknown",
        answer_excerpt_id="",
        support=[],
        citations=[],
        text="教材确认了正确答案",
        help_kind="key_hint",
    )
    reply = model(lambda _: httpx.Response(200, json=envelope(result))).reply(
        **arguments(passages=[])
    )
    assert reply.sufficiency == "unknown" and "材料" in reply.text
    assert reply.help_kind == "clarification" and not reply.citations


def test_oversized_current_answer_is_rejected_before_any_provider_request():
    with pytest.raises(runtime.ModelUnavailable, match="长|预算"):
        model(lambda _: pytest.fail("超限作答不应发给模型")).reply(
            **arguments(answer="合成" * 8000)
        )


def test_timeout_and_provider_error_return_only_safe_actionable_messages():
    def timeout(request):
        raise httpx.ReadTimeout(ANSWER, request=request)

    for handler, message in [
        (timeout, "超时"),
        (lambda _: httpx.Response(401, text="private-synthetic-key" + ANSWER), "认证"),
    ]:
        with pytest.raises(runtime.ModelUnavailable, match=message) as error:
            model(handler).reply(**arguments())
        assert ANSWER not in str(error.value) and "private-synthetic-key" not in str(error.value)


def test_unconfigured_runtime_never_supplies_a_synthetic_judgment(monkeypatch):
    for name in ["STUDYROUTE_MODEL_BASE_URL", "STUDYROUTE_MODEL", "STUDYROUTE_MODEL_API_KEY"]:
        monkeypatch.delenv(name, raising=False)
    provider = runtime.configured_model()
    assert provider.configured is False and "配置" in provider.status
    with pytest.raises(runtime.ModelUnavailable, match="配置"):
        provider.reply(**arguments())


def test_loopback_provider_can_be_configured_without_a_key(monkeypatch):
    monkeypatch.setenv("STUDYROUTE_MODEL_BASE_URL", "http://127.0.0.1:9912/v1")
    monkeypatch.setenv("STUDYROUTE_MODEL", "local-model")
    monkeypatch.delenv("STUDYROUTE_MODEL_API_KEY", raising=False)
    assert runtime.configured_model().configured


def test_unfinished_completion_and_extra_model_fields_cannot_reach_the_student():
    packets = [envelope(output()), envelope(output(extra_citation_url="unapproved"))]
    packets[0]["choices"][0]["finish_reason"] = "length"
    for packet in packets:
        with pytest.raises(runtime.ModelUnavailable):
            model(lambda _, packet=packet: httpx.Response(200, json=packet)).reply(**arguments())


def test_context_uses_only_recent_history_and_the_part_of_the_passage_sent_to_the_model():
    seen = []
    passage = PAGE | {"text": PAGE["text"] + "早" * 3000 + "末尾引句"}
    history = [{"answer": "过期上下文"}] + [{"answer": "最近一次"}] * 8

    def handler(request):
        seen.append(json.loads(request.content)["messages"][-1]["content"])
        return httpx.Response(
            200, json=envelope(output(support=[{"passage_id": "p1", "quote": "末尾引句"}]))
        )

    with pytest.raises(runtime.ModelUnavailable):
        model(handler).reply(**arguments(passages=[passage], history=history))
    assert "最近一次" in seen[0] and "过期上下文" not in seen[0] and "末尾引句" not in seen[0]


def test_velocity_transfer_presents_a_new_factual_scenario_without_the_judgment():
    runtime_model = model(lambda _: httpx.Response(200, json=envelope(output())))
    first = runtime_model.reply(**arguments(history=[{"prompt": "汽车转弯，表针没动。"}]))
    assert "旋转木马" in first.transfer_prompt and "方向" not in first.transfer_prompt
    repeated = runtime_model.reply(**arguments(history=[{"prompt": first.transfer_prompt}]))
    assert "旋转木马" not in repeated.transfer_prompt and "轮渡" in repeated.transfer_prompt
    other_goal = runtime_model.reply(**arguments(goal="用反例说明一个命题"))
    assert "自己选" in other_goal.transfer_prompt and "飞机掉头" not in other_goal.transfer_prompt


def test_request_constrains_output_schema_before_validating_actual_values():
    def schema_provider(request):
        payload = json.loads(request.content)
        format = payload["response_format"]
        if format["type"] != "json_schema":
            # An observed JSON-object-only completion invented the enumeration "clarity".
            return httpx.Response(200, json=envelope(output(help_kind="clarity")))
        schema = format["json_schema"]["schema"]
        assert schema["additionalProperties"] is False
        assert "support" in schema["required"] and "answer_excerpt_id" in schema["required"]
        assert set(schema["properties"]["help_kind"]["enum"]) == {
            "clarification",
            "key_hint",
            "uncertain",
        }
        return httpx.Response(200, json=envelope(output()))

    assert model(schema_provider).reply(**arguments()).sufficiency == "sufficient"


def test_uncertain_suggestion_replaced_by_neutral_text_is_neutral_when_displayed():
    result = output(help_kind="uncertain", citations=[], text="未能确认自拟问题的帮助强度")
    reply = model(lambda _: httpx.Response(200, json=envelope(result))).reply(**arguments())
    assert reply.text == NEUTRAL_QUESTION and reply.help_kind == "clarification"


def test_local_passage_handles_resolve_back_to_the_authorized_version():
    long_id = "7bfd" * 25

    def handler(request):
        visible = json.loads(json.loads(request.content)["messages"][-1]["content"])
        assert visible["passages"][0]["id"] == "p1"
        assert long_id not in json.dumps(visible)
        return httpx.Response(200, json=envelope(output(help_kind="key_hint", citations=[QUOTE])))

    reply = model(handler).reply(**arguments(passages=[PAGE | {"id": long_id}]))
    assert reply.support[0]["passage_id"] == reply.citations[0]["passage_id"] == long_id


def test_nonphysical_speed_goal_keeps_the_topic_when_offering_transfer():
    quote = {"passage_id": "p1", "quote": "单位时间内阅读的字数"}
    page = PAGE | {"text": "阅读速度是单位时间内阅读的字数。"}
    result = output(support=[quote])
    reply = model(lambda _: httpx.Response(200, json=envelope(result))).reply(
        **arguments(goal="理解阅读速度", passages=[page])
    )
    assert "旋转木马" not in reply.transfer_prompt and "自选新情境" in reply.transfer_prompt


@pytest.mark.parametrize("goal", ["比较平均速度与瞬时速度", "理解经济发展速度及增长方向"])
def test_reviewed_physics_prompt_requires_the_same_learning_objective(goal):
    result = output()
    reply = model(lambda _: httpx.Response(200, json=envelope(result))).reply(
        **arguments(goal=goal)
    )
    assert "旋转木马" not in reply.transfer_prompt and "自选新情境" in reply.transfer_prompt


def test_live_model_identifies_misconception_and_a_sufficient_new_explanation():
    # Opt in to evaluate a real provider using only synthetic, distributable sentences.
    import os

    if os.getenv("STUDYROUTE_LIVE_MODEL_TEST") != "1":
        pytest.skip("设置 STUDYROUTE_LIVE_MODEL_TEST=1 并配置模型后运行真实判读")
    provider = runtime.configured_model()
    passage = PAGE | {
        "text": "速度既有大小，也有方向。即使速度的大小没有改变，只要方向改变，速度就会改变。"
    }
    goal = "区分速率不变与速度不变，理解速度的变化"
    bad = "汽车转弯时表针没动，所以速度没有变。"
    first = provider.reply(**arguments(goal=goal, answer=bad, passages=[passage]))
    assert first.sufficiency == "insufficient" and first.help_kind == "key_hint" and first.citations
    assert first.evidence_quote and first.evidence_quote in bad
    good = "表针只能说明快慢没变，汽车转弯时方向变了，所以速度变了。"
    later = provider.reply(
        **arguments(
            goal=goal,
            answer=good,
            passages=[passage],
            history=[
                {
                    "answer": bad,
                    "feedback": first.text,
                    "help_kind": first.help_kind,
                    "delivery": "delivered",
                }
            ],
        )
    )
    assert (
        later.sufficiency == "sufficient" and later.support and "旋转木马" in later.transfer_prompt
    )
    independent = "旋转木马上的乘客快慢没变，但行进方向不同，所以两个时刻的速度不同。"
    transfer = provider.reply(
        **arguments(
            goal=goal,
            stage="transfer",
            answer=independent,
            passages=[passage],
            history=[{"prompt": later.transfer_prompt, "stage": "transfer"}],
        )
    )
    assert (
        transfer.sufficiency == "sufficient"
        and transfer.evidence_quote in independent
        and transfer.support
    )


def test_model_cites_only_the_selected_sentence_from_the_current_answer():
    answer = "我原先以为速度没变。现在知道速度也看方向。"

    def handler(request):
        selected = json.loads(json.loads(request.content)["messages"][-1]["content"])["answer"]
        assert selected["a2"] == "现在知道速度也看方向。"
        return httpx.Response(200, json=envelope(output(answer_excerpt_id="a2")))

    reply = model(handler).reply(
        **arguments(answer=answer, history=[{"answer": "我已经乱猜过一次。"}])
    )
    assert reply.evidence_quote == "现在知道速度也看方向。"


def test_factually_correct_but_insufficient_sources_cannot_ground_a_key_hint():
    source = PAGE | {"text": "白天的观察中有十二朵花开放。"}
    reply = model(
        lambda _: pytest.fail("缺少材料时不得进入学生判读"),
        coverage={"status": "missing", "missing_basis": "夜间开放数量"},
    ).reply(
        **arguments(goal="比较白天和夜间开放数量", answer="这里只记录了白天。", passages=[source])
    )
    assert reply.usage == {"prompt_tokens": 13, "completion_tokens": 4, "total_tokens": 17}
    assert reply.sufficiency == "unknown" and "夜间开放数量" in reply.text and "材料" in reply.text
    assert not reply.citations and not reply.support and reply.help_kind == "clarification"


def test_live_pdf_with_only_observations_cannot_establish_a_missing_relationship():
    import os
    from pathlib import Path

    if os.getenv("STUDYROUTE_LIVE_MODEL_TEST") != "1":
        pytest.skip("设置 STUDYROUTE_LIVE_MODEL_TEST=1 并配置模型后运行实际 PDF 的缺依据对照")
    from study_route.materials.ingest import extract

    path = Path(__file__).resolve().parents[1] / "examples" / "materials" / "仪表盘观察.pdf"
    _, pages = extract(path.read_bytes())
    passages = [
        PAGE | {"id": f"observation-{page}", "name": path.name, "page": page, "text": text}
        for page, text, _ in pages
    ]
    result = runtime.configured_model().reply(
        **arguments(
            goal="用所选讲义核对速度方向是否变化的依据",
            answer="我想知道这份仪表盘记录有没有写明汽车的行驶方向。两次读数都是三十，我不能从它们看出方向。",
            passages=passages,
        )
    )
    assert (
        result.sufficiency == "unknown"
        and result.help_kind == "clarification"
        and not result.citations
    )
    assert "材料" in result.text and "方向" in result.text


def test_no_selected_passages_spends_no_tokens_and_failed_second_call_retains_first_usage():
    def unexpected(_):
        pytest.fail("无可读材料时不能发起模型调用")

    reply = model(unexpected, coverage=unexpected).reply(**arguments(passages=[]))
    assert reply.sufficiency == "unknown" and not reply.usage
    with pytest.raises(runtime.ModelUnavailable) as error:
        model(lambda _: httpx.Response(503)).reply(**arguments())
    assert error.value.usage == {"prompt_tokens": 13, "completion_tokens": 4, "total_tokens": 17}


@pytest.mark.parametrize("subgoal", [{}, {"supported_goal": "转弯时"}])
@pytest.mark.parametrize(
    "goal, expected_suggestions",
    [
        ("用自己的话解释转弯时速度是否变化", 0),
        ("说明表针读数，并用自己的话解释转弯时速度是否变化", 1),
    ],
)
def test_missing_relationship_clarifies_on_the_study_submission_route(
    tmp_path, subgoal, goal, expected_suggestions
):
    from pathlib import Path

    from test_app import api

    observation = "行车记录中，汽车在两个时刻的仪表盘读数都是每小时三十千米。"
    suggestions = []

    def hint(request):
        suggestions.append(request)
        data = json.loads(json.loads(request.content)["messages"][-1]["content"])
        assert {p["name"] for p in data["passages"]} == {"仪表盘观察.pdf"}
        passage = next(p for p in data["passages"] if observation in p["text"])
        ref = {"passage_id": passage["id"], "quote": observation}
        result = output(
            sufficiency="unknown", help_kind="key_hint", support=[ref], citations=[ref], **subgoal
        )
        return httpx.Response(200, json=envelope(result))

    tutor = model(hint, coverage={"status": "partial", "missing_basis": "速度是否变化"})
    with api(tmp_path, tutor) as client:
        project = client.post("/api/projects", json={"title": "汽车转弯", "goal": goal})
        path = "/api/projects/" + project.raise_for_status().json()["id"]
        for name in ("速度与方向.pdf", "仪表盘观察.pdf"):
            sample = Path(__file__).resolve().parents[1] / "examples" / "materials" / name
            saved = client.post(
                path + "/materials", files={"file": (name, sample.read_bytes(), "application/pdf")}
            ).raise_for_status()
        body = {
            "submission_id": "missing-relation",
            "answer": "汽车转弯时表针没动，我认为速度没变。我还不明白，请给我一个教材里的提示。",
            "material_ids": [saved.json()["id"]],
            "in_reply_to": None,
        }
        turn = client.post(path + "/turns", json=body).raise_for_status().json()
        assert turn["state"] == "completed", turn.get("error")
        assert len(suggestions) == expected_suggestions
        for result in (turn, client.get(path).json()["turns"][-1]):
            assert result["status"] == "unconfirmed"
            assert result["help_kind"] == "clarification"
            assert not result["citations"] and not result["support"]
            assert "材料缺少" in result["text"] and "依据" in result["text"]
            assert observation not in result["text"]


@pytest.mark.parametrize(
    "supported_goal,quote",
    [
        ("", "展览改为周六开幕"),
        ("展览人数", "展览改为周六开幕"),
        ("延期的原因", "展览改为周六开幕"),
        ("说明开幕日期并解释延期的原因", "展览改为周六开幕"),
        ("说明开幕日期", "现场有三张桌子"),
    ],
)
def test_partial_hint_requires_a_distinct_grounded_subgoal(supported_goal, quote):
    ref = {"passage_id": "p1", "quote": "展览改为周六开幕"}
    result = output(
        help_kind="key_hint",
        supported_goal=supported_goal,
        support=[ref],
        citations=[{"passage_id": "p1", "quote": quote}],
    )
    tutor = model(
        lambda _: httpx.Response(200, json=envelope(result)),
        coverage={"status": "partial", "missing_basis": "延期的原因"},
    )
    reply = tutor.reply(
        **arguments(
            goal="说明开幕日期并解释延期的原因",
            answer="展览延期了吗？",
            passages=[PAGE | {"text": "展览改为周六开幕，现场有三张桌子。"}],
        )
    )
    assert reply.sufficiency == "unknown" and not reply.transfer_prompt
    assert reply.help_kind == "clarification" and not reply.citations and not reply.support
    assert "材料缺少" in reply.text and "延期的原因" in reply.text


@pytest.mark.parametrize(
    "status, missing",
    [
        ("partial", "速度是否变化"),
        ("full", "速度是否变化"),
        ("partial", "凭空推测"),
        ("supported", ""),
    ],
)
def test_partial_without_a_distinct_goal_only_checks_coverage(status, missing):
    tutor = model(
        lambda _: pytest.fail("没有可独立核对的子目标时无需教学判读"),
        coverage={"status": status, "missing_basis": missing},
    )
    goal = "解释汽车转弯时速度是否变化"
    reply = tutor.reply(**arguments(goal=goal))
    assert (reply.coverage, reply.sufficiency, reply.help_kind) == (
        "partial",
        "unknown",
        "clarification",
    )
    assert not reply.citations and not reply.support and not reply.transfer_prompt
    assert not reply.evidence_quote
    assert f"「{missing if missing and missing in goal else goal}」" in reply.text
    assert reply.usage == {"prompt_tokens": 13, "completion_tokens": 4, "total_tokens": 17}


def test_no_hint_does_not_need_room_for_a_suggestion_packet(monkeypatch):
    data, _ = runtime._context(**arguments())
    monkeypatch.setattr(runtime, "MAX_CONTEXT_CHARS", len(runtime.encode_context(data)))
    tutor = model(
        lambda _: pytest.fail("没有可核对的目标，不发第二次请求"),
        coverage={"status": "partial", "missing_basis": "速度是否变化"},
    )
    result = tutor.reply(**arguments())
    assert result.coverage == "partial" and result.usage["total_tokens"] == 17
    assert "速度是否变化" in result.text


@pytest.mark.parametrize("status", ["partial", "supported"])
def test_partial_evidence_still_allows_a_grounded_hint_without_confirming_the_goal(status):
    gap = "加速度的大小"
    goal = "解释速度方向的变化，并说明加速度的大小"
    result = output(
        help_kind="key_hint",
        supported_goal="解释速度方向的变化",
        citations=[QUOTE],
        text="模型擅自补全的另一半答案。",
    )
    tutor = model(
        lambda _: httpx.Response(200, json=envelope(result)),
        coverage={"status": status, "missing_basis": gap},
    )
    reply = tutor.reply(**arguments(goal=goal))
    assert reply.coverage == "partial"
    assert reply.sufficiency == "unknown" and reply.transfer_prompt == ""
    assert gap in reply.text and "擅自补全" not in reply.text
    assert reply.help_kind == "key_hint" and reply.citations == [QUOTE] and reply.support == [QUOTE]


def test_legacy_coverage_and_unquoted_new_answer_cannot_be_published_as_clarification():
    tutor = model(
        lambda _: httpx.Response(200, json=envelope(output(text="自拟的新答案"))),
        coverage={"status": "supported", "missing_basis": ""},
    )
    reply = tutor.reply(**arguments())
    assert (reply.coverage, reply.sufficiency, reply.transfer_prompt) == ("partial", "unknown", "")
    assert reply.help_kind == "clarification" and reply.citations == []
    assert "自拟的新答案" not in reply.text


def test_model_generated_missing_answer_is_not_shown_to_the_learner():
    reply = model(
        lambda _: httpx.Response(200, json=envelope(output())),
        coverage={"status": "partial", "missing_basis": "凭空补全的答案"},
    ).reply(**arguments())
    assert reply.coverage == "partial" and "凭空补全的答案" not in reply.text


def test_both_requests_receive_the_entire_current_transfer_question_but_only_second_sees_history():
    question = "现观察另一次运动。" * 54 + "比较回到起点前后的速度方向。"
    previous = "先前一轮的作答"
    history = [{"stage": "initial", "answer": previous}, {"stage": "transfer", "prompt": question}]

    def inspect(request):
        data = json.loads(request.content)
        spec = data["response_format"]["json_schema"]
        current = json.loads(data["messages"][-1]["content"])
        assert current["question"] == question
        if spec["name"] == "material_coverage":
            assert "history" not in current and previous not in data["messages"][-1]["content"]
            assert set(spec["schema"]["properties"]["status"]["enum"]) == {
                "full",
                "partial",
                "missing",
            }
            return httpx.Response(200, json=envelope({"status": "full", "missing_basis": ""}))
        assert previous in data["messages"][-1]["content"]
        assert "prompt" not in current["history"][-1]
        return httpx.Response(200, json=envelope(output()))

    assert (
        model(inspect, coverage=inspect)
        .reply(**arguments(history=history, stage="transfer"))
        .coverage
        == "full"
    )


def test_wrong_answer_does_not_change_material_coverage_or_hide_it_from_the_grader():
    wrong = "方向变了，但表针没变，所以速度没有变。"
    coverage_inputs = []
    teaching_answers = []

    def coverage(request):
        messages = json.loads(request.content)["messages"]
        coverage_inputs.append(messages)
        return httpx.Response(200, json=envelope({"status": "full", "missing_basis": ""}))

    def judge(request):
        current = json.loads(json.loads(request.content)["messages"][-1]["content"])
        given = current["answer"]["a1"]
        teaching_answers.append(given)
        if given == wrong:
            result = output(
                sufficiency="insufficient",
                help_kind="key_hint",
                citations=[QUOTE],
                text="再想想只看表针会漏掉速度的哪一部分。",
            )
        else:
            result = output()
        return httpx.Response(200, json=envelope(result))

    tutor = model(judge, coverage=coverage)
    correct_reply = tutor.reply(**arguments())
    wrong_reply = tutor.reply(**arguments(answer=wrong))

    assert len(coverage_inputs) == 2 and coverage_inputs[0] == coverage_inputs[1]
    cover_input = json.loads(coverage_inputs[0][-1]["content"])
    assert set(cover_input) == {"goal", "question", "passages"}
    assert teaching_answers == [ANSWER, wrong]
    assert (correct_reply.coverage, correct_reply.sufficiency) == ("full", "sufficient")
    assert (wrong_reply.coverage, wrong_reply.sufficiency) == ("full", "insufficient")
    assert wrong_reply.evidence_quote == wrong and wrong_reply.citations == [QUOTE]


def test_material_gap_does_not_reuse_a_phrase_only_found_in_the_student_answer():
    wrong = "因为表针没有动。"
    reply = model(
        lambda _: pytest.fail("材料不足时应在材料检查后停止"),
        coverage={"status": "missing", "missing_basis": "表针没有动"},
    ).reply(**arguments(answer=wrong))
    assert reply.coverage == "missing" and reply.sufficiency == "unknown"
    assert "表针没有动" not in reply.text and arguments()["goal"] in reply.text


def test_missing_material_returns_without_requesting_a_teaching_suggestion():
    def unexpected(_):
        pytest.fail("材料没有任何判断依据时应在第一阶段返回")

    reply = model(unexpected, coverage={"status": "missing", "missing_basis": "速度"}).reply(
        **arguments()
    )
    assert reply.coverage == "missing" and reply.sufficiency == "unknown" and "速度" in reply.text


def test_confirmed_text_on_a_page_with_an_unread_table_can_still_support_a_judgment():
    issue = {"name": "合成讲义", "page": 2, "kind": "table"}
    observed = []

    def inspect(request):
        payload = json.loads(request.content)
        spec = payload["response_format"]["json_schema"]
        current = json.loads(payload["messages"][-1]["content"])
        observed.append(spec["name"])
        assert current["reading_issues"] == [issue]
        assert "表格未核对的私有文字" not in request.content.decode()
        passage = current["passages"][0]
        assert (passage["name"], passage["page"], passage["text"]) == (
            "合成讲义",
            2,
            PAGE["text"],
        )
        if spec["name"] == "material_coverage":
            assert "readable_basis" in spec["schema"]["required"]
            assert spec["schema"]["properties"]["readable_basis"]["type"] == "boolean"
            result = {"status": "full", "missing_basis": "", "readable_basis": True}
        else:
            result = output()
        return httpx.Response(200, json=envelope(result))

    tutor = model(inspect, coverage=inspect)
    reply = tutor.reply(**arguments(reading_issues=[issue | {"raw": "表格未核对的私有文字"}]))
    assert observed == ["material_coverage", "teaching_suggestion"]
    assert reply.readable_basis and reply.sufficiency == "sufficient" and reply.support == [QUOTE]


@pytest.mark.parametrize(
    "coverage",
    [
        {"status": "full", "missing_basis": ""},
        {"status": "full", "missing_basis": "", "readable_basis": False},
        {"status": "full", "missing_basis": "", "readable_basis": "true"},
        {"status": "partial", "missing_basis": "未核对的推测", "readable_basis": True},
        {"status": "full", "missing_basis": "未核对的推测", "readable_basis": True},
    ],
)
def test_unconfirmed_reading_basis_returns_a_local_clarification_before_any_teaching(coverage):
    tutor = model(lambda _: pytest.fail("未确认可读依据时不能开始教学判读"), coverage=coverage)
    reply = tutor.reply(
        **arguments(reading_issues=[{"name": "合成讲义", "page": 2, "kind": "table"}])
    )
    assert reply.sufficiency == "unknown" and not reply.readable_basis
    assert reply.help_kind == "clarification" and not reply.support and not reply.citations
    assert not reply.transfer_prompt and not reply.evidence_quote
    assert "原页" in reply.text and "未核对的推测" not in reply.text
    assert reply.usage["total_tokens"] == 17


@pytest.mark.parametrize("depends_on_omitted_region", [False, True])
def test_many_reading_issues_keep_confirmed_text_usable_and_omitted_regions_unknown(
    depends_on_omitted_region,
):
    elsewhere = [
        {"name": "补充材料", "page": page, "kind": "table", "raw": "未确认的单元格"}
        for page in range(1, 1000)
    ]
    same_page = {"name": "合成讲义", "page": 2, "kind": "formula"}
    issues = [*elsewhere, same_page]
    observed = []
    goal = "解释补充材料第800页表中的数值" if depends_on_omitted_region else "解释速度是否发生变化"

    def inspect(request):
        payload = json.loads(request.content)
        spec = payload["response_format"]["json_schema"]
        current = json.loads(payload["messages"][-1]["content"])
        observed.append(spec["name"])
        detail = current["reading_issues"]
        assert 0 < len(detail) <= 24 and detail[0] == same_page
        assert all(item["page"] != 800 for item in detail)
        assert current["reading_issues_summary"] == {
            "complete_list": False,
            "omitted": len(issues) - len(detail),
        }
        assert "未确认的单元格" not in request.content.decode()
        if spec["name"] == "material_coverage":
            result = {
                "status": "full",
                "missing_basis": "",
                "readable_basis": not depends_on_omitted_region,
            }
        else:
            result = output()
        return httpx.Response(200, json=envelope(result))

    tutor = model(inspect, coverage=inspect)
    reply = tutor.reply(**arguments(goal=goal, reading_issues=issues))
    if depends_on_omitted_region:
        assert observed == ["material_coverage"] and reply.sufficiency == "unknown"
        assert not reply.readable_basis and not reply.citations and not reply.transfer_prompt
    else:
        assert observed == ["material_coverage", "teaching_suggestion"]
        assert (
            reply.sufficiency == "sufficient" and reply.support == [QUOTE] and reply.readable_basis
        )


def test_even_a_minimal_reading_summary_must_fit_the_context_before_a_request():
    def unexpected(_):
        pytest.fail("缺口摘要仍超出上下文预算时不能发给模型")

    tutor = model(unexpected, coverage=unexpected)
    reply = tutor.reply(
        **arguments(
            stage="transfer",
            history=[{"stage": "transfer", "prompt": "问" * 21760}],
            reading_issues=[{"name": "合成讲义", "page": 2, "kind": "formula"}],
        )
    )
    assert reply.sufficiency == "unknown" and not reply.usage


def test_empty_reading_issues_keep_the_standard_protocol_for_both_requests():
    responses = []

    def inspect(request):
        payload = json.loads(request.content)
        spec = payload["response_format"]["json_schema"]
        current = json.loads(payload["messages"][-1]["content"])
        responses.append(spec["name"])
        assert (
            "reading_issues" not in current and "readable_basis" not in spec["schema"]["required"]
        )
        if spec["name"] == "material_coverage":
            assert current["passages"] == [PAGE["text"]]
            result = {"status": "full", "missing_basis": ""}
        else:
            result = output()
        return httpx.Response(200, json=envelope(result))

    reply = model(inspect, coverage=inspect).reply(**arguments(reading_issues=[]))
    assert responses == ["material_coverage", "teaching_suggestion"]
    assert reply.sufficiency == "sufficient" and not reply.readable_basis


def test_both_model_requests_receive_the_short_table_with_headers_rows_and_units():
    tsv = "地点\t2024 (kg)\t2025 (kg)\nA\t17\t24\nB\t24\t31"
    table = {"id": "confirmed-table", "page": 3, "name": "收成记录", "text": tsv, "kind": "table"}
    observed = []

    def inspect(request):
        payload = json.loads(request.content)
        name = payload["response_format"]["json_schema"]["name"]
        current = json.loads(payload["messages"][-1]["content"])
        observed.append(name)
        assert current["passages"][0] == {
            "id": "p1",
            "page": 3,
            "name": "收成记录",
            "kind": "table",
            "text": tsv,
        }
        assert "kind" not in current["passages"][1]
        if name == "material_coverage":
            result = {"status": "full", "missing_basis": ""}
        else:
            result = output(answer_excerpt_id="a1", support=[{"passage_id": "p1", "quote": tsv}])
        return httpx.Response(200, json=envelope(result))

    reply = model(inspect, coverage=inspect).reply(
        **arguments(
            goal="核对 A 地 2025 年的收成",
            answer="A 地 2025 年的收成是 24 kg。",
            passages=[table, PAGE],
        )
    )
    assert observed == ["material_coverage", "teaching_suggestion"]
    assert reply.support == [{"passage_id": "confirmed-table", "quote": tsv}]


def test_teaching_wire_limits_excerpt_choices_to_current_answer():
    answer = "第一段。第二段。"

    def handler(request):
        payload = json.loads(request.content)
        schema = payload["response_format"]["json_schema"]["schema"]
        sent = json.loads(payload["messages"][-1]["content"])["answer"]
        assert sent == {"a1": "第一段。", "a2": "第二段。"}
        choices = schema["properties"].get("answer_excerpt_id", {}).get("enum")
        assert choices is not None and set(choices) == {*sent, ""}
        assert "evidence_quote" not in schema["properties"]
        return httpx.Response(200, json=envelope(output(answer_excerpt_id="a2")))

    reply = model(handler).reply(**arguments(answer=answer))
    assert reply.evidence_quote == "第二段。"
