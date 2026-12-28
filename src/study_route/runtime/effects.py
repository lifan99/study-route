"""Turn-local write proposals, immutable decisions and idempotent publication."""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from . import decision_items, interactions, ledger, store
from .contracts import Conflict, EffectPreview, ToolResponse
from .file_requests import field_request, literal_edit


class ToolScope(Protocol):
    """Structural boundary. The activity owns the concrete, validated scope."""

    pid: str
    tid: str


class Change(BaseModel):
    """Private domain draft. IDs, dependencies, span and digest are assigned by the host."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    area: Literal["file", "workspace_memory", "personal_memory"]
    operation: Literal["create", "append", "overwrite", "delete"]
    target: str = Field(min_length=1)
    content: str = ""
    expected_version: str | None = None
    diff: str | None = None
    save_as: str | None = None
    effect_id: str = ""
    digest: str = ""
    instruction_span: tuple[int, int] | None = None
    refs: tuple[str, ...] = ()
    evidence: str | None = None
    goal_revision: int | None = None

    def approval_digest(self) -> str:
        """Bind the user's decision to the full effective draft, including save-as and refs."""
        excluded = {k for k in ("evidence", "goal_revision") if getattr(self, k) is None}
        return hashlib.sha256(self.model_dump_json(exclude=excluded).encode()).hexdigest()


@dataclass(frozen=True)
class Decision:
    kind: Literal["apply", "preview", "confirm", "deny"]
    change: Change


def migrate(db):
    # The draft is private. Only the redacted receipt goes to the call ledger.
    db.execute("""CREATE TABLE IF NOT EXISTS runtime_effects(
        turn_id TEXT NOT NULL, step TEXT NOT NULL, effect_id TEXT NOT NULL UNIQUE,
        tool TEXT NOT NULL, version TEXT NOT NULL, binding TEXT NOT NULL,
        kind TEXT NOT NULL, draft TEXT NOT NULL, staged INTEGER NOT NULL DEFAULT 0,
        grant_digest TEXT,
        PRIMARY KEY(turn_id,step), FOREIGN KEY(turn_id,step) REFERENCES runtime_calls(turn_id,step))""")
    # Never derive an old grant from the mutable draft on restart.
    if "grant_digest" not in {row[1] for row in db.execute("PRAGMA table_info(runtime_effects)")}:
        db.execute("ALTER TABLE runtime_effects ADD COLUMN grant_digest TEXT")


# Parse the user's words first. Never interpolate the proposed target into a
# pattern that can backtrack over a prefix, or treat an arbitrary tail as a command.
_INDIRECT = re.compile(
    r"""["'“”‘’「」『』\x60>\n:：?？]|不要|不用|不必|(?<!差)别|禁止|取消|拒绝|如果|假如|是否|能否|假设"""
    r"|示例|例如|引用|原文|转述|写着|提到|指令|命令|摘录|要求我|说过|假装|翻译|复述|照抄"
)
_COUNT = r"[\d零〇一二三四五六七八九十百两几半]{1,8}\s*个?"
# 这 marks a bounded count even in 仅这一次. 下 can instead end a verb phrase (讲一下).
_LIMIT = r"(?:接下来|未来|今后|这|[仅只][限在用]?)"

_TEMPORARY = re.compile(
    r"临时|暂时|暂且|限时|截止|截至|直到|为止|期间|有效期"
    r"|今天|今日|今晚|今早|明天|明日|明晚|后天|今年|明年"
    r"|(?:本|这|下|当前)(?:次|(?:一|个|段|场)?(?:轮|回合|会话|对话|聊天|问题|回答|周|星期|月|学期|节课))"
    # A duration alone limits the instruction, even at the end of a sentence.
    rf"|{_COUNT}(?:秒钟?|分钟|小时|钟头|天|日|周|星期|月|年|轮|回合)"
    # An explicit limit (接下来三次函数练习) wins over a math term (二次函数).
    rf"|{_LIMIT}的?\s*{_COUNT}次"
    rf"|{_COUNT}次(?!\s*(?:函数|方(?!可|能)|不等式|多项式|根式|曲线|曲面|导数|项|型|幂))"
    rf"|(?:{_LIMIT}|下|近)的?\s*{_COUNT}(?:问题|回答)"
    rf"|{_COUNT}(?:问题|回答)(?:[以之]?[内前]|后失效|后结束)"
    r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|\b(?:today|tonight|tomorrow|for now|this (?:turn|week|month|session|chat|conversation))\b",
    re.IGNORECASE,
)
_LOCAL = r"(?:只|仅)?在?(?:这个|当前|该|本|这)(?:项目|工作区)(?:中|里)?"
_GLOBAL = r"在?(?:所有|每个|全部|各个|各)(?:项目|工作区)(?:中|里)?"
_PREFERENCE = re.compile(
    # A polite preamble or a pause can introduce a complete preference.
    # Only the original direct command may bind arbitrary workspace text.
    r"(?:(?:请)?(?P<remember>记住)(?![ \t，,])"
    r"|(?:请|麻烦)?(?:帮我)?(?P<request>记住)[ \t]*(?:[，,][ \t]*)?|请?)"
    r"(?P<future>(?:以后|今后)都?)?"
    rf"(?:(?P<personal>{_GLOBAL})都|(?P<local>{_LOCAL})都?)?(?P<body>[^，,。；;\r\n]+)"
)
_COMPARISON = re.compile(
    r"(?:请)?(?:帮我)?(?:对照|比较|对比)[^，。；]{1,200}"
    r"(?:，(?:看看|分析|说明)[^，。；]{1,200})?[，。](?:附上出处，)?"
    r"(?=把(?:结果|结论|对比结果))"
)
_FILE_VERB = r"保存为|新建|创建|写入|追加到|追加至"
_FILE_OBJECT = r"(?:结果|结论|对比结果|内容|这段话)"
_FILE = re.compile(
    rf"(?:请)?(?:帮我)?(?:把{_FILE_OBJECT})?"
    r"(?:(?P<generic>整理为文件，保存在这里|(?:整理|保存|写)成文件|保存为文件|保存在这里)"
    rf"|(?P<verb>{_FILE_VERB})\s*(?P<name>[^，。；]+))"
)
_DELETE = re.compile(
    r"(?:请)?(?:帮我)?(?:删除|删掉)\s*(?P<kind>个人记忆|工作区记忆|记忆|文件(?!夹))?\s*(?P<name>[^，。；]+)"
)


def preference_scope(prompt: str) -> Literal["personal", "workspace"]:
    """Choose the narrow scope unless the user specifies shared usage.

    This selects which area is proposed. Only _instruction can grant the write.
    """
    if _INDIRECT.search(prompt) or re.search(_LOCAL, prompt):
        return "workspace"
    request = _PREFERENCE.fullmatch(prompt.rstrip("。！! "))
    if (
        request
        and request["personal"]
        and re.match(r"(?:以后|今后|请|默认|优先)*(?:用|使用|先|按|以|采用)", request["body"])
    ):
        return "personal"
    if re.search(r"(?:存入|记入|保存为|设为)(?:个人记忆|个人偏好)", prompt):
        return "personal"
    return "workspace"


def _preference(text: str, area: str, content: str) -> bool:
    match = _PREFERENCE.fullmatch(text)
    if not match or content not in {text, match["body"]}:
        return False
    # General timing alone cannot grant cross-workspace access.
    if (area == "personal_memory") != bool(match["personal"]):
        return False
    if match["personal"] or match["request"]:
        # A polite introduction can bind a complete language preference.
        # An open-ended body could also contain a second task. Keep preview.
        if re.fullmatch(
            r"(?:请)?(?:用|使用)(?:中文|汉语|英文|英语|简体中文|繁体中文)来?(?:回答|回复|解释|交流)",
            match["body"],
        ):
            return True
        return not match["request"] and bool(
            re.fullmatch(r"(?:请|今后|以后)(?:默认|优先)使用.+", match["body"])
        )
    if match["remember"]:
        return True
    if not (match["future"] or match["local"]):
        return False
    return bool(
        re.fullmatch(
            r"(?:用|使用)(?:中文|汉语|英文|英语|简体中文|繁体中文)(?:来?(?:回答|回复|解释|交流))?"
            r"|(?:我偏好|我喜欢|默认使用|优先使用).+",
            match["body"],
        )
    )


def preference_span(prompt: str, content: str, area: str) -> tuple[int, int]:
    """Keep a complete preference in the user's words, without the command or punctuation."""
    text = prompt.rstrip("。！! ")
    match = _PREFERENCE.fullmatch(text)
    if (
        match
        and not _INDIRECT.search(prompt)
        and not _TEMPORARY.search(prompt)
        and _preference(text, area, match["body"])
    ):
        # A proposal may begin at any complete instruction component, but
        # must include the entire body in the user's own words.
        quote = content.rstrip("。！! ")
        if quote == text or any(
            quote == text[match.start(key) :] for key, value in match.groupdict().items() if value
        ):
            return match.span("body")
    start = prompt.index(content)
    return start, start + len(content)


def _name(raw: str) -> str:
    # Only unambiguous delimiters are syntax. 文件夹/ and 工作区/ are path components.
    wrapped = re.fullmatch(r"(?:工作区里的|工作区中的|文件)?《([^《》]+)》", raw)
    return wrapped[1] if wrapped else raw


def _file_request(text):
    comparison = _COMPARISON.match(text)
    if comparison and re.search(
        r"保存|创建|新建|写入|追加|\.(?:md|txt|csv|json)\b", comparison[0], re.I
    ):
        return None
    return _FILE.fullmatch(text, comparison.end() if comparison else 0)


def _delete_area(deletion):
    return {
        "记忆": "workspace_memory",
        "工作区记忆": "workspace_memory",
        "个人记忆": "personal_memory",
    }.get(deletion["kind"], "file")


def saved_comparison(prompt: str) -> str:
    """Describe only the comparison explicitly bound to a saved result."""
    text = prompt.strip().rstrip("。！! ")
    intro = _COMPARISON.match(text)
    if not intro or not _file_request(text):
        return ""
    return re.split("[，。]", intro[0], maxsplit=1)[0]


def _operation(request):
    return "append" if request["verb"] in {"追加到", "追加至"} else "create"


_NAME_LIST = re.compile(r"《[^《》]+》(?:\s*(?:和|与|以及|、)\s*《[^《》]+》)+")


def _listed_names(target: str) -> list[str]:
    return re.findall(r"《[^《》]+》", target) if _NAME_LIST.fullmatch(target) else []


def _requirement(text):
    if _INDIRECT.search(text):
        # Words like 摘录 may occur inside a file name. Require the entire
        # target to be one or more named outputs. _instruction still requires preview.
        direct = _FILE.fullmatch(text)
        if not direct or not (target := direct["name"]):
            return None
        names = _listed_names(target) or [target]
        if not all(re.fullmatch(r"《[^《》\n]+\.(?:md|txt|csv|json)》", n, re.I) for n in names):
            return None
    if deletion := _DELETE.fullmatch(text):
        return _delete_area(deletion), "delete", _name(deletion["name"])
    if request := _file_request(text):
        target = None if request["generic"] else _name(request["name"])
        return "file", _operation(request), target
    if re.fullmatch(rf"追加(?:{_COUNT}[行条段])?", text):
        return "file", "append", None
    preference = _PREFERENCE.fullmatch(text)
    if preference and not _TEMPORARY.search(text):
        area = "personal_memory" if preference["personal"] else "workspace_memory"
        if _preference(text, area, preference["body"]):
            return area, "preference", preference["body"]
    return None


# Split only delivery instructions. Quoted bodies and file names may themselves
# contain separators or commands. Neither a list nor a clause grants a write.
_JOIN = r"(?:并且|并|然后|再|同时|另外|接着|随后|顺便|最后|[还也](?:需要|要|请))"
# Keep boundary detection and command parsing in sync, including "然后再".
# Only strip leading connectors, never words inside a file name or quoted text.
_LEAD = rf"(?:(?:请|先|只需|帮我|{_JOIN})\s*)*"
# Count both ways of naming an output, without extending the exact
# instruction grammar used to authorize a write. Keep the original span.
_DELIVERY_VERB = rf"(?:{_FILE_VERB}|另存为)"
_DELIVERY_LEAD = rf"{_LEAD}(?:[把将][ \t]*{_FILE_OBJECT}[ \t]*(?:也[ \t]*)?(?={_DELIVERY_VERB}))?"
_NEXT_FILE = re.compile(rf"\s*{_DELIVERY_LEAD}{_DELIVERY_VERB}")
_COMMAND = re.compile(_DELIVERY_LEAD)
_BOUNDARY = re.compile(
    r'《[^《》]*》|“[^”]*”|"[^"]*"|「[^」]*」|『[^』]*』|\u2018[^\u2019]*\u2019'
    r"|\x27[^\x27]*\x27|\x60[^\x60]*\x60"
    r"|(?P<disclaimed>(?<=》)[ \t]*并非要求(?=$|[，。；,;\n]))"
    rf"|(?P<split>[，。；,;\n]|、(?!\s*《)|(?<=》)(?=\s*{_JOIN}))"
)


def _clauses(text):
    # Preserve a whole comparison or generic save whose own grammar uses commas.
    whole = _requirement(text)
    start = 0
    for part in _BOUNDARY.finditer(text):
        if part.lastgroup == "disclaimed":
            # This qualifier retracts the preceding clause. A separate "并不要…"
            # instead leaves the earlier request intact.
            start = part.end()
        elif part.lastgroup == "split" and (not whole or _NEXT_FILE.match(text, part.end())):
            yield text[start : part.start()].strip()
            start = part.end()
    yield text[start:].strip()


# Notice a terminal output even when the object or the teaching request before
# it is open-ended. This is deliberately separate from the write grant grammar.
_OUTPUT = re.compile(
    r"(?:保?存(?:为|到|入|成|至)|导出为|\bsave\b[^,.!?\n]{0,100}?\b(?:as|to)\s+)"
    r"\s*(?P<file>《[^《》\n]+\.(?:md|txt|csv|json)》|[^\s《》]+\.(?:md|txt|csv|json))"
    r"(?:\s*[里中])?\.?$"
    r"|保?存(?:成|为|一?个|一份)(?:笔记|文件|提纲|文档)(?:吧)?$",
    re.I,
)


def _output_request(text):
    match = _OUTPUT.search(text)
    # 分别 describes a distribution, not the prohibition 别. This distinction
    # belongs to delivery accounting only. The write grant remains unchanged.
    if not match or _INDIRECT.search(text.replace("分别", "分")):
        return None
    # Require an imperative boundary, not just the occurrence of a verb in
    # reported speech. Negation of the action differs from a negative object.
    prefix = text[: match.start()]
    if not re.search(
        rf"(?:^|{_JOIN})\s*(?:请|帮我)?(?:[把将][^，。；\n]+)?\s*$"
        r"|(?:^|\b(?:and|then)\s+)(?:please\s+)?$",
        prefix,
        re.I,
    ) or re.search(r"(?:不|勿|无[需须]|已(?:经)?)\s*$", prefix):
        return None
    return "file", "create", _name(match["file"]) if match["file"] else None


def _requirements(prompt: str) -> list[dict]:
    """Delivery only. Never pass a clause, or its inferred target, to propose()."""
    # The same exact instruction drives the local content check. Never use
    # this delivery parser to authorize an operation or bypass a preview.
    if edit := literal_edit(prompt) or field_request(prompt):
        return [
            dict(
                quote=prompt.strip().rstrip("。！! "),
                area="file",
                operation=edit.operation,
                target=edit.path,
                retained=False,
            )
        ]
    result = []
    for quote in _clauses(prompt.rstrip("。！! ")):
        command = re.sub(r"^另存为", "保存为", quote[_COMMAND.match(quote).end() :])
        keep = re.match(r"^(?:只)?保留", command)
        if keep:
            command = command[keep.end() :]
        if not (requirement := _requirement(command) or _output_request(command)):
            continue
        area, operation, target = requirement
        if area == "file" and (intro := _COMPARISON.match(command)):
            quote = command[intro.end() :]
        item = dict(quote=quote, area=area, operation=operation, target=target, retained=bool(keep))
        if area == "file" and target and (names := _listed_names(target)):
            # Keep each span verbatim for declarations and missing-work review.
            for i, name in enumerate(names):
                span = name if i else quote.removesuffix(target) + name
                result.append(item | dict(quote=span, target=_name(name)))
        else:
            result.append(item)
    return result


def single_markdown_output(prompt: str, path: str | None = None) -> str | None:
    """The original clause for one named output. Never a permission to write."""
    requests = _requirements(prompt)
    if len(requests) != 1:
        return None
    item = requests[0]
    target = item["target"]
    if (
        item["area"] == "file"
        and item["operation"] == "create"
        and not item["retained"]
        and target
        and target.lower().endswith(".md")
        and (path is None or target == path)
    ):
        return item["quote"]
    return None


def may_request_change(prompt: str) -> bool:
    """Veto read-only fallback. This cannot prove a requirement or authorize a write."""
    if _requirements(prompt) or _NEXT_FILE.search(prompt):
        return True
    # An unpunctuated connector can introduce a change even when it is
    # ambiguous as a delivery boundary. Never use these fragments for binding.
    for clause in _clauses(prompt.rstrip("。！! ")):
        for part in re.split(_JOIN, clause):
            text = part.strip()
            if _requirement(text[_COMMAND.match(text).end() :]):
                return True
    return False


def draft_target(prompt: str, path: str) -> str:
    """Only distinct names in the user's request can split a correction budget."""
    targets = [r["target"] for r in _requirements(prompt) if r["area"] == "file" and r["target"]]
    if len(set(targets)) < 2 or path not in targets:
        return ""
    return str(targets.index(path) + 1)


def _instruction(prompt: str, change: Change) -> tuple[int, int] | None:
    if _INDIRECT.search(prompt):
        return None
    text = prompt.rstrip("。！! ")
    if change.operation == "delete":
        deletion = _DELETE.fullmatch(text)
        if not deletion:
            return None
        area = _delete_area(deletion)
        if area == change.area and _name(deletion["name"]) == change.target:
            return deletion.span()
        return None
    if change.area != "file":
        return (0, len(text)) if _preference(text, change.area, change.content) else None
    request = _file_request(text)
    if not request:
        return None
    operation = _operation(request)
    if operation != change.operation:
        return None
    if request["generic"] or _name(request["name"]) == change.target:
        return request.span()
    return None


def _rejected(db, tid, change, *, any_revision=False):
    # Plain clarifications share runtime_answers. CASE guards JSON parsing regardless of join order.
    return db.execute(
        """SELECT 1 FROM runtime_effects e JOIN runtime_waits w USING(turn_id,step)
           JOIN runtime_answers a USING(turn_id,wait_id)
           WHERE e.turn_id IN (
               SELECT :tid UNION SELECT turn_id FROM agent_task_turns
               WHERE task_id=(SELECT task_id FROM agent_task_turns WHERE turn_id=:tid)
           )
           AND (:any_revision OR json_extract(e.draft,'$.goal_revision') IS NULL
                OR json_extract(e.draft,'$.goal_revision')=:revision)
           AND CASE WHEN json_valid(a.answer) AND json_extract(w.card,'$.kind')='decision'
                    THEN json_extract(a.answer,'$.choice') END='reject'
           AND json_extract(e.draft,'$.area')=:area
           AND (((json_extract(e.draft,'$.target')=:target
                  OR json_extract(e.draft,'$.target_hash')=:target_hash)
                 AND json_extract(e.draft,'$.operation')=:operation)
             OR (:area='file' AND :operation IN ('create','overwrite')
                 AND json_extract(e.draft,'$.operation') IN ('create','overwrite')))""",
        dict(
            tid=tid,
            revision=change.goal_revision,
            any_revision=any_revision,
            area=change.area,
            target=change.target,
            operation=change.operation,
            target_hash=hashlib.sha256(change.target.encode()).hexdigest(),
        ),
    ).fetchone()


def propose(db, scope: ToolScope, change: Change) -> Decision:
    turn = store.load(db, scope.pid, scope.tid)
    same_preference = change.area != "file" and change.target == change.content
    if change.operation == "create" and change.expected_version is not None and not same_preference:
        change = change.model_copy(update={"operation": "overwrite"})
    from . import task_commands

    task = task_commands.current(db, scope.tid)
    prompt = task["goal"] if task else turn["prompt"]
    # Use the full user instruction even if the model omits a time limit from the span.
    memory = change.area != "file"
    # In a deletion the text names an existing record, not a new preference.
    temporary = memory and change.operation != "delete" and _TEMPORARY.search(prompt) is not None
    # A collision consumes the user's create request even when the final
    # operation requires confirmation. Its span can never authorize overwrite.
    request = change
    if not memory and change.operation == "overwrite":
        request = change.model_copy(update={"operation": "create"})
    span = None if temporary else _instruction(prompt, request)
    change = change.model_copy(
        update={
            "effect_id": uuid4().hex,
            "instruction_span": span,
            "goal_revision": task["goal_revision"] if task else None,
            "digest": hashlib.sha256(change.content.encode()).hexdigest(),
            "save_as": change.save_as
            if change.area == "file" and change.operation == "overwrite"
            else None,
        }
    )
    if change.area == "personal_memory" and re.search(_LOCAL, prompt):
        return Decision("deny", change)
    if _rejected(db, scope.tid, change):
        return Decision("deny", change)
    if memory and (
        temporary or not json.loads(ledger.scope(db, scope.tid)["selection"])[-1]["memory"]
    ):
        return Decision("deny", change)
    if change.operation != "create" and not change.expected_version:
        return Decision("deny", change)
    if task and not memory:
        applied_ids, pending = task_effects(db, task["id"])
        if pending:
            raise Conflict("请先核对上次操作")
        if applied_ids and change.operation == "overwrite" and not change.diff:
            return Decision("deny", change)
    if change.operation == "delete":
        return Decision("confirm" if span else "deny", change)
    if change.operation == "overwrite" or (memory and change.operation == "append"):
        return Decision("confirm", change)
    # One open-ended instruction to create a file never grants a batch of writes.
    if (
        span
        # Editing the goal can reopen a rejected proposal, but does not sign it.
        and not (
            task
            and task["goal_revision"] > 1
            and _rejected(db, scope.tid, change, any_revision=True)
        )
        and not db.execute(
            """SELECT 1 FROM runtime_effects WHERE turn_id IN (
              SELECT ? UNION SELECT turn_id FROM agent_task_turns WHERE task_id=?
              ) AND (
              (kind IN ('apply','confirm') AND json_extract(draft,'$.instruction_span')=json(?))
              OR (kind='confirm' AND ?='file' AND json_extract(draft,'$.area')='file'
                  AND json_extract(draft,'$.operation')='overwrite'))""",
            (scope.tid, task["id"] if task else None, json.dumps(span), change.area),
        ).fetchone()
    ):
        return Decision("apply", change)
    return Decision("preview", change)


def discard(db, tid, step=None):
    """Drop candidate copies together. Never rewrite an applied receipt or its binding."""
    for plan, ordinal, item, grouped in decision_items.positions(db, tid):
        slot = item.get("slot")
        if (
            item.get("channel") != "write"
            or not isinstance(slot, str)
            or not slot.startswith("write.")
            or (step is not None and slot != step)
        ):
            continue
        call = ledger.call(db, tid, slot)
        if (
            call
            and call["checkpoint"]
            and json.loads(call["checkpoint"]).get("status") == "applied"
        ):
            continue
        effect = db.execute(
            "SELECT kind,draft FROM runtime_effects WHERE turn_id=? AND step=?", (tid, slot)
        ).fetchone()
        if effect and effect["kind"] == "discarded":
            continue
        if effect:
            draft = json.loads(effect["draft"])
            keep = {
                k: draft[k]
                for k in (
                    "area",
                    "operation",
                    "effect_id",
                    "digest",
                    "instruction_span",
                    "refs",
                    "goal_revision",
                )
                if k in draft
            }
            keep["target_hash"] = hashlib.sha256(draft["target"].encode()).hexdigest()
            db.execute(
                """UPDATE runtime_effects SET kind='discarded',draft=?
                WHERE turn_id=? AND step=?""",
                (json.dumps(keep), tid, slot),
            )
        db.execute(
            """UPDATE runtime_waits SET card=json_remove(card,'$.preview')
               WHERE turn_id=? AND step=?""",
            (tid, slot),
        )
        path = f"$.items[{ordinal}].arguments" if grouped else "$.arguments"
        db.execute(
            """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,?,
               json_object('$discarded',?)) WHERE turn_id=? AND step=?""",
            (path, item.get("binding_digest"), tid, plan),
        )


def _draft(row) -> Change:
    if row["kind"] == "discarded":
        raise Conflict("操作内容已清除")
    change = Change.model_validate_json(row["draft"])
    if (
        change.effect_id != row["effect_id"]
        or (row["kind"] == "apply" and row["grant_digest"] != change.approval_digest())
        or change.digest != hashlib.sha256(change.content.encode()).hexdigest()
    ):
        raise Conflict("操作内容已改变")
    return change


def preview(db, tid, step):
    row = db.execute(
        "SELECT * FROM runtime_effects WHERE turn_id=? AND step=?", (tid, step)
    ).fetchone()
    if not row or row["kind"] not in {"preview", "confirm"}:
        raise Conflict("没有可确认的操作")
    return {"kind": "decision", "preview": preview_change(_draft(row), row["kind"])}


def preview_change(change: Change, kind="confirm") -> EffectPreview:
    """Share the exact public preview shape with direct management actions."""
    return EffectPreview(
        kind=kind,
        **change.model_dump(exclude={"instruction_span", "refs", "evidence", "goal_revision"}),
    )


def _selected(change, choice):
    if choice != "save_as":
        return change
    if not change.save_as or change.save_as == change.target:
        raise Conflict("没有可用的另存路径")
    return change.model_copy(
        update={
            "operation": "create",
            "target": change.save_as,
            "expected_version": None,
            "save_as": None,
            "diff": None,
        }
    )


def _read(db, callback, *args):
    """Even a defective draft or version adapter cannot write before approval."""
    db.execute("PRAGMA query_only=ON")
    try:
        return callback(db, *args)
    finally:
        db.execute("PRAGMA query_only=OFF")


def _check(db, writer, scope, refs, change):
    if change.refs != refs or _rejected(db, scope.tid, change):
        raise Conflict("本轮的授权已改变")
    if _read(db, writer.version, scope, change.area, change.target) != change.expected_version:
        raise Conflict("目标版本已改变，请重新预览")


def check_pending(db, tid, scope, refs, ports):
    """A pending diff can contain target text never sent to the planner."""
    row = db.execute(
        """SELECT e.* FROM runtime_effects e JOIN runtime_waits w USING(turn_id,step)
           JOIN runtime_turns t ON t.id=w.turn_id AND t.wait_id=w.wait_id
           WHERE e.turn_id=? AND t.phase='waiting_input'""",
        (tid,),
    ).fetchone()
    if row:
        writer = ports.tool_catalog.writer(row["tool"], row["version"])
        if not writer:
            raise Conflict("原工具已改变")
        _check(db, writer, scope, refs, _draft(row))


def decide(db, tid: str, wait_id: str, command: ToolResponse, *, ports=None) -> Decision:
    """Check the live target before the service accepts a decision in this transaction."""
    row = db.execute(
        """SELECT e.*,t.project_id FROM runtime_effects e JOIN runtime_waits w USING(turn_id,step)
           JOIN runtime_turns t ON t.id=w.turn_id AND t.wait_id=w.wait_id
           JOIN runtime_calls c ON c.turn_id=e.turn_id AND c.step=e.step
           WHERE e.turn_id=? AND w.wait_id=? AND t.phase='waiting_input'
           AND t.revision=? AND c.state='prepared'""",
        (tid, wait_id, command.expected_revision),
    ).fetchone()
    if not row or wait_id != command.wait_id or command.kind != "decision":
        raise Conflict("操作等待已改变")
    turn = store.load(db, row["project_id"], tid)
    card = interactions.pending(db, store.snapshot(turn))
    if not card or card.preview != preview(db, tid, row["step"])["preview"]:
        raise Conflict("操作预览已改变")
    change = _draft(row)
    if command.choice == "reject":
        declined = None
        if (
            change.area == "file"
            and (change.expected_version or change.operation == "create")
            and change.goal_revision
        ):
            from . import task_commands

            task = task_commands.current(db, tid)
            if task and change.goal_revision == task["goal_revision"]:
                # The draft and preview are discarded immediately. Keep no name or text.
                declined = dict(
                    version=change.expected_version,
                    revision=change.goal_revision,
                    matches=[
                        i
                        for i, request in enumerate(_requirements(task["goal"]))
                        if _satisfies(request, change, change, change.goal_revision)
                    ],
                )
                declined["digest"] = _decline_digest(
                    row,
                    wait_id,
                    change.approval_digest(),
                    hashlib.sha256(change.target.encode()).hexdigest(),
                    declined,
                )
        _finish(db, row, "rejected", {}, declined=declined)
        return Decision("deny", change)
    writer = ports.tool_catalog.writer(row["tool"], row["version"]) if ports else None
    if not writer:
        raise Conflict("原工具已改变")
    scope, refs = writer.scope(db, row["project_id"], tid, ports.model.route_id)
    _check(db, writer, scope, refs, change)
    selected = _selected(change, command.choice)
    if selected != change:
        _check(db, writer, scope, refs, selected)
    return Decision("apply", selected)


def _chosen(db, row):
    change = _draft(row)
    answer = interactions.responses(db, row["turn_id"]).get(row["step"])
    return _approval(row["kind"], change, answer)


def _approval(kind, change, answer):
    if answer is None:
        return Decision(kind, change)
    if (
        kind not in {"preview", "confirm"}
        or answer["kind"] != "decision"
        or answer["choice"] not in {"approve", "reject", "save_as"}
    ):
        raise Conflict("没有有效的操作决定")
    selected = _selected(change, answer["choice"])
    if selected.approval_digest() != answer.get("approval_digest"):
        raise Conflict("批准时的内容已改变")
    return Decision("deny" if answer["choice"] == "reject" else "apply", selected)


def _finish(db, row, status, result, *, declined=None):
    data = {"status": status, "receipt": result}
    if declined:
        data["declined"] = declined
    changed = db.execute(
        """UPDATE runtime_calls SET state='completed',checkpoint=?
        WHERE turn_id=? AND step=? AND state='prepared'""",
        (json.dumps(data, ensure_ascii=False, allow_nan=False), row["turn_id"], row["step"]),
    )
    if changed.rowcount != 1:
        raise Conflict("操作已结束")
    if status in {"rejected", "denied"}:
        discard(db, row["turn_id"], row["step"])
    return data


def commit_once(
    db, effect_id: str, apply: Callable[[], dict], *, change: Change | None = None
) -> dict:
    """Caller holds the write transaction. apply rechecks live policy and target under this lock."""
    row = db.execute(
        """SELECT e.*, c.state,c.checkpoint,c.generation,t.project_id FROM runtime_effects e
           JOIN runtime_calls c USING(turn_id,step) JOIN runtime_turns t ON t.id=e.turn_id
           WHERE e.effect_id=?""",
        (effect_id,),
    ).fetchone()
    if not row or not db.in_transaction:
        raise Conflict("操作无效")
    if row["state"] == "completed":
        return json.loads(row["checkpoint"])
    decision = _chosen(db, row)
    if row["state"] != "prepared" or decision.kind != "apply":
        raise Conflict("操作未获批准")
    if change is None:
        change = decision.change
    elif change != decision.change:
        raise Conflict("待提交的内容已改变")
    tid = row["turn_id"]

    def owned():
        from . import task_commands, tasks

        if tasks.is_task_turn(db, tid):
            task = task_commands.boundary(db, tid, row["generation"])
            if task["goal_revision"] != change.goal_revision:
                raise Conflict("操作对应的目标已改变")
        elif not store.owns(store.load(db, row["project_id"], tid), row["generation"]):
            raise Conflict("回合执行权已失效")

    owned()
    result = apply()
    owned()
    # Domain receipts may contain staging paths and private content. Only stable
    # public locators and versions belong to the shared checkpoint and the UI.
    result = {
        key: result[key]
        for key in ("version", "file_id", "memory_id", "duplicate")
        if key in result
    }
    return _finish(
        db,
        row,
        "applied",
        result
        | {
            "effect_id": effect_id,
            "area": change.area,
            "target": {"personal_memory": "个人记忆", "workspace_memory": "工作区记忆"}.get(
                change.area, change.target
            ),
            "operation": change.operation,
        },
    )


def _reserve(db, execution, bound, writer, scope, refs, limits):
    tid, step = execution.tid, bound.slot
    call = ledger.call(db, tid, step)
    if bound.receipt_only and (
        not call
        or call["state"] != "completed"
        or json.loads(call["checkpoint"] or "{}").get("status") not in {"denied", "rejected"}
    ):
        raise Conflict("已清除的操作不能再次执行")
    if not call:
        execution.check_action_budget(db, limits, step)
        change = _read(db, writer.draft, scope, bound.arguments).model_copy(update={"refs": refs})
        decision = propose(db, scope, change)
        db.execute(
            """INSERT INTO runtime_calls(turn_id,step,state,generation,attempts)
            VALUES(?,?,'prepared',?,1)""",
            (tid, step, execution.generation),
        )
        db.execute(
            """INSERT INTO runtime_effects(turn_id,step,effect_id,tool,version,binding,kind,draft,grant_digest)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                tid,
                step,
                decision.change.effect_id,
                bound.tool,
                bound.version,
                bound.digest(),
                decision.kind,
                decision.change.model_dump_json(),
                decision.change.approval_digest() if decision.kind == "apply" else None,
            ),
        )
    row = db.execute(
        "SELECT * FROM runtime_effects WHERE turn_id=? AND step=?", (tid, step)
    ).fetchone()
    if (
        not row
        or row["binding"] != bound.digest()
        or (row["tool"], row["version"]) != (bound.tool, bound.version)
        or (row["kind"] == "discarded") != bound.receipt_only
    ):
        raise Conflict("原操作已改变")
    return row, call


def _result(data):
    # Do not reflect arbitrary receipt fields or the proposed contents into a model request.
    receipt = data["receipt"]
    information = {
        key: receipt[key]
        for key in ("target", "version", "area", "operation", "duplicate")
        if key in receipt
    }
    return dict(
        status=data["status"],
        receipt=receipt,
        information=information,
        effect_id=receipt.get("effect_id"),
    )


def reserve_write(db, execution, bound):
    """Draft once on the first reservation. A resumed call only reopens the bound intent."""
    tid, pid, ports = execution.tid, execution.pid, execution.ports
    writer = ports.tool_catalog.writer(bound.tool, bound.version)
    if not writer or not bound.slot.startswith("write."):
        raise Conflict("缺少写入服务")
    execution._owned(db)
    _, limits, _ = execution._scope(db, action="commit")
    scope, refs = writer.scope(db, pid, tid, ports.model.route_id)
    row, call = _reserve(db, execution, bound, writer, scope, refs, limits)
    return writer, scope, refs, row, call


def execute(execution, bound):
    tid, pid, ports = execution.tid, execution.pid, execution.ports
    with execution.write() as db:
        writer, scope, refs, row, call = reserve_write(db, execution, bound)
        if call and call["state"] == "completed":
            checkpoint = json.loads(call["checkpoint"])
            result = _result(checkpoint)
            if checkpoint.get("declined") and result["status"] == "rejected":
                result["refs"] = ("declined:" + row["effect_id"],)
            return result
        decision = _chosen(db, row)
        change = decision.change
        if decision.kind == "deny":
            status = "denied" if row["kind"] == "deny" else "rejected"
            return _result(_finish(db, row, status, {}))
        _check(db, writer, scope, refs, change)
        if decision.kind != "apply":
            return {"wait": {"kind": "decision"}}
        db.execute(
            """UPDATE runtime_calls SET generation=? WHERE turn_id=? AND step=? AND state='prepared'""",
            (execution.generation, tid, bound.slot),
        )
        if writer.stage and not row["staged"]:
            writer.stage(db, scope, change)
            db.execute("UPDATE runtime_effects SET staged=1 WHERE effect_id=?", (change.effect_id,))
        execution._owned(db)
    # A crash here leaves only the intent. Nothing externally visible has been applied.
    with execution.write() as db:

        def publish():
            execution._owned(db)
            execution._scope(db, action="commit")
            current, refs = writer.scope(db, pid, tid, ports.model.route_id)
            _check(db, writer, current, refs, change)
            execution._owned(db)
            return writer.apply(db, current, change)

        result = _result(commit_once(db, change.effect_id, publish, change=change))
    # Deferred housekeeping cannot revoke a durable receipt. The domain retries at startup.
    if writer.after_commit:
        # Use the assembled gateway. Definition-time adapters do not yet have
        # the final tool protocol, catalog and current policy.
        writer.after_commit(execution.open_db, ports, pid, result["receipt"])
    return result


def task_effects(db, task_id: str) -> tuple[set[str], set[str]]:
    state = task_writes(db, task_id)
    return state.applied, state.pending


@dataclass(frozen=True)
class TaskWrites:
    applied: set[str]
    pending: set[str]
    attempted: bool


def task_writes(db, task_id: str) -> TaskWrites:
    """Recovery can reuse a fact, never its original authorization or a pending action."""
    from .gateway import Failure

    done, pending = set(), set()
    rows = db.execute(
        """SELECT c.state,c.checkpoint,e.effect_id FROM agent_task_turns t
        JOIN runtime_calls c USING(turn_id) LEFT JOIN runtime_effects e USING(turn_id,step)
        WHERE task_id=? AND (c.step GLOB 'write.*' OR e.effect_id IS NOT NULL)""",
        (task_id,),
    )
    attempted = False
    for state, raw, eid in rows:
        # Canceled, denied and rejected slots still prove that this was tried.
        attempted = True
        if state == "canceled":
            continue
        if state == "prepared" and eid:
            pending.add(eid)
            continue
        if state != "completed":
            raise Failure("external_result_unknown")
        call = json.loads(raw or "{}")
        if call.get("status") in {"rejected", "denied"}:
            continue
        if (
            not eid
            or call.get("status") != "applied"
            or call.get("receipt", {}).get("effect_id") != eid
        ):
            raise Failure("external_result_unknown")
        done.add(eid)
    return TaskWrites(done, pending, attempted)


def _applied_receipt(checkpoint, effect_id):
    """Only a receipt bound to its own completed (turn, step) may identify an effect."""
    call = json.loads(checkpoint or "{}")
    receipt = call.get("receipt", {})
    if call.get("status") == "applied" and receipt.get("effect_id") == effect_id:
        return receipt


def applied(db, tid: str, *, tool: str):
    """Only the exact completed action and its checkpoint prove a commit.

    A segmented task may have earlier turns. Unsegmented chat has only its own.
    """
    rows = db.execute(
        """SELECT e.turn_id,e.effect_id,c.checkpoint FROM runtime_effects e
           JOIN runtime_calls c USING(turn_id,step)
           WHERE e.tool=? AND c.state='completed' AND e.turn_id IN (
               SELECT ? UNION SELECT a.turn_id FROM agent_task_turns a
               JOIN agent_task_turns b USING(task_id) WHERE b.turn_id=?
           ) ORDER BY c.rowid""",
        (tool, tid, tid),
    )
    for owner, eid, checkpoint in rows:
        if receipt := _applied_receipt(checkpoint, eid):
            yield owner, receipt


def _satisfies(request, proposed, change, revision):
    """Match an actual decision, including an explicitly approved collision or copy."""
    if not change.goal_revision or change.goal_revision > revision:
        return False
    if request["retained"] != (change.goal_revision < revision):
        return False
    if request["area"] != change.area:
        return False
    operation = request["operation"]
    if operation == "preference":
        return change.operation != "delete" and change.content in (
            request["target"],
            request["quote"],
        )
    if operation != change.operation and not (
        # A confirmed collision or a rejection resolves only its named target.
        # The caller verifies the decision. Matching never authorizes a write.
        operation == "create"
        and change.operation == "overwrite"
        and (change.instruction_span or request["target"] == change.target)
    ):
        return False
    return request["target"] in (None, proposed.target, change.target)


def replaces_prior_output(db, tid, prompt):
    """A new user goal can replace the very result a previous reply depended on."""
    targets = [item["target"] for item in _requirements(prompt) if item["area"] == "file"]
    return bool(targets) and any(
        None in targets or receipt["target"] in targets
        for _, receipt in applied(db, tid, tool="write_file")
    )


def _decline_digest(row, wait_id, approval, target_hash, proof):
    binding = [
        row["turn_id"],
        row["step"],
        row["effect_id"],
        row["binding"],
        row["tool"],
        row["version"],
        wait_id,
        approval,
        target_hash,
        proof,
    ]
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class DeclinedFiles:
    matches: dict[str, list[int]]
    includes_creation: bool


def declined_files(db, pid, tid, revision, ports) -> DeclinedFiles | None:
    """Redeem a decision against the rejected preview and any existing original."""
    rows = db.execute(
        """SELECT e.*, c.checkpoint, w.wait_id, w.card, a.answer
           FROM runtime_effects e JOIN runtime_calls c USING(turn_id,step)
           LEFT JOIN runtime_waits w USING(turn_id,step)
           LEFT JOIN runtime_answers a USING(turn_id,wait_id)
           WHERE e.turn_id=? AND c.state='completed'
             AND json_extract(c.checkpoint,'$.status')='rejected'""",
        (tid,),
    )
    closed = {}
    creation = False
    for row in rows:
        checkpoint = json.loads(row["checkpoint"])
        proof = checkpoint.get("declined")
        if checkpoint.get("receipt") != {} or not isinstance(proof, dict):
            return None
        signature = proof.pop("digest", None)
        answer = json.loads(row["answer"] or "{}")
        card = json.loads(row["card"] or "{}")
        discarded = json.loads(row["draft"])
        target_hash = discarded.get("target_hash")
        writer = ports.tool_catalog.writer(row["tool"], row["version"])
        if (
            row["kind"] != "discarded"
            or not target_hash
            or not writer
            or not writer.unchanged
            or not isinstance(answer, dict)
            or not isinstance(card, dict)
            or card.get("kind") != "decision"
            or card.get("wait_id") != row["wait_id"]
            or answer.get("kind") != "decision"
            or answer.get("choice") != "reject"
            or proof.get("revision") != revision
            or signature
            != _decline_digest(
                row, row["wait_id"], answer.get("approval_digest"), target_hash, proof
            )
        ):
            return None
        scope, _ = writer.scope(db, pid, tid, ports.model.route_id)
        if "version" not in proof:
            return None
        if proof["version"] is None:
            # The signed decision canceled this creation. There is no original
            # to revalidate and no claim that the name is still unused.
            if discarded.get("area") != "file" or discarded.get("operation") != "create":
                return None
            creation = True
        elif not _read(db, writer.unchanged, scope, proof["version"], target_hash):
            return None
        closed[row["effect_id"]] = proof["matches"]
    return DeclinedFiles(closed, creation)


def obligations(db, task_id, revision, prompt):
    """Return private receipt links. Only live ToolFacts can redeem these links."""
    requests = _requirements(prompt)
    required = [
        dict(quote=r["quote"], area=r["area"], operation=r["operation"], candidates=[])
        for r in requests
    ]
    rows = db.execute(
        """SELECT e.*,c.checkpoint,u.answer FROM agent_task_turns a JOIN runtime_effects e USING(turn_id)
           JOIN runtime_calls c USING(turn_id,step)
           LEFT JOIN runtime_waits w USING(turn_id,step)
           LEFT JOIN runtime_answers u USING(turn_id,wait_id)
           WHERE a.task_id=? AND c.state='completed'
             AND json_extract(c.checkpoint,'$.status')='applied' ORDER BY c.rowid""",
        (task_id,),
    )
    results = []
    for row in rows:
        proposed = _draft(row)
        decision = _approval(row["kind"], proposed, json.loads(row["answer"] or "null"))
        if decision.kind != "apply":
            raise Conflict("成果没有对应的操作决定")
        change = decision.change
        receipt = json.loads(row["checkpoint"])["receipt"]
        for request, item in zip(requests, required, strict=True):
            if _satisfies(request, proposed, change, revision):
                item["candidates"].append(row["effect_id"])
        result = dict(
            effect_id=row["effect_id"],
            revision=change.goal_revision,
            area=change.area,
            operation=change.operation,
            target=change.target if change.area == "file" else receipt["target"],
            version=receipt["version"],
        )
        # Only the user's approval can substitute the proposed alternate.
        # Keep this in the private link, subject to the live receipt checks.
        if (
            change.area == "file"
            and change.operation == "create"
            and change.target != proposed.target
            and change.target == proposed.save_as
        ):
            result["saved_as"] = True
        results.append(result)
    return required, results


def receipts(db, tid, *, local_only=False):
    # A completed slot has one effect and each effect ID is unique. A copied
    # checkpoint cannot borrow a sibling's proof, even across task segments.
    rows = db.execute(
        """SELECT c.checkpoint,e.effect_id,e.tool FROM runtime_calls c
        JOIN runtime_effects e USING(turn_id,step)
        WHERE c.turn_id IN (
            SELECT ? UNION SELECT b.turn_id FROM agent_task_turns a
            JOIN agent_task_turns b USING(task_id) WHERE a.turn_id=? AND b.rowid<=a.rowid
        ) AND c.step GLOB 'write.*'
        AND c.state='completed' ORDER BY c.rowid""",
        (tid, tid),
    )
    items = []
    for checkpoint, eid, tool in rows:
        receipt = _applied_receipt(checkpoint, eid)
        if receipt and (tool == "write_file") == ("file_id" in receipt):
            items.append(receipt)
    if local_only:
        # A user retains their local copy even when the original inputs may no
        # longer enter a model request. No names, draft contents or source IDs.
        items = [
            {
                k: r[k]
                for k in (
                    "file_id",
                    "memory_id",
                    "duplicate",
                    "version",
                    "effect_id",
                    "operation",
                    "area",
                )
                if k in r
            }
            for r in items
            if r.get("file_id") or r.get("memory_id")
        ]
    return items or None
