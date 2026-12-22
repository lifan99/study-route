"""One guest occupies this small server; retirement finishes before the slot is reused."""

import asyncio
import contextlib
import os
import secrets
import sys
import tempfile
from pathlib import Path
from time import monotonic


class Unavailable(Exception):
    pass


class Refused(Exception):
    pass


class Slot:
    def __init__(self, peer: Path, web: Path, temp: Path, *, idle=900, lifetime=1800):
        self.peer, self.web, self.temp = peer, web, temp
        self.idle, self.lifetime = idle, lifetime
        self.lock = asyncio.Lock()
        self.proc = self.token = self.home = None
        self.last_attempt = self.last_use = self.started = 0

    async def _retire(self):
        old, home = self.proc, self.home
        self.token = None
        if old and old.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                old.terminate()
            try:
                await asyncio.wait_for(old.wait(), 3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    old.kill()
                await old.wait()
        if home:
            home.cleanup()
        self.proc = self.home = None

    async def close(self):
        async with self.lock:
            await self._retire()

    async def sweep(self):
        async with self.lock:
            now = monotonic()
            if self.proc and (
                self.proc.returncode is not None
                or now - self.last_use >= self.idle
                or now - self.started >= self.lifetime
            ):
                await self._retire()

    async def claim(self, key: bytes):
        async with self.lock:
            now = monotonic()
            if self.proc or now - self.last_attempt < 2:
                raise Unavailable()
            self.last_attempt = now
            self.home = tempfile.TemporaryDirectory(dir=self.temp, prefix="sr-guest-")
            root = Path(self.home.name)
            try:
                env = {
                    "PATH": os.defpath,
                    "LANG": "C.UTF-8",
                    "HOME": str(root),
                    "TMPDIR": str(root),
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "STUDYROUTE_LOCAL_FOLDERS": "0",
                    "STUDYROUTE_WEB_DIR": str(self.web),
                    "STUDYROUTE_MODEL": "deepseek-flash",
                    "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                }
                self.proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "study_route.showcase.worker",
                    str(root),
                    str(self.peer),
                    env=env,
                    cwd=root,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                self.proc.stdin.write(key + b"\n")
                await self.proc.stdin.drain()
                self.proc.stdin.close()
                deadline = monotonic() + 17
                while monotonic() < deadline:
                    if self.proc.returncode is not None:
                        if self.proc.returncode == 2:
                            raise Refused()
                        raise Unavailable()
                    if (root / "app.sock").is_socket():
                        self.token = secrets.token_urlsafe(32)
                        self.last_use = self.started = monotonic()
                        return self.token
                    await asyncio.sleep(0.05)
                raise Unavailable()
            except BaseException:
                await self._retire()
                raise

    def match(self, token, *, touch=False):
        if not (
            self.token and token and token.isascii() and secrets.compare_digest(token, self.token)
        ):
            return None
        if (
            self.proc.returncode is not None
            or monotonic() - self.last_use >= self.idle
            or monotonic() - self.started >= self.lifetime
        ):
            return None
        if touch:
            self.last_use = monotonic()
        return Path(self.home.name) / "app.sock"

    async def release(self, token):
        async with self.lock:
            if self.match(token):
                await self._retire()
