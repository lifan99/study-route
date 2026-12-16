"""Exercise sealed B01 batches, the explicit CLI and its raw loopback boundary."""

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Timer

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model
from evaluation.reference_model import offline_reply

from evals.__main__ import main
from evals.cases import load_bank
from evals.profile import _digest
from evals.review import verdicts
from evals.runner import execute


def sample(root, *, wrong):
    """Create one real offline attempt, including normal grading and diagnostics."""
    card = next(c for c in load_bank(Path("evals/bank")) if c.case_id == "B01")
    j, (key,), profile = fixed_batch(root, card)

    @contextmanager
    def fixed(item, slot):
        normal = offline_reply(item)

        def reply(packet):
            result = normal(packet)
            if wrong and slot == key and packet.get("stage") == "decide" and "text" in result:
                result["text"] = result["text"].replace("MICA730", "MICA999")
            return result

        with fixed_model(reply) as model:
            yield model.endpoint

    assert execute(j, profile, (card,), suite="quick", fixed=fixed)["complete"]
    assert verdicts(j.snapshot())[key].independent == ("fail" if wrong else "pass")
    return j


@pytest.fixture(scope="module")
def batches(tmp_path_factory):
    root = tmp_path_factory.mktemp("replay")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("STUDYROUTE_EVAL_HOME", str(root))
        yield tuple(sample(root, wrong=wrong) for wrong in (False, True))


def _events(snap):
    return {e["event"]: e["value"] for e in snap["attempts"][0]["events"]}


def _answer(events, suffix):
    return next(
        v for k, v in events.items() if k.endswith(":" + suffix) and v.get("step_id") == "plan.2"
    )


def _spans(raw):
    return json.loads(raw)["resourceSpans"][0]["scopeSpans"][0]["spans"]


def _fields(span):
    return {a["key"]: a["value"]["stringValue"] for a in span["attributes"]}


def test_primary_only_with_recorded_durations_and_real_difference(batches):
    from evals.replay import as_otlp

    for journal, expected in zip(batches, ("MICA730", "MICA999"), strict=True):
        snap = journal.snapshot()
        events = _events(snap)
        raw = as_otlp(snap, journal.manifest.keys[0])
        root, *children = _spans(raw)
        assert [s["name"] for s in children] == ["规划", "规划", "回答", "核验"]
        assert all(
            s["parentSpanId"] == root["spanId"] and s["traceId"] == root["traceId"]
            for s in children
        )
        answer = children[2]
        attrs = _fields(answer)
        assert "MICA730" in attrs["langfuse.observation.input"]
        assert expected in attrs["langfuse.observation.output"]
        assert "回放" in root["name"]
        assert (
            int(answer["endTimeUnixNano"]) - int(answer["startTimeUnixNano"])
            == _answer(events, "result")["elapsed_ms"] * 1_000_000
        )
        assert journal.batch.encode() not in raw
        assert b"fixed.invalid" not in raw


def test_missing_window_never_filled_from_expected_answer(batches):
    from evals.replay import as_otlp

    j = batches[0]
    snap = j.snapshot()
    events = _events(snap)
    for phase in ("dispatch", "result"):
        _answer(events, phase)["evidence"] = []
    raw = as_otlp(snap, j.manifest.keys[0])
    assert "未知" in _fields(_spans(raw)[3])["langfuse.observation.input"]


@pytest.mark.parametrize(
    "kind",
    [
        "live",
        "legacy",
        "unknown_revision",
        "unsealed",
        "revoked",
        "pending",
        "unfinished",
        "foreign_call",
        "not_fixed",
        "unpaired",
        "wrong_call",
        "unsealed_output",
    ],
)
def test_reject_before_lite(batches, kind, monkeypatch, tmp_path, capsys):
    from evals import replay

    j = batches[0]
    snap = j.snapshot()
    events = _events(snap)
    manifest = snap["manifest"]
    result = _answer(events, "result")
    match kind:
        case "live":
            manifest["live"] = True
            manifest["profile"]["mode"] = "live"
        case "legacy":
            manifest["protocol"] = 3
            manifest.pop("native_revision")
        case "unknown_revision":
            manifest["cards"][0]["card"] = "0" * 64
        case "unsealed":
            events["grading:seal"]["facts_digest"] = "0" * 64
        case "revoked":
            profile = manifest["profile"]
            profile["grants"] = [g for g in profile["grants"] if g["role"] != "export"]
        case "pending":
            snap["pending"] = [result["call_id"]]
        case "unfinished":
            snap["attempts"][0]["events"] = [
                e for e in snap["attempts"][0]["events"] if e["event"] != "batch:sample"
            ]
        case "foreign_call":
            snap["calls"][result["call_id"]]["key"]["ordinal"] = 2
        case "not_fixed":
            result["fixed"] = False
        case "unpaired":
            snap["attempts"][0]["events"] = [
                e for e in snap["attempts"][0]["events"] if e["value"] != result
            ]
        case "wrong_call":
            result["call_id"] = "0" * 64
        case "unsealed_output":
            result["answer"] = "折返测验的签到码是 MICA999。"
    manifest["fingerprint"] = _digest({k: v for k, v in manifest.items() if k != "fingerprint"})
    monkeypatch.setattr(type(j), "snapshot", lambda self, **kwargs: snap)
    monkeypatch.setattr(replay.subprocess, "Popen", lambda *a, **kw: pytest.fail("started Lite"))
    with pytest.raises(ValueError):
        replay.as_otlp(snap, j.manifest.keys[0])
    assert main(["replay", j.batch, "--case", "B01"]) == 2
    assert "不可用" in capsys.readouterr().err


# Separate process so ownership checks, proxy isolation and redirects are exercised.
_FAKE = """
import json, os, sys, time
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
root = Path(__file__).parent
mode = (root / "mode").read_text()
if sys.argv[1] == "--version":
    print("0.1.2")
    sys.exit()
assert sys.argv[1] == "serve" and sys.argv[sys.argv.index("--host")+1] == "127.0.0.1"
(root / "started").write_text(json.dumps([str(Path.cwd()), dict(os.environ), os.getpid()]))
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["content-length"]))
        with (root / "paths").open("a") as log:
            print(self.path, file=log)
        (root / "raw").write_bytes(raw)
        if mode == "timeout":
            time.sleep(15)
        self.send_response(307 if mode == "redirect" else 200)
        self.send_header("Location", "/redirected")
        self.end_headers()
        if mode == "trickle":
            for _ in range(10):
                self.wfile.write(b" ")
                time.sleep(1)
        self.wfile.write(b"not JSON")
    do_GET = do_POST
with HTTPServer(("127.0.0.1", int(sys.argv[sys.argv.index("--port")+1])), Handler) as server:
    print("langfuse-lite 0.1.2 listening on http://127.0.0.1:" + str(server.server_port), flush=True)
    server.serve_forever()
"""


@pytest.mark.parametrize(
    "kind", ["missing", "disabled", "redirect", "invalid", "timeout", "late_change", "trickle"]
)
def test_disposable_process_and_raw_request(batches, tmp_path, monkeypatch, capsys, kind):
    j = batches[0]
    snap = j.snapshot()
    before = j.snapshot()
    events = _events(snap)
    marker = "SECRET_CANARY"
    for phase in ("dispatch", "result"):
        _answer(events, phase)["evidence"][0]["excerpt"] = marker
    events["attempt:intent"]["token"] = marker

    def current(self, **kwargs):
        if kind == "late_change" and (tmp_path / "started").exists():
            return snap | {"paused": True}
        return snap

    monkeypatch.setattr(type(j), "snapshot", current)
    started = time.monotonic()
    binary = tmp_path / "langfuse-lite"
    if kind != "missing":
        binary.write_text("#!" + sys.executable + "\n" + _FAKE)
        binary.chmod(0o700)
    (tmp_path / "mode").write_text(kind)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HTTPS_PROXY", "https://example.invalid")
    monkeypatch.setenv("API_KEY", marker)
    monkeypatch.setenv("STUDYROUTE_DISABLE_REPLAY", "1" if kind == "disabled" else "0")
    assert main(["replay", j.batch, "--case", "B01", "--ordinal", "1"]) == 2
    assert "不可用" in capsys.readouterr().err
    assert not list(j.directory.glob("replay-*.html"))
    if kind == "trickle":
        assert time.monotonic() - started < 9
    monkeypatch.undo()
    assert j.snapshot() == before
    if kind in ("missing", "disabled"):
        assert not (tmp_path / "started").exists()
        return
    cwd, env, pid = json.loads((tmp_path / "started").read_text())
    assert not Path(cwd).exists() and not Path(f"/proc/{pid}").exists()
    assert env["HOME"] == cwd and env["TELEMETRY_ENABLED"] == "false" and env["DO_NOT_TRACK"] == "1"
    assert "API_KEY" not in env and "HTTPS_PROXY" not in env
    if kind == "late_change":
        assert not (tmp_path / "paths").exists()
        return
    assert (tmp_path / "paths").read_text().splitlines() == ["/api/public/otel/v1/traces"]
    raw = (tmp_path / "raw").read_bytes()
    assert b"MICA730" in raw and marker.encode() not in raw


def test_no_overwrite_or_external_destination(batches, tmp_path):
    from evals.replay import replay

    j = batches[0]
    existing = j.directory / "keep.html"
    existing.write_text("original")
    for dest in (existing, tmp_path / "leak.html", j.directory / "leak.txt"):
        with pytest.raises(ValueError):
            replay(j.batch, j.manifest.keys[0], dest)
    assert existing.read_text() == "original"
    assert main(["replay", "https://example.invalid", "--case", "B01"]) == 2
    assert main(["replay", str(j.directory), "--case", "B01"]) == 2


def test_refuse_second_otlp_writer(tmp_path):

    from evals import replay

    db = tmp_path / "lite.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
          CREATE TABLE otlp_requests(body BLOB, pushed_at TEXT);
          INSERT INTO otlp_requests(body) VALUES(x'AA'), (x'BB');
        """)
    with pytest.raises(ValueError):
        replay._check_receipt(db, b"\xaa")


def test_another_listener_cannot_receive_data(tmp_path):
    import socket

    from evals import replay

    with socket.socket() as unrelated:
        unrelated.bind(("127.0.0.1", 0))
        unrelated.listen()
        unrelated.settimeout(0.1)
        with subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(.3)"], cwd=tmp_path
        ) as child:
            with pytest.raises((ValueError, TimeoutError)):
                replay._post(child, b"SECRET_CANARY", time.monotonic() + 2, lambda limit: None)
        with pytest.raises(TimeoutError):
            unrelated.accept()


def test_unknown_answer_is_not_forwarded_even_if_sealed(batches):
    from evals.replay import as_otlp

    j = batches[0]
    snap = j.snapshot()
    events = _events(snap)
    answer = "MICA730 SECRET_CANARY"
    result = _answer(events, "result")
    result["answer"] = answer
    fact = events["facts:" + events["verdict:original"]["evidence_ids"][0]]
    next(r for r in fact["responses"] if r["call_id"] == result["call_id"])["answer"] = answer
    fact["delivery"]["answer"] = answer
    events["grading:seal"]["facts_digest"] = events["attempt:complete"]["digest"] = _digest([fact])
    raw = as_otlp(snap, j.manifest.keys[0])
    assert b"SECRET_CANARY" not in raw
    assert "未展示" == _fields(_spans(raw)[3])["langfuse.observation.output"]


@pytest.mark.parametrize("cid", ["W01", "W02"])
def test_exclude_specialized_workflows_before_projection(tmp_path, monkeypatch, cid):
    from evals import replay

    card = next(c for c in load_bank(Path("evals/bank")) if c.case_id == cid)
    root = tmp_path / "batches"
    monkeypatch.setenv("STUDYROUTE_EVAL_HOME", str(root))
    j, (key,), profile = fixed_batch(root, card)

    @contextmanager
    def fixed(item, slot):
        with fixed_model(offline_reply(item)) as model:
            yield model.endpoint

    assert execute(j, profile, (card,), suite="workflow", fixed=fixed)["complete"]
    monkeypatch.setattr(
        replay, "project_attempt", lambda *a, **kw: pytest.fail("projected workflow")
    )
    with pytest.raises(ValueError):
        replay.as_otlp(j.snapshot(), key)


@pytest.mark.parametrize("stage", ["connected", "publish"])
def test_locked_journal_near_deadline(batches, tmp_path, monkeypatch, stage):
    from evals import replay

    j = batches[0]
    binary = tmp_path / "langfuse-lite"
    binary.write_text("#!" + sys.executable + "\n" + _FAKE)
    binary.chmod(0o700)
    (tmp_path / "mode").write_text("locked")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("STUDYROUTE_DISABLE_REPLAY", "0")
    monkeypatch.setattr(replay, "_TOTAL_SECONDS", 1.5)
    original = replay._export

    with closing(sqlite3.connect(j.directory / "journal.sqlite3", check_same_thread=False)) as db:
        # Hold an actual SQLite exclusive lock beyond the remaining budget.
        release = Timer(3.5, db.rollback)

        def blocked(*args):
            db.execute("BEGIN EXCLUSIVE")
            release.start()
            return original(*args) if stage == "connected" else "<html></html>"

        monkeypatch.setattr(replay, "_export", blocked)
        start = time.monotonic()
        try:
            assert main(["replay", j.batch, "--case", "B01"]) == 2
            assert time.monotonic() - start < 2.8
            assert not (tmp_path / "paths").exists() and not list(j.directory.glob("replay-*.html"))
            if stage == "connected":
                _, _, pid = json.loads((tmp_path / "started").read_text())
                assert not Path(f"/proc/{pid}").exists()
        finally:
            release.cancel()
            if release.ident:
                release.join()


def test_watchdog_runs_while_accounting_is_slow(tmp_path):
    from evals import replay

    (tmp_path / "mode").write_text("slow")
    server = tmp_path / "langfuse-lite"
    server.write_text("#!" + sys.executable + "\n" + _FAKE)
    server.chmod(0o700)
    with subprocess.Popen(
        [server, "serve", "--host", "127.0.0.1", "--port", "0"], cwd=tmp_path
    ) as proc:
        try:
            deadline = time.monotonic() + 1.2

            def slow(*args):
                time.sleep(1.7)
                assert proc.poll() is not None

            with pytest.raises(TimeoutError):
                replay._post(proc, b"never send", deadline, slow)
            assert not (tmp_path / "paths").exists()
        finally:
            proc.kill()
