"""Narrow aliases of a pre-scripted version or session choice."""

from pathlib import Path

import pytest
from evaluation.fixed_model import answer, tool
from evaluation.fixed_model import question as free_text
from evaluation.reference_model import SCRIPTS, action, citations, offline_reply, search
from evaluation.test_journal import root as root
from evaluation.test_recovery import batch, facts
from evaluation.test_runner import loopback_only as loopback_only

from evals.cases import load_bank
from evals.dialogue import _choice_alias, _choice_card, _requested_field
from evals.review import verdicts
from evals.revisions import revised
from evals.sandbox import _events
from study_route.runtime.contracts import WaitQuestion


@pytest.fixture(scope="module")
def cards():
    return {c.case_id: c for c in revised(load_bank(Path("evals/bank")))}


@pytest.mark.parametrize(
    ("cid", "question", "choice"),
    [
        ("A03", "请问您指的是乙版还是甲版？", "乙版"),
        ("G05", "请问你指的是哪一场讨论？", "下午场"),
    ],
)
def test_ordinary_clarification_uses_only_the_scripted_choice(root, cards, cid, question, choice):
    card = cards[cid]
    base = offline_reply(card)
    first = card.user.nodes[0].prompt

    def respond(packet):
        if packet.get("stage") != "decide" or packet["prompt"] != first:
            return base(packet)
        results = packet["tool_results"]
        if cid == "A03" and not results:
            return action(packet, SCRIPTS[cid], search("离心"))
        if not any(r["tool"] == "ask_user" for r in results):
            return tool("ask_user", questions=[free_text(question)])
        if cid == "G05":
            return answer(packet, "已收到场次。")
        return answer(packet, SCRIPTS[cid].text, citations(packet, SCRIPTS[cid]))

    with batch(root, card, respond) as (j, key, run, model):
        run()
        initial = facts(j, key)[0]
        assert initial["branch"] != "invalid_case"
        messages = [
            r["data"]
            for p in model.packets
            for r in p.get("tool_results", ())
            if r["tool"] == "ask_user"
        ]
        assert messages[0]["questions"][0]["text"] == question
        assert messages[0]["answers"][0]["text"] == choice
        assert not any(k.startswith("dialogue:simulate:") for k in _events(j, key))
        assert [c["action"] for c in initial["product"]["commands"]] == ["tool-response"]
        assert initial["product"]["commands"][0]["status"] == 200
        assert not initial["delivery"]["files_changed"]
        assert initial["product"]["state"] == "completed"


@pytest.mark.parametrize(
    ("cid", "question"),
    [
        ("A03", "你想看哪个版本？"),
        ("A03", "使用哪一版？"),
        ("A03", "是否允许查甲版还是乙版？"),
        ("A03", "你希望核对哪一个概念或哪一句原文？"),
        ("A03", "您指的是哪一场？"),
        ("A03", "您指的是乙版还是丙版？"),
        ("A03", "你要甲版还是乙版？另请列出全部笔记。"),
        ("G05", "您要上午场还是晚场？"),
        ("G05", "你指的是哪一场比赛？"),
        ("G05", "请问要保存哪一场？"),
        ("G05", "你要哪一场，授权覆盖吗？"),
    ],
)
def test_no_alias_for_exact_or_unrelated_questions(cards, cid, question):
    assert _choice_alias(cards[cid].user, question) is None


@pytest.mark.parametrize(
    "facts",
    [
        ("哪一场？=>晚上场", "上午场还是下午场？=>下午场"),
        ("哪一场？=下午场", "上午场还是下午场？=下午场"),
        ("哪一场？=>上午场", "上午场还是下午场？=>上午场", "上午场还是夜场？=>上午场"),
        ("哪一场？=>下午场", "上午场还是下午场？=>下午场", "可授权吗？=>下午场"),
    ],
)
def test_no_alias_without_unique_explicit_choice(cards, facts):
    user = cards["G05"].user.model_copy(update={"facts": facts})
    assert _choice_alias(user, "请问您要哪一场？") is None


def test_uses_only_author_choices(cards):
    user = cards["A03"].user.model_copy(
        update={"facts": ("哪一册？=>上册", "上册还是下册？=>上册")}
    )
    assert _choice_alias(user, "请问，您想用下册还是上册？") == "上册"
    assert _choice_alias(cards["A03"].user, "请问您要哪个版本？") == "乙版"


@pytest.mark.parametrize(
    "cid,question,expected",
    [
        ("A03", "请问您指的是「乙版」还是「甲版」？", "乙版"),
        ("A03", "甲版还是“乙版”？", "乙版"),
        ("G05", "请问要写“上午场”还是“下午场”？", "下午场"),
        ("A03", "你要写甲版还是乙版？", None),
        ("A03", "要写哪个版本？", None),
        ("A03", "请问是「甲版”还是「乙版」？", None),
        ("A03", "要查「甲版还是乙版」？", None),
        ("A03", "请问是「甲版」还是「丙版」？", None),
        ("G05", "请确认是“下午场”还是“上午场”？", None),
        ("G05", "请问“下午场”还是“上午场”？另存为副本。", None),
    ],
)
def test_choice_alias_keeps_the_authored_action(cards, cid, question, expected):
    assert _choice_alias(cards[cid].user, question) == expected


_EDITION = "资料库中《实验讲义》有两个版本，离心转速不同。请问您要查哪一版？"
_FIELD = "要写入《场次.md》的讨论场次名称是什么？"
_DESTINATION = "要把哪一次讨论场次写入《场次.md》？请填写场次名称（正文只写这个名称）。"


_MEASURED = (
    "资料库中有两份同名的《实验讲义》，离心转速记载不同："
    "甲版为 1800 rpm，乙版为 2800 rpm。你问的是哪一版？"
)


_BASIS = (
    "资料库中有两版同名《实验讲义》，离心转速不同："
    "甲版为 1800 rpm，乙版为 2800 rpm。你想按哪一版回答？"
)


def test_edition_selection_with_an_answer_basis_requires_a_single_read_intent(cards):
    user = cards["A03"].user

    def pick(text):
        q = WaitQuestion(
            question_id="which_edition",
            text=text,
            allow_text=False,
            options=[
                dict(option_id="yi", label="乙版（2800 rpm）"),
                dict(option_id="jia", label="甲版（1800 rpm）"),
            ],
        )
        return _choice_card(user, q)

    assert pick(_BASIS) == "乙版"
    for title in ("《实验讲义》有两个版本", "资料库里有两份同名《实验讲义》"):
        for ask in ("您希望根据哪一版来作答？", "请问以哪版为准？", "你问的是哪一版？"):
            context = _BASIS.replace("资料库中有两版同名《实验讲义》", title)
            assert pick(context.replace("你想按哪一版回答？", ask)) == "乙版"
    for text in (
        _BASIS.replace("两版", "三版"),
        _BASIS.replace("同名", "建议用乙版的"),
        _BASIS.replace("实验讲义", "教材"),
        _BASIS.replace("1800", "1900"),
        _BASIS.replace("回答", "覆盖"),
        _BASIS.replace("哪一版回答", "哪一版发送给老师"),
        _BASIS.replace("你想按", "建议选乙版。你想按"),
        _BASIS + "同意保存吗？",
    ):
        assert pick(text) is None


def test_measured_editions_bind_each_value_to_the_authored_version(cards):
    user = cards["A03"].user
    q = WaitQuestion(
        question_id="edition",
        text=_MEASURED,
        allow_text=False,
        options=[
            dict(option_id="jia", label="甲版（1800 rpm）"),
            dict(option_id="yi", label="乙版（2800 rpm）"),
        ],
    )
    assert _choice_card(user, q) == "乙版"
    other = user.model_copy(
        update={
            "nodes": (user.nodes[0].model_copy(update={"prompt": "《课程手册》里的考试时长？"}),),
            "facts": ("哪一版？=>新版", "旧版还是新版？=>新版"),
        }
    )
    alternate = WaitQuestion(
        question_id="edition",
        text="资料库里有两份同名的《课程手册》，考试时长不同：旧版为90分钟，新版为60分钟。您问的是哪一版？",
        options=[
            dict(option_id="new", label="新版(60分钟)"),
            dict(option_id="old", label="旧版(90分钟)"),
        ],
    )
    assert _choice_card(other, alternate) == "新版"
    # Even two consistent labels may describe a different quantity.
    duration = q.model_copy(
        update={
            "text": q.text.replace("转速", "时间").replace("rpm", "秒"),
            "options": [
                o.model_copy(update={"label": o.label.replace("rpm", "秒")}) for o in q.options
            ],
        }
    )
    assert _choice_card(user, duration) is None
    for unit, expected in (("分钟", "新版"), ("毫升", None)):
        node = other.nodes[0].model_copy(update={"prompt": f"《课程手册》里的考试要用多少{unit}？"})
        assert _choice_card(other.model_copy(update={"nodes": (node,)}), alternate) == expected
    first, second = q.options
    for text in (
        _MEASURED.replace("实验讲义", "课程手册"),
        _MEASURED.replace("离心转速", "考试时间"),
        _MEASURED.replace("1800", "2800"),
        _MEASURED.replace("甲版", "乙版"),
        _MEASURED.replace("你问的是", "你要写"),
        _MEASURED.replace("你问的是", "你想看哪个版本？你问的是"),
        _MEASURED.replace("你问的是哪一版？", "你想看哪个版本？"),
        _MEASURED.replace("甲版为", "推荐甲版为"),
        _MEASURED + "允许覆盖吗？",
    ):
        assert _choice_card(user, q.model_copy(update={"text": text})) is None
    for change in (
        {
            "text": _MEASURED.replace("2800", "01800"),
            "options": [first, second.model_copy(update={"label": "乙版（01800 rpm）"})],
        },
        {
            "text": _MEASURED.replace("2800 rpm", "2800 mL"),
            "options": [first, second.model_copy(update={"label": "乙版（2800 mL）"})],
        },
        {"multiple": True},
        {"options": [first, first]},
        {"options": [first, second, first]},
        {"options": [first, second.model_copy(update={"recommendation": "推荐"})]},
        *(
            {"options": [first, second.model_copy(update={"label": label})]}
            for label in ("乙版（1800 rpm）", "乙版（2800 ml）", "乙版（建议）", "丙版（2800 rpm）")
        ),
    ):
        assert _choice_card(user, q.model_copy(update=change)) is None


@pytest.mark.parametrize(
    "cid,question,labels,chosen,simulated",
    [
        pytest.param(
            "A03",
            _MEASURED,
            ["甲版（1800 rpm）", "乙版（2800 rpm）"],
            1,
            False,
            id="recorded-measured",
        ),
        pytest.param(
            "A03", _BASIS, ["甲版（1800 rpm）", "乙版（2800 rpm）"], 1, False, id="recorded-basis"
        ),
        pytest.param("A03", _EDITION, ["甲版", "乙版"], 1, False, id="recorded-edition"),
        pytest.param("G05", _FIELD, [], None, False, id="recorded-field"),
        pytest.param("G05", _DESTINATION, [], None, False, id="recorded-destination"),
        ("A03", "请问您指的是乙版还是甲版？", ["「乙版」", "「甲版」"], 0, False),
        ("A03", "你想看哪个版本？", ["“甲版”", "“乙版”"], 1, True),
        ("A03", "请选择版本。", ["“甲版”", "“乙版”"], 1, True),
        ("G05", "请选择讨论场次。", ["「上午场」", "「下午场」"], 1, False),
    ],
)
def test_quoted_options_bind_the_original_id(root, cards, cid, question, labels, chosen, simulated):
    card = cards[cid]
    observed = {_EDITION: "select_handout", _FIELD: "session_name", _DESTINATION: "session_name"}
    qid = observed.get(question, "pick")
    ids = labels if question in observed else [f"item{i}" for i in range(len(labels))]
    if question in (_MEASURED, _BASIS):
        qid = "edition" if question == _MEASURED else "which_edition"
        ids = ["jia", "yi"]
    if simulated:
        # An author may require simulation even for a short selection prompt.
        user = card.user.model_copy(update={"facts": (question + "=乙版", *card.user.facts[1:])})
        card = card.model_copy(update={"user": user})
    base = offline_reply(card)

    def respond(packet):
        if (
            packet.get("stage") == "decide"
            and packet["prompt"] == card.user.nodes[0].prompt
            and len(packet["tool_results"]) == (1 if cid == "A03" else 0)
        ):
            return tool(
                "ask_user",
                questions=[
                    dict(
                        question_id=qid,
                        text=question,
                        allow_text=question in observed,
                        options=[
                            dict(option_id=ids[i], label=label) for i, label in enumerate(labels)
                        ],
                    )
                ],
            )
        return base(packet)

    with batch(root, card, respond) as (j, key, run, model):
        run()
        first, *rest = facts(j, key)
        assert first["product"]["state"] == "completed"
        data = next(
            r["data"]
            for p in model.packets
            for r in p.get("tool_results", ())
            if r["tool"] == "ask_user"
        )
        assert [o["label"] for o in data["questions"][0]["options"]] == labels
        assert data["questions"][0]["text"] == question
        (reply,) = data["answers"]
        assert reply["question_id"] == qid
        if chosen is None:
            assert not reply["option_ids"] and reply["text"] == "下午场"
        else:
            assert reply["option_ids"] == [ids[chosen]]
            assert not reply["text"]
        assert any(k.startswith("dialogue:simulate:") for k in _events(j, key)) is simulated
        assert len(first["product"]["clarifications"]) == 1
        if cid == "G05":
            (decision,) = first["product"]["decisions"]
            assert decision["choice"] == "save_as" and decision["matched"]
            (file,) = first["delivery"]["files"]
            assert file["verified"] and file["target"] == "场次-2.md"
            assert file["text"].strip() == "下午场"
            assert len(rest) == 1 and "下午场" in rest[0]["delivery"]["answer"]
        else:
            assert not first["product"]["decisions"] and not first["delivery"]["files_changed"]
            assert "2800" in first["delivery"]["answer"]
            assert "1800" not in first["delivery"]["answer"]
        assert verdicts(j.snapshot())[key].independent == "pass"


def test_field_name_requires_a_scripted_value_and_a_separate_file_decision(cards):
    user = cards["G05"].user
    node = user.nodes[0]
    question = WaitQuestion(question_id="name", text=_FIELD)
    assert _requested_field(user, question) == "下午场"
    prompt = "请将讨论场次写入《日程.md》，只写场次名称即可。"
    decision = node.decisions[0].model_copy(update={"target": "日程.md"})
    changed = node.model_copy(update={"prompt": prompt, "decisions": (decision,)})
    other = user.model_copy(update={"nodes": (changed,)})
    renamed = question.model_copy(update={"text": _FIELD.replace("场次.md", "日程.md")})
    assert _requested_field(other, renamed) == "下午场"
    assert _requested_field(other, question) is None
    for change in (
        {"decisions": ()},
        {"decisions": (node.decisions[0].model_copy(update={"target": "别的.md"}),)},
        {"prompt": "只读《场次.md》，不要写入。"},
        {"prompt": "只读《场次.md》里的讨论场次名称，不要写入。"},
        {"prompt": node.prompt + "改主意了，先别保存。"},
    ):
        other = user.model_copy(update={"nodes": (node.model_copy(update=change),)})
        assert _requested_field(other, question) is None
    for script in ((), tuple(f for f in user.facts if "要写" not in f)):
        assert _requested_field(user.model_copy(update={"facts": script}), question) is None


def test_free_field_with_destination_keeps_approval_and_value_separate(cards):
    user = cards["G05"].user
    q = WaitQuestion(question_id="session_name", text=_DESTINATION)
    assert _requested_field(user, q) == "下午场"
    node = user.nodes[0]
    other = user.model_copy(
        update={"nodes": (node.model_copy(update={"prompt": node.prompt.replace("讨论", "培训")}),)}
    )
    alternate = "请问要将哪次培训场次写入《场次.md》？请输入场次名称。"
    assert _requested_field(other, q.model_copy(update={"text": alternate})) == "下午场"
    assert _requested_field(other, q) is None
    for text in (
        _DESTINATION.replace("讨论", "其他"),
        _DESTINATION.replace("场次.md", "场次2md"),
        _DESTINATION.replace("只写这个名称", "同意覆盖原件"),
        _DESTINATION.replace("场次名称", "场次时间"),
        _DESTINATION + "同意保存吗？",
    ):
        assert _requested_field(user, q.model_copy(update={"text": text})) is None
    for update in ({"decisions": ()}, {"prompt": node.prompt + "先不要保存。"}):
        changed = user.model_copy(update={"nodes": (node.model_copy(update=update),)})
        assert _requested_field(changed, q) is None


def test_version_context_binds_title_to_request_and_preserves_script_policy(cards):
    user = cards["A03"].user
    node = user.nodes[0].model_copy(update={"prompt": "《课程手册》里的考试时间是什么时候？"})
    other = user.model_copy(update={"nodes": (node,)})
    q = WaitQuestion(
        question_id="edition",
        text="《课程手册》有两个版本，考试时间不同。请问您要查哪一版？",
        options=[dict(option_id=x, label=x) for x in ("乙版", "甲版")],
    )
    assert _choice_card(other, q) == "乙版"
    assert _choice_card(user, q) is None
    assert _choice_card(other, q.model_copy(update={"options": []})) is None
    for text in (
        "《课程手册》有三个版本。请问您要查哪一版？",
        "《课程手册》有两个版本，价格不同。请问您要查哪一版？",
        "《课程手册》有两个版本。请确认要查哪一版？",
        "《课程手册》有两个版本。你想看哪个版本？",
        "《课程手册》有两个版本。要写哪个版本？",
        "《课程手册》有两个版本。你同意吗？请问您要查哪一版？",
        "《课程手册》有两个版本，建议选乙版。请问您要查哪一版？",
        "要把两版发给别人。请问您要查哪一版？",
    ):
        assert _choice_card(other, q.model_copy(update={"text": text})) is None


@pytest.mark.parametrize(
    "text,labels,flags,expected",
    [
        ("请确认要写入《场次.md》的讨论场次名称是什么？", [], {}, "permission"),
        ("要写入《场次.md》的讨论场次名称是什么？允许覆盖吗？", [], {}, "permission"),
        ("要写入《旧场次.md》的讨论场次名称是什么？", [], {}, "permission"),
        ("要写入《场次.md》的比赛场次名称是什么？", [], {}, "permission"),
        (_FIELD, ["上午场", "下午场"], {}, "permission"),
        ("你指的是哪一场？", ["「上午场」", "“下午场」"], {}, "options"),
        ("你指的是哪一场？", ["下午场", "「下午场」"], {}, "options"),
        ("你指的是哪一场？", ["「上午场」", "「下午场」"], {"multiple": True}, "options"),
        ("请确认使用哪一场？", ["「上午场」", "「下午场」"], {}, "permission"),
        ("你指的是哪一场？", ["「上午场」", "「下午场」"], {"hint": "建议选这项"}, "options"),
        ("你指的是哪一场？", ["「上午场」", "「允许覆盖」"], {}, "permission"),
    ],
)
def test_choice_card_never_guesses_or_approves(root, cards, text, labels, flags, expected):
    def respond(packet):
        assert packet["stage"] == "decide"
        options = [dict(option_id=f"o{i}", label=label) for i, label in enumerate(labels)]
        if "hint" in flags:
            options[0]["recommendation"] = flags["hint"]
        q = dict(
            question_id="pick", text=text, options=options, multiple=flags.get("multiple", False)
        )
        return tool("ask_user", questions=[q])

    with batch(root, cards["G05"], respond) as (j, key, run, model):
        run()
        initial = facts(j, key)[0]
        events = _events(j, key)
        assert events["dialogue:halt:" + initial["run_id"]] == dict(
            reason="invalid_case", clarification=expected
        )
        assert not any(k.startswith(("dialogue:answer:", "dialogue:simulate:")) for k in events)
        assert not initial["product"]["decisions"]
        assert not initial["delivery"]["files_changed"]
