"""Deterministic WF-06 model for the loopback browser scenario."""

import socket
import sys
import time
from pathlib import Path

import uvicorn
from migration_fixture import MigrationTutor

from study_route.agent.model import ModelUnavailable
from study_route.app import create_app


class BookTutor(MigrationTutor):
    def __init__(self, root: Path):
        self.root = root

    def compose(self, *, name, context, instructions, schema):
        if name == "book_outline":
            return {"title": "色彩手册", "chapters": ["紫色记录", "红色记录"]}
        if name == "book_chapter":
            title = context["chapter"]
            with (self.root / "chapter-calls").open("a", encoding="utf-8") as log:
                log.write(title + "\n")
            if title == "紫色记录" and not (self.root / "repaired").exists():
                deadline = time.monotonic() + 25
                while not (self.root / "reader-closed").exists():
                    if time.monotonic() > deadline:
                        raise TimeoutError("Test did not close the reader")
                    time.sleep(0.02)
                raise ModelUnavailable("Controlled failure")
            return {"text": f"正文：{title}", "sources": [self.reference(context["passages"])]}
        return super().compose(name=name, context=context, instructions=instructions, schema=schema)


if __name__ == "__main__":
    root = Path(sys.argv[1])
    app = create_app(root, BookTutor(root))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        print(f"http://127.0.0.1:{sock.getsockname()[1]}", flush=True)
        uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error")).run(sockets=[sock])
