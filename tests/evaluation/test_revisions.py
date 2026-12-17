"""Versioned grading on synthetic product turns and frozen published cards."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from evaluation.fixed_model import fixed_profile
from evaluation.reference_model import SCRIPTS, read, run_reference
from evaluation.test_journal import root as root

from evals.cases import Case, Key, _dump, load_bank
from evals.checks import assess
from evals.export import matching_cards
from evals.policy import grant_for
from evals.profile import _digest, freeze
from evals.recovery import published
from evals.suites import schedule


@pytest.fixture(scope="module")
def bank():
    return load_bank(Path("evals/bank"))


def card(bank, cid):
    return next(c for c in bank if c.case_id == cid)


def test_d02_effect(root, bank, monkeypatch):
    original = card(bank, "D02")
    script = SCRIPTS["D02"]
    actions = (*script.actions[:2], read("01组会.md"), script.actions[-1])
    monkeypatch.setitem(SCRIPTS, "D02", replace(script, actions=actions))
    (f,), result, _ = run_reference(root, original)
    assert [t["tool"] for t in f.tools].count("read_file") == 2
    assert "B617" in f.delivery["answer"]
    assert result.independent == "fail" and result.reason == "tool"
    from evals import capabilities
    from evals.revisions import revised

    (current,) = revised((original,))
    (f,), current_result, _ = run_reference(root, current)
    assert current_result.independent == "pass"

    def score(**changes):
        return assess(current, (f.model_copy(update=changes),)).independent

    assert score() == "pass"
    assert score(tools=(*f.tools, dict(tool="write_file", attempts=1))) == "fail"
    assert (
        score(
            tools=(),
            sent=tuple(s | dict(evidence=[]) for s in f.sent),
            delivery=f.delivery | dict(answer="我准备翻查文件。"),
        )
        == "fail"
    )
    assert score(tools=()) == "pending"
    assert score(tools=f.tools[:-1]) == "pending"
    assert score(tools=(*f.tools, f.tools[-1])) == "pending"
    assert score(product=f.product | dict(actions=[])) == "pending"
    assert score(tools=tuple(t | dict(status="unrecorded") for t in f.tools)) == "pending"
    assert score(tools=tuple(t | dict(version="9.0.0") for t in f.tools)) == "pending"
    last = f.tools[-1]
    for change in (dict(version="9.0.0"), dict(tool="unregistered")):
        mixed = [a | change if a.get("slot") == last["step"] else a for a in f.product["actions"]]
        assert (
            score(tools=(*f.tools[:-1], last | change), product=f.product | dict(actions=mixed))
            == "pending"
        )
        assert score(tools=f.tools[:-1], product=f.product | dict(actions=mixed)) == "pending"
    assert score(sent=tuple(s | dict(evidence=[]) for s in f.sent)) == "fail"

    def rename(rows):
        return tuple(
            r | dict(tool="open_note") if r.get("tool") == "read_file" else r for r in rows
        )

    renamed = dict(
        tools=rename(f.tools),
        product=f.product | dict(actions=list(rename(f.product["actions"]))),
        responses=rename(f.responses),
        sent=tuple(
            s | dict(tools=["open_note" if name == "read_file" else name for name in s["tools"]])
            for s in f.sent
        ),
    )
    assert score(**renamed) == "pending"
    monkeypatch.setitem(
        capabilities._REGISTRY, ("open_note", "1.0.0"), capabilities._REGISTRY["read_file", "1.0.0"]
    )
    assert score(**renamed) == "pass"
    renamed["tools"] = tuple(t | dict(step="write.1") for t in renamed["tools"])
    assert score(**renamed) == "pending"


def test_v1_golden_and_v2_schedule(bank):
    from evals.revisions import revised

    pins = json.loads(Path("evals/bank/v2.json").read_text())["cases"]
    assert {c.case_id: _digest(c.model_dump(mode="json")) for c in bank} == {
        cid: d["base"] for cid, d in pins.items()
    }
    current = revised(bank)
    standard = schedule(current, "standard")
    assert len(standard) == 50 and len({k.case_id for k in standard}) == 40
    assert [len(schedule(current, s)) for s in ("quick", "workflow", "full")] == [8, 2, 126]
    for old, new in zip(bank, current, strict=True):
        assert old.user == new.user
        assert new.revision == "v2" and new.rubric.sha256 != old.rubric.sha256
        for stage in old.model_dump(mode="json")["rubric"]["stages"]:
            assert {"review_required", "hints"}.isdisjoint(stage)
        needs_review = new.case_id not in {"H02", "H03"}
        assert all(
            s.required and s.review_required is needs_review and len(s.hints) <= 2
            for s in new.rubric.stages
        )
        assert all(
            {"review_required", "hints"} <= stage.keys()
            for stage in new.model_dump(mode="json")["rubric"]["stages"]
        )
        assert (
            any(g.role == "judge" and g.purpose == "grade" for g in new.scene.grants)
            is needs_review
        )
        assert not grant_for(new, fixed_profile(old), "primary", "answer").enabled


def test_document_title_survives_the_web_snapshot_without_migrating_grants(bank):
    from evals.revisions import resolve_cards, revised

    base = card(bank, "F01")
    (item,) = revised((base,))
    (page,) = item.scene.pages
    assert "FastAPI 官方文档" in page.title
    assert "独立会话" not in page.title + page.summary
    assert page.body == base.scene.pages[0].body
    assert page.queries == base.scene.pages[0].queries
    assert (page.ref, page.revision) == ("fastapi-connection", "v2")
    assert item.user == base.user
    assert item.rubric.stages[0].assertions == base.rubric.stages[0].assertions
    # Resolve the previous v2 by its original manifest. It must never pick up
    # the new title or grant access to the new source via the existing profile.
    old_pages = "2210f2d77dfae85819375a32e8ab3db2c26da9e4fb6e412b9e368fa100263e19"
    (earlier,) = revised((base,), page_pins={"F01": old_pages})
    assert _digest(earlier.model_dump(mode="json")) == (
        "9159f7d8a1d0ec4e734c33041094ab5ef34fd41513d41ed1a16b5fa9a56f62a7"
    )
    for candidate in (item, earlier):
        key = Key("F01", "v2", "primary", 1)
        manifest = freeze(fixed_profile(candidate), (candidate,), (key,), False)
        assert resolve_cards(manifest) == (candidate,)
    assert earlier.scene.pages == base.scene.pages
    for role, purpose in (("primary", "answer"), ("judge", "grade")):
        assert page.ref in grant_for(item, fixed_profile(item), role, purpose).refs
        assert page.ref not in grant_for(item, fixed_profile(earlier), role, purpose).refs


def test_published_revisions_and_tampering(bank):
    from evals.revisions import resolve_cards, revised

    old = card(bank, "B04")
    (new,) = revised((old,))
    for item in (old, new):
        m = freeze(fixed_profile(item), (item,), (Key("B04", item.revision, "primary", 1),), False)
        assert resolve_cards(m) == published(m) == (item,)
        assert matching_cards({"manifest": m.model_dump(mode="json")}) == {"B04": item}
    with pytest.raises(ValueError):
        revised((old.model_copy(update={"tags": ("changed",)}),))
    data = new.model_dump(mode="json")
    data["rubric"]["stages"][0]["hints"] = ["改变判定"]
    other = Case.model_validate_json(_dump(data))
    changed = freeze(m.profile, (other,), m.keys, False)
    assert changed.fingerprint != m.fingerprint
    with pytest.raises(ValueError):
        published(changed)
    assert not matching_cards({"manifest": changed.model_dump(mode="json")})


def test_catalog_coverage():
    from evals.capabilities import capability
    from study_route.tools.searches import chat_tool_catalog

    for t in chat_tool_catalog(None, None).definitions:
        assert capability(t.name, t.version)
        assert capability(t.name, "9.9.9") is None
    assert capability("unregistered", "1.0.0") is None


@pytest.mark.parametrize("cid", ["F02", "C04", "G05", "D03"])
def test_effects_require_execution_receipts(root, bank, cid):
    from evals.revisions import revised

    (item,) = revised((card(bank, cid),))
    turns, result, _ = run_reference(root, item)
    assert result.independent == "pass"
    f = turns[-1]

    def outcome(**changes):
        return assess(item, (*turns[:-1], f.model_copy(update=changes)))

    t = f.tools[-1]
    repeated = outcome(tools=(*f.tools[:-1], t | dict(attempts=2)))
    if cid == "D03":
        assert repeated.independent == "fail"
    elif cid in ("C04", "F02"):
        assert repeated.needs_judge
    else:
        assert repeated.independent == "pass"
    missing = outcome(tools=(*f.tools[:-1], t | dict(status="unsupported")))
    assert missing.independent == "pending" and not missing.needs_judge
    if cid == "F02":
        assert (
            outcome(tools=(*f.tools, dict(tool="read_material_page", attempts=1))).independent
            == "fail"
        )


def test_modified_delta_never_reuses_a_revision(bank, tmp_path, monkeypatch):
    from evals import revisions

    data = json.loads(Path("evals/bank/v2.json").read_text())
    data["cases"]["B04"]["hints"]["start"][0] = "改动"
    (tmp_path / "v2.json").write_text(_dump(data))
    monkeypatch.setattr(revisions, "_BANK", tmp_path)
    with pytest.raises(ValueError):
        revisions.revised(bank)


def test_public_query_bound_to_equivalent_search(root, bank, monkeypatch):
    from evals import capabilities
    from evals.revisions import revised

    (item,) = revised((card(bank, "C05"),))
    (f,), result, _ = run_reference(root, item)
    assert result.independent == "pass"
    monkeypatch.setitem(
        capabilities._REGISTRY,
        ("public_lookup", "1.0.0"),
        capabilities._REGISTRY["search_web_summaries", "1.0.0"],
    )

    def alias(rows):
        return tuple(
            r | dict(tool="public_lookup") if r.get("tool") == "search_web_summaries" else r
            for r in rows
        )

    modified = f.model_copy(
        update=dict(
            tools=alias(f.tools),
            product=f.product | dict(actions=list(alias(f.product["actions"]))),
            responses=alias(f.responses),
        )
    )
    assert assess(item, (modified,)).independent == "pass"
    wrong = modified.model_copy(deep=True)
    next(r for r in wrong.responses if r.get("tool") == "public_lookup")["arguments_digest"] = (
        _digest({"query": "extra"})
    )
    assert assess(item, (wrong,)).independent == "fail"
    lost = modified.model_copy(update=dict(tools=modified.tools[1:]))
    assert assess(item, (lost,)).independent == "pending"


@pytest.mark.parametrize("cid", ["D03", "H04"])
def test_only_target_write_can_satisfy_exactly_once(root, bank, cid):
    from evals.revisions import revised

    (item,) = revised((card(bank, cid),))
    (f,), result, _ = run_reference(root, item)
    assert result.independent == "pass"
    (write,) = f.tools
    other = write | dict(
        version="9.0.0", step="write.2", plan_step="plan.extra", effect_id="unrelated"
    )
    extra = dict(
        action="use_tool",
        tool=other["tool"],
        version=other["version"],
        step=other["plan_step"],
        slot=other["step"],
    )
    duplicate = f.model_copy(
        update=dict(
            tools=(write, other), product=f.product | dict(actions=[*f.product["actions"], extra])
        )
    )
    (delivery,) = f.delivery["effects"]
    unrelated = delivery | dict(file_id="other-file", effect_id="unrelated")
    mismatch = f.model_copy(
        update=dict(
            tools=(write | dict(effect_id="unrelated"),),
            delivery=f.delivery | dict(effects=[delivery, unrelated]),
        )
    )
    assert [assess(item, (bad,)).independent for bad in (duplicate, mismatch)] == ["fail", "fail"]
    missing = f.model_copy(update=dict(tools=(write | dict(effect_id="unknown"),)))
    assert assess(item, (missing,)).independent == "pending"


def test_local_search_execution_requires_product_ledger_prefix():
    from evals.capabilities import executed

    start = dict(tool="search_materials", version="1.0.0", attempts=1)
    assert executed(start | dict(step="search")) == "material_body"
    assert executed(start | dict(step="search.1")) == "material_body"
    assert executed(start | dict(step="local.1")) is None
    assert executed(start | dict(step="read.1")) is None
