"""Render source-linked instructional figures and spoken dialogues with local engines."""

import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import Literal

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field

from study_route.agent.model import ModelUnavailable, check_call_allowed
from study_route.evidence.adjudication import checked_quotes

from .authoring import compose
from .lessons import Reference
from .quiz import Text


class VoiceUnavailable(ModelUnavailable):
    pass


class Node(BaseModel):
    text: str = Field(min_length=1, max_length=180)
    sources: list[Reference] = Field(min_length=1, max_length=3)


class Diagram(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    nodes: list[Node] = Field(min_length=2, max_length=10)
    edges: list[tuple[int, int]] = Field(min_length=1, max_length=16)


class Line(BaseModel):
    speaker: Literal["host", "tutor"]
    text: str = Field(min_length=1, max_length=320)
    sources: list[Reference] = Field(min_length=1, max_length=3)


class Dialogue(BaseModel):
    title: Text
    lines: list[Line] = Field(min_length=2, max_length=16)


def _font(size: int):
    for path in (
        os.environ.get("STUDYROUTE_DIAGRAM_FONT"),
        "msyh.ttc",
        "NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/mnt/c/Windows/Fonts/msyh.ttc",
        "DejaVuSans.ttf",
    ):
        if path:
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _wrap(text, font, width):
    lines = [""]
    for c in text:
        if c == "\n" or (lines[-1] and font.getlength(lines[-1] + c) > width):
            lines.append("")
        if c != "\n":
            lines[-1] += c
    return lines


def render_diagram(title: str, nodes: list[dict], edges: list[tuple[int, int]]) -> bytes:
    font = _font(25)
    heading = _font(32)
    labels = [_wrap(n["text"], font, 620) for n in nodes]
    title_lines = _wrap(title, heading, 830)
    top = 48 + 46 * len(title_lines)
    positions = []
    for lines in labels:
        height = 42 + 36 * len(lines)
        positions.append((top, top + height))
        top += height + 52
    image = Image.new("RGB", (960, top), "#f7faf8")
    draw = ImageDraw.Draw(image)
    draw.multiline_text((38, 18), "\n".join(title_lines), font=heading, fill="#153b38", spacing=6)
    for i, (a, b) in enumerate(edges):
        if not 0 <= a < len(nodes) or not 0 <= b < len(nodes) or a == b:
            raise ValueError("图示连接未对应有效节点")
        start = sum(positions[a]) // 2
        end = sum(positions[b]) // 2
        x = 777 + 10 * i
        draw.line([(725, start), (x, start), (x, end), (727, end)], fill="#317c71", width=3)
        draw.polygon([(725, end), (738, end - 6), (738, end + 6)], fill="#317c71")
    for (y, bottom), lines in zip(positions, labels, strict=True):
        draw.rounded_rectangle((44, y, 724, bottom), 12, fill="white", outline="#408378", width=2)
        draw.multiline_text((65, y + 14), "\n".join(lines), font=font, fill="#153b38", spacing=6)
    dest = io.BytesIO()
    image.save(dest, format="PNG")
    return dest.getvalue()


def validate_wav(raw: bytes) -> tuple[int, bytes]:
    try:
        with wave.open(io.BytesIO(raw)) as wav:
            rate = wav.getframerate()
            if wav.getsampwidth() != 2 or wav.getnchannels() != 1 or not 8000 <= rate <= 48000:
                raise ValueError
            frames = wav.readframes(rate * 601)
            if len(frames) < rate // 5 or len(frames) > rate * 1200 or len(set(frames)) < 16:
                raise ValueError
            return rate, frames
    except (EOFError, wave.Error, ValueError) as exc:
        raise VoiceUnavailable("本机语音引擎未返回有效的 PCM 语音") from exc


def join_clips(clips: list[bytes]) -> bytes:
    if not clips:
        raise VoiceUnavailable("没有可合成的音轨")
    dest = io.BytesIO()
    rate = None
    with wave.open(dest, "wb") as wav:
        for clip in clips:
            measured, frames = validate_wav(clip)
            if rate is None:
                rate = measured
                wav.setparams((1, 2, rate, 0, "NONE", ""))
            elif rate != measured:
                raise VoiceUnavailable("本机音轨采样率不一致")
            wav.writeframesraw(frames)
            wav.writeframesraw(bytes(2 * (rate // 4)))
    return dest.getvalue()


def synthesize(lines: list[dict]) -> bytes:
    try:
        if sys.platform == "win32":
            shell = (
                Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            )
            script = Path(__file__).with_name("windows_speech.ps1").read_text(encoding="utf-8")
            result = subprocess.run(
                [str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                input=json.dumps(
                    [{k: line[k] for k in ("speaker", "text")} for line in lines],
                    ensure_ascii=False,
                ).encode(),
                capture_output=True,
                timeout=120,
                check=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            tracks = json.loads(result.stdout)
            if not isinstance(tracks, list) or len(tracks) != len(lines):
                raise VoiceUnavailable("本机语音引擎未返回完整的对话")
            return join_clips([base64.b64decode(t, validate=True) for t in tracks])
        engine = shutil.which("espeak-ng") or shutil.which("espeak")
        if not engine:
            raise VoiceUnavailable("请安装本机 eSpeak NG 或使用 Windows 本机语音")
        clips = []
        for line in lines:
            check_call_allowed()
            language = "zh" if re.search(r"[\u3400-\u9fff]", line["text"]) else "en"
            voice = language + ("+m3" if line["speaker"] == "host" else "+f3")
            result = subprocess.run(
                [engine, "-v", voice, "--stdout", "--stdin"],
                input=line["text"].encode(),
                capture_output=True,
                timeout=20,
                check=True,
            )
            clips.append(result.stdout)
        return join_clips(clips)
    except (subprocess.SubprocessError, OSError, ValueError, TypeError) as exc:
        raise VoiceUnavailable("本机语音合成失败，可检查两种可用语音后重试") from exc


def advance(model, activity, context, output, sources, renderer):
    if not sources:
        raise ValueError("图示和讲解需要可核对的来源")
    visible = {p["id"]: p for p in sources}
    if activity == "audio" and "lines" in output:
        raw = renderer(output["lines"])
        validate_wav(raw)
        return "completed", output | {"file_type": "audio/wav", "_file": raw}
    if activity == "diagram":
        figure = compose(
            model,
            "teaching_diagram",
            "根据选材组织概念图。每个节点提供依据，连接使用从 0 开始的编号。",
            context,
            Diagram,
        )
        nodes = [
            {
                "text": n.text,
                "sources": checked_quotes([r.model_dump() for r in n.sources], visible),
            }
            for n in figure.nodes
        ]
        check_call_allowed()
        return "completed", {
            "title": figure.title,
            "nodes": nodes,
            "edges": figure.edges,
            "file_type": "image/png",
            "_file": render_diagram(figure.title, nodes, figure.edges),
        }
    dialogue = compose(
        model, "audio_overview", "用两位讲解者轮流说明资料，每段附可核对原文。", context, Dialogue
    )
    if any(
        a.speaker == b.speaker for a, b in zip(dialogue.lines, dialogue.lines[1:], strict=False)
    ):
        raise ValueError("音频对话需要两位讲解者交替发言")
    lines = [
        {
            "speaker": line.speaker,
            "text": line.text,
            "sources": checked_quotes([r.model_dump() for r in line.sources], visible),
        }
        for line in dialogue.lines
    ]
    return "queued", {"title": dialogue.title, "lines": lines}
