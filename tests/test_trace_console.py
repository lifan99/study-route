"""Terminal-only tracing against real chat requests and synthetic, local model replies."""

import sys
from pathlib import Path
from secrets import token_hex

import pytest
import uvicorn
from chat_activity_client import chat_client
from fastapi.testclient import TestClient
from library_fixture import put_selection
from test_chat_tool_planning import ModelScript, answer_plan, counting_gateway, setup
from test_library_revocation import search, setup_library
from test_native_protocol import choice as native_choice
from test_runtime_kernel import BASE
from test_source_library_workflow import finish, submit
from test_source_library_workflow import model as local_model  # noqa: F401
from test_trace_store import historical_detail
from test_workspace_files import base, endpoint
from test_workspace_writes import NAME, plans, write

from study_route import app
from study_route.tracing.console import TraceConsole
from study_route.tracing.store import TraceStore


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("STUDYROUTE_DATA_DIR", str(tmp_path / "workspace"))
    monkeypatch.delenv("STUDYROUTE_SHARED_DEMO", raising=False)


def test_selection_history_restart_retention_and_clear(tmp_path):
    root = tmp_path / "workspace"
    pid, _, doc = setup_library(root)
    url = base(pid)
    now = 10
    trace = TraceConsole(TraceStore(root, lambda: now))
    script = ModelScript(search)

    def chat(client, key, session="s"):
        tid = submit(client, url, key, session_id=session, prompt="Find quartzsignal " + key)
        finish(client, url, tid)
        return f"show {pid} {session} {tid}"

    with chat_client(root, url, script=script, local_trace=trace) as c:
        first = chat(c, "before")
        assert "search_materials" in trace.handle(first)
        assert "REV-TEXT" not in trace.handle(first)
        trace.handle(f"on {pid} s")
        assert "REV-TEXT" not in trace.handle(chat(c, "other", "new"))
        saved = chat(c, "selected")
        assert "REV-TEXT" not in trace.handle(saved) and "Find quartzsignal" not in trace.handle(
            saved
        )
        historical_detail(
            trace.runtime, trace.store, pid, "s", saved.split()[-1], "before REV-TEXT"
        )
        trace.handle("off")
        result = trace.handle(saved)
        assert all(
            v in result
            for v in ("REV-TEXT", doc.material_id, "before", "search_materials", "completed")
        )
        assert "REV-TEXT" not in trace.handle(first)
        assert "REV-TEXT" not in trace.handle(saved.replace(" s ", " new "))
        assert "REV-TEXT" not in trace.handle(chat(c, "off"))
        public = c.get(url + "/chats/s").raise_for_status().text
        assert script.systems[-1][:18] not in public and "prompt_tokens" not in public
        assert script.systems[-1][:18] not in result
        trace.handle(f"on {pid} s")
    trace = TraceConsole(TraceStore(root, lambda: now))
    with chat_client(root, url, script=script, local_trace=trace) as c:
        assert "REV-TEXT" in trace.handle(saved)
        assert "REV-TEXT" not in trace.handle(chat(c, "restart"))
        now += 7 * 86400
        assert "REV-TEXT" not in trace.handle(saved)
        assert "search_materials" in trace.handle(saved)
        trace.handle(f"clear {pid} s")
        assert "search_materials" not in trace.handle(saved)


@pytest.mark.parametrize("switch", ["on", "off", "reselect", "clear"])
def test_late_answer_does_not_inherit_new_permission(tmp_path, switch):
    root = tmp_path / "workspace"
    pid, _, other = setup(root, None)
    trace = TraceConsole(TraceStore(root))
    select = f"on {pid} s"

    def late(packet):
        if switch == "reselect":
            trace.handle(f"on {other} s")
            trace.handle(select)
        else:
            trace.handle({"on": select, "off": "off", "clear": f"clear {pid} s"}[switch])
        return {"text": "LATE_BODY", "citations": []}

    script = ModelScript(answer_plan, answer=late)
    with chat_client(root, base(pid), script=script, local_trace=trace) as c:
        trace.handle(f"on {other} s" if switch == "on" else select)
        tid = submit(c, base(pid), "first", session_id="s", prompt="Private question")
        finish(c, base(pid), tid)
        result = trace.handle(f"show {pid} s {tid}")
        assert "LATE_BODY" not in result
        assert "Private question" not in result
        assert ("completed" in result) == (switch != "clear")
        assert script.stages == ["decide"]


@pytest.mark.parametrize("selected", [True, False])
@pytest.mark.parametrize("truncated", [True, False])
def test_actual_file_version_separate_from_failed_chat(tmp_path, selected, truncated):
    root = tmp_path / "workspace"
    pid, _, _ = setup(root, None)

    def response(_):
        if truncated:
            return native_choice(finish="length", content="PRIVATE_DRAFT")
        return {"text": 7, "citations": ["PRIVATE_DRAFT"]}

    script = plans(write(), answer=response)
    trace = TraceConsole(TraceStore(root))
    with chat_client(root, base(pid), script=script, local_trace=trace) as c:
        if selected:
            trace.handle(f"on {pid} s")
        tid = submit(c, base(pid), "file", session_id="s", prompt="创建" + NAME)
        phase = "failed" if truncated else "completed"
        finish(c, base(pid), tid, phase)
        for _ in range(2):
            result = trace.handle(f"show {pid} s {tid}")
            assert phase in result and "write_file" in result
            assert "PRIVATE_DRAFT" not in result
            if not truncated:
                assert "unverified_evidence" in result
            assert '"version": 1' in result
        files = c.get(endpoint(pid)).raise_for_status().json()["files"]
        assert len(files) == 1 and files[0]["version"] == 1
        assert files[0]["file_id"] in result
        assert script.stages == ["decide"] * (2 if truncated else 3)


def test_terminal_filters_and_revocation(tmp_path):
    root = tmp_path / "workspace"
    pid, _, _ = setup_library(root)
    trace = TraceConsole(TraceStore(root))
    dirty = "路径 /home/example/file.bin C:\\private\\name \x1b[31m \u202e"
    with chat_client(root, base(pid), script=ModelScript(search), local_trace=trace) as c:
        trace.handle(f"on {pid} s")
        tid = submit(c, base(pid), "find", session_id="s", prompt=dirty)
        finish(c, base(pid), tid)
        command = f"show {pid} s {tid}"
        assert "REV-TEXT" not in trace.handle(command)
        historical_detail(trace.runtime, trace.store, pid, "s", tid, "REV-TEXT")
        result = trace.handle(command)
        assert "REV-TEXT" in result
        assert not any(s in result for s in ("example", "private\\", "\x1b", "\u202e"))
        put_selection(
            c, base(pid) + "/chat-library-selection/s", json={"mode": "none", "library_ids": []}
        ).raise_for_status()
        assert "REV-TEXT" not in trace.handle(command)


def test_embedded_demo_and_redirected_cli(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    pid, _, _ = setup(root, None)
    with chat_client(root, base(pid), script=ModelScript(answer_plan)) as c:
        finish(c, base(pid), submit(c, base(pid), "embedded"))
    directory = Path.home() / ".local/state/study-route/traces"
    assert not directory.exists()
    monkeypatch.setattr(sys, "argv", ["study-route", "--trace-console"])

    def inspect(application, **kwargs):
        with TestClient(application, base_url=BASE) as client:
            assert client.get("/api/status").is_success
            assert not any("trace" in path for path in application.openapi()["paths"])

    monkeypatch.setattr(uvicorn, "run", inspect)
    monkeypatch.setenv("STUDYROUTE_SHARED_DEMO", "1")
    app.main()
    assert not directory.exists()
    monkeypatch.delenv("STUDYROUTE_SHARED_DEMO")
    app.main()
    assert len(list(directory.glob("*/trace.sqlite3"))) == 1


def test_reenable_after_clear_only_next_model_request(tmp_path):
    root = tmp_path / "workspace"
    pid, _, _ = setup(root, None)
    trace = TraceConsole(TraceStore(root))

    def change(packet, script):
        if script.plan_calls > 1:
            return answer_plan(packet, script)
        trace.handle(f"clear {pid} s")
        trace.handle(f"on {pid} s")
        return answer_plan(packet, script)

    with chat_client(root, base(pid), script=ModelScript(change), local_trace=trace) as c:
        trace.handle(f"on {pid} s")
        tid = submit(c, base(pid), "first", session_id="s", prompt="Private question")
        finish(c, base(pid), tid)
        result = trace.handle(f"show {pid} s {tid}")
        assert '"step": "plan.' not in result
        assert "unrecorded" in result
        next_turn = submit(c, base(pid), "next", session_id="s", prompt="Next question")
        finish(c, base(pid), next_turn)
        result = trace.handle(f"show {pid} s {next_turn}")
        assert (
            "completed" in result
            and "Private question" not in result
            and "Next question" not in result
        )


def test_revoke_while_rendering_drops_previously_authorized_body(tmp_path, monkeypatch):
    from study_route.tracing import console

    root = tmp_path / "workspace"
    pid, _, _ = setup_library(root)
    trace = TraceConsole(TraceStore(root))
    with chat_client(root, base(pid), script=ModelScript(search), local_trace=trace) as c:
        trace.handle(f"on {pid} s")
        tid = submit(c, base(pid), "find", session_id="s", prompt="Find quartzsignal")
        finish(c, base(pid), tid)
        command = f"show {pid} s {tid}"
        historical_detail(trace.runtime, trace.store, pid, "s", tid, "REV-TEXT")
        assert "REV-TEXT" in trace.handle(command)
        sanitize = console._safe
        revoked = []

        def revoke(rows):
            monkeypatch.setattr(console, "_safe", sanitize)
            content = sanitize(rows)
            if "REV-TEXT" in str(content):
                revoked.append(
                    put_selection(
                        c,
                        base(pid) + "/chat-library-selection/s",
                        json={"mode": "none", "library_ids": []},
                    ).status_code
                )
            return content

        monkeypatch.setattr(console, "_safe", revoke)
        result = trace.handle(command)
        assert revoked == [200]
        assert "REV-TEXT" not in result
        assert not trace.store._turns()


def test_detail_expires_while_rendering(tmp_path, monkeypatch):
    from study_route.runtime import effects

    root = tmp_path / "workspace"
    pid, _, _ = setup(root, None)
    now = 100
    trace = TraceConsole(TraceStore(root, lambda: now))
    with chat_client(root, base(pid), script=ModelScript(answer_plan), local_trace=trace) as c:
        trace.handle(f"on {pid} s")
        tid = submit(c, base(pid), "first", session_id="s", prompt="Private question")
        finish(c, base(pid), tid)
        command = f"show {pid} s {tid}"
        historical_detail(trace.runtime, trace.store, pid, "s", tid, "Private question")
        assert "Private question" in trace.handle(command)
        original = effects.receipts

        def slow_receipts(*args, **kwargs):
            nonlocal now
            now += 7 * 86400
            return original(*args, **kwargs)

        monkeypatch.setattr(effects, "receipts", slow_receipts)
        assert "Private question" not in trace.handle(command)


def test_existing_details_are_filtered_again_before_console_display():
    from study_route.tracing.console import _safe

    opaque = token_hex(9)
    legacy = {
        "usage": {"prompt_tokens": 7},
        "detail": {"arguments": [{"ＡＰＩ＿ＫＥＹ": opaque}], "text": "密码：" + opaque},
    }
    result = _safe(legacy)
    assert result["usage"]["prompt_tokens"] == 7
    assert opaque not in str(result)


def test_chinese_credentials_stay_out_of_trace_storage_and_show(tmp_path):
    root = tmp_path / "workspace"
    pid, _, _ = setup(root, None)
    trace = TraceConsole(TraceStore(root))
    before, now, reply = (token_hex(9) for _ in range(3))
    script = ModelScript(answer_plan, answer=lambda _: dict(text="令牌是" + reply, citations=[]))
    with chat_client(root, base(pid), script=script, local_trace=trace) as client:
        first = submit(client, base(pid), "prior", session_id="s", prompt="密钥为" + before)
        finish(client, base(pid), first)
        trace.handle(f"on {pid} s")
        tid = submit(client, base(pid), "current", session_id="s", prompt="密码：" + now)
        finish(client, base(pid), tid)
        assert before in str(script.packets[-1]["history"])
        assert reply in client.get(base(pid) + "/chats/s").raise_for_status().text
        rendered = trace.handle(f"show {pid} s {tid}")
        stored = trace.store.path.read_bytes()
        assert "completed" in rendered and b'"messages"' not in stored
        assert all(
            value not in rendered and value.encode() not in stored for value in (before, now, reply)
        )


@pytest.mark.parametrize("enabled", [False, True])
def test_unsafe_personal_store_does_not_break_chat(tmp_path, enabled, capsys):
    root = tmp_path / "workspace"
    pid, _, _ = setup(root, None)
    directory = Path.home() / ".local/state/study-route/traces"
    directory.mkdir(parents=True)
    directory.chmod(0o755)
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [], script, {"local": 0})
    with TestClient(
        app.create_app(
            runtime_v2=True, chat_gateway=gate, research_sources={}, trace_console=enabled
        ),
        base_url=BASE,
    ) as c:
        finish(c, base(pid), submit(c, base(pid), "first"))
    assert script.stages == ["decide"]
    assert not list(directory.rglob("*.sqlite3"))
    warning = capsys.readouterr().err
    assert ("追踪" in warning) is enabled
    assert str(tmp_path) not in warning and "ValueError" not in warning


@pytest.mark.parametrize("interactive", [True, False])
def test_cli_terminal_and_redirected_input(tmp_path, monkeypatch, request, interactive):
    import os
    import select
    from contextlib import ExitStack

    url, packets, _ = request.getfixturevalue("local_model")
    pid, _, _ = setup(tmp_path / "workspace", None)
    monkeypatch.setenv("STUDYROUTE_CHAT_MODEL_BASE_URL", url + "/v1")
    monkeypatch.setenv("STUDYROUTE_CHAT_MODEL", "fixture")
    monkeypatch.setenv("STUDYROUTE_CHAT_MODEL_API_KEY", "SECRET_CANARY")
    monkeypatch.setattr(
        sys, "argv", ["study-route", "--trace-console", "--chat-model-all-projects"]
    )

    with ExitStack() as stack:
        master, slave = os.openpty()
        stack.callback(os.close, master)
        output = stack.enter_context(os.fdopen(slave, "w"))
        if interactive:
            source = stack.enter_context(os.fdopen(os.dup(slave), "r"))
        else:
            source = stack.enter_context((tmp_path / "commands.txt").open("w+"))
            source.write(f"on {pid} s\n")
            source.seek(0)
        monkeypatch.setattr(sys, "stdin", source)
        monkeypatch.setattr(sys, "stdout", output)

        def expect(fragment):
            data = b""
            while fragment.encode() not in data:
                assert select.select([master], [], [], 5)[0]
                data += os.read(master, 65536)
            if fragment == "聊天交付":
                assert b"CONSOLE_MARKER" not in data
            assert b"SECRET_CANARY" not in data

        def inspect(application, **kwargs):
            with TestClient(application, base_url=BASE) as c:
                if interactive:
                    expect("on PROJECT")
                    os.write(master, f"on {pid} s\n".encode())
                    expect("已开启")
                tid = submit(c, base(pid), "cli", session_id="s", prompt="CONSOLE_MARKER")
                finish(c, base(pid), tid)
                if interactive:
                    os.write(master, f"show {pid} s {tid}\n".encode())
                    expect("聊天交付")
                assert "SECRET_CANARY" not in c.get(base(pid) + "/chats/s").raise_for_status().text

        monkeypatch.setattr(uvicorn, "run", inspect)
        app.main()
        assert (
            len(packets) == 1
            and packets[0]["tool_protocol"] == 4
            and packets[0]["prompt"] == "CONSOLE_MARKER"
        )
        db = next(Path.home().rglob("trace.sqlite3"))
        assert b"CONSOLE_MARKER" not in db.read_bytes()
        assert b"SECRET_CANARY" not in db.read_bytes()


def test_startup_and_hourly_cleanup_leave_business_history(tmp_path, monkeypatch):
    from threading import Event

    from study_route.tracing import console

    root = tmp_path / "workspace"
    pid, _, _ = setup(root, None)
    now = 1
    store = TraceStore(root, lambda: now)
    trace = TraceConsole(store)
    script = ModelScript(answer_plan)
    with chat_client(root, base(pid), script=script, local_trace=trace) as c:
        trace.handle(f"on {pid} s")
        tid = submit(c, base(pid), "current", session_id="s", prompt="Private question")
        finish(c, base(pid), tid)
        assert b"Private question" not in store.path.read_bytes()
        historical_detail(trace.runtime, store, pid, "s", tid, "Private question")
    assert b"Private question" in store.path.read_bytes()
    now += 7 * 86400
    tick, finished = Event(), Event()

    class Timer(Event):
        def wait(self, timeout=None):
            if timeout == 3600 and not tick.is_set():
                return not tick.wait(5)
            finished.set()
            return super().wait(5)

        def set(self):
            super().set()
            tick.set()

    monkeypatch.setattr(console, "Event", Timer)
    with chat_client(root, base(pid), script=script, local_trace=trace) as c:
        assert b"Private question" not in store.path.read_bytes()
        assert store._turns()
        now += 23 * 86400
        tick.set()
        assert finished.wait(5) and not store._turns()
        assert "Private question" in c.get(base(pid) + "/chats/s").raise_for_status().text
