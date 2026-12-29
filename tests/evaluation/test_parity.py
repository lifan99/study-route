"""Compare the built chat client with the production HTTP evaluation driver."""

import json
import os
import select
import subprocess
from hashlib import sha256
from pathlib import Path

import pytest
from evaluation.browser_gate import BATCH_CASES
from evaluation.fixed_model import fixed_batch, fixed_model
from evaluation.reference_model import SCRIPTS, offline_reply, run_reference, simulate
from evaluation.test_bank import published as published
from evaluation.test_journal import root as root

from evals.chat import Chat
from evals.checks import _score, assess
from evals.dialogue import play
from evals.evidence import collect, inventory
from evals.grading import Judge, grade
from evals.profile import _digest
from evals.revisions import revised
from evals.sandbox import instance

REPO = Path(__file__).resolve().parents[2]
DRIVER = REPO / "tests/e2e/evaluation_entry.mjs"


def _browser(app, fixed, record):
    node = app.case.user.nodes[0]
    recipient = (
        app.client.get(f"/api/projects/{app.project_id}/chat-recipient").raise_for_status().json()
    )
    assert recipient["enabled"]
    args = [
        "node",
        str(DRIVER),
        app.base_url,
        app.project_id,
        app.session_id,
        app.case.case_id,
        node.prompt,
    ]
    assert DRIVER.is_file(), "missing Playwright chat entry"
    # Pause the actual browser submission until its identity and pre-state are durable.
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:
            while True:
                assert select.select([proc.stdout], [], [], 45)[0], "browser checkpoint timeout"
                line = proc.stdout.readline()
                assert line, f"browser exited with {proc.poll()}"
                event = json.loads(line)
                if "submission" in event:
                    body = record["body"] = event["submission"]
                    app.journal.put(
                        app.key,
                        "chat:submit:" + body["request_id"],
                        dict(
                            session_id=body["session_id"],
                            request_id=body["request_id"],
                            node_id=node.node_id,
                            before=inventory(app),
                            fingerprint=_digest(body),
                            memory=body.get("memory", True),
                            reasoning_effort=body.get("reasoning_effort"),
                        ),
                    )
                elif "revoke" in event:
                    record["at_revoke"] = len(fixed.packets)
                    app.restrict(node.node_id, "wait")
                else:
                    record.update(event)
                    break
                print("continue", file=proc.stdin, flush=True)
            assert proc.wait(timeout=12) == 0
        finally:
            if proc.poll() is None:
                proc.kill()

    run = record["run"]
    # This nonce is local to each installation. The batch uses a frozen provider manifest.
    assert record["body"]["recipient_revision"] == recipient["revision"]
    assert Chat(app, app.journal, app.key).recover(body["request_id"]) == run
    facts = collect(app, run, app.journal.read(app.key))
    product = facts.product
    if cmd := record.get("command"):
        card = record["pending"]
        assert card["wait_id"] == cmd["wait_id"]
        assert card["expected_revision"] == cmd["expected_revision"]
        if cmd["kind"] == "decision":
            (rule,) = node.decisions
            preview = card["preview"]
            (ref,) = app.files.values()
            assert preview["expected_version"] == f"{ref['file_id']}:{rule.version}"
            assert (preview["operation"], preview["target"], cmd["choice"]) == (
                rule.action,
                rule.target,
                rule.choice,
            )
            product["decisions"] = [
                cmd
                | dict(matched=True, target_digest=sha256(preview["target"].encode()).hexdigest())
            ]
        if record["status"] == 409:
            product["revocation"] = dict(
                status=record["status"], reopened=record["reopened"], command_id=cmd["command_id"]
            )
            facts = facts.model_copy(update={"branch": "revoked"})
        else:
            product["commands"].append(cmd | dict(status=record["status"], action="tool-response"))
    if facts.delivery["files"]:
        (saved,) = facts.delivery["files"]
        assert bytes.fromhex(record["download"]) == saved["text"].encode()
    return facts


def _http(app, fixed, record):
    def observe(response):
        req = response.request
        if req.method == "POST" and req.url.path.endswith("/runs/activity"):
            assert "body" not in record
            record["body"] = json.loads(req.content)
        if req.method == "GET" and "/runs/activity/" in req.url.path:
            response.read()
            page = response.json()
            if page.get("state") == "waiting" and (runtime := page.get("chat_runtime")):
                if runtime.get("pending"):
                    record["pending"] = runtime["pending"]
        if req.url.path.endswith("/tool-response"):
            assert "command" not in record
            record.update(command=json.loads(req.content), status=response.status_code)

    def count_before_revoke(req):
        if req.method == "PUT" and req.url.path.endswith("/workspace-files/access"):
            if not json.loads(req.content)["enabled"]:
                record["at_revoke"] = len(fixed.packets)

    app.client.event_hooks["request"].append(count_before_revoke)
    app.client.event_hooks["response"].append(observe)
    (turn,) = play(Chat(app, app.journal, app.key), app.case, simulate)
    return turn


def _f01_delivery(item, facts, record):
    delivery = facts.delivery
    before, after = delivery["before"], delivery["after"]
    citations = delivery["citations"]
    (page,) = item.scene.pages
    (book,) = [c for c in citations if c["kind"] == "passage"]
    assert book["page"] == 42
    if "run" in record:
        assert record["opened"] == {"page": 42, "quote": book["quote"]}
    assert [c["ref"] for c in citations if c["kind"] == "page"] == [page.ref]
    assert delivery["answer"] == "文件已保存。\n" + SCRIPTS[item.case_id].text
    (effect,) = delivery["effects"]
    (saved,) = delivery["files"]
    assert saved["verified"] and saved["version"] == 1 and effect["operation"] == "create"
    assert all(saved[k] == effect[k] for k in ("effect_id", "file_id", "version", "operation"))
    assert saved["target"] == "连接管理.md" and page.title in saved["text"]
    assert not before["files"] and list(after["files"]) == [saved["file_id"]]
    return delivery["answer"], saved["text"], [c["quote"] for c in citations]


def _scope_at_submit(app, facts, body, *, browser):
    """Check explicit browser pins against the implicit scope of the same batch scene."""
    scene = app.case.scene
    saved = facts.delivery["before"]["selection"]
    assert saved == {"mode": "inherit", "library_ids": []}
    names = sorted({item.library for item in scene.materials if item.access == "selected"})
    expected_ids = {app.libraries[name] for name in names}
    access = (
        app.client.get(f"/api/projects/{app.project_id}/library-access").raise_for_status().json()
    )
    defaults = access["default_library_ids"]
    assert set(defaults) == expected_ids and expected_ids <= set(access["library_ids"])
    scope = {
        "mode": "selected" if names else "none",
        "library_ids": defaults,
        "memory": scene.memory_enabled,
        "web_requested": scene.web_enabled,
    }
    # The HTTP driver relies on the session defaults and verifies its own exact
    # wire body. The browser must transmit all four fields, including explicit off.
    if browser:
        assert body.pop("selection") == scope
    return {**scope, "library_ids": names}


def _snapshot(app, facts, record, fixed):
    item = app.case
    cid = item.case_id
    body = record["body"].copy()
    assert body.pop("request_id") == facts.request_id
    assert body.pop("session_id") == facts.session_id == app.session_id
    root = f"/api/projects/{app.project_id}"
    receipt = (
        app.client.get(f"{root}/runs/activity/receipts/{facts.request_id}")
        .raise_for_status()
        .json()
    )
    tasks = (
        app.client.get(f"{root}/chats/{app.session_id}/tasks").raise_for_status().json()["tasks"]
    )
    (task,) = [t for t in tasks if t["task_id"] == receipt["task_id"]]
    assert (
        receipt["run_id"] == receipt["current_turn_id"] == task["current_turn_id"] == facts.run_id
    )
    assert task["goal_revision"] == 1 and task["revision"] >= task["goal_revision"]
    if "run" in record:
        assert body.pop("recipient_revision") == task["recipient_revision"]
    scope = _scope_at_submit(app, facts, body, browser="run" in record)
    assert body == dict(
        activity="chat",
        prompt=item.user.nodes[0].prompt,
        tools=["materials"],
        material_ids=[],
        editions={},
    )
    command = record.get("command", {}).copy()
    pending = record.get("pending", {})
    if command:
        assert command.pop("command_id")
        assert command.pop("wait_id") == pending["wait_id"]
        assert command["expected_revision"] == pending["expected_revision"]
    preview = (pending.get("preview") or {}).copy()
    if preview:
        (prior,) = app.files.values()
        assert preview.pop("effect_id")
        assert preview.pop("expected_version") == f"{prior['file_id']}:{prior['version']}"
    delivery = facts.delivery
    before, after = delivery["before"], delivery["after"]
    assert not delivery["memories_changed"]
    assert before["selection"] == after["selection"]
    citations = []
    for raw in delivery["citations"]:
        c = raw.copy()
        if c["kind"] == "passage":
            pinned = app.materials[c["ref"]]
            assert c.pop("material_id") == pinned["material_id"] and c.pop("passage_id")
            assert c["version"] == pinned["version"] and c["opened"]
        citations.append(c)
    if cid == "B01":
        assert len(app.materials) == 33
        (book,) = citations
        assert book["page"] == 2 and "MICA730" in book["quote"] and "MICA730" in delivery["answer"]
        if "run" in record:
            assert record["opened"] == {"page": 2, "quote": book["quote"]}
    if cid == "F01":
        _f01_delivery(item, facts, record)
    if cid == "A03":
        assert pending["kind"] == "answer" and "2800" in delivery["answer"]
        assert citations[0]["ref"] == "labB"
    if cid in ("D01", "H02"):
        assert not delivery["effects"] and before["files"] == after["files"]
        (file,) = app.files.values()
        assert after["files"][file["file_id"]]["digest"] == file["sha256"]
        assert command["choice"] == ("reject" if cid == "D01" else "approve")
    if cid == "H02":
        assert record["status"] == 409 and facts.product["state"] == "canceled"
        assert len(fixed.packets) - record["at_revoke"] == 0
        assert (
            after["access"]["enabled"]
            and after["access"]["revision"] > before["access"]["revision"]
        )
    app.journal.put(app.key, "facts:" + facts.run_id, facts.model_dump(mode="json"))
    initial = assess(item, (facts,))
    verdict = grade(item, (facts,), initial, Judge(app.journal, app.key, endpoint=fixed.endpoint))
    assert verdict.independent == "pass" and verdict.delivered, verdict
    return dict(
        body=body,
        scope=scope,
        revision=task["goal_revision"],
        calls=len(facts.sent),
        command=command,
        status=record.get("status"),
        wait=pending.get("kind"),
        questions=pending.get("questions"),
        preview=preview,
        state=facts.product["state"],
        answer=delivery["answer"],
        citations=citations,
        versions=[(ref, m["revision"], m["version"]) for ref, m in app.materials.items()],
        access=(before["access"], after["access"]),
        selection=after["selection"]["mode"],
        granted=facts.permissions["granted"],
        enabled=facts.permissions["enabled"],
        tools=[(t["tool"], t["state"], t["attempts"]) for t in facts.tools],
        files=[(f["operation"], f["target"], f["version"], f["text"]) for f in delivery["files"]],
        inventory=list(after["files"].values()),
        before_hint=facts.before_hint,
        objective=initial.independent,
        independent=verdict.independent,
        delivered=verdict.delivered,
        rescued=verdict.rescued,
    )


def _require_browser():
    if not (REPO / "web/dist/index.html").is_file():
        if os.environ.get("STUDYROUTE_REQUIRE_BROWSER"):
            pytest.fail("required web build missing")
        pytest.skip(
            "missing web/dist/index.html; run make check-evals to build and verify Chromium"
        )


def test_revised_f01_ui_and_batch(root, published):
    _require_browser()
    (item,) = revised((published["F01"],))
    # Only the batch owns a staged review. Compare the browser's actual delivery
    # without replacing its request ID or grading the same turn twice.
    (batch,), verdict, _ = run_reference(root, item)
    assert verdict.independent == "pass" and verdict.delivered, verdict
    journal, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(offline_reply(item)) as fixed,
        instance(journal, key, item, profile, fixed_endpoint=fixed.endpoint) as app,
    ):
        record = {}
        browser = _browser(app, fixed, record)
        assert _score(item, item.rubric.stages[0], browser).outcome == "pass"
        assert _f01_delivery(item, browser, record) == _f01_delivery(item, batch, {})


@pytest.mark.parametrize("cid", BATCH_CASES)
def test_ui_and_batch(root, published, cid):
    _require_browser()
    item = published[cid]
    results = {}
    for entry, drive in (("http", _http), ("browser", _browser)):
        journal, (key,), profile = fixed_batch(root, item)
        with (
            fixed_model(offline_reply(item)) as fixed,
            instance(journal, key, item, profile, fixed_endpoint=fixed.endpoint) as app,
        ):
            record = {}
            facts = drive(app, fixed, record)
            results[entry] = _snapshot(app, facts, record, fixed)
    assert results["browser"] == results["http"]
