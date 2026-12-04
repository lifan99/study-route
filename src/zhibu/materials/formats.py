"""Formats accepted by upload, their readers and their workbench preview entry points."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Literal

from . import docx, epub, images, plain, pptx, tabular
from .document import Document
from .layout import LAYOUT_VERSION, PageLayout, inspect_pdf

Preview = Literal["pdf", "structure", "image"]


@dataclass(frozen=True)
class MaterialFormat:
    extensions: tuple[str, ...]
    read: Callable[[bytes], Document | list[PageLayout]]
    version: str
    preview: Preview
    check_container: bool = False


# Change a version only when that reader's output or interpretation changes.
FORMATS = {
    "pdf": MaterialFormat((".pdf",), inspect_pdf, LAYOUT_VERSION, "pdf"),
    "txt": MaterialFormat((".txt",), partial(plain.parse, markdown=False), "txt-1", "structure"),
    "md": MaterialFormat(
        (".md", ".markdown"), partial(plain.parse, markdown=True), "md-2", "structure"
    ),
    "docx": MaterialFormat((".docx",), docx.parse, "docx-2", "structure", check_container=True),
    "pptx": MaterialFormat((".pptx",), pptx.parse, "pptx-2", "structure", check_container=True),
    "xlsx": MaterialFormat(
        (".xlsx",),
        partial(tabular.parse, extension=".xlsx"),
        "xlsx-2",
        "structure",
        check_container=True,
    ),
    "csv": MaterialFormat(
        (".csv",), partial(tabular.parse, extension=".csv"), "csv-2", "structure"
    ),
    "tsv": MaterialFormat(
        (".tsv",), partial(tabular.parse, extension=".tsv"), "tsv-2", "structure"
    ),
    "epub": MaterialFormat((".epub",), epub.parse, "epub-2", "structure", check_container=True),
    "png": MaterialFormat(
        (".png",), partial(images.parse, expected_format="png"), "png-1", "image"
    ),
    "jpeg": MaterialFormat(
        (".jpg", ".jpeg"), partial(images.parse, expected_format="jpeg"), "jpeg-1", "image"
    ),
}


def supported_extensions() -> list[str]:
    return [suffix for entry in FORMATS.values() for suffix in entry.extensions]


def material_format(filename: str) -> str:
    name = filename.strip()
    if not name or any(c in name for c in ("/", "\\", "\0")):
        raise ValueError("材料名称须为有效的文件名。")
    suffix = Path(name).suffix.lower()
    for fmt, entry in FORMATS.items():
        if suffix in entry.extensions:
            return fmt
    raise ValueError("暂不支持这种材料格式。")


def parser_version(fmt: str) -> str:
    return FORMATS[fmt].version


def reader_scope(materials: list[dict]) -> str | dict[str, str]:
    """Identify the selected readers, preserving the historical PDF-only scope."""
    active = {material.get("format", "pdf") for material in materials}
    if active <= {"pdf"}:
        return parser_version("pdf")
    return {fmt: parser_version(fmt) for fmt in sorted(active)}
