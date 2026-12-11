"""The narrow outbound search boundary for ordinary V2 chat."""

import hashlib
import ipaddress
import json
import re
import sqlite3
import unicodedata
from urllib.parse import parse_qsl, urlsplit

import httpx

from study_route.materials.quotes import original_quote
from study_route.runtime import ledger
from study_route.runtime.gateway import Failure

from . import chat_settings, research

STEP = "external.1"
_MORE_THAN_PUBLIC = re.compile(
    r"https?://|www\.|[\w.+-]+@[\w.-]+|\b\d{6,}\b|"
    r"\b(?:api[ _-]?key|access[ _-]?token|authorization|password|passport|secret|"
    r"private|confidential|bearer)\b|"
    r"密码|口令|密钥|令牌|身份证|护照|手机号|银行卡|私有|隐私|机密|保密|内部资料|"
    r"\b(?:sk|pk|ghp|gho|AKIA)[_-][\w-]{8,}|"
    r"\\|(?:^|\s)(?:~|\.\.|/)[/\w.-]|[<>={}`]",
    re.IGNORECASE,
)
_LETTER = re.compile(r"[^\W\d_]")
_MODEL_LINK = re.compile(r"https?://|www\.|(?:javascript|data):|\[[^\]]*\]\s*\(", re.IGNORECASE)
_QUERY_PUNCTUATION = frozenset(" .-+，、·()（）#")


def route(provider: research.Provider | None) -> str | None:
    if provider is None:
        return None
    # Production always uses the validated operator configuration; the callable
    # branch is for trusted in-process injection and requires no network probe.
    if isinstance(provider, research.Searxng):
        return provider.route_id
    identity = f"{type(provider).__module__}.{type(provider).__qualname__}"
    name = getattr(provider, "__qualname__", identity)
    return "injected:" + hashlib.sha256(f"{identity}:{name}".encode()).hexdigest()


def has_consent(db: sqlite3.Connection, pin: dict | None, provider: str | None) -> bool:
    return bool(
        pin
        and provider
        and pin["route"] == provider
        and chat_settings.consent(db) == (True, pin["revision"])
    )


def phrase_span(prompt: str, query: str) -> list[int] | None:
    """Accept a small exact slice, never rewriting or exporting the whole prompt."""
    if (
        not 3 <= len(query) <= 96
        or len(query.encode("utf-8", errors="replace")) > 256
        or len(_LETTER.findall(query)) < 2
        or query == prompt.strip()
        or any(unicodedata.category(c).startswith("C") and c not in "\n\r\t" for c in prompt)
        or _MORE_THAN_PUBLIC.search(prompt)
        or not all(c.isalnum() or c in _QUERY_PUNCTUATION for c in query)
    ):
        return None
    start = prompt.find(query)
    if start < 0:
        return None
    end = start + len(query)
    # Do not accept a safe-looking ASCII substring cut out of a larger token.
    if (start and prompt[start - 1].isascii() and prompt[start - 1].isalnum()) or (
        end < len(prompt) and prompt[end].isascii() and prompt[end].isalnum()
    ):
        return None
    return [start, end]


def from_span(prompt: str, span: list[int] | None) -> str | None:
    if span is None:
        return None
    query = prompt[span[0] : span[1]]
    return query if phrase_span(prompt, query) == span else None


def safe_url(raw: str) -> str | None:
    if len(raw) > 2048 or any(
        c.isspace() or unicodedata.category(c).startswith("C") or c == "\\" for c in raw
    ):
        return None
    try:
        parsed = urlsplit(raw)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
        ):
            return None
        host = parsed.hostname.rstrip(".").lower()
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if (
                all(re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", part) for part in host.split("."))
                or "." not in host
                or host.endswith((".localhost", ".local", ".internal", ".onion", ".test"))
            ):
                return None
            encoded = host.encode("idna").decode()
            if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+", encoded):
                return None
    except (ValueError, UnicodeError):
        return None
    # Parameters and anchors can identify the exact cited page; do not rewrite them.
    return parsed.geturl()


def _clean(value: str, cap: int) -> str:
    return "".join(
        c for c in value[:cap] if not unicodedata.category(c).startswith("C") or c in "\r\n\t"
    ).strip()


def lookup(provider: research.Provider, query: str) -> dict:
    try:
        payload = (
            provider.chat_search(query)
            if isinstance(provider, research.Searxng)
            else provider(query)
        )
    except (httpx.HTTPStatusError, ValueError):
        # A response (including a bad status, oversized body or invalid JSON) is known.
        return {"status": "unavailable", "hits": []}
    except (httpx.RequestError, OSError):
        raise Failure("external_result_unknown") from None
    if not isinstance(payload, list):
        return {"status": "unavailable", "hits": []}
    hits = []
    seen = set()
    for row in payload[:50]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) for key in ("title", "url", "text")
        ):
            continue
        title, text, url = (
            _clean(row["title"], 240),
            _clean(row["text"], 1200),
            safe_url(row["url"]),
        )
        if not title or not text or not url:
            continue
        if any(
            key.casefold() in {"q", "query", "search"} and value.casefold() == query.casefold()
            for key, value in parse_qsl(urlsplit(url).query)
        ):
            continue
        version = hashlib.sha256(text.encode()).hexdigest()
        identity = (url, version)
        if identity in seen:
            continue
        seen.add(identity)
        hits.append(
            {
                "id": f"web-{len(hits) + 1}",
                "type": "web",
                "title": title,
                "text": text,
                "url": url,
                "version": version,
            }
        )
        if len(hits) == 5:
            break
    return {"status": "found" if hits else "empty", "hits": hits}


def model_hit(hit: dict) -> dict:
    return {key: hit[key] for key in ("id", "title", "text")} | {
        "host": urlsplit(hit["url"]).hostname
    }


def contains_model_link(text: str) -> bool:
    return bool(_MODEL_LINK.search(text))


def cited(citations: list[dict], hits: list[dict]) -> list[dict]:
    """Resolve only actual adopted quotes against the durable provider summaries."""
    if not citations:
        raise Failure("uncited_answer")
    refs = []
    by_id = {hit["id"]: hit for hit in hits}
    for citation in citations:
        hit = by_id.get(citation["web_id"])
        if (
            hit is None
            or hit["type"] != "web"
            or safe_url(hit["url"]) != hit["url"]
            or hashlib.sha256(hit["text"].encode()).hexdigest() != hit["version"]
        ):
            raise Failure("model_output_invalid")
        quote = original_quote(hit["text"], citation["quote"])
        if not quote:
            raise Failure("model_output_invalid")
        refs.append(
            {
                "provider": "web",
                "title": hit["title"],
                "url": hit["url"],
                "version": hit["version"],
                "quote": quote,
            }
        )
    return refs


def completed_hits(db: sqlite3.Connection, tid: str) -> list[dict]:
    row = ledger.call(db, tid, STEP)
    if not row or row["state"] != "completed":
        return []
    checkpoint = json.loads(row["checkpoint"])
    return checkpoint["hits"] if checkpoint["status"] == "found" else []


def matches_public(refs: list[dict], hits: list[dict]) -> bool:
    def matches(ref, hit):
        try:
            return cited([{"web_id": hit["id"], "quote": ref["quote"]}], [hit]) == [ref]
        except (Failure, KeyError):
            return False

    return all(any(matches(ref, hit) for hit in hits) for ref in refs)
