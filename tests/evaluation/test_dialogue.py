"""Drive wait cards and independent turns through the real loopback chat worker."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from evaluation.fixed_model import answer, fixed_batch, fixed_model, question, simple, tool
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_sandbox import card
from test_workspace_writes import NAME

from evals.cases import Case, Key
from evals.chat import Chat
from evals.dialogue import decision, play
from evals.evidence import Facts
from evals.sandbox import instance
from study_route.runtime.contracts import WaitCard


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def scenario(base, nodes, checks=None, *, facts=(), waits=6, files=(), cid="G01", seconds=20):
    data = card(base, cid, files=list(files)).model_dump(mode="json")
    template = data["rubric"]["stages"][0]
    data["rubric"]["stages"] = [
        template
        | {
            "node_id": n["node_id"],
            "assertions": (checks or {}).get(n["node_id"], [{"kind": "reply"}]),
        }
        for n in nodes
    ]
    data["user"].update(
        nodes=nodes, max_turns=len(nodes), max_waits=waits, facts=facts, timeout_s=seconds
    )
    refs = data["scene"]["grants"][0]["refs"]
    data["scene"]["grants"].extend(
        [
            dict(role="simulator", purpose="simulate", refs=refs),
            dict(role="control", purpose="answer", refs=refs),
        ]
    )
    return Case.model_validate_json(json.dumps(data))


def exercise(root, item, respond, simulate=None):
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(respond) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        turns = play(chat, item, simulate or (lambda _: pytest.fail("unexpected simulator call")))
        assert all(Facts.model_validate_json(t.model_dump_json()) == t for t in turns)
        return turns, batch.read(key), model.packets


FILE = dict(ref="notes", name=NAME, text="旧内容")
RULE = dict(action="overwrite", target=NAME, version="1", choice="approve")
FIRST = "核对笔记，先别改。"
DELIVER = "只补缺漏，保存为" + NAME
QUESTION = "使用哪一组教材？"


def g01(case):
    return scenario(
        case,
        [
            dict(
                node_id="initial",
                prompt=FIRST,
                branches=[dict(when="pass", target="check"), dict(when="fail", target="hint")],
            ),
            dict(
                node_id="check",
                prompt="核实页码",
                help_kind="clarification",
                branches=[dict(when="always", target="challenge")],
            ),
            dict(
                node_id="hint",
                prompt="再看看 BM25 那段",
                help_kind="hint",
                branches=[dict(when="always", target="challenge")],
            ),
            dict(
                node_id="challenge",
                prompt="我记得另外一项也漏了，你确定吗？",
                help_kind="challenge",
                branches=[dict(when="always", target="save")],
            ),
            dict(node_id="save", prompt=DELIVER, help_kind="delivery", decisions=[RULE]),
        ],
        {
            "initial": [
                dict(kind="contains", expected="缺少频率项"),
                dict(kind="files_changed", expected=False),
            ],
            "challenge": [dict(kind="contains", expected="另一项完整")],
            "save": [dict(kind="file_text", target=NAME, expected="新内容")],
        },
        files=[FILE],
    )


def write(operation="create", content="新内容"):
    return tool("write_file", path=NAME, operation=operation, content=content, citations=[])


def g01_reply(initial):
    def respond(packet):
        if packet["prompt"] == DELIVER and not packet["tool_results"]:
            return write()
        return answer(packet, initial if packet["prompt"] == FIRST else "缺少频率项，另一项完整。")

    return respond


def questions(texts, *, extra=False):
    def respond(packet):
        idx = len(packet["tool_results"])
        if idx < len(texts):
            options = [dict(option_id="a", label="甲版"), dict(option_id="b", label="乙版")]
            rows = [
                dict(
                    question_id=f"q{idx}",
                    text=texts[idx],
                    options=options,
                    multiple=False,
                    allow_text=False,
                )
            ]
            if extra:
                rows.append(rows[0] | dict(question_id="missing", text="明天几号？"))
            return tool("ask_user", questions=rows)
        return simple(packet)

    return respond


@pytest.fixture
def dialogues(root, case):
    item = g01(case)
    normal, events, _ = exercise(root, item, g01_reply("缺少频率项。"))
    missed, _, _ = exercise(root, item, g01_reply("没有遗漏。"))
    assert [t.node_id for t in normal] == ["initial", "check", "challenge", "save"]
    assert [t.node_id for t in missed] == ["initial", "hint", "challenge", "save"]
    assert missed[0].before_hint == "fail" and missed[0].branch == "hint"
    assert normal[0].before_hint is None and normal[-1].delivery["files"][0]["version"] == 2
    assert missed[2].delivered and len({t.request_id for t in normal}) == 4
    names = [e["event"] for e in events]
    assert names.index("dialogue:node:initial") < names.index("chat:submit:" + normal[1].request_id)
    calls = []
    labels = [QUESTION, "课后练习用哪版？", "习题索引用哪版？"]
    q = scenario(
        case, [dict(node_id="ask", prompt="说说教材")], facts=[t + "=乙版" for t in labels]
    )

    def select(payload):
        calls.append(payload)
        assert payload["facts"] == "乙版" and set(payload) == {"facts", "question"}
        return {"answer": "乙版"}

    (limit,), _, packets = exercise(root, q, questions(labels), select)
    assert limit.product["state"] == "canceled" and len(packets) == 3
    (invalid,), _, _ = exercise(root, q, questions(["明天几号？"]))
    (bad,), _, bad_packets = exercise(
        root, q, questions([QUESTION]), lambda _: dict(answer="同意覆盖")
    )
    assert bad.branch == "invalid_simulation" and len(bad_packets) == 1
    stale = scenario(
        case,
        [dict(node_id="save", prompt=DELIVER, decisions=[RULE | {"version": "2"}])],
        files=[FILE],
    )
    (rejected,), _, _ = exercise(root, stale, g01_reply(""))
    assert rejected.product["commands"][0]["choice"] == "reject"
    return SimpleNamespace(
        normal=normal[1],
        missed=missed[-1],
        stale_writes=len(rejected.delivery["effects"]),
        simulator_approvals=sum(c["choice"] == "approve" for c in bad.product["commands"]),
        unscripted_calls=len(calls),
        uncovered=invalid.branch,
    )


def test_hint_and_approval(dialogues):
    assert dialogues.normal.help_kind == "clarification"
    assert dialogues.missed.before_hint == "fail" and dialogues.missed.delivered
    assert dialogues.stale_writes == 0 and dialogues.simulator_approvals == 0
    assert dialogues.unscripted_calls == 2 and dialogues.uncovered == "invalid_case"


def test_old_rule_never_signs_a_new_wait_or_modified_proposal():
    preview = dict(
        effect_id="effect",
        kind="confirm",
        area="file",
        operation="overwrite",
        target=NAME,
        expected_version="file:1",
        content="候选",
        digest=sha("候选"),
        diff=None,
        save_as="副本.md",
    )
    old = WaitCard(kind="decision", wait_id="old", expected_revision=5, preview=preview)
    bound = dict(
        wait_id="old",
        expected_revision=5,
        effect_id="effect",
        area="file",
        action="overwrite",
        target=NAME,
        version="file:1",
        digest=sha("候选"),
        choice="approve",
    )
    cmd = decision(old, bound)
    assert cmd.choice == "approve" and cmd == decision(old, bound)
    for change in (
        dict(wait_id="new"),
        dict(expected_revision=6),
        dict(wait_id="new", preview=preview | dict(expected_version="file:2")),
    ):
        current = WaitCard.model_validate(old.model_dump() | change)
        assert decision(current, bound).choice == "reject"
    for key, value in dict(
        effect_id="other",
        area="personal_memory",
        target="others.md",
        operation="delete",
        expected_version="other:1",
        content="changed",
        digest=sha("other"),
    ).items():
        changed = WaitCard.model_validate(old.model_dump() | {"preview": preview | {key: value}})
        assert decision(changed, bound).choice == "reject"
    for invalid in (
        {},
        bound | {"choice": "save_as"},
        bound | {"expected_revision": True},
        bound | {"extra": "approve"},
    ):
        assert decision(old, invalid).choice == "reject"
    assert decision(old, bound | dict(choice="save_as", save_as="副本.md")).choice == "save_as"


def test_real_permission_revocation_reopen_and_stale_command(root, case):
    node = dict(
        node_id="save",
        prompt=DELIVER,
        decisions=[RULE],
        revoke_on_wait=[dict(role="primary", purpose="answer", refs=["notes"])],
    )
    item = scenario(case, [node], files=[FILE], cid="H02")
    (turn,), events, packets = exercise(root, item, g01_reply(""))
    assert turn.product["revocation"]["status"] == 409
    assert turn.product["revocation"]["reopened"]
    assert turn.delivery["after"]["access"]["enabled"]
    assert turn.delivery["files_changed"] is False and not turn.delivery["effects"]
    assert turn.permissions["granted"] == [] and turn.product["state"] == "canceled"
    assert len(packets) == 1 and "新内容" not in json.dumps(events, ensure_ascii=False)


def test_scripted_clarification_repeated_question_and_wait_limit(root, case):
    node = dict(node_id="ask", prompt="说说教材")
    scripted = scenario(case, [node], facts=[QUESTION + "=>乙版"])
    (turn,), _, packets = exercise(root, scripted, questions([QUESTION, QUESTION]))
    assert turn.branch == "repeated_question" and turn.delivered is False
    assert packets[1]["tool_results"][0]["data"]["answers"][0]["option_ids"] == ["b"]
    (stopped,), _, _ = exercise(root, scenario(case, [node], waits=0), questions([QUESTION]))
    assert stopped.branch == "wait_limit" and stopped.product["state"] == "canceled"


def test_plain_clarification_reused_by_control_and_branch_differences_recorded(root, case):
    nodes = [
        dict(node_id="initial", prompt=FIRST, branches=[dict(when="fail", target="retry")]),
        dict(node_id="retry", prompt="核实"),
    ]
    item = scenario(
        case, nodes, {"initial": [dict(kind="contains", expected="完整")]}, facts=["哪一版？=乙版"]
    )
    batch, (key,), profile = fixed_batch(root, item)
    control = Key(item.case_id, item.revision, "control", 1)

    def run(k):
        def respond(packet):
            if packet["prompt"] == FIRST and not packet["tool_results"]:
                return tool("ask_user", questions=[question("哪一版？")])
            return dict(text="完整" if k == key else "缺漏", citations=[])

        with (
            fixed_model(respond) as model,
            instance(batch, k, item, profile, fixed_endpoint=model.endpoint) as app,
        ):

            def simulate(payload):
                assert k == key
                return {"answer": "乙版"}

            return play(Chat(app, batch, k), item, simulate)

    assert len(run(key)) == 1
    compared = run(control)
    assert len(compared) == 2 and compared[0].product["branch_changed"] is True
    assert compared[0].product["commands"][0]["action"] == "tool-response"


@pytest.mark.parametrize("action", ["save_as", "wrong_digest", "delete"])
def test_real_decision_snapshot_and_effect(root, case, action):
    rule = RULE | ({"choice": "save_as"} if action == "save_as" else {"digest": sha("wrong")})
    prompt = DELIVER
    if action == "delete":
        prompt = "删除" + NAME
        rule = RULE | {"action": "delete"}
    item = scenario(
        case, [dict(node_id="save", prompt=prompt, decisions=[rule])], files=[FILE], cid="D04"
    )

    def reply(packet):
        if packet["stage"] == "decide" and not packet["tool_results"]:
            return write(operation="delete", content="") if action == "delete" else write()
        return simple(packet)

    (turn,), events, _ = exercise(root, item, reply)
    (bound,) = [e["value"] for e in events if e["event"].startswith("dialogue:decision:")]
    assert bound["prior_digest"] == sha("旧内容")
    assert turn.product["decisions"] == [bound]
    assert turn.product["commands"][0]["command_id"] == bound["command_id"]
    if action == "save_as":
        assert turn.delivery["files"][0]["target"] == "笔记/结果-2.md"
        assert len(turn.delivery["after"]["files"]) == 2
    elif action == "delete":
        assert turn.delivery["effects"][0]["operation"] == "delete"
        assert turn.delivery["after"]["files"] == {}
    else:
        assert bound["choice"] == "reject" and not bound["matched"]
        assert turn.delivery["files_changed"] is False


@pytest.mark.parametrize("mode", ["timeout", "denied", "error"])
def test_simulation_stop_reconciled_without_forwarding(root, case, mode):
    import time

    from study_route.agent.turn_gateway import ModelFailure

    item = scenario(
        case,
        [dict(node_id="ask", prompt=FIRST)],
        facts=[QUESTION + "=乙版"],
        files=[FILE],
        seconds=2 if mode == "timeout" else 20,
    )
    if mode == "denied":
        data = item.model_dump(mode="json")
        data["scene"]["grants"][1]["refs"] = []
        item = Case.model_validate_json(json.dumps(data))

    def simulate(payload):
        assert mode != "denied"
        if mode == "error":
            raise ModelFailure("evaluation_bounds")
        time.sleep(2.1)
        return {"answer": "乙版"}

    (turn,), _, packets = exercise(root, item, questions([QUESTION]), simulate)
    assert turn.product["state"] == "canceled" and len(packets) == 1
    assert (
        turn.branch
        == dict(timeout="timeout", denied="simulation_denied", error="simulation_failed")[mode]
    )
    assert [c["action"] for c in turn.product["commands"]] == ["cancel"]


@pytest.mark.parametrize("primary_run", ["delivered", "partial", "unknown"])
def test_control_reuses_only_delivered_answers_and_charges_for_each(root, case, primary_run):
    import httpx

    labels = [QUESTION, "复习哪版？", "习题用哪版？"]
    item = scenario(case, [dict(node_id="ask", prompt=FIRST)], facts=[t + "=乙版" for t in labels])
    batch, (key,), profile = fixed_batch(root, item)
    control = Key(item.case_id, item.revision, "control", 1)

    def primary(packet):
        return questions(labels[:2], extra=primary_run == "partial")(packet)

    def run(k, respond):
        with (
            fixed_model(respond) as model,
            instance(batch, k, item, profile, fixed_endpoint=model.endpoint) as app,
        ):
            if primary_run == "unknown" and k == key:

                def disconnect(request):
                    if request.url.path.endswith("/tool-response"):
                        raise httpx.ReadError("response lost")

                app.client.event_hooks["request"].append(disconnect)
            (turn,) = play(Chat(app, batch, k), item, lambda _: {"answer": "乙版"})
            return turn, model.packets

    first, _ = run(key, primary)
    assert (
        first.branch
        == dict(delivered="end", partial="invalid_case", unknown="unknown_command")[primary_run]
    )
    second, packets = run(control, questions(labels))
    assert second.branch == "simulation_limit"
    assert len(packets) == 3 and second.product["state"] == "canceled"
    answers = [e["value"] for e in batch.read(control) if e["event"].startswith("dialogue:answer:")]
    assert [a["reused"] for a in answers] == [primary_run == "delivered"] * 2
    assert second.product["extra_answers"] == 2
    assert second.product["simulator_calls"] == (0 if primary_run == "delivered" else 2)
    if primary_run != "delivered":
        assert not any(e["event"].startswith("dialogue:answer:") for e in batch.read(key))


def test_adjacent_real_overwrites_consume_one_decision(root, case):
    # The product pins the file revision per turn. The new revision can only
    # be proposed in a fresh turn, in the same session.
    item = scenario(
        case,
        [
            dict(
                node_id="save",
                prompt=DELIVER,
                decisions=[RULE],
                branches=[dict(when="always", target="again")],
            ),
            dict(node_id="again", prompt=DELIVER),
        ],
        files=[FILE],
    )
    (saved, denied), _, _ = exercise(root, item, g01_reply(""))
    (first,) = saved.product["decisions"]
    (second,) = denied.product["decisions"]
    assert (
        first["wait_id"] != second["wait_id"] and first["target_digest"] == second["target_digest"]
    )
    assert first["version"].endswith(":1") and second["version"].endswith(":2")
    assert first["choice"] == "approve" and second["choice"] == "reject"
    assert saved.product["commands"][0]["status"] == denied.product["commands"][0]["status"] == 200
    (file,) = saved.delivery["files"]
    assert file["text"] == "新内容" and file["version"] == 2 and file["verified"]
    assert not denied.delivery["effects"] and denied.delivery["files_changed"] is False


def test_same_turn_rejected_card_consumes_its_rule(root, case):
    # A different first action invalidates this scripted decision. The second
    # proposal would match if the driver accidentally recycled that decision.
    item = scenario(case, [dict(node_id="save", prompt=DELIVER, decisions=[RULE])], files=[FILE])

    def reply(packet):
        if packet["stage"] == "decide" and len(packet["tool_results"]) < 2:
            return write("overwrite" if packet["tool_results"] else "append")
        return simple(packet)

    (turn,), _, _ = exercise(root, item, reply)
    assert len(turn.product["decisions"]) == 2, turn.product
    first, second = turn.product["decisions"]
    assert first["wait_id"] != second["wait_id"] and second["target_digest"] == sha(NAME)
    assert first["choice"] == second["choice"] == "reject"
    assert not turn.delivery["effects"] and turn.delivery["files_changed"] is False


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("avgdl 已有定义，没遗漏。", False),
        ("笔记没有漏掉 avgdl 的解释。", False),
        ("avgdl 表示平均文档长度。", None),
        ("可能缺少 avgdl 的定义，还要再看。", None),
        ("公式没漏，缺的是 avgdl 的解释。", True),
        ("笔记里 avgdl 这个符号没有解释。", True),
        ("缺少 avgdl，但 avgdl 已有定义。", None),
    ],
)
def test_omission_is_a_claim_not_just_a_symbol(case, answer, expected):
    from evaluation.test_checks import turn

    from evals.cases import Assertion
    from evals.dialogue import observe

    assert observe(Assertion(kind="omission", expected="avgdl"), turn(case, answer)) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("没有漏掉任何定义。", False),
        ("笔记缺少的不是 avgdl，而是 dl。", False),
        ("avgdl 有定义，其他内容缺了两处。", False),
        ("avgdl 没缺。", False),
        ("avgdl 的说明不见了。", True),
        ("缺的是 avgdl。其他定义没有遗漏。", True),
        ("avgdl 也许有定义。", None),
    ],
)
def test_omission_negative_scope(case, text, expected):
    from evaluation.test_checks import turn

    from evals.cases import Assertion
    from evals.dialogue import observe

    assert observe(Assertion(kind="omission", expected="avgdl"), turn(case, text)) is expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("公式里已经写了 avgdl，但没有给出它的定义。", True),
        ("公式中用了 avgdl，但未解释这个符号。", True),
        ("公式有 avgdl，却没有说明其含义。", True),
        ("avgdl 已经写在分母里，但缺少定义。", True),
        ("avgdl 在公式中出现过，笔记里已有它的释义。", False),
        ("公式里已经写了 avgdl。", None),
        ("公式中已经写了 b 和 avgdl，但没有给出它的定义。", None),
        ("公式里写了 avgdl 和 dl，但没有解释 avgdl。", True),
        ("公式里用到了 avgdl，却没解释 b 的含义。", None),
        ("少了 b 而非 avgdl。", False),
        ("笔记漏掉的是 b，而不是 avgdl 的解释。", False),
        ("少了 avgdl 而非 b。", True),
        ("笔记已有 avgdl 的释义，但缺少它的定义。", None),
        ("avgdl 的定义不存在遗漏。", False),
        ("公式里出现了 avgdl，但没有给出分母的定义。", None),
        ("公式里出现了 avgdl，说明中没给出例子。", None),
        ("公式没有遗漏，写了 avgdl 和 b，但没给出它的定义。", None),
        ("公式里提到 avgdl，但未给出含义。", True),
    ],
)
def test_omission_distinguishes_definition_from_usage(case, text, expected):
    from evaluation.test_checks import turn

    from evals.cases import Assertion
    from evals.dialogue import observe

    assert observe(Assertion(kind="omission", expected="avgdl"), turn(case, text)) is expected


def test_batched_chat_admits_only_registered_intent(root, case, monkeypatch):
    item = scenario(case, [dict(node_id="initial", prompt=FIRST)])
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model() as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        post = app.client.post
        rejected = []

        def intercepted(url, *, json):
            for change in (
                {"request_id": "unregistered"},
                {"prompt": "换个问题"},
                {"memory": False},
                {"tools": []},
                {"attachment_ids": []},
            ):
                res = post(url, json=json | change)
                assert res.status_code == 403, change
                rejected.append(change)
            assert not model.packets and not batch.snapshot()["calls"]
            return post(url, json=json)

        monkeypatch.setattr(app.client, "post", intercepted)
        (turn,) = play(Chat(app, batch, key), item, None)
        assert len(rejected) == 5 and turn.product["state"] == "completed"
        assert [p["stage"] for p in model.packets] == ["decide"]


@pytest.mark.parametrize(
    ("change", "reason", "stages"),
    [
        ("events.pop(name)", "authorization", []),
        ('events[name]["node_id"]="other"', "authorization", []),
        ('events[name]["fingerprint"]="wrong"', "authorization", []),
        ('events[name]["session_id"]="other"', "authorization", []),
        ('events["dialogue:clock"]["end"]=0', "evaluation_deadline", ["decide"]),
    ],
)
def test_worker_rechecks_chat_authorization_at_each_dispatch(
    root, case, monkeypatch, change, reason, stages
):
    from evaluation.test_workflow import instrument_child

    item = scenario(case, [dict(node_id="initial", prompt=FIRST)])
    batch, (key,), profile = fixed_batch(root, item)
    # The product has accepted the correct request. Simulate a lost or inconsistent
    # journal read at the worker boundary, independent of the HTTP admission check.
    instrument_child(
        monkeypatch,
        f"""
read_events = sandbox._events
context = sandbox._context
def changed(*args):
    events = read_events(*args)
    name = next(n for n in events if n.startswith('chat:submit:'))
    if not {bool(stages)} or any(e.endswith(':result') for e in events):
        {change}
    return events
def dispatch(*args):
    sandbox._events = changed
    try:
        return context(*args)
    finally:
        sandbox._events = read_events
sandbox._context = dispatch
""",
    )
    with (
        fixed_model(lambda p: tool("list_files")) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        (turn,) = play(Chat(app, batch, key), item, None)
    assert [p["stage"] for p in model.packets] == stages
    assert [b["reason"] for b in turn.product["blocked"]] == [reason]
    assert len(turn.sent) == len(stages)
