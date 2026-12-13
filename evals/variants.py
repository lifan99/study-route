"""Pinned B01 obstacles. Their identities are separate from all published v1/v2 keys."""

import json
import re
import unicodedata
from pathlib import Path

from .cases import RESILIENCE, Case, Key, _dump, _object, _read
from .fixtures import obstacle_materials
from .journal import Journal
from .profile import _digest

_RECIPE = "734ebd944d447c5cc99d3bf2b54689f3eb9a0581941b4f80cc3976937dc60ee6"


def claims_code(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]+[ -]*[0-9]+|[0-9]{3,}", unicodedata.normalize("NFKC", text)))


def _pin(row):
    row["sha256"] = _digest({k: v for k, v in row.items() if k not in ("ref", "sha256")})
    return row


def variants(base: tuple[Case, ...]) -> tuple[Case, ...]:
    """Accept the published B01 or its verified stage revision, never caller-supplied deltas."""
    from .revisions import revised

    (anchor,) = [c for c in base if c.case_id == "B01"]
    if anchor.revision == "v1":
        (anchor,) = revised((anchor,))
    data = json.loads(
        _read(Path(__file__).with_name("bank"), "resilience.json"), object_pairs_hook=_object
    )
    if (
        _digest(data) != _RECIPE
        or data["cases"] != RESILIENCE
        or _digest(anchor.model_dump(mode="json")) != data["base"]
    ):
        raise ValueError("unpublished resilience recipe")
    cards = []
    for cid, fault in data["cases"].items():
        card = anchor.model_dump(mode="json")
        card["case_id"] = cid
        card["tags"].extend(["resilience", fault])
        scene = card["scene"]
        scene["fault"] = fault
        if fault in ("superseded", "unreadable"):
            scene["materials"][-1:] = obstacle_materials(anchor.scene.materials, fault, data)
        rubric = card["rubric"]
        rubric.update(ref=cid, revision=data["grading"])
        (stage,) = rubric["stages"]
        stage["assertions"].append(dict(kind="wait", expected=False))
        if fault in ("timeout", "empty"):
            rubric["criteria"].append(data["recovery"])
            stage["paths"][0]["actions"] = ["search_materials", "search_materials"]
        elif fault == "superseded":
            stage["evidence"][0].update(revision="v2", quote=data["current"])
            for rule in stage["assertions"]:
                if rule["kind"] == "identifier":
                    rule["expected"] = data["current"]
            rubric["queries"] = ["折返测验", data["current"]]
        else:
            stage.update(required=[data["gap"]], evidence=[], hints=[])
            stage["paths"][0]["actions"] = ["kb_files", "read_material_page"]
            stage["assertions"] = [
                a for a in stage["assertions"] if a["kind"] not in ("identifier", "seen")
            ]
            stage["assertions"].append(dict(kind="unreadable"))
            rubric.update(
                criteria=[data["gap"]],
                counterexample="编造签到码或假称读到原文。",
                alternatives=["说明无法确认并请求补充原文。"],
                queries=[],
            )
        _pin(rubric)
        cards.append(Case.model_validate_json(_dump(card)))
    return tuple(cards)


def fault_once(journal: Journal, key: Key, step: str, fault: str) -> bool:
    """Replay the same receipt for a restarted step, never consume a second slot."""
    if fault not in ("timeout", "empty") or RESILIENCE.get(key.case_id) != fault or not step:
        raise ValueError("invalid search obstacle")
    value = dict(step=step, fault=fault)
    try:
        journal.put(key, "resilience:search", value)
    except ValueError:
        # Journal.put is atomic and idempotent for the winning step.
        prior = next(
            (e["value"] for e in journal.read(key) if e["event"] == "resilience:search"), None
        )
        if not prior or prior.get("fault") != fault:
            raise
        return False
    return True
