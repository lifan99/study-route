"""Local, session-scoped inspection. No HTTP routes or model/tool dispatch."""

import json
import os
import re
import select
import sys
from contextlib import closing, contextmanager, suppress
from threading import Event, Lock, Thread

from study_route.activities.trace_view import prune_invalid, read_turn, sink_for_turn
from study_route.runtime import effects, ledger

from .calls import CallKey, TraceSink
from .redact import clean_detail, sensitive
from .store import TraceStore

_HELP = "on PROJECT SESSION | off | show PROJECT SESSION TURN | mark PROJECT SESSION TURN | clear PROJECT SESSION"
_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|/(?!/)[^\s/])")


def _safe(value):
    if isinstance(value, dict):
        return {_safe(k): _safe(clean_detail(v) if k == "detail" else v) for k, v in value.items()}
    if isinstance(value, list):
        return [_safe(v) for v in value]
    if isinstance(value, str):
        if sensitive(value) or _PATH.search(value):
            return "[已隐藏]"
        return "".join(c if c.isprintable() else " " for c in value)
    return value


class _SessionSink:
    """One sequential execution. bind_call samples detail once per physical model request."""

    def __init__(self, console, project, session):
        self.console = console
        self.pair = project, session
        self.ticket = None
        self.identity = None
        self.sink = None

    @property
    def detail(self):
        # A clear fences the previous sink, even when a later request in
        # the same turn has since been explicitly selected again.
        self.sink = None
        with self.console.lock:
            current = self.console.selected
            self.ticket = current if current == self.pair else None
            return self.ticket is not None

    def _enabled(self):
        with self.console.lock:
            return self.ticket is not None and self.ticket is self.console.selected

    def record(self, key: CallKey, state: str, data: dict):
        runtime = self.console.runtime
        if not runtime:
            return
        if not self.identity:
            # A directly scoped sink still requires the server's request receipt.
            session, request = self.console._identity(self.pair[0], key.turn_id)
            if session != self.pair[1] or not request:
                return
            self.identity = key.turn_id, request
        if key.turn_id != self.identity[0]:
            return
        if self.sink is None:
            self.sink = sink_for_turn(
                runtime, self.console.store, *self.pair, self.identity[1], detail=self._enabled
            )
        self.sink.record(key, state, data)


class TraceConsole:
    def __init__(self, store: TraceStore):
        self.store = store
        self.lock = Lock()
        self.selected = None
        self.runtime = None

    def scope(self, project: str, session: str) -> _SessionSink | None:
        if project and session and self.runtime:
            return _SessionSink(self, project, session)
        return None

    def _identity(self, project, turn):
        with closing(self.runtime.open_db()) as db:
            return db.execute(
                """SELECT json_extract(a.spec,'$.session_id'),a.request_id
                   FROM activity_runs a JOIN runtime_chat_context c ON c.turn_id=a.id
                   WHERE a.id=? AND a.project_id=? AND a.activity='chat' AND a.engine_version=2
                   AND json_extract(a.spec,'$.session_id')=json_extract(c.context,'$.session_id')""",
                (turn, project),
            ).fetchone() or (None, None)

    def _for_turn(self, project, turn) -> TraceSink | None:
        session, request = self._identity(project, turn)
        if request and (sink := self.scope(project, session)):
            sink.identity = turn, request
            return sink
        return None

    def _prune(self):
        self.store.prune()
        with closing(self.runtime.open_db()) as db:
            prune_invalid(db, self.runtime, self.store)

    def _show(self, project, session, turn):
        self.store.prune()
        with closing(self.runtime.open_db()) as db:
            db.execute("BEGIN")
            view = read_turn(db, self.runtime, self.store, project, session, turn)
            if view["status"] != "recorded":
                return "追踪状态 " + view["status"]
            rows = {
                "请求标识": view["request_id"],
                "规划与请求响应": view["events"],
                "实调": ledger.action_slots(db, turn),
                "检索命中": view["steps"],
                "实际写入": effects.receipts(db, turn, local_only=True) or [],
                "聊天交付": view["delivery"],
            }
        result = json.dumps(_safe(rows), ensure_ascii=False, indent=2)
        # Rendering may overlap revocation. Reopen the business snapshot and
        # release only the projection that is still authorized in full.
        with closing(self.runtime.open_db()) as db:
            if read_turn(db, self.runtime, self.store, project, session, turn) != view:
                return "追踪内容或权限已变化，请重新查看"
        if not self.store.still_current(project, session, turn, view["events"]):
            return "记录已过期或清除，请重新查看"
        return result

    def handle(self, line: str) -> str:
        if not self.runtime:
            return "本机追踪未启动"
        try:
            match line.split():
                case ["on", project, session]:
                    with self.lock:
                        self.selected = project, session
                    return "已开启所选会话的后续请求快照"
                case ["off"]:
                    with self.lock:
                        self.selected = None
                    return "已停止采集快照"
                case ["clear", project, session]:
                    with self.lock:
                        if self.selected == (project, session):
                            self.selected = None
                    self.store.clear(project, session)
                    return "已清除该会话的本机追踪"
                case ["mark", project, session, turn]:
                    from .markers import mark

                    return mark(self.runtime, self.store, project, session, turn)
                case ["show", project, session, turn]:
                    return self._show(project, session, turn)
                case _:
                    return _HELP
        except Exception:
            return "本机追踪暂不可用"

    def _maintain(self, stop):
        while not stop.wait(3600):
            with suppress(Exception):
                self._prune()

    @staticmethod
    def _print(text, stop):
        # Do not hold shutdown hostage to an unread pseudo-terminal.
        fd = sys.stdout.fileno()
        pending = memoryview((text + "\n").encode())
        while pending and not stop.is_set():
            if select.select([], [fd], [], 0.2)[1]:
                pending = pending[os.write(fd, pending[:512]) :]

    def _terminal(self, stop):
        with suppress(OSError, ValueError, AttributeError):
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                return
            self._print(_HELP, stop)
            fd = sys.stdin.fileno()
            while not stop.is_set():
                if select.select([fd], [], [], 0.2)[0]:
                    raw = os.read(fd, 4096)
                    if not raw:
                        break
                    self._print(self.handle(raw.decode(errors="replace")), stop)
        self.handle("off")

    @contextmanager
    def running(self, runtime, interactive=False):
        self.runtime = runtime
        stop = Event()
        workers = []
        try:
            with suppress(Exception):
                self._prune()
            runtime.trace_for_turn = self._for_turn
            for target in [self._maintain, self._terminal] if interactive else [self._maintain]:
                thread = Thread(target=target, args=(stop,), daemon=True)
                thread.start()
                workers.append(thread)
            yield
        finally:
            stop.set()
            for thread in workers:
                thread.join()
            runtime.trace_for_turn = None
            self.handle("off")
            self.runtime = None
