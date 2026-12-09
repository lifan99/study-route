"""Parse and split without losing physical source locations."""

import json
import os
import re
import shutil
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from langchain_text_splitters import RecursiveCharacterTextSplitter
from pypdf import PdfReader

# Reused from rag-demo's recursive page splitter; this lexical slice counts characters.
SEPARATORS = ["\n", "。", "！", "？", "；", "，", " ", ""]
PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n")


def paragraphs(text: str):
    """Yield paragraph ranges, including their trailing blank-line separator."""
    start = 0
    for match in PARAGRAPH_BREAK.finditer(text):
        yield start, match.end()
        start = match.end()
    if start < len(text):
        yield start, len(text)


def _mineru_pages(data: bytes) -> list[str]:
    models = os.environ.get("RAG_TOOL_MINERU_MODELS")
    if not models or not Path(models).is_dir():
        raise ValueError("MinerU 需要用 RAG_TOOL_MINERU_MODELS 指定本机 pipeline 权重目录。")
    python = os.getenv("RAG_TOOL_MINERU_PYTHON", sys.executable)
    if not Path(python).is_absolute() or not Path(python).is_file():
        raise ValueError("RAG_TOOL_MINERU_PYTHON 必须指向安装 MinerU 的本机 Python。")
    if not (isolate := shutil.which("bwrap")):
        raise ValueError("离线 MinerU 解析需要 Linux bubblewrap 网络隔离。")
    count = len(PdfReader(BytesIO(data)).pages)
    with TemporaryDirectory(prefix="rag-mineru-") as temp:
        work = Path(temp)
        (work / "source.pdf").write_bytes(data)
        config = work / "mineru.json"
        config.write_text(json.dumps({"models-dir": {"pipeline": str(Path(models).resolve())}}))
        cmd = [
            isolate,
            "--die-with-parent",
            "--unshare-net",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--bind",
            temp,
            temp,
            "--chdir",
            temp,
            python,
            "-c",
            "from importlib.metadata import version; import sys; "
            "sys.exit(65) if version('mineru') != '2.5.4' else None; "
            "from mineru.cli.client import main; main()",
            "-p",
            "source.pdf",
            "-o",
            "out",
            "-b",
            "pipeline",
            "-m",
            "txt",
            "-l",
            "ch_lite",
            "--source",
            "local",
            "-f",
            "false",
            "-t",
            "false",
            "-d",
            "cpu",
        ]
        # MinerU extensions may read user config or download weights. Supply only local
        # settings and isolate the whole subprocess (including native model code).
        env = {
            "PATH": os.defpath,
            "HOME": temp,
            "TMPDIR": temp,
            "MINERU_TOOLS_CONFIG_JSON": str(config),
            "MINERU_MODEL_SOURCE": "local",
            "OMP_NUM_THREADS": "2",
            "MKL_NUM_THREADS": "2",
            "HF_HUB_OFFLINE": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "TRANSFORMERS_OFFLINE": "1",
        }
        try:
            subprocess.run(
                cmd,
                env=env,
                check=True,
                timeout=300,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("MinerU 本地解析超时。") from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ValueError("MinerU 离线解析失败，请核对本地权重和网络隔离支持。") from exc
        result = work / "out/source/txt/source_content_list.json"
        if not result.is_file():
            raise ValueError("MinerU 未生成可验证的内容清单。")
        pages: list[list[str]] = [[] for _ in range(count)]
        blocks = json.loads(result.read_text(encoding="utf-8"))
        if not isinstance(blocks, list):
            raise ValueError("MinerU 内容清单格式错误。")
        for block in blocks:
            page = block["page_idx"]
            if type(page) is not int or not 0 <= page < count:
                raise ValueError("MinerU 原始页码无效。")
            if block["type"] == "text":
                pages[page].append(block["text"])
        return ["\n".join(page) for page in pages]


def load_pages(path: Path, *, data: bytes | None = None, parser: str = "mineru") -> list[str]:
    if parser not in {"mineru", "pypdf"}:
        raise ValueError("PDF 解析器必须是 mineru 或 pypdf。")
    if data is None:
        data = path.read_bytes()
    match path.suffix.lower():
        case ".pdf":
            if parser == "mineru":
                return _mineru_pages(data)
            return [page.extract_text() or "" for page in PdfReader(BytesIO(data)).pages]
        case ".txt" | ".md":
            return [data.decode("utf-8-sig")]
        case _:
            raise ValueError("只支持 UTF-8 TXT、Markdown 和有文字层的 PDF。")


def spans(text: str):
    splitter = RecursiveCharacterTextSplitter(
        separators=SEPARATORS,
        chunk_size=400,
        chunk_overlap=0,
        keep_separator=True,
        strip_whitespace=False,
    )
    # A blank line is an evidence boundary: a definition and its counter-example,
    # or two adjacent model rows, must remain separate citations.
    for start, stop in paragraphs(text):
        block = text[start:stop]
        if not block.strip():
            continue
        pieces = [block] if len(block) <= 400 else splitter.split_text(block)
        cursor = start
        for chunk in pieces:
            end = cursor + len(chunk)
            if text[cursor:end] != chunk or len(chunk) > 400:
                raise ValueError("切分结果与原文偏移不一致。")
            if chunk.strip():
                yield cursor, end, chunk
            cursor = end
        if cursor != stop:
            raise ValueError("切分未完整覆盖原文。")
