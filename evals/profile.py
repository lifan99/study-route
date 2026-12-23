"""Versioned recipient configuration. Never resolve credentials here."""

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from study_route.agent.chat_model import ChatModelGateway
from study_route.agent.model import ModelUnavailable, check_endpoint, provider_reasoning_efforts
from study_route.agent.model_transport import is_loopback, local_proxy
from study_route.runtime.contracts import ReasoningEffort
from study_route.runtime.ledger import Limits
from study_route.runtime.tool_budget import CHAT_LIMITS, NATIVE_TOOL_PROTOCOL

from .cases import Case, Digest, Id, Key, Permission, _dump, _object

_ROOT = Path(__file__).resolve().parents[1]
ENGINE_VERSION = 2
Amount = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)(\.[0-9]+)?$")]
ModelName = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_./:-]+$")]


class _Frozen(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class Price(_Frozen):
    """Per million tokens, except extra per request. Strings keep decimal precision."""

    version: Id
    source: Id
    valid_from: AwareDatetime
    valid_until: AwareDatetime
    currency: Id
    fx_cny: Amount
    input: Amount
    output: Amount
    cached_input: Amount
    peak_input: Amount
    peak_output: Amount
    extra: Amount


class Bounds(_Frozen):
    """Provider's documented billable input ceiling and maximum output per request."""

    source: Id
    input: int = Field(gt=0)
    output: int = Field(gt=0)


class Route(_Frozen):
    channel: Id
    endpoint: str | None = None
    model: ModelName | None = None
    model_id: ModelName | None = None
    capabilities: tuple[Id, ...] = ()
    reasoning_effort: ReasoningEffort | None = None
    timeout_s: int = Field(default=60, gt=0, le=3600)
    key_env: Annotated[str, Field(pattern="^[a-zA-Z_][a-zA-Z0-9_]*$")] | None = None
    price: Price | None = None
    bounds: Bounds | None = None

    @field_validator("endpoint")
    @classmethod
    def normalize(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            check_endpoint(value)
        except ModelUnavailable:
            raise ValueError("invalid endpoint") from None
        addr = urlsplit(value)
        host = addr.hostname
        # Restrict to literal, unambiguous base paths shared by urllib and HTTPX.
        if (
            not host
            or addr.port == 0
            or not value.isascii()
            or any(ord(c) <= 32 or ord(c) >= 127 or c in "@?#%\\" for c in value)
            or {"..", "."}.intersection(addr.path.split("/"))
        ):
            raise ValueError("ambiguous endpoint")
        authority = f"[{host}]" if ":" in host else host
        if addr.port is not None and addr.port != (443 if addr.scheme == "https" else 80):
            authority += f":{addr.port}"
        return f"{addr.scheme}://{authority}{addr.path.rstrip('/')}"

    @model_validator(mode="after")
    def check_reasoning(self) -> Self:
        if self.reasoning_effort is not None and (
            not self.endpoint
            or not self.model
            or self.reasoning_effort not in provider_reasoning_efforts(self.endpoint, self.model)
        ):
            raise ValueError("reasoning effort unavailable on this route")
        return self


def _digest(value) -> str:
    return hashlib.sha256(_dump(value).encode()).hexdigest()


class Authorization(Permission):
    case_id: Id
    revision: Id
    recipient: Digest


class Profile(_Frozen):
    metered: bool = Field(default=False, exclude_if=lambda v: not v)
    mode: Literal["offline", "live"]
    model_proxy: str | None = Field(default=None, exclude_if=lambda v: v is None)
    primary: Route
    control: Route
    simulator: Route
    judge: Route
    grants: tuple[Authorization, ...] = ()

    @field_validator("model_proxy")
    @classmethod
    def normalize_proxy(cls, value):
        return local_proxy(value) if value is not None else None

    @model_validator(mode="after")
    def validate_proxy(self) -> Self:
        if self.model_proxy is not None:
            if self.mode != "live":
                raise ValueError("model proxy requires a live profile")
            for route in (self.primary, self.control, self.simulator, self.judge):
                if route.endpoint:
                    url = urlsplit(route.endpoint)
                    if url.scheme != "https" or is_loopback(url.hostname or ""):
                        raise ValueError("model proxy requires remote HTTPS routes")
        return self

    def route(self, role: str) -> Route:
        if role == "probe":
            return self.primary
        if role not in ("primary", "control", "simulator", "judge"):
            raise ValueError("unknown model role")
        return getattr(self, role)

    def recipient(self, role: str) -> str | None:
        if role == "export":
            return _digest((self.mode, role, "local-review"))
        route = self.route(role)
        if not route.model or not route.endpoint:
            return None
        return _digest(
            (self.mode, role, route.channel, route.endpoint, route.model, route.model_id)
        )


def load_profile(path: Path | None) -> Profile:
    path = Path(__file__).with_name("profile.example.json") if path is None else path
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_object)
        return Profile.model_validate_json(_dump(data))
    except (OSError, ValueError):
        raise ValueError("unreadable or invalid evaluation profile") from None


class CardVersion(_Frozen):
    case_id: Id
    revision: Id
    entry: Id
    card: Digest
    grants: Digest
    pages: Digest
    rubric: Digest
    user: Digest


class _Batch(_Frozen):
    version: Literal[1] = 1
    live: bool
    commit: Annotated[str, Field(pattern="^[0-9a-f]{40}$")]
    worktree: Digest
    cards: tuple[CardVersion, ...]
    keys: tuple[Key, ...]
    profile: Profile
    prompt: Digest
    protocol: int
    native_revision: Id | None = Field(default=None, exclude_if=lambda v: v is None)
    engine: int
    entry: str
    limits: Limits


class Manifest(_Batch):
    fingerprint: Digest

    @model_validator(mode="after")
    def verify(self) -> Self:
        if self.fingerprint != _digest(self.model_dump(mode="json", exclude={"fingerprint"})):
            raise ValueError("evaluation manifest fingerprint mismatch")
        return self


class GitUnavailable(ValueError):
    """The revision or worktree could not be verified."""


class SourceArchive(GitUnavailable):
    """No checkout metadata at the project root."""


def _git(*args: str) -> bytes:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=_ROOT, stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"}
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise GitUnavailable from exc


def _worktree_file(path: Path) -> Path:
    # Reject links from the top down, before looking inside any linked directory.
    if (
        not path.is_relative_to(_ROOT)
        or ".." in path.parts
        or any(part.is_symlink() for part in (*reversed(path.parents), path))
        or not path.is_file()
    ):
        raise ValueError("unsafe evaluation worktree file")
    return path


def _worktree() -> str:
    # Include staged and unstaged changes. Hash new source files without following links.
    digest = hashlib.sha256(
        _git("diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--")
    )
    for name in _git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        if not name:
            continue
        path = _ROOT / name.decode()
        digest.update(name + b"\0")
        with _worktree_file(path).open("rb") as file:
            digest.update(hashlib.file_digest(file, "sha256").digest())
    return digest.hexdigest()


def require_current(manifest: Manifest) -> None:
    """Older manifests remain verifiable for read-only reports and exports."""
    if (
        manifest.protocol != NATIVE_TOOL_PROTOCOL
        or manifest.engine != ENGINE_VERSION
        or manifest.native_revision != ChatModelGateway.config_revision
    ):
        raise ValueError("unsupported evaluation protocol")


def freeze(profile: Profile, bank: tuple[Case, ...], keys: tuple[Key, ...], live: bool) -> Manifest:
    if live != (profile.mode == "live"):
        raise ValueError("profile mode mismatch")
    versions = {c.case_id: c.revision for c in bank}
    if (
        len(versions) != len(bank)
        or not keys
        or len(keys) != len(set(keys))
        or any(versions.get(k.case_id) != k.revision for k in keys)
    ):
        raise ValueError("invalid evaluation schedule")
    cards = []
    for case in sorted(bank, key=lambda c: c.case_id):
        data = case.model_dump(mode="json")
        cards.append(
            CardVersion(
                case_id=case.case_id,
                revision=case.revision,
                entry=case.scene.entry,
                card=_digest(data),
                grants=_digest(data["scene"]["grants"]),
                pages=_digest(data["scene"]["pages"]),
                rubric=_digest(data["rubric"]),
                user=_digest(data["user"]),
            )
        )
    agent = _ROOT / "src/study_route/agent"
    prompts = {
        name: hashlib.sha256(_worktree_file(agent / name).read_bytes()).hexdigest()
        for name in (
            "chat_model.py",
            "prompt.py",
            "turn_gateway.py",
            "native.py",
            "loop.py",
            "completion.py",
        )
    }
    # Avoid picking up an unrelated parent repository when a ZIP is extracted inside it.
    # A linked worktree has a .git file instead of a directory.
    if not (_ROOT / ".git").exists():
        raise SourceArchive
    manifest = _Batch(
        native_revision=ChatModelGateway.config_revision,
        live=live,
        commit=_git("rev-parse", "HEAD").decode().strip(),
        worktree=_worktree(),
        profile=profile,
        cards=tuple(cards),
        keys=keys,
        prompt=_digest(prompts),
        protocol=NATIVE_TOOL_PROTOCOL,
        engine=ENGINE_VERSION,
        entry="POST /api/projects/{project_id}/runs/activity",
        limits=CHAT_LIMITS,
    )
    return Manifest(
        **{name: value for name, value in manifest},
        fingerprint=_digest(manifest.model_dump(mode="json")),
    )
