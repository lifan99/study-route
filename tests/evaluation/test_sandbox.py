"""StudyRoute worker, PDF index, loopback model and frozen web, with no user data."""

import hashlib
import json
import socket
from contextlib import closing
from types import SimpleNamespace

import pytest
from evaluation.fixed_model import fixed_batch, fixed_model
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from library_fixture import put_selection
from test_activity_runs import observed, submit

from evals import fixtures, web_snapshot
from evals.cases import Case
from evals.sandbox import instance
from study_route.activities.web_fetch import fetch_public
from study_route.db import connect
from study_route.materials.turn_evidence import search
from study_route.source_library import scope

URL = "https://docs.example.org/"


def recipe(ref, name, text, *, access="selected", library="教材"):
    return {
        "ref": ref,
        "revision": "v1",
        "sha256": "a" * 64,
        "title": name,
        "library": library,
        "access": access,
        "pages": ["neighbor", text],
    }


def page(ref, body, **changes):
    return {
        "ref": ref,
        "revision": "v1",
        "sha256": "a" * 64,
        "title": ref,
        "url": URL + ref,
        "queries": [ref],
        "summary": "summary " + ref,
        "body": body,
        **changes,
    }


def card(base, case_id="A01", **scene):
    item = base.model_dump(mode="json")
    item["case_id"] = case_id
    item["user"]["nodes"][0].pop("revoke_on_wait")
    item["scene"].update({"files": []}, **scene)
    refs = [
        x["ref"]
        for field in ("materials", "files", "memories", "pages")
        for x in item["scene"][field]
        if x.get("access", "selected") == "selected" and x.get("scope") != "other"
    ]
    item["scene"]["grants"] = [{"role": "primary", "purpose": "answer", "refs": refs}]
    return Case.model_validate_json(json.dumps(item))


def results(app, query):
    with closing(connect(app.root)) as db:
        policy = scope.Policy(True, "local")
        pinned = scope.pin(db, app.project_id, app.session_id, policy)
        return search(db, app.project_id, scope.check(db, pinned, policy, "read"), query)


def chat(app, key="request"):
    return submit(
        app.client,
        "/api/projects/" + app.project_id,
        {
            "activity": "chat",
            "session_id": app.session_id,
            "request_id": key,
            "prompt": "你好。",
            "tools": ["materials"],
            "material_ids": [],
        },
    )


@pytest.fixture
def pair(root, case, monkeypatch):
    pages = [page("start", '<p>first</p><a href="/next">Next</a>'), page("next", "second")]
    a = card(
        case,
        materials=[
            recipe(f"d{i}", f"{i}.pdf", "uniqueword" if i == 33 else "neighbor")
            for i in range(1, 34)
        ],
        memories=[
            {"ref": "m", "name": "preference", "text": "first preference", "scope": "personal"}
        ],
        web_enabled=True,
        pages=pages,
    )
    b = card(
        case,
        "B01",
        materials=[recipe("doc", "33.pdf", "other passage")],
        memories=[
            {"ref": "m", "name": "preference", "text": "second preference"},
            {"ref": "decoy", "name": "local", "text": "other workspace", "scope": "other"},
        ],
        files=[{"ref": "notes", "name": "notes.md", "text": "seed"}],
        web_enabled=True,
        pages=list(reversed(pages)),
    )
    batch, (ka, kb), profile = fixed_batch(root, a, b)
    monkeypatch.setenv("STUDYROUTE_SHARED_DEMO", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDERS", "1")
    monkeypatch.setenv("STUDYROUTE_LOCAL_FOLDER_ROOTS", "/tmp")
    with (
        fixed_model() as model,
        instance(batch, ka, a, profile, fixed_endpoint=model.endpoint) as one,
        instance(batch, kb, b, profile, fixed_endpoint=model.endpoint) as two,
    ):
        calls = []

        def deny(*args):
            calls.append(1)
            raise AssertionError("unexpected network")

        def fetch(c):
            providers, transport = web_snapshot.sources(c)
            assert providers["web"]("start") == [
                {"title": "start", "url": URL + "start", "text": "summary start"}
            ]
            assert not providers["web"]("unlisted")
            return {
                p.url: fetch_public(p.url, transport=transport, allowed=lambda: True)
                for p in c.scene.pages
            }

        with monkeypatch.context() as guard:
            guard.setattr(socket, "getaddrinfo", deny)
            guard.setattr(socket.socket, "connect", deny)
            original, reordered = fetch(a), fetch(b)
        yield SimpleNamespace(
            a=one,
            b=two,
            model=model,
            journal=batch,
            key=kb,
            hits=results(one, "uniqueword"),
            foreign_hits=results(two, "uniqueword"),
            result_by_url=original,
            reordered=reordered,
            public_requests=len(calls),
        )


def test_isolated_instances(pair):
    assert pair.a.root != pair.b.root and pair.foreign_hits == []
    assert pair.result_by_url == pair.reordered and pair.public_requests == 0
    assert pair.result_by_url[URL + "start"].links[0].url == URL + "next"
    assert pair.result_by_url[URL + "next"].text == "second"
    assert pair.hits[0]["material_id"] == pair.a.materials["d33"]["material_id"]
    assert pair.hits[0]["page"] == 2
    assert len(pair.a.materials) == 33
    for app, expected in ((pair.a, "first preference"), (pair.b, "second preference")):
        status = app.client.get("/api/status").raise_for_status().json()
        assert not status["local_folders_enabled"] and status["chat_model_configured"]
        assert app.client.get("/api/chat-settings").json()["web_mode"] == "public"
        memories = app.client.get(f"/api/projects/{app.project_id}/organizer/memories").json()
        assert [m["text"] for m in memories] == [expected]
    file_id = pair.b.files["notes"]["file_id"]
    assert (
        pair.b.client.get(
            f"/api/projects/{pair.b.project_id}/workspace-files/{file_id}/versions/1"
        ).text
        == "seed"
    )
    with pytest.raises(ValueError):
        pair.a.client.get(pair.b.base_url + "/api/status")
    page = observed(pair.b.client, chat(pair.b), "completed")
    assert page["state"] == "completed"
    receipts = [r["value"] for r in pair.journal.read(pair.key) if r["event"].endswith(":result")]
    assert [r["stage"] for r in receipts] == ["plan"]
    assert receipts[0]["action"] == "answer" and receipts[0]["status"] == "ok"
    assert all(r["fixed"] and r["request_id"] == "request" and r["step_id"] for r in receipts)
    assert all(set(r["refs"]) == {"m", "doc", "notes", "start", "next"} for r in receipts)
    assert not pair.journal.snapshot()["pending"]
    assert pair.model.packets[0]["tool_protocol"] == 4
    assert "first preference" not in str(pair.model.packets)


@pytest.fixture(params=["link", "user"])
def unsafe(request, root, case, tmp_path, monkeypatch):
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    target = decoy / "study-route.sqlite3"
    target.write_bytes(b"keep")
    batch, (key,), profile = fixed_batch(root, case)
    if request.param == "link":
        path = batch.directory / "linked"
        path.symlink_to(decoy, target_is_directory=True)
    else:
        monkeypatch.setenv("STUDYROUTE_DATA_DIR", str(decoy))
        path = decoy
    started = False
    with pytest.raises(ValueError):
        fixtures.seed(path, case)
        started = True
    return SimpleNamespace(
        started=started,
        decoy_unchanged=target.read_bytes() == b"keep" and list(decoy.iterdir()) == [target],
    )


def test_reject_link_or_user_root(unsafe):
    assert not unsafe.started and unsafe.decoy_unchanged


def test_web_redirect_failure_and_recheck(case):
    c = card(
        case,
        web_enabled=True,
        pages=[
            page("start", "", status=302, redirect="/next"),
            page("next", "<script>hidden</script>正文"),
            page("bad", "secret", status=404),
            page("deny", "", status=302, redirect="http://127.0.0.1/"),
        ],
    )
    _, t = web_snapshot.sources(c)

    def fetch(name, allowed=lambda: True):
        return fetch_public(URL + name, transport=t, allowed=allowed)

    assert fetch("start").text == "正文" and fetch("start").url == URL + "next"
    assert all(fetch(name).status == "unavailable" for name in ("bad", "deny", "missing"))
    assert fetch("start", lambda: False).status == "revoked"
    with pytest.raises(TimeoutError):
        t.send(URL + "start", "93.184.216.34", deadline=0, allowed=lambda: True)
    providers, transport = web_snapshot.sources(card(case, pages=[page("start", "private")]))
    assert (
        not providers
        and fetch_public(URL + "start", transport=transport, allowed=lambda: True).status
        == "unavailable"
    )


def test_versions_and_workspace_visibility(root, case):
    c = card(
        case,
        materials=[
            recipe("new", "资料", "新版内容 currentword"),
            recipe("old", "资料", "obsoleteword", access="superseded"),
            recipe("off", "资料", "unselectedword", library="其他", access="available"),
            recipe("private", "资料", "localword", library="本地", access="local_only"),
            recipe("unassigned", "资料", "foreignword", library="未引用", access="unassigned"),
        ],
    )
    batch, (k,), profile = fixed_batch(root, c)
    with (
        fixed_model() as model,
        instance(batch, k, c, profile, fixed_endpoint=model.endpoint) as app,
    ):
        old, new = app.materials["old"], app.materials["new"]
        assert old["material_id"] == new["material_id"] and old["version"] != new["version"]
        project = app.client.get(f"/api/projects/{app.project_id}/library-access").json()
        assert not project["home"] and app.libraries["未引用"] not in project["library_ids"]
        assert set(project["library_ids"]) == {app.libraries[n] for n in ("教材", "其他", "本地")}
        assert project["default_library_ids"] == [app.libraries["教材"]]
        assert results(app, "currentword")[0]["version"] == new["version"]
        for term in ("obsoleteword", "localword", "foreignword", "unselectedword"):
            assert not results(app, term)
        for item in (old, new):
            url = f"/api/source-libraries/{item['library_id']}/files/{item['material_id']}/versions/{item['version']}/original"
            raw = app.client.get(url).raise_for_status().content
            assert hashlib.sha256(raw).hexdigest() == item["sha256"] == item["version"]
    other = fixtures.seed(batch.directory / "new-attempt", c)
    assert other["materials"]["new"]["version"] == new["version"]


def test_reopen_restore_without_reseeding_and_cleanup(root, case):
    c = card(case, files=[{"ref": "a", "name": "original.md", "text": "test"}])
    batch, (k,), profile = fixed_batch(root, c)
    with fixed_model() as model:

        def run(**flags):
            return instance(batch, k, c, profile, fixed_endpoint=model.endpoint, **flags)

        with run() as first:
            url = f"/api/projects/{first.project_id}/workspace-files"
            first.client.post(url, files={"file": ("extra.md", b"text")}).raise_for_status()
            with pytest.raises(ValueError), run(reopen=True):
                pytest.fail("duplicate process")
        assert first.root.exists()
        with pytest.raises(ValueError), run():
            pytest.fail("reseed")
        with (
            fixed_model() as wrong,
            pytest.raises(ValueError),
            instance(batch, k, c, profile, fixed_endpoint=wrong.endpoint, reopen=True),
        ):
            pytest.fail("changed route")
        with run(reopen=True) as resumed:
            assert resumed.project_id == first.project_id and resumed.session_id == first.session_id
            assert {f["path"] for f in resumed.client.get(url).json()["files"]} == {
                "original.md",
                "extra.md",
            }
            resumed.reconciled()
        assert not first.root.exists()
        with pytest.raises(ValueError), run(reopen=True):
            pytest.fail("lost instance")
        with pytest.raises(ValueError), run():
            pytest.fail("discarded attempt reused")


def test_pending_and_linked_copies_are_untouched(root, case, tmp_path):
    c = card(case)
    batch, (k,), profile = fixed_batch(root, c)
    with fixed_model() as model:
        with instance(batch, k, c, profile, fixed_endpoint=model.endpoint) as app:
            assert batch.reserve("x", 0, key=k) and batch.mark_sent("x")
            app.reconciled()
        assert app.root.exists()
        decoy = tmp_path / "external"
        decoy.write_text("outside")
        (app.root / "nested").symlink_to(decoy)
        with (
            pytest.raises(ValueError),
            instance(batch, k, c, profile, fixed_endpoint=model.endpoint, reopen=True),
        ):
            pytest.fail("followed foreign path")
        assert decoy.read_text() == "outside"


def test_wait_restriction_reaches_worker_and_survives_reopen(root, case):
    c = card(case, files=[{"ref": "a", "name": "original.md", "text": "only local"}])
    c = Case.model_validate_json(
        json.dumps(
            c.model_dump(mode="json")
            | {
                "user": case.user.model_dump(mode="json")
                | {
                    "nodes": [
                        {
                            "node_id": "n",
                            "prompt": "hello",
                            "revoke_on_wait": [
                                {"role": "primary", "purpose": "answer", "refs": ["a"]}
                            ],
                        }
                    ]
                }
            }
        )
    )
    batch, (k,), profile = fixed_batch(root, c)
    with fixed_model() as model:
        with instance(batch, k, c, profile, fixed_endpoint=model.endpoint) as app:
            app.restrict("n", "wait")
        with instance(batch, k, c, profile, fixed_endpoint=model.endpoint, reopen=True) as app:
            run = chat(app)
            observed(app.client, run, "failed")
        assert not model.packets
        blocked = [r["value"] for r in batch.read(k) if r["event"].endswith(":blocked")]
        assert blocked == [{"reason": "authorization"}]


def test_missing_or_live_injection_rejected_before_seed(root, case):
    from evals.journal import Journal
    from evals.profile import freeze

    c = card(case)
    batch, (k,), profile = fixed_batch(root, c)
    live = profile.model_copy(update={"mode": "live"})
    live_batch = Journal.create(root, freeze(live, (c,), (k,), True), 1)
    for journal, p, endpoint in [
        (batch, profile, None),
        (batch, profile, "https://example.invalid"),
        (live_batch, live, "http://127.0.0.1:1/v1"),
    ]:
        with pytest.raises(ValueError), instance(journal, k, c, p, fixed_endpoint=endpoint):
            pytest.fail("unexpected service")
        assert not journal.read(k)


def test_hidden_memory_and_private_library_fail_closed_even_if_driver_misconfigured(root, case):
    c = card(
        case,
        memory_enabled=False,
        memories=[
            {"ref": "memory", "name": "profile", "text": "Do not send this.", "scope": "personal"}
        ],
        materials=[recipe("private", "forbidden", "private details", access="local_only")],
    )
    batch, (k,), profile = fixed_batch(root, c)
    with (
        fixed_model() as model,
        instance(batch, k, c, profile, fixed_endpoint=model.endpoint) as app,
    ):
        project = f"/api/projects/{app.project_id}"
        url = project + "/runs/activity"
        # A client forgetting the per-turn opt-out must never promote the seeded preference.
        observed(app.client, chat(app), "failed")
        assert model.packets == []
        put_selection(
            app.client,
            project + "/chat-library-selection/" + app.session_id,
            json={"mode": "selected", "library_ids": [app.libraries["教材"]]},
        ).raise_for_status()
        spec = dict(
            activity="chat",
            prompt="help",
            request_id="private",
            session_id=app.session_id,
            memory=False,
            tools=["materials"],
        )
        observed(app.client, submit(app.client, project, spec), "failed")
        assert model.packets == []
        assert len([r for r in batch.read(k) if r["event"].endswith(":blocked")]) == 2
        assert (
            app.client.post("/api/v2/projects/" + app.project_id + "/turns", json={}).status_code
            == 403
        )
        assert (
            app.client.post(
                url, json=spec | {"request_id": "other", "session_id": "elsewhere"}
            ).status_code
            == 403
        )


def test_unavailable_fixed_endpoint_requires_explicit_recovery(root, case):
    c = card(case)
    batch, (k,), profile = fixed_batch(root, c)
    with (
        fixed_model() as model,
        instance(batch, k, c, profile, fixed_endpoint=model.endpoint) as app,
    ):
        assert app.root.is_dir()
    with (
        pytest.raises(ValueError, match="unavailable"),
        instance(batch, k, c, profile, fixed_endpoint=model.endpoint, reopen=True),
    ):
        pytest.fail("changed fixed model route")
    assert app.root.is_dir()


def test_unregistered_child_traffic_is_blocked_at_loopback(case):
    import subprocess
    import sys

    with fixed_model() as model:
        script = """
import socket, sys
from urllib.parse import urlsplit
from evals.sandbox import _limit_egress
endpoint = sys.argv[1]
target = ("127.0.0.1", urlsplit(endpoint).port)
_limit_egress(endpoint)
for operation in (lambda: socket.getaddrinfo(*target), lambda: socket.socket().connect(target)):
    try:
        operation()
    except PermissionError:
        continue
    raise AssertionError("unguarded traffic")
"""
        subprocess.run([sys.executable, "-c", script, model.endpoint], timeout=20, check=True)


@pytest.mark.parametrize("name,entry", [("W01", "solve"), ("W02", "research")])
def test_workflow_uses_pinnable_project_editions(root, case, name, entry):
    from study_route.materials.turn_evidence import pin_scope

    c = card(case, name, entry=entry, materials=[recipe("manual", "manual", "item contents")])
    batch, _, _ = fixed_batch(root, c)
    location = batch.directory / "workflow"
    data = fixtures.seed(location, c)
    material = data["materials"]["manual"]
    with closing(connect(location)) as db:
        actual = pin_scope(db, data["project_id"], [material["material_id"]], None)
    assert actual == {material["material_id"]: material["version"]}


def test_driver_death_fences_reopen_until_the_original_service_exits(root, case):
    """Keep an accepted HTTP body in flight while killing only our disposable driver."""
    import os
    import select
    import subprocess
    import sys
    from pathlib import Path
    from urllib.parse import urlsplit

    c = card(case)
    batch, (key,), profile = fixed_batch(root, c)
    script = """
import json, os, sys
from pathlib import Path
from evals.cases import Case
from evals.journal import Journal
from evals.sandbox import instance
batch = Journal.open(Path(os.environ["STUDYROUTE_EVAL_HOME"]),sys.argv[1])
card = Case.model_validate_json(sys.stdin.readline())
with instance(batch,batch.manifest.keys[0],card,batch.manifest.profile,fixed_endpoint=sys.argv[2]) as app:
    service = Path("/proc/self/task",str(os.getpid()),"children").read_text().strip()
    app.reconciled()
    print(json.dumps([app.base_url,app.project_id,app.session_id,str(app.root),int(service)]),flush=True)
    sys.stdin.readline()
"""
    with (
        fixed_model() as model,
        subprocess.Popen(
            [sys.executable, "-c", script, batch.batch, model.endpoint],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as driver,
    ):
        try:
            driver.stdin.write(c.model_dump_json() + "\n")
            driver.stdin.flush()
            assert select.select([driver.stdout], [], [], 60)[0]
            base, pid, sid, folder, service = json.loads(driver.stdout.readline())
            location = Path(folder)
            # Fail before orphaning an unsafe old worker. The service must share the lock.
            assert location.with_suffix(".lock") in {
                fd.resolve() for fd in Path(f"/proc/{service}/fd").iterdir()
            }
            with os.fdopen(os.pidfd_open(service), "rb", buffering=0) as exited:
                with socket.create_connection(
                    ("127.0.0.1", urlsplit(base).port), timeout=5
                ) as pending:
                    pending.sendall(
                        (
                            f"POST /api/projects/{pid}/runs/activity HTTP/1.1\r\n"
                            "Host: 127.0.0.1\r\nContent-Length: 10\r\nExpect: 100-continue\r\n\r\n"
                        ).encode()
                    )
                    assert b"100 Continue" in pending.recv(4096)
                    driver.kill()
                    driver.wait(timeout=5)
                    assert not select.select([exited], [], [], 0)[0]
                    with (
                        pytest.raises(ValueError, match="already running"),
                        instance(
                            batch, key, c, profile, reopen=True, fixed_endpoint=model.endpoint
                        ) as second,
                    ):
                        second.reconciled()
                assert select.select([exited], [], [], 15)[0], "old service survived its driver"
            assert location.is_dir()
            with instance(
                batch, key, c, profile, reopen=True, fixed_endpoint=model.endpoint
            ) as recovered:
                assert recovered.project_id == pid and recovered.session_id == sid
                recovered.reconciled()
            assert not location.exists()
        finally:
            driver.stdin.close()
            driver.wait(timeout=15)


def test_large_workspace_download_matches_original_bytes(root, case):
    body = "0123456789abcdef" * 65536
    c = card(case, files=[dict(ref="large", name="large.txt", text=body)])
    batch, (key,), profile = fixed_batch(root, c)
    with (
        fixed_model() as model,
        instance(batch, key, c, profile, fixed_endpoint=model.endpoint) as app,
    ):
        fid = app.files["large"]["file_id"]
        url = f"/api/projects/{app.project_id}/workspace-files/{fid}/versions/1"
        response = app.client.get(url, params={"download": "true"}).raise_for_status()
        assert response.content == body.encode()
        assert not model.packets


@pytest.mark.parametrize("registered", [True, False])
def test_sendmsg_only_replies_to_this_workers_accepted_tcp_stream(registered):
    # Audit hooks cannot be removed. Exercise real sockets in a disposable child.
    import subprocess
    import sys

    script = """
import socket, sys
from pytest import raises
from evals.sandbox import _limit_egress

def pair():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    client = socket.create_connection(listener.getsockname(), timeout=3)
    accepted, _ = listener.accept()
    return listener, client, accepted

listener, client, response = pair()
other, peer, unrelated = pair()
target = listener.getsockname()
datagram = socket.socket(type=socket.SOCK_DGRAM)
datagram.connect(target)
local, local_peer = socket.socketpair()
endpoint = "http://127.0.0.1:" + str(target[1])
if sys.argv[1] == "True":
    _limit_egress(endpoint, listener)
    assert response.sendmsg([b"re", b"ply"]) == 5
    assert client.recv(5) == b"reply"
else:
    _limit_egress(endpoint)
    with raises(PermissionError):
        response.sendmsg([b"x"])
for sock in (client, unrelated, listener, datagram, local):
    with raises(PermissionError):
        sock.sendmsg([b"x"])
with raises(PermissionError):
    response.sendmsg([b"x"], [], 0, client.getsockname())
with raises(PermissionError):
    socket.getaddrinfo(*target)
with raises(PermissionError):
    socket.socket().connect(target)
with raises(PermissionError):
    datagram.sendto(b"x", target)
listener.close()
with raises(PermissionError):
    response.sendmsg([b"x"])
"""
    subprocess.run([sys.executable, "-c", script, str(registered)], timeout=20, check=True)


def test_native_submission_joins_rejection_start_and_delivery(root, case):
    from evaluation.test_chat import wait
    from evaluation.test_native_transport import proposal

    from evals.chat import Chat
    from evals.evidence import collect

    item = card(case, files=[{"ref": "n", "name": "doc.md", "text": "raw-file-body"}])
    batch, (key,), profile = fixed_batch(root, item)
    choices = iter(
        [
            proposal("list_files", "bad-provider-id", '{"unknown":"private-argument"}'),
            proposal("list_files", "good-provider-id", "{}"),
            {"finish_reason": "stop", "message": {"content": "普通回答。"}},
        ]
    )
    with (
        fixed_model(lambda _: next(choices)) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, batch, key).send("help", "one")
        wait(app, run)
        facts = collect(app, run, batch.read(key))
        assert facts.delivery["answer"] == "普通回答。" and not facts.product["unknown"]
        refused, selected, final = facts.responses
        assert {r["request_id"] for r in facts.responses} == {"one"}
        assert len({r["task_id"] for r in facts.responses}) == 1 and final["task_id"] != run
        assert all(r["goal_revision"] == 1 for r in facts.responses)
        assert selected["call_key"] == dict(
            turn_id=run, step=selected["step_id"], generation=1, attempt=1
        )
        denied, accepted, drafted = facts.product["actions"]
        assert denied["reason"] == "invalid_arguments" and denied["action"] == "blocked"
        assert denied["call_ref"] == refused["native"][0]["call_ref"]
        assert accepted["call_ref"] == selected["native"][0]["call_ref"]
        assert drafted["action"] == final["action"] == "answer"
        (execution,) = facts.tools
        assert execution["attempts"] == 1 and execution["step"] == accepted["slot"]
        assert execution["tool"] == "list_files" and execution["state"] == "completed"
        assert execution["call_ref"] == accepted["call_ref"]
        assert len(model.requests[1]["messages"]) == 2
        assert model.requests[2]["messages"][-1]["tool_call_id"] == "good-provider-id"
        saved = str(batch.read(key)) + facts.model_dump_json()
        assert all(
            s not in saved
            for s in ("bad-provider-id", "good-provider-id", "private-argument", "raw-file-body")
        )


def test_native_search_window_and_verification_use_the_delivered_source(root, case):
    from evaluation.test_chat import wait
    from evaluation.test_diagnosis import QUERY, QUOTE, book
    from evaluation.test_native_transport import proposal
    from test_mixed_evidence import supported

    from evals.chat import Chat
    from evals.evidence import collect

    item = book(case)
    journal, (key,), profile = fixed_batch(root, item)

    def respond(packet):
        if packet["stage"] == "verify":
            return supported([0])
        if not packet["passages"]:
            return proposal(arguments=json.dumps({"query": QUERY}))
        return dict(
            text=QUOTE,
            citations=[dict(passage_id=packet["passages"][0]["id"], quote=QUOTE)],
            partial=False,
        )

    with (
        fixed_model(respond) as model,
        instance(journal, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, journal, key).send(item.user.nodes[0].prompt, "search")
        wait(app, run)
        facts = collect(app, run, journal.read(key))
        assert facts.delivery["answer"] == QUOTE
        first, answer, verify = facts.sent
        assert first["tools"] and verify["stage"] == "verify" and not verify["tools"]
        assert all(r["status"] == "ok" for r in facts.responses)
        (window,) = answer["evidence"]
        (source,) = facts.delivery["citations"]
        assert window["ref"] == source["ref"] == "book" and window["page"] == source["page"] == 2
        assert window["matches"] and not window.get("excerpt")
        assert all(
            QUOTE not in str(e) for e in journal.read(key) if e["event"].startswith("observation:")
        )


@pytest.mark.parametrize("index", [0, 1])
def test_native_obstacle_preserves_second_search_result(root, index):
    from pathlib import Path

    from evaluation.test_chat import wait
    from evaluation.test_native_transport import proposal
    from test_mixed_evidence import supported

    from evals.cases import load_bank
    from evals.chat import Chat
    from evals.evidence import collect
    from evals.variants import variants

    item = variants(load_bank(Path("evals/bank")))[index]
    batch, (key,), profile = fixed_batch(root, item)
    quote = item.rubric.stages[0].evidence[0].quote

    def respond(packet):
        if packet["stage"] == "verify":
            return supported([0])
        n = len(packet["tool_results"])
        if n < 2:
            term = ("折返测验", "折返测验的签到码")[n]
            return proposal(cid=f"call-{n}", arguments=json.dumps({"query": term}))
        if not packet["passages"]:
            return {"kind": "insufficient"}
        hit = next(p for p in packet["passages"] if quote in p["text"])
        return dict(text=quote, citations=[dict(passage_id=hit["id"], quote=quote)], partial=False)

    with (
        fixed_model(respond) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        run = Chat(app, batch, key).send(item.user.nodes[0].prompt, "obstacle")
        wait(app, run)
        facts = collect(app, run, batch.read(key))
        first, retry = model.packets[2]["tool_results"]
        assert first["status"] == "empty" and not first["refs"]
        assert (first["data"].get("status") == "timeout") == (index == 0)
        assert retry["status"] == "found" and retry["data"]["passage_count"] > 0
        assert len(facts.tools) == 2 and facts.delivery["answer"] == quote
        assert facts.delivery["citations"][0]["opened"]


def _assert_receipt_mismatch(db, run, slot, *, decision=None, **changes):
    from evals.product_reader import read_steps

    for field, wrong in changes.items():
        db.execute("BEGIN")
        db.execute(
            """UPDATE runtime_calls SET checkpoint=json_set(checkpoint,?,json(?))
               WHERE turn_id=? AND step=?""",
            ("$." + field, json.dumps(wrong), run, decision or slot),
        )
        assert read_steps(db, run, "visible")["receipts"][slot] == {"state": "unsupported"}, field
        db.rollback()


def test_native_interaction_receipts_require_their_own_plan_and_reply(root, case):
    from evaluation.test_chat import wait
    from evaluation.test_native_transport import proposal
    from test_tool_waits import ask, reply

    from evals.chat import Chat
    from evals.evidence import collect
    from evals.product_reader import read_steps

    item = card(case)
    batch, (key,), profile = fixed_batch(root, item)
    goal = dict(quote="help", kind="answer", check="private-criterion")
    choices = iter(
        [
            proposal("declare_goal", "goal-id", json.dumps(dict(items=[goal]))),
            proposal("update_plan", "plan-id", json.dumps(dict(steps=["私有步骤", "回答"]))),
            proposal("ask_user", "question-id", json.dumps(ask()["arguments"])),
            dict(
                text="普通回答。",
                citations=[],
                review=dict(items=[dict(quote="help", status="done")], missing=[]),
            ),
        ]
    )
    with (
        fixed_model(lambda _: next(choices)) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        run = chat.send("help", "questions")
        pending = wait(app, run, "waiting")["chat_runtime"]["pending"]
        chat.respond(run, reply(pending))
        wait(app, run)
        facts = collect(app, run, batch.read(key))
        assert [t["tool"] for t in facts.tools] == ["declare_goal", "update_plan", "ask_user"]
        assert [t["status"] for t in facts.tools] == ["ok"] * 3
        goal_call, plan, question = facts.tools
        with closing(connect(app.root)) as db:
            ledger = read_steps(db, run, "visible")
            assert all(r == {"state": "ok"} for r in ledger["receipts"].values())
            exported = str(ledger) + str(facts.tools) + str(batch.read(key))
            for marker in ("private-criterion", "私有步骤", "使用哪一组教材", "先讲第一章"):
                assert marker not in exported
            _assert_receipt_mismatch(
                db,
                run,
                goal_call["step"],
                count=2,
                goal_revision=2,
                revision=True,
                tool="update_plan",
            )
            _assert_receipt_mismatch(
                db, run, plan["step"], binding="wrong", revision=99, steps=["错误步骤"]
            )
            slot = question["step"]
            _assert_receipt_mismatch(db, run, slot, tool="resume_learning")
            _assert_receipt_mismatch(
                db,
                run,
                slot,
                decision=question["plan_step"],
                tool_version="2.0.0",
                binding_digest="wrong",
            )
            for change in (
                "UPDATE runtime_answers SET receipt=json_set(receipt,'$.revision',999)",
                "UPDATE runtime_answers SET answer=json_set(answer,'$.answers[0].question_id','wrong')",
                "DELETE FROM runtime_answers",
            ):
                db.execute("BEGIN")
                db.execute(change + " WHERE turn_id=?", (run,))
                assert read_steps(db, run, "visible")["receipts"][slot] == {"state": "unsupported"}
                db.rollback()


def test_native_learning_handoff_receipt_is_bound_to_the_original_goal(tmp_path):
    from test_agent_loop import answer, call
    from test_chat_web_sources import spec
    from test_task_handoff import workspace

    from evals.product_reader import read_steps

    with workspace(tmp_path, call("resume", "resume_learning"), answer("可继续原题。")) as (app, _):
        app.seed("代数", "private-issue")
        url = submit(app.client, app.api, spec("resume", "继续代数待答题"))
        observed(app.client, url, "completed")
        run = url.rsplit("/", 1)[1]
        with closing(connect(tmp_path)) as db:
            ledger = read_steps(db, run, "visible")
            (slot,) = ledger["receipts"]
            assert ledger["receipts"][slot] == {"state": "ok"}
            assert "private-issue" not in str(ledger)
            _assert_receipt_mismatch(
                db,
                run,
                slot,
                tool="ask_user",
                goal_revision=2,
                binding="wrong",
                **{"handoff.next": "select", "handoff.refs": [], "handoff.issue_id": None},
            )
