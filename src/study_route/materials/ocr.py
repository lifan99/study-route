"""Local, user-requested OCR of an original document or image region. The result is an unverified draft."""

import math
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium

Box = tuple[float, float, float, float]

# PDFium renders on one thread at a time. Keep the pixel buffer bounded on oversized pages.
_RENDER_LOCK = threading.Lock()
_OCR_SLOTS = threading.BoundedSemaphore(2)
_MAX_EDGE = 2400
_MAX_TEXT = 16000


class OcrUnavailable(RuntimeError):
    """Local OCR cannot finish this preview."""


def _render_png(path: Path, page: int, box: Box | None, *, color: bool = False) -> bytes:
    if type(page) is not int or page < 1:
        raise ValueError("PDF 页码无效。")
    left, top, right, bottom = box if box is not None else (0.0, 0.0, 1.0, 1.0)
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError("所选区域不在当前 PDF 页内。")
    # PDFium's displayed canvas already incorporates the CropBox and page rotation.
    with _RENDER_LOCK, pdfium.PdfDocument(path) as doc:
        if page > len(doc):
            raise ValueError("PDF 页码无效。")
        with closing(doc[page - 1]) as source:
            width, height = source.get_size()
            if not all(math.isfinite(v) and v > 0 for v in (width, height)):
                raise ValueError("无法确定原页尺寸。")
            # Crop before allocating the bitmap so zooming in on a large page keeps detail.
            # PDFium also needs the dimensions of its virtual canvas to fit native integers.
            region_edge = max(width * (right - left), height * (bottom - top))
            scale = min(3, _MAX_EDGE / region_edge, 2**24 / max(width, height))
            crop = (left * width, (1 - bottom) * height, (1 - right) * width, top * height)
            with closing(
                source.render(scale=scale, crop=crop, grayscale=not color, limit_image_cache=True)
            ) as bitmap:
                result = BytesIO()
                with bitmap.to_pil() as image:
                    image.save(result, format="PNG")
                return result.getvalue()


def _run(command: list[str], data: bytes | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            input=data,
            capture_output=True,
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise OcrUnavailable("本机 OCR 超时，请选择较小区域重试。") from exc
    except OSError as exc:
        raise OcrUnavailable("无法启动本机 OCR，请检查系统文字识别组件。") from exc


def _tesseract_png(data: bytes) -> str:
    executable = shutil.which("tesseract")
    if not executable:
        raise OcrUnavailable("本机未安装 Tesseract OCR；请安装本地文字识别组件及所需语言包。")
    installed = _run([executable, "--list-langs"])
    if installed.returncode:
        raise OcrUnavailable("本机 OCR 无法读取语言包。")
    languages = set(installed.stdout.decode("utf-8", "replace").splitlines())
    selected = [lang for lang in ("chi_sim", "chi_tra", "eng") if lang in languages]
    if not selected:
        raise OcrUnavailable("请为 Tesseract 安装所需中文或英文 OCR 语言包。")
    result = _run([executable, "stdin", "stdout", "-l", "+".join(selected)], data)
    if result.returncode:
        raise OcrUnavailable("本机 OCR 无法识别这一区域，请查看原页。")
    return result.stdout.decode("utf-8", "replace")


def _recognize_png(data: bytes) -> str:
    if os.name != "nt":
        return _tesseract_png(data)
    # Windows PowerShell 5.1 exposes the installed WinRT OCR languages. Only a trusted,
    # packaged script goes on the command line; the selected image travels through stdin.
    executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = Path(__file__).with_name("windows_ocr.ps1").read_text(encoding="utf-8")
    result = _run([str(executable), "-NoProfile", "-NonInteractive", "-Command", script], data)
    if result.returncode == 11:
        raise OcrUnavailable("请在 Windows 语言设置中添加中文或英文的光学字符识别语言包。")
    if result.returncode:
        raise OcrUnavailable("Windows 本机文字识别暂不可用，请检查系统 OCR 语言包。")
    return result.stdout.decode("utf-8-sig", "strict")


def recognize_region(path: Path, page: int, box: Box | None) -> str:
    """Recognize only pixels rendered from the caller-authorized original edition."""

    def render() -> bytes:
        try:
            return _render_png(path, page, box)
        except pdfium.PdfiumError as exc:
            raise ValueError("无法渲染这份 PDF 的指定区域。") from exc

    return recognize_rendered(render)


def recognize_rendered(render: Callable[[], bytes]) -> str:
    """Bound concurrent rendering and recognition for both photos and PDF pages."""
    if not _OCR_SLOTS.acquire(blocking=False):
        raise OcrUnavailable("本机正在识别其他区域，请稍后重试。")
    try:
        text = _recognize_png(render()).strip()
        if len(text) > _MAX_TEXT:
            raise OcrUnavailable("区域内文字过多，请缩小范围后再次识别。")
        return text
    finally:
        _OCR_SLOTS.release()
