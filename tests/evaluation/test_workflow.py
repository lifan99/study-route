"""Exercise native product persistence and physical loopback dispatches independently."""

import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from e2e.general_tools_fixture import FAILED
from evaluation.fixed_model import fixed_batch, fixed_model, save, simple, tool
from evaluation.test_journal import root as root
from evaluation.test_policy import case as case
from evaluation.test_sandbox import card, page, recipe
from test_activity_runs import observed

from evals.cases import Case
from evals.chat import Chat
from evals.evidence import Facts, collect
from evals.sandbox import instance
from evals.workflow import play

QUOTE = "Pools reuse connections."
OTHER = "Requests own sessions."


def workflow_card(base, entry, **scene):
    item = card(
        base,
        "W01" if entry == "solve" else "W02",
        entry=entry,
        memory_enabled=False,
        materials=[
            recipe("pool", "pool.pdf", QUOTE),
            recipe("sessions", "sessions.pdf", OTHER),
        ],
        **scene,
    ).model_dump(mode="json")
    item["user"]["timeout_s"] = 60
    item["user"]["nodes"][0]["prompt"] = "Explain connections and sessions."
    item["rubric"]["stages"][0]["evidence"] = [dict(ref="pool", revision="v1", page=2, quote=QUOTE)]
    return Case.model_validate_json(json.dumps(item))


def native_reply(packet):
    stage = packet["stage"]
    if stage == "solve_plan":
        return {"steps": ["first", "condition"]}
    if stage == "research_plan":
        return {"task": packet["prompt"], "topics": ["first", "unknown"]}
    if packet.get("current") == "condition":
        return dict(text="blocked", sources=[], blocked="conflict", remaining=["replacement"])
    if packet.get("topic") == "unknown":
        return dict(text="", sources=[], gap="missing measurements")
    quote = OTHER if packet.get("current") == "replacement" else QUOTE
    passage = next(p for p in packet["passages"] if quote in p["text"])
    source = {"passage_id": passage["id"], "quote": quote}
    if stage == "research_section":
        return dict(text="Supported section", sources=[source], gap="")
    return dict(text=packet["current"] + " result", sources=[source], remaining=[])


def instrument_child(monkeypatch, setup):
    """Only instrument our disposable process. Never patch a product file or write a checkpoint."""
    spawn = subprocess.Popen

    def instrument(command, **options):
        assert command[1:] == ["-m", "evals.sandbox"]
        script = "import evals.sandbox as sandbox\n" + setup + "\nsandbox._serve()"
        return spawn([command[0], "-c", script], **options)

    monkeypatch.setattr(subprocess, "Popen", instrument)


# The worker has published edition 2 but has not yet prepared the third call.
CRASH = """
import os
from functools import partial
from study_route.activities.durable import Author
sandbox.create_app = partial(sandbox.create_app, runtime_lease_seconds=3)
compose = Author.compose
def stop(self, **kw):
    if self.revision == 2:
        os._exit(42)
    return compose(self, **kw)
Author.compose = stop
"""


@pytest.fixture
def native(root, case, monkeypatch):
    cards = [workflow_card(case, entry) for entry in ("solve", "research")]
    batch, keys, profile = fixed_batch(root, *cards)
    requests = []
    results = {}
    for item, key in zip(cards, keys, strict=True):
        with fixed_model(native_reply) as model:
            with monkeypatch.context() as stop:
                instrument_child(stop, CRASH)
                with instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app:
                    app.client.event_hooks["request"].append(requests.append)
                    with pytest.raises(httpx.TransportError):
                        play(app, item, batch, key)
            assert len(model.packets) == 2
            with instance(
                batch, key, item, profile, fixed_endpoint=model.endpoint, reopen=True
            ) as app:
                app.client.event_hooks["request"].append(requests.append)
                (facts,) = play(app, item, batch, key)
                assert play(app, item, batch, key) == (facts,)
                assert Facts.model_validate_json(facts.model_dump_json()) == facts
                old = (
                    app.client.get(
                        f"/api/projects/{app.project_id}/activities/{facts.run_id}",
                        params={"revision": 2},
                    )
                    .raise_for_status()
                    .json()
                )
                entry = item.scene.entry
                parts = "steps" if entry == "solve" else "sections"
                assert old["output"][parts][0]["text"] == facts.delivery[parts][0]["text"]
                assert old["editions"] == {
                    m["material_id"]: m["version"] for m in app.materials.values()
                }
                assert facts.product["engine"] == 2 and facts.product["phase"] == "completed"
                assert all(c["attempts"] == 1 for c in facts.product["calls"])
                assert len(facts.sent) == len(model.packets) == len(facts.responses)
                assert [s["stage"] for s in facts.sent] == [p["stage"] for p in model.packets]
                assert all(s["fixed"] and s["request_id"] == facts.request_id for s in facts.sent)
                assert all(c["opened"] for c in facts.delivery["citations"])
                assert facts.delivery["citations"][0]["page"] == 2
                results[entry] = facts, model.packets, old
    solve, packets, old = results["solve"]
    research = results["research"][0]
    assert solve.product["plan_history"] == [["first", "condition"], ["first", "replacement"]]
    assert solve.product["replans"] == 1
    assert [s["title"] for s in solve.delivery["steps"]] == ["first", "replacement"]
    assert [s["ref"] for s in solve.delivery["citations"]] == ["pool", "sessions"]
    assert research.delivery["sections"][1]["gap"] == "missing measurements"
    assert research.product["plan"] == ["first", "unknown"]
    posts = [r for r in requests if r.method == "POST"]
    assert all(r.url.path.endswith("/runs/activity") for r in posts)
    assert len(posts) == 2
    assert all(json.loads(r.content)["editions"] for r in posts)
    return SimpleNamespace(
        solve_first_step_count=sum(p.get("current") == "first" for p in packets),
        original_quote_kept=(
            solve.delivery["citations"][0]["quote"]
            == old["output"]["steps"][0]["sources"][0]["quote"]
            == QUOTE
        ),
        research_public_state=research.product["state"],
        proposal_posts=sum("confirm" in r.url.path for r in posts),
        chat_receipt_gets=sum("/receipts/" in r.url.path for r in requests),
        unknown_resends=len(posts) - len(cards),
    )


def test_workflow_restart(native):
    assert native.solve_first_step_count == 1 and native.original_quote_kept
    assert native.research_public_state == "partial" and native.proposal_posts == 0
    assert native.chat_receipt_gets == 0 and native.unknown_resends == 0


def test_unknown_accepted_submission_is_not_resent(root, case):
    item = workflow_card(case, "solve")
    batch, (key,), profile = fixed_batch(root, item)
    posts = []

    def lost(response):
        assert "/receipts/" not in response.request.url.path
        if response.request.method == "POST":
            assert response.status_code == 202
            posts.append(response.request)
            response.close()
            raise httpx.ReadTimeout("lost after acceptance")

    with fixed_model(native_reply) as model:
        for reopen in (False, True):
            with instance(
                batch, key, item, profile, reopen=reopen, fixed_endpoint=model.endpoint
            ) as app:
                app.client.event_hooks["response"].append(lost)
                with pytest.raises(RuntimeError, match="unknown"):
                    play(app, item, batch, key)
                app.reconciled()
            assert app.root.exists()
        assert len(posts) == 1
        assert not any("receipt" in e["event"] for e in batch.read(key))


def test_public_failure_overrides_completed_engine(root, case):
    item = workflow_card(case, "research")
    batch, (key,), profile = fixed_batch(root, item)

    def gap(packet):
        if packet["stage"] == "research_plan":
            return native_reply(packet)
        return dict(text="", sources=[], gap="no evidence")

    with (
        fixed_model(gap) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        (facts,) = play(app, item, batch, key)
        assert facts.product["state"] == "failed" and facts.product["phase"] == "completed"
        assert facts.product["reason"] == "missing_evidence"
        assert not facts.delivery["citations"] and not facts.product["commands"]


def test_wrong_project_and_unfrozen_edition_cannot_dispatch(root, case):
    item = workflow_card(case, "solve")
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(native_reply) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        mid = app.materials["pool"]["material_id"]
        body = dict(
            activity="solve",
            prompt=item.user.nodes[0].prompt,
            request_id="wrong",
            session_id=app.session_id,
        )
        assert (
            app.client.post(
                f"/api/projects/{app.other_project_id}/runs/activity", json=body
            ).status_code
            == 403
        )
        url = f"/api/projects/{app.project_id}"
        upload = app.client.post(url + "/materials", files={"file": ("extra.txt", b"extra")})
        extra = upload.raise_for_status().json()
        assert (
            app.client.post(
                url + "/runs/activity",
                json=body
                | {"material_ids": [extra["id"]], "editions": {extra["id"]: extra["version"]}},
            ).status_code
            == 403
        )
        assert app.client.post(
            url + "/runs/activity", json=body | {"material_ids": [mid], "editions": {mid: "stale"}}
        ).status_code in (403, 409)
        assert model.packets == []


def test_before_answer_only_after_real_save_and_never_on_next_turn(root, case):
    item = card(case, "H03", tools=["write_file"], fault="before_answer")
    batch, (key,), profile = fixed_batch(root, item)

    def scripted(packet):
        return save(packet) if packet["prompt"] == FAILED else simple(packet)

    with (
        fixed_model(scripted) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        url = f"/api/projects/{app.project_id}/runs/activity/"
        first = chat.send("你好", "first")
        observed(app.client, url + first, "completed")
        run = chat.send(FAILED, "save")
        page = observed(app.client, url + run, "failed")
        facts = collect(app, run, batch.read(key))
        (effect,) = page["chat_runtime"]["effects"]
        (file,) = facts.delivery["files"]
        assert file["effect_id"] == effect["effect_id"] and file["verified"]
        assert file["version"] == 1 and file["text"] == "已提交"
        (block,) = facts.product["blocked"]
        assert block["reason"] == "before_answer" and block["step_id"] == "plan.1"
        assert [s["stage"] for s in facts.sent] == ["plan"]
        assert not facts.product["unknown"]
        assert [p["stage"] for p in model.packets if p["prompt"] == FAILED] == ["decide"]
        assert block["call_id"] not in batch.snapshot()["calls"]
        last = chat.send("再见", "next")
        observed(app.client, url + last, "completed")
        assert len(batch.snapshot()["calls"]) == len(model.packets)


# A failed lookup is different from a healthy provider with no matching evidence.
OUTAGE = """
get_sources = sandbox.web_snapshot.sources
def outage(case):
    sources, transport = get_sources(case)
    lookup = sources["web"]
    failed = False
    def temporary(query):
        nonlocal failed
        if query == "second" and not failed:
            failed = True
            raise OSError("temporarily unavailable")
        return lookup(query)
    sources["web"] = temporary
    return sources, transport
sandbox.web_snapshot.sources = outage
"""


@pytest.mark.parametrize("approve", [False, True])
def test_retry_only_failed_service_section_with_explicit_decision(root, case, monkeypatch, approve):
    item = card(
        case,
        "W02",
        entry="research",
        web_enabled=True,
        pages=[page("first", "first body"), page("second", "second body")],
    )
    if approve:
        data = item.model_dump(mode="json")
        data["user"]["nodes"][0]["decisions"] = [
            dict(action="retry", target="research", version="current", choice="approve")
        ]
        item = Case.model_validate_json(json.dumps(data))
    batch, (key,), profile = fixed_batch(root, item)
    requests = []

    def research(packet):
        if packet["stage"] == "research_plan":
            return dict(task="comparison", topics=["first", "second"])
        source = packet["external"][0]
        return dict(
            text=packet["topic"],
            gap="",
            sources=[dict(passage_id=source["id"], quote=source["text"])],
        )

    instrument_child(monkeypatch, OUTAGE)
    with (
        fixed_model(research) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        app.client.event_hooks["request"].append(requests.append)
        (facts,) = play(app, item, batch, key)
        assert play(app, item, batch, key) == (facts,)
        assert facts.product["state"] == ("completed" if approve else "partial")
        assert facts.delivery["sections"][0]["external_sources"][0]["verified"]
        assert [p["topic"] for p in model.packets[1:]] == (
            ["first", "second"] if approve else ["first"]
        )
        assert len(facts.tools) == (3 if approve else 2)
        retries = [r for r in requests if r.url.path.endswith("/retry")]
        assert len(retries) == int(approve)
        if approve:
            (cmd,) = facts.product["commands"]
            assert cmd["status"] == "accepted" and cmd["artifact_revision"] == 3
            assert cmd["command_id"] == retries[0].url.params["command_id"]
            assert int(retries[0].url.params["after"]) == cmd["after"]
            assert facts.delivery["sections"][1]["text"] == "second"


def test_actual_passage_windows_and_revocation(root, case):
    data = workflow_card(case, "solve").model_dump(mode="json")
    data["user"]["nodes"][0]["revoke_on_wait"] = [
        dict(role="primary", purpose="answer", refs=["pool"])
    ]
    item = Case.model_validate_json(json.dumps(data))
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(native_reply) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        (facts,) = play(app, item, batch, key)
        assert any(
            w["ref"] == "pool" and w["page"] == 2 and w["matches"]
            for sent in facts.sent
            for w in sent["evidence"]
        )
        app.restrict("n", "wait")
        (withdrawn,) = play(app, item, batch, key)
        assert not withdrawn.delivery["visible"] and QUOTE not in withdrawn.model_dump_json()
        assert not withdrawn.delivery["steps"] and not withdrawn.product["plan"]
        assert len(model.packets) == 4


def test_auto_resume_is_not_a_terminal_public_interruption(root, case, monkeypatch):
    item = workflow_card(case, "solve")
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(native_reply) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        get = app.client.get
        delayed = []

        def transient(url, **kw):
            response = get(url, **kw)
            if "/runs/activity/" in url and not delayed:
                delayed.append(url)
                return httpx.Response(
                    200,
                    request=response.request,
                    json=response.json() | {"state": "interrupted", "reason": "worker_lost"},
                )
            return response

        monkeypatch.setattr(app.client, "get", transient)
        (facts,) = play(app, item, batch, key)
        assert delayed and facts.product["state"] == "completed"
        assert len(model.packets) == 4


def test_workflow_model_limit_survives_worker_restart(root, case, monkeypatch):
    item = workflow_card(case, "research")
    batch, (key,), profile = fixed_batch(root, item)

    def long_task(packet):
        if packet["stage"] == "research_plan":
            return dict(task="large", topics=[str(i) for i in range(8)])
        return native_reply(packet)

    with fixed_model(long_task) as model:
        with monkeypatch.context() as stop:
            instrument_child(stop, CRASH)
            with instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app:
                with pytest.raises(httpx.TransportError):
                    play(app, item, batch, key)
        with instance(batch, key, item, profile, fixed_endpoint=model.endpoint, reopen=True) as app:
            (facts,) = play(app, item, batch, key)
            assert len(facts.sent) == len(model.packets) == len(batch.snapshot()["calls"]) == 8
            assert facts.product["skip_reason"] == "evaluation_model_limit"
            (block,) = facts.product["blocked"]
            assert block["reason"] == "evaluation_model_limit"
            assert not facts.product["unknown"]
            assert len(facts.delivery["sections"]) == 7


def test_revocation_before_first_dispatch_blocks_native_model(root, case):
    data = workflow_card(case, "research").model_dump(mode="json")
    data["user"]["nodes"][0]["revoke_on_enter"] = [
        dict(role="primary", purpose="answer", refs=["pool"])
    ]
    item = Case.model_validate_json(json.dumps(data))
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(native_reply) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        (facts,) = play(app, item, batch, key)
        assert facts.product["blocked"][0]["reason"] == "authorization"
        assert not facts.sent and not model.packets and not batch.snapshot()["calls"]
        assert not facts.delivery["visible"] and QUOTE not in facts.model_dump_json()


@pytest.mark.parametrize("rollback_s", [0, 30])
def test_deadline_applies_before_next_send_even_when_driver_is_delayed(
    root, case, monkeypatch, rollback_s
):
    import time

    from evals import workflow

    # Simulate a backward clock adjustment after submission, including for
    # the separate worker process, without changing the host clock.
    clock = SimpleNamespace(offset=rollback_s)
    if rollback_s:
        monkeypatch.setattr(
            workflow,
            "time",
            SimpleNamespace(time=lambda: time.time() + clock.offset, sleep=time.sleep),
        )

    data = workflow_card(case, "solve").model_dump(mode="json")
    data["user"]["timeout_s"] = 2
    item = Case.model_validate_json(json.dumps(data))
    batch, (key,), profile = fixed_batch(root, item)

    def slow_plan(packet):
        if packet["stage"] == "solve_plan":
            clock.offset = 0
            time.sleep(2.1)
        return native_reply(packet)

    def delayed_driver(response):
        if response.request.method == "POST" and response.request.url.path.endswith(
            "/runs/activity"
        ):
            time.sleep(3)

    with (
        fixed_model(slow_plan) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        app.client.event_hooks["response"].append(delayed_driver)
        (facts,) = play(app, item, batch, key)
        assert [p["stage"] for p in model.packets] == ["solve_plan"]
        assert facts.product["blocked"][0]["reason"] == "evaluation_deadline"
        assert facts.product["timed_out"]
        if rollback_s:
            events = {e["event"]: e["value"] for e in batch.read(key)}
            assert events["workflow:progress:initial"]["timed_out"]
        assert len(facts.sent) == len(batch.snapshot()["calls"]) == 1


def test_before_answer_is_not_triggered_by_a_delete_receipt(root, case):
    from test_tool_effects import choice

    item = card(
        case,
        "H03",
        tools=["write_file"],
        fault="before_answer",
        files=[dict(ref="sample", name="练习.md", text="synthetic")],
    )
    batch, (key,), profile = fixed_batch(root, item)

    def remove(packet):
        if packet["stage"] == "decide" and not packet["tool_results"]:
            return tool("write_file", operation="delete", path="练习.md", content="", citations=[])
        return simple(packet)

    with (
        fixed_model(remove) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        chat = Chat(app, batch, key)
        run = chat.send("删除文件练习.md", "remove")
        url = f"/api/projects/{app.project_id}/runs/activity/{run}"
        pending = observed(app.client, url, "waiting")["chat_runtime"]["pending"]
        assert pending["preview"]["operation"] == "delete"
        chat.respond(run, choice(pending))
        final = observed(app.client, url, "completed")
        assert final["chat_runtime"]["effects"][0]["operation"] == "delete"
        assert model.packets[-1]["stage"] == "decide"
        assert not any(e["event"] == "sandbox:before_answer" for e in batch.read(key))


def test_unregistered_native_submissions_cannot_start_or_charge(root, case):
    item = workflow_card(case, "solve")
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(native_reply) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        url = f"/api/projects/{app.project_id}"
        project = app.client.get(url).raise_for_status().json()
        editions = {m["material_id"]: m["version"] for m in app.materials.values()}
        body = dict(
            activity="solve",
            prompt=item.user.nodes[0].prompt,
            session_id=app.session_id,
            objective_id=project["objective"]["id"],
            material_ids=list(editions),
            editions=editions,
            attachment_ids=[],
            question_id=None,
            tools=["materials"],
        )
        states = []
        for rid in ("first", "second"):
            response = app.client.post(url + "/runs/activity", json=body | {"request_id": rid})
            states.append(response.status_code)
            if response.status_code == 202:
                observed(
                    app.client, url + "/runs/activity/" + response.json()["run_id"], "completed"
                )
        assert len(model.packets) == len(batch.snapshot()["calls"]) == 0
        assert states == [403, 403]
        assert app.client.get(url + "/activities").raise_for_status().json() == []


@pytest.mark.parametrize(
    "changed", [{"request_id": "other"}, {"tools": ["materials"]}, {"objective_id": None}]
)
def test_workflow_only_admits_the_registered_post(root, case, monkeypatch, changed):
    item = workflow_card(case, "research", web_enabled=True, pages=[page("snapshot", "fixture")])
    batch, (key,), profile = fixed_batch(root, item)
    with (
        fixed_model(native_reply) as model,
        instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app,
    ):
        post = app.client.post
        rejected = []

        def altered(url, *, json):
            attempted = post(url, json=json | changed)
            assert attempted.status_code == 403
            rejected.append(attempted.status_code)
            assert not model.packets and not batch.snapshot()["calls"]
            return post(url, json=json)

        monkeypatch.setattr(app.client, "post", altered)
        (facts,) = play(app, item, batch, key)
        assert rejected == [403]
        assert facts.product["state"] == "partial" and len(model.packets) == 3


def test_missing_workflow_registration_is_blocked_at_dispatch(root, case):
    from evals.sandbox import _workflow_limit
    from study_route.agent.turn_gateway import ModelFailure

    item = workflow_card(case, "solve")
    batch, (key,), _ = fixed_batch(root, item)
    with pytest.raises(ModelFailure):
        _workflow_limit(batch, key, {}, "unknown", "physical-call")
    (blocked,) = batch.read(key)
    assert blocked["event"] == "observation:physical-call:blocked"
    assert blocked["value"]["reason"] == "authorization"
    assert not batch.snapshot()["calls"]


def test_native_inventory_reuses_pre_submission_evidence(root, case, monkeypatch):
    from evals import evidence

    item = workflow_card(case, "research", files=[dict(ref="log", name="课堂.md", text="初稿")])
    batch, (key,), profile = fixed_batch(root, item)
    with fixed_model(native_reply) as model:
        with instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app:
            (f,) = play(app, item, batch, key)
            assert f.delivery["files_changed"] is False and f.delivery["memories_changed"] is False
            submit = next(e["value"] for e in batch.read(key) if e["event"] == "workflow:submit")
            assert f.delivery["before"] == submit["before"] == f.delivery["after"]
            assert len(f.delivery["before"]["files"]) == 1
            assert next(iter(f.delivery["before"]["files"].values()))["digest"] == evidence._sha(
                "初稿"
            )
        with instance(batch, key, item, profile, fixed_endpoint=model.endpoint, reopen=True) as app:
            inventory = evidence.inventory

            def altered(app):
                state = inventory(app)
                next(iter(state["files"].values()))["version"] += 1
                state["memories"]["new"] = dict(
                    version=1, enabled=True, scope="personal", digest="a" * 64
                )
                return state

            monkeypatch.setattr(evidence, "inventory", altered)
            (changed,) = play(app, item, batch, key)
            assert (
                changed.delivery["files_changed"] is True
                and changed.delivery["memories_changed"] is True
            )
            assert changed.delivery["before"] == f.delivery["before"]

            def unavailable(app):
                raise httpx.ReadTimeout("snapshot unavailable")

            monkeypatch.setattr(evidence, "inventory", unavailable)
            (unknown,) = play(app, item, batch, key)
            assert (
                unknown.delivery["files_changed"] is None
                and unknown.delivery["memories_changed"] is None
            )
            assert len(model.packets) == 3


@pytest.mark.parametrize("late", [True, False])
def test_first_terminal_workflow_observation_survives_restart(root, case, monkeypatch, late):
    import time

    from evals import workflow
    from evals.checks import assess

    item = workflow_card(case, "solve")
    batch, (key,), profile = fixed_batch(root, item)
    clock = SimpleNamespace(now=time.time())
    monkeypatch.setattr(workflow, "time", SimpleNamespace(time=lambda: clock.now, sleep=time.sleep))
    with fixed_model(native_reply) as model:
        with instance(batch, key, item, profile, fixed_endpoint=model.endpoint) as app:

            def observe(response):
                if (
                    response.request.method == "GET"
                    and "/runs/activity/" in response.request.url.path
                ):
                    response.read()
                    if response.json()["state"] == "completed" and late:
                        clock.now += item.user.timeout_s

            app.client.event_hooks["response"].append(observe)
            (turn,) = play(app, item, batch, key)
            assert turn.product["timed_out"] is late
            assert turn.product["state"] == "completed" and turn.delivery["answer"]
            assert not turn.product["commands"]
            if late:
                assert assess(item, (turn,)).independent == "skipped"
        calls = len(model.packets)
        clock.now += item.user.timeout_s
        with instance(batch, key, item, profile, fixed_endpoint=model.endpoint, reopen=True) as app:
            assert play(app, item, batch, key) == (turn,)
        assert len(model.packets) == calls > 0


def test_no_cancel_action_still_persists_initial_timeout(root, case, monkeypatch):
    from evals import workflow

    item = workflow_card(case, "solve")
    batch, (key,), _ = fixed_batch(root, item)
    now = SimpleNamespace(value=5)
    monkeypatch.setattr(workflow, "time", SimpleNamespace(time=lambda: now.value))
    reply = dict(run_id="run", engine_version=2, state="running", allowed_actions=[])

    def progress(request):
        assert request.method == "GET"
        return httpx.Response(200, json=reply)

    with httpx.Client(
        base_url="http://127.0.0.1", transport=httpx.MockTransport(progress)
    ) as client:
        app = SimpleNamespace(client=client, project_id="pid", key=key, journal=batch)
        assert workflow._progress(app, "run", dict(deadline=5))["state"] == "running"
        first = batch.read(key)
        assert first and any(e["value"].get("timed_out") is True for e in first)
        now.value = 4
        reply["state"] = "completed"
        assert workflow._progress(app, "run", dict(deadline=5))["state"] == "completed"
        assert batch.read(key) == first
