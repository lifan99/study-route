"""Drive the production chat policy with chosen model decisions; HTTP recovery is tested separately."""

from collections import deque

import pytest

from study_route.runtime.contracts import StepInput
from study_route.runtime.gateway import Failure

TEXT = "试架不得在积水条件下启动。"
PASSAGE = {
    "id": "fixture:p",
    "passage_id": "fixture:p",
    "material_id": "fixture",
    "version": "v1",
    "page": 1,
    "name": "合成规程",
    "text": TEXT,
}
SCOPE = {
    "history": [],
    "memories": [],
    "editions": {"fixture": "v1"},
    "source_required": False,
    "source": None,
}


def plan(action, required=False, **fields):
    if action == "search":
        return {
            "action": "use_tool",
            "tool": "search_materials",
            "arguments": {"query": fields.pop("query")},
            "source_required": required,
            **fields,
        }
    return {"action": action, "source_required": required} | fields


def draft(text=TEXT, quote=TEXT):
    return {"text": text, "citations": [{"passage_id": "fixture:p", "quote": quote}]}


def review(*verdicts):
    return {
        "answers_question": True,
        "checks": [
            {"claim": i, "verdict": verdict, "sources": [0]} for i, verdict in enumerate(verdicts)
        ],
    }


class Script:
    enabled = True
    route_id = "fixture"

    def __init__(self, outputs):
        self.outputs = deque(outputs)
        self.packets = []

    def stage(self, stage, packet, *, max_tokens, before_send, on_usage):
        before_send()
        self.packets.append((stage, packet))
        on_usage({"completion_tokens": 1})
        return self.outputs.popleft()


class Steps:
    def __init__(self, *outputs, hits=()):
        from study_route.activities.chat_turn import ChatGateway

        self.model_api = Script(outputs)
        from dataclasses import replace

        from study_route.tools.searches import chat_tool_catalog

        class Gate(ChatGateway):
            def search(gate, db, pid, editions, query):
                self.queries.append(query)
                return self.hits.popleft()

        gate = Gate(model=self.model_api)
        # Exercise the original pure policy against its own decoder and limits.
        # Protocol 3 reopens the real ledger for verification in test_general_agent_flow.
        self.ports = replace(
            gate, tool_protocol_version=2, tool_catalog=chat_tool_catalog(gate, None, protocol=2)
        )
        self.cache, self.queries, self.visible = {}, [], []
        self.hits = deque(hits)

    def plan_state(self):
        from study_route.runtime.gateway import PlanState

        return PlanState(self.editions, 2 - len(self.queries), len(self.visible), 0, 0)

    def plan_checkpoints(self):
        return [value for key, value in self.cache.items() if key.startswith("plan.")]

    def local_slots(self):
        return [{"step": key} for key in self.cache if key.startswith("search.")]

    def checkpoint(self, step):
        return self.cache.get(step)

    def call_state(self, step):
        return {"state": "completed", "attempts": 1} if step in self.cache else None

    def model(self, step, invoke, *, max_tokens=None):
        if step not in self.cache:
            self.cache[step] = invoke(
                self.visible,
                max_tokens=max_tokens,
                before_send=lambda: None,
                on_usage=lambda _: None,
            )
        return self.cache[step]

    def local(self, step, start):
        if step not in self.cache:
            rows = start(None, "fixture", self.editions)
            self.visible.extend(row for row in rows if row not in self.visible)
            self.cache[step] = True
        return self.visible

    def passages(self):
        return self.visible


def run(steps, *, answer=None, **scope):
    from study_route.activities.chat_turn import decide_tools

    frozen = SCOPE | scope
    steps.editions = frozen["editions"]
    return decide_tools(steps, StepInput("解释所问事项", answer), frozen)


def test_selected_general_question_can_answer_without_searching():
    steps = Steps(plan("answer"), {"text": "可以分两步理解。", "citations": []})
    result = run(steps)
    assert result.reply["text"] == "可以分两步理解。"
    assert steps.queries == []
    assert [s for s, _ in steps.model_api.packets] == ["plan", "answer"]


def test_a_source_obligation_cannot_be_relaxed_by_a_later_decision():
    steps = Steps(plan("clarify", True, question="想核对哪种条件？"), plan("answer"))
    assert run(steps).question == "想核对哪种条件？"
    result = run(steps, answer="启动条件。")
    assert "依据" in result.reply["text"] and not result.reply["citations"]
    assert [s for s, _ in steps.model_api.packets] == ["plan", "plan"]


def test_supplement_with_no_new_passages_keeps_the_first_quote_and_query():
    steps = Steps(
        plan("search", True, query="试架"),
        plan("search", True, query="积水条件"),
        plan("answer"),
        draft(),
        review("supported"),
        hits=[[PASSAGE], []],
    )
    result = run(steps)
    assert steps.queries == ["试架", "积水条件"]
    assert result.reply["text"] == TEXT
    assert result.reply["citations"][0]["quote"] == TEXT
    assert steps.model_api.packets[-1][1]["claims"] == [TEXT]


def test_scope_requires_evidence_even_if_the_planner_says_general():
    steps = Steps(plan("answer"))
    result = run(steps, source_required=True)
    assert "依据" in result.reply["text"] and not result.reply["citations"]


def test_contradicted_claim_does_not_escape_even_with_a_genuine_negative_quote():
    steps = Steps(
        plan("search", True, query="试架"),
        plan("answer"),
        draft("试架可以在积水中启动。"),
        review("contradicted"),
        hits=[[PASSAGE]],
    )
    result = run(steps)
    assert not result.reply["citations"] and "试架可以" not in result.reply["text"]


def test_invalid_quote_is_checked_before_verification():
    steps = Steps(
        plan("search", True, query="试架"),
        plan("answer"),
        draft(quote="可在积水中启动"),
        hits=[[PASSAGE]],
    )
    publication = run(steps)
    assert not publication.reply["citations"]
    assert [s for s, _ in steps.model_api.packets] == ["plan", "plan", "answer"]


def test_repeated_query_in_a_new_step_spends_a_second_search_and_keeps_first_hit():
    steps = Steps(
        plan("search", True, query="试架"),
        plan("search", True, query=" 试架 "),
        plan("answer"),
        draft(),
        review("supported"),
        hits=[[PASSAGE], []],
    )
    assert run(steps).reply["text"] == TEXT
    assert steps.queries == ["试架", "试架"]


def test_unknown_decision_schema_cannot_drive_a_tool():
    steps = Steps({"action": "web", "source_required": False})
    with pytest.raises(Failure, match="model_output_invalid"):
        run(steps)


def test_implicit_history_with_a_citation_allows_an_unrelated_general_reply():
    steps = Steps(plan("answer"), {"text": "影子来自光线被遮挡。", "citations": []})
    steps.visible = [PASSAGE]
    result = run(steps, history=[{"prompt": "问试架", "reply": TEXT}])
    text, refs = steps.ports.result(result.reply, steps.visible)
    assert text == "影子来自光线被遮挡。" and refs == []
    assert not steps.queries
    assert steps.model_api.packets[-1][1]["passages"] == []


def test_a_partial_answer_publishes_its_verified_claim_and_the_remaining_limitation():
    steps = Steps(plan("answer", True), draft() | {"partial": True}, review("supported"))
    steps.visible = [PASSAGE]
    result = run(steps, source_required=True)
    assert TEXT in result.reply["text"] and "缺少" in result.reply["text"]
    assert result.reply["citations"] == [{"passage_id": "fixture:p", "quote": TEXT}]


def test_mixed_supported_and_contradicted_sentences_publish_only_verified_text():
    steps = Steps(
        plan("answer", True),
        draft(TEXT + "试架可以在雨后立即启动。"),
        review("supported", "contradicted"),
    )
    steps.visible = [PASSAGE]
    result = run(steps, source_required=True)
    assert TEXT in result.reply["text"] and "可以在雨后" not in result.reply["text"]
    assert "缺少" in result.reply["text"] and result.reply["citations"]


def test_conflicting_records_keep_both_sources_with_their_own_claims():
    other = PASSAGE | {
        "id": "fixture:q",
        "passage_id": "fixture:q",
        "text": "第二组记录允许在积水条件下试启。",
    }
    claims = ["第一组记录禁止在积水时启动。", "第二组记录允许在积水时试启。"]
    refs = [{"passage_id": row["id"], "quote": row["text"]} for row in (PASSAGE, other)]
    steps = Steps(
        plan("answer", True),
        {"text": "".join(claims), "citations": refs},
        {
            "answers_question": True,
            "checks": [{"claim": i, "verdict": "supported", "sources": [i]} for i in range(2)],
        },
    )
    steps.visible = [PASSAGE, other]
    result = run(steps, source_required=True)
    text, published = steps.ports.result(result.reply, steps.visible)
    assert text == "".join(claims)
    assert [(ref["passage_id"], ref["quote"]) for ref in published] == [
        (row["id"], row["text"]) for row in (PASSAGE, other)
    ]
    assert steps.model_api.packets[-1][1]["claims"] == claims


@pytest.mark.parametrize(
    "checks",
    [
        [{"claim": 0, "verdict": "supported", "sources": [1]}],
        [{"claim": 0, "verdict": "supported", "sources": [0]}] * 2,
        [],
    ],
)
def test_invalid_review_cannot_publish_a_source_claim(checks):
    steps = Steps(plan("answer", True), draft(), {"answers_question": True, "checks": checks})
    steps.visible = [PASSAGE]
    with pytest.raises(Failure, match="model_output_invalid"):
        run(steps, source_required=True)


def test_clicked_original_is_scoped_to_its_seed_even_if_plan_requests_more():
    steps = Steps(plan("search", True, query="另一组资料"), draft(), review("supported"))
    steps.visible = [PASSAGE]
    result = run(steps, source={"passage_id": PASSAGE["id"]})
    assert result.reply["text"] == TEXT
    assert not steps.model_api.packets[0][1]["tools"] and not steps.queries


def test_a_clicked_paragraph_excludes_another_paragraph_even_within_same_edition():
    other = PASSAGE | {"id": "fixture:q", "passage_id": "fixture:q", "text": "无关合成段。"}
    steps = Steps(
        plan("answer", True),
        {
            "text": "无关合成段。",
            "citations": [{"passage_id": "fixture:q", "quote": "无关合成段。"}],
        },
        review("supported"),
    )
    steps.visible = [PASSAGE, other]
    result = run(steps, source={"passage_id": PASSAGE["id"]})
    assert all(
        [p["id"] for p in packet["passages"]] == [PASSAGE["id"]]
        for _, packet in steps.model_api.packets
    )
    assert result.completion_reason == "unverified_evidence" and not result.reply["citations"]


def test_a_tutoring_question_wait_replays_the_actual_neutral_question():
    from study_route.activities.jobs import request_clarification

    proposed = "合成答案选乙，想知道解法么？"
    _, neutral = request_clarification()
    steps = Steps(
        plan("clarify", question=proposed),
        plan("answer"),
        {"text": "先澄清概念。", "citations": []},
    )
    card = {"prompt": "合成练习"}
    assert run(steps, question=card).question == neutral["text"]
    run(steps, question=card, answer="概念的含义。")
    clarification = steps.model_api.packets[-1][1]["clarification"]
    assert clarification == {"question": neutral["text"], "answer": "概念的含义。"}


def test_prior_quotes_are_filtered_against_the_exact_outgoing_source_window():
    valid = {"passage_id": PASSAGE["id"], "quote": TEXT}
    steps = Steps(plan("answer", True), draft(), review("supported"))
    steps.visible = [PASSAGE, PASSAGE | {"id": "other", "text": "另一段也是合成材料。"}]
    run(
        steps,
        source={"passage_id": PASSAGE["id"]},
        previous_quotes=[
            valid,
            {"passage_id": PASSAGE["id"], "quote": "已不存在的句子。"},
            {"passage_id": "other", "quote": "另一段也是合成材料。"},
        ],
    )
    assert all(packet["previous_quotes"] == [valid] for _, packet in steps.model_api.packets)


def test_clarified_question_survives_search_and_replay_without_a_second_rewrite():
    wait = "要核对哪台试架的启动条件？"
    reply = "东岸试架。"
    resolved = "东岸试架的启动条件是什么？"
    steps = Steps(
        plan("clarify", True, question=wait),
        plan("search", True, query="东岸 试架", resolved_question=resolved),
        plan("answer", True, resolved_question="另一台试架的启动条件是什么？"),
        draft(),
        review("supported"),
        hits=[[PASSAGE]],
    )

    assert run(steps).question == wait
    assert not steps.queries
    assert run(steps, answer=reply).reply["text"] == TEXT
    assert run(steps, answer=reply).reply["text"] == TEXT

    packets = steps.model_api.packets
    assert [stage for stage, _ in packets] == ["plan", "plan", "plan", "answer", "verify"]
    assert steps.queries == ["东岸 试架"]
    assert "resolved_question" not in packets[0][1]
    assert "resolved_question" not in packets[1][1]
    assert {p["resolved_question"] for _, p in packets[2:]} == {resolved}
    assert all(p["clarification"] == {"question": wait, "answer": reply} for _, p in packets[1:])
    assert all(p["prompt"] == "解释所问事项" for _, p in packets)


def test_unanswered_question_cannot_be_rewritten_as_user_confirmed_scope():
    steps = Steps(
        plan("answer", resolved_question="只看东岸试架"),
        {"text": "可以分两步理解。", "citations": []},
    )
    assert run(steps).reply["text"] == "可以分两步理解。"
    assert "resolved_question" not in steps.model_api.packets[-1][1]


def test_complete_review_with_no_supported_claims_is_still_insufficient():
    steps = Steps(plan("answer", True), draft(), review("unknown"))
    steps.visible = [PASSAGE]
    result = run(steps, source_required=True)
    assert result.completion_reason == "unverified_evidence"
    assert result.reply["citations"] == []


def test_closing_quote_stays_with_claim_without_swallowing_the_next_sentence():
    from study_route.activities.chat_support import answer_claims

    assert answer_claims(
        "讲义说：“厚度为 10 mm。”也不得用水。 The manual says “stop.” Do not resume."
    ) == [
        "讲义说：“厚度为 10 mm。”",
        "也不得用水。",
        "The manual says “stop.”",
        "Do not resume.",
    ]


@pytest.mark.parametrize("outcome", ["partial", "insufficient"])
def test_planner_stop_after_empty_followup_still_lets_writer_read_the_first_result(outcome):
    answer = draft() | {"partial": True} if outcome == "partial" else {"kind": "insufficient"}
    steps = Steps(
        plan("search", True, query="试架"),
        plan("search", True, query="未记录持续时间"),
        plan("insufficient", True),
        answer,
        *([review("supported")] if outcome == "partial" else []),
        hits=[[PASSAGE], []],
    )
    result = run(steps, answer_policy="review")
    assert steps.queries == ["试架", "未记录持续时间"]
    assert steps.model_api.packets[3][0] == "answer"
    assert steps.model_api.packets[3][1]["passages"] == [{"id": PASSAGE["id"], "text": TEXT}]
    assert bool(result.reply["citations"]) == (outcome == "partial")
    if outcome == "partial":
        assert TEXT in result.reply["text"] and "缺少" in result.reply["text"]
    else:
        assert result.completion_reason == "missing_evidence"


def test_planner_stop_with_no_passages_does_not_start_an_answer_model():
    steps = Steps(plan("search", True, query="无结果"), plan("insufficient", True), hits=[[]])
    result = run(steps, answer_policy="review")
    assert result.completion_reason == "missing_evidence"
    assert [stage for stage, _ in steps.model_api.packets] == ["plan", "plan"]


def test_table_supplies_sheet_as_context_not_as_quotable_text():
    sheet = PASSAGE | {
        "locator": {"kind": "sheet", "sheet": "温度", "label": "第 3 行", "range": "A1:C3"},
        "name": "未发送的文件名",
    }
    steps = Steps(plan("answer", True), draft(), review("supported"))
    steps.visible = [sheet]
    result = run(steps, source_required=True)
    assert result.reply["citations"][0]["quote"] == TEXT
    assert all(
        packet["passages"] == [{"id": PASSAGE["id"], "text": TEXT, "sheet": "温度"}]
        for _, packet in steps.model_api.packets
    )


def test_already_admitted_review_is_replayed_with_the_old_claim_numbering():
    text = f"规程原话是：“{TEXT}”"
    steps = Steps(plan("answer", True), draft(text), review("supported", "supported"))
    steps.visible = [PASSAGE]
    result = run(steps, source_required=True)
    assert result.reply["text"] == text
    assert steps.model_api.packets[-1][1]["claims"] == [f"规程原话是：“{TEXT}", "”"]
