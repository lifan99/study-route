"""Start an isolated, loopback-only app for the full browser acceptance check."""

import argparse
import json
import socket
from contextlib import ExitStack
from pathlib import Path

import uvicorn

from study_route.activities.media import VoiceUnavailable, synthesize
from study_route.agent.runtime import TutorReply
from study_route.app import create_app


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
    parser.add_argument("--study-v2", action="store_true")
    parser.add_argument("--migration", action="store_true")
    parser.add_argument("--transcript-only", action="store_true")
    parser.add_argument(
        "--chat-fixture", choices=["organizer", "migration", "workflow"], default=None
    )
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
    stack = ExitStack()
    if args.study_v2:
        from study_provider import provider
        from test_agent import envelope, output

        from study_route.agent.runtime import OpenAICompatibleModel

        if args.real_model:
            parser.error("正式学习回归只使用本机固定响应")
        import sys
        from threading import Event, Thread

        release = Event()

        def release_occupied_workers():
            if sys.stdin.readline().strip() == "release":
                release.set()

        Thread(target=release_occupied_workers, daemon=True).start()

        def respond(name, data):
            if "并发观察固定题" in str(data["messages"]):
                if not release.wait(60):
                    raise TimeoutError("fixed model barrier")
                return 200, envelope({"status": "missing", "missing_basis": ""})
            if name == "material_coverage":
                return 200, envelope({"status": "full", "missing_basis": ""})
            context = json.loads(data["messages"][-1]["content"])
            definition = "速度既有大小，也有方向。"
            passage = next(p for p in context["passages"] if definition in p["text"])
            citation = {"passage_id": passage["id"], "quote": definition}
            incorrect = "速度没变" in str(context["answer"])
            return 200, envelope(
                output(
                    sufficiency="insufficient" if incorrect else "sufficient",
                    help_kind="key_hint" if incorrect else "clarification",
                    support=[citation],
                    citations=[citation] if incorrect else [],
                )
            )

        teaching, _ = stack.enter_context(provider(respond))

        class BrowserModel(OpenAICompatibleModel):
            def compose(self, **kwargs):
                return activity_model.compose(**kwargs)

        activity_model = model
        model = BrowserModel(base_url=teaching._base_url, model="fixed")
    gateway = None
    fixture_grant = None
    if args.chat_fixture:
        from fixture_chat_gateway import seed_chat_fixture, strict_chat_gateway

        fixture_grant = seed_chat_fixture(args.data_dir, args.chat_fixture)
        gateway = strict_chat_gateway(fixture_grant)
    app = create_app(
        args.data_dir,
        None if args.real_model else model,
        study_v2=args.study_v2,
        study_permits=lambda pid, editions: args.study_v2,
        research_sources={} if args.migration or args.study_v2 else None,
        voice_renderer=unavailable_voice if args.transcript_only else synthesize,
        chat_gateway=gateway,
        runtime_v2=bool(args.migration or args.chat_fixture),
    )
    if fixture_grant is not None:
        from fastapi.responses import JSONResponse

        @app.middleware("http")
        async def fixture_metadata(request, call_next):
            if request.url.path == "/fixture":
                return JSONResponse({"chat_fixture": fixture_grant})
            return await call_next(request)

    with stack, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
