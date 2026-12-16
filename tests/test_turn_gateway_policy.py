"""Observe stage caps, durable debits and grant failures through the two public routes."""

from contextlib import closing
from threading import Event

import pytest
from fastapi.testclient import TestClient
from test_runtime_kernel import BASE, observed, project, urls
from test_turn_gateway_http import isolated_app as create_app

from study_route.activities.turn_tools import TurnGateway
from study_route.db import connect

REQUEST = {"capability": "gateway_acceptance", "submission_id": "one", "prompt": "合成灯号是什么？"}


class FixedModel:
    """The local fixture invokes the same admission and accounting hooks as the wire client."""

    enabled = True
    route_id = "local-fixed"

    def __init__(self):
        self.caps = []

    def answer(self, prompt, passages, *, max_tokens, before_send, on_usage):
        assert not passages
        before_send()
        self.caps.append(max_tokens)
        on_usage({"completion_tokens": 7, "total_tokens": 12})
        on_usage({"completion_tokens": 7, "total_tokens": 12})
        return {"text": "合成蓝灯。", "citations": []}


def ids(root):
    with TestClient(create_app(root), base_url=BASE) as client:
        return project(client), project(client)


@pytest.mark.parametrize(("stage", "turn", "sent"), [(41, 100, 41), (60, 23, 23), (20, 0, 0)])
def test_stage_limit_and_turn_reservation_are_independent(tmp_path, stage, turn, sent):
    pid, other = ids(tmp_path)
    model = FixedModel()
    gateway = TurnGateway(
        model=model,
        allowed_projects=frozenset({pid}),
        stage_output_tokens=stage,
        turn_output_tokens=turn,
    )
    with TestClient(
        create_app(tmp_path, runtime_v2=True, turn_gateway=gateway), base_url=BASE
    ) as c:
        old, new = urls(pid)
        assert c.post(urls(other)[1] + "/turns", json=REQUEST).status_code == 403
        tid = c.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"]
        url = new + "/turns/" + tid
        assert c.get(urls(other)[1] + "/turns/" + tid + "/calls").status_code == 404
        view = observed(c, url, "completed" if sent else "failed")
        assert model.caps == ([sent] if sent else [])
        ledger = c.get(url + "/calls").raise_for_status().json()
        assert ledger["evidence"] == []
        assert all(call["step"] != "search" for call in ledger["calls"])
        if sent:
            assert view["text"] == "合成蓝灯。"
            (call,) = ledger["calls"]
            assert (call["state"], call["attempts"], call["max_tokens"]) == ("completed", 1, sent)
            counts = c.get(old + "/runs/activity/" + tid).json()["usage"]
            assert call["usage"] == counts == {"completion_tokens": 7, "total_tokens": 12}
        else:
            assert view["reason"] == "budget_exhausted"
            assert all(call["attempts"] == 0 for call in ledger["calls"])
        assert (
            c.post(new + "/turns", json=REQUEST | {"material_ids": ["different"]}).status_code
            == 409
        )


@pytest.mark.parametrize("disabled", ["provider", "material_export"])
def test_restart_cannot_enlarge_the_original_send_grant(tmp_path, disabled):
    import httpx

    from study_route.agent.turn_gateway import ModelGateway

    pid, _ = ids(tmp_path)
    with TestClient(create_app(tmp_path), base_url=BASE) as setup:
        material = (
            setup.post(
                urls(pid)[0] + "/materials",
                files={"file": ("数据灯.txt", "合成数据灯在雨季发紫光。".encode(), "text/plain")},
            )
            .raise_for_status()
            .json()
        )
    selected = [material["id"]] if disabled == "material_export" else []
    sent = []

    def wire(request):
        sent.append(1)
        return httpx.Response(403)

    def app_at(enabled, granted):
        model = ModelGateway(
            enabled=enabled,
            base_url="http://127.0.0.1/v1",
            model="fixture",
            transport=httpx.MockTransport(wire),
        )
        gate = TurnGateway(
            model=model,
            allowed_projects=frozenset({pid}),
            model_materials={pid: frozenset(granted)},
        )
        return create_app(tmp_path, runtime_v2=True, turn_gateway=gate)

    # No lifespan means HTTP can commit admission while its worker is still stopped.
    with closing(TestClient(app_at(disabled != "provider", []), base_url=BASE)) as before:
        body = REQUEST | {"prompt": "合成数据灯在雨季发什么光？", "material_ids": selected}
        url = urls(pid)[1] + "/turns"
        tid = before.post(url, json=body).raise_for_status().json()["turn_id"]
    with TestClient(app_at(True, selected), base_url=BASE) as after:
        view = observed(after, url + "/" + tid, "failed")
        assert view["reason"] == ("model_disabled" if disabled == "provider" else "egress_denied")
        assert sent == []
        assert after.post(url, json=body).json()["turn_id"] == tid


@pytest.mark.parametrize(("searches", "models", "steps"), [(0, 1, []), (1, 0, ["search"])])
def test_tool_and_model_budgets_can_be_exhausted_separately(tmp_path, searches, models, steps):
    pid, _ = ids(tmp_path)
    with TestClient(create_app(tmp_path), base_url=BASE) as c:
        material = (
            c.post(
                urls(pid)[0] + "/materials",
                files={"file": ("计步.txt", "合成蓝环的宽度为七格。".encode(), "text/plain")},
            )
            .raise_for_status()
            .json()
        )
    model = FixedModel()
    mid = material["id"]
    gate = TurnGateway(
        model=model,
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({mid})},
        max_searches=searches,
        max_model_calls=models,
    )
    with TestClient(create_app(tmp_path, runtime_v2=True, turn_gateway=gate), base_url=BASE) as c:
        url = urls(pid)[1] + "/turns"
        tid = (
            c.post(url, json=REQUEST | {"prompt": "合成蓝环宽度是几格？", "material_ids": [mid]})
            .raise_for_status()
            .json()["turn_id"]
        )
        assert observed(c, url + "/" + tid, "failed")["reason"] == "budget_exhausted"
        calls = c.get(url + "/" + tid + "/calls").raise_for_status().json()["calls"]
        assert [call["step"] for call in calls] == steps
        assert model.caps == []


def test_loss_before_evidence_commit_cannot_exceed_search_start_limit(tmp_path):
    pid, _ = ids(tmp_path)
    old, new = urls(pid)
    with TestClient(create_app(tmp_path), base_url=BASE) as setup:
        mid = (
            setup.post(
                old + "/materials",
                files={"file": ("台号.txt", "合成短笛台号为青九。".encode(), "text/plain")},
            )
            .raise_for_status()
            .json()["id"]
        )
    entered, release = Event(), Event()
    starts = []

    class StalledSearch(TurnGateway):
        def search(self, db, project_id, editions, prompt):
            starts.append(1)
            entered.set()
            assert release.wait(8)
            return super().search(db, project_id, editions, prompt)

    gateway = StalledSearch(
        model=FixedModel(),
        allowed_projects=frozenset({pid}),
        model_materials={pid: frozenset({mid})},
        max_searches=1,
    )

    def app():
        return create_app(tmp_path, runtime_v2=True, turn_gateway=gateway, runtime_lease_seconds=1)

    with TestClient(app(), base_url=BASE) as first:
        url = new + "/turns"
        tid = (
            first.post(
                url, json=REQUEST | {"prompt": "合成短笛台号是多少？", "material_ids": [mid]}
            )
            .raise_for_status()
            .json()["turn_id"]
        )
        try:
            assert entered.wait(5)
            with TestClient(app(), base_url=BASE) as second:
                state = observed(second, url + "/" + tid, "failed")
                assert state["reason"] == "budget_exhausted"
                (call,) = second.get(url + "/" + tid + "/calls").json()["calls"]
                assert (call["step"], call["attempts"]) == ("search", 1)
                assert starts == [1]
        finally:
            release.set()


def test_completed_citation_does_not_publish_unquoted_checkpoint_excerpt(tmp_path):
    pid, _ = ids(tmp_path)

    class Citing(FixedModel):
        def answer(self, prompt, passages, *, max_tokens, before_send, on_usage):
            before_send()
            return {
                "text": "蓝色",
                "citations": [{"passage_id": passages[0]["id"], "quote": "蓝色"}],
            }

    marker = "独立合成藏字丙午"
    old, new = urls(pid)
    with TestClient(create_app(tmp_path), base_url=BASE) as setup:
        mid = (
            setup.post(
                old + "/materials",
                files={
                    "file": (
                        "色标.txt",
                        ("合成色标为蓝色。旁注" + marker + "。").encode(),
                        "text/plain",
                    )
                },
            )
            .raise_for_status()
            .json()["id"]
        )
    gate = TurnGateway(
        model=Citing(), allowed_projects=frozenset({pid}), model_materials={pid: frozenset({mid})}
    )
    with TestClient(create_app(tmp_path, runtime_v2=True, turn_gateway=gate), base_url=BASE) as c:
        url = new + "/turns"
        tid = (
            c.post(url, json=REQUEST | {"prompt": "合成色标是什么颜色？", "material_ids": [mid]})
            .raise_for_status()
            .json()["turn_id"]
        )
        observed(c, url + "/" + tid, "completed")
        assert marker in c.get(url + "/" + tid + "/calls").json()["evidence"][0]["summary"]
        c.post(
            old + "/materials",
            files={"file": ("色标.txt", "已换版的合成色标。".encode(), "text/plain")},
        ).raise_for_status()
        assert c.get(url + "/" + tid + "/calls").json()["evidence"] == []
        for record in (
            c.get(url + "/" + tid).json(),
            c.get(old + "/activities/" + tid).json()["output"],
        ):
            assert record["sources"][0]["quote"] == "蓝色"
            assert "summary" not in record["sources"][0] and marker not in str(record)


def test_previous_registered_name_is_valid_when_gateway_is_absent(tmp_path):
    from study_route.runtime.contracts import Capability, Finish

    pid, _ = ids(tmp_path)
    original = {"gateway_acceptance": Capability(1, lambda _: Finish("旧能力"), True)}
    with TestClient(
        create_app(tmp_path, runtime_v2=True, runtime_capabilities=original), base_url=BASE
    ) as c:
        url = urls(pid)[1] + "/turns"
        tid = c.post(url, json=REQUEST).raise_for_status().json()["turn_id"]
        assert observed(c, url + "/" + tid, "completed")["text"] == "旧能力"


def test_wire_truncation_keeps_actual_usage_in_both_protocols(tmp_path):
    import httpx

    from study_route.agent.turn_gateway import ModelGateway

    pid, _ = ids(tmp_path)

    def cut(_):
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "length", "message": {"content": "不完整"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 31, "total_tokens": 43},
            },
        )

    model = ModelGateway(
        enabled=True,
        base_url="http://127.0.0.1/v1",
        model="fixture",
        transport=httpx.MockTransport(cut),
    )
    gate = TurnGateway(model=model, allowed_projects=frozenset({pid}))
    with TestClient(create_app(tmp_path, runtime_v2=True, turn_gateway=gate), base_url=BASE) as c:
        old, new = urls(pid)
        tid = c.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"]
        status = observed(c, new + "/turns/" + tid, "failed")
        assert (status["reason"], status["text"], status["sources"]) == (
            "model_output_truncated",
            None,
            [],
        )
        (call,) = c.get(new + "/turns/" + tid + "/calls").raise_for_status().json()["calls"]
        assert (call["attempts"], call["state"]) == (1, "failed")
        v1 = c.get(old + "/runs/activity/" + tid).raise_for_status().json()
        assert v1["reason"] == status["reason"]
        assert (
            v1["usage"]
            == call["usage"]
            == {"prompt_tokens": 12, "completion_tokens": 31, "total_tokens": 43}
        )


def test_expired_owner_cannot_publish_an_invalid_result_after_slow_validation(
    tmp_path, monkeypatch
):
    from time import monotonic
    from types import SimpleNamespace

    from study_route.runtime import service, store
    from study_route.runtime.gateway import Failure

    pid, _ = ids(tmp_path)
    validating, release = Event(), Event()
    # Validation holds the write lock. Advance only the lease clock, keeping worker timers real.
    now = 1.0
    clock = SimpleNamespace(time=lambda: now, monotonic=monotonic)
    monkeypatch.setattr(service, "time", clock)
    monkeypatch.setattr(store, "time", clock)

    class DelayedValidation(TurnGateway):
        def result(self, reply, passages):
            validating.set()
            assert release.wait(8)
            raise Failure("model_output_invalid")

    gateway = DelayedValidation(model=FixedModel(), allowed_projects=frozenset({pid}))
    with TestClient(
        create_app(tmp_path, runtime_v2=True, turn_gateway=gateway, runtime_lease_seconds=1),
        base_url=BASE,
    ) as c:
        url = urls(pid)[1] + "/turns"
        tid = c.post(url, json=REQUEST).raise_for_status().json()["turn_id"]
        try:
            assert validating.wait(5)
            with closing(connect(tmp_path)) as db:
                grant = db.execute(
                    """SELECT t.lease_until FROM runtime_turns t
                       JOIN runtime_calls c ON c.turn_id=t.id AND c.generation=t.generation
                       WHERE t.id=? AND t.phase='running' AND c.step='answer' AND c.state='sent'""",
                    (tid,),
                ).fetchone()
            assert grant is not None and now < grant["lease_until"]
            now = grant["lease_until"] + 1
        finally:
            release.set()
        result = observed(c, url + "/" + tid, "reconciliation_required")
        assert result["reason"] == "external_result_unknown" and result["text"] is None
        assert c.get(url + "/" + tid + "/calls").json()["calls"][0]["state"] == "unknown"


def test_other_model_worker_skips_queued_turn_and_drains_its_own_route(tmp_path):
    pid, _ = ids(tmp_path)

    def deployment(model):
        return create_app(
            tmp_path,
            runtime_v2=True,
            turn_gateway=TurnGateway(model=model, allowed_projects=frozenset({pid})),
        )

    first, rolling = FixedModel(), FixedModel()
    first.route_id, rolling.route_id = "route-a", "route-b"
    url = urls(pid)[1] + "/turns"
    with closing(TestClient(deployment(first), base_url=BASE)) as c:
        parked = c.post(url, json=REQUEST).raise_for_status().json()["turn_id"]
    with TestClient(deployment(rolling), base_url=BASE) as c:
        next_id = (
            c.post(url, json=REQUEST | {"submission_id": "two"})
            .raise_for_status()
            .json()["turn_id"]
        )
        observed(c, url + "/" + next_id, "completed")
        assert c.get(url + "/" + parked).json()["phase"] == "queued"
        assert len(rolling.caps) == 1
    with TestClient(deployment(first), base_url=BASE) as c:
        assert observed(c, url + "/" + parked, "completed")["text"] == "合成蓝灯。"
        assert len(first.caps) == 1


def test_cancel_after_dispatch_keeps_single_usage_receipt_without_publishing(tmp_path):
    pid, _ = ids(tmp_path)
    sent, release, returned = Event(), Event(), Event()

    class LateModel:
        route_id = "local-late"
        enabled = True

        def answer(self, prompt, passages, *, max_tokens, before_send, on_usage):
            before_send()
            sent.set()
            assert release.wait(8)
            on_usage({"completion_tokens": 9})
            returned.set()
            return {"text": "迟到的合成结果", "citations": []}

    gateway = TurnGateway(model=LateModel(), allowed_projects=frozenset({pid}))
    with TestClient(
        create_app(tmp_path, runtime_v2=True, turn_gateway=gateway), base_url=BASE
    ) as c:
        old, new = urls(pid)
        tid = c.post(new + "/turns", json=REQUEST).raise_for_status().json()["turn_id"]
        url = new + "/turns/" + tid
        try:
            assert sent.wait(5)
            c.post(old + "/runs/activity/" + tid + "/cancel").raise_for_status()
        finally:
            release.set()
        assert returned.wait(5)
        view = c.get(url).json()
        assert (view["phase"], view["text"], view["sources"]) == ("canceled", None, [])
        (call,) = c.get(url + "/calls").json()["calls"]
        assert call["usage"] == {"completion_tokens": 9}
        assert (call["state"], call["attempts"]) == ("unknown", 1)
        with closing(connect(tmp_path)) as db:
            assert (
                db.execute(
                    "SELECT COUNT(*) FROM artifact_editions WHERE run_id=?", (tid,)
                ).fetchone()[0]
                == 0
            )
