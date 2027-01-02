"""Exercise ordinary chat over real loopback HTTP. Only disposable servers and databases are used."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import httpx
import pytest
from chat_activity_client import answer_wait, clarification, continue_after_restart
from fastapi.testclient import TestClient
from library_fixture import put_selection
from test_chat_tool_planning import ModelScript, answer_plan, counting_gateway, loopback
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import (
    CTX,
    calls,
    count_retrievals,
    delayed_provider,
    edition_count,
    isolated_app,
    kill,
    upload,
)

from scripts.verify_chat_turn import fixed_body, fixed_response
from scripts.verify_turn_gateway import OFFLINE, local_api
from study_route.activities.chat_turn import ChatGateway
from study_route.agent.chat_model import ChatModelGateway
from study_route.db import connect
from study_route.runtime import gateway

NOTE = "月标规程规定，积水时不得启动纸轮。"
PROMPT = "请说明指定规程里纸轮的启动条件。"
RESOLVED = "按指定规程，纸轮能否在积水时启动？"


def serve(root, pid, mids, pipe, stop, scenario, starts, provider):
    def reply(req):
        request = json.loads(req.content)
        packet = json.loads(request["messages"][1]["content"])
        action = "answer"
        decide = packet.get("stage") != "verify"
        if scenario == "review":
            from test_agent_loop import call

            if not decide:
                return fixed_response({"answers_question": True, "checks": []})
            if not packet["tool_results"]:
                page = call("read", "read_material_page", material_id=mids[0], page=2)
                return fixed_response(page["message"])
            body = fixed_body(packet, "answer")
            body["text"] = "DRAFT 不可发布。"
            return fixed_response(body)
        if decide and scenario != "direct":
            if not packet["searches"]:
                action = "search:月标"
            elif not clarification(packet) and scenario == "wait":
                action = "clarify"
            elif (
                len(packet["searches"]) == 1
                and not packet.get("blocked")
                and scenario in {"second", "duplicate", "repeat_hit"}
            ):
                action = (
                    "search:"
                    + {"second": "量子绒舟", "duplicate": "月标", "repeat_hit": "纸轮"}[scenario]
                )
        body = fixed_body(packet, action)
        if decide and action == "answer":
            if scenario == "invalid_cite":
                body["citations"][0]["quote"] = "这段话不在资料中。"
            if scenario == "invalid_model":
                body = {"text": 7, "citations": []}
        if scenario == "wait" and clarification(packet):
            assert "resolved_question" not in packet
            assert clarification(packet) == "只核对积水时是否允许启动。"
        return fixed_response(body)

    model = ChatModelGateway(
        enabled=True,
        base_url=provider or OFFLINE,
        model="fixed-chat",
        transport=None if provider else httpx.MockTransport(reply),
    )
    gate = ChatGateway(
        model=model, allowed_projects=frozenset({pid}), model_materials={pid: frozenset(mids)}
    )

    def broken_search(*args, **kwargs):
        raise gateway.Failure("execution_failed")

    from contextlib import nullcontext

    with (
        patch.object(ChatGateway, "search", broken_search)
        if scenario == "search_error"
        else nullcontext(),
        count_retrievals(starts),
        local_api(root, chat_gateway=gate, lease_seconds=3 if provider else 15) as api,
    ):
        pipe.send(str(api.base_url))
        stop.wait(60)


@contextmanager
def worker(root, pid, mids, scenario, starts=None, provider=None):
    parent, child = CTX.Pipe(duplex=False)
    stop = CTX.Event()
    proc = CTX.Process(
        target=serve, args=(root, pid, mids, child, stop, scenario, starts, provider)
    )
    proc.start()
    child.close()
    try:
        assert parent.poll(20), "worker failed to open loopback HTTP"
        with httpx.Client(base_url=parent.recv(), timeout=10, trust_env=False) as api:
            yield api, proc
    finally:
        parent.close()
        # A killed waiter may leave the multiprocessing.Event condition held.
        if proc.is_alive():
            stop.set()
        proc.join(5)
        if proc.is_alive():
            kill(proc)
        proc.close()


@pytest.fixture
def scope(tmp_path):
    with TestClient(isolated_app(tmp_path), base_url=BASE) as c:
        pid = project(c)
        return pid, upload(c, pid, NOTE, "月标.txt")


def submit(api, pid, material=None, *, prompt=PROMPT):
    mids = [material["id"]] if material else []
    old, _ = urls(pid)
    body = {
        "activity": "chat",
        "request_id": "synth",
        "prompt": prompt,
        "session_id": "session",
        "tools": ["materials"],
        "material_ids": mids,
    }
    if material:
        body["editions"] = {material["id"]: material["version"]}
    return api.post(old + "/runs/activity", json=body).raise_for_status().json()["run_id"]


@pytest.mark.parametrize(
    ("scenario", "expected_searches"),
    [("direct", 0), ("once", 1), ("duplicate", 1), ("second", 2), ("repeat_hit", 2)],
)
def test_ordinary_chat_decisions_and_verbatim_source(tmp_path, scope, scenario, expected_searches):
    pid, doc = scope
    starts = CTX.Value("i", 0)
    prompt = "请解释为什么会有影子。" if scenario == "direct" else PROMPT
    with worker(tmp_path, pid, [doc["id"]], scenario, starts) as (api, _):
        tid = submit(api, pid, doc, prompt=prompt)
        url = urls(pid)[1] + "/turns/" + tid
        answer = observed(api, url, "completed")
        assert bool(answer["sources"]) == bool(expected_searches)
        journal = calls(api, url)
        search_rows = [r for r in journal["calls"] if r["step"].startswith("search")]
        assert len(search_rows) == starts.value == expected_searches
        assert all(r["state"] == "completed" and r["attempts"] == 1 for r in journal["calls"])
        model_steps = [r["step"] for r in journal["calls"] if not r["step"].startswith("search")]
        assert model_steps[0] == "plan.0" and "answer" not in model_steps
        if expected_searches:
            assert model_steps[-1] == "verify." + model_steps[-2] and answer["text"] == NOTE
            (ref,) = answer["sources"]
            assert (ref["material_id"], ref["version"], ref["quote"]) == (
                doc["id"],
                doc["version"],
                NOTE,
            )
            assert journal["evidence"][0]["passage_id"] == ref["passage_id"]
        saved = api.get(urls(pid)[0] + "/chats/session").raise_for_status().json()["messages"][0]
        process = saved["retrieval"]
        assert process["status"] == "recorded"
        assert [step["kind"] for step in process["steps"]] == ["initial", "followup"][
            :expected_searches
        ]
        second_status = "repeated" if scenario in {"repeat_hit", "duplicate"} else "empty"
        assert [step["status"] for step in process["steps"]] == ["found", second_status][
            :expected_searches
        ]
        assert all(step["attempts"] == 1 for step in process["steps"])
        if expected_searches:
            source = process["steps"][0]["sources"][0]
            assert source["passage_id"] == answer["sources"][0]["passage_id"]
            assert source["version"] == doc["version"]
            assert NOTE in source["quote"]
            assert "text_sha256" not in source and "checkpoint" not in process
        assert (
            api.get(urls(pid)[0] + "/chats/session").json()["messages"][0]["retrieval"] == process
        )
        assert submit(api, pid, doc, prompt=prompt) == tid
        assert edition_count(tmp_path, tid) == 1


@pytest.mark.parametrize(
    ("scenario", "phase", "reason", "step_status"),
    [
        ("invalid_cite", "completed", "unverified_evidence", "found"),
        ("invalid_model", "completed", "unverified_evidence", "found"),
        ("search_error", "failed", "execution_failed", "failed"),
    ],
)
def test_chat_process_distinguishes_evidence_review_and_service_errors(
    tmp_path, scope, scenario, phase, reason, step_status
):
    pid, doc = scope
    with worker(tmp_path, pid, [doc["id"]], scenario) as (api, _):
        tid = submit(api, pid, doc)
        old, new = urls(pid)
        result = observed(api, new + "/turns/" + tid, phase)
        assert result["reason"] == reason and result["sources"] == []
        saved = api.get(old + "/chats/session").raise_for_status().json()["messages"][0]
        assert saved["reason"] == reason
        assert saved["retrieval"]["steps"][0]["status"] == step_status
        if scenario == "invalid_model":
            assert "回答格式未通过检查" in saved["text"]
            ledger = calls(api, new + "/turns/" + tid)
            assert [r["step"] for r in ledger["calls"] if r["max_tokens"]] == [
                "plan.0",
                "plan.1",
                "answer.2",
            ]


@pytest.fixture
def reviewed_page(tmp_path):
    from test_library_revocation import setup_library
    from test_materials import pdf_bytes

    from study_route.materials.editions import put

    pid, lid, _ = setup_library(tmp_path)
    with closing(connect(tmp_path)) as db, db:
        result = put(db, tmp_path, lid, "original.pdf", pdf_bytes("Neighbor", "PRIVATE page two"))
    doc = {"id": result.material_id, "version": result.version}
    old, new = urls(pid)
    with worker(tmp_path, pid, [doc["id"]], "review") as (api, _):
        tid = submit(api, pid)
        url = new + "/turns/" + tid
        result = observed(api, url, "completed")
        assert result["reason"] == "unverified_evidence"
        steps = [c["step"] for c in calls(api, url)["calls"]]
        assert [s for s in steps if s.startswith("verify.")] == [
            "verify.plan.1",
            "verify.plan.1.repair",
        ]
        assert not any(s.startswith("search") for s in steps)
    with worker(tmp_path, pid, [doc["id"]], "review") as (api, _):
        (saved,) = api.get(old + "/chats/session").raise_for_status().json()["messages"]
        yield api, pid, lid, tid, doc, saved


def test_read_receipt_without_valid_answer(reviewed_page):
    api, pid, _, tid, doc, saved = reviewed_page
    old, _ = urls(pid)
    assert (
        saved["sources"] == []
        and saved["retrieval"]["steps"][0]["sources"][0]["version"] == doc["version"]
    )
    (step,) = saved["retrieval"]["steps"]
    (ref,) = step["sources"]
    assert (step["kind"], ref["name"], ref["page"]) == ("read", "original.pdf", 2)
    assert "PRIVATE" in ref["quote"] and "citation_index" not in ref
    assert "核验" in saved["text"] and not saved["can_link"]
    detail = api.get(old + "/activities/" + tid).raise_for_status().json()
    assert detail["retrieval"] == saved["retrieval"]
    assert detail["output"]["kind"] == "insufficient_evidence" and not detail["output"]["sources"]
    assert "DRAFT" not in str((detail, saved))
    link = old + f"/materials/{ref['material_id']}/versions/{ref['version']}/units/2/view"
    page = api.get(link, params={"turn_id": tid, "passage_id": ref["passage_id"]})
    assert "PRIVATE" in page.raise_for_status().text
    assert api.get(old + "/activities/" + tid + "/download").status_code == 422


@pytest.mark.parametrize("change", ["replace", "revoke"])
def test_revoke_after_failed_review(tmp_path, reviewed_page, change):
    from test_materials import pdf_bytes

    from study_route.materials.editions import put

    api, pid, lid, tid, doc, saved = reviewed_page
    old, _ = urls(pid)
    old_title = "original.pdf"
    old_link = old + f"/materials/{doc['id']}/versions/{doc['version']}/units/2/view?turn_id={tid}"
    assert "PRIVATE" in str(saved["retrieval"]) and api.get(old_link).status_code == 200
    if change == "replace":
        with closing(connect(tmp_path)) as db, db:
            updated = put(db, tmp_path, lid, old_title, pdf_bytes("Neighbor", "Replacement"))
            assert updated.material_id == doc["id"] and updated.version != doc["version"]
    else:
        selection = old + "/chat-library-selection/session"
        for mode, ids in (("none", []), ("selected", [lid])):
            put_selection(
                api, selection, json={"mode": mode, "library_ids": ids}
            ).raise_for_status()
    (reopened,) = api.get(old + "/chats/session").raise_for_status().json()["messages"]
    detail = api.get(old + "/activities/" + tid).raise_for_status().json()
    assert all(x not in str(reopened) for x in ("PRIVATE", old_title, old_link))
    assert all(
        x not in str((detail, reopened)) for x in ("DRAFT", "Replacement", old_title, "PRIVATE")
    )
    assert detail["retrieval"] == reopened["retrieval"] and not reopened["retrieval"]["steps"]
    assert api.get(old_link).status_code == 404


@pytest.mark.parametrize("damaged", ["broken", '{"refs":{}}'])
def test_failed_review_corrupted_read_hides_the_unproven_source(tmp_path, reviewed_page, damaged):
    api, pid, _, tid, _, saved = reviewed_page
    old, _ = urls(pid)
    assert "PRIVATE" in str(saved["retrieval"])
    with closing(connect(tmp_path)) as db, db:
        db.execute(
            "UPDATE runtime_calls SET checkpoint=? WHERE turn_id=? AND step GLOB 'read.*'",
            (damaged, tid),
        )
    (reopened,) = api.get(old + "/chats/session").raise_for_status().json()["messages"]
    detail = api.get(old + "/activities/" + tid).raise_for_status().json()
    assert detail["retrieval"] == reopened["retrieval"] == {"status": "unavailable", "steps": []}
    (task,) = api.get(old + "/chats/session/tasks").raise_for_status().json()["tasks"]
    assert not task["results"]
    assert "PRIVATE" not in str((detail, reopened, task))


def test_failed_review_preserves_search_order_after_direct_reads(tmp_path):
    from test_agent_loop import call
    from test_library_revocation import setup_library

    pid, _, doc = setup_library(tmp_path)
    steps = iter(
        [
            call("list", "kb_files"),
            call("direct", "read_material_page", material_id=doc.material_id, page=1),
            call("again", "search_materials", query="quartzsignal"),
            call("empty", "search_materials", query="nothinghere"),
            None,
        ]
    )
    script = ModelScript(
        lambda *_: next(steps), verify=lambda _: {"answers_question": True, "checks": []}
    )
    counts = {"local": 0}
    with loopback(tmp_path, counting_gateway(pid, [], script, counts)) as api:
        tid = submit(api, pid)
        old, new = urls(pid)
        result = observed(api, new + "/turns/" + tid, "completed")
        assert result["reason"] == "unverified_evidence"
        (saved,) = api.get(old + "/chats/session").raise_for_status().json()["messages"]
        assert counts["local"] == 2
        assert [
            (r["kind"], r["status"], len(r["sources"])) for r in saved["retrieval"]["steps"]
        ] == [("read", "found", 1), ("initial", "repeated", 0), ("followup", "empty", 0)]


@pytest.mark.parametrize("change", ["unchanged", "new_edition", "revoked"])
def test_kill_waiting_chat_then_answer_with_persisted_search(tmp_path, scope, change):
    pid, doc = scope
    mids = [doc["id"]]
    starts = CTX.Value("i", 0)
    with worker(tmp_path, pid, mids, "wait", starts) as (api, first):
        tid = submit(api, pid, doc)
        old, v2 = urls(pid)
        url = v2 + "/turns/" + tid
        wait = observed(api, url, "waiting_input")
        old_url = old + "/runs/activity/" + tid
        progress = api.get(old_url).raise_for_status().json()
        card = progress["chat_runtime"]["pending"]
        assert (
            card["kind"] == "answer" and card["questions"][0]["text"] == "请指明要核对的合成项目？"
        )
        assert progress["chat_runtime"]["phase"] == "waiting_input"
        saved = calls(api, url)
        assert wait["wait_id"] and saved["evidence"][0]["version"] == doc["version"]
        assert starts.value == 1 and edition_count(tmp_path, tid) == 0
        if change == "new_edition":
            newer = upload(api, pid, "新规程允许空载启动。", "月标.txt")
            assert newer["id"] == doc["id"] and newer["version"] != doc["version"]
        kill(first)
    # The current source rows survive, but no repeat search could now find the first hit.
    with closing(connect(tmp_path)) as db, db:
        db.execute("DELETE FROM material_fts")
    with worker(tmp_path, pid, [] if change == "revoked" else mids, "wait", starts) as (api, _):
        refreshed = api.get(url).raise_for_status().json()
        assert refreshed["wait_id"] == wait["wait_id"]
        current = api.get(urls(pid)[0] + "/chats/session").raise_for_status().json()["messages"][0]
        if change == "unchanged":
            assert current["retrieval"]["steps"][0]["status"] == "found"
        else:
            assert current["retrieval"] == {
                "status": "version_changed" if change == "new_edition" else "unavailable",
                "steps": [],
            }
            assert current["sources"] == [] and current["text"] is None
            assert NOTE not in json.dumps(current, ensure_ascii=False)
            assert calls(api, url)["evidence"] == []
        reply = "只核对积水时是否允许启动。"
        assert answer_wait(api, old_url, reply, card=card, command="stale").status_code == 409
        continue_after_restart(api, old, session="session", run=old_url)
        if change != "unchanged":
            assert answer_wait(api, old_url, reply, card=card).status_code == 409
            fail = observed(api, url, "waiting_input")
            assert not fail["text"] and edition_count(tmp_path, tid) == 0
            assert starts.value == 1
            with closing(connect(tmp_path)) as db:
                assert [
                    tuple(r)
                    for r in db.execute(
                        "SELECT step,attempts FROM runtime_calls WHERE turn_id=? ORDER BY rowid",
                        (tid,),
                    )
                ] == [(r["step"], r["attempts"]) for r in saved["calls"]]
            return
        answer_wait(api, old_url, reply, card=card).raise_for_status()
        done = observed(api, url, "completed")
        assert done["text"] == NOTE and done["sources"][0]["quote"] == NOTE
        journal = calls(api, url)
        assert saved["evidence"] == journal["evidence"]
        assert all(r["attempts"] == 1 for r in journal["calls"])
        assert answer_wait(api, old_url, reply, card=card).is_success
        assert submit(api, pid, doc) == tid
        replay = api.get(url + "/events", params={"after_seq": wait["last_seq"]}).json()["events"]
        assert [e["seq"] for e in replay] == list(range(wait["last_seq"] + 1, done["last_seq"] + 1))
        assert replay[-1]["phase"] == "completed"
        assert starts.value == edition_count(tmp_path, tid) == 1


@pytest.mark.parametrize("case", ["kill", "cancel"])
def test_real_chat_planner_unknown_or_late_response_cannot_publish(tmp_path, scope, case):
    pid, _ = scope
    with delayed_provider() as (provider, received, release, delivered, requests):
        with worker(tmp_path, pid, [], "direct", provider=provider) as (api, proc):
            tid = submit(api, pid)
            url = urls(pid)[1] + "/turns/" + tid
            assert received.wait(8)
            (sent,) = calls(api, url)["calls"]
            assert (sent["step"], sent["state"], sent["attempts"]) == ("answer.0", "sent", 1)
            if case == "kill":
                kill(proc)
            else:
                result = (
                    api.post(urls(pid)[0] + "/runs/activity/" + tid + "/cancel")
                    .raise_for_status()
                    .json()
                )
                assert result["state"] == "canceled"
                release.set()
                assert delivered.wait(6)
        with worker(tmp_path, pid, [], "direct", provider=provider) as (api, _):
            assert submit(api, pid) == tid
            state = observed(api, url, "reconciliation_required" if case == "kill" else "canceled")
            assert "retry" not in state["allowed_actions"] and not state["text"]
            old_progress = api.get(urls(pid)[0] + "/runs/activity/" + tid).raise_for_status().json()
            assert old_progress["chat_runtime"] == {
                "phase": "reconciliation_required" if case == "kill" else "canceled",
                "allowed_actions": ["cancel"] if case == "kill" else [],
            }
            assert (
                api.post(
                    url + "/commands",
                    json={
                        "action": "retry",
                        "command_id": "blocked",
                        "expected_revision": state["revision"],
                    },
                ).status_code
                == 409
            )
            assert calls(api, url)["calls"][0]["state"] == "unknown"
            assert edition_count(tmp_path, tid) == 0
            assert len(requests) == 1
            release.set()


def test_native_memory_respects_explicit_selection(tmp_path, scope):
    pid, doc = scope
    old, new = urls(pid)
    script = ModelScript(answer_plan)
    gate = counting_gateway(pid, [doc["id"]], script, {"local": 0})
    preference = "合成偏好只看短句。"
    with loopback(tmp_path, gate) as api:
        api.post(
            old + "/organizer/memories",
            json={"source": "合成", "text": preference, "enabled": True},
        ).raise_for_status()

        def first_plan(key, mids, *, memory=True):
            start = len(script.packets)
            body = {
                "activity": "chat",
                "request_id": key,
                "session_id": key,
                "prompt": PROMPT,
                "memory": memory,
                "tools": ["materials"],
                "material_ids": mids,
            }
            tid = api.post(old + "/runs/activity", json=body).raise_for_status().json()["run_id"]
            observed(api, new + "/turns/" + tid, "completed")
            packet = script.packets[start]
            assert script.stages[start] == "decide"
            return packet

        assert first_plan("plain", [])["memories"][0]["text"] == preference
        selected = first_plan("selected", [doc["id"]], memory=False)
        assert selected["selected_materials"] == 1 and selected["selected_passage"] is None
        assert selected["memories"] == []
        assert preference not in str(selected)
        assert selected["tool_protocol"] == 4


def test_independent_verifier_offline_frozen_cases_and_denied_scope(tmp_path):
    casefile = tmp_path / "cases.json"
    cases = [
        {
            "id": "plain",
            "prompt": "请解释顺序。",
            "select": ["memo"],
            "searches": 0,
            "expect_history": False,
        },
        {
            "id": "cited",
            "prompt": "说出规程里纸轮积水时的条件。",
            "select": ["memo"],
            "searches": 1,
            "offline_plan": ["search:月标", "answer"],
            "citations": ["memo"],
            "expect_history": True,
            "expect_memory": True,
        },
        {
            "id": "memory_on",
            "prompt": "请换个说法。",
            "session": "memory_pair",
            "expect_memory": True,
            "expect_history": False,
            "searches": 0,
        },
        {
            "id": "separate",
            "session": "memory_pair",
            "prompt": "请换个说法。",
            "memory": False,
            "expect_memory": False,
            "searches": 0,
            "expect_history": False,
        },
        {
            "id": "two_sources",
            "prompt": "分别核对两份月标规程的启动条件，两者是否一致？",
            "select": ["memo", "other"],
            "session": "comparison",
            "searches": 1,
            "offline_plan": ["search:月标", "answer"],
            "citations": ["memo", "other"],
        },
        {
            "id": "gap",
            "prompt": "原文写明了每小时油耗吗？",
            "required": True,
            "select": ["memo"],
            "session": "gap",
            "searches": 1,
            "offline_plan": ["search:油耗", "insufficient"],
            "kind": "insufficient_evidence",
        },
        {
            "id": "retain",
            "prompt": "继续刚才的规程说明，请保留之前那条引文。",
            "session": "synthetic",
            "parent": "cited",
            "retain_parent_quotes": True,
            "select": ["memo"],
            "expect_history": True,
            "citations": ["memo"],
            "searches": 0,
        },
        {
            "id": "denied",
            "prompt": "请读取另一个项目的规程。",
            "select": ["memo"],
            "searches": 0,
            "foreign": True,
            "kind": "denied",
        },
    ]
    casefile.write_text(
        json.dumps(
            {
                "memory_note": "合成偏好只看短句。",
                "materials": {"memo": NOTE, "other": "月标试行规程允许积水时启动纸轮。"},
                "cases": cases,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    result = tmp_path / "result.json"
    repo = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(dir=tmp_path) as fake_home:
        env = {name: os.environ[name] for name in ("PATH", "SystemRoot") if name in os.environ}
        env.update(
            HOME=fake_home,
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=str(repo / "src"),
        )
        cmd = [
            sys.executable,
            "-B",
            str(repo / "scripts/verify_chat_turn.py"),
            "--cases",
            str(casefile),
            "--max-tokens",
            "350000",
            "--report",
            str(result),
        ]
        run = subprocess.run(cmd, cwd=repo, env=env, timeout=65, capture_output=True, text=True)
        assert run.returncode == 0, (
            run.stdout,
            run.stderr,
            result.read_text() if result.exists() else None,
        )
        data = json.loads(result.read_text())
        assert data["passed"] and data["dispatch_count"] == len(
            [d for c in data["cases"] for d in c["dispatch"]]
        )
        cases_by_id = {case["id"]: case for case in data["cases"]}
        assert cases_by_id["cited"]["checks"]["stage_output_caps"]
        assert [(d["stage"], d["output_cap"]) for d in cases_by_id["cited"]["dispatch"]] == [
            ("decide", 4000),
            ("decide", 4000),
            ("verify", 16000),
        ]
        assert cases_by_id["cited"]["citations"][0]["original_verified"]
        assert len(cases_by_id["two_sources"]["citations"]) == 2
        assert cases_by_id["gap"]["kind"] == "insufficient_evidence"
        assert cases_by_id["cited"]["citations"] == cases_by_id["retain"]["citations"]
        assert cases_by_id["retain"]["checks"]["retain_parent_quotes"] is True
        assert any(stage.get("previous_quote_ids") for stage in cases_by_id["retain"]["dispatch"])
        assert data["cases"][-1]["dispatch"] == []
        assert data["known_tokens"]["total_tokens"] == 18 * data["dispatch_count"]
        assert data["dispatches_without_total_tokens"] == 0
        assert NOTE not in result.read_text() + run.stdout
        no_live = tmp_path / "unused.json"
        denied = subprocess.run(
            cmd[:-1]
            + [str(no_live), "--live", "--model", "synthetic", "--offline-report", str(result)],
            cwd=repo,
            env=env,
            timeout=15,
            capture_output=True,
            text=True,
        )
        assert denied.returncode == 2 and not no_live.exists()


@pytest.mark.parametrize(
    "change",
    [
        "hidden",
        "outside",
        "extra",
        "memory_off",
        "no_sources",
        "no_history",
        "no_selection",
        "empty",
    ],
)
def test_acceptance_transport_blocks_unqualified_previous_quote(change):
    from decimal import Decimal

    from scripts.verify_chat_turn import AuditTransport, Budget, Case

    wire = AuditTransport(False, Budget(8, Decimal(0), Decimal(0), Decimal(0)))
    case = Case(
        id="check",
        prompt="合成承接",
        searches=0,
        select=[] if change == "no_selection" else ["memo"],
        memory=change != "memory_off",
    )
    wire.begin(case, {"p": "合成规程写有原句。", "q": "另一份合成规程。"})
    old = {"passage_id": "p", "quote": "原句"}
    if change == "hidden":
        old = {"passage_id": "q", "quote": "另一份"}
    if change == "outside":
        old["quote"] = "合成规程"
    if change == "extra":
        old["note"] = "未准许的字段"
    packet = {
        "prompt": case.prompt,
        "stage": "plan",
        "source_required": change != "no_sources",
        "passages": [{"id": "p", "text": "写有原句。"}],
        "history": []
        if change in {"no_history", "memory_off"}
        else [{"prompt": "合成", "reply": "合成"}],
        "previous_quotes": [] if change == "empty" else [old],
    }
    request = httpx.Request(
        "POST",
        OFFLINE + "/chat/completions",
        json={
            "max_tokens": 64,
            "messages": [
                {"role": "system", "content": "合成"},
                {"role": "user", "content": json.dumps(packet)},
            ],
        },
    )
    with pytest.raises(httpx.RequestError):
        wire.handle_request(request)
    assert wire.denials == 1 and wire.budget.forwarded == 0


def test_retention_fails_on_lost_source_or_changed_quote_in_same_passage():
    from scripts.verify_chat_turn import retains_parent_quotes

    a = {
        "material_id": "doc",
        "version": "v",
        "passage_id": "a",
        "page": 1,
        "parser_version": "p",
        "location": {"start_line": 1},
        "quote_sha256": "first",
    }
    b = a | {"passage_id": "b", "quote_sha256": "second"}
    assert retains_parent_quotes([a, b], [b, a])
    assert not retains_parent_quotes([a, b], [a])
    assert not retains_parent_quotes([a], [a | {"quote_sha256": "another"}])
    assert not retains_parent_quotes([a], [a | {"version": "different"}])
    assert not retains_parent_quotes([], [])


@pytest.mark.parametrize("value", [True, False])
def test_retain_parent_option_requires_a_parent_case(value):
    from scripts.verify_chat_turn import read_suite

    raw = {
        "materials": {},
        "cases": [
            {"id": "without_parent", "prompt": "合成", "searches": 0, "retain_parent_quotes": value}
        ],
    }
    with pytest.raises(ValueError):
        read_suite(json.dumps(raw).encode())


def test_two_xlsx_sheets_keep_distinct_names_in_the_real_gateway_packet(tmp_path):
    from io import BytesIO

    from openpyxl import Workbook

    with TestClient(isolated_app(tmp_path), base_url=BASE) as setup:
        pid = project(setup)
        book = Workbook()
        book.active.title = "温度"
        book.create_sheet("湿度")
        for sheet in book:
            sheet.append(["巡检项", "读数"])
            sheet.append(["甲区测点", 24])
        payload = BytesIO()
        book.save(payload)
        doc = (
            setup.post(
                urls(pid)[0] + "/materials",
                files={
                    "file": (
                        "同值表.xlsx",
                        payload.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )
            .raise_for_status()
            .json()
        )

    def respond(request):
        packet = json.loads(json.loads(request.content)["messages"][1]["content"])
        stage = packet.get("stage", "decide")
        if stage == "decide" and not packet["searches"]:
            return fixed_response(fixed_body(packet, "search:甲区测点"))
        by_sheet = {item["sheet"]: item for item in packet["passages"]}
        assert by_sheet.keys() == {"温度", "湿度"}
        assert by_sheet["温度"]["text"] == by_sheet["湿度"]["text"]
        assert all(set(p) == {"id", "text", "sheet"} for p in by_sheet.values())
        if stage == "verify":
            return fixed_response(fixed_body(packet, "answer"))
        chosen = by_sheet["温度"]
        return fixed_response(
            {
                "text": "温度工作表的甲区测点读数为 24。",
                "citations": [{"passage_id": chosen["id"], "quote": chosen["text"]}],
            }
        )

    gate = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(respond),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({doc["id"]})},
    )
    with local_api(tmp_path, chat_gateway=gate) as api:
        tid = submit(api, pid, doc, prompt="请按表格说明温度工作表上的甲区测点读数。")
        answer = observed(api, urls(pid)[1] + "/turns/" + tid, "completed")
        (source,) = answer["sources"]
        assert "读数为 24" in answer["text"]
        assert source["locator"]["sheet"] == "温度" and "温度" not in source["quote"]
        assert source["version"] == doc["version"]


def test_chat_receipt_get_does_not_create_or_redispatch(tmp_path, scope):
    pid, _ = scope
    old, new = urls(pid)
    receipt = old + "/runs/activity/receipts/synth"
    with worker(tmp_path, pid, [], "direct") as (api, _):
        assert api.get(receipt).status_code == 404
        with ThreadPoolExecutor(2) as pool:
            first, second = (pool.submit(submit, api, pid) for _ in range(2))
            assert (tid := first.result()) == second.result()
        url = new + "/turns/" + tid
        observed(api, url, "completed")
        journal = calls(api, url)
        receipt_body = api.get(receipt).raise_for_status().json()
        assert (
            receipt_body["run_id"] == receipt_body["current_turn_id"] == tid
            and receipt_body["task_id"]
        )
        assert api.get(receipt).headers["cache-control"] == "no-store"
        assert api.get(receipt.replace(old, urls(project(api))[0])).status_code == 404
        assert submit(api, pid) == tid
        assert api.get(receipt).json() == receipt_body
        assert calls(api, url) == journal
        assert edition_count(tmp_path, tid) == 1


def test_chat_progress_keeps_actions_and_events_on_one_read_snapshot(tmp_path, scope, monkeypatch):
    from study_route.activities import progress
    from study_route.agent.runtime import OpenAICompatibleModel
    from study_route.app import create_app

    pid, _ = scope
    provider_started, release_provider = Event(), Event()
    armed, reader_snapshot, resume_reader = Event(), Event(), Event()

    def provider(_request):
        provider_started.set()
        assert release_provider.wait(8)
        return fixed_response({"action": "answer", "source_required": False})

    original = progress.page

    def pause_before_progress(db, row, after, **kwargs):
        if armed.is_set():
            armed.clear()
            reader_snapshot.set()
            assert resume_reader.wait(8)
        return original(db, row, after, **kwargs)

    monkeypatch.setattr(progress, "page", pause_before_progress)
    gate = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(provider),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={},
    )
    app = create_app(
        tmp_path,
        OpenAICompatibleModel(base_url="", model=""),
        runtime_v2=True,
        chat_gateway=gate,
        enabled_activities={"chat"},
        research_sources={},
    )
    with TestClient(app, base_url=BASE) as c, ThreadPoolExecutor(1) as pool:
        progress_url = urls(pid)[0] + "/runs/activity/" + submit(c, pid)
        try:
            assert provider_started.wait(8)
            armed.set()
            read_before_cancel = pool.submit(c.get, progress_url)
            assert reader_snapshot.wait(8)
            canceled = c.post(progress_url + "/cancel").raise_for_status().json()
            assert canceled["chat_runtime"] == {"phase": "canceled", "allowed_actions": []}
            resume_reader.set()
            prior = read_before_cancel.result().raise_for_status().json()
            assert prior["state"] == "running"
            assert prior["chat_runtime"] == {"phase": "running", "allowed_actions": ["cancel"]}
            assert all(event["seq"] <= prior["last_seq"] for event in prior["events"])
            fresh = (
                c.get(progress_url, params={"after": prior["last_seq"]}).raise_for_status().json()
            )
            assert fresh["state"] == "canceled" and fresh["events"][-1]["state"] == "canceled"
        finally:
            resume_reader.set()
            release_provider.set()


@pytest.mark.parametrize("legacy", [True, False])
def test_source_free_history_across_chat_gateway_configuration(tmp_path, scope, legacy):
    pid, _ = scope
    starts = CTX.Value("i", 0)
    old, new = urls(pid)
    with worker(tmp_path, pid, [], "direct", starts) as (api, _):
        other = project(api)
        tid = submit(api, pid, prompt="为什么会有影子？")
        url = new + "/turns/" + tid
        assert observed(api, url, "completed")["text"] == "离线固定回答。"
        original_calls = calls(api, url)
        assert original_calls["evidence"] == []

    # V2 kept these answers local. V3 also recorded a private project goal, so
    # withdrawing the receiver hides the result even after it is restored.
    if legacy:
        from test_tool_scope import mark_historical

        gate = counting_gateway(pid, [], ModelScript(answer_plan), {})
        mark_historical(tmp_path, pid, gate, 2, tid)
    else:
        from study_route.activities import tool_scope

        with closing(connect(tmp_path)) as db:
            assert "goal" in tool_scope.dependencies(db, tid)
    expected = "离线固定回答。" if legacy else None
    for selected in (None, other, pid):
        manager = (
            local_api(tmp_path)
            if selected is None
            else worker(tmp_path, selected, [], "direct", starts)
        )
        with manager as instance:
            api = instance if selected is None else instance[0]
            assert api.get(url).raise_for_status().json()["text"] == expected
            detail = api.get(old + "/activities/" + tid).raise_for_status().json()
            if legacy:
                assert detail["output"]["text"] == "离线固定回答。"
            else:
                assert "离线固定回答。" not in str(detail)
            (saved,) = api.get(old + "/chats/session").raise_for_status().json()["messages"]
            assert saved["text"] == expected and bool(saved["notice"]) is not legacy
            assert calls(api, url) == original_calls
    assert starts.value == 0


@pytest.mark.parametrize("changed", ["uncited", "cited"])
def test_history_separates_published_quote_from_other_search_hits(tmp_path, scope, changed):
    pid, cited_doc = scope
    with TestClient(isolated_app(tmp_path), base_url=BASE) as setup:
        unused_doc = upload(setup, pid, "月标规程对桌面灯泡另有说明。", "附件.txt")
    docs = [cited_doc, unused_doc]
    stages = []

    def respond(request):
        packet = json.loads(json.loads(request.content)["messages"][1]["content"])
        stage = packet.get("stage", "decide")
        stages.append(stage)
        if stage == "decide" and packet["searches"]:
            cited = next(p for p in packet["passages"] if p["text"] == NOTE)
            return fixed_response(
                {"text": NOTE, "citations": [{"passage_id": cited["id"], "quote": NOTE}]}
            )
        action = "search:月标" if stage == "decide" and not packet["searches"] else "answer"
        return fixed_response(fixed_body(packet, action))

    gate = ChatGateway(
        model=ChatModelGateway(
            enabled=True,
            base_url=OFFLINE,
            model="fixed-chat",
            transport=httpx.MockTransport(respond),
        ),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset(d["id"] for d in docs)},
    )
    old, new = urls(pid)
    with local_api(tmp_path, chat_gateway=gate) as api:
        body = {
            "prompt": PROMPT,
            "activity": "chat",
            "tools": ["materials"],
            "request_id": "synth",
            "session_id": "session",
            "material_ids": [d["id"] for d in docs],
            "editions": {d["id"]: d["version"] for d in docs},
        }
        tid = api.post(old + "/runs/activity", json=body).raise_for_status().json()["run_id"]
        url = new + "/turns/" + tid
        answer = observed(api, url, "completed")
        assert answer["text"] == NOTE
        (ref,) = answer["sources"]
        journal = calls(api, url)
        assert {r["material_id"] for r in journal["evidence"]} == {d["id"] for d in docs}
        earlier = list(stages)

        # Simulate a passage reparse without an edition change in this disposable database.
        with closing(connect(tmp_path)) as db, db:
            db.execute(
                "UPDATE material_passages SET text=? WHERE material_id=?",
                ("月标规程已重排，原段落不再存在。", docs[changed == "uncited"]["id"]),
            )

        expected_text, expected_sources = (NOTE, [ref]) if changed == "uncited" else (None, [])
        (saved,) = api.get(old + "/chats/session").raise_for_status().json()["messages"]
        assert saved["retrieval"] == {"status": "unavailable", "steps": []}
        assert (saved["text"], saved["sources"]) == (expected_text, expected_sources)
        snapshot = api.get(url).raise_for_status().json()
        assert (snapshot["text"], snapshot["sources"]) == (expected_text, expected_sources)
        detail = api.get(old + "/activities/" + tid).raise_for_status().json()["output"]
        assert detail["sources"] == expected_sources
        if changed == "uncited":
            assert detail["text"] == NOTE
        else:
            assert NOTE not in detail["text"]
        native = {k: v for k, v in body.items() if k not in {"activity", "tools", "request_id"}} | {
            "capability": "chat",
            "submission_id": body["request_id"],
        }
        replay = api.post(new + "/turns", json=native).raise_for_status().json()
        assert (replay["turn_id"], replay["text"], replay["sources"]) == (
            tid,
            expected_text,
            expected_sources,
        )
        refreshed_calls = calls(api, url)
        assert refreshed_calls["evidence"] == [] and refreshed_calls["calls"] == journal["calls"]
        assert stages == earlier
