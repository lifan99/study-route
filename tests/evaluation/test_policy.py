"""Explicit permissions over synthetic data, without any model traffic."""

import json

import pytest

from evals.cases import Case, Key
from evals.policy import allowed, grant_for, project
from evals.profile import Manifest, Profile, Route, freeze, load_profile

ROLES = {
    "primary": "answer",
    "control": "answer",
    "probe": "verify",
    "simulator": "simulate",
    "judge": "grade",
    "export": "review",
}


@pytest.fixture
def case():
    return Case.model_validate_json(
        json.dumps(
            {
                "case_id": "A01",
                "revision": "v1",
                "tags": [],
                "scene": {
                    "entry": "chat",
                    "tools": [],
                    "files": [
                        {"ref": "R07", "name": "only", "text": "R07_PRIVATE"},
                        {"ref": "doc", "name": "example", "text": "visible"},
                    ],
                    "grants": [
                        {
                            "role": role,
                            "purpose": purpose,
                            "refs": ["doc", "R07"] if role == "primary" else ["doc"],
                        }
                        for role, purpose in ROLES.items()
                    ],
                },
                "user": {
                    "context": [],
                    "max_turns": 1,
                    "max_waits": 1,
                    "timeout_s": 10,
                    "nodes": [
                        {
                            "node_id": "n",
                            "prompt": "help",
                            "revoke_on_wait": [
                                {"role": "primary", "purpose": "answer", "refs": ["R07"]}
                            ],
                        }
                    ],
                },
                "rubric": {
                    "ref": "q",
                    "revision": "r1",
                    "sha256": "a" * 64,
                    "criteria": ["check"],
                    "counterexample": "none",
                    "alternatives": [],
                    "queries": [],
                    "stages": [
                        {
                            "node_id": "n",
                            "required": ["reply"],
                            "forbidden": [],
                            "evidence": [],
                            "assertions": [{"kind": "reply"}],
                            "paths": [{"actions": [], "model_calls": 1, "reserved_tokens": 100}],
                        }
                    ],
                },
            }
        )
    )


def offline_profile(**updates):
    common = dict(channel="fixed", endpoint="https://EXAMPLE.invalid:443/task/")
    flash = Route(**common, model="flash")
    routes = dict(
        primary=flash,
        simulator=flash,
        control=Route(**common, model="pro"),
        judge=Route(**common, model="qwen"),
    )
    profile = Profile(mode="offline", **(routes | updates))
    return Profile.model_validate_json(
        json.dumps(
            {
                **profile.model_dump(mode="json"),
                "grants": [
                    {
                        "case_id": "A01",
                        "revision": "v1",
                        "role": role,
                        "purpose": purpose,
                        "recipient": profile.recipient(role),
                        "refs": ["doc", "R07"],
                    }
                    for role, purpose in ROLES.items()
                ],
            }
        )
    )


@pytest.fixture
def profile():
    return offline_profile()


@pytest.fixture(
    params=[
        {"endpoint": "https://example.invalid/another"},
        {"endpoint": "https://example.invalid/Task"},
        {"channel": "other"},
        {"model": "new-alias"},
        {"model_id": "actual-2"},
    ]
)
def changed(profile, request):
    return profile.model_copy(update={"primary": profile.primary.model_copy(update=request.param)})


def test_recipient_change(case, changed):
    assert not allowed(case, changed, "primary", "answer", frozenset({"R07"}))


def test_intersection_tracks_current_case(case, profile):
    refs = frozenset({"R07"})
    assert allowed(case, profile, "primary", "answer", refs)
    assert not allowed(case.restrict("n", "wait"), profile, "primary", "answer", refs)
    assert not allowed(case, profile, "primary", "verify", refs)
    assert not allowed(case, profile, "primary", "answer", refs | {"unknown"})
    assert not allowed(
        case.model_copy(update={"revision": "v2"}), profile, "primary", "answer", refs
    )
    assert not allowed(
        case, profile.model_copy(update={"grants": ()}), "primary", "answer", frozenset()
    )
    for role, purpose in ROLES.items():
        assert allowed(case, profile, role, purpose, frozenset({"doc"}))
        if role != "primary":
            assert not allowed(case, profile, role, purpose, refs)
    assert profile.recipient("primary") != profile.recipient("probe")
    assert profile.recipient("primary") != profile.recipient("simulator")


def test_profile_can_narrow_scene(case, profile):
    narrower = profile.grants[0].model_copy(update={"refs": ("doc",)})
    p = profile.model_copy(update={"grants": (narrower,)})
    assert not allowed(case, p, "primary", "answer", frozenset({"R07"}))
    assert not allowed(case, p, "control", "answer", frozenset({"doc"}))


@pytest.fixture
def restricted_outputs(case, profile):
    value = {"text": "R07_PRIVATE", "refs": ["doc", "R07"]}
    data = {
        "answer": value,
        "rewrite": value,
        "file": value,
        "prompt": {"text": "public", "refs": []},
        "evidence": {"text": "visible", "refs": ["doc"]},
        "model": {"text": "hidden", "refs": []},
    }
    outputs = [
        project(data, grant_for(case, profile, role, ROLES[role]))
        for role in ("judge", "control", "export")
    ]
    assert all(
        x["prompt"] == "public" and x["evidence"] == "visible" and "model" not in x for x in outputs
    )
    assert project(data, grant_for(case, profile, "primary", "answer"))["answer"] == "R07_PRIVATE"
    return outputs


def test_derivatives_inherit_restrictions(restricted_outputs):
    assert all("R07_PRIVATE" not in str(v) for v in restricted_outputs)
    assert len(restricted_outputs) == 3


@pytest.mark.parametrize(
    "chunk",
    [
        "raw",
        {"text": "unknown"},
        {"text": "x", "refs": ["missing"]},
        {"text": "x", "refs": [], "source": "R07"},
        {"text": {"nested": "x"}, "refs": ["doc"]},
    ],
)
def test_unknown_provenance_closed(case, profile, chunk):
    assert project({"answer": chunk}, grant_for(case, profile, "judge", "grade")) == {}


def test_purpose_and_role_field_boundaries(case, profile):
    clean = {"text": "ok", "refs": []}
    data = dict.fromkeys(
        ["answer", "file", "criteria", "context", "facts", "score", "diagnosis"], clean
    )
    assert project(data, grant_for(case, profile, "simulator", "simulate")) == {
        "context": "ok",
        "facts": "ok",
    }
    assert project(data, grant_for(case, profile, "control", "answer")) == {}
    assert project(data, grant_for(case, profile, "judge", "grade")) == {
        "answer": "ok",
        "file": "ok",
        "criteria": "ok",
    }
    assert project(data, grant_for(case, profile, "judge", "answer")) == {}


@pytest.mark.parametrize("change", [{"model": "FLASH"}, {"model_id": "pro"}])
def test_judge_cannot_assess_same_model_even_at_another_endpoint(case, change):
    judge = Route(
        channel="independent", endpoint="https://other.invalid", **({"model": "qwen"} | change)
    )
    assert not allowed(case, offline_profile(judge=judge), "judge", "grade", frozenset())


@pytest.mark.parametrize(
    "change",
    [
        {"endpoint": "http://example.invalid/v1"},
        {"endpoint": "https://example.invalid/a?key=foo"},
        {"endpoint": "https://user@example.invalid"},
        {"endpoint": "https://example.invalid/../a"},
        {
            "endpoint": "https://example.invalid/v1",
            "model": "deepseek-flash",
            "reasoning_effort": "high",
        },
        {"key_env": "bad-key"},
        {"secret": "bad"},
    ],
)
def test_invalid_configuration(change):
    with pytest.raises(ValueError):
        Route(**({"channel": "test", "model": "m"} | change))


def test_template_and_preflight_never_fetch_secrets(tmp_path, monkeypatch):
    example = load_profile(None)
    assert example.primary.model == example.simulator.model == "deepseek-flash"
    assert example.control.model == "deepseek-v4-pro" and example.judge.model is None
    assert not example.grants and example.primary.price is example.primary.bounds is None
    assert example.primary.endpoint is None and example.primary.key_env
    import os

    old = type(os.environ).__getitem__

    def guard(self, name):
        assert name != example.primary.key_env
        return old(self, name)

    monkeypatch.setattr(type(os.environ), "__getitem__", guard)
    path = tmp_path / "profile.json"
    path.write_text(example.model_dump_json())
    assert load_profile(path) == example
    path.write_text('{"primary":{"TOKEN_VALUE":"secret"}}')
    with pytest.raises(ValueError) as caught:
        load_profile(path)
    assert "TOKEN_VALUE" not in str(caught.value)
    path.write_text('{"mode":"offline",' + example.model_dump_json()[1:])
    with pytest.raises(ValueError):
        load_profile(path)


def test_manifest_is_reproducible_private_and_isolated(case, profile):
    keys = (Key("A01", "v1", "primary", 1),)
    manifest = freeze(profile, (case,), keys, False)
    assert profile.primary.endpoint == "https://example.invalid/task"
    assert Manifest.model_validate_json(manifest.model_dump_json()) == manifest
    assert len(manifest.commit) == 40 and len(manifest.worktree) == 64
    assert "R07_PRIVATE" not in manifest.model_dump_json()
    assert freeze(profile, (case,), keys, False).fingerprint == manifest.fingerprint
    assert (
        freeze(profile, (case.restrict("n", "wait"),), keys, False).fingerprint
        != manifest.fingerprint
    )
    live = profile.model_copy(update={"mode": "live"})
    assert live.recipient("primary") != profile.recipient("primary")
    assert not allowed(case, live, "primary", "answer", frozenset({"doc"}))
    with pytest.raises(ValueError):
        freeze(profile, (case,), keys, True)
    with pytest.raises(ValueError):
        freeze(profile, (case,), (Key("A01", "v2", "primary", 1),), False)


def test_transitive_sources_do_not_depend_on_repeated_words(case, profile):
    from evals.policy import derive

    secret = {"text": "R07_PRIVATE", "refs": ["R07"]}
    public = {"text": "visible", "refs": ["doc"]}
    response = derive("result", secret, public)
    rewrite = derive("paraphrased", response)
    file = derive("report", public, rewrite)
    grant = grant_for(case, profile, "judge", "grade")
    assert project({"answer": response, "rewrite": rewrite, "file": file}, grant) == {}
    assert project({"answer": derive("ok", public)}, grant) == {"answer": "ok"}
    with pytest.raises(ValueError):
        derive("unsourced", public, {"text": "missing"})


def test_frozen_fingerprint_detects_tampered_manifest(case, profile):
    manifest = freeze(profile, (case,), (Key("A01", "v1", "primary", 1),), False)
    data = manifest.model_dump(mode="json")
    data["profile"]["primary"]["model"] = "changed"
    with pytest.raises(ValueError):
        Manifest.model_validate_json(json.dumps(data))


def test_prompt_fingerprint_includes_chat_instruction_source(case, profile, monkeypatch):
    from pathlib import Path

    keys = (Key("A01", "v1", "primary", 1),)
    original = freeze(profile, (case,), keys, False)
    read = Path.read_bytes

    def changed(path):
        return read(path) + (b"# updated" if path.name == "chat_model.py" else b"")

    monkeypatch.setattr(Path, "read_bytes", changed)
    assert freeze(profile, (case,), keys, False).prompt != original.prompt


def test_price_and_bounds_round_trip_in_manifest(case, profile):
    route = Route.model_validate_json(
        json.dumps(
            {
                "channel": "test",
                "endpoint": "https://api.deepseek.com/v1/",
                "model": "deepseek-flash",
                "reasoning_effort": "high",
                "bounds": {"source": "synthetic", "input": 10000, "output": 2000},
                "price": {
                    "source": "synthetic",
                    "version": "v1",
                    "valid_from": "2025-01-01T00:00:00Z",
                    "valid_until": "2030-01-01T00:00:00Z",
                    "currency": "CNY",
                    "fx_cny": "1",
                    "input": "2",
                    "output": "8",
                    "cached_input": "0.50",
                    "peak_input": "2",
                    "peak_output": "8",
                    "extra": "0",
                },
            }
        )
    )
    p = profile.model_copy(update={"primary": route})
    manifest = freeze(p, (case,), (Key("A01", "v1", "primary", 1),), False)
    saved = Manifest.model_validate_json(manifest.model_dump_json()).profile.primary
    assert saved.price.cached_input == "0.50" and saved.bounds.output == 2000


@pytest.mark.parametrize("link", ["prompt.py", "agent", "src"])
def test_freeze_rejects_external_prompt_before_open(case, profile, tmp_path, monkeypatch, link):
    from pathlib import Path

    import evals.profile as config

    root = tmp_path / "tree"
    agent = root / "src/study_route/agent"
    agent.mkdir(parents=True)
    for name in ("chat_model.py", "prompt.py", "turn_gateway.py"):
        (agent / name).write_text("synthetic")
    source = {"prompt.py": agent / "prompt.py", "agent": agent, "src": root / "src"}[link]
    outside = tmp_path / "outside"
    source.rename(outside)
    source.symlink_to(outside, target_is_directory=outside.is_dir())
    monkeypatch.setattr(config, "_ROOT", root)
    original = Path.open

    def checked_open(path, *args, **kwargs):
        assert path.resolve().is_relative_to(root), "read outside the worktree"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", checked_open)
    with pytest.raises(ValueError):
        freeze(profile, (case,), (Key("A01", "v1", "primary", 1),), False)
