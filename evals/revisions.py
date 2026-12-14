"""Apply one pinned delta to an unmodified published bank. Never migrate approvals."""

import json
from pathlib import Path

from .cases import (
    CASE_IDS,
    RESILIENCE,
    Case,
    _dump,
    _object,
    _read,
    _unique,
    load_bank,
    regression_id,
)
from .profile import CardVersion, Manifest, _digest, require_current

_BANK = Path(__file__).with_name("bank")
_DELTA = "49a9a2deb8fdc4f0730d07f4c9378e35800f342f1fe2121435ff1f3099a8eb73"


def revised(bank: tuple[Case, ...]) -> tuple[Case, ...]:
    data = json.loads(_read(_BANK, "v2.json"), object_pairs_hook=_object)
    if _digest(data) != _DELTA or set(data["cases"]) != CASE_IDS:
        raise ValueError("unpublished evaluation delta")
    if not _unique(c.case_id for c in bank) <= CASE_IDS:
        raise ValueError("unknown base card")
    cards = []
    for c in bank:
        patch = data["cases"][c.case_id]
        card = c.model_dump(mode="json")
        if _digest(card) != patch["base"]:
            raise ValueError("evaluation base card mismatch")
        card["revision"] = data["revision"]
        rubric = card["rubric"]
        rubric["revision"] = data["grading"]
        if "judge_refs" in patch:
            # Eligibility only. The profile must separately authorize this revision.
            card["scene"]["grants"].append(
                dict(role="judge", purpose="grade", refs=patch["judge_refs"])
            )
        stages = {s["node_id"]: s for s in rubric["stages"]}
        # H02/H03 end on revocation or a pre-answer fault. Their success
        # is entirely local and does not require an answer or judge grant.
        for node, stage in stages.items():
            stage.update(
                review_required=node in patch["review"], hints=patch.get("hints", {}).get(node, [])
            )
        if change := patch.get("replace"):
            assertions = stages[change["node"]]["assertions"]
            (rule,) = [
                a
                for a in assertions
                if a["kind"] == change["kind"] and a["target"] == change["tool"]
            ]
            rule.update(kind="effect", target=change["effect"], expected=change.get("count"))
        rubric["sha256"] = _digest({k: v for k, v in rubric.items() if k not in ("ref", "sha256")})
        cards.append(Case.model_validate_json(_dump(card)))
    return tuple(cards)


def _matches(pin: CardVersion, item: Case) -> bool:
    data = item.model_dump(mode="json")
    return (
        pin.revision == item.revision
        and pin.entry == item.scene.entry
        and pin.card == _digest(data)
        and pin.rubric == _digest(data["rubric"])
        and pin.user == _digest(data["user"])
        and pin.pages == _digest(data["scene"]["pages"])
        and pin.grants == _digest(data["scene"]["grants"])
    )


def matching(manifest: Manifest) -> dict[str, Case]:
    """Historical reports can show unaffected cards even if another pin is unknown."""
    ids = _unique(p.case_id for p in manifest.cards)
    if ids == {"SMOKE"}:
        from .runner import smoke

        bank = (smoke(),)
    elif all(regression_id(cid) for cid in ids):
        bank = ()
    else:
        bank = load_bank(_BANK)
    needs_v2 = {
        p.case_id for p in manifest.cards if p.revision == "v2" and not regression_id(p.case_id)
    }
    updates = revised(tuple(c for c in bank if c.case_id in needs_v2)) if needs_v2 else ()
    extra = ()
    if needs_v2.intersection(RESILIENCE):
        from .variants import variants

        extra = variants(bank)
    available = {c.case_id: c for c in (*bank, *updates, *extra)}
    for cid in ids:
        if regression_id(cid):
            from .regression import published

            try:
                available[cid] = published(cid)
            except (KeyError, ValueError, OSError):
                continue
    return {
        pin.case_id: item
        for pin in manifest.cards
        if (item := available.get(pin.case_id)) and _matches(pin, item)
    }


def resolve_cards(manifest: Manifest) -> tuple[Case, ...]:
    """Resume requires the entire original set with one consistent revision."""
    require_current(manifest)
    cards = matching(manifest)
    if (
        len(cards) != len(manifest.cards)
        or len({c.revision for c in cards.values()}) != 1
        or any(
            k.case_id not in cards or cards[k.case_id].revision != k.revision for k in manifest.keys
        )
    ):
        raise ValueError("unavailable evaluation revision")
    return tuple(cards.values())
