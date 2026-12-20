"""Exact single-file instructions shared by delivery accounting and local verification."""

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


def literal_edit(prompt: str) -> LiteralEdit | None:
    """Match the entire user request. Never infer a target from tool arguments."""
    text = re.sub(r"^(?:请)?(?:帮我)?", "", prompt.strip().rstrip("。！!"))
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
