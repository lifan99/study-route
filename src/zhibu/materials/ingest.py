"""Extract page-bound passages and tokenize a separate copy for the Chinese index."""

import re
from dataclasses import dataclass
from zipfile import BadZipFile

import jieba
from docx.exceptions import PythonDocxError
from docx.oxml.exceptions import XmlchemyError
from lxml.etree import XMLSyntaxError
from pptx.exc import PythonPptxError

from .containers import check_container
from .document import EvidenceUse
from .formats import FORMATS, material_format
from .layout import PageLayout

_STOP_WORDS = frozenset(
    "的 了 着 过 在 也 又 是 有 和 与 或 就 我 你 他 它 这 那 把 被 从 对 请 吗 呢 啊 "
    "什么 怎么 怎样 如何 为什么 哪些 这个 那个 一个 我们 你们 它们 讲解 解释 一下 "
    "意思 请问 有没有 是不是 能不能 到底 什么意思".split()
)

_PASSAGE_LENGTH = 640


def tokens(text: str) -> list[str]:
    return [
        word.casefold()
        for word in jieba.cut_for_search(text)
        if word.isalnum() and word not in _STOP_WORDS
    ]


def _split_page(text: str):
    """Prefer complete sentences and retain their exact text for quote checks."""
    while len(text) > _PASSAGE_LENGTH:
        boundaries = list(re.finditer(r"[。！？；\n]", text[:_PASSAGE_LENGTH]))
        end = boundaries[-1].end() if boundaries else _PASSAGE_LENGTH
        yield text[:end].strip()
        text = text[end:].lstrip()
    if text:
        yield text


@dataclass(frozen=True)
class IndexedPassage:
    page: int
    text: str
    words: str
    box: tuple[float, float, float, float] | None
    kind: str
    locator: dict | None = None
    evidence_use: EvidenceUse = "eligible"


def prepare_index(raw: bytes) -> tuple[int, list[IndexedPassage], list[dict]]:
    return _prepare_format(raw, "pdf")


def _index_pdf(pages: list[PageLayout]) -> tuple[int, list[IndexedPassage], list[dict]]:
    passages = []
    issues = []
    for page in pages:
        if not page.blocks and not page.issues:
            issues.append({"page": page.number, "kind": "blank", "box": None})
        for block in page.blocks:
            for text in _split_page(block.text.strip()):
                if any(character.isalnum() for character in text):
                    passages.append(
                        IndexedPassage(
                            page.number, text, " ".join(tokens(text)), block.box, block.kind
                        )
                    )
        issues.extend(
            {"page": page.number, "kind": issue.kind, "box": issue.box} for issue in page.issues
        )
    if not passages and all(issue["kind"] == "blank" for issue in issues):
        raise ValueError("PDF 中没有可读取的文字或图像。")
    return len(pages), passages, issues


def extract(raw: bytes) -> tuple[int, list[tuple[int, str, str]]]:
    """Page-bound text for callers that only consume lexical evidence."""
    pages, passages, _ = prepare_index(raw)
    return pages, [(p.page, p.text, p.words) for p in passages]


def prepare_material(raw: bytes, name: str) -> tuple[int, list[IndexedPassage], list[dict]]:
    """Prepare an entire edition before the library replaces its searchable version."""
    fmt = material_format(name)
    if len(raw) > 24 * 1024**2:
        raise ValueError("每份材料最大为 24 MiB。")
    return _prepare_format(raw, fmt)


def _prepare_format(raw: bytes, fmt: str) -> tuple[int, list[IndexedPassage], list[dict]]:
    entry = FORMATS[fmt]
    try:
        if entry.check_container:
            check_container(raw, fmt)
        document = entry.read(raw)
    except (
        KeyError,
        IndexError,
        OSError,
        BadZipFile,
        XMLSyntaxError,
        PythonDocxError,
        XmlchemyError,
        PythonPptxError,
    ) as exc:
        raise ValueError("材料文档结构不完整，请重新导出。") from exc

    if isinstance(document, list):
        return _index_pdf(document)
    passages = []
    for block in document.blocks:
        # Readers emit each verified table as an indivisible evidence block.
        if block.kind == "table" and len(block.text) > _PASSAGE_LENGTH:
            raise ValueError("已解析的表格片段超出可引用范围。")
        parts = [block.text] if len(block.text) <= _PASSAGE_LENGTH else _split_page(block.text)
        for text in parts:
            words = tokens(text)
            if words:
                passages.append(
                    IndexedPassage(
                        block.locator["unit"],
                        text,
                        " ".join(words + tokens(block.locator["label"]))
                        if block.evidence_use == "eligible"
                        else "",
                        None,
                        block.kind,
                        block.locator,
                        block.evidence_use,
                    )
                )
    issues = [
        {
            "page": issue.locator["unit"],
            "kind": issue.kind,
            "box": issue.locator.get("box"),
            "locator": issue.locator,
        }
        for issue in document.issues
    ]
    if not passages and not issues:
        raise ValueError("材料中没有可读取的文字或图像。")
    return document.units, passages, issues
