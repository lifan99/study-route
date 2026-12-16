"""Exercise public HTTP and process death with synthetic data and loopback servers."""

import json
import multiprocessing
import os
import socket
import subprocess
import sys
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, observed, project, urls

from study_route.agent.runtime import OpenAICompatibleModel
from study_route.app import create_app
from study_route.db import connect

CTX = multiprocessing.get_context("spawn")
NOTE = "合成观测中，绒球的编号为青七。\n\n合成观测中，绒球的储盒为紫箱。"
REQUEST = {
    "submission_id": "gateway-fixture",
    "capability": "gateway_acceptance",
    "prompt": "合成观测中绒球的编号和储盒是什么？",
}


def isolated_app(root, **kwargs):
    return create_app(
        root,
        model=OpenAICompatibleModel(base_url="", model=""),
        enabled_activities=set(),
        research_sources={},
        **kwargs,
    )


class FixedAnswer:
    route_id = "fixed-acceptance"
    enabled = True

    def answer(self, prompt, passages, *, max_tokens, before_send, on_usage):
        before_send()
        on_usage({"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20})
        return {
            "text": "合成答复",
            "citations": [{"passage_id": p["id"], "quote": p["text"]} for p in passages],
        }


class ObservedModel:
    """Block only the pre-send window, or signal after the provider call has returned."""

    def __init__(self, delegate, hold, returned):
        self.delegate = delegate
        self.route_id = delegate.route_id
        self.enabled = delegate.enabled
        self.hold = hold
        self.returned = returned

    def answer(self, prompt, passages, **kwargs):
        if self.hold is not None:
            self.hold.set()
            # The test kills this process. A timeout still bounds fixture failure.
            sleep(45)
            raise TimeoutError("pre-send fixture was never terminated")
        try:
            return self.delegate.answer(prompt, passages, **kwargs)
        finally:
            if self.returned is not None:
                self.returned.set()


@contextmanager
def count_retrievals(starts):
    if starts is None:
        yield
        return
    from rag_tool import EvidenceRetriever

    # Observe the real LangChain call independently of the application's persistent debit.
    search = EvidenceRetriever.search_local

    def counted(retriever, query):
        with starts.get_lock():
            starts.value += 1
        return search(retriever, query)

    with patch.object(EvidenceRetriever, "search_local", counted):
        yield


def serve_app(
    root, pid, allowed_materials, allow_project, sock, lease, hold, provider, returned, starts
):
    from study_route.activities.turn_tools import TurnGateway
    from study_route.agent.turn_gateway import ModelGateway

    model = (
        ModelGateway(enabled=True, base_url=provider, model="fixture")
        if provider
        else FixedAnswer()
    )
    gateway = TurnGateway(
        model=ObservedModel(model, hold, returned),
        allowed_projects=frozenset({pid}) if allow_project else frozenset(),
        model_materials={pid: frozenset(allowed_materials)},
    )
    app = isolated_app(root, runtime_v2=True, turn_gateway=gateway, runtime_lease_seconds=lease)
    with count_retrievals(starts):
        uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, ws="none")).run(
            sockets=[sock]
        )


@contextmanager
def worker(
    root,
    pid,
    allowed_materials=(),
    *,
    allow_project=True,
    lease=15,
    hold=None,
    provider=None,
    returned=None,
    starts=None,
):
    # Bind port 0 before spawning to reserve an unused loopback port without a race.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        proc = CTX.Process(
            target=serve_app,
            args=(
                root,
                pid,
                allowed_materials,
                allow_project,
                sock,
                lease,
                hold,
                provider,
                returned,
                starts,
            ),
        )
        proc.start()
        try:
            with httpx.Client(base_url=base, timeout=6, trust_env=False) as client:
                deadline = monotonic() + 20
                while proc.is_alive() and monotonic() < deadline:
                    try:
                        client.get("/api/projects").raise_for_status()
                        break
                    except httpx.ConnectError:
                        sleep(0.03)
                else:
                    raise AssertionError(f"fixture failed to start, exit={proc.exitcode}")
                yield client, proc
        finally:
            if proc.is_alive():
                proc.terminate()
                proc.join(4)
            if proc.is_alive():
                proc.kill()
            proc.join(10)
            assert not proc.is_alive()
            proc.close()


def kill(proc):
    proc.kill()
    proc.join(10)
    assert proc.exitcode is not None and proc.exitcode != 0


def upload(client, pid, text, name="合成笔记.txt"):
    return (
        client.post(
            urls(pid)[0] + "/materials", files={"file": (name, text.encode(), "text/plain")}
        )
        .raise_for_status()
        .json()
    )


@pytest.fixture
def scope(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as setup:
        pid = project(setup)
        material = upload(setup, pid, NOTE)
        upload(setup, pid, "合成观测中，绒球编号为不得使用的未选内容。", "干扰笔记.txt")
        foreign = project(setup)
        upload(setup, foreign, "合成观测中，绒球编号为不得使用的跨项目内容。")
    return pid, material, foreign


def submit(client, pid, material=None, *, legacy=False):
    ids = [material["id"]] if material else []
    # Both receipts must describe the same user submission exactly, including the edition.
    shared = {"prompt": REQUEST["prompt"], "material_ids": ids}
    if material:
        shared["editions"] = {material["id"]: material["version"]}
    old, new = urls(pid)
    if legacy:
        body = {
            **shared,
            "activity": REQUEST["capability"],
            "request_id": REQUEST["submission_id"],
            "tools": ["materials"] if material else [],
        }
        return client.post(old + "/runs/activity", json=body).raise_for_status().json()["run_id"]
    return client.post(new + "/turns", json=REQUEST | shared).raise_for_status().json()["turn_id"]


def calls(client, url):
    return client.get(url + "/calls").raise_for_status().json()


def edition_count(root, tid):
    with closing(connect(root)) as db:
        return db.execute(
            "SELECT count(*) FROM artifact_editions WHERE run_id=?", (tid,)
        ).fetchone()[0]


def test_no_selection_records_one_answer_and_zero_searches(tmp_path, scope):
    pid, _, foreign = scope
    starts = CTX.Value("i", 0)
    with worker(tmp_path, pid, starts=starts) as (c, _):
        tid = submit(c, pid)
        url = urls(pid)[1] + "/turns/" + tid
        view = observed(c, url, "completed")
        assert view["text"] == "合成答复" and view["sources"] == []
        data = calls(c, url)
        assert data["evidence"] == []
        assert [(s["step"], s["state"], s["attempts"]) for s in data["calls"]] == [
            ("answer", "completed", 1)
        ]
        assert data["calls"][0]["usage"]["total_tokens"] == 20
        assert c.get(urls(foreign)[1] + "/turns/" + tid + "/calls").status_code in (403, 404)
        assert submit(c, pid, legacy=True) == tid
    assert starts.value == 0
    assert edition_count(tmp_path, tid) == 1


def test_kill_after_evidence_reuses_original_order_and_one_receipt(tmp_path, scope):
    pid, material, _ = scope
    ids = [material["id"]]
    entered = CTX.Event()
    starts = CTX.Value("i", 0)
    with worker(tmp_path, pid, ids, lease=6, hold=entered, starts=starts) as (first, proc):
        tid = submit(first, pid, material, legacy=True)
        url = urls(pid)[1] + "/turns/" + tid
        assert entered.wait(10)
        saved = calls(first, url)["evidence"]
        assert len(saved) == 2
        assert starts.value == 1
        assert {ref["material_id"] for ref in saved} == set(ids)
        assert {ref["version"] for ref in saved} == {material["version"]}
        cursor = first.get(url).raise_for_status().json()["last_seq"]
        kill(proc)

    # Only the disposable search index changes. The original passages, edition and auth still exist.
    # A second search now has no hits. Resume can succeed only by reading the saved identities.
    with closing(connect(tmp_path)) as db, db:
        db.execute("DELETE FROM material_fts")
    with worker(tmp_path, pid, ids, starts=starts) as (second, _):
        assert submit(second, pid, material) == tid
        view = observed(second, url, "completed")
        refs = view["sources"]
        assert [r["passage_id"] for r in refs] == [r["passage_id"] for r in saved]
        assert {r["quote"] for r in refs} == set(NOTE.split("\n\n"))
        assert all(
            r["version"] == material["version"] and r["locator"]["kind"] == "lines" for r in refs
        )
        for citation in refs:
            unit = (
                f"{urls(pid)[0]}/materials/{material['id']}/versions/{material['version']}"
                f"/units/{citation['page']}"
            )
            blocks = (
                second.get(unit, params={"passage_id": citation["passage_id"]})
                .raise_for_status()
                .json()["blocks"]
            )
            assert any(
                b["id"] == citation["passage_id"] and citation["quote"] in b["text"] for b in blocks
            )
        log = calls(second, url)
        assert log["evidence"] == saved
        assert {s["step"]: (s["state"], s["attempts"]) for s in log["calls"]} == {
            "search": ("completed", 1),
            "answer": ("completed", 1),
        }
        old = second.get(urls(pid)[0] + "/activities/" + tid).raise_for_status().json()
        assert old["output"]["sources"] == refs
        events = (
            second.get(url + "/events", params={"after_seq": cursor})
            .raise_for_status()
            .json()["events"]
        )
        assert [e["seq"] for e in events] == list(range(cursor + 1, view["last_seq"] + 1))
        assert events[-1]["phase"] == "completed"
        assert submit(second, pid, material, legacy=True) == tid
    assert starts.value == 1
    assert edition_count(tmp_path, tid) == 1


@pytest.mark.parametrize("change", ["new_edition", "project_revoked", "model_material_revoked"])
def test_resume_rechecks_scope_before_using_saved_evidence(tmp_path, scope, change):
    pid, material, _ = scope
    ids = [material["id"]]
    entered = CTX.Event()
    with worker(tmp_path, pid, ids, lease=6, hold=entered) as (first, proc):
        tid = submit(first, pid, material)
        url = urls(pid)[1] + "/turns/" + tid
        assert entered.wait(10)
        assert len(calls(first, url)["evidence"]) == 2
        if change == "new_edition":
            replacement = upload(first, pid, "绒球改用白箱，此为另一版合成记录。")
            assert (
                replacement["id"] == material["id"]
                and replacement["version"] != material["version"]
            )
        kill(proc)

    model_entered = CTX.Event()
    with worker(
        tmp_path,
        pid,
        [] if change == "model_material_revoked" else ids,
        allow_project=change != "project_revoked",
        hold=model_entered,
    ) as (second, _):
        view = observed(second, url, "failed")
        expected = "egress_denied" if change == "model_material_revoked" else "scope_changed"
        assert view["reason"] == expected and not view.get("text")
        assert not model_entered.is_set() and edition_count(tmp_path, tid) == 0
        response = second.get(url + "/calls")
        if change == "model_material_revoked":
            # Local readers may still inspect an authorized source after its model grant is removed.
            assert len(response.raise_for_status().json()["evidence"]) == 2
        else:
            assert (
                response.status_code == 403 or response.raise_for_status().json()["evidence"] == []
            )


@contextmanager
def delayed_provider():
    already_received, release, delivered = Event(), Event(), Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload["max_tokens"])
            already_received.set()
            if not release.wait(30):
                return
            body = json.dumps(
                {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {"text": "晚到的合成回执", "citations": []}, ensure_ascii=False
                                )
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                }
            ).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                delivered.set()
            except (BrokenPipeError, ConnectionResetError):
                # The provider was deliberately left with a socket from a killed process.
                pass

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield (
                f"http://127.0.0.1:{server.server_port}/v1",
                already_received,
                release,
                delivered,
                requests,
            )
        finally:
            release.set()
            server.shutdown()
            thread.join(5)


def test_kill_after_provider_received_enforces_reconciliation_without_resend(tmp_path, scope):
    pid, _, _ = scope
    with delayed_provider() as (provider, received, release, _, requests):
        with worker(tmp_path, pid, lease=3, provider=provider) as (first, proc):
            tid = submit(first, pid)
            url = urls(pid)[1] + "/turns/" + tid
            assert received.wait(8)
            (sent,) = calls(first, url)["calls"]
            assert (sent["step"], sent["state"], sent["attempts"]) == ("answer", "sent", 1)
            assert requests == [sent["max_tokens"]]
            kill(proc)
        with worker(tmp_path, pid, provider=provider) as (second, _):
            assert submit(second, pid, legacy=True) == tid
            state = observed(second, url, "reconciliation_required")
            assert (
                state["reason"] == "external_result_unknown"
                and "retry" not in state["allowed_actions"]
            )
            retry = {
                "action": "retry",
                "command_id": "blocked-retry",
                "expected_revision": state["revision"],
            }
            assert second.post(url + "/commands", json=retry).status_code == 409
            assert submit(second, pid) == tid
            (unknown,) = calls(second, url)["calls"]
            assert (unknown["state"], unknown["attempts"]) == ("unknown", 1)
            release.set()
        assert len(requests) == 1 and edition_count(tmp_path, tid) == 0


def test_late_provider_reply_after_cancel_cannot_publish(tmp_path, scope):
    pid, _, _ = scope
    returned = CTX.Event()
    with delayed_provider() as (provider, received, release, delivered, requests):
        with worker(tmp_path, pid, provider=provider, returned=returned) as (client, _):
            tid = submit(client, pid)
            old, new = urls(pid)
            url = new + "/turns/" + tid
            assert received.wait(8)
            assert (
                client.post(old + "/runs/activity/" + tid + "/cancel")
                .raise_for_status()
                .json()["state"]
                == "canceled"
            )
            release.set()
            assert delivered.wait(5) and returned.wait(5)
            assert len(requests) == 1
            (receipt,) = calls(client, url)["calls"]
            assert (receipt["state"], receipt["attempts"]) == ("unknown", 1)
            assert receipt["usage"] == {
                "prompt_tokens": 12,
                "completion_tokens": 8,
                "total_tokens": 20,
            }
        with TestClient(isolated_app(tmp_path), base_url=BASE) as standby:
            view = standby.get(url).raise_for_status().json()
            assert view["phase"] == "canceled" and not view.get("text")
            exits = standby.get(url + "/events").raise_for_status().json()["events"]
            assert exits[-1]["phase"] == "canceled"
            assert "completed" not in [event["phase"] for event in exits]
        assert edition_count(tmp_path, tid) == 0


def run_verifier(cases, report, *options):
    repo = Path(__file__).resolve().parents[1]
    # In particular this subprocess never inherits an operator's provider credentials.
    env = {name: os.environ[name] for name in ("PATH", "SystemRoot") if name in os.environ}
    env.update(
        PYTHONPATH=os.pathsep.join(map(str, [repo / "src", repo / "packages/rag-tool/src"])),
        PYTHONDONTWRITEBYTECODE="1",
    )
    return subprocess.run(
        [
            sys.executable,
            "-B",
            str(repo / "scripts/verify_turn_gateway.py"),
            "--cases",
            str(cases),
            "--report",
            str(report),
            *options,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=40,
        env=env,
    )


def test_live_preflight_with_no_key_exits_before_opening_a_workspace(tmp_path):
    cases, report = tmp_path / "one.json", tmp_path / "not-started.json"
    cases.write_text(
        '{"materials":{},"cases":[{"id":"one","prompt":"合成","select":[]}]}', encoding="utf-8"
    )
    process = run_verifier(cases, report, "--live", "--model", "fixture")
    assert process.returncode == 2 and "DEEPSEEK_API_KEY" in process.stderr
    assert not report.exists() and not process.stdout


def test_offline_acceptance_script_records_locations_without_disclosing_input(tmp_path):
    cases = tmp_path / "unseen.json"
    cases.write_text(
        json.dumps(
            {
                "materials": {"memo": "码头仓储的合成格号为梅九。"},
                "cases": [
                    {"id": "picked", "prompt": "码头仓储的格号是什么？", "select": ["memo"]},
                    {"id": "none", "prompt": "祝我好运", "select": []},
                    {
                        "id": "miss",
                        "prompt": "碳纤维",
                        "select": ["memo"],
                        "expect": "missing_evidence",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    report = tmp_path / "checked.json"
    process = run_verifier(cases, report)
    assert process.returncode == 0, process.stdout + process.stderr
    saved = report.read_text(encoding="utf-8")
    assert "合成格号为梅九" not in saved + process.stdout
    assert "祝我好运" not in saved + process.stdout
    record = json.loads(saved)
    picked, direct, missing = record["cases"]
    assert record["mode"] == "offline" and all(c["wiring_pass"] for c in record["cases"])
    assert picked["citations"][0]["original_verified"]
    assert picked["citations"][0]["location"]["start_line"] == 1
    assert [c["forwarded"] for c in record["cases"]] == [1, 1, 0]
    assert direct["citations"] == [] and missing["reason"] == "missing_evidence"
