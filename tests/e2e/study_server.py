"""Start an isolated, loopback-only app for the full browser acceptance check."""

import argparse
import socket
from pathlib import Path

import uvicorn

from zhibu.activities.media import VoiceUnavailable, synthesize
from zhibu.agent.runtime import TutorReply
from zhibu.app import create_app


class FixtureTutor:
    """Script the model only. PDF import, retrieval, rules, HTTP and the UI run normally."""

    configured = True
    status = "验收用固定模型"

    def reply(self, *, goal, stage, answer, history, passages):
        definition = "速度既有大小，也有方向。"
        source = next(p for p in passages if definition in p["text"])
        citation = {"passage_id": source["id"], "quote": definition}
        initial_error = "速度没变" in answer
        return TutorReply(
            sufficiency="insufficient" if initial_error else "sufficient",
            evidence_quote=answer,
            text="结合这句教材原文再想一想。" if initial_error else "请说明你的依据。",
            help_kind="key_hint" if initial_error else "clarification",
            citations=[citation] if initial_error else [],
            transfer_prompt="旋转木马匀速转过四分之一圈，乘客的速度是否相同？请解释。",
            usage={},
            support=[citation],
            coverage="full",
        )


class MaterialsTutor(FixtureTutor):
    """Choose two verified sources so the browser can reopen both exact anchors."""

    def reply(self, *, goal, stage, answer, history, passages, reading_issues=None):
        refs = [
            {"passage_id": next(p["id"] for p in passages if quote in p["text"]), "quote": quote}
            for quote in ("汽车转弯时速度的方向改变。", "第3张的转弯例子")
        ]
        return TutorReply(
            "unknown",
            "",
            "请对照讲义中的定义和课件中的例子。",
            "key_hint",
            refs,
            "",
            support=refs,
            coverage="full",
            readable_basis=True,
        )


def unavailable_voice(_lines: list[dict]) -> bytes:
    raise VoiceUnavailable("固定验收环境没有语音引擎")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("--real-model", action="store_true")
    parser.add_argument("--multi-materials", action="store_true")
    parser.add_argument("--migration", action="store_true")
    parser.add_argument("--transcript-only", action="store_true")
    args = parser.parse_args()
    if args.multi_materials:
        from portable_multiformat import fixtures

        for name, raw in fixtures().items():
            (args.data_dir / name).write_bytes(raw)
    model = MaterialsTutor() if args.multi_materials else FixtureTutor()
    if args.migration:
        from migration_fixture import MigrationTutor

        if args.real_model or args.multi_materials:
            parser.error("迁移工单只使用固定模型和临时资料")
        model = MigrationTutor()
    app = create_app(
        args.data_dir,
        None if args.real_model else model,
        research_sources={} if args.migration else None,
        voice_renderer=unavailable_voice if args.transcript_only else synthesize,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
