"""Host-owned constraints on a learning request. These never confer permissions."""

import re

from study_route.runtime import effects

# Treat quoted commands and a translation payload as data, not as instructions.
_QUOTED = re.compile(
    r'“[^”]*”|「[^」]*」|『[^』]*』|‘[^’]*’|"[^"]*"|`[^`]*`'
    r"|(?<!\w)'[^'\n]*'(?!\w)"
)
# Consume the instruction and its quoted object in one pass. Only an
# unbounded translation payload defaults to the remainder of its line.
_PAYLOAD = re.compile(
    rf"{_QUOTED.pattern}|(?:翻译|转述|复述|translate)[^。！？\n:：]{{0,16}}[：:][ \t]*"
    rf"(?:{_QUOTED.pattern}|[^\n]*)",
    re.I,
)
_SOURCE = r"(?:资料|讲义|课件|教材|课本|原文|选段)"
# A course, date or section name is open-ended. Keep the object in a single
# clause. '材料' can also mean ingredients, so bind modifiers to a document.
_QUALIFIER = r"[^，。、！？：,:!?;；\n]{0,28}?"
_OBJECT = rf"(?:材料|{_QUALIFIER}(?:{_SOURCE}|[份篇的]材料))"
# 按 can describe a method or order of work. Only a direct noun phrase,
# a quantity or a possessive binds it to the source of an answer.
_COUNT = r"[这那每]?[零一二两三四五六七八九十百几多\d]{0,6}[篇份本册]"
_DOCUMENT = rf"(?:{_COUNT}|{_QUALIFIER}(?<![里中内上])的|《[^》\n]+》)?(?:{_SOURCE}|材料)"
_BY = rf"(?:按照?|依照){_DOCUMENT}"
_EN_SOURCE = r"\b(?:notes|materials?|slides?|textbooks?|passage|document|sources?)\b"
# A workspace name can contain a library noun. Do not impose a second,
# unrelated source on "according to notes.md". Other nouns in the same
# instruction still count. This mask never alters answer or tool arguments.
_EXT = r"\.(?:md|txt|csv|json)"
_FILE_NAME = re.compile(rf"《[^《》\n]+{_EXT}》|(?:{_SOURCE}|材料|{_EN_SOURCE}){_EXT}", re.I)
# Reporting, asking about a report, and asking someone to read are different
# relationships. A learner can supply a fact and then ask an unrelated question.
_REPORT = rf"{_SOURCE}(?:中|里|上)?(?:明确)?(?:指出|提到|记载|写道|写着|显示|说(?!明)|规定)"
_INTERROGATIVE = r"(?:怎么|如何|有没有|是否|怎样)"
_ASKS_REPORT = (
    rf"{_REPORT}[，,:：]?[^，。！？；,!?;\n]{{0,64}}"
    r"(?:[？?]|什么|如何|怎么|是否|哪[里些个]|谁|何时|多少)"
    rf"|{_SOURCE}[里中上](?:是)?(?:{_INTERROGATIVE}|写了什么|说了什么|哪里)"
    rf"|{_SOURCE}(?:(?:对|关于){_QUALIFIER})?是?{_INTERROGATIVE}"
    r"(?:说|写[了明着道]|讲|定义|描述|介绍|提[到及出]|规定|解释|记载)"
)
# Only bind an imperative at a clause boundary. A completed reading is
# context unless the next action depends on it.
_START = r"(?:^|(?<=[，。！？；,!?;\n]))\s*(?:请|帮我|麻烦|你|能否?|先|再){0,5}"
_READ = (
    rf"{_START}(?:回到|(?P<verb>[查看读翻])(?:一?(?P=verb)|一?[下遍眼次])?){_DOCUMENT}"
    r"(?=$|[\s，。！？；,!?;的里中上内]|确认|核实|回答)"
    rf"|{_START}[查看读翻]完{_DOCUMENT}再"
    rf"|(?:^|(?<=[.!?;,\n]))\s*(?:please )?(?:consult|check|read) (?:the |my |these )?{_EN_SOURCE}"
)
# Use as evidence, as distinct from studying or talking about the document.
_FROM = (
    rf"(?:用|使用){_DOCUMENT}(?:来)?(?:回答|说明|解释|核对|作答)"
    rf"|(?:去|从|在)?{_DOCUMENT}[里中上](?:面)?(?:[查找](?!到[了过])|的(?:依据|出处|原句))"
)

# An exclusion must attach to the act of using another source. Mentioning
# outside material, or declining to edit it, says nothing about this answer.
_EXCLUDES_OTHERS = (
    rf"(?:除了?{_DOCUMENT}(?:以?外)?[，,]?(?:其他|其余|别的)|{_DOCUMENT}[以之]外)"
    r"[^，。！？；,!?;\n]{0,8}(?:别|禁止|不[要能许得可])(?:使?用|参考|引用)"
    rf"|\b(?:use|cite|consult|stick to) [^,.!?\n]{{0,32}}{_EN_SOURCE} and nothing else\b"
)

# An exclusive factual basis also rules out other authorized sources.
_EXCLUSIVE = re.compile(
    rf"(?:只|仅|严格)(?:能|可|允许)?(?:{_BY}|(?:根据|依据|基于|用|参考|使用|以|从|看|引用|摘录|限于?){_OBJECT})"
    rf"|(?:只|仅)想[看听]{_DOCUMENT}|(?:局?限于|限定在){_DOCUMENT}|{_EXCLUDES_OTHERS}"
    rf"|以{_OBJECT}为(?:准|限|唯一依据)"
    r"|\b(?:only (?:use|from|based on)|(?:use|using|consult) only|based (?:solely|only) on)\b"
    rf"[^,.!?\n]{{0,38}}{_EN_SOURCE}",
    re.I,
)
_SOURCE_REQUEST = re.compile(
    rf"(?:根据|依据|基于|结合|对照|查阅|查一下|核对){_OBJECT}|{_BY}"
    rf"|{_ASKS_REPORT}|{_READ}|{_FROM}"
    rf"|\baccording to (?:the |my |these )?(?:lecture )?{_EN_SOURCE}"
    rf"|\b(?:what|how|where) (?:do|did|does|is|are) [^,.!?\n]{{0,32}}{_EN_SOURCE}",
    re.I,
)
_NEGATED = re.compile(
    r"(?:不(?:要|能|是|用|必|需要)?|别|并非|无[需须]|勿|don't|do not|not)\s*(?:只|仅|严格)?\s*$",
    re.I,
)
_OPTIONAL = re.compile(r"(?:可以|也可|酌情|可选|必要时|可自行|optionally)\s*$", re.I)


def mask_quotes(text: str) -> str:
    """Hide quoted speech and its punctuation without shifting clause offsets."""
    return _QUOTED.sub(lambda match: "…" * len(match[0]), text)


def _instruction(prompt: str) -> str:
    return _PAYLOAD.sub(" ", prompt)


def _requires(prompt: str, pattern: re.Pattern, *, optional: bool = False) -> bool:
    instruction = _instruction(prompt)
    for match in pattern.finditer(instruction):
        prefix = instruction[: match.start()]
        if not _NEGATED.search(prefix) and not (optional and _OPTIONAL.search(prefix)):
            return True
    return False


# A reviewer may omit the flag. Look for claims of silence, not every negative
# proposition (e.g. a prohibition stated directly in the quoted sentence).
ABSENCE = re.compile(
    r"(?:未曾?|没有|没|不曾|并无|无)(?:明确|具体|详细|直接)?"
    r"(?:写|提(?![交供前取升醒])|列(?:出|明)?|载明|说明|注明|标明|记载|记录|涉及|给出|披露|出现|明确)"
    r"|没(?:有)?找到|找不到|只字未提|一栏空缺"
    r"|(?:没有|未见|缺少)(?=[\u4e00-\u9fff]{0,10}(?:编号|代码|单号|号码|车次|班次|航班))"
    r"|(?:未见|没有|未提供|缺少|并无|无)[^。！？；;，,\n]{0,32}(?:信息|记载|描述|记录|说明|内容)"
    r"|\b(?:not|never|doesn't|isn't|no)\s+(?:explicitly\s+)?"
    r"(?:mention\w*|stat(?:e|ed)|list(?:ed)?|specif(?:y|ied)|record(?:ed)?)\b"
    r"|\b(?:silent on|no reference to|not found in)\b",
    re.I,
)


_SILENT_SOURCE = re.compile(
    rf"(?:{_SOURCE}[里中上内]?|{_EN_SOURCE}\s+(?:do(?:es)? )?)(?:{ABSENCE.pattern})", re.I
)


def _source_silence(text: str, *, condition: bool) -> bool:
    """A conditional instruction needs a read. An assertion needs proof of one.

    The same sentence fragment can also be background supplied by the learner
    or conditional advice in an answer. Neither is a claim of a completed read.
    """
    text = _instruction(text)
    for item in _SILENT_SOURCE.finditer(text):
        depends = bool(
            re.search(
                r"(?:若|假如|要是|如果|假设|\bif\b)[^。！？；,，;\n]{0,24}$",
                text[: item.start()],
                re.I,
            )
            or re.match(r"[^。！？；,，;\n]{0,20}[，,]?(?:就|则)", text[item.end() :])
        )
        if depends == condition:
            return True
    return False


def materials_only(prompt: str, *, selected: bool = False) -> bool:
    """An explicit UI restriction wins even when the model never requests a tool."""
    return selected or _requires(_FILE_NAME.sub(" ", prompt), _EXCLUSIVE)


def requests_materials(prompt: str) -> bool:
    """An explicit source request sets a floor, unlike an exclusive source ceiling."""
    masked = _FILE_NAME.sub(" ", prompt)
    return _requires(masked, _SOURCE_REQUEST, optional=True) or _source_silence(
        masked, condition=True
    )


def named_inputs(prompt: str) -> set[str]:
    """Candidate input names only. The file writer resolves them against the actual grant."""
    text = _instruction(prompt)
    outputs = {item["target"] for item in effects._requirements(prompt) if item["area"] == "file"}
    names = set()
    for match in re.finditer(r"《([^《》\n]+)》", text):
        if match[1] in outputs:
            continue
        prefix = re.split(r"[，。！？；,!?;\n]", text[: match.start()])[-1]
        # Apply the same optional and negated request guards to a named input.
        # A name may otherwise have been masked as a possible workspace file.
        request = _SOURCE_REQUEST.search(prefix + "资料")
        guard = prefix[: request.start()] if request else prefix
        if not _NEGATED.search(guard) and not _OPTIONAL.search(guard):
            names.add(match[1])
    return names


_ATTRIBUTION = re.compile(
    rf"{_REPORT}"
    rf"|(?:根据|依据|基于|按照|(?:查阅|核对|阅读|查)(?:了|过)){_OBJECT}|据{_SOURCE}"
    rf"|已(?:经)?(?:查阅|核对|阅读){_OBJECT}"
    rf"|\b(?:according to|I (?:have )?(?:checked|read))\b[^,.!?\n]{{0,38}}{_EN_SOURCE}"
    rf"|{_EN_SOURCE} (?:says?|states?|shows?|mentions?)\b",
    re.I,
)


def attributes_to_material(text: str) -> bool:
    """An answer must assert a source or completed reading. Advice to read is fine."""
    return _requires(text, _ATTRIBUTION, optional=True) or _source_silence(
        _FILE_NAME.sub(" ", text), condition=False
    )


_TRANSCRIPT = re.compile(
    r"(?:只|仅)(?:要|需)?(?:摘录|抄录|原文|原句|逐字引用)|\b(?:quote only|verbatim only)\b", re.I
)
_EXAMPLE = re.compile(
    r"举(?:个|一|两|几|一个)?例|(?:自拟|自编|自己|另|再|举|给|来|用|想)[^。！？\n，,]{0,12}?(?:例子|例句|示例)"
    r"|\b(?:give|add|include|make up|show|use)\b[^,.!?\n]{0,28}\bexamples?\b",
    re.I,
)
_NO_EXAMPLE = re.compile(
    r"(?:不需要|不要|别|不用|无需|禁止)[^，。！？\n]{0,6}例|(?:讲义|教材|原文|课件)(?:里|中)的例"
    r"|\b(?:no|without|don't (?:give|add)) (?:an? )?examples?\b",
    re.I,
)


CARDINALS = {
    word: str(n)
    for forms in (
        "one two three four five six seven eight nine ten".split(),
        "一二三四五六七八九十",
    )
    for n, word in enumerate(forms, 1)
}

# Match a count bound to the requested file format. Other quantities in the
# lesson (or even in a title) impose no layout. Do not infer sections from
# the number of facts, examples or paragraphs.
_N = r"(?:[1-9][0-9]?|[一二两三四五六七八九十])"
_SECTIONS = re.compile(
    rf"(?:(?:按|用|分为|分成|写成|整理成)\s*({_N})\s*个?(?:小?节|小标题)"
    rf"|(?:这|上述|以上)\s*({_N})\s*(?:点|条|项|个要点)(?:分别)?(?:按|用)(?:小节|小标题))"
    r"\s*(?=保?存|导出)"
    rf"|\b(?:in|into|with)\s+({_N}|[a-z]+)\s+(?:headings|sections)\s+(?=as\b|to\b)",
    re.I,
)


def section_minimum(prompt: str, path: str | None = None) -> int | None:
    """A lower bound for an unambiguous structural request, never semantic proof."""
    clause = effects.single_markdown_output(prompt, path)
    instruction = re.sub(r"《[^》]*》", " ", clause or "")
    if not (match := _SECTIONS.search(instruction)):
        return None
    prefix = instruction[: match.start()]
    if (
        _NEGATED.search(prefix)
        or _OPTIONAL.search(prefix)
        or re.search(r"(?:最多|至多|不超过|尽量|最好)\s*$", prefix)
    ):
        return None
    count = next(x for x in match.groups() if x).casefold().replace("两", "二")
    value = CARDINALS.get(count, count)
    return int(value) if value.isdecimal() else None


def allows_note_synthesis(prompt: str) -> bool:
    """Exclude transcripts and known multi-file tasks. This grants no permission to write."""
    return (
        not _TRANSCRIPT.search(_instruction(prompt))
        and sum(r["area"] == "file" for r in effects._requirements(prompt)) <= 1
    )


def delivery_view(
    *, current: str, required: bool, strict: bool, selected_passage: bool, operations: list[dict]
) -> dict:
    """Describe the checks on current, never additional tools or authorization."""
    if selected_passage:
        basis = "selected_passage"
    elif strict:
        basis = "materials_only"
    else:
        basis = "materials" if required else "auto"
    if operations and (floor := section_minimum(current)):
        operations = [
            dict(op, min_sections=floor) if op["area"] == "file" else op for op in operations
        ]
    instruction = _instruction(current)
    verbatim = bool(_TRANSCRIPT.search(instruction))
    if verbatim or _NO_EXAMPLE.search(instruction):
        examples = "excluded"
    elif _EXAMPLE.search(instruction):
        examples = "requested"
    else:
        examples = "excluded" if strict or selected_passage else "optional"
    return {"basis": basis, "operations": operations, "examples": examples, "verbatim": verbatim}


def exclusive(packet: dict) -> bool:
    return packet.get("delivery", {}).get("basis") in ("selected_passage", "materials_only")


def reading_requested(packet: dict, current: str) -> bool:
    """Only a user request can justify correcting an omitted first read.

    Older callers and follow-ups can require evidence without asking for
    another lookup. The evidence check still applies to their final answer.
    """
    basis = packet.get("delivery", {}).get("basis")
    return basis == "materials_only" or (basis == "materials" and requests_materials(current))


def empty_material_scope(packet: dict) -> bool:
    """Distinguish an empty authorized selection from an unsuccessful search."""
    return (
        packet.get("delivery", {}).get("basis") in ("materials", "materials_only")
        and packet.get("selected_materials") == 0
        and not any(packet.get(k) for k in ("passages", "attachments", "external_conversation"))
    )
