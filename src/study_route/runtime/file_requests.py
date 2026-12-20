"""Exact single-file instructions shared by delivery accounting and local verification."""

import hashlib
import re
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class LiteralEdit:
    operation: Literal["create", "append"]
    path: str
    line: str
    unique: bool = False
    final_newline: bool = False

    def matches(self, delta: str, published: str) -> bool:
        if self.operation == "create":
            return published == delta == self.line
        if not delta or not published.endswith(delta):
            return False
        original = published[: -len(delta)]
        # Append may need a separator before the requested line.
        expected = self.line if not original or original.endswith("\n") else "\n" + self.line
        if delta != expected + "\n" and (self.final_newline or delta != expected):
            return False
        return not self.unique or self.line not in original.splitlines()


@dataclass(frozen=True)
class FieldReplacement:
    """An exact change to the value of one labeled line."""

    path: str | None
    label: str
    before: str
    after: str
    unchanged: str
    operation: Literal["overwrite"] = "overwrite"

    @staticmethod
    def _field(label: str) -> re.Pattern[str]:
        return re.compile(rf"^[ \t]*{re.escape(label)}[ \t]*[:：][ \t]*")

    def matches(self, published: str, previous_digest: str) -> bool | None:
        # The retired file is no longer readable. Undo just the requested change
        # and compare every original byte, including separators and the final LF.
        lines = published.splitlines(keepends=True)
        if self.unchanged:
            keep = self._field(self.unchanged)
            if not any(keep.match(line) for line in lines):
                return None
        field = self._field(self.label)
        matches = ((i, m.end()) for i, line in enumerate(lines) if (m := field.match(line)))
        first = next(matches, None)
        if not first or next(matches, None):
            return None
        index, start = first
        value = lines[index][start:]
        offset = value.find(self.after)
        if offset < 0:
            return False
        if offset != value.rfind(self.after):
            return None
        original = value[:offset] + self.before + value[offset + len(self.after) :]
        if original.find(self.before) != original.rfind(self.before):
            return None
        lines[index] = lines[index][:start] + original
        restored = "".join(lines)
        return hashlib.sha256(restored.encode()).hexdigest() == previous_digest


@dataclass(frozen=True)
class DefinitionInsertion:
    """One verbatim definition between two existing entries of a single file."""

    left: str
    right: str
    path: None = None
    operation: Literal["overwrite"] = "overwrite"

    def candidate(self, body: str, previous_digest: str, quote: str) -> tuple[str, str] | None:
        """Return the exact preview and the single new claim, or no proof."""
        # Removing the single insertion must recover the entire old version.
        # Never normalize unrelated markers, separators or final newlines.
        meaning = r"[ \t]*(?:是|指|表示|代表|为|[:：=])[ \t]*[^，,；;。！？\[\]\r\n]{1,160}"
        pattern = re.compile(
            rf"(?<![\w-])(?P<left>{re.escape(self.left)}{meaning})(?P<sep>[，,；;][ \t]*)"
            rf"(?P<entry>(?P<name>[\w-]{{1,64}}?){meaning})(?P<marker>\[1\])?"
            rf"(?P=sep)(?P<right>{re.escape(self.right)}{meaning})"
        )
        matches = list(pattern.finditer(body))
        if len(matches) != 1:
            return None
        (match,) = matches
        entry = match["entry"]
        # Quoting a true definition from elsewhere is insufficient. The
        # cited sentence must show this one item between both known entries.
        triplet = r"[，,；;][ \t]*".join(re.escape(match[k]) for k in ("left", "entry", "right"))
        if len(match[0].splitlines()) != 1 or not re.search(
            rf"(?:^|[。；;，,\n])[ \t]*{triplet}(?=$|[。；;，,\r\n])", quote
        ):
            return None
        labels = (self.left, match["name"], self.right)
        if len(set(labels)) != 3 or any(
            len(re.findall(rf"(?<![\w-]){re.escape(name)}{meaning}", text)) != 1
            for name in labels
            for text in (body, quote)
        ):
            return None
        previous = body[: match.start("entry")] + body[match.start("right") :]
        if hashlib.sha256(previous.encode()).hexdigest() != previous_digest:
            return None
        # A variable may already occur as an operand. If a mention is
        # outside a simple expression or defines the variable, abstain.
        term = rf"(?<![a-zA-Z0-9_]){re.escape(match['name'])}(?![a-zA-Z0-9_])"
        for line in previous.splitlines():
            if re.search(term, line) and not (
                re.fullmatch(r"[a-zA-Z0-9_ \t+*/×÷.^()=$-]+", line)
                and re.search(r"[+*/×÷^-]", line)
                and not re.search(rf"{term}\s*=", line)
            ):
                return None
        if match["marker"]:
            body = body[: match.start("marker")] + body[match.end("marker") :]
        return body, entry


_TARGET = r"(?:《(?P<wrapped>[^《》\r\n]+)》|(?P<bare>[^\s《》“”，,。；;、](?:[^《》“”，,。；;、\r\n]*?[^\s《》“”，,。；;、])?))"
_CONTENT = r'(?:“(?P<cn>[^“”\r\n]+)”|"(?P<en>[^"\r\n]+)")'
_CREATE = re.compile(
    rf"(?:新建|创建|保存为)\s*{_TARGET}\s*[，,]\s*"
    rf"(?:文件)?(?:内容|正文)(?:就|只)?(?:写|为|是|放)\s*{_CONTENT}"
)
_SAVE_QUOTE = re.compile(
    r"(?:把|将)\s*(?:(?:(?:今天|今日|本次|这次|刚才)的?)?"
    r"(?:复习|学习|课堂|会议|讨论)?(?:结论|内容|笔记|记录|要点|总结|正文|这段话|这句话))?"
    rf"\s*{_CONTENT}\s*保存为\s*{_TARGET}"
)
_APPEND = re.compile(
    rf"(?P<verb>在|向)\s*{_TARGET}\s*(?P<end>(?:的)?(?:末尾|结尾))?"
    rf"(?:只)?(?:追加|添加|加|新增)一行\s*{_CONTENT}"
    r"(?P<unique>[，,]\s*(?:不要|别|不)重复(?:前面|已有|原有)(?:的)?内容)?"
    r"(?P<final_newline>[，,]\s*(?:最后|末尾|结尾)?保留换行(?:符)?)?"
)
_VALUE = r'(?:“[^“”\r\n]+”|"[^"\r\n]+"|[\w-]{1,160}?)'
# A preamble may express intent, never another target or task.
_INTENT = r"我(?:想|打算|决定|要)"
_PREAMBLE = (
    r"(?:我(?:改|换)了?(?:主意|计划|想法)了?"
    rf"|(?:{_INTENT})?(?:先|只|仅)?(?:改|修改|调整)(?:一处|一下|一个地方))"
)
_REQUEST = r"(?:请)?(?:帮我)?"
_OTHERS = r"其[他它余]的?(?:行|内容|部分|文字|地方)?"
_UNCHANGED = (
    rf"(?:保持{_OTHERS}(?:一致|不变|原样)|{_OTHERS}保持一致"
    rf"|(?P<keep>{_VALUE})(?:保持原样|保持不变|不变|不动))"
)
_REPLACE = re.compile(
    rf"(?:{_PREAMBLE}[，,。]\s*)?(?:{_INTENT}|{_REQUEST})\s*"
    r"(?:只|仅)?(?:把|将)\s*(?:《(?P<path>[^《》\r\n]+)》\s*(?:中|里|的)?\s*)?"
    rf"(?P<label>{_VALUE})\s*(?:这|那)?一?行(?:里|中)?的\s*"
    rf"(?P<before>{_VALUE})\s*(?:改|替?换)[成为]\s*(?P<after>{_VALUE})"
    rf"(?:[，,]\s*{_UNCHANGED})?"
)


# Only a closed request to fill one gap can leave citations outside the file.
_FILL = (
    r"(?:只|仅)?(?:按|用|根据|照)(?:资料|讲义|教材|原书)的?(?:原话|原文|原句)"
    r"(?:只|仅)?(?:补上|补充|补齐|补入|插入)(?:(?:缺失?|缺少|漏掉?|遗漏)的)?"
    r"(?:这|那)?(?:一?[个条])?(?:定义|释义|解释|说明)"
)
_GAP = (
    r"\s*(?P<left>[\w-]{1,64}?)\s*(?:和|与|、)\s*"
    r"(?P<right>[\w-]{1,64}?)\s*(?:中间|之间)"
)
_PRESERVE = (
    r"[，,。]\s*(?:(?:标点|格式)(?:照|按|沿用)(?:原来|原有)的?(?:格式|样式)?[，,。]\s*)?"
    rf"{_OTHERS}(?:保持原样|保持不变|不变|不动|(?:一个字|一字)?都?(?:别|不|不要)改)"
)
_INSERT = tuple(
    re.compile(rf"{_REQUEST}(?:那就|现在|接着)?{form}{_PRESERVE}")
    for form in (rf"{_FILL}[，,。]\s*(?:放|插|补|加)(?:在|到){_GAP}", rf"在{_GAP}\s*{_FILL}")
)


def literal_edit(prompt: str) -> LiteralEdit | FieldReplacement | DefinitionInsertion | None:
    """Match the entire user request. Never infer a target from tool arguments."""
    text = prompt.strip().rstrip("。！!")
    for pattern in _INSERT:
        if (match := pattern.fullmatch(text)) and match["left"] != match["right"]:
            return DefinitionInsertion(match["left"], match["right"])
    if match := _REPLACE.fullmatch(text):
        label, before, after, keep = (
            token[1:-1] if token.startswith(("“", '"')) else token
            for token in (match["label"], match["before"], match["after"], match["keep"] or "")
        )
        if (
            label == keep
            or before == after
            or re.match(r"(?:再|并|还要|请|解释|说明|保持|不要)", match["keep"] or "")
            or any(len(value.splitlines()) > 1 for value in (label, before, after, keep))
            or not all(value and value == value.strip() for value in (label, before, after))
        ):
            return None
        if re.fullmatch(_OTHERS, keep):
            keep = ""
        return FieldReplacement(match["path"], label, before, after, keep)
    text = re.sub(_REQUEST, "", text, count=1)
    for op, pattern in (("create", _CREATE), ("create", _SAVE_QUOTE), ("append", _APPEND)):
        match = pattern.fullmatch(text)
        if not match:
            continue
        path = match["wrapped"] or match["bare"]
        line = match["cn"] or match["en"]
        if not path or not line.strip():
            return None
        if op == "create":
            return LiteralEdit("create", path, line)
        if match["verb"] == "在" and not match["end"]:
            return None
        return LiteralEdit(
            "append",
            path,
            line,
            unique=bool(match["unique"]),
            final_newline=bool(match["final_newline"]),
        )
    return None


def literal_create_arguments(prompt: str, arguments: dict) -> dict:
    """Remove a single unrequested LF before binding an exact, uncited creation."""
    if arguments.get("operation") not in ("create", "overwrite") or arguments.get("citations"):
        return arguments
    edit = literal_edit(prompt)
    if (
        edit
        and edit.operation == "create"
        and arguments.get("path") == edit.path
        and arguments.get("content") == edit.line + "\n"
    ):
        return arguments | {"content": edit.line}
    return arguments
