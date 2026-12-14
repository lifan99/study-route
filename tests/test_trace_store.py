"""A disposable chat server, fixed HTTP model and private trace directory."""

import base64
import hashlib
import json
from contextlib import closing
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace

import pytest
from test_chat_tool_planning import ModelScript, counting_gateway, loopback
from test_library_revocation import search, setup_library
from test_source_library_workflow import finish, submit
from test_workspace_files import file_script, seed

from study_route.activities.trace_view import prune_invalid, read_turn, sink_for_turn
from study_route.db import connect
from study_route.materials.editions import put
from study_route.runtime.service import TurnService
from study_route.source_library import selection
from study_route.tracing.calls import CallKey
from study_route.tracing.redact import project_call
from study_route.tracing.store import TraceStore

SECRET = "SECRET_CANARY"


def historical_detail(runtime, store, pid, sid, tid, marker):
    """Inject a sanitized prior-format record into only the disposable trace DB.

    A new native call is always category-only, even with tracing enabled. An
    already saved detail still has to pass the normal proof and expiry checks.
    """
    from study_route.activities.trace_view import _checked, _proof

    with closing(runtime.open_db()) as db:
        row, _, inputs, _, lineage = _checked(db, runtime, pid, sid, tid)
    with store._db() as events:
        assert (
            events.execute(
                "SELECT count(*) FROM events WHERE turn=? AND detail IS NOT NULL", (tid,)
            ).fetchone()[0]
            == 0
        )
        for step in inputs:
            for state, data in [
                ("attempted", {"request": {"messages": [{"role": "user", "content": marker}]}}),
                ("response", {"response": {"text": marker}}),
            ]:
                assert (
                    events.execute(
                        "UPDATE events SET detail=?,proof=? WHERE turn=? AND step=? AND state=?",
                        (
                            json.dumps(data, ensure_ascii=False),
                            _proof(row, inputs, step, lineage),
                            tid,
                            step,
                            state,
                        ),
                    ).rowcount
                    == 1
                )


@pytest.fixture
def saved(tmp_path, monkeypatch, request):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    root = tmp_path / "workspace"
    pid, lid, doc = setup_library(root)
    state = SimpleNamespace(root=root, pid=pid, lid=lid, doc=doc, now=10, enabled=True)
    store = state.store = TraceStore(root, lambda: state.now)
    original = TurnService._gateway
    script = ModelScript(search)
    mode = getattr(request, "param", "detail")
    if mode == "files":
        state.fid = seed(root, pid)
        script = file_script(state.fid)
    active = {}

    def inject(service, claim):
        execution = original(service, claim)
        state.runtime = service
        with closing(service.open_db()) as db:
            rid = db.execute(
                "SELECT request_id FROM activity_runs WHERE id=?", (claim.turn_id,)
            ).fetchone()[0]
        sink = sink_for_turn(
            service,
            store,
            pid,
            "session",
            rid,
            detail=(lambda: state.enabled) if mode != "summary" else None,
        )
        active[rid] = execution.trace_sink = sink
        return execution

    monkeypatch.setattr(TurnService, "_gateway", inject)
    base = f"/api/projects/{pid}"
    with loopback(root, counting_gateway(pid, [], script, {"local": 0})) as client:
        if mode == "history":
            state.previous = submit(
                client, base, "prior", session_id="session", prompt="prior-marker"
            )
            finish(client, base, state.previous)
        tid = state.tid = submit(
            client,
            base,
            "current",
            session_id="session",
            prompt=f"Find quartzsignal. Bearer {SECRET}",
        )
        finish(client, base, tid)
        assert (
            client.get(base + "/chats/session")
            .raise_for_status()
            .json()["messages"][-1]["retrieval"]["status"]
            == "recorded"
        )
    state.sink = active["current"]
    marker = {"history": "prior-marker", "files": "第二段"}.get(mode, "REV-TEXT")
    assert marker.encode() not in store.path.read_bytes()
    if mode != "summary":
        historical_detail(state.runtime, store, pid, "session", tid, marker)
    with closing(connect(root)) as db:
        state.db = db
        state.view = lambda: read_turn(db, state.runtime, state.store, pid, "session", tid)
        yield state


def test_retention_before_pruning_and_restart(saved):
    s = saved
    before = list(s.db.iterdump())
    s.store = TraceStore(s.root, lambda: s.now)
    s.now += 604799
    view = s.view()
    assert view["schema"] == 1 and view["status"] == "recorded"
    assert view["delivery"]["phase"] == "completed" and view["steps"]
    hit = next(e for e in view["events"] if e["summary"].get("passages"))
    assert hit["summary"]["passages"][0]["material_id"] == s.doc.material_id
    assert "REV-TEXT" in str(hit["detail"]["request"]["messages"])
    assert any("REV-TEXT" in str(e.get("detail", {}).get("response")) for e in view["events"])
    assert SECRET not in str(view) and SECRET.encode() not in s.store.path.read_bytes()
    s.now += 1
    assert s.view()["events"] and "REV-TEXT" not in str(s.view())
    assert all("detail" not in e for e in s.view()["events"])
    assert s.store.prune() > 0 and b"REV-TEXT" not in s.store.path.read_bytes()
    s.now += 22 * 86400 + 86399
    assert s.view()["events"]
    s.now += 1
    assert s.view()["events"] == []
    assert s.store.prune() > 0 and s.store.prune() == 0
    assert list(s.db.iterdump()) == before


@pytest.mark.parametrize("saved", ["summary"], indirect=True)
def test_summary_never_persists_bodies(saved):
    events = saved.view()["events"]
    assert any(e["summary"].get("tools") for e in events)
    assert any(e["summary"].get("usage") for e in events)
    assert all("detail" not in e for e in events)
    for marker in [b"REV-TEXT", b"private33.txt", SECRET.encode()]:
        assert marker not in saved.store.path.read_bytes()


@pytest.mark.parametrize(
    "change", ["replace", "revoke", "delete_session", "missing_input", "tamper_passage"]
)
def test_invalidated_even_for_uncited_dependencies(saved, change):
    s = saved
    assert "REV-TEXT" in str(s.view())
    with s.db:
        match change:
            case "replace":
                put(s.db, s.root, s.lid, "private33.txt", b"OTHER")
            case "revoke":
                selection.set_selection(s.db, s.pid, "session", "none", [])
            case "delete_session":
                s.db.execute("DELETE FROM session_libraries WHERE project_id=?", (s.pid,))
            case "missing_input":
                s.db.execute("DELETE FROM chat_model_inputs WHERE turn_id=?", (s.tid,))
            case "tamper_passage":
                s.db.execute(
                    """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,'$[0].summary','other')
                                WHERE turn_id=? AND step GLOB 'search.*'""",
                    (s.tid,),
                )
    assert "REV-TEXT" not in str(s.view()) and s.view()["events"] == []
    assert b"REV-TEXT" not in s.store.path.read_bytes()


@pytest.mark.parametrize("saved", ["history"], indirect=True)
def test_prior_hidden_after_request_even_if_current_turn_still_exists(saved):
    s = saved
    assert "prior-marker" in str(s.view())
    with s.db:
        s.db.execute("UPDATE runtime_chat_context SET epoch=epoch+1 WHERE turn_id=?", (s.previous,))
    assert "prior-marker" not in str(s.view()) and not s.view()["events"]
    assert prune_invalid(s.db, s.runtime, s.store) > 0
    assert b"prior-marker" not in s.store.path.read_bytes()


def test_wrong_identity_does_not_clear_valid_turn_and_clear_fences_late_events(saved):
    s = saved
    for project, session in [("wrong", "session"), (s.pid, "wrong")]:
        assert read_turn(s.db, s.runtime, s.store, project, session, s.tid)["events"] == []
    assert "REV-TEXT" in str(s.view())
    assert s.store.clear(s.pid, "other") == 0
    assert s.store.clear(s.pid, "session") > 0
    s.sink.record(CallKey(s.tid, "answer", 1, 1), "prepared", {})
    assert s.view()["events"] == []


def test_duplicate_conflict_and_state_only_errors(saved):
    s = saved
    event = next(e for e in s.view()["events"] if e["state"] == "prepared")
    key = CallKey(s.tid, event["step"], event["generation"], event["attempt"])
    count = len(s.view()["events"])
    s.sink.record(key, "prepared", {})
    assert len(s.view()["events"]) == count
    s.sink.record(key, "prepared", {"elapsed_ms": 42})
    assert any(e["state"] == "unknown" for e in s.view()["events"])
    s.sink.record(key, "invalid", {"response": {"text": SECRET}, "error": SECRET})
    assert SECRET.encode() not in s.store.path.read_bytes()


def test_redaction_nested_secret_binary_and_provider_fields():
    raw = SECRET.encode()
    packet = {
        "prompt": "safe",
        "history": [{"reply": "authorization: Bearer " + SECRET}],
        "passages": [],
        "tool_results": [{"data": {"password": SECRET, "text": "api_key=" + SECRET}}],
    }
    data = {
        "request": {
            "headers": {"X": SECRET},
            "messages": [
                {"role": "system", "content": "instructions"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": json.dumps(packet)},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64," + base64.b64encode(raw).decode()
                            },
                        },
                    ],
                },
            ],
        },
        "response": {
            "reasoning_content": SECRET,
            "arguments": {"nested": {"access_token": SECRET}, "query": "safe"},
        },
        "usage": {"total_tokens": 12, "extra": SECRET},
        "error": SECRET,
    }
    projected = project_call(data, detail=True)
    assert SECRET not in str(projected)
    assert "safe" in str(projected) and "instructions" in str(projected)
    assert hashlib.sha256(raw).hexdigest() in str(projected)
    assert base64.b64encode(raw).decode() not in str(projected)
    assert project_call(data, detail=False) == {"usage": {"total_tokens": 12}}


def test_path_private_and_isolated(tmp_path, monkeypatch):
    eval_home = tmp_path / "eval-home"
    eval_home.mkdir()
    monkeypatch.setenv("STUDYROUTE_EVAL_HOME", str(eval_home))
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    root = tmp_path / "business"
    store = TraceStore(root)
    assert store.path.parent.parent == Path.home() / ".local/state/study-route/traces"
    assert store.path != TraceStore(tmp_path / "other").path
    assert S_IMODE(store.path.stat().st_mode) == 0o600
    assert S_IMODE(store.path.parent.stat().st_mode) == 0o700
    for parent in (root, root / "backups", eval_home):
        with pytest.raises((ValueError, OSError)):
            TraceStore(root, state_home=parent)
    link = tmp_path / "redirect"
    link.symlink_to(home, target_is_directory=True)
    with pytest.raises((ValueError, OSError)):
        TraceStore(root, state_home=link)
    store.path.rename(tmp_path / "moved")
    store.path.symlink_to(tmp_path / "moved")
    with pytest.raises((ValueError, OSError)):
        store.prune()


@pytest.mark.parametrize("saved", ["files"], indirect=True)
def test_workspace_file_replacement_revokes_original_body(saved):
    s = saved
    assert "第二段" in str(s.view()["events"])
    seed(s.root, s.pid, version=2, file_id=s.fid, text="replacement")
    assert not s.view()["events"]
    assert "第二段".encode() not in s.store.path.read_bytes()


@pytest.mark.parametrize("saved", ["history"], indirect=True)
def test_missing_earlier_step_dependencies_cannot_restore_history(saved):
    s = saved
    assert "prior-marker" in str(s.view())
    with s.db:
        assert (
            s.db.execute(
                """UPDATE chat_model_inputs SET refs='[]' WHERE turn_id=? AND
                      step=(SELECT step FROM chat_model_inputs WHERE turn_id=? ORDER BY rowid LIMIT 1)""",
                (s.previous, s.previous),
            ).rowcount
            == 1
        )
    assert not s.view()["events"]


def test_opaque_credentials_in_nested_fields_and_private_reasoning():
    token = "opaque123"
    result = project_call(
        {
            "response": {
                "arguments": {
                    "message": "Authorization: Basic " + token,
                    "nested": {"apiKey": token, "auth_token": token, "reasoning": token},
                    "content": "<think>" + token + "</think>",
                },
                "text": "https://anon:" + token + "@example.com",
                "thought": token,
            }
        },
        detail=True,
    )
    assert token not in str(result)


def test_nested_structured_credentials_and_thoughts_are_never_retained():
    opaque = {
        "access_key": "elm142",
        "accessKeyId": "elm143",
        "thought": "elm144",
        "thoughts": ["elm145"],
        "chain-of-thought": "elm146",
        "privateKey": "elm147",
        "bearer": "elm148",
        "credentials": ["elm149"],
        "auth": "elm150",
        "api_key": "elm151",
        "signing-key": "elm152",
        "internal_reasoning": "elm153",
        "ＡＰＩ＿ＫＥＹ": "elm154",
    }
    tool = {"data": {"hits": [opaque | {"title": "visible"}]}}
    packet = {"prompt": "query", "tool_results": [tool]}
    result = project_call(
        {
            "request": {
                "messages": [
                    {"role": "system", "content": "rules"},
                    {"role": "user", "content": json.dumps(packet)},
                ]
            },
            "response": {"arguments": {"items": [opaque | {"query": "visible"}]}},
        },
        detail=True,
    )
    assert result["response"]["arguments"]["items"] == [{"query": "visible"}]
    results = result["request"]["messages"][1]["content"]["tool_results"]
    assert results == [{"data": {"hits": [{"title": "visible"}]}}]


@pytest.mark.parametrize("saved", ["summary", "detail"], indirect=True)
@pytest.mark.parametrize("remove", ["slot", "ref"])
def test_lost_tool_receipt_hides_summary_even_without_snapshot(saved, remove):
    s = saved
    s.now += 7 * 86400
    s.store.prune()
    events = s.view()["events"]
    assert all("detail" not in event for event in events)
    step = next(event["step"] for event in events if event["summary"].get("passages"))
    refs = json.loads(
        s.db.execute(
            "SELECT refs FROM chat_model_inputs WHERE turn_id=? AND step=?", (s.tid, step)
        ).fetchone()[0]
    )
    # Opaque refs stay out of native tool projections. Tamper the actual
    # slot or passage dependency in the model's durable window instead.
    prefix = "slot:search." if remove == "slot" else "passage:"
    refs.remove(next(ref for ref in refs if ref.startswith(prefix)))
    with s.db:
        s.db.execute(
            "UPDATE chat_model_inputs SET refs=? WHERE turn_id=? AND step=?",
            (json.dumps(refs), s.tid, step),
        )
    assert not s.view()["events"]


def test_chinese_credentials_in_nested_trace_text():
    projected = project_call(
        {
            "response": {
                "arguments": {"notes": ["令牌是elm142", "密钥为elm143", "密码：elm144", "原文Ａ"]}
            }
        },
        detail=True,
    )
    assert projected["response"]["arguments"]["notes"] == ["[redacted]"] * 3 + ["原文Ａ"]
