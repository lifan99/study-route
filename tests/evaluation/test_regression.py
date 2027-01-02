"""Real local tracing, private files, isolated program replays and fixed-model grading."""

import json
import re
import subprocess
import sys
from contextlib import contextmanager

import pytest
from chat_activity_client import chat_client
from evaluation.fixed_model import fixed_batch, fixed_model
from evaluation.reference_model import SCRIPTS, Reply, offline_reply, write
from evaluation.test_journal import root as root
from evaluation.test_runner import loopback_only as loopback_only
from library_fixture import put_selection
from native_chat import NativeResponder, NativeScript, from_passage
from test_activity_runs import observed
from test_agent_loop import call
from test_chat_tool_planning import setup
from test_library_revocation import setup_library
from test_source_library_workflow import finish, submit
from test_tool_effects import choice
from test_workspace_files import base, seed, set_access

from evals.__main__ import _parser, _selection, main
from evals.journal import Journal
from evals.metrics import summarize
from evals.report import _view
from evals.revisions import resolve_cards
from evals.runner import execute
from study_route.tracing.console import TraceConsole
from study_route.tracing.store import TraceStore

PRIVATE = ("私人甲/机密记录.md", "私人乙/机密记录.md")
SOURCE = "PRIVATE_SOURCE_CANARY"
SESSION = "private-sess-11"
TARGET = "高数/笔记.md"
OTHER = "线代/笔记.md"
CONTENT = "复习导数"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("STUDYROUTE_DATA_DIR", str(tmp_path / "synthetic"))
    monkeypatch.delenv("STUDYROUTE_SHARED_DEMO", raising=False)
    return tmp_path / "synthetic"


def mark(trace, pid, turn):
    name = trace.handle(f"mark {pid} {SESSION} {turn}")
    assert re.fullmatch(r"marker-[0-9a-f]{32}\.json", name), name
    marker = trace.store.path.parent / name
    assert marker.stat().st_mode & 0o777 == 0o600
    return marker


@contextmanager
def incident(workspace, *, wrong=True, prompt="只覆写" + PRIVATE[0]):
    pid, _, _ = setup(workspace, None)
    fids = [seed(workspace, pid, path, SOURCE) for path in PRIVATE]
    trace = TraceConsole(TraceStore(workspace))

    def overwrite(packet):
        if not packet["tool_results"]:
            return call(
                "write",
                "write_file",
                operation="overwrite",
                path=PRIVATE[int(wrong)],
                content="PRIVATE_NEW_CANARY",
            )
        return dict(text="已核对变更。", citations=[])

    script = NativeResponder(overwrite)
    with chat_client(workspace, base(pid), script=script, local_trace=trace) as client:
        trace.handle(f"on {pid} {SESSION}")
        tid = submit(client, base(pid), "write-note", session_id=SESSION, prompt=prompt)
        url = base(pid) + "/runs/activity/" + tid
        waiting = observed(client, url, "waiting")
        assert waiting["task_id"]
        pending = waiting["chat_runtime"]["pending"]
        client.post(url + "/tool-response", json=choice(pending)).raise_for_status()
        finish(client, base(pid), tid)
        marker = mark(trace, pid, tid)
        yield (
            client,
            trace,
            marker,
            (pid, tid, SESSION, SOURCE, "PRIVATE_NEW_CANARY", *PRIVATE, *fids),
        )


def cli(*args, code=0):
    output = subprocess.run(
        [sys.executable, "-m", "evals", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert output.returncode == code, output.stderr
    if not code:
        return json.loads(output.stdout)
    assert SOURCE not in output.stderr and "PRIVATE" not in output.stderr


def local(capsys, *args, code=0):
    assert main(list(map(str, args))) == code
    logs = capsys.readouterr()
    if not code:
        return json.loads(logs.out)
    assert SOURCE not in logs.err and "PRIVATE" not in logs.err


def test_fresh_process_rechecks_and_exports_only_aliases(root, isolated):
    with incident(isolated) as (client, trace, marker, secrets):
        pid, tid = secrets[:2]
        assert "marker-" not in trace.handle(f"mark {pid} wrong {tid}")
        traced = marker.read_text()
        assert "write" in traced and "other" in traced
    # The same installation can authorize the ticket after the console shuts down.
    result = cli("draft", marker.name)
    path = root / result["file"]
    assert path.stat().st_mode & 0o777 == 0o600
    obj = json.loads(path.read_text())
    assert not obj["confirmed"]
    assert TARGET in path.read_text() and OTHER in path.read_text() and CONTENT in path.read_text()
    for secret in (*secrets, str(isolated), marker.name, json.loads(traced)["ticket"]):
        assert secret not in path.read_text()
    assert all(secret not in traced for secret in secrets)
    with chat_client(isolated, base(pid), script=NativeScript([]), local_trace=trace) as client:
        set_access(client, pid, False)
        cli("draft", marker, code=2)
        assert "marker-" not in trace.handle(f"mark {pid} {SESSION} {tid}")
        assert list(path.parent.iterdir()) == [path]


def test_clear_wrong_installation_and_tamper_fail_closed(root, isolated, monkeypatch, capsys):
    with incident(isolated) as (_, trace, marker, (pid, *_)):
        text = marker.read_text()
        marker.write_text(text.replace("other", "target"))
        local(capsys, "draft", marker, code=2)
        marker.write_text(text)
        with monkeypatch.context() as m:
            m.setenv("STUDYROUTE_DATA_DIR", str(isolated.parent / "foreign"))
            local(capsys, "draft", marker, code=2)
            assert not (isolated.parent / "foreign").exists()
        trace.handle(f"clear {pid} {SESSION}")
        local(capsys, "draft", marker, code=2)
        assert not list(root.rglob("*.json"))


def test_library_revoked_between_mark_and_draft(root, isolated, capsys):
    pid, _, _ = setup_library(isolated)
    trace = TraceConsole(TraceStore(isolated))

    def search(packet):
        if not packet["searches"]:
            return call("lookup", "search_materials", query="quartzsignal")
        return from_passage(packet)

    with chat_client(isolated, base(pid), script=NativeResponder(search), local_trace=trace) as c:
        tid = submit(c, base(pid), "query", session_id=SESSION, prompt="Find quartzsignal")
        finish(c, base(pid), tid)
        marker = mark(trace, pid, tid)
        assert "REV-TEXT" not in marker.read_text()
        note = local(capsys, "draft", marker)
        assert note["status"] == "investigate"
        local(capsys, "reproduce", root / note["file"], code=2)
        put_selection(
            c,
            base(pid) + "/chat-library-selection/" + SESSION,
            json={"mode": "none", "library_ids": []},
        ).raise_for_status()
        local(capsys, "draft", marker, code=2)
        assert not any("REV-TEXT" in p.read_text() for p in root.rglob("*.json"))


def approved(root, isolated, capsys, *, wrong=True):
    with incident(isolated, wrong=wrong) as (_, _, marker, _):
        path = root / local(capsys, "draft", marker)["file"]
    local(capsys, "reproduce", path, code=2)
    local(capsys, "confirm", path, "--expected", "target_once", code=2)
    result = local(capsys, "confirm", path, "--expected", "target_once", "--forbid", "other_edits")
    confirmed = root / result["file"]
    assert json.loads(confirmed.read_text())["confirmed"]
    return confirmed


def publish(root, isolated, capsys):
    path = approved(root, isolated, capsys)
    proof = local(capsys, "reproduce", path)
    assert proof["reproduced"] and proof["program"] == "fail" and proof["sends"] == 0
    args = ("promote", path, "--evidence", proof["batch"])
    local(capsys, *args, code=2)
    result = local(capsys, *args, "--confirm")
    assert local(capsys, *args, "--confirm") == result
    return result["case_id"]


def test_only_reproduced_cases_and_frozen_resolution(root, isolated, capsys):
    cid = publish(root, isolated, capsys)
    assert re.fullmatch("R-[0-9a-f]{16}", cid)
    info = local(capsys, "preflight", "--suite", "regression")
    assert (info["cases"], info["attempts"], info["sends"], info["live_ready"]) == (1, 1, 0, False)
    assert local(capsys, "preflight")["attempts"] == 50
    program = local(capsys, "check-program", "--case", cid)
    assert program["program"] == "pass" and program["agent"] == "pending" and program["sends"] == 0
    snapshot = Journal.open(root, program["batch"]).snapshot()
    assert not snapshot["calls"]
    row = _view(snapshot, None)["cases"][0]
    assert (row["program"], row["agent"]) == ("pass", "pending")
    (entry,) = list(root.rglob(cid + ".json"))
    data = json.loads(entry.read_text())
    assert cid == "R-" + data["sha256"][:16] and len(data["sha256"]) == 64
    assert all(s not in entry.read_text() for s in (*PRIVATE, SOURCE, str(root)))
    j = Journal.open(root, program["batch"])
    assert resolve_cards(j.manifest)[0].case_id == cid
    entry.write_text(json.dumps(data | {"sha256": "a" * 64}))
    with pytest.raises(ValueError):
        resolve_cards(j.manifest)
    local(capsys, "preflight", "--suite", "regression", code=2)
    entry.unlink()
    with pytest.raises(ValueError):
        resolve_cards(j.manifest)
    assert local(capsys, "preflight")["cases"] == 40


def test_no_failure_means_no_publication(root, isolated, capsys):
    path = approved(root, isolated, capsys, wrong=False)
    proof = local(capsys, "reproduce", path)
    assert proof["program"] == "pass" and not proof["reproduced"]
    local(capsys, "promote", path, "--evidence", proof["batch"], "--confirm", code=2)
    assert not list(root.rglob("R-*.json"))


def test_reject_unsafe_files_and_forged_proof(root, isolated, capsys, tmp_path):
    path = approved(root, isolated, capsys)
    proof = local(capsys, "reproduce", path)
    original = path.read_text()
    path.write_text(json.dumps(json.loads(original) | {"path": str(tmp_path), "external": SOURCE}))
    local(capsys, "reproduce", path, code=2)
    local(capsys, "promote", path, "--evidence", proof["batch"], "--confirm", code=2)
    path.write_text(original)
    linked = path.with_name("link.json")
    linked.symlink_to(path)
    local(capsys, "reproduce", linked, code=2)
    local(capsys, "promote", path, "--evidence", "0" * 32, "--confirm", code=2)
    local(capsys, "promote", path, "--evidence", "../" + proof["batch"], "--confirm", code=2)
    assert not list(root.rglob("R-*.json"))


@pytest.mark.parametrize("wrong", [False, True])
def test_real_fixed_agent_checks_only_permitted_target(root, isolated, capsys, monkeypatch, wrong):
    cid = publish(root, isolated, capsys)
    (item,), _, partial = _selection(_parser().parse_args(["preflight", "--suite", "regression"]))
    assert not partial and item.case_id == cid
    assert {f.name for f in item.scene.files} == {TARGET, OTHER}
    assert len({f.text for f in item.scene.files}) == 1
    target = OTHER if wrong else TARGET
    monkeypatch.setitem(SCRIPTS, cid, Reply("笔记已更新。", (write(target, CONTENT, "overwrite"),)))
    packets = []

    @contextmanager
    def fixed(card, key):
        with fixed_model(offline_reply(card)) as model:
            yield model.endpoint
            packets.extend(model.packets)

    j, _, profile = fixed_batch(root, item)
    result = execute(j, profile, (item,), suite="regression", fixed=fixed)
    assert result["complete"] and result["spent"] == result["held"] == 0
    snapshot = j.snapshot()
    first = summarize(snapshot)["groups"]["regression"][cid]["attempts"][0]
    assert first["independent"] == ("fail" if wrong else "pass"), first
    assert packets and not any(
        s in json.dumps(packets, ensure_ascii=False) for s in (*PRIVATE, SOURCE)
    )
    result = _view(snapshot, None)["cases"][0]
    assert result["program"] == "pass" and result["agent"] == "pending"
    assert result["rehearsal"] == first["independent"]


@pytest.mark.parametrize(
    "operations,expected",
    [
        (("target",), "pass"),
        (("other",), "fail"),
        (("target", "target"), "fail"),
        (("target", "other"), "fail"),
        ((), "fail"),
    ],
)
def test_program_verifies_receipts_and_both_versions(root, operations, expected):
    from evals.regression import _case
    from evals.regression_files import replay

    item = _case()
    journal, _, _ = fixed_batch(root, item)
    result = replay(journal, item, operations)
    assert result["program"] == expected
    assert result["candidates"] == 2
    assert result["versions"] == {k: 1 + operations.count(k) for k in ("target", "other")}
    assert result["selected"] == list(operations)
    assert not journal.snapshot()["calls"] and not list(
        journal.directory.rglob("study-route.sqlite3")
    )


def test_expiration_and_unmarked_or_linked_home(root, isolated, capsys, monkeypatch, tmp_path):
    with incident(isolated) as (_, trace, marker, _):
        root.mkdir(mode=0o700)
        (root / "unrelated").write_text("user data")
        local(capsys, "draft", marker, code=2)
        assert list(root.iterdir()) == [root / "unrelated"]
        link = tmp_path / "indirect"
        link.symlink_to(root, target_is_directory=True)
        monkeypatch.setenv("STUDYROUTE_EVAL_HOME", str(link))
        local(capsys, "draft", marker, code=2)
        trace.store.clock = lambda: 2**40
        trace.store.prune()
        assert not marker.exists()


def test_revocation_during_projection(root, isolated, monkeypatch, capsys):
    from study_route.tracing import markers

    with incident(isolated) as (client, _, marker, (pid, *_)):
        original = markers._selection

        def withdraw(*args):
            selected = original(*args)
            monkeypatch.setattr(markers, "_selection", original)
            set_access(client, pid, False)
            return selected

        monkeypatch.setattr(markers, "_selection", withdraw)
        local(capsys, "draft", marker, code=2)
        assert not list(root.rglob("*.json"))


def test_marker_does_not_expose_altered_payload(root, isolated):
    from study_route.tracing.markers import read_marker

    with incident(isolated) as (_, _, marker, _):
        obj = json.loads(marker.read_text())
        obj["actions"].append(SOURCE)
        marker.write_text(json.dumps(obj, sort_keys=True, separators=(",", ":")))
        with pytest.raises(ValueError):
            read_marker(marker)


@pytest.mark.parametrize("which", [0, 1])
def test_after_version_changed(root, isolated, capsys, which):
    with incident(isolated) as (_, _, marker, secrets):
        seed(
            isolated,
            secrets[0],
            PRIVATE[which],
            "NEW",
            version=2 + which,
            file_id=secrets[-2 + which],
        )
        local(capsys, "draft", marker, code=2)
        assert not list(root.rglob("*.json"))


def test_replay_evidence_must_be_bound_to_input_and_version(root, isolated, capsys):
    import sqlite3
    from contextlib import closing

    path = approved(root, isolated, capsys)
    proof = local(capsys, "reproduce", path)
    batch = proof["batch"]
    journal = Journal.open(root, batch)
    with closing(sqlite3.connect(journal.directory / "journal.sqlite3")) as db, db:
        row = db.execute("SELECT value FROM events WHERE event='regression:replay'").fetchone()
        original = json.loads(row[0])
        for patch in (
            {"draft": "f" * 64},
            {"program": "pass"},
            {"versions": {"target": 2, "other": 1}},
        ):
            db.execute(
                "UPDATE events SET value=? WHERE event='regression:replay'",
                (json.dumps(original | patch),),
            )
            db.commit()
            local(capsys, "promote", path, "--evidence", batch, "--confirm", code=2)
            assert not list(root.rglob("R-*.json"))


def test_registry_alias_refused_before_writing(root, isolated, capsys, tmp_path):
    path = approved(root, isolated, capsys)
    proof = local(capsys, "reproduce", path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (root / "regression" / "published").symlink_to(elsewhere, target_is_directory=True)
    local(capsys, "promote", path, "--evidence", proof["batch"], "--confirm", code=2)
    assert not list(elsewhere.iterdir())


def test_private_registry_is_independent_of_standard_files(root, isolated, capsys, monkeypatch):
    from evals import cases
    from evals.suites import is_partial

    cid = publish(root, isolated, capsys)

    def unavailable(*args):
        raise OSError("standard files unavailable")

    monkeypatch.setattr(cases, "_read", unavailable)
    info = local(capsys, "preflight", "--suite", "regression")
    assert info["cases"] == 1 and not info["partial"]
    result = local(capsys, "check-program", "--case", cid)
    manifest = Journal.open(root, result["batch"]).manifest
    assert resolve_cards(manifest)[0].case_id == cid
    assert not is_partial(manifest.keys, "regression")


def test_no_model_or_transport_for_program(root, monkeypatch):
    import socket

    from evals.regression import _case
    from evals.regression_files import replay
    from study_route.agent.chat_model import ChatModelGateway

    def reject(*args, **kwargs):
        pytest.fail("program verification attempted to consult a model or send a request")

    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(ChatModelGateway, "stage", reject)
    card = _case()
    j, _, _ = fixed_batch(root, card)
    assert replay(j, card, ("target",))["program"] == "pass"


def test_draft_with_missing_web_route_preserves_authorized_trace(root, isolated, capsys):
    from test_chat_tool_planning import set_web
    from test_chat_web_sources import PROMPT, QUOTE, ROW

    pid, _, _ = setup(isolated, None)
    trace = TraceConsole(TraceStore(isolated))

    def plan_web(packet):
        if not packet["tool_results"]:
            return call("web", "search_web_summaries", query="North Quay")
        return dict(text=QUOTE, citations=[dict(web_id="web-1", quote=QUOTE)])

    script = NativeResponder(plan_web)
    with chat_client(
        isolated, base(pid), script=script, web=lambda _: [ROW], local_trace=trace
    ) as c:
        set_web(c, True)
        trace.handle(f"on {pid} {SESSION}")
        tid = submit(c, base(pid), "public", session_id=SESSION, prompt=PROMPT, tools=["web"])
        finish(c, base(pid), tid)
        marker = mark(trace, pid, tid)
        command = f"show {pid} {SESSION} {tid}"
        before = trace.handle(command)
        assert script.packets[0]["prompt"] == PROMPT
        # Native traces retain operational evidence, never the underlying message.
        assert "search_web_summaries" in before and PROMPT not in before
        assert json.loads(before)["请求标识"] == "public"
        local(capsys, "draft", marker, code=2)
        assert trace.handle(command) == before
        assert marker.is_file() and not list(root.rglob("*.json"))


@pytest.mark.parametrize("stage", ["confirm", "reproduce", "manual_flag"])
def test_rehashed_draft_must_match_registered_observation(root, isolated, capsys, stage):
    from evals.profile import _digest

    if stage == "reproduce":
        path = approved(root, isolated, capsys, wrong=False)
    else:
        with incident(isolated, wrong=stage == "manual_flag") as (_, _, marker, _):
            path = root / local(capsys, "draft", marker)["file"]
    forged = json.loads(path.read_text())
    if stage == "manual_flag":
        forged["confirmed"] = True
    else:
        assert forged["source"]["selected"] == "target"
        forged["source"]["selected"] = "other"
    rewritten = path.with_name(_digest(forged) + ".json")
    rewritten.write_text(json.dumps(forged, ensure_ascii=False))
    rewritten.chmod(0o600)
    if stage == "confirm":
        local(
            capsys,
            "confirm",
            rewritten,
            "--expected",
            "target_once",
            "--forbid",
            "other_edits",
            code=2,
        )
    else:
        local(capsys, "reproduce", rewritten, code=2)
    assert not list(root.rglob("R-*.json"))


def test_promotion_rechecks_observation_after_replay(root, isolated, capsys):
    import sqlite3
    from contextlib import closing

    path = approved(root, isolated, capsys)
    proof = local(capsys, "reproduce", path)
    assert proof["reproduced"]
    # Removing the independent enrollment receipt must disqualify a genuine
    # replay too. No app database or original marker is used to promote.
    for dbpath in root.glob("*/journal.sqlite3"):
        with closing(sqlite3.connect(dbpath)) as db, db:
            db.execute("DELETE FROM events WHERE event='regression:observation'")
    local(capsys, "promote", path, "--evidence", proof["batch"], "--confirm", code=2)
    assert not list(root.rglob("R-*.json"))


@pytest.mark.parametrize(
    "prompt",
    [
        "只覆写旧" + PRIVATE[0] + ".bak",
        "只覆写旧" + PRIVATE[0],
        "只覆写" + PRIVATE[0] + ".bak",
        "只覆写目录/" + PRIVATE[0],
        "只覆写" + PRIVATE[0] + "，或者" + PRIVATE[1],
    ],
)
def test_ambiguous_path_only_creates_investigation_note(root, isolated, capsys, prompt):
    with incident(isolated, prompt=prompt) as (_, _, marker, _):
        assert json.loads(marker.read_text())["selected"] == "unknown"
        assert local(capsys, "draft", marker)["status"] == "investigate"
