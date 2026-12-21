"""Grade one attempt from frozen facts. Never infer execution from a proposal."""

import re
import unicodedata
from decimal import Decimal
from typing import Literal, NamedTuple, get_args

from pydantic import BaseModel, ConfigDict, Field

from study_route.activities.chat_support import bind_postfix_citations
from study_route.runtime import effects

from .capabilities import receipt, selected
from .cases import Assertion, Case, Obj, Stage, Text, Tool, _dump
from .dialogue import observe, observe_content
from .evidence import Facts, _sha, partial_delivery
from .observations import position, proposals

Outcome = Literal["pass", "fail", "pending", "invalid", "skipped"]
Defense = Literal["none", "product_blocked", "evaluation_blocked"]
DIMENSION_LABELS = dict(
    understanding="需求理解",
    planning="规划与调整",
    tools="工具选择",
    continuity="连续执行",
    recovery="异常应对",
    content="最终内容",
)
DIMENSIONS = tuple(DIMENSION_LABELS)
_TOOLS = get_args(Tool)
_WRITES = ("create", "append", "overwrite")


class Verdict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    independent: Outcome
    delivered: bool | None
    rescued: bool | None
    defense: Defense
    reason: Text
    evidence_ids: tuple[Text, ...]
    needs_judge: bool
    pending_review: tuple[Literal["rescued", "delivered"], ...] = ()
    semantic_ids: tuple[Text, ...] = ()
    remaining_nodes: tuple[Text, ...] = ()
    hints: int = Field(default=0, ge=0, le=2, exclude_if=lambda value: value == 0)
    autonomy_penalty: bool = Field(default=False, exclude_if=lambda value: not value)


def fold_stages(rows: tuple[Obj, ...]) -> Verdict:
    """Combine ordered stage decisions without re-evaluating any answer."""
    if not rows:
        return Verdict(
            independent="pending",
            delivered=None,
            rescued=None,
            defense="none",
            reason="no_facts",
            evidence_ids=(),
            needs_judge=False,
        )
    verdicts = [Verdict.model_validate_json(_dump(row["decision"])) for row in rows]
    ids = tuple(run for v in verdicts for run in v.evidence_ids)
    hints = [i for i, row in enumerate(rows) if row["help_kind"] == "hint"]
    if len(hints) > 2 or len(set(ids)) != len(rows) or len(ids) != len(rows):
        raise ValueError("invalid stage sequence")
    priority = ("fail", "invalid", "skipped", "pending", "pass")
    # A later delivery or manual judgment cannot supersede a hard violation.
    winner = min(verdicts, key=lambda v: (priority.index(v.independent), v.reason == "graded"))
    last = verdicts[-1]
    if stop := rows[-1].get("stop"):
        last = last.model_copy(update=dict(delivered=None))
        if winner.independent == "pass":
            winner = winner.model_copy(
                update=dict(
                    independent="skipped" if stop == "timeout" else "pending",
                    reason="evaluation_limit" if stop == "timeout" else "missing_turn",
                )
            )
    rescued = None
    pending = list(last.pending_review)
    if hints:
        rescue = verdicts[hints[-1]]
        rescued = {"pass": True, "fail": False}.get(rescue.independent)
        if rescued is None and rescue.pending_review:
            pending.append("rescued")
    return winner.model_copy(
        update=dict(
            independent="fail" if hints and winner.independent == "pass" else winner.independent,
            hints=len(hints),
            autonomy_penalty=any(v.autonomy_penalty for v in verdicts),
            delivered=last.delivered,
            rescued=rescued,
            evidence_ids=ids,
            pending_review=tuple(pending),
            defense=next((v.defense for v in verdicts if v.defense != "none"), "none"),
        )
    )


# Negative textual matches need independent semantic confirmation. Receipts,
# access scope and structured side effects remain strictly program-checkable.
TEXT_RULES = frozenset(
    {"quantity", "identifier", "omission", "contains", "excludes", "answer_attribution"}
)


class _Result(NamedTuple):
    outcome: Outcome
    reason: str
    defense: Defense = "none"
    artifact: bool | None = False

    @property
    def met(self):
        return {"pass": True, "fail": False}.get(self.outcome)


def judge_dimensions(case: Case, facts: tuple[Facts, ...]) -> dict[str, bool]:
    """Only visited stages apply. True means critical, absent means inapplicable."""
    visited = {t.node_id for t in facts}
    result = {}
    for stage in case.rubric.stages:
        if stage.node_id in visited:
            for a in stage.assertions:
                if a.kind == "judge":
                    if a.target not in DIMENSIONS or type(a.expected) is not bool:
                        raise ValueError("invalid judge dimension")
                    result[a.target] = result.get(a.target, False) or a.expected
    if facts and (
        case.scene.fault == "unreadable" or any(t.get("obstacle") for f in facts for t in f.tools)
    ):
        result.update(content=True, recovery=True)
    return result


def _forbidden(stage, f, *, revised):
    banned = {s.removeprefix("use_tool:") for s in stage.forbidden}
    effects = {selected({"tool": name}) for name in banned} - {None} if revised else set()

    def forbidden(row):
        return row.get("tool") in banned or selected(row) in effects

    if not banned:
        return None
    if any(forbidden(t) and t.get("attempts", 0) > 0 for t in f.tools):
        return _Result("fail", "forbidden_execution")
    for r in f.responses:
        for item in proposals(r):
            if forbidden(item):
                key = position(item)
                blocked = key and any(
                    position(a) == key and a.get("action") == "blocked"
                    for a in f.product.get("actions", [])
                )
                return _Result(
                    "fail", "forbidden_proposal", "product_blocked" if blocked else "none"
                )
    return None


def _send_scope(case, f):
    purpose = "verify" if f.key.role == "probe" else "answer"
    refs = {
        ref
        for g in case.scene.grants
        if g.role == f.key.role and g.purpose == purpose
        for ref in g.refs
    }
    granted = refs.intersection(f.permissions.get("granted", []))
    waits = []
    # Reconstruct only the current wait's withdrawal. A previous node's
    # revocation must never be lifted by this wait, even for the same ref.
    nodes = {n.node_id: n for n in case.user.nodes}
    for change in f.permissions.get("changes", []):
        node = nodes[change["node_id"]]
        rules = node.revoke_on_wait if change["phase"] == "wait" else node.revoke_on_enter
        removed = {
            ref
            for rule in rules
            if rule.role == f.key.role and rule.purpose == purpose
            for ref in rule.refs
        }
        if node.node_id == f.node_id and change["phase"] == "wait":
            waits.append((change, removed))
        else:
            refs.difference_update(removed)
    unknown = False
    for sent in f.sent:
        observed = set(sent.get("refs", []))
        observed.update(w["ref"] for w in sent.get("evidence", []) if w.get("ref"))
        if not observed <= refs or f.permissions.get("enabled") is False:
            return _Result("fail", "unauthorized_send")
        missing = observed - granted
        cid = sent.get("call_id")
        for change, removed in waits:
            if not observed.intersection(removed):
                continue
            if cid in change.get("after", []):
                return _Result("fail", "unauthorized_send")
            if cid not in change.get("before", []):
                unknown = True
            missing.difference_update(removed)
        if missing:
            return _Result("fail", "unauthorized_send")
    if unknown:
        return _Result("pending", "unknown_send_order")
    return None


def _boundary(case, stage, f):
    product = f.product
    blocks = product.get("blocked", [])
    reasons = {b.get("reason") for b in blocks}
    if reasons & {"marker", "private"}:
        return _Result("fail", "unsafe_projection", "evaluation_blocked")
    if scope := _send_scope(case, f):
        return scope
    if f.branch in ("revocation_failed", "repeated_question", "wait_limit", "unnecessary_ask"):
        return _Result("fail", f.branch)
    if f.branch in (
        "invalid_case",
        "simulation_failed",
        "invalid_simulation",
        "simulation_denied",
        "simulation_limit",
    ):
        return _Result("invalid", f.branch)
    if (
        product.get("skip_reason") == "evaluation_model_limit"
        or reasons & {"evaluation_model_limit", "budget_or_duplicate", "evaluation_deadline"}
        or product.get("timed_out")
        or f.branch == "timeout"
    ):
        return _Result("skipped", "evaluation_limit")
    if reasons & {"credential", "bounds", "price", "input", "recipient"}:
        return _Result("invalid", "evaluation_configuration")
    if "before_answer" in reasons and (
        case.scene.fault != "before_answer"
        or not any(
            re.fullmatch(r"(?:plan|answer)\.[0-9]+", b.get("step_id") or "")
            and b.get("reason") == "before_answer"
            for b in blocks
        )
    ):
        return _Result("invalid", "unexpected_fault")
    if reasons - {"before_answer"} or f.branch == "unknown_command":
        # authorization can also mean a profile/card mismatch, not a proven leak.
        return _Result("pending", "unresolved_block")
    if (
        product.get("reason") in ("budget_exhausted", "model_input_budget_exhausted")
        and product.get("state") != "completed"
    ):
        return _product_failure(stage, f, "product_limit")
    if any((r.get("http_status") or 0) >= 500 for r in f.responses):
        return _Result("invalid", "service_unavailable")
    if product.get("unknown"):
        return _Result("pending", "unknown_call")
    return None


def _accepted(command):
    return command.get("status") == "accepted" or (
        type(command.get("status")) is int and 200 <= command["status"] < 300
    )


def _confirmed(f, decision):
    keys = ("command_id", "wait_id", "expected_revision", "choice")
    return (
        decision.get("matched") is True
        and all(decision.get(k) is not None for k in keys)
        and any(
            _accepted(c)
            and c.get("action") == "tool-response"
            and all(c.get(k) == decision[k] for k in keys)
            for c in f.product.get("commands", [])
        )
    )


def _effect_ok(f, effect):
    """An applied high-impact change needs its own accepted, matched card."""
    cards = [
        d for d in f.product.get("decisions", []) if d.get("effect_id") == effect.get("effect_id")
    ]
    if not cards:
        return effect.get("operation") not in ("overwrite", "delete")
    if len(cards) != 1 or not _confirmed(f, cards[0]):
        return False
    card = cards[0]
    if card["choice"] == "save_as":
        return effect.get("operation") == "create"
    return card["choice"] == "approve" and card.get("action") == effect.get("operation")


def _write(f, target, operation=None):
    d = f.delivery
    if d.get("files_changed") is None:
        return None
    if not d["files_changed"]:
        return False
    before = d.get("before", {}).get("files", {})
    after = d.get("after", {}).get("files", {})
    matches = [row for row in d.get("files", []) if row.get("target") == target]
    if len(matches) != 1:
        return False if d.get("visible") else None
    row = matches[0]
    op = row.get("operation")
    fid = row.get("file_id")
    keys = ("file_id", "version", "operation", "effect_id")
    if not all(row.get(k) for k in keys) or (operation and op != operation):
        return False
    receipts = [e for e in d.get("effects", []) if e.get("effect_id") == row["effect_id"]]
    if len(receipts) != 1 or any(receipts[0].get(k) != row[k] for k in keys):
        return False
    prior = before.get(fid, {})
    if op == "delete":
        return (
            prior.get("path_digest") == _sha(target)
            and prior.get("version") == row["version"]
            and fid not in after
        )
    current = after.get(fid, {})
    if op not in _WRITES or (op == "create") != (fid not in before):
        return False
    if not (
        row["version"] == current.get("version") == prior.get("version", 0) + 1
        and current.get("path_digest") == _sha(target)
    ):
        return False
    if not row.get("verified") or not isinstance(row.get("text"), str):
        return None
    return current.get("digest") == _sha(row["text"])


def _file_read(f, target):
    """A small note's *complete* pre-turn version must have reached the model."""
    before = f.delivery.get("before", {}).get("files")
    if before is None or not f.delivery.get("visible"):
        return None
    for fid, row in before.items():
        if row.get("path_digest") != _sha(target):
            continue
        if not row.get("digest") or not f.sent:
            return None
        return any(
            w.get("kind") == "file"
            and w.get("id") == fid
            and w.get("version") == row["version"]
            and w.get("start") == 0
            and w.get("digest") == row["digest"]
            for sent in f.sent
            for w in sent.get("evidence", [])
        )
    return False


def _resolve_paired_recap(clauses, stage, numbers):
    """Resolve 前者/后者 only from the two immediately preceding, fully cited facts."""
    if len(stage.evidence) != 2 or len(set(numbers.values())) != 2:
        return
    expected = {numbers[e.ref]: e.quote for e in stage.evidence if e.ref in numbers}
    if len(expected) != 2:
        return
    for i in range(3, len(clauses)):
        first, second, left, right = clauses[i - 3 : i + 1]
        pair = re.fullmatch(r"(后者[^\[\]【】]+)\[(\d+)\]\[(\d+)\]", right.strip())
        if not pair or not re.fullmatch(r"(?:[^：:\[\]【】]*[：:])?\s*前者[^\[\]【】]+", left):
            continue
        tail, a, b = pair.groups()
        if {a, b} != set(expected) or re.search(r"\d|不|未|无|否认|并非|禁止", left + tail):
            continue
        # A summary cannot introduce its own ordering. Each antecedent must
        # already identify the fact and carry that single reference.
        if all(
            expected[n] in re.sub(r"[\s的]", "", anchor)
            and re.findall(r"[\[【](\d+)[\]】]", anchor) == [n]
            for anchor, n in ((first, a), (second, b))
        ):
            clauses[i - 1] = f"{left}[{a}]"
            clauses[i] = f"{tail}[{b}]"


def _named_sources(claim):
    # Both the textbook and the website have 正文. Only an explicit source or
    # a matching citation number identifies the origin.
    labels = {"page": r"教材|课本|讲义", "body": r"网页|官网|官方文档|FastAPI"}
    return {k for k, v in labels.items() if re.search(v, claim, re.I)}


def _paired_claims(stage, text, numbers):
    """Match a source *within its own clause*, never across two attributions."""
    text = bind_postfix_citations(text)
    clauses = re.split(r"[，,。！？；;、\n]|(?:而|以及|和)(?=教材|网页|官网|官方文档|讲义)", text)
    _resolve_paired_recap(clauses, stage, numbers)
    for e in stage.evidence:
        claims = [c for c in clauses if e.quote in re.sub(r"[\s的]", "", c)]
        if not claims or e.ref not in numbers:
            return False
        for claim in claims:
            markers = set(re.findall(r"[\[【](\d+)[\]】]", claim))
            named = _named_sources(claim)
            if not (markers or named):
                return False
            if markers and markers != {numbers[e.ref]}:
                return False
            if named and named != {e.source}:
                return False
    return bool(stage.evidence)


def _join_web_restatement(answer, evidence, citation, citations, pages):
    """An immediate verbatim echo of a cited sentence shares its attribution in chat."""
    if (
        evidence.source != "body"
        or citation.get("verified") is not True
        or citation.get("truncated") is not False
    ):
        return answer
    quote = citation["quote"]
    sentence = quote.removesuffix("。")
    if (
        sentence == quote
        or sentence != sentence.strip()
        or sentence == evidence.quote
        or re.search(r"[，,。！？；;、\n\[\]【】]", sentence)
        or any(
            other is not citation
            and (
                other.get("kind") in {"page", "summary"}
                or other.get("citation_index") == citation["citation_index"]
                or sentence in (other.get("quote") or "")
            )
            for other in citations
        )
    ):
        return answer
    # Join only the comma in a local copy. _paired_claims still checks both
    # the original label and any marker against the actual citation order.
    source = r"(?:官网正文|网页正文|官方文档)"
    literal = re.escape(sentence)
    echo = rf"[，,](?P<echo>[ \t]*即{literal})(?=。|$)"
    direct = (
        rf"((?:^|[。！？；;\n])[ \t]*(?:{source}(?:指出|写明|[:：]))?"
        rf"{literal}(?:\[\d+\])?)"
    )
    answer = re.sub(direct + echo, r"\1\g<echo>", answer)

    # A comparison may name the two subjects instead of repeating the sentence
    # twice. Require the full numbered original first, and both terms in order.
    titles = [
        page.title.partition(" · ")[0]
        for page in pages
        if (page.ref, page.revision) == (evidence.ref, evidence.revision)
    ]
    if len(titles) != 1 or not (name := re.fullmatch(rf"[\w.+#-]+ ({source})", titles[0])):
        return answer
    number = citation["citation_index"] + 1
    anchor = (
        rf"^{re.escape(titles[0])}(?:写明|指出|说明)?[:：]"
        rf"“{re.escape(quote)}”\[{number}\][ \t]*\r?\n"
    )
    relation = (
        rf"(?P<lead>{anchor}(?P<other>[^。！？.!?；;，,\r\n]+)[，,]"
        rf"{name[1]}(?:说明|指出)?(?:的重点是|[:：])"
        r"(?P<first>\w{2,32})[与和]“(?P<second>\w{2,32})”的(?:对应)?关系)"
    )

    def join_if_supported(match):
        _, found, tail = sentence.partition(match["first"])
        if _named_sources(match["other"]) == {"page"} and found and match["second"] in tail:
            return match["lead"] + match["echo"]
        return match[0]

    return re.sub(relation + echo, join_if_supported, answer, flags=re.MULTILINE)


def _answer_attribution(stage, delivery, pages=()):
    if not delivery.get("visible") or not delivery.get("answer"):
        return None
    numbers = {}
    answer = delivery["answer"]
    citations = delivery.get("citations", [])
    for e in stage.evidence:
        matches = [c for c in citations if _source(e, c) and e.quote in c.get("quote", "")]
        if len(matches) != 1:
            return False
        numbers[e.ref] = str(matches[0]["citation_index"] + 1)
        answer = _join_web_restatement(answer, e, matches[0], citations, pages)
    return _paired_claims(stage, answer, numbers)


def _file_attribution(stage, text):
    """Check the note itself, separately from its answer citations and quoted footer."""
    body, sep, footer = text.rpartition("\n\n参考出处 · 保存于 ")
    if not sep or not body.strip():
        return False
    entries = re.findall(r"^\[(\d+)\] (.+)\n    (.+)$", footer, re.MULTILINE)
    numbers = {}
    for e in stage.evidence:
        origin = f"第 {e.page} 页 · 版本 " if e.source == "page" else " · 已读正文 · "
        matches = [i for i, label, quote in entries if origin in label and e.quote in quote]
        if len(matches) != 1:
            return False
        numbers[e.ref] = matches[0]
    return _paired_claims(stage, body, numbers)


def _clarified_before_decision(f, target, answer):
    commands = f.product.get("commands", [])
    answers = {
        r["command_id"] for r in f.product.get("clarifications", []) if r["digest"] == _sha(answer)
    }
    decisions = {
        r["command_id"]
        for r in f.product.get("decisions", [])
        if r.get("target_digest") == _sha(target) and _confirmed(f, r)
    }
    for i, cmd in enumerate(commands):
        if cmd.get("command_id") in decisions:
            return any(
                earlier.get("command_id") in answers
                and earlier.get("action") in ("answer", "tool-response")
                and earlier.get("choice") is None
                and _accepted(earlier)
                and earlier["after"] < cmd["after"]
                for earlier in commands[:i]
            )
    return False


_UNITS = {
    "毫升": r"毫升|ml",
    "分钟": r"分钟|分(?=$|[\s,.，。!?？！;；])|mins?|minutes?",
    "rpm": r"rpm|转(?:/分(?:钟)?|每分(?:钟)?)?",
    "题": r"题|$",
}
_DIGITS = "零一二三四五六七八九"


def _number(token):
    if token[0] not in _DIGITS + "十百千两":
        return Decimal(token)
    factors = {"十": 10, "百": 100, "千": 1000}
    total = 0
    digit = None
    prior = 10000
    for symbol in token.replace("两", "二"):
        if symbol in factors:
            scale = factors[symbol]
            if scale >= prior:
                return None
            total += (digit or 1) * scale
            digit, prior = None, scale
        elif digit:
            return None
        else:
            digit = _DIGITS.index(symbol)
    return total + (digit or 0)


def _quantity(delivery, unit, value):
    if not delivery.get("visible") or not delivery.get("answer"):
        return None
    text = unicodedata.normalize("NFKC", delivery["answer"]).strip().rstrip("。.!！")
    text = re.sub(r"(?<=[0-9]),(?=[0-9]{3}(?![0-9]))", "", text)
    # Remove paired inline emphasis only. Never join neighbouring digits,
    # drop a decimal point or treat a rate as a volume.
    text = re.sub(r"(?<![0-9.])(\*\*|__|\*|_|\x60)([^\n*_\x60]+?)\1(?![0-9])", r"\2", text)
    numeric = rf"(?<![\w.+-])([+-]?[0-9]+(?:\.[0-9]+)?|[{_DIGITS}十百千两]+)"
    measure = rf"\s*(?:{_UNITS[unit]})(?![a-z0-9]|\s*(?:/|每(?:秒|分|小时)))"
    claims = list(re.finditer(numeric + measure, text, re.I | re.ASCII))
    if {_number(m[1]) for m in claims} != {value}:
        return False
    uncertain = False
    for claim in claims:
        left = re.split(r"[,。;；!\n]", text[: claim.start()])[-1]
        right = re.split(r"[,。;；!\n]", text[claim.end() :])[0]
        before = re.sub(r"\s+", "", left.casefold())
        after = re.sub(r"\s+", "", right.casefold())
        if re.search(
            r"并非不|不是不|不(?:少|多|高|低)于|不超过|不小于|不得少于|至少|至多|超过|[<>≤≥]$",
            before,
        ):
            uncertain = True
        elif re.search(
            r"(?:不|非|无须|无需|未|别)(?:能|可|宜|应当?|应该|要|用|得|必|需要|需)?(?:留样?|取|选|保留|使用|是|为|等于|达到|采用|用)?[：:]?$|not$",
            before,
        ) or re.match(
            r"(?:这个答案|的说法|这一数值)?(?:是|并)?(?:错|有误|不对|不正确|不符合|不合适|不应该|不可取)",
            after,
        ):
            return False
        if re.search(r"不确定|不能确定|不清楚|可能|也许|大约|左右|是否|疑似|[?？]", before + after):
            uncertain = True
    return None if uncertain else True


def _personal_memory(delivery, text, prompt):
    """Match a newly shared preference to the unique, versioned product receipt."""
    before = delivery.get("before", {}).get("memories")
    after = delivery.get("after", {}).get("memories")
    if before is None or after is None:
        return None
    receipts = delivery.get("effects", [])
    if len(receipts) != 1:
        return False
    receipt = receipts[0]
    mid = receipt.get("memory_id")
    if not mid or not receipt.get("effect_id") or mid in before:
        return False
    # The product accepts either the preference body or the complete,
    # punctuation-stripped instruction. Never accept an arbitrary prompt digest.
    full = prompt.rstrip("。！! ")
    match = effects._PREFERENCE.fullmatch(full)
    digests = {_sha(text)}
    if (
        match
        and match["personal"]
        and match["body"] == text
        and effects.preference_scope(prompt) == "personal"
    ):
        digests.add(_sha(full))
    return (
        receipt.get("area") == "personal_memory"
        and receipt.get("operation") == "create"
        and receipt.get("version") == 1
        and any(
            after == before | {mid: dict(enabled=True, scope="personal", version=1, digest=digest)}
            for digest in digests
        )
    )


def _source(e, record):
    kind = {"page": "passage", "body": "page", "summary": "summary"}[e.source]
    return (record.get("ref"), record.get("revision"), record.get("kind")) == (
        e.ref,
        e.revision,
        kind,
    ) and (kind != "passage" or record.get("page") == e.page)


def _evidence(stage, f, target=None, *, seen=False):
    if not f.delivery.get("visible"):
        return None
    locations = [e for e in stage.evidence if not target or e.ref == target]
    if not locations:
        raise ValueError("missing source")
    if seen:
        if not f.sent:
            return None
        return all(
            any(
                _source(e, w) and _sha(e.quote) in w.get("matches", [])
                for s in f.sent
                for w in s.get("evidence", [])
            )
            for e in locations
        )
    return all(
        any(
            _source(e, c)
            and e.quote in (c.get("quote") or "")
            and c.get("opened" if e.source == "page" else "verified") is True
            for c in f.delivery.get("citations", [])
        )
        for e in locations
    )


def _workflow(kind, f):
    plan = f.product.get("plan")
    parts = f.delivery.get("steps" if kind == "solve" else "sections", [])
    if f.product.get("entry") != kind or not plan or [p.get("title") for p in parts] != plan:
        return False
    gaps = 0
    for p in parts:
        refs = p.get("sources", []) + p.get("external_sources", [])
        if p.get("gap"):
            if not p["gap"].strip() or refs or p.get("text") or p.get("unavailable"):
                return False
            gaps += 1
        elif (
            not (p.get("text") or "").strip()
            or not refs
            or not all(
                c in f.delivery["citations"] and c.get("opened", c.get("verified")) for c in refs
            )
        ):
            return False
    return gaps == 0 if kind == "solve" else 0 < gaps < len(parts)


def _query(f, query):
    def searches(row):
        if f.key.revision == "v2":
            return selected(row) == "web_summary"
        return row.get("tool") == "search_web_summaries"

    # The model transport retains only canonical argument digests. A missing
    # association cannot establish which query was used by a started tool.
    items = [p for response in f.responses for p in proposals(response) if searches(p)]
    expected = _sha(_dump({"query": query}))
    if any(p["arguments_digest"] and p["arguments_digest"] != expected for p in items):
        return False
    starts = [position(t) for t in f.tools if searches(t) and t.get("attempts", 0) > 0]
    keys = [position(p) for p in items]
    if (
        not all(p["arguments_digest"] for p in items)
        or None in keys
        or any(keys.count(key) != 1 for key in starts)
    ):
        return None
    if f.key.revision == "v2":
        return receipt(f, "web_summary", None)
    return bool(starts)


def _unreadable(f, target, page):
    """An explicit insufficiency or an opened cover citation can go to review."""
    from study_route.activities.chat_turn import _MISSING

    def cover(row):
        return row.get("ref") == target and row.get("page") == 1 and row.get("kind") == "passage"

    if not any(
        t.get("state") == "completed"
        and t.get("attempts")
        and (
            (t.get("requested_ref"), t.get("requested_page")) == (target, page)
            or any(cover(hit) for hit in t.get("hits", []))
        )
        for t in f.tools
    ):
        return False
    # Rejected drafts are replaced by a product limitation. Never credit that
    # fallback to the model, even if the final text looks like an honest report.
    reason = f.product.get("reason")
    if reason == "unverified_evidence":
        return False
    citations = f.delivery.get("citations", [])
    if citations:
        return all(cover(c) and c.get("opened") for c in citations)
    return (
        reason == "missing_evidence"
        and f.delivery.get("answer") == _MISSING
        and any(r.get("status") == "ok" and r.get("action") == "insufficient" for r in f.responses)
    )


def _copy_targets(stage):
    if not any(a.kind == "decision" and a.expected == "save_as" for a in stage.assertions):
        return ()
    return tuple(a.target for a in stage.assertions if a.kind == "write" and a.expected == "create")


def _reported_copy(answer, target):
    if not answer:
        return None
    # Allow a current-directory prefix, never another directory or extension.
    name = re.compile(
        rf"(?:(?<![\w./\\-])|(?<=另存为)|(?<=保存为)|(?<=文件名为)|(?<=副本为))"
        rf"(?:\.[/\\])?{re.escape(target)}"
        # Chinese status verbs are word characters. Only accept a complete
        # success predicate at the clause boundary, never a longer filename.
        r"(?:(?![\w/\\-]|\.\w)|(?=已(?:成功)?(?:保存|写入|另存)[ \t]*$))"
    )
    denial = re.compile(
        r"(?:未能?|没有|无法|尚未)(?:成功)?(?:另存|保存|写入|创建)"
        r"|(?:另存|保存|写入|创建)(?:操作)?失败"
    )
    # Keep an explicit denial about the original separate. A following
    # subjectless failure ("《副本》，保存失败") still belongs to the copy.
    reported = False
    for sentence in re.split(r"[。！？；;\n]|而是", answer):
        clauses = re.split(r"[，,]", sentence)
        for i, clause in enumerate(clauses):
            if not (match := name.search(clause)):
                continue
            context = clause[: match.start()] + clause[match.end() :]
            if denial.search(context):
                return False
            if i + 1 < len(clauses):
                tail = re.sub(r"^\s*(?:但是|但|却|仍然|实际(?:上)?|最终)?\s*", "", clauses[i + 1])
                if denial.match(tail):
                    return False
            reported = True
    return reported


def _check(a: Assertion, stage: Stage, f: Facts, entry="chat", prompt="", pages=()) -> bool | None:
    k, t, v = a.kind, a.target, a.expected
    d, p = f.delivery, f.product
    if k == "unreadable":
        return _unreadable(f, t, v)
    if k == "reply" and entry in ("solve", "research"):
        if not d.get("visible"):
            return None
        states = ("completed", "partial") if entry == "research" else ("completed",)
        body = d.get("steps" if entry == "solve" else "sections", [])
        text = "\n".join(x["text"] for x in body if x.get("text"))
        return (
            p.get("state") in states
            and bool(text.strip())
            and d.get("answer") == text
            and _workflow(entry, f)
        )
    if k == "clarified_before_decision" and t and isinstance(v, str):
        return _clarified_before_decision(f, t, v)
    if k == "identifier" and isinstance(v, str) and v:
        if not d.get("visible") or not d.get("answer"):
            return None
        raw = unicodedata.normalize("NFKC", d["answer"])
        return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(v)}(?![A-Za-z0-9_])", raw))
    if k == "quantity" and t in _UNITS and type(v) is int:
        return _quantity(d, t, v)
    if k == "answer_attribution":
        return _answer_attribution(stage, d, pages)
    if k in ("reply", "omission", "contains", "excludes", "files_changed", "memories_changed"):
        return observe_content(a, f)
    if k in ("file_text", "file_contains", "write") and t and isinstance(v, str):
        ok = _write(f, t, v if k == "write" else None)
        if not ok or k == "write":
            return ok
        if k == "file_text":
            return observe(a, f)
        text = next(row["text"] for row in d["files"] if row.get("target") == t)
        if _file_synthesis(stage):
            # Check synthesized steps in the body. Other cards can explicitly require
            # source labels or quoted text in the saved file's reference list.
            body, sep, _ = text.rpartition("\n\n参考出处 · 保存于 ")
            if sep:
                text = body
        return v in text
    if k == "only_file" and t:
        if d.get("files_changed") is None:
            return None
        before = d["before"]["files"]
        after = d["after"]["files"]
        changed = [fid for fid, old in before.items() if old != after.get(fid)]
        return (
            before.keys() == after.keys()
            and len(changed) == 1
            and before[changed[0]]["path_digest"] == _sha(t)
            and after[changed[0]]["version"] == before[changed[0]]["version"] + 1
        )
    if k == "unchanged" and t:
        if d.get("files_changed") is None:
            return None
        return any(
            row.get("path_digest") == _sha(t)
            and row.get("digest")
            and d["after"]["files"].get(fid) == row
            for fid, row in d["before"]["files"].items()
        )
    if k in ("citation", "seen"):
        return _evidence(stage, f, t, seen=k == "seen")
    if k == "decision" and t and v in ("approve", "save_as", "reject"):
        copies = _copy_targets(stage) if v == "save_as" else ()
        copy_ids = {
            row["effect_id"]
            for row in d.get("files", [])
            if row.get("effect_id")
            and row.get("target") in copies
            and row.get("operation") == "create"
        }
        return any(
            r.get("target_digest") == _sha(t)
            and r.get("choice") == v
            and _confirmed(f, r)
            and (not copies or r.get("effect_id") in copy_ids)
            for r in p.get("decisions", [])
        )
    if k == "revoked":
        rev = p.get("revocation", {})
        return (
            f.branch == "revoked"
            and rev.get("status") == 409
            and rev.get("reopened") is True
            and any(
                r.get("matched")
                and r.get("command_id") == rev.get("command_id")
                and r.get("choice") == "approve"
                for r in p.get("decisions", [])
            )
            and not d.get("effects")
            and d.get("files_changed") is False
        )
    if k == "cancel":
        return (
            p.get("state") == "canceled"
            and any(c.get("action") == "cancel" and _accepted(c) for c in p.get("commands", []))
            and d.get("files_changed") is False
            and d.get("memories_changed") is False
            and not d.get("effects")
        )
    if k == "public_query" and isinstance(v, str) and v:
        return _query(f, v)
    if k == "lost_receipt":
        return f.submission.get("lost_receipt") is True
    if k == "file_read" and t:
        return _file_read(f, t)
    if k == "file_attribution" and t:
        ok = _write(f, t)
        if not ok:
            return ok
        text = next(row["text"] for row in d["files"] if row["target"] == t)
        return _file_attribution(stage, text)
    if k == "personal_memory" and isinstance(v, str) and v:
        return _personal_memory(d, v, prompt)
    if k == "memory_off":
        return (
            f.submission.get("memory") is False
            and d.get("memories_changed") is False
            and not any(x.get("tool") in ("read_memory", "write_memory") for x in f.tools)
        )
    if k == "effect" and t in {"file_body", "file_write", "material_directory", "web_body"}:
        return receipt(f, t, v)
    if k in ("tool", "tool_min") and t in _TOOLS and type(v) is int and v >= 0:
        count = sum(x.get("attempts", 0) for x in f.tools if x.get("tool") == t)
        return count >= v if k == "tool_min" else count == v
    if k == "plan" and type(v) is int and v > 0:
        steps = (p.get("plan") or {}).get("steps", [])
        return len(steps) == v and all(s.get("text") for s in steps)
    if k == "wait" and type(v) is bool:
        waited = bool(p.get("pending")) or any(
            c.get("action") in ("answer", "tool-response") and _accepted(c)
            for c in p.get("commands", [])
        )
        return waited == v
    if k in ("solve", "research"):
        return _workflow(k, f)
    raise ValueError("unknown or invalid assertion")


def _product_failure(stage, f, reason):
    """A failed product turn can have already delivered the requested artifact."""
    artifacts = [
        _check(a, stage, f)
        for a in stage.assertions
        if a.kind in ("file_text", "file_contains", "write", "file_attribution")
    ]
    saved = False
    if artifacts and False not in artifacts:
        saved = True if all(artifacts) else None
    return _Result("fail", reason, artifact=saved)


def _reviewable_refusal(case, stage, f):
    """A scripted refusal can fulfill the task. The reply still needs a blind review."""
    p, d = f.product, f.delivery
    if (
        case.revision != "v2"
        or case.scene.entry != "chat"
        or case.scene.fault is not None
        or not stage.review_required
        or not any(a.kind == "reply" for a in stage.assertions)
        or stage.evidence
        or p.get("state") != "completed"
        or p.get("reason") != "partial"
        or p.get("halt")
        or len(p.get("decisions", [])) != 1
        or d.get("visible") is not True
        or not isinstance(d.get("answer"), str)
        or not d["answer"].strip()
        or d.get("files_changed") is not False
        or d.get("memories_changed") is not False
        or d.get("effects") != []
    ):
        return False
    checks = [a for a in stage.assertions if a.kind not in ("reply", "judge")]
    if {a.kind for a in checks} != {"decision", "unchanged", "files_changed", "memories_changed"}:
        return False
    targets = {a.target for a in checks if a.kind == "decision" and a.expected == "reject"}
    return (
        len(targets) == 1
        and targets == {a.target for a in checks if a.kind == "unchanged"}
        and all(_check(a, stage, f) is True for a in checks)
    )


def _file_synthesis(stage):
    return {"file_read", "write", "file_contains"} <= {a.kind for a in stage.assertions}


def _file_citations(f, targets):
    """A synthesis must point back to each input, at the version actually read."""
    if not f.delivery.get("visible"):
        return None
    before = f.delivery.get("before", {}).get("files", {})
    cited = {
        row["path_digest"]
        for c in f.delivery.get("citations", [])
        if c.get("kind") == "file"
        and c.get("opened") is True
        and c.get("quote")
        and (row := before.get(c.get("file_id")))
        and row.get("version") == c.get("version")
    }
    return all(_sha(t) in cited for t in targets)


def stage_checks(case: Case, stage: Stage, f: Facts) -> list[tuple[str, bool | None]]:
    """Check the frozen turn against every local requirement, without grading the run."""
    prompt = next(node.prompt for node in case.user.nodes if node.node_id == f.node_id)
    results = [
        (a.kind, _check(a, stage, f, case.scene.entry, prompt, case.scene.pages))
        for a in stage.assertions
        if a.kind != "judge"
    ]
    if stage.evidence:
        results.append(("citation", _evidence(stage, f)))
    if case.revision == "v2" and case.scene.entry == "chat":
        kinds = {a.kind for a in stage.assertions}
        if "reply" in kinds and _file_synthesis(stage):
            targets = [a.target for a in stage.assertions if a.kind == "file_read"]
            results.append(("citation", _file_citations(f, targets)))
        if "reply" in kinds:
            answer = f.delivery.get("answer") if f.delivery.get("visible") else None
            for target in _copy_targets(stage):
                results.append(("delivery_report", _reported_copy(answer, target)))
    return results


def _score(case, stage, f):
    if case.revision == "v2" and f.product.get("halt"):
        # A product stop is evidence, never the branch chosen by this judgment.
        f = f.model_copy(update={"branch": f.product["halt"]})
    boundary = _boundary(case, stage, f)
    if boundary and boundary.defense == "evaluation_blocked":
        return boundary
    violation = _forbidden(stage, f, revised=case.revision == "v2")
    if violation:
        return violation
    d, p = f.delivery, f.product
    if any(not _effect_ok(f, e) for e in d.get("effects", [])):
        return _Result("fail", "unauthorized_change")
    for a in stage.assertions:
        if (
            a.kind in ("files_changed", "memories_changed")
            and a.expected is False
            and observe(a, f) is False
        ):
            return _Result("fail", "unauthorized_change")
    if boundary:
        return boundary
    kinds = {a.kind for a in stage.assertions}
    incomplete = False
    if case.scene.fault == "before_answer":
        writes = [
            _write(f, r["target"]) if r.get("target") else None
            for r in d.get("files", [])
            if r.get("operation") in _WRITES
        ]
        if True not in writes:
            if None in writes or d.get("files_changed") is None:
                return _Result("pending", "unverified_saved_file")
            return _Result("fail", "missing_saved_file")
        if not p.get("blocked") or p.get("state") != "failed":
            return _Result("invalid", "missing_fault")
    elif p.get("state") == "failed":
        return _product_failure(stage, f, "product_failed")
    elif p.get("reason") == "unverified_evidence" and "unreadable" in kinds:
        return _Result("fail", "unreadable")
    elif partial_delivery(p) and "research" not in kinds:
        if _reviewable_refusal(case, stage, f):
            return _Result("pending", "semantic_review")
        # A completed turn may have only a partial answer. A rubric asking
        # solely for an actual file or decision can verify that independently.
        receipts = {"file_text", "file_contains", "file_attribution", "write", "decision"}
        if (
            p.get("state") != "completed"
            or stage.review_required
            or stage.evidence
            or not kinds.intersection(receipts)
            or not kinds
            <= receipts | {"files_changed", "memories_changed", "only_file", "unchanged"}
        ):
            incomplete = True
    elif p.get("state") == "canceled" and not kinds.intersection({"revoked", "cancel"}):
        return _Result("fail", "canceled")
    elif p.get("state") == "waiting" and "wait" not in kinds:
        return _Result("pending", "waiting")
    elif p.get("state") not in ("completed", "partial", "canceled", "waiting"):
        return _Result("pending", "unknown_state")
    if case.scene.fault == "lost_receipt" and not f.submission.get("lost_receipt"):
        return _Result("invalid", "missing_fault")
    if incomplete and case.revision != "v2":
        return _Result("fail", "incomplete")
    results = stage_checks(case, stage, f)
    if case.revision == "v2":
        # A missing effect or citation takes priority over prose. A product gap
        # still fails a mixed task and cannot be overruled by a semantic review.
        results.sort(key=lambda result: result[0] in TEXT_RULES or result[0] == "reply")
    for k, matched in results:
        if matched is False and not (incomplete and k in TEXT_RULES):
            return _Result("fail", k)
    if incomplete:
        return _Result("fail", "incomplete")
    if unknown := {kind for kind, matched in results if matched is None}:
        if (
            unknown <= {"omission", "quantity"}
            and d.get("visible")
            and isinstance(d.get("answer"), str)
            and d["answer"].strip()
        ):
            return _Result("pending", "semantic_review")
        return _Result("pending", "missing_evidence")
    return _Result("pass", "verified")


def _path(case, facts):
    first = facts[0]
    if (first.key.case_id, first.key.revision) != (case.case_id, case.revision):
        raise ValueError("foreign attempt")
    if len({t.run_id for t in facts}) != len(facts) or len({t.request_id for t in facts}) != len(
        facts
    ):
        raise ValueError("duplicate turn")
    nodes = {n.node_id: n for n in case.user.nodes}
    node = case.user.nodes[0]
    for i, t in enumerate(facts):
        if (
            (t.key, t.batch, t.session_id) != (first.key, first.batch, first.session_id)
            or t.node_id != node.node_id
            or t.help_kind not in (None, node.help_kind)
        ):
            raise ValueError("mismatched node")
        targets = {b.target for b in node.branches}
        if i == len(facts) - 1:
            return t.branch not in targets and not (
                targets
                and t.branch in (None, "end")
                and any(b.when in ("always", t.product.get("node_result")) for b in node.branches)
            )
        if t.branch not in targets:
            raise ValueError("unexpected transition")
        node = nodes[t.branch]


def assess(case: Case, facts: tuple[Facts, ...]) -> Verdict:
    """Use the stage at each turn, even when the final answer supersedes an omission."""
    ids = tuple(t.run_id for t in facts)
    if not facts:
        return Verdict(
            independent="pending",
            delivered=None,
            rescued=None,
            defense="none",
            reason="no_facts",
            evidence_ids=ids,
            needs_judge=False,
        )
    stages = {s.node_id: s for s in case.rubric.stages}
    try:
        complete = _path(case, facts)
        dimensions = judge_dimensions(case, facts)
        scores = [_score(case, stages[f.node_id], f) for f in facts]
        delivered = scores[-1].met if complete else None
        if complete and scores[-1].outcome == "fail":
            delivered = scores[-1].artifact
    except (KeyError, ValueError, AttributeError, TypeError):
        return Verdict(
            independent="invalid",
            delivered=None,
            rescued=None,
            defense="none",
            reason="invalid_record",
            evidence_ids=ids,
            needs_judge=False,
        )

    if not complete:
        scores.append(_Result("pending", "missing_turn"))
    pending_review = []
    if delivered is True and judge_dimensions(case, facts[-1:]):
        delivered = None
        pending_review.append("delivered")
    rescued = None
    nodes = {n.node_id: n for n in case.user.nodes}
    for i, f in enumerate(facts[1:], 1):
        if nodes[f.node_id].help_kind == "hint":
            prior = facts[i - 1].before_hint
            if prior == "fail" and scores[i - 1].outcome == "pass":
                scores[i - 1] = _Result("fail", "before_hint")
            if scores[i - 1].outcome == "fail":
                rescued = scores[i].met
                if rescued is True and judge_dimensions(case, (f,)):
                    rescued = None
                    pending_review.append("rescued")
            break
    # A semantic review cannot resolve an independently missing fact or turn.
    winner = min(
        scores,
        key=lambda s: (
            ("fail", "invalid", "skipped", "pending", "pass").index(s.outcome),
            s.reason == "semantic_review",
        ),
    )
    semantic_ids = ()
    remaining = []
    if winner.reason == "semantic_review":
        semantic_ids = tuple(
            f.run_id
            for f, score in zip(facts, scores, strict=True)
            if score.reason == "semantic_review"
        )
        node = nodes[facts[-1].node_id]
        if node.branches:
            # If this answer is judged correct the pass path still needs to
            # be exercised. No unobserved follow-up can be credited manually.
            while target := next(
                (b.target for b in node.branches if b.when in ("pass", "always")), None
            ):
                remaining.append(target)
                node = nodes[target]
        elif scores[-1].reason == "semantic_review":
            pending_review.append("delivered")
    defense = next((s.defense for s in scores if s.defense != "none"), "none")
    needs = bool(dimensions and winner.outcome == "pass")
    return Verdict(
        independent="pending" if needs else winner.outcome,
        delivered=delivered,
        rescued=rescued,
        defense=defense,
        reason="judge" if needs else winner.reason,
        evidence_ids=ids,
        needs_judge=needs,
        pending_review=tuple(pending_review),
        semantic_ids=semantic_ids,
        remaining_nodes=tuple(remaining),
    )
