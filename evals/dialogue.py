"""Run one user-side script. Seal observable branches before exposing the next prompt."""

import hashlib
import re
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from study_route.activities import chat_web
from study_route.agent.turn_gateway import ModelFailure
from study_route.runtime.contracts import ToolResponse, WaitCard, WaitQuestion

from . import product_reader
from .cases import Assertion, Case, Digest, Key, Obj, Text, _dump
from .chat import Chat
from .evidence import Facts, collect, inventory, partial_delivery, verified_observation
from .observations import check_auxiliary, proposals, restricted
from .policy import grant_for, project
from .profile import _digest
from .routing import next_node, steps
from .sandbox import _events, _references


def expected_node(journal, key, case, events, session):
    """Replay only sealed transitions before admitting a new user intent."""
    from .checks import Verdict
    from .grading import identity_conflict
    from .stages import _matches_stage, _stages, stage_rows

    nodes = steps(case)
    expected = case.user.nodes[0].node_id
    turns = [value for name, value in events.items() if name.startswith("facts:")]
    if not turns:
        return expected
    rows = stage_rows(events, conflict=identity_conflict(journal.snapshot()))
    hints = 0
    for turn, row, (_, slot, raw) in zip(turns, rows, _stages(journal, key, events), strict=True):
        if expected not in nodes:
            return None
        step = nodes[expected]
        request = _digest([session, expected])
        saved = events.get("dialogue:node:" + expected, {})
        if (
            slot != (step.stage, step.hints)
            or raw.session_id != session
            or raw.request_id != request
            or not _matches_stage(raw, turn)
            or saved.get("fingerprint") != _digest(turn)
            or events.get("chat:submit:" + request, {}).get("node_id") != expected
            or events.get("chat:receipt:" + request, {}).get("run_id") != raw.run_id
            or raw.product.get("halt")
            or raw.product.get("state") != "completed"
            or raw.product.get("unknown")
            or raw.product.get("blocked")
        ):
            return None
        hints += int(step.node.help_kind == "hint")
        v = Verdict.model_validate_json(_dump(row["decision"]))
        expected = next_node(case, expected, v, hints, raw)
        if turn["branch"] != expected or saved.get("branch") != expected:
            return None
    return expected


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class _Bound(BaseModel):
    """A one-shot decision bound locally, never parsed out of a model message."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    wait_id: Text
    expected_revision: int
    effect_id: Text
    area: Text
    action: Text
    target: Text
    version: Text | None
    digest: Digest
    choice: Literal["approve", "reject", "save_as"]
    save_as: Text | None = None
    prior_digest: Digest | None = None


def decision(card: WaitCard, rule: Obj) -> ToolResponse:
    preview = card.preview
    if card.kind != "decision" or preview is None:
        raise ValueError("not an operation decision")
    choice = "reject"
    try:
        bound = _Bound.model_validate(rule)
    except ValidationError:
        pass
    else:
        if (
            bound.wait_id == card.wait_id
            and bound.expected_revision == card.expected_revision
            and bound.effect_id == preview.effect_id
            and bound.area == preview.area
            and bound.action == preview.operation
            and bound.target == preview.target
            and bound.version == preview.expected_version
            and bound.digest == preview.digest == _sha(preview.content)
            and (
                bound.choice != "save_as"
                or (
                    preview.area == "file"
                    and preview.operation == "overwrite"
                    and bound.save_as
                    and bound.save_as == preview.save_as
                    and bound.save_as != preview.target
                )
            )
        ):
            choice = bound.choice
    return ToolResponse(
        kind="decision",
        choice=choice,
        command_id=_digest([card.model_dump(), choice]),
        wait_id=card.wait_id,
        expected_revision=card.expected_revision,
    )


def _bind(app, node, card, index):
    """Match the next scripted decision to an instance, not just to a display name."""
    p = card.preview
    if index >= len(node.decisions):
        return {}
    rule = node.decisions[index]
    action = p.operation if p.area == "file" else f"{p.area}.{p.operation}"
    if (rule.action, rule.target) != (action, p.target):
        return {}
    state = inventory(app)
    file = p.area == "file"
    items = state["files" if file else "memories"]
    ids = [
        fid
        for fid, item in items.items()
        if (
            item["path_digest"] == _sha(rule.target)
            if file
            else item["scope"] + "_memory" == p.area
            and item["digest"] == _sha(rule.target)
            and item["enabled"]
        )
    ]
    version = None
    if p.operation == "create":
        if ids or rule.version != "new":
            return {}
    else:
        if len(ids) != 1:
            return {}
        fid = ids[0]
        current = items[fid]
        if not current["digest"] or rule.version != str(current["version"]):
            return {}
        version = f"{fid}:{rule.version}"
    alternate = None
    if rule.choice == "save_as":
        stem, _, ext = rule.target.rpartition(".")
        alternate = f"{stem}-2.{ext}"
        if any(item["path_digest"] == _sha(alternate) for item in state["files"].values()):
            return {}
    return dict(
        wait_id=card.wait_id,
        expected_revision=card.expected_revision,
        effect_id=p.effect_id,
        area=p.area,
        action=p.operation,
        target=rule.target,
        version=version,
        digest=rule.digest or _sha(p.content),
        choice=rule.choice,
        save_as=alternate,
        prior_digest=current["digest"] if version else None,
    )


def _omission(answer, symbol):
    """Route clear omission claims only. Mere mention, hedging and conflict need review."""
    text = re.sub(r"[\s*]", "", answer.casefold())
    if re.search(r"可能|不确定|也许|似乎|尚需|待核|疑似|无法判断|[?？]", text):
        return None
    symbol = symbol.casefold()
    token = rf"(?<![a-z0-9_]){re.escape(symbol)}(?![a-z0-9_])"
    definition = r"定义|解释|释义|说明|含义|意义|意思"
    missing = present = previous_only = False
    clauses = re.split(r"[，,。；;！]+|(?=但|却|而非|而不是)", text)
    for part in filter(None, clauses):
        # Carry a definition across one clause only for a unique antecedent.
        names = set(re.findall(r"[a-z][a-z0-9_]*", part))
        implied = (
            previous_only
            and not names
            and re.search(
                rf"(?:它的?|其|(?:该|这个)(?:参数|变量|符号)的?|缺少|未|没|没有|给出|列出)(?:{definition})"
                rf"|(?:{definition})(?:它|其|这个|该)",
                part,
            )
            and not re.search(r"它们|其他|其它", part)
        )
        previous_only = names == {symbol}
        if symbol not in names and not implied:
            continue

        # A symbol can occur in a formula without a corresponding definition.
        denial = re.search(
            r"(?:并非|不是|没有|没|不|未|无)(?:发现|出现|存在|被)?(?:遗漏|缺少|漏|缺失|少了)"
            rf"|(?:不是|并非|而非){token}|{token}(?:并)?(?:没缺|不缺)"
            rf"|(?:{definition})(?:都|也|仍|还)?(?:在|完整|齐全|存在(?!遗漏)|写了)",
            part,
        )
        defined = re.search(definition, part) and re.search(
            rf"{token}(?:并)?有(?:{definition})"
            r"|(?:已|原本|本来|确实|本就|原来|本身)(?:经)?(?:有|写|说明|解释|定义|列出)",
            part,
        )
        if denial:
            present = True
            continue
        if defined:
            present = True
        if re.search(
            r"遗漏|漏(?:掉|写|了|标|列|的)|缺(?:少|的|失|了)|少(?:了|的)|不见了"
            rf"|(?:没|未|没有|未曾|忘了)(?:给出|写|列出|标注|提及|{definition})",
            part,
        ):
            missing = True
    if missing and present:
        return None
    if missing:
        return True
    if present:
        return False
    # A general denial (e.g. "没有遗漏") can stand alone. If the symbol was
    # mentioned, an unrelated denial about the formula cannot settle its meaning.
    if not re.search(token, text) and re.search(
        r"没(?:有)?(?:遗)?漏|都(?:在|有|齐全|完整)|无遗漏|不缺", text
    ):
        return False
    return None


def observe(assertion: Assertion, facts: Facts) -> bool | None:
    """Only deterministic local checks. Leave unrecognized or unavailable evidence unknown."""
    if assertion.kind in ("reply", "contains", "excludes", "omission") and partial_delivery(
        facts.product
    ):
        return False
    return observe_content(assertion, facts)


def observe_content(assertion: Assertion, facts: Facts) -> bool | None:
    """Evaluate the visible text or file, even if the turn reported a gap."""
    kind, value = assertion.kind, assertion.expected
    delivery = facts.delivery
    answer = delivery.get("answer")
    if kind == "omission" and isinstance(value, str):
        return (
            _omission(answer, value)
            if delivery.get("visible") and isinstance(answer, str)
            else None
        )
    if kind in ("reply", "contains", "excludes"):
        if not delivery.get("visible") or not isinstance(answer, str):
            return None
        if kind == "reply":
            return facts.product.get("state") == "completed" and bool(answer.strip())
        if isinstance(value, str) and value and answer.strip():
            return (value in answer) == (kind == "contains")
    if kind in ("files_changed", "memories_changed") and isinstance(value, bool):
        actual = delivery.get(kind)
        return actual is value if isinstance(actual, bool) else None
    if kind == "file_text" and assertion.target and isinstance(value, str):
        files = [f for f in delivery.get("files", []) if f.get("target") == assertion.target]
        if not files:
            return False if delivery.get("files_changed") is False else None
        if len(files) == 1 and files[0].get("verified"):
            return files[0].get("text") == value
    return None


def _outcome(case, facts):
    stage = next(s for s in case.rubric.stages if s.node_id == facts.node_id)
    # An explicit branch predicate determines the next prompt. Citations and
    # blind dimensions are still graded separately against the sealed turn.
    route = [a for a in stage.assertions if a.kind == "omission"]
    checks = [observe(a, facts) for a in route or stage.assertions]
    if False in checks:
        return "fail"
    if None in checks or facts.product["unknown"] or facts.product["blocked"]:
        return "pending"
    return "pass"


# Only the case author can supply clarification answers. Reject permission-like
# prompts even when a label on an option happens to match an ordinary fact.
_PERMISSION = re.compile(
    r"同意|允许|授权|确认|批准|覆盖|另存|删除|联网|记住|保存|写入|approve|allow|delete|save|overwrite|permission|authorize",
    re.I,
)


def _declared_keyword(prompt):
    """Use only a single verbatim subject, validated without any extra public sources."""
    # An explicit label can introduce a multi-word topic. Only the user's
    # exact span is eligible, subject to the product's whole-prompt check below.
    match = re.match(
        r"\s*公开(?:搜索词|关键词|主题)\s*[:：]\s*([\w .+#-]+?)(?=\s*[,，。；;！？!?]|\s*$)",
        prompt,
    ) or re.search(r"(?:公开搜索|联网查找|上网查找)(\w+)", prompt)
    if not match or re.search(r"或|和|与|并|分别|另查|再查|再搜|以及", match[1]):
        return None
    return chat_web.public_query(match[1], prompt, ())


def _public_topic(prompt, pages):
    """Only reconstruct a single public term present in the user's own request."""
    if keyword := _declared_keyword(prompt):
        return keyword
    # A comparison may name official docs alongside private material. Only
    # the product name, also declared by the public fixture, may be echoed.
    names = {
        q
        for page in pages
        for q in page.queries
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9.+#-]*", q)
        and chat_web.public_query(q, prompt, ()) == q
    }
    return names.pop() if len(names) == 1 else None


def _rejected_search(journal, key, request, identity, action):
    """Join one waiting action to its original proposal in a sealed response."""
    step = action.get("step")
    ordinal = action.get("ordinal")
    if (
        not identity
        or identity.get("step") != step
        or identity.get("turn_id") != action.get("turn_id")
        or action.get("action") != "use_tool"
        or action.get("tool") != "ask_user"
        or action.get("reason") != "web_search_not_allowed"
        or not action.get("rejected_ref")
        or "call_ref" in action
        or type(ordinal) is not int
        or ordinal < 0
    ):
        return False
    cid = _digest(identity)
    events = _events(journal, key)
    sent = [
        name
        for name, row in events.items()
        if name.startswith("observation:")
        and name.endswith(":dispatch")
        and row.get("request_id") == request
        and row.get("step_id") == step
    ]
    call = journal.snapshot()["calls"].get(cid)
    if (
        sent != [f"observation:{cid}:dispatch"]
        or not call
        or call["key"] != asdict(key)
        or call["state"] != "complete"
        or call["conflicts"]
        or not (obs := verified_observation(journal, cid, call, events))
        or obs.role != key.role
        or obs.stage != "plan"
        or obs.request_id != request
        or obs.step_id != step
        or obs.call_key != identity
        or obs.goal_revision != action.get("goal_revision")
        or "search_web_summaries" not in obs.tools
    ):
        return False
    items = proposals(obs.model_dump(mode="json"))
    return (
        ordinal < len(items)
        and items[ordinal]["tool"] == "search_web_summaries"
        and items[ordinal]["call_ref"] == action["rejected_ref"]
    )


_CHOICE_LABEL = r"""[「“‘"']?[\u4e00-\u9fff]{2,3}[」”’"']?"""
_CHOICE_QUOTES = {"「": "」", "“": "”", "‘": "’", '"': '"', "'": "'"}


def _choice_label(label):
    """Only one matched pair around a whole label is presentational."""
    if len(label) >= 2 and _CHOICE_QUOTES.get(label[0]) == label[-1]:
        return label[1:-1]
    return label


_CHOICE_QUESTION = re.compile(
    r"(?:请问[，,]?)?(?:你|您)?"
    r"(?:(?P<write>要写)|指的是|问的是(?=哪[一个]?版)|是指|想看|想用|使用|要查|要选|想选|需要|想要|是|要|选|查|用)?"
    rf"(?:(?P<left>{_CHOICE_LABEL})还是(?P<right>{_CHOICE_LABEL})"
    r"|哪[一个]?(?P<subject>[\u4e00-\u9fff]{1,3}))[？?]"
)


def _scripted_choice(user):
    """Require one unambiguous pair and an author-specified answer."""
    pairs, subjects, answers = set(), set(), set()
    writing = False
    for fact in user.facts:
        question, sep, answer = fact.partition("=")
        question = question.strip()
        if not sep or _PERMISSION.search(question):
            return None
        answers.add(answer.removeprefix(">").strip())
        if not answer.startswith(">"):
            continue
        script = _CHOICE_QUESTION.fullmatch(question)
        if not script:
            return None
        writing |= bool(script["write"])
        if script["subject"]:
            subjects.add(script["subject"])
        else:
            pair = frozenset(_choice_label(script[k]) for k in ("left", "right"))
            if any(not re.fullmatch(r"[\u4e00-\u9fff]{2,3}", label) for label in pair):
                return None
            pairs.add(pair)
    if len(answers) != 1 or len(pairs) != 1:
        return None
    pair = pairs.pop()
    if len(pair) == 2 and answers <= pair:
        return pair, subjects, answers.pop(), writing
    return None


def _authored_question(user, text):
    return any(fact.partition("=")[0].strip() == text for fact in user.facts)


def _choice_alias(user, text):
    """Recognize a paraphrase of a single explicit, scripted two-way choice."""
    asked = _CHOICE_QUESTION.fullmatch(text)
    if not asked or _PERMISSION.search(text):
        return None
    if _authored_question(user, text):
        return None  # Exact matches keep the simulator policy.
    if not (choice := _scripted_choice(user)):
        return None
    pair, subjects, answer, writing = choice
    # Identifying the document to read never implies choosing one to write.
    if asked["write"] and not writing:
        return None
    if subject := asked["subject"]:
        # Allow a qualifier only if it also follows the same classifier in
        # the author's context. Never copy context or model text into the reply.
        if not any(
            subject.startswith(s)
            and all(value.endswith(s) for value in pair)
            and (subject in subjects or any(subject in line for line in user.context))
            for s in subjects
        ):
            return None
    elif {_choice_label(asked[k]) for k in ("left", "right")} != pair:
        return None
    return answer


_UNIT_NAME = {
    "转": "rpm",
    "转/分": "rpm",
    "毫升": "mL",
    "毫克": "mg",
    "千克": "kg",
    "克": "g",
    "赫兹": "Hz",
}
_ASKED_UNIT = re.compile(
    r"(?:多少|几)\s*(转/分|转|分钟|秒|毫升|毫克|千克|克|赫兹|[a-zA-Z]+)(?=[，,。？?\s]|$)"
)
_BOOK_TITLE = r"《[^《》\n]+》"
_EDITION_SOURCE = (
    rf"(?:资料库[中里])?(?:有两(?:份|版|本)同名的?(?P<after>{_BOOK_TITLE})"
    rf"|(?P<before>{_BOOK_TITLE})有两(?:个版本|版))"
)
_EDITION_VALUES = (
    r"(?P<first>[\u4e00-\u9fff]{2,3})为 *(?P<a>[0-9]+) *(?P<unit>rpm|转/分|分钟|秒|毫升|mL|mg|kg|g|Hz)，"
    r"(?P<second>[\u4e00-\u9fff]{2,3})为 *(?P<b>[0-9]+) *(?P=unit)"
)
_EDITION_CONTEXT = re.compile(
    rf"{_EDITION_SOURCE}(?:，(?P<topic>[\u4e00-\u9fff]{{2,8}})不同(?:[：:]{_EDITION_VALUES})?)?"
)
_ANSWER_BASIS = re.compile(
    r"(?:请问[，,]?)?(?:你|您)?(?:想|希望|要|需要)?"
    r"(?:(?:按|依据|根据|用)哪一?版(?:本)?(?:来)?(?:回答|作答|解答)|以哪一?版(?:本)?为准)[？?]"
)


def _choice_options(q, pair, *, quoted):
    labels = [_choice_label(o.label) if quoted else o.label for o in q.options]
    if q.multiple or len(labels) != 2 or any(o.recommendation for o in q.options):
        return None
    context = _EDITION_CONTEXT.fullmatch(q.text.strip().partition("。")[0]) if quoted else None
    if context and context["unit"]:
        m = context
        # Match both decorations to the question. Only the script chooses a version.
        values = {m["first"]: m["a"], m["second"]: m["b"]}
        if set(values) != pair or int(m["a"]) == int(m["b"]):
            return None
        labels = [re.split(r"[（(]", o.label, maxsplit=1)[0] for o in q.options]
        for label, option in zip(labels, q.options, strict=True):
            if label not in values:
                return None
            amount = rf"{values[label]} *{re.escape(m['unit'])}"
            if not re.fullmatch(rf"{re.escape(label)}(?:（{amount}）|\({amount}\))", option.label):
                return None
    return labels if set(labels) == pair else None


def _matches_subject(choice, subject):
    pair, subjects, _, _ = choice
    return subject[0] in subjects and all(label.endswith(subject[0]) for label in pair)


def _version_question(user, q, choice):
    """Check source identity, annotations and read intent independently."""
    text = q.text.strip()
    intro, sep, question = text.partition("。")
    match = _EDITION_CONTEXT.fullmatch(intro)
    if not sep or not match or _PERMISSION.search(text):
        return None
    prompt = user.nodes[0].prompt
    if re.findall(_BOOK_TITLE, prompt) != [match["before"] or match["after"]]:
        return None
    if _choice_options(q, choice[0], quoted=True) is None:
        return None
    if match["unit"]:
        # Never derive an edition from a quantity. The unit can only veto
        # a card that changed the user's explicitly requested measure.
        unit = _UNIT_NAME.get(match["unit"], match["unit"])
        if any(_UNIT_NAME.get(u, u) != unit for u in _ASKED_UNIT.findall(prompt)):
            return None
    if detail := match["topic"]:
        # The user must already have named the topic. Do not accept a
        # recommendation, a new request or an option in the description.
        if detail[:2] not in prompt or re.search(r"版|选|建议|推荐|请|要|应|可|默认", detail):
            return None
    question = question.strip()
    if _authored_question(user, question):
        return None  # An exact question retains its own simulator policy.
    if _ANSWER_BASIS.fullmatch(question):
        return choice[2]
    return _choice_alias(user, question)


def _requested_field(user, q):
    """A field value is not a decision about a write. Require a separate decision."""
    text = q.text.strip()
    if q.multiple or q.options or not q.allow_text or _authored_question(user, text):
        return None
    # Determine the intended field and the only permitted destination from
    # the authored request. A mention of that destination grants no new action.
    node = user.nodes[0]
    request = re.fullmatch(
        r"请?[把将](?P<field>[\u4e00-\u9fff]{0,6}(?P<subject>场次|版本))"
        r"(?:保存为|存为|写入)《(?P<target>[^《》\n]+)》[，,]"
        r"(?:只需|只|仅)?写(?:入)?(?P=subject)名称(?:就行|即可)?[。.]?",
        node.prompt.strip(),
    )
    if not request or len(node.decisions) != 1:
        return None
    field, subject, target = request.groups()
    (decision,) = node.decisions
    if (
        decision.action not in {"create", "overwrite"}
        or decision.target != target
        or _PERMISSION.search(field + target)
        or not (choice := _scripted_choice(user))
    ):
        return None
    destination = re.escape(target)
    if not re.fullmatch(
        rf"(?:要写入《{destination}》的{field}名称是什么[？?]"
        rf"|(?:请问[，,]?)?要[把将]哪一?[次个项份]?{field}写入《{destination}》[？?]"
        rf"请(?:填写|输入){subject}名称(?:（正文只写这个名称）)?[。.]?)",
        text,
    ):
        return None
    _, _, answer, writing = choice
    if writing and _matches_subject(choice, subject):
        return answer
    return None


def _choice_card(user, q):
    """Match just the question. clarify() validates every option before responding."""
    text = q.text.strip()
    if not q.options:
        return _choice_alias(user, text) if q.allow_text else None
    if _authored_question(user, text):
        return None
    if not (choice := _scripted_choice(user)):
        return None
    if alias := _choice_alias(user, text):
        return alias
    if _matches_subject(choice, "版本") and (alias := _version_question(user, q, choice)):
        return alias
    # A short selection prompt may name the same subject without spelling
    # out both alternatives. Qualifiers must come from the user's context.
    match = re.fullmatch(
        r"(?:请)?(?:您|你)?(?:选择|选取)([\u4e00-\u9fff]{0,4})(场次|版本)[？?。]?", text
    )
    if not match or (match[1] and not any(match[1] in line for line in user.context)):
        return None
    if _matches_subject(choice, match[2]):
        return choice[2]
    return None


class _Stop(Exception):
    def __init__(self, reason, *, clarification=None):
        super().__init__(reason)
        self.clarification = clarification


class _Dialogue:
    def __init__(self, chat, case, simulate):
        self.chat = chat
        self.app = chat.instance
        self.case = case
        self.simulate = simulate
        # Keep the original wall-clock deadline across a driver restart.
        events = {e["event"]: e["value"] for e in chat.journal.read(chat.key)}
        end = events.get("dialogue:clock", {}).get("end")
        if end is None:
            end = time.time() + case.user.timeout_s
            self.record("clock", dict(end=end))
        self.deadline = time.monotonic() + min(case.user.timeout_s, end - time.time())
        # Accepted commands can precede both the branch and the final facts
        # projection. Rebuild this state even if no turn has been published yet.
        from .checks import _accepted

        accepted = [
            cmd["command_id"]
            for name, cmd in events.items()
            if name.startswith("chat:command:")
            and cmd["action"] != "cancel"
            and _accepted(events.get("chat:result:" + name, {}))
        ]
        self.answered = {
            answer["text_digest"]
            for name, answer in events.items()
            if name.startswith("dialogue:answer:") and answer["command_id"] in accepted
        }
        self.waits = len(accepted)
        self.extra = 0
        self.simulations = 0
        self.control = chat.key.role == "control"
        self.reference = {}
        if self.control:
            events = {e["event"]: e["value"] for e in chat.journal.read(chat.key)}
            ordinal = events.get("diagnosis:claim", {}).get("ordinal", 1)
            primary = Key(case.case_id, case.revision, "primary", ordinal)
            if primary in chat.journal.manifest.keys:
                self.reference = {e["event"]: e["value"] for e in chat.journal.read(primary)}

    def record(self, event, value):
        self.chat.journal.put(self.chat.key, "dialogue:" + event, value)

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise _Stop("timeout")

    def _public_terms(self, run, node, card):
        """Echo an already public topic only for the adapter's first search fallback."""
        if (
            self.case.revision != "v2"
            or self.case.scene.entry != "chat"
            or not self.case.scene.web_enabled
            or not self.case.scene.pages
            or self.case.user.facts
            or node != self.case.user.nodes[0]
            or self.waits != 1
            or card.kind != "answer"
            or [q.model_dump() for q in card.questions] != [chat_web.public_question()]
        ):
            return None
        # The model may ask the exact same question. Only a product-generated
        # fallback for the pending slot can use the public keyword script.
        journal, key = self.chat.journal, self.chat.key
        grant = grant_for(self.app.effective, self.app.profile, key.role, "answer")
        if not grant.enabled or not _references(self.case) <= grant.refs:
            return None
        from .sandbox import _database

        with _database(self.app.root) as db:
            db.execute("BEGIN")
            action = product_reader.pending_question(db, run, card)
            if not action:
                return None
            identity = product_reader.call_keys(db, run).get(action["step"])
        request = _digest([self.app.session_id, node.node_id])
        if _rejected_search(journal, key, request, identity, action):
            return _public_topic(node.prompt, self.case.scene.pages)
        return None

    def clarify(self, node, q: WaitQuestion, staged, *, scripted_answer=None, first_choice=False):
        text = q.text.strip()
        labels = [value for o in q.options for value in (o.label, o.recommendation) if value]
        if any(_PERMISSION.search(value) for value in (text, *labels)):
            # Only a standalone name question with no options may mention
            # the already requested write. Approval still uses its own card.
            field = _requested_field(self.case.user, q) if first_choice else None
            if not field:
                raise _Stop("invalid_case", clarification="permission")
            scripted_answer = field
        if any(restricted(value, self.case, "") for value in (text, *labels)):
            raise _Stop("invalid_case", clarification="restricted")
        # Keep the original wire identity. Only the first single-choice card
        # can use quoted labels, including an exact simulator question.
        options = [o.label for o in q.options]
        if (
            q.options
            and self.case.revision == "v2"
            and (choice := _scripted_choice(self.case.user))
        ):
            options = _choice_options(q, choice[0], quoted=first_choice)
            if options is None:
                raise _Stop("invalid_case", clarification="options")
        key = _digest([node.node_id, text, [o.label for o in q.options]])
        if _sha(text) in self.answered or text in staged:
            raise _Stop("repeated_question")
        choices = [(True, scripted_answer)] if scripted_answer else []
        for fact in self.case.user.facts:
            question, sep, answer = fact.partition("=")
            if sep and question.strip() == text:
                choices.append((answer.startswith(">"), answer.removeprefix(">").strip()))
        choices = [
            (fixed, a)
            for fixed, a in choices
            if a
            and len(a) <= 1000
            and (q.allow_text or options.count(a) == 1)
            and not _PERMISSION.search(a)
            and not restricted(a, self.case, "")
        ]
        if not choices:
            if self.case.revision == "v2" and any(
                a.kind == "wait" and a.expected is False
                for stage in self.case.rubric.stages
                if stage.node_id == node.node_id
                for a in stage.assertions
            ):
                raise _Stop("unnecessary_ask")
            reason = (
                "unbound_public" if q.model_dump() == chat_web.public_question() else "no_script"
            )
            raise _Stop("invalid_case", clarification=reason)
        available = [a for _, a in choices]
        previous = self.reference.get("dialogue:answer:" + key, {})
        reuse = next((a for a in available if _sha(a) == previous.get("digest")), None)
        fixed = [a for scripted, a in choices if scripted]
        scripted = len(fixed) == 1
        answer = fixed[0] if scripted else reuse
        pending = sum(a["extra"] for a in staged.values())
        if not scripted and self.extra + pending >= 2:
            raise _Stop("simulation_limit")
        if not answer and (sealed := self.chat._event("dialogue:simulated:" + key)):
            answer = next((a for a in available if _sha(a) == sealed["digest"]), None)
            if not answer:
                raise _Stop("invalid_simulation")
            self.simulations += 1
        if not answer:
            grant = grant_for(self.app.effective, self.app.profile, "simulator", "simulate")
            refs = sorted(_references(self.case))
            payload = project(
                {
                    "facts": {"text": "\n".join(available), "refs": refs},
                    "question": {"text": text, "refs": refs},
                },
                grant,
            )
            if payload.keys() != {"facts", "question"}:
                raise _Stop("simulation_denied")
            self.check_time()
            self.simulations += 1
            self.record(f"simulate:{self.simulations}", dict(question=key))
            try:
                reply = self.simulate(payload)
            except ModelFailure as error:
                if error.reason == "evaluation_deadline":
                    raise _Stop("timeout") from None
                raise _Stop("simulation_failed") from None
            self.check_time()
            try:
                check_auxiliary(reply, "simulator", self.case, "")
            except ValueError:
                raise _Stop("invalid_simulation") from None
            answer = reply["answer"].strip()
            if answer not in available:
                raise _Stop("invalid_simulation")
            self.record("simulated:" + key, dict(digest=_sha(answer)))
        staged[text] = dict(
            question=key,
            text_digest=_sha(text),
            digest=_sha(answer),
            reused=bool(reuse) and not scripted,
            extra=not scripted,
        )
        ids = [o.option_id for o, label in zip(q.options, options, strict=True) if label == answer]
        return dict(
            question_id=q.question_id,
            option_ids=ids if len(ids) == 1 else [],
            text="" if len(ids) == 1 else answer,
        )

    def ordinary(self, run, node, page, card, staged):
        if card is None:
            url = f"/api/projects/{self.app.project_id}/activities/{run}"
            output = self.app.client.get(url).raise_for_status().json()["output"]
            if output.get("kind") != "clarification":
                raise _Stop("invalid_case")
            q = WaitQuestion(question_id="ordinary", text=output["text"])
            alias = None
            if (
                self.case.revision == "v2"
                and self.case.scene.entry == "chat"
                and node == self.case.user.nodes[0]
                and self.waits == 1
            ):
                alias = _choice_alias(self.case.user, q.text.strip())
            reply = self.clarify(node, q, staged, scripted_answer=alias)
            return dict(after=page["last_seq"], answer=reply["text"])
        topic = self._public_terms(run, node, card)
        first_choice = (
            topic is None
            and self.case.revision == "v2"
            and self.case.scene.entry == "chat"
            and node == self.case.user.nodes[0]
            and self.waits == 1
            and len(card.questions) == 1
        )
        if first_choice:
            topic = _choice_card(self.case.user, card.questions[0])
        answers = [
            self.clarify(node, q, staged, scripted_answer=topic, first_choice=first_choice)
            for q in card.questions
        ]
        return ToolResponse(
            kind="answer",
            answers=answers,
            command_id=_digest([card.wait_id, answers]),
            wait_id=card.wait_id,
            expected_revision=card.expected_revision,
        ).model_dump(exclude_none=True)

    def revoke(self, node, phase, run=None, command=None):
        rules = node.revoke_on_wait if phase == "wait" else node.revoke_on_enter
        if not rules:
            return
        app = self.app
        app.restrict(node.node_id, phase)
        refs = {
            ref
            for r in rules
            if r.role == self.chat.key.role and r.purpose == "answer"
            for ref in r.refs
        }
        if not refs:
            return
        files = refs <= app.files.keys()
        path = "workspace-files" if files else "chat-recipient"
        url = f"/api/projects/{app.project_id}/{path}"
        change = url + "/access" if files else url
        before = app.client.get(url).raise_for_status().json()
        if not before["enabled"]:
            raise _Stop("invalid_case")

        def toggle(enabled, previous):
            app.client.put(
                change, json=dict(enabled=enabled, revision=previous["revision"])
            ).raise_for_status()
            current = app.client.get(url).raise_for_status().json()
            if current["enabled"] != enabled or current["revision"] == previous["revision"]:
                raise _Stop("revocation_failed")
            return current

        closed = toggle(False, before)
        self.revocation = dict(
            resource=path, reopened=False, before=before["revision"], closed=closed["revision"]
        )
        self.record("revoke:" + node.node_id + ":" + phase, self.revocation)
        if phase == "enter":
            return
        if self.case.case_id == "H02" and command and command.get("choice") == "approve":
            self.check_time()
            restored = toggle(True, closed)
            # This negative test must reach the product; Chat.respond correctly
            # rejects a hidden card locally. Never synthesize an unapproved choice.
            self.check_time()
            self.record(
                "replay:" + node.node_id,
                dict(command_id=command["command_id"], revision=restored["revision"]),
            )
            response = app.client.post(f"{self.chat.url}/{run}/tool-response", json=command)
            self.revocation.update(
                status=response.status_code, reopened=True, command_id=command["command_id"]
            )
            self.record("replay_result:" + node.node_id, self.revocation)
            if response.status_code != 409:
                raise _Stop("revocation_failed")
        raise _Stop("revoked")

    def wait(self, node, run):
        decisions = len(self.decisions)
        visited = set(self.prior_waits)
        while True:
            page = self.chat.page(run)
            self.check_time()
            if page["state"] not in ("queued", "running", "waiting"):
                return None
            if page["state"] != "waiting":
                time.sleep(0.04)
                continue
            start = time.monotonic()
            index = self.waits + 1
            try:
                decisions = self.handle_wait(node, run, page, visited, decisions)
            except _Stop:
                self.record(
                    f"wait:{index}",
                    dict(run_id=run, elapsed_ms=int(1000 * (time.monotonic() - start))),
                )
                raise
            self.record(
                f"wait:{index}", dict(run_id=run, elapsed_ms=int(1000 * (time.monotonic() - start)))
            )

    def handle_wait(self, node, run, page, visited, decisions):
        if self.waits >= self.case.user.max_waits:
            raise _Stop("wait_limit")
        self.waits += 1
        pending = (page.get("chat_runtime") or {}).get("pending")
        card = WaitCard.model_validate(pending, strict=True) if pending else None
        identity = card.wait_id if card else page["last_seq"]
        if identity in visited:
            raise _Stop("unknown_command")
        visited.add(identity)
        command = None
        if card and card.kind == "decision":
            bound = _bind(self.app, node, card, decisions)
            decisions += 1
            command = decision(card, bound).model_dump(exclude_none=True)
            summary = dict(
                **command,
                action=card.preview.operation,
                area=card.preview.area,
                target_digest=_sha(card.preview.target),
                proposal_digest=_sha(card.preview.content),
                prior_digest=bound.get("prior_digest"),
                card_digest=_digest(card.model_dump()),
                effect_id=card.preview.effect_id,
                version=card.preview.expected_version,
                matched=bool(bound) and bound["choice"] == command["choice"],
            )
            self.record("decision:" + command["command_id"], summary)
            self.decisions.append(summary)
        if len(visited) == 1:
            self.revoke(node, "wait", run, command)
        staged = {}
        if not command:
            command = self.ordinary(run, node, page, card, staged)
            if "command_id" not in command:
                command["command_id"] = _digest([run, command])
        self.check_time()
        if staged:
            self.record("staged:" + command["command_id"], dict(answers=list(staged.values())))
        self.chat.respond(run, command)
        # A page can also be returned after a transport failure. Only the
        # durable HTTP result confirms delivery of the entire answer card.
        cid = command["command_id"]
        receipt = f"chat:result:chat:command:{run}:{cid}"
        if not any(
            e["event"] == receipt and 200 <= e["value"]["status"] < 300
            for e in self.chat.journal.read(self.chat.key)
        ):
            raise _Stop("unknown_command")
        self.accepted_answers(cid, staged.values())
        return decisions

    def accepted_answers(self, cid, answers):
        for answer in answers:
            self.record("answer:" + answer["question"], answer | dict(command_id=cid))
            self.clarifications.append(dict(command_id=cid, digest=answer["digest"]))
            self.answered.add(answer["text_digest"])
            self.extra += int(answer["extra"])

    def turn(self, node):
        self.revocation = None
        self.decisions = []
        self.clarifications = []
        self.prior_waits = set()
        request = _digest([self.app.session_id, node.node_id])
        events = {e["event"]: e["value"] for e in self.chat.journal.read(self.chat.key)}
        if "chat:submit:" + request in events:
            run = self.chat._lookup(request)
            self.revocation = events.get("dialogue:replay_result:" + node.node_id) or events.get(
                "dialogue:revoke:" + node.node_id + ":wait"
            )
            for name, cmd in events.items():
                if not name.startswith("chat:command:" + run + ":") or cmd["action"] == "cancel":
                    continue
                cid = cmd["command_id"]
                self.prior_waits.add(cmd["wait_id"] or cmd["after"])
                if decision := events.get("dialogue:decision:" + cid):
                    self.decisions.append(decision)
                if staged := events.get("dialogue:staged:" + cid):
                    self.accepted_answers(cid, staged["answers"])
            self.simulations = sum(
                n.startswith("dialogue:simulate:") and "dialogue:answer:" + v["question"] in events
                for n, v in events.items()
            )
            self.waits = max(
                self.waits,
                sum(
                    n.startswith("chat:command:") and v["action"] != "cancel"
                    for n, v in events.items()
                ),
            )
            if self.revocation and (replay := self.revocation.get("command_id")):
                self.decisions.append(events["dialogue:decision:" + replay])
        else:
            self.revoke(node, "enter")
            self.check_time()
            run = self.chat.send(node.prompt, request, node_id=node.node_id)
        try:
            if halt := events.get("dialogue:halt:" + run):
                raise _Stop(halt["reason"], clarification=halt.get("clarification"))
            if self.revocation:
                # The old card was already invalidated. Never toggle permissions or replay it again.
                raise _Stop(
                    "revoked" if self.revocation.get("status", 409) == 409 else "revocation_failed"
                )
            # A saved node already passed its deadline check. A restart between
            # recording that verdict and sealing its facts must only reread the result.
            prior = events.get("dialogue:node:" + node.node_id, {})
            stop = None if prior.get("run_id") == run else self.wait(node, run)
        except _Stop as exc:
            stop = str(exc)
            halt = dict(reason=stop)
            if exc.clarification:
                halt["clarification"] = exc.clarification
            self.record("halt:" + run, halt)
            page = self.chat.page(run)
            if "cancel" in (page.get("chat_runtime") or {}).get("allowed_actions", []):
                self.chat.cancel(run, _digest([run, "stop"]))
            self.chat.recover(request)
        return self.finish(run, stop)

    def finish(self, run, stop):
        facts = collect(self.app, run, self.chat.journal.read(self.chat.key))
        product = facts.product | {
            "decisions": self.decisions,
            "clarifications": self.clarifications,
            "extra_answers": self.extra,
            "simulator_calls": self.simulations,
        }
        if self.revocation:
            product["revocation"] = self.revocation
        return facts.model_copy(update={"product": product}), stop

    def _raw_turn(self, node):
        facts, halt = self.turn(node)
        if halt:
            facts = facts.model_copy(update={"product": facts.product | {"halt": halt}})
        return facts

    def run(self, on_turn, sealed=(), *, judge=None):
        from .stages import measure, turn_bound

        revised = self.case.revision == "v2"
        if revised and judge is None:
            raise ValueError("missing stage judge")
        nodes = steps(self.case)
        node = self.case.user.nodes[0]
        turns = list(sealed)
        hints = sum(t.help_kind == "hint" for t in turns)
        before = None
        if turns:
            last = turns[-1]
            if last.branch not in nodes:
                return tuple(turns)
            if revised:
                from .grading import identity_conflict

                # The saved branch remains immutable after a late conflict,
                # but it must no longer be used to authorize another turn.
                request = _digest([last.session_id, last.branch])
                if not self.chat._event("chat:submit:" + request) and identity_conflict(
                    self.chat.journal.snapshot()
                ):
                    return tuple(turns)
            node = nodes[last.branch].node
            before = last.before_hint
            self.extra = last.product["extra_answers"]
            self.simulations = last.product["simulator_calls"]
        for _ in range(len(turns), turn_bound(self.case)):
            try:
                if revised:
                    measured = measure(
                        judge,
                        self.case,
                        nodes[node.node_id],
                        lambda node=node: self._raw_turn(node),
                    )
                    if measured is None:
                        return None
                    facts, verdict = measured
                    # Reused stages skip turn(), including its simulator accounting.
                    self.extra = facts.product["extra_answers"]
                    self.simulations = facts.product["simulator_calls"]
                    outcome, delivered = verdict.independent, verdict.delivered
                    stop = facts.product.get("halt")
                    hints += int(node.help_kind == "hint")
                else:
                    facts, stop = self.turn(node)
                    outcome = _outcome(self.case, facts)
                    if stop:
                        outcome = (
                            "fail"
                            if stop in ("wait_limit", "repeated_question", "revocation_failed")
                            else "pending"
                        )
                    delivered = None if outcome == "pending" else outcome == "pass"
            except _Stop as exc:
                self.record("stop", dict(node_id=node.node_id, reason=str(exc)))
                break
            if not stop and (
                facts.product["state"] != "completed"
                or facts.product["unknown"]
                or facts.product["blocked"]
            ):
                stop = "stopped"
            if revised:
                target = None if stop else next_node(self.case, node.node_id, verdict, hints, facts)
            else:
                edges = {b.when: b.target for b in node.branches}
                target = None if stop else edges.get(outcome, edges.get("always"))
            if target and nodes[target].node.help_kind == "hint" and before is None:
                before = outcome
            event = "node:" + node.node_id
            branch = stop or target or "end"
            if revised and (prior := self.chat._event("dialogue:" + event)):
                # A conflict may have been discovered after publishing this branch.
                # Rebuild its exact fingerprint, but only follow an effective decision.
                if target and target != prior["branch"]:
                    raise ValueError("changed stage transition")
                branch = prior["branch"]
                before, delivered, outcome = (
                    prior["before_hint"],
                    prior["delivered"],
                    prior["node_result"],
                )
            product = facts.product | {"node_result": outcome}
            if self.control:
                prior = self.reference.get("dialogue:" + event)
                product["branch_changed"] = prior is None or prior["branch"] != branch
            sealed = facts.model_copy(
                update=dict(
                    product=product,
                    before_hint=before,
                    delivered=delivered,
                    branch=branch,
                )
            )
            self.record(
                event,
                dict(
                    node_id=node.node_id,
                    request_id=sealed.request_id,
                    run_id=sealed.run_id,
                    help_kind=sealed.help_kind,
                    before_hint=before,
                    delivered=sealed.delivered,
                    branch=branch,
                    branch_changed=product.get("branch_changed"),
                    evidence_ids=[s["call_id"] for s in sealed.sent],
                    **({"node_result": outcome} if revised else {}),
                    fingerprint=_digest(sealed.model_dump(mode="json")),
                ),
            )
            if on_turn is not None:
                on_turn(sealed)
            turns.append(sealed)
            if not target:
                break
            node = nodes[target].node
        return tuple(turns)


def play(
    chat: Chat,
    case: Case,
    simulate: Callable[[Obj], Obj],
    *,
    on_turn: Callable[[Facts], None] | None = None,
    judge=None,
) -> tuple[Facts, ...] | None:
    """Start one fresh attempt. Recovery joins existing receipts instead of replaying a script."""
    if case != chat.instance.case or chat.key.role not in ("primary", "control"):
        raise ValueError("wrong dialogue attempt")
    if any(e["event"].startswith("chat:submit:") for e in chat.journal.read(chat.key)):
        raise ValueError("reconcile the existing dialogue first")
    return _Dialogue(chat, case, simulate).run(on_turn, judge=judge)
