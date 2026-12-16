"""Opt-in, one-way replay of sealed synthetic observations into a disposable local Lite."""

import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from dataclasses import asdict
from http.client import HTTPConnection
from pathlib import Path
from threading import Timer
from types import SimpleNamespace

from .cases import CASE_IDS, Key, Obj, _dump
from .evidence import _sha, verified_observation
from .export import checked, matching_cards, project_attempt, write_private
from .journal import Journal
from .policy import grant_for
from .profile import Manifest, require_current
from .review import _attempts, _sealed_facts, verdicts
from .runner import unresolved

_HOST = "127.0.0.1"
_TOTAL_SECONDS = 30
_STAGES = {"plan": "规划", "answer": "回答", "verify": "核验"}
_ACTIONS = {"use_tool": "调用工具", "answer": "回答", "ask_user": "追问", "update_plan": "更新计划"}
# Exact reviewed fixture replies only. Never forward a model's free text.
_ANSWERS = {"B01": {f"折返测验的签到码是 {code}。": code for code in ("MICA730", "MICA999")}}


def _input(card, sent, obs):
    """Use the card for text and require both sealed provenance and a dispatch match."""
    passages = {
        (w.id, w.digest, w.page, w.version, match)
        for w in obs.evidence
        if w.kind == "passage"
        for match in w.matches
    }
    quotes = []
    for stage in card.rubric.stages:
        for ev in stage.evidence:
            if ev.source != "page" or ev.ref not in obs.refs:
                continue
            match = _sha(ev.quote)
            for w in sent.get("evidence", ()):
                if (
                    (w["ref"], w["revision"], w["page"]) == (ev.ref, ev.revision, ev.page)
                    and w["kind"] == "passage"
                    and match in w["matches"]
                    and (
                        (w["id"], w["digest"], w["page"], w["version"], match) in passages
                        or (w["id"], w["digest"], None, None, match) in passages
                        and w.get("complete") is True
                    )
                ):
                    quotes.append(f"第 {ev.page} 页 · {ev.quote}")
                    break
    return "命中片段：" + ("、".join(dict.fromkeys(quotes)) or "未知")


def _calls(snapshot, key, manifest, card, events, facts, grant):
    context = SimpleNamespace(manifest=manifest)
    remaining = {
        cid
        for cid, row in snapshot["calls"].items()
        if row["key"] == asdict(key) and row["role"] == "primary"
    }
    for fact in facts:
        replies = {row["call_id"]: row for row in fact["responses"]}
        for sent in fact["sent"]:
            cid = sent["call_id"]
            reply = replies[cid]
            call = snapshot["calls"][cid]
            obs = verified_observation(context, cid, call, events)
            if (
                cid not in remaining
                or obs is None
                or not obs.fixed
                or call["state"] != "complete"
                or call["conflicts"]
                or sent["fixed"] is not True
                or reply["fixed"] is not True
                or obs.request_id != fact["request_id"]
                or not obs.call_key
                or obs.call_key["turn_id"] != fact["run_id"]
                or obs.call_key["step"] != obs.step_id
                or obs.call_key != sent.get("call_key")
                or obs.call_key != reply.get("call_key")
                or obs.fingerprint != sent["fingerprint"]
                or obs.refs != tuple(sent["refs"])
                or not grant.refs.issuperset(obs.refs)
                or any(
                    getattr(obs, k) != reply[k]
                    for k in ("stage", "answer", "action", "status", "elapsed_ms")
                )
                or obs.answer_digest != reply.get("answer_digest")
                or obs.stage not in _STAGES
                or obs.elapsed_ms is None
            ):
                raise ValueError("unverified fixed call")
            remaining.remove(cid)
            stage = "answer" if obs.action == "answer" else obs.stage
            if stage == "answer":
                text = fact["delivery"].get("answer")
                output = (
                    _ANSWERS.get(card.case_id, {}).get(text, "未展示")
                    if text and _sha(text) == obs.answer_digest
                    else "未展示"
                )
            else:
                output = _ACTIONS.get(obs.action, "已返回" if obs.status == "ok" else "未知")
            yield _STAGES[stage], obs.elapsed_ms, _input(card, sent, obs), output
    if remaining:
        raise ValueError("incomplete primary evidence")


def _approved(snapshot, key):
    manifest = Manifest.model_validate_json(_dump(snapshot["manifest"]))
    require_current(manifest)
    attempts = dict(_attempts(snapshot))
    if (
        manifest.live
        or manifest.profile.mode != "offline"
        or key.role != "primary"
        or key not in manifest.keys
        or any(pin.case_id not in CASE_IDS for pin in manifest.cards)
        or snapshot["spent"]
        or snapshot["held"]
        or unresolved(snapshot)
        or "batch:sample" not in attempts[manifest.keys[0]]
        or any("verdict:original" not in attempts[k] for k in manifest.keys)
        or any(
            v.get("fixed") is not True
            for events in attempts.values()
            for name, v in events.items()
            if name.startswith("observation:") and name.endswith((":dispatch", ":result"))
        )
    ):
        raise ValueError("not a completed synthetic batch")
    cards = matching_cards(snapshot)
    card = cards[key.case_id]
    if card.scene.entry != "chat":
        raise ValueError("only standard chat attempts are eligible")
    if len(cards) != len(manifest.cards) or card.revision != key.revision:
        raise ValueError("unknown revision")
    events = attempts[key]
    if events["attempt:complete"]["digest"] != events["grading:seal"]["facts_digest"]:
        raise ValueError("incomplete attempt")
    grant = grant_for(card, manifest.profile, "export", "review")
    project_attempt(snapshot, key, card, events, manifest.profile, grant=grant)
    facts = _sealed_facts(events, verdicts(snapshot)[key])
    rows = list(_calls(snapshot, key, manifest, card, events, facts, grant))
    if not rows or type(events["timing:task"]["elapsed_ms"]) is not int:
        raise ValueError("no observations")
    checked(_dump(rows), events, card)
    return rows, events["timing:task"]["elapsed_ms"]


def as_otlp(snapshot: Obj, key: Key) -> bytes:
    """No journal fields beyond approved labels, evidence and durations enter OTLP."""
    try:
        rows, total = _approved(snapshot, key)
    except (KeyError, TypeError, AttributeError, ValueError, IndexError):
        raise ValueError("replay unavailable") from None
    trace = secrets.token_hex(16)
    cursor = time.time_ns() - total * 1_000_000

    def span(name, duration, **fields):
        return dict(
            traceId=trace,
            spanId=secrets.token_hex(8),
            name=name,
            kind=1,
            startTimeUnixNano=str(cursor),
            endTimeUnixNano=str(cursor + duration * 1_000_000),
            attributes=[
                dict(key="langfuse.observation." + k, value=dict(stringValue=v))
                for k, v in fields.items()
            ],
        )

    root = span(
        f"{key.case_id} · 固定模型回放 · 第 {key.ordinal} 次",
        total,
        type="span",
        input="按调用顺序重建时间位置，耗时来自原记录。",
    )
    spans = [root]
    for name, duration, text, output in rows:
        child = span(name, duration, type="generation", input=text, output=output)
        spans.append(child | dict(parentSpanId=root["spanId"]))
        cursor += duration * 1_000_000
    return _dump(dict(resourceSpans=[dict(scopeSpans=[dict(spans=spans)])])).encode()


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _owned_port(process, deadline, peer=0):
    """WSL/Linux. Verify the child's socket inode, including the exact accepted connection."""
    remote = f"0100007F:{peer:04X}" if peer else "00000000:0000"
    state = "01" if peer else "0A"
    while process.poll() is None:
        _remaining(deadline)
        owned = set()
        for fd in Path(f"/proc/{process.pid}/fd").iterdir():
            try:
                owned.add(os.readlink(fd))
            except FileNotFoundError:
                continue
        for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
            row = line.split()
            if (
                row[1].startswith("0100007F:")
                and row[2:4] == [remote, state]
                and f"socket:[{row[9]}]" in owned
            ):
                return int(row[1].split(":")[1], 16)
        time.sleep(0.02)
    raise ValueError("no private receiver")


def _post(process, body, deadline, check_current):
    port = _owned_port(process, deadline)
    limit = min(deadline, time.monotonic() + 5)
    # HTTPConnection never follows redirects, reads proxy settings or retries a request.
    with closing(HTTPConnection(_HOST, port, timeout=_remaining(limit))) as conn:
        conn.connect()
        if _owned_port(process, limit, conn.sock.getsockname()[1]) != port:
            raise ValueError("unverified peer")
        # Bound the connected service even during authorization checks or trickling replies.
        watchdog = Timer(_remaining(limit), process.kill)
        watchdog.start()
        try:
            check_current(limit)
            conn.sock.settimeout(_remaining(limit))
            conn.request(
                "POST", "/api/public/otel/v1/traces", body, {"Content-Type": "application/json"}
            )
            with conn.getresponse() as response:
                if response.status != 200 or json.loads(response.read(4096)) != {}:
                    raise ValueError("replay rejected")
            _remaining(limit)
        finally:
            watchdog.cancel()
            watchdog.join()


def _check_receipt(path, body):
    # Lite has no authentication. Stop serving before checking for other local writers.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        receipts = db.execute("SELECT body,pushed_at FROM otlp_requests LIMIT 2").fetchall()
        if receipts != [(body, None)]:
            raise ValueError("unexpected Lite data")


def _offline_viewer(html):
    # The pinned viewer includes an optional cloud migration dialog, even in snapshots.
    html = re.sub(r'<dialog id="move".*?</dialog>', "", html, flags=re.S)
    html = "\n".join(
        line
        for line in html.split("\n")
        if not line.strip().startswith(('<button id="move-open"', '$("#move'))
    )
    if (
        "<head>" not in html
        or "window.__LITE_DATA__ = {" not in html
        or "https://" in html
        or "langfuse-lite push" in html
    ):
        raise ValueError("invalid offline viewer")
    return html.replace(
        "<head>",
        '<head><meta http-equiv="Content-Security-Policy" content="'
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'"
        '">',
        1,
    )


def _export(body, work, binary, deadline, check_current):
    opts = dict(
        cwd=work,
        env={"HOME": str(work), "DO_NOT_TRACK": "1", "TELEMETRY_ENABLED": "false"},
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        umask=0o077,
    )
    version = subprocess.check_output([binary, "--version"], timeout=_remaining(deadline), **opts)
    if version.strip() != b"0.1.2":
        raise ValueError("unsupported Lite version")
    db = ["--db", "lite.db"]
    args = [binary, "serve", "--host", _HOST, "--port", "0", *db]
    with subprocess.Popen(args, stdout=subprocess.DEVNULL, **opts) as process:
        try:
            _post(process, body, deadline, check_current)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=max(0, min(1, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    process.kill()
    _check_receipt(work / "lite.db", body)
    out = work / "view.html"
    subprocess.run(
        [binary, "export", *db, "--out", out],
        check=True,
        timeout=_remaining(deadline),
        stdout=subprocess.DEVNULL,
        **opts,
    )
    return _offline_viewer(out.read_text(encoding="utf-8"))


def replay(batch: str, key: Key, out: Path) -> Path:
    """Publish one new local artifact, only after the receiver and its database are gone."""
    deadline = time.monotonic() + _TOTAL_SECONDS
    journal = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]), batch)
    if (
        out.parent != journal.directory
        or out.suffix != ".html"
        or out.exists()
        or out.is_symlink()
        or os.getenv("STUDYROUTE_DISABLE_REPLAY") == "1"
    ):
        raise ValueError("invalid replay destination or disabled")
    snap = journal.snapshot(deadline=deadline)
    body = as_otlp(snap, key)
    binary = shutil.which("langfuse-lite")
    if not binary or not Path(binary).is_absolute():
        raise ValueError("missing Lite")

    def check_current(limit):
        if journal.snapshot(deadline=limit) != snap:
            raise ValueError("authorization changed")

    with tempfile.TemporaryDirectory(prefix="sr-replay-") as directory:
        html = _export(body, Path(directory), binary, deadline, check_current)
    check_current(deadline)
    _remaining(deadline)
    return write_private(out, html)
