"""Per-send authorization. Always pass the effective case for the selected branch."""

from dataclasses import dataclass

from .cases import Case, Obj
from .profile import Profile, Route

_INPUT = frozenset({"prompt", "evidence"})
_REVIEW = _INPUT | {"criteria", "answer", "file", "rewrite"}
_FIELDS = {
    "primary": _INPUT | {"answer", "history", "file"},
    "control": _INPUT,
    "probe": _INPUT,
    "simulator": frozenset({"context", "facts", "question"}),
    "judge": _REVIEW,
    "export": _REVIEW,
}


@dataclass(frozen=True)
class Grant:
    role: str
    purpose: str
    recipient: str | None
    refs: frozenset[str]
    enabled: bool


def _identities(route: Route) -> set[str]:
    return {value.casefold() for value in (route.model, route.model_id) if value}


def grant_for(case: Case, profile: Profile, role: str, purpose: str) -> Grant:
    recipient = profile.recipient(role) if role in _FIELDS else None
    denied = Grant(role, purpose, recipient, frozenset(), False)
    if not recipient:
        return denied
    if role == "judge" and _identities(profile.judge) & (
        _identities(profile.primary) | _identities(profile.control)
    ):
        return denied
    card = [p for p in case.scene.grants if p.role == role and p.purpose == purpose]
    active = [
        p
        for p in profile.grants
        if p.role == role
        and p.purpose == purpose
        and p.case_id == case.case_id
        and p.revision == case.revision
        and p.recipient == recipient
    ]
    if not card or not active:
        return denied
    refs = frozenset(ref for p in card for ref in p.refs)
    return Grant(
        role, purpose, recipient, refs.intersection(ref for p in active for ref in p.refs), True
    )


def allowed(case: Case, profile: Profile, role: str, purpose: str, refs: frozenset[str]) -> bool:
    grant = grant_for(case, profile, role, purpose)
    return grant.enabled and refs.issubset(grant.refs)


def _labelled(chunk: object) -> bool:
    return (
        isinstance(chunk, dict)
        and chunk.keys() == {"text", "refs"}
        and isinstance(chunk["text"], str)
        and isinstance(chunk["refs"], list)
        and all(isinstance(ref, str) and ref for ref in chunk["refs"])
    )


def derive(text: str, *inputs: Obj) -> Obj:
    """Attach the union of all labelled inputs before forwarding or saving a derivative."""
    if not isinstance(text, str) or not inputs or not all(map(_labelled, inputs)):
        raise ValueError("missing derivative provenance")
    return {"text": text, "refs": sorted({ref for item in inputs for ref in item["refs"]})}


def project(data: Obj, grant: Grant) -> Obj:
    """Release only final text. [] explicitly marks source-free synthetic fields.

    Use derive() with all labelled inputs for history, rewrites, files and other
    derivatives. Bare strings and values with unknown provenance never pass.
    """
    if not grant.enabled:
        return {}
    return {
        name: chunk["text"]
        for name, chunk in data.items()
        if name in _FIELDS[grant.role] and _labelled(chunk) and grant.refs.issuperset(chunk["refs"])
    }
