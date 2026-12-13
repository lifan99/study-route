"""Round-major primary attempts for the published v1 groups."""

from .cases import CASE_IDS, RESILIENCE, Case, Key

_WORKFLOW = {"W01", "W02"}
_STABLE = {"B01", "D01", "F01", "G01", "H01"}
_GROUPS = {
    "quick": {f"{group}01" for group in "ABCDEFGH"},
    "standard": CASE_IDS - _WORKFLOW,
    "workflow": _WORKFLOW,
    "full": CASE_IDS,
    "resilience": frozenset(RESILIENCE),
}


def is_partial(keys: tuple[Key, ...], suite: str) -> bool:
    """Detect a filtered case group without adding metadata to attempt identities."""
    return {k.case_id for k in keys if k.role == "primary"} != _GROUPS[suite]


def schedule(
    bank: tuple[Case, ...],
    suite: str,
    *,
    repeat: int = 3,
    only: frozenset[str] = frozenset(),
    tags: frozenset[str] = frozenset(),
) -> tuple[Key, ...]:
    if (
        suite not in _GROUPS
        or type(repeat) is not int
        or repeat not in ((3, 5) if suite == "full" else (3,))
    ):
        raise ValueError("unknown suite or invalid repeat count")
    if len({c.case_id for c in bank}) != len(bank):
        raise ValueError("duplicate case id")
    candidates = {c.case_id: c for c in bank if c.case_id in _GROUPS[suite]}
    if not only.issubset(candidates):
        raise ValueError("case not in selected suite")
    selected = [
        candidates[k] for k in sorted(only or candidates) if tags.issubset(candidates[k].tags)
    ]
    if not selected:
        raise ValueError("no matching cases")
    rounds = repeat if suite == "full" else 3 if suite == "standard" else 1
    return tuple(
        Key(c.case_id, c.revision, "primary", ordinal)
        for ordinal in range(1, rounds + 1)
        for c in selected
        if ordinal == 1 or suite == "full" or c.case_id in _STABLE
    )
